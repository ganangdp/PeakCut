"""The OBS Library: the closed gate, safe paths, one-at-a-time processing, replayed words, game suggestions
that are never applied by themselves, and an upload path that refuses to guess.

Everything here uses synthetic media made on a spare temporary folder. The real OBS folder is never read."""
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

BASE = Path(tempfile.mkdtemp(prefix="pc-obs-"))
ROOT = BASE / "recording"
ROOT.mkdir()
os.environ.update(
    PEAKCUT_DATA=str(BASE / "data"), DATABASE_URL="", PEAKCUT_FETCH_MODEL="0", PEAKCUT_UPDATE_CHECK="0",
    PEAKCUT_ACCOUNTS="1", PEAKCUT_OBS_LIBRARY="1", PEAKCUT_OBS_ROOT=str(ROOT),
    PEAKCUT_OBS_MIN_FREE_GB="1", PEAKCUT_OBS_SETTLE="60", PEAKCUT_AI_KEY="", PEAKCUT_AI_MODELS="",
    PEAKCUT_MIN_FREE_DISK_GB="1", PEAKCUT_MIN_FREE_RAM_GB="0.2",
)
sys.path.insert(0, ".")

from studio import auth, config, ctx, db, jobs, obs, posting, render, transcribe  # noqa: E402

fails = []


def check(name, got, want=True):
    ok = want(got) if callable(want) else got == want
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"   got {got!r}"))
    if not ok:
        fails.append(name)


def ffmpeg(*args, timeout=120):
    subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *map(str, args)],
                   check=True, timeout=timeout, capture_output=True)


def make_mkv(name, mic="sine", seconds=8):
    args = ["-f", "lavfi", "-i", f"testsrc2=size=640x360:rate=30:duration={seconds}",
            "-f", "lavfi", "-i", f"sine=frequency=330:sample_rate=48000:duration={seconds}",
            "-f", "lavfi", "-i", (f"sine=frequency=660:sample_rate=48000:duration={seconds}" if mic == "sine"
                                  else f"anullsrc=channel_layout=mono:sample_rate=48000:duration={seconds}"),
            "-map", "0:v", "-map", "1:a", "-map", "2:a", "-c:v", "libx264", "-preset", "ultrafast",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
            "-metadata:s:a:0", "title=Game", "-metadata:s:a:1", "title=Mic", str(ROOT / name)]
    ffmpeg(*args)
    old = time.time() - 600
    os.utime(ROOT / name, (old, old))
    return ROOT / name


def wait_job(jid, seconds=120):
    end = time.time() + seconds
    while time.time() < end:
        rec = obs.job_public(jid)
        if rec and rec["state"] in ("done", "error", "cancelled"):
            return rec
        time.sleep(0.2)
    return obs.job_public(jid) or {}


db.init()
render.install_fonts()
owner = auth.local_user()
ctx.set_uid(owner.id)          # the tests act as this one admin throughout

# ---------------------------------------------------------------- the closed gate
real = SimpleNamespace(id=owner.id, is_admin=True, disabled=False)
check("off by default: the setting alone is not enough", obs.enabled_for(real, SimpleNamespace(id="t")) is False, True)
config.OBS_LIBRARY = True
config.ACCOUNTS = False
config.OBS_OWNER_IDS = (owner.id,)
check("accounts off: closed, even for an admin", obs.enabled_for(real) is False, True)
config.ACCOUNTS = True
config.OBS_OWNER_IDS = ()
check("no owner allowlist: closed even for an admin", obs.enabled_for(real) is False, True)
config.OBS_OWNER_IDS = ("u_someone_else",)
check("another admin not on the owner allowlist: closed", obs.enabled_for(real) is False, True)
config.OBS_OWNER_IDS = (owner.id,)
check("configured owner admin, accounts on, confirmed: open", obs.enabled_for(real) is True, True)
check("agent token: closed", obs.enabled_for(real, SimpleNamespace(id="t")) is False, True)
check("non-admin owner: closed", obs.enabled_for(SimpleNamespace(id=owner.id, is_admin=False, disabled=False)) is False, True)
with patch.object(auth, "is_verified", return_value=False):
    check("unconfirmed email: closed", obs.enabled_for(real) is False, True)
