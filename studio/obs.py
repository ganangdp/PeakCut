"""The OBS Library: finished OBS recordings turned into a clean long video, a transcript, and Shorts.

This is one vertical feature, not a second media engine. Everything that is heavy goes through PeakCut's own
resource guard and one worker of its own (never a crowd of them), and Shorts are made by the ordinary PeakCut job
pipeline so the normal editor, styles and lifecycle still apply.

It is off unless PEAKCUT_OBS_LIBRARY=1, and even then it only exists for a signed-in admin on a server with accounts.
An agent token, an unconfirmed account, or a server without accounts gets "not found": there is no half-open door.
The recording folder is a fixed server setting (PEAKCUT_OBS_ROOT). A browser can only name an opaque id; it can
never name a path. The originals are read only, and nothing here ever writes, moves or deletes them.

Tests and development use synthetic fixtures. The real /media/data/OBS/recording is never mounted or read here; see
docs/obs-library.md for the opt-in Compose override that does that in production, with a read-only bind.
"""
import hashlib
import hmac
import json
import math
import os
import queue
import re
import secrets
import shutil
import stat
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from . import accounts, ai, auth, config, ctx, fetch_model, games, jobs, load, media, posting, templates, transcribe, usage

OID = re.compile(r"[a-f0-9]{32}")
_BOOT = uuid.uuid4().hex          # this process; stale "running" records from an older one are never trusted
_recovered = [False]
ID = re.compile(r"[A-Za-z0-9_\-]{6,64}")
LABEL = re.compile(r"[^\x00-\x1f\x7f]{0,80}")
VIDEO = (".mkv",)


class Unavailable(RuntimeError):
    """The library is switched off, not configured, or this request may not use it."""


class Busy(RuntimeError):
    """That recording (or that action) is already being worked on."""


class Bad(RuntimeError):
    """The request does not describe something safe to do."""


# ================================================================ who may use it
def _root() -> Path:
    if not config.OBS_ROOT:
        raise Unavailable("The OBS Library has no recording folder set.")
    p = Path(config.OBS_ROOT)
    if not p.is_absolute():
        raise Unavailable("The OBS recording folder must be an absolute server path.")
    try:
        p = p.resolve(strict=True)
    except OSError:
        raise Unavailable("The OBS recording folder is not there right now.") from None
    if not p.is_dir():
        raise Unavailable("The OBS recording folder is not a folder.")
    return p


def _owner_allowed(user) -> bool:
    """Only explicitly configured owner user ids may see the library; an unset allowlist stays closed."""
    uid = str(getattr(user, "id", "") or "")
    return bool(uid and config.OBS_OWNER_IDS and uid in config.OBS_OWNER_IDS)


def enabled_for(user, agent_token=None) -> bool:
    """Configured owner admin only, accounts on, confirmed email, no agent token, and a real fixed folder. Anything else: no."""
    if not config.OBS_LIBRARY or not config.ACCOUNTS:
        return False
    if agent_token or not user or getattr(user, "disabled", False):
        return False
    if not _owner_allowed(user) or not getattr(user, "is_admin", False):
        return False
    try:
        _root()
    except Unavailable:
        return False
    try:
        return bool(auth.is_verified(user.id))
    except Exception:  # noqa: BLE001 - cannot prove it: stay shut
        return False


def why_disabled(user, agent_token=None) -> str:
    """A short, non-personal reason for the page (never a server path or a user id)."""
    if not config.OBS_LIBRARY:
        return "The OBS Library is switched off (PEAKCUT_OBS_LIBRARY=1 turns it on)."
    if not config.ACCOUNTS:
        return "The OBS Library needs sign-in and an admin account (PEAKCUT_ACCOUNTS=1)."
    if agent_token:
        return "Agent tokens cannot use the OBS Library."
    if not config.OBS_OWNER_IDS:
        return "The OBS Library has no owner accounts configured (PEAKCUT_OBS_OWNER_IDS)."
    if not user or not _owner_allowed(user):
        return "This account may not use the OBS Library."
    if not getattr(user, "is_admin", False) or getattr(user, "disabled", False):
        return "This account may not use the OBS Library."
    try:
        _root()
    except Unavailable as e:
        return str(e)
    try:
        if not auth.is_verified(user.id):
            return "Confirm this account's email first."
    except Exception:  # noqa: BLE001
        return "This account's email cannot be confirmed right now."
    return ""


# ================================================================ app-owned places
def _base() -> Path:
    p = config.DATA_DIR / "obs"
    p.mkdir(parents=True, exist_ok=True)
    try:
        p.chmod(0o700)
    except OSError:
        pass
    return p


def _out_root() -> Path:
    p = Path(config.OBS_OUT) if config.OBS_OUT else _base() / "output"
    if not p.is_absolute():
        raise Unavailable("The OBS output folder must be an absolute server path.")
    p = p.resolve()
    try:
        if p.is_relative_to(_root()):
            raise Unavailable("The OBS output folder must be outside the read-only recording folder.")
    except Unavailable:
        raise
    except Exception:  # noqa: BLE001
        pass
    p.mkdir(parents=True, exist_ok=True)
    try:
        p.chmod(0o700)
    except OSError:
        pass
    return p


def _key() -> bytes:
    """A per-install secret, so an id cannot be guessed or copied from another server."""
    f = _base() / "scope.key"
    if not f.exists():
        with _lock:
            if not f.exists():
                f.write_bytes(secrets.token_bytes(32))
                try:
                    f.chmod(0o600)
                except OSError:
                    pass
    return f.read_bytes()


_lock = threading.RLock()


def _read(name: str, default):
    f = _base() / name
    try:
        return json.loads(f.read_text(encoding="utf-8")) if f.exists() else default
    except (OSError, ValueError):
        return default


