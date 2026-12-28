"""Opt-in YouTube login for one PeakCut account."""
import contextlib
import os
from pathlib import Path
import tempfile
from urllib.parse import urlsplit

from . import ctx

FILE = os.environ.get("PEAKCUT_YT_COOKIE_FILE", "")
OWNER = os.environ.get("PEAKCUT_YT_COOKIE_OWNER", "")
ERROR = "Signed-in YouTube request failed. Ask the server administrator to check YouTube access."
_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be", "www.youtu.be"}


def eligible(url):
    if not FILE or not OWNER or ctx.uid_or_none() != OWNER:
        return False
    try:
        u = urlsplit(url)
        return u.scheme == "https" and u.hostname in _HOSTS and u.username is None and u.password is None and u.port in (443, None)
    except ValueError:
        return False


@contextlib.contextmanager
def options(url):
    if not eligible(url):
        yield {}
        return
    try:
        with open(FILE, "rb") as f:
            data = f.read(262145)
        if len(data) > 262144 or not data.startswith((b"# Netscape HTTP Cookie File", b"# HTTP Cookie File")):
            raise ValueError
        lines = []
        for line in data.splitlines():
            row = line.removeprefix(b"#HttpOnly_").split(b"\t")
            if len(row) == 7 and row[0].lower().lstrip(b".") in (b"youtube.com", b"www.youtube.com", b"m.youtube.com"):
                lines.append(line)
        if not lines:
            raise ValueError
    except (OSError, ValueError):
        raise RuntimeError("YouTube sign-in is unavailable. Ask the server administrator to check the private configuration.") from None
    with tempfile.TemporaryDirectory(prefix="pc-yt-") as folder:
        jar = Path(folder) / "session.txt"
        with os.fdopen(os.open(jar, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
            f.write(b"# Netscape HTTP Cookie File\n" + b"\n".join(lines) + b"\n")
        # Only the disposable copy may be written by yt-dlp. Authenticated requests never use configured proxies.
        yield {"cookiefile": str(jar), "proxy": ""}