with patch.object(auth, "is_verified", side_effect=RuntimeError("database away")):
    check("cannot prove confirmation: stays closed", obs.enabled_for(real) is False, True)
check("a disabled admin: closed", obs.enabled_for(SimpleNamespace(id=owner.id, is_admin=True, disabled=True)) is False, True)
config.OBS_ROOT = ""
check("no fixed root: closed", obs.enabled_for(real) is False, True)
config.OBS_ROOT = str(ROOT)

# ---------------------------------------------------------------- only real, finalized, immediate children
good = make_mkv("2026-12-14 10-00-00 - Synthetic Game.mkv")
(ROOT / "notes.txt").write_text("not a video")
(ROOT / "young.mkv").write_bytes(b"not finished")
(ROOT / "folder.mkv").mkdir()
os.symlink(good, ROOT / "link.mkv")
page = obs.list_page(0, 20)
names = [r["name"] for r in page["recordings"]]
check("only the finalized regular MKV is listed", names, [good.name])
check("a fresh file is not a finished recording", any(x["name"] == "young.mkv" for x in page["recordings"]), False)
check("a symlink is never listed", "link.mkv" in names, False)
check("a folder is never listed", "folder.mkv" in names, False)
check("a non-MKV is never listed", "notes.txt" in names, False)
oid = page["recordings"][0]["id"]
check("the id is opaque and scoped to this install", bool(obs.OID.fullmatch(oid)), True)
check("the id does not contain the file name", "Synthetic" in oid, False)


def _raises(fn):
    try:
        fn()
        return False
    except (obs.Bad, obs.Unavailable, obs.Busy, obs.AdapterDisabled, ValueError):
        return True


check("a traversal-ish id is refused", _raises(lambda: obs.detail("../recording")), True)
check("a made-up id is refused", _raises(lambda: obs.detail("0" * 32)), True)
check("the original is the one under the fixed root", obs.source_file(oid).resolve().parent, ROOT.resolve())
check("the source endpoint never follows a symlink", obs.source_file(oid).is_symlink(), False)
opened = obs.open_source(oid)
check("the opened descriptor has the recorded identity", obs._stat_key(opened.stat), obs._stat_key(obs._find(oid)["stat"]))
opened.close()
race = BASE / "race.bin"
race.write_bytes(b"first")
stale = race.stat()
replacement = BASE / "race-replacement.bin"
replacement.write_bytes(b"other content with a different identity")
replacement.replace(race)
try:
    obs._open_checked(race, stale)
    race_blocked = False
except obs.Bad:
    race_blocked = True
check("a file swapped before opening is refused by descriptor identity", race_blocked, True)
race.unlink()

# ---------------------------------------------------------------- track order and a short test
d = obs.detail(oid, check=True)["recording"]
check("the recording is readable", d["ready"], True)
check("track 1 is the game and track 2 the mic", [(a["index"], a["role"]) for a in d["audio"]], [(1, "game"), (2, "mic")])
check("a short recording is marked as a short test", d["short_test"], True)
one = make_mkv("one-track.mkv")
ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30:duration=3", "-f", "lavfi",
       "-i", "sine=frequency=330:sample_rate=48000:duration=3", "-map", "0:v", "-map", "1:a",
       "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", str(one))
old = time.time() - 600
os.utime(one, (old, old))
check("the one-track file is old enough to be listed", obs._entry(one.name)["age"] >= config.OBS_SETTLE, True)
one_id = next(r["oid"] for r in obs._scan() if r["name"] == "one-track.mkv")
check("one audio track is refused", obs.detail(one_id, check=True)["recording"]["ready"], False)

# ---------------------------------------------------------------- processing: real ffmpeg, one at a time
words = [{"w": "hello", "s": 0.5, "e": 0.8}, {"w": "world", "s": 0.9, "e": 1.4},
         {"w": "this", "s": 2.0, "e": 2.2}, {"w": "is", "s": 2.3, "e": 2.5},
         {"w": "a", "s": 2.6, "e": 2.7}, {"w": "test", "s": 2.8, "e": 3.3}]