def _write(name: str, data):
    with _lock:
        d = _base()
        tmp = d / (name + f".{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
        try:
            tmp.chmod(0o600)
        except OSError:
            pass
        tmp.replace(d / name)


def _oid_for(name: str) -> str:
    return hmac.new(_key(), ("obs1\0" + str(_root()) + "\0" + name).encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def _stat_key(st) -> list:
    return [int(st.st_dev), int(st.st_ino), int(st.st_size), int(st.st_mtime_ns)]


def _entry(name: str, st=None) -> dict | None:
    """One immediate child of the fixed root, or None. No symlinks, no folders, no other names."""
    root = _root()
    if not isinstance(name, str) or "/" in name or "\\" in name or name in (".", ".."):
        return None
    p = root / name
    try:
        if p.is_symlink() or not p.is_file() or p.suffix.lower() not in VIDEO:
            return None
        st = st or p.stat()
    except OSError:
        return None
    if not p.is_file() or p.is_symlink():
        return None
    return {"name": name, "path": p, "stat": st, "oid": _oid_for(name), "size": int(st.st_size),
            "mtime": float(st.st_mtime), "age": max(0.0, time.time() - st.st_mtime)}


def _scan() -> list:
    """Stat only: the immediate, real .mkv files under the fixed root. Never recurses and never probes."""
    root = _root()
    out = []
    try:
        with os.scandir(root) as it:
            for n, e in enumerate(it):
                if n >= config.OBS_LIST_MAX:
                    break
                try:
                    if e.is_symlink() or not e.is_file(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                if not e.name.lower().endswith(VIDEO):
                    continue
                got = _entry(e.name)
                if got:
                    out.append(got)
    except OSError as e:
        raise Unavailable("The OBS recording folder could not be read right now.") from e
    out.sort(key=lambda x: (-x["mtime"], x["name"]))
    return out


def _find(oid: str, recheck=True) -> dict:
    if not isinstance(oid, str) or not OID.fullmatch(oid):
        raise Bad("That recording was not found.")
    for got in _scan():
        if got["oid"] == oid:
            if recheck:
                again = _entry(got["name"])
                if not again or _stat_key(again["stat"]) != _stat_key(got["stat"]):
                    raise Bad("That recording is changing right now. Try again in a moment.")
                return again
            return got
    raise Bad("That recording was not found.")


# ================================================================ probing (bounded, cached)
_probe_cache: dict = {}
_probe_lock = threading.Lock()


def _probe_key(got) -> tuple:
    return (got["name"], *_stat_key(got["stat"]))


def _ffprobe(path: Path, timeout=45) -> dict:
    args = ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)]
    p = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError("ffprobe could not read it")
    return json.loads(p.stdout or "{}")


def probe(got, use_cache=True) -> dict:
    """Tracks in order. Track 1 (first audio) is the game, track 2 is the mic. Never writes to the recording."""
    key = _probe_key(got)
    if use_cache:
        with _probe_lock:
            hit = _probe_cache.get(key)
        if hit is not None:
            return dict(hit)
    try:
        data = _ffprobe(got["path"])
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        out = {"ok": False, "why": "This file is not a finished, readable recording yet.", "duration": 0.0}
        _remember(key, out)
        return out
    streams, fmt = data.get("streams") or [], data.get("format") or {}
    videos = [s for s in streams if s.get("codec_type") == "video"]
    audios = [s for s in streams if s.get("codec_type") == "audio"]
    try:
        duration = float(fmt.get("duration") or 0.0)
    except (TypeError, ValueError):
        duration = 0.0
    why = ""
    if len(videos) != 1:
        why = "A recording must have one video track."
    elif str(videos[0].get("codec_name") or "").lower() != "h264":
        why = "This build only keeps H.264 video without re-encoding it."
    elif len(audios) != 2:
        why = "A recording must have exactly two audio tracks (1 game, 2 mic)."
    elif not math.isfinite(duration) or duration <= 0:
        why = "The recording is not finished yet (its length cannot be read)."
    out = {"ok": not why, "why": why, "duration": duration,
           "video": {"codec": str(videos[0].get("codec_name") or "") if videos else "",
                     "width": int(videos[0].get("width") or 0) if videos else 0,
                     "height": int(videos[0].get("height") or 0) if videos else 0},
           "audio": [{"index": i + 1, "role": "game" if i == 0 else "mic",
                      "codec": str(a.get("codec_name") or ""), "channels": int(a.get("channels") or 0)}
                     for i, a in enumerate(audios)]}
    if out["ok"] and got["age"] < config.OBS_SETTLE:
        out.update(ok=False, why=f"OBS may still be writing this recording (it must rest {config.OBS_SETTLE // 60} minutes).")
    _remember(key, out)
    return out


def _remember(key, out):
    with _probe_lock:
        if len(_probe_cache) > 500:
            _probe_cache.clear()
        _probe_cache[key] = dict(out)


def _public_probe(got, p: dict) -> dict:
    return {"id": got["oid"], "name": got["name"], "size": got["size"], "duration": round(float(p.get("duration") or 0), 2),
            "short_test": float(p.get("duration") or 0) <= config.OBS_TEST_MAX,
            "video": p.get("video") or {}, "audio": p.get("audio") or [],
            "ready": bool(p.get("ok")), "why": p.get("why") or ""}


def list_page(offset=0, limit=12, check_more=False) -> dict:
    """One bounded page. A poll does no ffprobe once a file's identity has been seen; only a few new ones are
    checked each time, so a folder of long recordings never turns a page refresh into a scan."""
    try:
        offset = max(0, int(offset))
        limit = max(1, min(50, int(limit)))
    except (TypeError, ValueError):
        offset, limit = 0, 12
    budget = config.OBS_PROBE_BUDGET * (3 if check_more else 1)
    ready, checking, rejected = [], [], []
    all_entries = _scan()
    for got in all_entries:
        if got["age"] < config.OBS_SETTLE:
            continue                        # still being written: not a finished recording
        key = _probe_key(got)
        with _probe_lock:
            seen = dict(_probe_cache.get(key) or {})
        if not seen and budget > 0:
            budget -= 1
            seen = probe(got)
        if not seen:
            if len(checking) < 50:
                checking.append({"id": got["oid"], "name": got["name"], "size": got["size"],
                                 "age": int(got["age"]), "why": "Waiting to be read once, in the background of a page."})
            continue
        if seen.get("ok"):
            ready.append(_public_probe(got, seen))
        else:
            if len(rejected) < 20:
                rejected.append({"id": got["oid"], "name": got["name"], "why": seen.get("why") or "Not usable."})
    total = len(ready)
    page = ready[offset: offset + limit]
    return {"recordings": page, "total": total, "offset": offset, "limit": limit,
            "checking": checking[:20], "checking_total": len(checking), "rejected": rejected,
            "settle_seconds": config.OBS_SETTLE, "test_max_seconds": config.OBS_TEST_MAX}


def detail(oid: str, check=False) -> dict:
    got = _find(oid)
    p = probe(got, use_cache=not check)
    return {"recording": _public_probe(got, p), "label": labels().get(oid) or _unknown_label(),
            "processed": _latest_done(oid), "settle_seconds": config.OBS_SETTLE}


# ================================================================ names: platform, game, source
def _unknown_label() -> dict:
    return {"platform": "unknown", "game": "unknown", "source": "unknown", "suggestion": None, "at": 0.0}


def labels() -> dict:
    return _read("labels.json", {})


def _clean_label(v) -> str:
    v = str(v or "").strip()
    if not v:
        return "unknown"
    if not LABEL.fullmatch(v):
        raise Bad("That label is not valid text.")
    return v[:80]


def save_label(oid: str, platform, game, source="manual") -> dict:
    """A confirmed label. Manual input wins; a suggestion is kept beside it and never applied by itself."""
    _find(oid)
    if source != "manual":
        raise Bad("Only a confirmed, manual label may be saved here.")
    out = {"platform": _clean_label(platform), "game": _clean_label(game), "source": "manual",
           "suggestion": (labels().get(oid) or {}).get("suggestion"), "at": time.time()}
    with _lock:
        all_labels = labels()
        all_labels[oid] = out
        _write("labels.json", all_labels)
    ctx.bump()
    return out


def clear_label(oid: str) -> dict:
    _find(oid)
    with _lock:
        all_labels = labels()
        all_labels.pop(oid, None)
        _write("labels.json", all_labels)
    ctx.bump()
    return _unknown_label()


# ================================================================ Detect Game (consent, no silent network)
def _vision_ready() -> bool:
    """Only providers that can really look at a picture, and only when the operator opted in. When in doubt: no."""
    if not config.OBS_GAME_AI or not ai.ready():
        return False
    how = ai.PROVIDERS.get(ai.provider(), ("", "", "", "", ""))[2]
    model = " ".join(ai.models()).lower()
    if how in ("gemini", "anthropic"):
        return True
    if how == "openai":     # a compatible service: only a model whose name clearly knows pictures
        return any(k in model for k in ("vision", "gpt-4o", "gpt-4.1", "gpt-5", "gemini", "claude", "llava", "pixtral",
                                        "qwen2.5-vl", "qwen-vl", "qwen3-vl", "llama-3.2-vision", "llama-4", "gemma3",
                                        "minicpm-v", "internvl"))
    return False


def capability() -> dict:
    return {"opt_in": bool(config.OBS_GAME_AI), "ready": _vision_ready(),
            "provider": ai.label() if config.OBS_GAME_AI else "",
            "reason": "" if _vision_ready() else (
                "Game detection from pictures is switched off (PEAKCUT_OBS_GAME_AI=1 turns it on)." if not config.OBS_GAME_AI
                else "The AI in use is not set up, or its model cannot look at pictures. A local suggestion is used."),
            "local_ocr": bool(shutil.which("tesseract"))}


def _evidence_suggestion(oid: str, got) -> dict:
    """No network: the file name, plus local OCR if the machine has it. Always editable, never applied."""
    text = got["name"].rsplit(".", 1)[0]
    game, _ = games.detect(text)
    platform = "unknown"
    low = text.lower()
    for name in ("roblox", "minecraft", "fortnite", "gta", "grand theft auto", "valorant", "counter-strike", "cs2"):
        if name in low:
            platform = {"gta": "Grand Theft Auto", "grand theft auto": "Grand Theft Auto",
                        "counter-strike": "Counter-Strike", "cs2": "Counter-Strike"}.get(name, name.title())
            break
    ocr = _local_ocr(got) if capability()["local_ocr"] else ""
    if ocr:
        found, _ = games.detect(ocr)
        game = game or found
    return {"platform": platform, "game": games.name_of(game) or game or "unknown",
            "confidence": 0.35 if (game or platform != "unknown") else 0.0,
            "why": "Read from the file name" + (" and on-screen text" if ocr else "") + "; confirm or edit it.",
            "ocr": ocr[:400]}


def _local_ocr(got) -> str:
    """On this machine only, one small cropped frame. No new dependency: absent tesseract simply means no OCR."""
    exe = shutil.which("tesseract")
    if not exe:
        return ""
    tmp = _base() / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    img = tmp / f"ocr-{got['oid']}.jpg"
    try:
        _run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-threads", str(config.OBS_CPU_THREADS),
              "-filter_threads", "1", "-ss", "1", "-i", str(got["path"]),
              "-frames:v", "1", "-vf", "scale=960:-2", "-q:v", "3", str(img)], timeout=30)
        p = subprocess.run([exe, str(img), "stdout", "--psm", "6"], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=20)
        return " ".join((p.stdout or "").split())[:400] if p.returncode == 0 else ""
    except Exception:  # noqa: BLE001 - OCR is a bonus, never a reason to fail
        return ""
    finally:
        img.unlink(missing_ok=True)


