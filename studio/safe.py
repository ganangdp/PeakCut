"""Small helpers for what is safe to show a user."""
import re

_PATH = re.compile(r"(?:[A-Za-z]:)?[\\/][^\s'\"]*[\\/][^\s'\"]+")
# yt-dlp's own wording, meant for its developers rather than for PeakCut's users
_NO_FORMATS = re.compile(r"no video formats found", re.I)
_REPORT = re.compile(r"[;.]?\s*please report this issue on.*", re.I | re.S)
_PREFIX = re.compile(r"^\s*ERROR:\s*(?:\[[^\]]*\]\s*(?:[\w-]+:\s*)?)?")
# Bot challenges are temporary and address-wide; age/access gates are about the video and its viewer. Keep the two
# apart so an age-restricted video does not pause YouTube for everyone, and never pass on yt-dlp's cookie CLI hints.
_YT_BOT = re.compile(r"not a bot|confirm you.?re not|sign in to confirm(?! your age)", re.I)
_YT_ACCESS = re.compile(
    r"sign in to confirm your age|confirm your age|age[- ]restricted|age verification|"
    r"may be inappropriate for some users|inappropriate for some users|"
    r"private video|sign in if you.?ve been granted access|members[- ]only|join this channel to get access|"
    r"(?:requires?|needs?) (?:a )?signed[- ]in", re.I)
_YTDLP_HINT = re.compile(
    r"\s*(?:(?:use|try|pass)\s+)?--cookies(?:-from-browser)?\b[^.\n]*(?:\.|$)"
    r"|\s*see\s+https?://[^\s]*(?:yt-dlp|cookie)[^\s]*[.\s]*", re.I)
NO_FORMATS = ("The site didn't hand over this video's picture and sound. If it's a live stream that has only just "
              "started or ended, try again in a few minutes.")
YOUTUBE_BOT = ("YouTube isn't letting PeakCut download videos right now. Upload the video file instead, or use a "
               "Twitch or Kick link. YouTube links will be tried again in a few minutes.")
YOUTUBE_ACCESS = ("YouTube didn't hand over this video: it wants a viewer to sign in and confirm age or access. "
                  "PeakCut has no YouTube sign-in credentials, so it can't fetch this one. Upload the video file "
                  "instead, or use a Twitch or Kick link.")


def youtube_access_problem(text) -> bool:
    """Is this yt-dlp's age/sign-in/access refusal (not its temporary bot challenge)?"""
    text = str(text or "")
    return bool(_YT_ACCESS.search(text)) and not bool(_YT_BOT.search(text))


def friendly(e, limit=600) -> str:
    """An error message for the user: trimmed, with any server file paths and yt-dlp's developer notes removed. A
    missing ffmpeg, which Windows reports only as "the system cannot find the file specified", is said in plain words
    with what to do."""
    from . import tools
    told = tools.explain(e)
    if told:
        return told
    s = str(e)
    if _NO_FORMATS.search(s):
        return NO_FORMATS[-limit:]
    if youtube_access_problem(s):
        return YOUTUBE_ACCESS[:limit]
    if _YT_BOT.search(s):
        return YOUTUBE_BOT[:limit]
    s = _PREFIX.sub("", _REPORT.sub("", _YTDLP_HINT.sub("", s))).strip() or "The video source could not be accessed."
    return _PATH.sub("[file]", s[-limit:])
