"""The OBS Library through its real HTTP entry points: the admin gate, the opaque ids, the source endpoint,
a local-only game suggestion, and an explicit manual label. Synthetic media only."""
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

BASE_DIR = Path(tempfile.mkdtemp(prefix="pc-obs-routes-"))
ROOT = BASE_DIR / "recording"
ROOT.mkdir()
os.environ.update(
    PEAKCUT_DATA=str(BASE_DIR / "data"), DATABASE_URL="", PEAKCUT_FETCH_MODEL="0", PEAKCUT_UPDATE_CHECK="0",
    PEAKCUT_ACCOUNTS="1", PEAKCUT_ALLOW_SIGNUP="0", PEAKCUT_VERIFY_EMAIL="0",
    PEAKCUT_OBS_LIBRARY="1", PEAKCUT_OBS_ROOT=str(ROOT), PEAKCUT_OBS_MIN_FREE_GB="1",
    PEAKCUT_OBS_SETTLE="60", PEAKCUT_MIN_FREE_DISK_GB="1", PEAKCUT_PUBLIC_URL="http://127.0.0.1:8799",
    PEAKCUT_HOST="127.0.0.1", PEAKCUT_AI_KEY="", PEAKCUT_AI_MODELS="", PEAKCUT_AI_PROVIDER="ollama",
    PEAKCUT_AI_BASE_URL="http://127.0.0.1:9/v1",
)
sys.path.insert(0, ".")

from fastapi.testclient import TestClient  # noqa: E402
from studio import admin, config, db, discover, obs, server  # noqa: E402

discover.warm_up = lambda: None      # keep this synthetic route test fully offline

fails = []


def check(name, got, want):
    ok = got == want if not callable(want) else want(got)
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"   got {got!r}"))
    if not ok:
        fails.append(name)


def make_mkv():
    dest = ROOT / "2026-12-14 10-00-00 - Synthetic Title.mkv"
    subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=8",
                    "-f", "lavfi", "-i", "sine=frequency=330:sample_rate=48000:duration=8",
                    "-f", "lavfi", "-i", "sine=frequency=660:sample_rate=48000:duration=8",
                    "-map", "0:v", "-map", "1:a", "-map", "2:a", "-c:v", "libx264", "-preset", "ultrafast",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-metadata:s:a:0", "title=Game",
                    "-metadata:s:a:1", "title=Mic", str(dest)], check=True, capture_output=True)
    old = time.time() - 600
    os.utime(dest, (old, old))
    return dest


make_mkv()
db.init()
admin_user = admin.create_user("owner@example.test", "Owner", "test-pass-123", "admin")
other_admin = admin.create_user("other-admin@example.test", "Other Admin", "test-pass-123", "admin")
normal_user = admin.create_user("normal@example.test", "Normal", "test-pass-123", "user")
config.OBS_OWNER_IDS = (admin_user["id"],)
ORIGIN = {"Origin": config.PUBLIC_URL}

