"""Authenticated yt-dlp uses an isolated, disposable jar and an account-scoped profile cache."""
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

os.environ["PEAKCUT_DATA"] = tempfile.mkdtemp(prefix="pc-test-auth-")
os.environ["DATABASE_URL"] = ""
sys.path.insert(0, ".")
import yt_dlp
from studio import ctx, live, media, profiles, youtube_auth

YOUTUBE = "https://www.youtube.com/watch?v=SYNTHETIC00"
OTHER = "https://youtube.com.example.org/watch"
with tempfile.TemporaryDirectory() as folder:
    src = Path(folder) / "src.txt"
    original = (b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tTEST\tFAKE\n"
                b".example.org\tTRUE\t/\tTRUE\t0\tTEST\tNEVER_COPY\n")
    src.write_bytes(original)
    with patch.object(youtube_auth, "FILE", str(src)), patch.object(youtube_auth, "OWNER", "owner"):
        public_key = profiles._live_key(YOUTUBE)
        for user, url in ((None,YOUTUBE),("stranger",YOUTUBE),("owner",OTHER)):
            with ctx.as_user(user), youtube_auth.options(url) as opts:
                assert not opts
        seen = []
        def fake_init(self, opts):
            jar = Path(opts["cookiefile"])
            assert jar.stat().st_mode & 0o777 == 0o600 and b"NEVER_COPY" not in jar.read_bytes()
            assert opts.get("proxy") == ""
            seen.append(jar)
        def fake_info(self, *a, **k):
            return {"is_live": True, "url": "https://example.invalid/stream", "title": "test"}
        with ctx.as_user("owner"):
            assert public_key != profiles._live_key(YOUTUBE)
            with patch.object(yt_dlp.YoutubeDL,"__init__",fake_init), \
                 patch.object(yt_dlp.YoutubeDL,"__enter__",lambda self: self), \
                 patch.object(yt_dlp.YoutubeDL,"__exit__",return_value=None), \
                 patch.object(yt_dlp.YoutubeDL,"extract_info",fake_info):
                assert media.info(YOUTUBE)["title"] == "test"
                assert live.resolve(YOUTUBE)["title"] == "test"
                assert profiles._ydl_info(YOUTUBE)["title"] == "test"
            assert len(set(seen)) == 3 and all(not p.exists() for p in seen)
            assert src.read_bytes() == original
            def never_leak(opts):
                raise ValueError("FAKE secret marker")
            try:
                media._yt(YOUTUBE, never_leak)
            except RuntimeError as e:
                assert str(e) == youtube_auth.ERROR and e.__suppress_context__
            else:
                raise AssertionError("Expected sanitized failure")
print("PASS: owner isolation, domain filtering, metadata/live/profile wiring, scratch cleanup, redacted auth error")