def _frames(got, count=3) -> list:
    """A few small JPEGs from previewed moments. No audio, no faces cropped for identity, no full recording."""
    count = max(1, min(3, int(count or 3)))
    duration = float(probe(got).get("duration") or 0)
    if duration <= 0:
        raise Bad("This recording cannot be read yet.")
    tmp = _base() / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    out = []
    try:
        for i in range(count):
            at = max(0.5, duration * (i + 1) / (count + 1))
            img = tmp / f"{got['oid']}-{i}.jpg"
            _run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-threads", str(config.OBS_CPU_THREADS),
                  "-filter_threads", "1", "-ss", f"{at:.2f}",
                  "-i", str(got["path"]), "-frames:v", "1", "-vf", "scale=960:-2", "-q:v", "4", str(img)], timeout=45)
            if img.is_file() and img.stat().st_size:
                out.append(img.read_bytes())
            img.unlink(missing_ok=True)
    finally:
        pass
    if not out:
        raise Bad("No preview picture could be taken from this recording.")
    return out[:3]


def _vision_call(images: list) -> dict:
    """The one place a picture leaves this machine. Kept tiny and easy to stub; consent is checked by the caller."""
    prompt = ("These are a few preview frames of a family gameplay recording. Identify the platform (for example "
              "Roblox, PC, PlayStation) and the game or experience (for example 'Fart Together' on Roblox). Do not "
              "describe people, faces, speech or anything personal. If a title card is unclear or you are not sure, "
              "answer platform 'unknown' and game 'unknown'. Reply with JSON only: "
              '{"platform": "...", "game": "...", "confidence": 0.0, "why": "short reason"}.')
    model = ai.models()[0]
    parsed, tin, tout = ai.call(model, prompt, {"type": "object", "properties": {
        "platform": {"type": "string"}, "game": {"type": "string"},
        "confidence": {"type": "number"}, "why": {"type": "string"}}}, timeout=60,
        images=[(b, "image/jpeg") for b in images])
    try:
        usage.record(int(tin or 0), int(tout or 0), "OBS: game detection")
    except Exception:  # noqa: BLE001 - the cost record must never break the suggestion
        pass
    if not isinstance(parsed, dict):
        return {"platform": "unknown", "game": "unknown", "confidence": 0.0, "why": "The AI did not answer clearly."}
    return parsed


def detect_game(oid: str, consent=False, frames=3) -> dict:
    """A suggestion only. It is not applied until an admin confirms it by hand."""
    got = _find(oid)
    p = probe(got)
    if not p.get("ok"):
        raise Bad(p.get("why") or "That recording cannot be read yet.")
    local = _evidence_suggestion(oid, got)
    current = labels().get(oid) or _unknown_label()
    if not consent:
        return {"applied": False, "used": "local", "suggestion": local, "reason": "Consent was not given, so no picture left this machine.",
                "label": current, "capability": capability()}
    if not _vision_ready():
        return {"applied": False, "used": "local", "suggestion": local, "reason": capability()["reason"],
                "label": current, "capability": capability()}
    images = _frames(got, frames)
    try:
        answer = _vision_call(images)
    except Exception as e:  # noqa: BLE001 - the local suggestion is still useful
        return {"applied": False, "used": "local", "suggestion": local,
                "reason": f"The AI could not answer ({type(e).__name__}); no label was changed.", "label": current,
                "capability": capability()}
    platform = _clean_label(answer.get("platform"))
    game = _clean_label(answer.get("game"))
    try:
        confidence = max(0.0, min(1.0, float(answer.get("confidence") or 0)))
    except (TypeError, ValueError):
        confidence = 0.0
    if confidence < 0.65 or "unknown" in (platform.lower(), game.lower()):
        platform = game = "unknown"
    suggestion = {"platform": platform, "game": game, "confidence": round(confidence, 2),
                  "why": str(answer.get("why") or "")[:200],
                  "previewed_frames": len(images), "consent": True}
    if suggestion["platform"] == "unknown" and local.get("game") != "unknown":
        local.update(why=local.get("why", "") + " The picture answer was unsure, so the local reading is shown.")
        suggestion = local
    with _lock:
        all_labels = labels()
        cur = all_labels.get(oid) or _unknown_label()
        cur["suggestion"] = suggestion
        all_labels[oid] = cur
        _write("labels.json", all_labels)
    ctx.bump()
    return {"applied": False, "used": "ai" if suggestion.get("consent") else "local", "suggestion": suggestion,
            "reason": "Not applied: confirm or edit the label by hand.", "label": labels().get(oid),
            "capability": capability()}


# ================================================================ one heavy worker, the machine's guard
_q: "queue.Queue" = queue.Queue()
_worker_lock = threading.Lock()
_worker_started = [False]


def _jobs() -> dict:
    data = _read("process.json", {})
    if not _recovered[0]:
        _recovered[0] = True
        changed = False
        for rec in data.values():
            if rec.get("boot") != _BOOT and rec.get("state") in ("queued", "deferred", "running"):
                rec.update(state="error", stage="Stopped", ended=time.time(),
                           error="Interrupted by a restart. Press Process again; a finished result is never overwritten.")
                changed = True
        if changed:
            with _lock:
                _write("process.json", data)
    return data


def _job_save(rec):
    with _lock:
        all_jobs = _jobs()
        all_jobs[rec["id"]] = rec
        if len(all_jobs) > 300:     # keep the record small; finished old work stays on disk
            old = sorted(all_jobs.values(), key=lambda r: r.get("created", 0))[:max(0, len(all_jobs) - 300)]
            for r in old:
                if r.get("state") in ("done", "error", "cancelled"):
                    all_jobs.pop(r["id"], None)
        _write("process.json", all_jobs)


def _job_get(jid) -> dict | None:
    return _jobs().get(str(jid or ""))


def _public_job(rec) -> dict:
    keep = ("id", "oid", "state", "stage", "progress", "created", "started", "ended", "duration", "words_count",
            "game_only", "language", "preview", "error", "output", "tracks", "source_name")
    out = {k: rec.get(k) for k in keep if k in rec}
    out["cancel"] = rec.get("state") in ("queued", "deferred", "running")
    return out


def list_jobs() -> list:
    return sorted((_public_job(r) for r in _jobs().values()), key=lambda r: -r.get("created", 0))


def job_public(jid: str) -> dict | None:
    rec = _job_get(jid)
    return _public_job(rec) if rec else None


@dataclass
class OpenedFile:
    """A file already opened and checked by identity, so serving it cannot swap the path underneath the request."""
    file: object
    stat: os.stat_result
    size: int
    name: str

    def close(self):
        try:
            self.file.close()
        except OSError:
            pass