with TestClient(server.app, base_url=config.PUBLIC_URL, follow_redirects=False) as anon:
    def login(email):
        c = TestClient(server.app, base_url=config.PUBLIC_URL, follow_redirects=False)
        r = c.post("/api/auth/login", json={"email": email, "password": "test-pass-123"}, headers=ORIGIN)
        assert r.status_code == 200, r.text
        return c

    normal = login(normal_user["email"])
    boss = login(admin_user["email"])
    other = login(other_admin["email"])

    # A synthetic processed job, app-owned only, to check all read/media gates and descriptor serving.
    synthetic_oid = "0" * 31 + "1"
    fake_job_id = "20261214-000000-gatejob"
    out_dir = config.DATA_DIR / "obs" / "output" / "processed" / synthetic_oid
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "final.mp4").write_bytes(b"0123456789abcdef")
    (out_dir / "transcript.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nhello\n", encoding="utf-8")
    (out_dir / "transcript.txt").write_text("[00:00:00,000] hello\n", encoding="utf-8")
    obs._job_save({"id": fake_job_id, "oid": synthetic_oid, "state": "done", "stage": "Done", "created": time.time(),
                   "duration": 8.0, "output": f"processed/{synthetic_oid}", "source_name": "synthetic.mkv"})

    check("anonymous /obs is not a page", anon.get("/obs").status_code, 401)
    check("a normal user gets not-found", normal.get("/obs").status_code, 404)
    check("a normal user gets not-found from the API", normal.get("/api/obs/library").status_code, 404)
    check("another admin not in the owner allowlist gets not-found", other.get("/obs").status_code, 404)
    check("another admin is closed from the API even with accounts on", other.get("/api/obs/summary").status_code, 404)

    page = boss.get("/obs")
    check("the configured owner admin gets the OBS page", (page.status_code, "OBS Library" in page.text), (200, True))
    check("the page is not indexable", page.headers.get("x-robots-tag"), "noindex, nofollow")
    summary = boss.get("/api/obs/summary").json()
    check("the summary is bounded and says it is enabled", (summary["enabled"], summary["recordings"]), (True, 1))

    listing = boss.get("/api/obs/library?limit=5").json()
    check("the finalized synthetic recording is listed", len(listing["recordings"]), 1)
    rec = listing["recordings"][0]
    check("it has track 1 game and track 2 mic", [(a["index"], a["role"]) for a in rec["audio"]],
          [(1, "game"), (2, "mic")])
    check("the id is opaque", bool(len(rec["id"]) == 32 and "Synthetic" not in rec["id"]), True)

    source = boss.get(f"/api/obs/library/{rec['id']}/source")
    check("the source endpoint serves the original read-only", (source.status_code, source.headers.get("content-type")),
          (200, "video/x-matroska"))
    check("an unknown id is not found", boss.get("/api/obs/library/" + "0" * 32).status_code, 400)
    check("a path is not an id", boss.get("/api/obs/library/..%2Frecording").status_code, lambda s: s in (400, 404))

    preview = boss.get(f"/api/obs/jobs/{fake_job_id}/preview")
    check("the finished-video media endpoint uses the opened descriptor and supports range",
          (preview.status_code, preview.headers.get("content-type"), preview.content), (200, "video/mp4", b"0123456789abcdef"))
    ranged = boss.get(f"/api/obs/jobs/{fake_job_id}/preview", headers={"Range": "bytes=0-3"})
    check("a range read stays on the same opened file", (ranged.status_code, ranged.content), (206, b"0123"))
    check("transcript media endpoint serves the app-owned file",
          (boss.get(f"/api/obs/jobs/{fake_job_id}/transcript.srt").status_code,
           boss.get(f"/api/obs/jobs/{fake_job_id}/transcript.txt").status_code), (200, 200))

    archive_url = "/api/obs/list-archive"
    duplicate = {"kind": "jobs", "ids": [fake_job_id], "archived": True}
    check("another admin cannot archive an OBS item",
          other.post(archive_url, json=duplicate, headers=ORIGIN).status_code, 404)
    check("cross-site archive request is denied",
          boss.post(archive_url, json=duplicate, headers={"Origin": "https://evil.example"}).status_code, 403)
    check("archive validates all IDs before updating",
          boss.post(archive_url, json=duplicate | {"ids": [fake_job_id, "missing-item"]}, headers=ORIGIN).status_code, 400)
    check("failed archive validation left list unchanged", boss.get(archive_url).json()["jobs"], [])
    check("owner can archive a finished OBS item",
          boss.post(archive_url, json=duplicate, headers=ORIGIN).json()["jobs"], [fake_job_id])
    check("archived preview is still intact",
          boss.get(f"/api/obs/jobs/{fake_job_id}/preview").content, b"0123456789abcdef")
    check("restore only clears archive visibility",
          boss.post(archive_url, json=duplicate | {"archived": False}, headers=ORIGIN).json()["jobs"], [])
    old_get = obs.jobs.get
    try:
        obs.jobs.get = lambda _: {"id": "mock-pipeline", "status": "running", "clips": []}
        obs._short_save({"id": "sh_mocked", "job_id": "mock-pipeline"})
        choice = {"kind": "shorts", "ids": ["sh_mocked"], "archived": True}
        check("running Shorts cannot be hidden", boss.post(archive_url, json=choice, headers=ORIGIN).status_code, 409)
        obs.jobs.get = lambda _: {"id": "mock-pipeline", "status": "done", "clips": []}
        check("finished Shorts can be archived", boss.post(archive_url, json=choice, headers=ORIGIN).json()["shorts"], ["sh_mocked"])
        check("Shorts archive does not delete the underlying entry", obs._short_get("sh_mocked")["job_id"], "mock-pipeline")
        check("Shorts restore leaves no archive entry",
              boss.post(archive_url, json=choice | {"archived": False}, headers=ORIGIN).json()["shorts"], [])
    finally:
        obs.jobs.get = old_get

    gated = [
        "/obs", "/api/obs/summary", "/api/obs/library",
        f"/api/obs/library/{rec['id']}", f"/api/obs/library/{rec['id']}/source",
        "/api/obs/jobs", f"/api/obs/jobs/{fake_job_id}", f"/api/obs/jobs/{fake_job_id}/preview",
        f"/api/obs/jobs/{fake_job_id}/transcript.srt", f"/api/obs/jobs/{fake_job_id}/transcript.txt",
        "/api/obs/shorts", "/api/obs/shorts/sh_missing/upload/preview",
    ]
    wrong = [(p, other.get(p).status_code) for p in gated]
    check("another admin is denied every list/read/media OBS route", [s for _, s in wrong], [404] * len(wrong))
    check("another admin cannot even preview an upload",
          other.post("/api/obs/shorts/sh_missing/schedule/preview", json={"publish_at": time.time() + 7200},
                     headers=ORIGIN).status_code, 404)

    local = boss.post(f"/api/obs/library/{rec['id']}/detect-game", json={"consent": False}, headers=ORIGIN).json()
    check("without consent the answer is local only", (local["used"], local["applied"]), ("local", False))
    check("no AI service is configured, so it says so", local["capability"]["ready"], False)

    saved = boss.put(f"/api/obs/library/{rec['id']}/label", json={"platform": "Roblox", "game": "Fart Together"},
                     headers=ORIGIN).json()
    check("a manual label is saved as manual", (saved["source"], saved["platform"], saved["game"]),
          ("manual", "Roblox", "Fart Together"))
    detail = boss.get(f"/api/obs/library/{rec['id']}").json()
    check("the manual label is what the page shows", detail["label"]["game"], "Fart Together")
    check("a suggestion did not change the manual label",
          boss.post(f"/api/obs/library/{rec['id']}/detect-game", json={"consent": True}, headers=ORIGIN).json()["label"]["game"],
          "Fart Together")

    check("a cross-site process request is refused",
          boss.post(f"/api/obs/library/{rec['id']}/process", json={"preview": True},
                    headers={"Origin": "https://evil.example"}).status_code, 403)

    config.OBS_LIBRARY = False
    check("switched off, the page does not exist", boss.get("/obs").status_code, 404)
    check("switched off, the API does not exist", boss.get("/api/obs/library").status_code, 404)
    config.OBS_LIBRARY = True
    check("switched on again, it is back", boss.get("/api/obs/summary").status_code, 200)

    config.OBS_OWNER_IDS = ()
    check("an unset owner allowlist closes the page again", boss.get("/obs").status_code, 404)
    check("an unset owner allowlist closes the media routes again",
          boss.get(f"/api/obs/library/{rec['id']}/source").status_code, 404)
    config.OBS_OWNER_IDS = (admin_user["id"],)

import shutil  # noqa: E402
shutil.rmtree(BASE_DIR, ignore_errors=True)
print("\n" + (f"FAILED: {', '.join(fails)}" if fails else "All OBS route checks passed."))
sys.exit(1 if fails else 0)