seen = []
transcribe.transcribe = lambda audio, on_progress=None, lang=None, allow_remote=True: (
    seen.append((len(audio), lang, allow_remote)), on_progress and on_progress(1.0), [dict(w) for w in words])[-1]
before = obs._stat_key(good.stat())
rec = obs.request_process(oid, {"preview": True, "game_only": False})
done = wait_job(rec["id"])
check("the short test finished", done.get("state"), "done")
out = obs._out_dir(obs._job_get(rec["id"]))
check("the finished MP4 is there", (out / "final.mp4").is_file(), True)
check("SRT and TXT are there", ((out / "transcript.srt").is_file(), (out / "transcript.txt").is_file()), (True, True))
check("the mic alone was transcribed in its own language, no remote ASR", seen and seen[0][1:], ("id", False))
check("the original is byte-for-byte the same", obs._stat_key(good.stat()), before)
check("the intermediate mic file is not published", (out / "mic48.wav").exists(), False)
probe_out = obs._ffprobe(out / "final.mp4")
check("the export is H.264 + stereophonic AAC",
      [(s["codec_type"], s["codec_name"], s.get("channels")) for s in probe_out["streams"]],
      [("video", "h264", None), ("audio", "aac", 2)])
again = obs.request_process(oid, {"preview": True, "game_only": False})
check("asking again returns the same finished work, not a duplicate", (again["id"], again["state"]), (rec["id"], "done"))
check("the SRT has real word times", "00:00:00,500" in (out / "transcript.srt").read_text(), True)
config.OBS_TEST_MAX = 5
check("a long recording needs an explicit confirmation", _raises(lambda: obs.request_process(oid, {"preview": False})), True)
config.OBS_TEST_MAX = 600
stale_file = obs._base() / "process.json"
stale_data = json.loads(stale_file.read_text(encoding="utf-8"))
stale_data["stale-job"] = {"id": "stale-job", "boot": "an-older-process", "state": "running", "created": 1}
stale_file.write_text(json.dumps(stale_data), encoding="utf-8")
obs._recovered[0] = False
check("a job interrupted by a restart is stopped, not duplicated",
      (obs._jobs()["stale-job"]["state"], "restart" in obs._jobs()["stale-job"]["error"].lower()), ("error", True))

# a silent mic: refused, unless game-only is asked for explicitly
silent = make_mkv("silent-mic.mkv", mic="silent")
silent_oid = next(r["id"] for r in obs.list_page(0, 20)["recordings"] if r["name"] == silent.name)
r1 = wait_job(obs.request_process(silent_oid, {"game_only": False})["id"])
check("a silent mic is refused rather than silently re-routed", (r1.get("state"), "mic track is silent" in (r1.get("error") or "")),
      ("error", True))
check("the refusal did not publish anything", (obs._out_dir(obs._job_get(r1["id"])) / "final.mp4").exists(), False)
r2 = wait_job(obs.request_process(silent_oid, {"game_only": True})["id"])
out2 = obs._out_dir(obs._job_get(r2["id"]))
check("game-only is explicit and works", r2.get("state"), "done")
check("game-only writes no made-up transcript", (out2 / "transcript.srt").exists(), False)
check("game-only keeps the game audio and video",
      [(s["codec_type"], s["codec_name"]) for s in obs._ffprobe(out2 / "final.mp4")["streams"]],
      [("video", "h264"), ("audio", "aac")])

# ---------------------------------------------------------------- game: consent first, suggestion never applied
obs._vision_ready = lambda: True
calls = []
obs._frames = lambda got, count=3: (calls.append("frames"), [b"a", b"b", b"c"])[1]
obs._vision_call = lambda images: (calls.append("vision"), {
    "platform": "Roblox", "game": "Fart Together", "confidence": 0.91, "why": "title card"})[1]