def _open_checked(path: Path, expected_stat: os.stat_result | None = None) -> OpenedFile:
    """Open one regular file without following a final symlink, then check the opened descriptor itself."""
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = -1
    try:
        fd = os.open(str(path), flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise Bad("That file is not a regular file.")
        if expected_stat is not None and _stat_key(st) != _stat_key(expected_stat):
            raise Bad("That file changed while it was being opened. Try again in a moment.")
        fh = os.fdopen(fd, "rb", closefd=True)
        fd = -1
        return OpenedFile(file=fh, stat=st, size=int(st.st_size), name=path.name)
    except Bad:
        raise
    except OSError:
        raise Bad("That file is not there.") from None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def source_file(oid: str) -> Path:
    """The original, re-checked through the same opaque id. Read-only use; this is never the client's path."""
    return _find(oid)["path"]


def open_source(oid: str) -> OpenedFile:
    """Open the original read-only and verify the opened descriptor matches the identity just checked."""
    got = _find(oid)
    return _open_checked(got["path"], got["stat"])


def _job_path(jid: str, name: str) -> Path:
    rec = _job_get(jid)
    if not rec or rec.get("state") != "done" or name not in ("final.mp4", "transcript.srt", "transcript.txt", "result.json"):
        raise Bad("That file is not there.")
    d = _out_dir(rec).resolve()
    f = d / name
    try:
        resolved = f.resolve(strict=True)
    except OSError:
        raise Bad("That file is not there.") from None
    if not resolved.is_relative_to(d) or resolved.parent != d:
        raise Bad("That file is not there.")
    return resolved


def job_file(jid: str, name: str) -> Path:
    """One of the files this job published, and only those names, inside its own app-owned folder."""
    return _job_path(jid, name)


def open_job_file(jid: str, name: str) -> OpenedFile:
    """Open a published output by descriptor identity so the path cannot be swapped before it is served."""
    f = _job_path(jid, name)
    try:
        st = f.stat()
    except OSError:
        raise Bad("That file is not there.") from None
    return _open_checked(f, st)


def short_file(sid: str) -> Path:
    return _clip_path(sid)[2]


def _latest_done(oid: str) -> dict | None:
    mine = [r for r in _jobs().values() if r.get("oid") == oid and r.get("state") == "done"]
    if not mine:
        return None
    rec = max(mine, key=lambda r: r.get("created", 0))
    out = _public_job(rec)
    out["files"] = [f for f in ("final.mp4", "transcript.srt", "transcript.txt") if (_out_dir(rec) / f).is_file()]
    return out


def _out_dir(rec) -> Path:
    sub = rec.get("output") or ""
    if not sub or ".." in sub or Path(sub).is_absolute():
        return _out_root() / "invalid"
    return _out_root() / sub


def _find_key(key: str) -> dict | None:
    for r in _jobs().values():
        if r.get("key") == key and r.get("state") not in ("error", "cancelled"):
            return r
    return None


def request_process(oid: str, body: dict) -> dict:
    got = _find(oid)
    p = probe(got)
    if not p.get("ok"):
        raise Bad(p.get("why") or "That recording is not ready.")
    duration = float(p.get("duration") or 0)
    body = body if isinstance(body, dict) else {}
    preview = bool(body.get("preview"))
    if preview and duration > config.OBS_TEST_MAX:
        raise Bad(f"A preview test is for recordings up to {config.OBS_TEST_MAX // 60} minutes. This one is longer; process it explicitly instead.")
    if not preview and duration > config.OBS_TEST_MAX and body.get("confirm_long") is not True:
        raise Bad("Long recordings need an explicit confirmation before processing.")
    game_only = bool(body.get("game_only"))
    try:
        gain = float(body.get("game_gain", 0) or 0)
    except (TypeError, ValueError):
        raise Bad("The game volume must be a number.") from None
    if not math.isfinite(gain) or not -30 <= gain <= 12:
        raise Bad("The game volume must be between -30 and 12 dB.")
    lang = str(body.get("lang") or config.OBS_LANG).strip().lower()
    lang = lang if fetch_model.known(lang) else (config.OBS_LANG if fetch_model.known(config.OBS_LANG) else fetch_model.DEFAULT)
    opts = {"preview": preview, "game_only": game_only, "game_gain": round(gain, 2), "lang": lang}
    key = hashlib.sha256(json.dumps([oid, _stat_key(got["stat"]), opts], sort_keys=True).encode()).hexdigest()[:32]
    found = _find_key(key)
    if found:
        if found.get("state") in ("queued", "deferred", "running"):
            raise Busy("That recording is already being processed.")
        if found.get("state") == "done" and all((_out_dir(found) / f).is_file() for f in ("final.mp4", "result.json")):
            return _public_job(found)
    rec = {"id": time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8], "boot": _BOOT, "key": key, "oid": oid,
           "source_name": got["name"], "source_state": _stat_key(got["stat"]), "options": opts,
           "state": "queued", "stage": "Waiting to start", "progress": 0.0, "created": time.time(),
           "error": None, "preview": preview, "game_only": game_only, "language": lang,
           "output": f"processed/{rec_oid(oid)}"}
    _job_save(rec)
    _ensure_worker()
    _q.put(rec["id"])
    ctx.bump()
    return _public_job(rec)


def rec_oid(oid: str) -> str:
    return oid if OID.fullmatch(str(oid)) else "invalid"


def cancel_job(jid: str) -> dict:
    rec = _job_get(jid)
    if not rec:
        raise Bad("No such job.")
    if rec.get("state") not in ("queued", "deferred", "running"):
        raise Bad("That job is no longer running.")
    rec.update(state="cancelled", stage="Cancelled", error="Cancelled by you.", ended=time.time())
    _job_save(rec)
    ctx.bump()
    return _public_job(rec)


def _ensure_worker():
    with _worker_lock:
        if not _worker_started[0]:
            _worker_started[0] = True
            threading.Thread(target=_worker, daemon=True, name="obs-worker").start()


def _occupy() -> str:
    """Why no heavy OBS work may start right now. One at a time, and never beside a recording, a video or an upload."""
    try:
        if load.disk_full():
            return "The disk is nearly full, so the recording is waiting."
        if load.busy():
            return "The machine is busy, so the recording is waiting."
        if jobs.running_now() > 0 or jobs.clip_rendering():
            return "A PeakCut video or clip is being made, so the recording is waiting."
        if posting.upload_in_progress():
            return "A post is uploading, so the recording is waiting."
        from . import live
        if live.active():
            return "A stream is being recorded, so the recording is waiting."
    except Exception:  # noqa: BLE001 - if the guard cannot be read, wait rather than risk a pile-up
        return "The machine's load is being checked, so the recording is waiting."
    return ""


def _worker():
    while True:
        jid = _q.get()
        rec = _job_get(jid)
        if not rec or rec.get("state") != "queued":
            continue
        while True:
            if (_job_get(jid) or {}).get("state") == "cancelled":
                break
            why = _occupy()
            if not why:
                break
            rec = _job_get(jid) or rec
            rec.update(state="deferred", stage=why)
            _job_save(rec)
            time.sleep(10)
        rec = _job_get(jid)
        if not rec or rec.get("state") == "cancelled":
            continue
        _run_process(jid)


class _Cancelled(Exception):
    pass


def _cancelled(jid) -> bool:
    return (_job_get(jid) or {}).get("state") == "cancelled"


def _run(args, timeout=3600, jid=None) -> str:
    """One ffmpeg/ffprobe run: two threads at most, no shell, a hard timeout, and a cancel that stops it."""
    try:
        p = subprocess.Popen([str(a) for a in args], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, encoding="utf-8", errors="replace")
    except OSError as e:
        raise RuntimeError(f"Could not start {Path(str(args[0])).name}.") from e
    end = time.time() + timeout
    while True:
        try:
            out, err = p.communicate(timeout=1)
            break
        except subprocess.TimeoutExpired:
            if jid and _cancelled(jid):
                p.kill()
                p.communicate()
                raise _Cancelled()
            if time.time() > end:
                p.kill()
                p.communicate()
                raise RuntimeError(f"{Path(str(args[0])).name} took too long and was stopped.")
    if p.returncode != 0:
        raise RuntimeError(f"{Path(str(args[0])).name} failed.")
    return out + err


def _ffmpeg(*args, jid=None, timeout=3600) -> str:
    return _run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-xerror",
                 "-threads", str(config.OBS_CPU_THREADS), "-filter_threads", "1", "-filter_complex_threads", "1",
                 *args], timeout=timeout, jid=jid)


def _mic_loudness(got, jid) -> float:
    """The mic track's loudness, so gain is bounded instead of guessed. -inf means silence."""
    # loudnorm prints its measurement at info level, so this one run is not quiet.
    text = _run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "info", "-xerror",
                 "-threads", str(config.OBS_CPU_THREADS), "-filter_threads", "1",
                 "-copyts", "-start_at_zero", "-i", str(got["path"]), "-map", "0:a:1", "-vn",
                 "-af", "aresample=48000:first_pts=0,highpass=f=80,loudnorm=I=-19:TP=-2:LRA=11:print_format=json",
                 "-f", "null", "-"], jid=jid, timeout=6 * 3600)
    found = re.findall(r'\{\s*"input_i".*?\}', text, re.S)
    if not found:
        raise RuntimeError("The mic track could not be measured.")
    try:
        return float(json.loads(found[-1])["input_i"])
    except (ValueError, KeyError):
        return float("-inf")


