"""yt-dlp's raw developer wording ("No video formats found!; please report this issue on github...") never reaches
users: video and live recording errors are turned into plain sentences. Nothing leaves this machine."""
import os, sys, tempfile
os.environ["PEAKCUT_DATA"] = tempfile.mkdtemp(prefix="pc-errors-"); os.environ["DATABASE_URL"] = ""
sys.path.insert(0, ".")
import yt_dlp
from studio import live, media, safe
fails = []
def check(n, ok, x=""):
    print(("PASS " if ok else "FAIL ") + n + (f"  {x}" if x and not ok else "")); ok or fails.append(n)

RAW = ("ERROR: [youtube] abcDEF12345: No video formats found!; please report this issue on  "
       "https://github.com/yt-dlp/yt-dlp/issues?q= , filling out the appropriate issue template. "
       "Confirm you are on the latest version using  yt-dlp -U")
msg = safe.friendly(RAW)
check("no formats becomes a plain sentence", msg == safe.NO_FORMATS, msg)
check("...without github or yt-dlp in it", "github" not in msg.lower() and "yt-dlp" not in msg.lower(), msg)

other = safe.friendly("ERROR: [twitch:stream] somebody: The channel is not currently live; please report this "
                      "issue on  https://github.com/yt-dlp/yt-dlp/issues?q= , filling out the template")
check("other yt-dlp errors lose the 'please report' tail and the ERROR prefix",
      other == "The channel is not currently live", other)
check("ordinary errors are left alone", safe.friendly(RuntimeError("Disk full")) == "Disk full")
check("file paths are still hidden", "[file]" in safe.friendly("ffmpeg failed: /data/users/1/a.mp4 broken"))

AGE_RAW = ("ERROR: [youtube] abcDEF12345: Sign in to confirm your age. This video may be inappropriate for some "
           "users. Use --cookies-from-browser or --cookies for the authentication. See "
           "https://github.com/yt-dlp/yt-dlp/wiki/FAQ#how-do-i-pass-cookies-to-yt-dlp for details.")
age_msg = safe.friendly(AGE_RAW)
check("age-restricted video becomes plain guidance", age_msg == safe.YOUTUBE_ACCESS, age_msg)
check("...with age/sign-in guidance and a way forward",
      all(x in age_msg.lower() for x in ("age", "sign in", "credentials", "upload", "twitch", "kick")), age_msg)
check("...without CLI cookie hints or developer links",
      not any(x in age_msg.lower() for x in ("--cookies", "cookies-from-browser", "yt-dlp", "github")), age_msg)
check("...and is distinct from the temporary bot cooldown",
      age_msg != media.YT_BLOCKED and "isn't letting" not in age_msg, age_msg)
BOT_RAW = ("ERROR: [youtube] abcDEF12345: Sign in to confirm you're not a bot. Use --cookies-from-browser or "
           "--cookies for the authentication.")
bot_msg = safe.friendly(BOT_RAW)
check("a bot challenge keeps the bot cooldown message, without cookie hints",
      bot_msg == safe.YOUTUBE_BOT == media.YT_BLOCKED and "--cookies" not in bot_msg, bot_msg)
other_hint = safe.friendly("ERROR: [youtube] x: Something failed. Use --cookies-from-browser or --cookies for the authentication.")
check("cookies CLI hints are stripped from other errors too", "--cookies" not in other_hint, other_hint)

media._yt_refused_until = 0.0; media._ROUTE_REFUSED.clear(); media._ROUTE_LAST = ""
calls = []
def age_work(extra):
    calls.append(extra); raise RuntimeError(AGE_RAW)
try:
    media._yt("https://www.youtube.com/watch?v=abcDEF12345", age_work)
    check("an age-gated link is refused", False)
except media.YouTubeAccessRestricted as e:
    got = (str(e) == safe.YOUTUBE_ACCESS, len(calls), media.youtube_paused(), bool(media._ROUTE_REFUSED))
    check("age gate raises its own error once, without pausing YouTube for everyone",
          got == (True, 1, False, False), str(got))
check("age gate is not counted as a server refusal",
      not media.note_refusal("https://www.youtube.com/watch?v=abcDEF12345", RuntimeError(AGE_RAW)))
check("bot errors are still server refusals",
      media.note_refusal("https://www.youtube.com/watch?v=abcDEF12345", RuntimeError(BOT_RAW)))


class FakeYDL:
    def __init__(self, opts): pass
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def extract_info(self, url, download=False):
        raise yt_dlp.utils.DownloadError(RAW)


yt_dlp.YoutubeDL = FakeYDL
try:
    live.resolve("https://www.youtube.com/@someone/live")
    check("a live stream with no formats is refused", False)
except live.NotLive as e:
    check("a live stream with no formats gives the plain sentence", str(e) == safe.NO_FORMATS, str(e))
check("...and does not pause YouTube for everyone", not media.youtube_paused())

sys.exit(1 if fails else 0)