no = obs.detect_game(oid, consent=False)
check("without consent nothing is sent", (no["used"], calls), ("local", []))
yes = obs.detect_game(oid, consent=True)
check("with consent the few preview frames are used", (yes["used"], calls.count("vision")), ("ai", 1))
check("the suggestion is not applied by itself", yes["applied"], False)
check("the label is still unknown until confirmed", obs.detail(oid, check=False)["label"]["source"], "unknown")
obs._vision_call = lambda images: {"platform": "unknown", "game": "unknown", "confidence": 0.2, "why": "unclear"}
unsure = obs.detect_game(oid, consent=True)
check("an unsure answer becomes unknown", (unsure["suggestion"]["platform"], unsure["suggestion"]["game"]), ("unknown", "unknown"))
manual = obs.save_label(oid, "Roblox", "Fart Together")
check("a manual label is authoritative", (manual["source"], manual["platform"], manual["game"]),
      ("manual", "Roblox", "Fart Together"))
obs._vision_call = lambda images: {"platform": "PC", "game": "Something else", "confidence": 0.99, "why": "x"}
obs.detect_game(oid, consent=True)
check("a later suggestion does not overwrite a manual label",
      (obs.detail(oid, check=False)["label"]["platform"], obs.detail(oid, check=False)["label"]["source"]),
      ("Roblox", "manual"))

# ---------------------------------------------------------------- Shorts through the ordinary job pipeline
jobs.start()
with ctx.as_user(owner.id):
    short = obs.make_short(oid, {"mode": "manual", "start": 1.0, "end": 7.0})
    check("a hand-cut Short is a normal PeakCut job", bool(short["job_id"]), True)
    end = time.time() + 120
    while time.time() < end:
        job = jobs.get(short["job_id"])
        if job and job["status"] in ("done", "error"):
            break
        time.sleep(0.2)
    check("the hand-cut Short rendered", (job["status"], [c["status"] for c in job["clips"]]), ("done", ["done"]))
    clip = job["clips"][0]
    clip_path = Path(job["dir"]) / "clips" / clip["file"]
    check("its file is a real MP4", (clip_path.is_file(), clip_path.stat().st_size > 100000), (True, True))
    check("no-consent hand cut keeps source captions", job["out_lang"]["cap_lang"], "auto")
    check("ordinary publish refuses OBS clips", _raises(lambda: posting.enqueue(job, clip, [])), True)
    check("the reuse did not transcribe the mixed audio again", seen[-1][1], "id")
    check("the same hand-cut action is refused, not duplicated",
          _raises(lambda: obs.make_short(oid, {"mode": "manual", "start": 1.0, "end": 7.0})), True)

# auto mode uses the genuine mic words (no new transcript); the AI's moment choice is stubbed
with ctx.as_user(owner.id), patch("studio.brain.find_clips", return_value=(
        [{"start": 1.0, "end": 5.5, "score": 80, "category": "test", "hook": "h", "title": "t", "description": "d",
          "hashtags": ["Test"], "highlight_words": []}], {"tokens": 0, "model": "stub", "note": ""})):
    check("automatic clip selection without transcript consent is refused",
          _raises(lambda: obs.make_short(oid, {"mode": "auto", "max_clips": 1})), True)
    auto = obs.make_short(oid, {"mode": "auto", "max_clips": 1, "transcript_consent": True})
    end = time.time() + 120
    while time.time() < end:
        job2 = jobs.get(auto["job_id"])
        if job2 and job2["status"] in ("done", "error"):
            break
        time.sleep(0.2)
    check("the moment-finding Short rendered", job2["status"], "done")
    check("the words came from the cached mic transcript", (Path(job2["dir"]) / "words.json").is_file(), True)

# ---------------------------------------------------------------- uploads: explicit, private, mocked, no retries
config.OBS_UPLOADS = True
config.OBS_YT_CHANNEL = "UC_TEST_ALLOWED"
ledger_dir = obs._base()
for name in ("upload-ledger.json",):
    (ledger_dir / name).unlink(missing_ok=True)


class Acc(dict):
    pass


acc = Acc(id="yt_UC_TEST_ALLOWED", platform="youtube", name="Se7en")
obs.accounts.list_accounts = lambda: [{"id": "yt_UC_TEST_ALLOWED", "platform": "youtube", "name": "Se7en"}]
obs.accounts.get = lambda aid: acc if aid == "yt_UC_TEST_ALLOWED" else None
posting.scheduled_youtube_times = lambda: set()
fake_short = {"id": "sh_test", "job_id": short["job_id"], "mode": "manual", "created": time.time(), "state": "making"}
obs._short_get = lambda sid: fake_short if sid == "sh_test" else None
obs._clip_path = lambda sid: (jobs.get(short["job_id"]), jobs.get(short["job_id"])["clips"][0], clip_path)