def _normalise_mic(got, out: Path, gain: float, jid, sample_rate=48000) -> None:
    filt = (f"aresample=48000:first_pts=0,highpass=f=80,volume={gain:.2f}dB,"
            "acompressor=threshold=0.125:ratio=2.5:attack=12:release=140,"
            "alimiter=limit=0.7943:level=false:latency=true")
    _ffmpeg("-copyts", "-start_at_zero", "-i", str(got["path"]), "-map", "0:a:1", "-vn", "-af", filt,
            "-ac", "1", "-ar", str(sample_rate), "-c:a", "pcm_s16le", str(out), jid=jid, timeout=6 * 3600)


def _mix(got, mic: Path | None, out: Path, gain_db: float, game_only: bool, jid) -> None:
    if game_only or not mic:
        _ffmpeg("-copyts", "-start_at_zero", "-i", str(got["path"]), "-map", "0:v:0", "-map", "0:a:0",
                "-c:v", "copy", "-c:a", "aac", "-ac", "2", "-b:a", "192k", "-movflags", "+faststart", str(out),
                jid=jid, timeout=12 * 3600)
        return
    graph = (f"[0:a:0]aresample=48000:first_pts=0,volume={gain_db:.2f}dB[g];"
             "[1:a:0]aformat=channel_layouts=mono,pan=stereo|c0=c0|c1=c0[m];"
             "[g][m]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.7943:level=false:latency=true[a]")
    _ffmpeg("-copyts", "-start_at_zero", "-i", str(got["path"]), "-i", str(mic), "-filter_complex", graph,
            "-map", "0:v:0", "-map", "[a]", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
            "-movflags", "+faststart", str(out), jid=jid, timeout=12 * 3600)


def _verify_mp4(path: Path, duration: float) -> dict:
    try:
        data = _ffprobe(path)
    except Exception:  # noqa: BLE001
        raise RuntimeError("The finished file could not be read back.") from None
    streams = data.get("streams") or []
    kinds = [(s.get("codec_type"), s.get("codec_name")) for s in streams]
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    try:
        got_duration = float((data.get("format") or {}).get("duration") or 0)
    except (TypeError, ValueError):
        got_duration = 0.0
    if kinds != [("video", "h264"), ("audio", "aac")] or len(audio) != 1 or int(audio[0].get("channels") or 0) != 2:
        raise RuntimeError("The finished file did not keep one H.264 video and one stereo AAC track.")
    if not math.isfinite(got_duration) or abs(got_duration - duration) > max(1.5, duration * 0.01):
        raise RuntimeError("The finished file is not the same length as the recording.")
    return {"duration": round(got_duration, 2)}


def _srt_time(t: float) -> str:
    ms = max(0, int(round(float(t) * 1000)))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


def _segments(words: list) -> list:
    out, cur = [], []
    for w in words:
        if not cur:
            cur = [w]
            continue
        gap = float(w["s"]) - float(cur[-1]["e"])
        span = float(w["e"]) - float(cur[0]["s"])
        if gap > 1.2 or span > 7.0 or len(cur) >= 14:
            out.append(cur)
            cur = [w]
        else:
            cur.append(w)
    if cur:
        out.append(cur)
    return out


def _write_transcript(words: list, folder: Path) -> None:
    rows = []
    for seg in _segments(words):
        text = " ".join(str(w["w"]) for w in seg).strip()
        if text and float(seg[-1]["e"]) > float(seg[0]["s"]):
            rows.append((float(seg[0]["s"]), float(seg[-1]["e"]), text))
    (folder / "words.json").write_text(json.dumps(words), encoding="utf-8")
    (folder / "transcript.srt").write_text(
        "".join(f"{i}\n{_srt_time(a)} --> {_srt_time(b)}\n{t}\n\n" for i, (a, b, t) in enumerate(rows, 1)),
        encoding="utf-8")
    (folder / "transcript.txt").write_text(
        "".join(f"[{_srt_time(a)}] {t}\n" for a, b, t in rows), encoding="utf-8")


def _existing_result(rec) -> bool:
    d = _out_dir(rec)
    try:
        got = json.loads((d / "result.json").read_text(encoding="utf-8"))
        return got.get("source_state") == rec.get("source_state") and (d / "final.mp4").is_file()
    except (OSError, ValueError):
        return False


def _free_space_ok(got) -> bool:
    try:
        free = shutil.disk_usage(_out_root()).free
        need = max(config.OBS_MIN_FREE_GB * 10 ** 9, int(got["size"] * 1.2) + 500 * 10 ** 6)
        return free >= need
    except OSError:
        return False


def _run_process(jid: str) -> None:
    rec = _job_get(jid)
    if not rec:
        return
    tmp = _out_root() / f".tmp-{rec['id']}"
    final = _out_dir(rec)
    try:
        rec.update(state="running", stage="Checking the recording", progress=0.02, started=time.time())
        _job_save(rec)
        got = _find(rec["oid"])
        if _stat_key(got["stat"]) != rec.get("source_state"):
            raise RuntimeError("The recording changed after it was picked. Try again once OBS has finished.")
        p = probe(got, use_cache=False)
        if not p.get("ok"):
            raise RuntimeError(p.get("why") or "The recording is not ready.")
        duration = float(p["duration"])
        if duration > 12 * 3600:
            raise RuntimeError("This recording is longer than 12 hours, which is not supported.")
        if not _free_space_ok(got):
            raise RuntimeError("There is not enough free disk space for this recording right now.")
        if final.exists():
            if _existing_result(rec):
                rec.update(state="done", stage="Already finished", progress=1.0, ended=time.time(),
                           duration=round(duration, 2))
                _job_save(rec)
                return
            raise RuntimeError("A finished result already exists for this recording; nothing was overwritten.")
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(parents=True)
        rec.update(stage="Measuring the mic track", progress=0.08)
        _job_save(rec)
        lufs = _mic_loudness(got, jid)
        silent = not math.isfinite(lufs) or lufs < -55
        opts = rec.get("options") or {}
        game_only = bool(opts.get("game_only"))
        if silent and not game_only:
            raise RuntimeError("The mic track is silent. Choose game-only if you want the game sound alone; nothing was changed silently.")
        use_mic = not silent and not game_only
        gain = 0.0 if silent else max(-18.0, min(24.0, -19.0 - lufs))
        mic48 = tmp / "mic48.wav"
        words = []
        if use_mic:
            rec.update(stage="Cleaning the mic track", progress=0.16)
            _job_save(rec)
            _normalise_mic(got, mic48, gain, jid, 48000)
            mic16 = tmp / "mic16.wav"
            _normalise_mic(got, mic16, gain, jid, 16000)
            rec.update(stage="Writing the transcript from the mic alone", progress=0.24)
            _job_save(rec)
            audio = media.load_audio(mic16)
            mic16.unlink(missing_ok=True)

            def progress(part):
                if _cancelled(jid):
                    raise _Cancelled()
                rec.update(progress=min(0.72, 0.24 + 0.48 * float(part)))
                _job_save(rec)

            words = transcribe.transcribe(audio, on_progress=progress, lang=rec.get("language") or config.OBS_LANG,
                                          allow_remote=False)
            del audio
            if not words:
                words = []          # no fabricated words
            _write_transcript(words, tmp)
        if _cancelled(jid):
            raise _Cancelled()
        rec.update(stage="Mixing game and mic", progress=0.78)
        _job_save(rec)
        final_mp4 = tmp / "final.mp4"
        _mix(got, mic48 if use_mic else None, final_mp4, float(opts.get("game_gain") or 0), not use_mic, jid)
        mic48.unlink(missing_ok=True)          # an intermediate, never published
        if _cancelled(jid):
            raise _Cancelled()
        checked = _verify_mp4(final_mp4, duration)
        rec.update(stage="Checking the original is untouched", progress=0.94)
        _job_save(rec)
        again = _entry(got["name"])
        if not again or _stat_key(again["stat"]) != rec.get("source_state"):
            raise RuntimeError("The original recording changed while it was processed. Nothing was published.")
        result = {"source_state": rec.get("source_state"), "source_name": got["name"], "seconds": round(duration, 2),
                  "mic_track": 2, "game_track": 1, "input_mic_lufs": None if silent else round(lufs, 2),
                  "mic_gain_db": None if not use_mic else round(gain, 2), "game_only": not use_mic,
                  "language": rec.get("language"), "segments": len(_segments(words)), "game_gain_db": float(opts.get("game_gain") or 0),
                  "verified": checked, "finished": time.time(), "model": transcribe.PROVIDER}
        (tmp / "result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
        if final.exists():
            raise RuntimeError("A finished result already exists for this recording; nothing was overwritten.")
        final.parent.mkdir(parents=True, exist_ok=True)
        tmp.rename(final)
        rec.update(state="done", stage="Done", progress=1.0, ended=time.time(), duration=round(duration, 2),
                   words_count=len(words), game_only=bool(result["game_only"]),
                   tracks={"game": 1, "mic": 2}, output=f"processed/{rec['oid']}", error=None)
        _job_save(rec)
        ctx.bump()
    except _Cancelled:
        shutil.rmtree(tmp, ignore_errors=True)
        rec = _job_get(jid) or rec
        if rec.get("state") != "cancelled":
            rec.update(state="cancelled", stage="Cancelled", ended=time.time(), error="Cancelled by you.")
            _job_save(rec)
    except Exception as e:  # noqa: BLE001 - plain words, no server paths
        shutil.rmtree(tmp, ignore_errors=True)
        rec = _job_get(jid) or rec
        if rec.get("state") != "cancelled":
            rec.update(state="error", stage="Stopped", ended=time.time(), error=_scrub(str(e)))
            _job_save(rec)
        ctx.bump()


def _scrub(text: str) -> str:
    """Errors for the page: no paths, no keys, no raw HTTP bodies. The same sentence a person can act on."""
    text = " ".join(str(text or "").split())
    try:
        text = text.replace(str(_root()), "the recording folder").replace(str(_base()), "PeakCut's data folder")
    except Exception:  # noqa: BLE001
        pass
    text = re.sub(r"\s{2,}", " ", text)
    return (text or "Something went wrong; nothing was published.")[:300]


# ================================================================ Shorts, through the ordinary job pipeline
def _shorts() -> dict:
    return _read("shorts.json", {})


def _short_save(rec):
    with _lock:
        all_shorts = _shorts()
        all_shorts[rec["id"]] = rec
        _write("shorts.json", all_shorts)


def _short_get(sid) -> dict | None:
    return _shorts().get(str(sid or ""))


def _public_short(rec) -> dict:
    job = jobs.get(rec["job_id"]) if rec.get("job_id") else None
    clips = []
    if job:
        for c in job.get("clips", []):
            if c.get("status") == "done":
                clips.append({"id": c["id"], "title": c.get("title") or c.get("hook") or "", "start": c.get("start"),
                              "end": c.get("end"), "file": c.get("file"), "cover": c.get("cover")})
    return {k: rec.get(k) for k in ("id", "oid", "job_id", "state", "mode", "created", "start", "end", "error")} | {
        "job_status": job.get("status") if job else "gone", "job_stage": job.get("stage") if job else "",
        "clips": clips, "upload": _upload_state(rec["id"])}


def list_shorts() -> list:
    out = []
    for rec in _shorts().values():
        job = jobs.get(rec.get("job_id") or "")
        if not job:
            continue
        out.append(_public_short(rec))
    return sorted(out, key=lambda r: -r.get("created", 0))


_TERMINAL_ITEMS = frozenset({"done", "error", "cancelled", "failed", "skipped"})


def item_archive():
    return _read("list-archive.json", {"jobs": [], "shorts": []})


def set_item_archive(kind, ids, archived):
    """Only change list visibility; never unlink media, clips, jobs, or a publisher record."""
    if kind not in ("jobs", "shorts") or type(archived) is not bool:
        raise Bad("Choose a list and whether to remove or restore the items.")
    if not isinstance(ids, list) or not 1 <= len(ids) <= 50 or any(
        not isinstance(i, str) or not ID.fullmatch(i) for i in ids
    ):
        raise Bad("Select between 1 and 50 valid items.")
    with _lock:
        state = item_archive()
        hidden = set(state.setdefault(kind, []))
        if archived:
            records = _jobs() if kind == "jobs" else _shorts()
            for i in ids:
                item = records.get(i)
                if not item:
                    raise Bad("One of the items is no longer in this list.")
                if kind == "jobs":
                    status = item.get("state")
                else:
                    job = jobs.get(item.get("job_id") or "")
                    status = (job or {}).get("status")
                    if job and any(c.get("status") in ("queued", "rendering") for c in job.get("clips", [])):
                        raise Busy("Wait for Shorts rendering to finish.")
                if status not in _TERMINAL_ITEMS:
                    raise Busy("Only finished or stopped items can be removed from the list.")
            hidden.update(ids)
        else:
            hidden.difference_update(ids)
        state[kind] = sorted(hidden)
        _write("list-archive.json", state)
        return state


def make_short(oid: str, body: dict) -> dict:
    done = _latest_done(oid)
    if not done:
        raise Bad("Process that recording first; Shorts are made from the finished video.")
    rec = next((r for r in _jobs().values() if r.get("id") == done["id"]), None)
    if not rec:
        raise Bad("That finished video is no longer known.")
    final = _out_dir(rec) / "final.mp4"
    if not final.is_file():
        raise Bad("The finished video is no longer on disk.")
    body = body if isinstance(body, dict) else {}
    mode = "manual" if str(body.get("mode") or "auto") == "manual" else "auto"
    text_consent = body.get("transcript_consent") is True
    if mode == "auto" and not text_consent:
        raise Bad("Finding moments with AI requires permission to send the mic transcript, or choose Cut by hand.")
    start = end = None
    if mode == "manual":
        try:
            start, end = float(body.get("start")), float(body.get("end"))
        except (TypeError, ValueError):
            raise Bad("Give the start and end of the clip in seconds.") from None
        duration = float(done.get("duration") or rec.get("duration") or 0)
        if not (0 <= start < end <= duration + 0.5):
            raise Bad("The clip must start before it ends, inside the video.")
        if end - start < 5 or end - start > 180:
            raise Bad("A manual clip must be between 5 and 180 seconds.")
    key = hashlib.sha256(json.dumps([oid, rec.get("source_state"), mode, start, end, text_consent,
                                     body.get("template") or "", body.get("max_clips") or 0],
                                    sort_keys=True).encode()).hexdigest()[:32]
    for old in _shorts().values():
        if old.get("key") == key and jobs.get(old.get("job_id") or ""):
            raise Busy("Those exact Shorts are already being made.")
    job = jobs.create(
        source={"type": "file", "name": (labels().get(oid) or {}).get("game") or "OBS gameplay", "path": str(final)},
        options={"lang": rec.get("language") or config.OBS_LANG, "cap_lang": "en" if text_consent else "auto", "hook_lang": "en", "metadata_lang": "en",
                 "max_clips": body.get("max_clips") or 4, "template": body.get("template") or ""},
        enqueue=False)
    words = []
    try:
        words = json.loads((_out_dir(rec) / "words.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        words = []
    (Path(job["dir"]) / "words.json").write_text(json.dumps(words), encoding="utf-8")
    job["obs"] = {"oid": oid, "process": rec["id"], "text_consent": text_consent}
    if mode == "manual":
        job["manual_clips"] = [{"start": round(start, 2), "end": round(end, 2),
                                "title": str(body.get("title") or "")[:120]}]
    else:
        job["options"]["force"] = True        # the genuine mic words are already here: never transcribe the mix again
    jobs.save(job)
    jobs.enqueue(job)
    sid = "sh_" + uuid.uuid4().hex[:14]
    sh = {"id": sid, "key": key, "oid": oid, "process": rec["id"], "job_id": job["id"], "mode": mode,
          "start": start, "end": end, "created": time.time(), "state": "making", "error": None}
    _short_save(sh)
    ctx.bump()
    return _public_short(sh)


def _clip_path(sid: str) -> tuple:
    sh = _short_get(sid)
    if not sh:
        raise Bad("No such Short.")
    job = jobs.get(sh.get("job_id") or "")
    if not job:
        raise Bad("That Short's job is gone.")
    clip = next((c for c in job.get("clips", []) if c.get("status") == "done" and c.get("file")), None)
    if not clip:
        raise Bad("That Short is not finished yet.")
    folder = (Path(job["dir"]) / "clips").resolve()
    f = (folder / Path(str(clip["file"])).name).resolve()
    if not f.is_file() or not f.is_relative_to(folder):
        raise Bad("That Short's file is missing.")
    return job, clip, f


# ================================================================ uploads: explicit, private, owner channel only
class AdapterDisabled(RuntimeError):
    pass


MIN_SCHEDULE_LEAD = 30 * 60
YT_CHANNEL_ID = re.compile(r"UC[A-Za-z0-9_-]{10,40}")


def _adapter_mode_ready() -> bool:
    return config.OBS_UPLOAD_MODE in ("youtube", "real")


def _adapter():
    """The real YouTube adapter is opt-in (PEAKCUT_OBS_UPLOAD_MODE=youtube) and otherwise stays disabled. It uses
    only this owner's connected peakcut YouTube account and token refresh, never a standalone uploader token."""
    if not _adapter_mode_ready():
        raise AdapterDisabled("YouTube upload is disabled. No upload or schedule was made.")
    if not config.OBS_UPLOADS:
        raise AdapterDisabled("Uploads are switched off (PEAKCUT_OBS_UPLOADS=1 is the second, separate opt-in).")
    acc, why = _channel_account()
    if not acc:
        raise AdapterDisabled(why or "The YouTube account is not ready.")
    from .obs_youtube import YouTubeAdapter
    return YouTubeAdapter(acc, config.OBS_YT_CHANNEL)


def _ledger() -> dict:
    return _read("upload-ledger.json", {})


def _ledger_save(data):
    _write("upload-ledger.json", data)


def _reserve(key: str, rec: dict, busy: str):
    """Check and write the reservation together, so two requests cannot both start one upload or schedule."""
    with _lock:
        led = _ledger()
        if key in led:
            raise Busy(busy)
        led[key] = dict(rec)
        _ledger_save(led)


def _ledger_update(key: str, only_if=None, **fields):
    with _lock:
        led = _ledger()
        rec = led.get(key)
        if not isinstance(rec, dict):
            return
        if only_if is not None and rec.get("state") != only_if:
            return
        rec.update(fields)
        led[key] = rec
        _ledger_save(led)


def _sign(payload: dict) -> str:
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    mac = hmac.new(_key(), body, hashlib.sha256).hexdigest()[:24]
    return f"{hashlib.sha256(body).hexdigest()[:16]}.{mac}"


def _signed_ok(token: str, payload: dict, max_age=900) -> bool:
    try:
        want = _sign(payload)
        if not hmac.compare_digest(str(token or ""), want):
            return False
        stamp = payload.get("token_at", payload.get("at"))
        return 0 <= time.time() - float(stamp or 0) <= max_age
    except (TypeError, ValueError):
        return False


def _channel_account() -> tuple:
    """(account, why): this owner's connected account with provider exactly youtube, matching the allow-listed id."""
    owner = ctx.uid_or_none()
    if not owner or not config.OBS_OWNER_IDS or owner not in config.OBS_OWNER_IDS:
        return None, "This account is not a configured OBS Library owner."
    channel = config.OBS_YT_CHANNEL
    if not channel or not YT_CHANNEL_ID.fullmatch(channel):
        return None, "No valid YouTube channel id is allow-listed on this server."
    yt = [a for a in accounts.list_accounts()
          if a.get("platform") == "youtube" and a.get("provider", "youtube") == "youtube"]
    if not yt:
        return None, "No YouTube account is connected."
    want = "yt_" + channel
    chosen = None
    for a in yt:
        if a.get("id") != want:
            continue
        acc = accounts.get(want)
        if not acc or acc.get("id") != want or acc.get("platform") != "youtube":
            continue
        if acc.get("provider", "youtube") != "youtube":
            continue
        chosen = acc
        break
    if not chosen:
        return None, "The connected YouTube account is not the allow-listed channel."
    return chosen, ""


def _file_sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _wib(t: float) -> str:
    import datetime as dt
    return dt.datetime.fromtimestamp(t, dt.timezone(dt.timedelta(hours=7))).isoformat(timespec="seconds")


def _utc(t: float) -> str:
    import datetime as dt
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_utc(value) -> float:
    import datetime as dt
    text = str(value or "").strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = dt.datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.timestamp()


def _upload_state(sid: str) -> dict:
    led = _ledger()
    got = led.get(f"{sid}:upload")
    sch = led.get(f"{sid}:schedule")
    return {"uploaded": bool(got and got.get("state") == "verified"), "upload_state": (got or {}).get("state", ""),
            "remote_id": (got or {}).get("remote_id", ""), "scheduled": bool(sch and sch.get("state") == "verified"),
            "slot_utc": (sch or {}).get("slot_utc", ""), "slot_wib": (sch or {}).get("slot_wib", "")}


def upload_preview(sid: str, made_for_kids=None) -> dict:
    job, clip, f = _clip_path(sid)
    acc, why = _channel_account()
    yt = [a for a in accounts.list_accounts() if a.get("platform") == "youtube"]
    title = (clip.get("title") or clip.get("hook") or "Short")[:100]
    description = (clip.get("description") or "")
    tags = [str(t)[:40] for t in (clip.get("hashtags") or [])][:15]
    sha = _file_sha(f)
    stamp = time.time()
    audience_ok = isinstance(made_for_kids, bool)
    audience = ("Not made for kids" if made_for_kids is False else "Made for kids" if made_for_kids is True else "")
    token = _sign({"sid": sid, "action": "upload", "sha": sha, "made_for_kids": made_for_kids, "at": stamp}) if audience_ok else ""
    adapter_ready = bool(acc and _adapter_mode_ready())
    uploads_on = bool(config.OBS_UPLOADS)
    note_why = why
    if not note_why and not audience_ok:
        note_why = "Confirm the audience checkbox before uploading."
    elif not note_why and not uploads_on:
        note_why = "Uploads are switched off (PEAKCUT_OBS_UPLOADS=1 turns them on)."
    elif not note_why and not _adapter_mode_ready():
        note_why = "The real YouTube adapter is switched off (PEAKCUT_OBS_UPLOAD_MODE=youtube turns it on)."
    ready = bool(acc and uploads_on and _adapter_mode_ready() and audience_ok)
    return {"short": sid, "file": f.name, "sha256": sha[:16] + "…", "title": title, "description": description,
            "tags": tags, "privacy": "private", "made_for_kids": made_for_kids if audience_ok else None,
            "audience": audience, "audience_confirmed": audience_ok,
            "channel": acc.get("name") if acc else "", "account": acc.get("id") if acc else "",
            "allowed_channel": bool(acc), "why": note_why, "connected": len(yt),
            "uploads_switched_on": uploads_on, "adapter": config.OBS_UPLOAD_MODE, "adapter_ready": adapter_ready,
            "ready": ready,
            "confirm_token": token, "confirm_at": stamp if audience_ok else 0, "confirm_expires_in": 900,
            "note": "Nothing is sent until you confirm on the server. Upload is always Private; scheduling is a separate action."}


def _ledger_slots() -> list:
    out = []
    for key, rec in _ledger().items():
        if not str(key).endswith(":schedule") or not isinstance(rec, dict):
            continue
        if rec.get("state") not in ("reserved", "verified"):
            continue
        at = rec.get("publish_at")
        if at is None and rec.get("slot_utc"):
            try:
                at = _parse_utc(rec["slot_utc"])
            except (TypeError, ValueError):
                raise RuntimeError("The local upload ledger has an unreadable schedule time.") from None
        if at is not None:
            out.append(float(at))
    return out


def _slot_taken(channel: str, at: float, adapter=None) -> bool:
    try:
        occupied = posting.scheduled_youtube_times()
        if any(abs(float(x) - at) < 1 for x in occupied):
            return True
    except Exception:  # noqa: BLE001 - cannot prove it is free: fail closed
        return True
    try:
        if any(abs(float(x) - at) < 1 for x in _ledger_slots()):
            return True
    except Exception:  # noqa: BLE001
        return True
    if adapter is not None:
        try:
            remote = adapter.remote_slots(channel)
            if not isinstance(remote, (list, tuple, set)):
                return True
            if any(abs(float(x) - at) < 1 for x in remote):
                return True
        except Exception:  # noqa: BLE001 - cannot prove it is free: fail closed
            return True
    return False


def upload_private(sid: str, body: dict) -> dict:
    if not config.OBS_UPLOADS:
        raise AdapterDisabled("Uploads are switched off (PEAKCUT_OBS_UPLOADS=1 is the second, separate opt-in).")
    body = body if isinstance(body, dict) else {}
    if body.get("confirm") is not True:
        raise Bad("Confirmation is required on the server before anything is uploaded.")
    if body.get("audience_confirmed") is not True:
        raise Bad("Confirm the audience checkbox before uploading.")
    made_for_kids = body.get("made_for_kids")
    if not isinstance(made_for_kids, bool):
        raise Bad("Choose the audience explicitly; it is never guessed.")
    preview = upload_preview(sid, made_for_kids=made_for_kids)
    if not preview["allowed_channel"]:
        raise Bad(preview["why"])
    job, clip, f = _clip_path(sid)
    payload = {"sid": sid, "action": "upload", "sha": _file_sha(f), "made_for_kids": made_for_kids,
               "at": float(body.get("at") or 0)}
    if not _signed_ok(body.get("confirm_token"), payload):
        raise Bad("That confirmation has expired, or the file changed. Preview the upload again.")
    adapter = _adapter()          # disabled default / owner-channel check happens before anything is reserved
    key = f"{sid}:upload"
    _reserve(key, {"state": "reserved", "sid": sid, "job": job["id"], "channel": config.OBS_YT_CHANNEL,
                   "made_for_kids": made_for_kids, "at": time.time(), "slot_utc": "", "remote_id": ""},
             "This Short was already sent (or is waiting on a check). Look at the ledger before trying again.")
    try:
        remote_id = adapter.upload_private(channel=config.OBS_YT_CHANNEL, path=f, title=preview["title"],
                                           description=preview["description"], tags=preview["tags"],
                                           privacy="private", made_for_kids=made_for_kids)
        if not isinstance(remote_id, str) or not remote_id.strip():
            raise RuntimeError("YouTube did not return a video id. Check YouTube Studio; do not upload again.")
        checked = adapter.verify(remote_id, channel=config.OBS_YT_CHANNEL, title=preview["title"],
                                 privacy="private", publish_at=None)
        if not checked.get("ok"):
            _ledger_update(key, only_if="reserved", state="uncertain",
                           error="The upload could not be read back; check YouTube Studio.")
            raise RuntimeError("The upload could not be verified. Check YouTube Studio; do not upload again.")
        _ledger_update(key, state="verified", remote_id=str(remote_id), verified_at=time.time(), error=None)
    except Exception:
        _ledger_update(key, only_if="reserved", state="uncertain",
                       error="The upload may or may not have happened; check YouTube Studio.")
        raise
    return {"ok": True, "state": "verified", "remote_id": str(remote_id), "privacy": "private",
            "channel": preview["channel"], "url": f"https://studio.youtube.com/video/{remote_id}/edit"}


def schedule_preview(sid: str, publish_at) -> dict:
    """The exact time and privacy, before anything is scheduled. A separate confirmation token."""
    try:
        at = float(publish_at)
    except (TypeError, ValueError):
        raise Bad("Pick a date and time (UTC, with WIB shown).") from None
    if not math.isfinite(at) or at < time.time() + MIN_SCHEDULE_LEAD:
        raise Bad("A schedule must be at least 30 minutes from now.")
    up = _ledger().get(f"{sid}:upload") or {}
    if up.get("state") != "verified":
        raise Bad("Upload this Short privately and verify it first.")
    channel = config.OBS_YT_CHANNEL
    acc, why = _channel_account()
    adapter = None
    adapter_why = ""
    if config.OBS_UPLOADS:
        try:
            adapter = _adapter()
        except AdapterDisabled as e:
            adapter_why = str(e)
    else:
        adapter_why = "Uploads are switched off."
    stamp = time.time()
    return {"short": sid, "remote_id": up.get("remote_id", ""), "privacy": "private",
            "slot_utc": _utc(at), "slot_wib": _wib(at), "publish_at": at,
            "channel": channel, "allowed_channel": bool(acc), "why": why or adapter_why,
            "adapter_ready": adapter is not None, "adapter": config.OBS_UPLOAD_MODE,
            "taken": _slot_taken(channel, at, adapter),
            "confirm_token": _sign({"sid": sid, "action": "schedule", "at": at, "token_at": stamp}),
            "confirm_at": stamp, "confirm_expires_in": 900,
            "note": "YouTube keeps it private until this time. Nothing is replaced if the slot is taken."}


def schedule_private(sid: str, body: dict) -> dict:
    if not config.OBS_UPLOADS:
        raise AdapterDisabled("Uploads are switched off (PEAKCUT_OBS_UPLOADS=1 is the second, separate opt-in).")
    body = body if isinstance(body, dict) else {}
    if body.get("confirm") is not True:
        raise Bad("Confirmation is required on the server before a schedule is made.")
    ledger = _ledger()
    up = ledger.get(f"{sid}:upload")
    if not up or up.get("state") != "verified" or not up.get("remote_id"):
        raise Bad("Upload this Short privately and verify it first; scheduling is a separate action.")
    try:
        at = float(body.get("publish_at"))
    except (TypeError, ValueError):
        raise Bad("Pick a date and time, in WIB, with a UTC offset.") from None
    # The browser sends a UTC instant (epoch seconds). WIB is only for showing and typing.
    if not math.isfinite(at) or at < time.time() + MIN_SCHEDULE_LEAD:
        raise Bad("A schedule must be at least 30 minutes from now.")
    channel = config.OBS_YT_CHANNEL
    if up.get("channel") not in (None, channel):
        raise Bad("That upload belongs to another channel.")
    adapter = _adapter()
    if _slot_taken(channel, at, adapter):
        raise Busy("That slot is already taken. Nothing was replaced; pick another time.")
    payload = {"sid": sid, "action": "schedule", "at": at, "token_at": float(body.get("at") or 0)}
    if not _signed_ok(body.get("confirm_token"), payload):
        raise Bad("That schedule confirmation has expired. Preview it again.")
    key = f"{sid}:schedule"
    _reserve(key, {"state": "reserved", "sid": sid, "remote_id": up["remote_id"], "channel": channel,
                   "publish_at": at, "slot_utc": _utc(at), "slot_wib": _wib(at), "at": time.time()},
             "That Short already has a schedule. Look at the ledger before changing anything.")
    try:
        adapter.schedule(up["remote_id"], publish_at=at)
        checked = adapter.verify(up["remote_id"], channel=channel, title=None, privacy="private", publish_at=at)
        if not checked.get("ok"):
            _ledger_update(key, only_if="reserved", state="uncertain",
                           error="The schedule could not be read back; check YouTube Studio.")
            raise RuntimeError("The schedule could not be verified. Check YouTube Studio; do not try again.")
        _ledger_update(key, state="verified", verified_at=time.time(), error=None,
                       slot_utc=_utc(at), slot_wib=_wib(at), publish_at=at)
    except Exception:
        _ledger_update(key, only_if="reserved", state="uncertain",
                       error="The schedule may or may not have been applied; check YouTube Studio.")
        raise
    return {"ok": True, "state": "verified", "remote_id": up["remote_id"], "slot_utc": _utc(at), "slot_wib": _wib(at),
            "privacy": "private"}


# ================================================================ small helpers used by the page
def summary() -> dict:
    got = list_page(0, 1)
    return {"recordings": got["total"], "checking": got["checking_total"], "jobs": len(list_jobs()),
            "shorts": len(list_shorts()), "enabled": True, "root_ready": bool(config.OBS_ROOT),
            "out": "app data", "settle_seconds": config.OBS_SETTLE, "test_max_seconds": config.OBS_TEST_MAX,
            "language": config.OBS_LANG, "game_ai": capability(), "uploads": bool(config.OBS_UPLOADS),
            "channel_allowlisted": bool(config.OBS_YT_CHANNEL),
            "templates": {str(t.get("id")): str(t.get("name") or t.get("id"))
                          for t in (templates.BUILTIN or []) if isinstance(t, dict)}}