class FakeYT:
    def __init__(self, ok=True):
        self.ok, self.calls = ok, []

    def upload_private(self, **k):
        self.calls.append("upload")
        return "vid_mock_1"

    def verify(self, vid, **k):
        self.calls.append("verify")
        return {"ok": self.ok}

    def remote_slots(self, channel):
        return []

    def schedule(self, vid, publish_at):
        self.calls.append("schedule")


real_adapter = obs._adapter
with ctx.as_user(owner.id):
    real_preview = obs.upload_preview("sh_test", made_for_kids=False)
    try:
        obs.upload_private("sh_test", {"confirm": True, "audience_confirmed": True, "made_for_kids": False,
                                       "confirm_token": real_preview["confirm_token"], "at": real_preview["confirm_at"]})
        disabled_default = False
    except obs.AdapterDisabled:
        disabled_default = True
check("the real adapter is disabled by default even with uploads on", disabled_default, True)
check("disabled default writes no ledger entry", obs._ledger(), {})
fake = FakeYT()
obs._adapter = lambda: fake
with ctx.as_user(owner.id):
    preview = obs.upload_preview("sh_test")
check("audience is not guessed in the shared preview",
      (preview["audience_confirmed"], preview["made_for_kids"], preview["confirm_token"]), (False, None, ""))
check("audience confirmation is required on the server", _raises(lambda: obs.upload_private(
    "sh_test", {"confirm": True, "confirm_token": preview["confirm_token"], "at": preview["confirm_at"]})), True)
with ctx.as_user(owner.id):
    preview = obs.upload_preview("sh_test", made_for_kids=False)
check("the preview is Private and names the allow-listed channel",
      (preview["privacy"], preview["audience"], preview["audience_confirmed"], preview["allowed_channel"], preview["channel"]),
      ("private", "Not made for kids", True, True, "Se7en"))
body = {"confirm": True, "audience_confirmed": True, "made_for_kids": False,
        "confirm_token": preview["confirm_token"], "at": preview["confirm_at"]}
check("confirmation on the server is required", _raises(lambda: obs.upload_private("sh_test", {"confirm": False})), True)
check("nothing was sent without confirmation", fake.calls, [])
res = obs.upload_private("sh_test", body)
check("a confirmed upload is verified by read-back", (res["state"], res["remote_id"]), ("verified", "vid_mock_1"))
check("the ledger blocks a second upload", _raises(lambda: obs.upload_private("sh_test", body)), True)
check("the upload really ran once", fake.calls.count("upload"), 1)

soon_preview = obs.schedule_preview("sh_test", int(time.time() + 7200))
check("a schedule inside the minimum lead is refused before anything is sent",
      _raises(lambda: obs.schedule_private("sh_test", {
          "confirm": True, "publish_at": int(time.time() + 60),
          "confirm_token": soon_preview["confirm_token"], "at": soon_preview["confirm_at"]})), True)
check("no schedule was attempted for a too-soon time", fake.calls.count("schedule"), 0)
posting.scheduled_youtube_times = lambda: {int(time.time() + 3600)}
slot = int(time.time() + 3600)
sp = obs.schedule_preview("sh_test", slot)
check("a slot already promised by PeakCut is taken", sp["taken"], True)
check("a taken slot is refused, not replaced", _raises(lambda: obs.schedule_private(
    "sh_test", {"confirm": True, "publish_at": slot, "confirm_token": sp["confirm_token"], "at": sp["confirm_at"]})), True)
posting.scheduled_youtube_times = lambda: set()
sp = obs.schedule_preview("sh_test", int(time.time() + 7200))
check("UTC and WIB are both shown", (sp["slot_utc"].endswith("Z"), "+07:00" in sp["slot_wib"]), (True, True))
sr = obs.schedule_private("sh_test", {"confirm": True, "publish_at": sp["publish_at"],
                                     "confirm_token": sp["confirm_token"], "at": sp["confirm_at"]})
check("a separate schedule action is verified by read-back", sr["state"], "verified")
check("the OBS ledger's own schedule takes its slot",
      obs.schedule_preview("sh_test", sp["publish_at"])["taken"], True)

# a read-back that disagrees leaves the ledger uncertain, and refuses a retry
obs._ledger_save({})
fake2 = FakeYT(ok=False)
obs._adapter = lambda: fake2
with ctx.as_user(owner.id):
    p2 = obs.upload_preview("sh_test", made_for_kids=False)
p2_body = {"confirm": True, "audience_confirmed": True, "made_for_kids": False,
           "confirm_token": p2["confirm_token"], "at": p2["confirm_at"]}
try:
    obs.upload_private("sh_test", p2_body)
    bad = False
except Exception:
    bad = True
check("a mismatched read-back is not a success", bad, True)
check("it is left uncertain, so a retry is refused", _raises(lambda: obs.upload_private("sh_test", p2_body)), True)

# an interrupted upload is ambiguous: no second upload, no duplicate
obs._ledger_save({})
amb = FakeYT()
amb_entered = []
def ambiguous_upload(**k):
    amb_entered.append("upload")
    raise RuntimeError("network timeout")
amb.upload_private = ambiguous_upload
obs._adapter = lambda: amb
with ctx.as_user(owner.id):
    p3 = obs.upload_preview("sh_test", made_for_kids=False)
p3_body = {"confirm": True, "audience_confirmed": True, "made_for_kids": False,
           "confirm_token": p3["confirm_token"], "at": p3["confirm_at"]}
try:
    obs.upload_private("sh_test", p3_body)
    amb_bad = False
except RuntimeError:
    amb_bad = True
check("an ambiguous upload is not a success", amb_bad, True)
check("an ambiguous upload leaves the ledger uncertain", obs._ledger().get("sh_test:upload", {}).get("state"), "uncertain")
check("an ambiguous retry is refused", _raises(lambda: obs.upload_private("sh_test", p3_body)), True)
check("the ambiguous upload was attempted only once", len(amb_entered), 1)

# two concurrent confirmations: only one may reserve or upload
import concurrent.futures
import threading  # noqa: E402
obs._ledger_save({})
slow = FakeYT()
slow_enter, slow_go = threading.Event(), threading.Event()
slow_calls = []
def slow_upload(**k):
    slow_calls.append("upload")
    slow_enter.set()
    slow_go.wait(5)
    return "vid_concurrent"
slow.upload_private = slow_upload
obs._adapter = lambda: slow
with ctx.as_user(owner.id):
    p4 = obs.upload_preview("sh_test", made_for_kids=False)
p4_body = {"confirm": True, "audience_confirmed": True, "made_for_kids": False,
           "confirm_token": p4["confirm_token"], "at": p4["confirm_at"]}
def run_one():
    with ctx.as_user(owner.id):
        return obs.upload_private("sh_test", p4_body)
with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
    first = pool.submit(run_one)
    assert slow_enter.wait(5), "first upload did not start"
    second = pool.submit(run_one)
    try:
        second.result(timeout=5)
        second_refused = False
    except obs.Busy:
        second_refused = True
    slow_go.set()
    first_res = first.result(timeout=5)
check("a concurrent second upload is refused as busy", second_refused, True)
check("only the first concurrent upload reached the adapter", len(slow_calls), 1)
check("the first concurrent upload was verified once", first_res.get("state"), "verified")

# broken adapter: no reservation, no pretend success
obs._ledger_save({})


def refuse():
    raise obs.AdapterDisabled("disabled in this build")


obs._adapter = refuse
with ctx.as_user(owner.id):
    p5 = obs.upload_preview("sh_test", made_for_kids=False)
p5_body = {"confirm": True, "audience_confirmed": True, "made_for_kids": False,
           "confirm_token": p5["confirm_token"], "at": p5["confirm_at"]}
check("a disabled adapter is a clear refusal", _raises(lambda: obs.upload_private("sh_test", p5_body)), True)
check("it did not write a ledger entry", obs._ledger(), {})

shutil.rmtree(BASE, ignore_errors=True)
print("\n" + (f"FAILED: {', '.join(fails)}" if fails else "All OBS checks passed."))
sys.exit(1 if fails else 0)
