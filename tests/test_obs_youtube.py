"""The OBS Library's real YouTube adapter, exercised only against mocked HTTP stand-ins.

No real credential or config file is read, and no request leaves this machine. Synthetic files and
mock Google/YouTube answers check the API shapes, chunk streaming, fail-closed ambiguity, read-back,
scheduling, and bounded slot scanning.
"""
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

BASE = Path(tempfile.mkdtemp(prefix="pc-obs-yt-"))
os.environ.update(
    PEAKCUT_DATA=str(BASE / "data"), DATABASE_URL="", PEAKCUT_FETCH_MODEL="0", PEAKCUT_UPDATE_CHECK="0",
    PEAKCUT_ACCOUNTS="1", PEAKCUT_OBS_LIBRARY="1", PEAKCUT_OBS_ROOT=str(BASE / "recording"),
    PEAKCUT_OBS_OWNER_IDS="u_test_owner", PEAKCUT_OBS_MIN_FREE_GB="1", PEAKCUT_OBS_SETTLE="60",
    PEAKCUT_AI_KEY="", PEAKCUT_AI_MODELS="", PEAKCUT_MIN_FREE_DISK_GB="1", PEAKCUT_MIN_FREE_RAM_GB="0.2",
)
sys.path.insert(0, ".")
(BASE / "recording").mkdir(parents=True, exist_ok=True)

import httpx  # noqa: E402
from studio import config, ctx, obs, obs_youtube as obsu  # noqa: E402

fails = []


def check(name, got, want=True):
    ok = want(got) if callable(want) else got == want
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"   got {got!r}"))
    if not ok:
        fails.append(name)


def raises(fn, exc):
    try:
        fn()
        return False
    except exc:
        return True
    except Exception:
        return False


CHANNEL = "UC_SE7EN_SYNTHETIC_001"
OTHER_CHANNEL = "UC_OTHER_CHANNEL_00001"
VIDEO_ID = "vid_mock_001"
LOCATION = "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&upload_id=session1"


class R:
    def __init__(self, code=200, data=None, headers=None, text=None):
        self.status_code = code
        self._data = data
        self.headers = headers or {}
        self.text = text if text is not None else (json.dumps(data) if data is not None else "")

    def json(self):
        if self._data is None:
            raise ValueError("no json")
        return self._data


def base_account(**kw):
    acc = {"id": "yt_" + CHANNEL, "platform": "youtube", "provider": "youtube", "name": "Se7en",
           "access_token": "owner-access", "refresh_token": "owner-refresh",
           "expires": time.time() + 3600, "uploader_token": "must-not-be-borrowed"}
    acc.update(kw)
    return acc


class MockYT:
    def __init__(self):
        self.calls = []
        self.channel_id = CHANNEL
        self.uploads = "UU_SYNTHETIC_UPLOADS"
        self.location = LOCATION
        self.video_id = VIDEO_ID
        self.video_channel = CHANNEL
        self.video_status = {"privacyStatus": "private", "uploadStatus": "uploaded",
                             "processingDetails": {"processingStatus": "succeeded"}}
        self.publish_at = None
        self.upload_redirect = False
        self.upload_exc = None
        self.put_error = None
        self.token_response = {"access_token": "owner-access-2", "expires_in": 3600}
        self.playlist_pages = None
        self.playlist_loop = False
        self.playlist_error = None
        self.playlist_seen = []
        self.slot_statuses = {}
        self.videos_list_items = None
        self.after_video_get = None
        self.upload_chunks = []
        self.upload_meta = None
        self.location_urls_seen = set()

    def _record(self, method, url, **kw):
        self.calls.append({"method": method, "url": url, **kw})

    def post(self, url, data=None, json=None, headers=None, params=None, timeout=None, **kw):
        self._record("POST", url, data=data, json=json, headers=headers or {}, params=params,
                     timeout=timeout, **kw)
        if url == obsu.TOKEN_URL:
            return R(200, dict(self.token_response))
        if url == obsu.UPLOAD_API:
            self.upload_meta = json
            return R(200, headers={"Location": self.location})
        return R(404, {})

    def get(self, url, params=None, headers=None, timeout=None, **kw):
        self._record("GET", url, params=params, headers=headers or {}, timeout=timeout, **kw)
        if url == f"{obsu.API}/channels":
            return R(200, {"items": [{"id": self.channel_id, "snippet": {"title": "Se7en"},
                                      "contentDetails": {"relatedPlaylists": {"uploads": self.uploads}}}]})
        if url == f"{obsu.API}/videos":
            ids = str((params or {}).get("id") or "").split(",")
            if self.videos_list_items is not None:
                return R(200, {"items": self.videos_list_items})
            if len(ids) == 1 and ids[0] == self.video_id:
                status = dict(self.video_status)
                if self.publish_at is not None:
                    status["publishAt"] = self.publish_at
                item = {"id": self.video_id, "snippet": {"channelId": self.video_channel}, "status": status}
                if self.after_video_get:
                    self.after_video_get()
                return R(200, {"items": [item]})
            items = []
            for vid in ids:
                if vid in self.slot_statuses:
                    st = {}
                    if self.slot_statuses[vid]:
                        st["publishAt"] = self.slot_statuses[vid]
                    items.append({"id": vid, "status": st})
            return R(200, {"items": items})
        if url == f"{obsu.API}/playlistItems":
            if self.playlist_error:
                return R(self.playlist_error, {})
            token = (params or {}).get("pageToken")
            self.playlist_seen.append(token)
            page = len(self.playlist_seen) - 1
            if self.playlist_loop:
                return R(200, {"items": [{"contentDetails": {"videoId": f"v{page}"}}],
                               "nextPageToken": f"page{page + 1}"})
            pages = self.playlist_pages or [{"items": []}]
            return R(200, pages[page] if page < len(pages) else {"items": []})
        return R(404, {})

    def put(self, url, content=None, headers=None, json=None, timeout=None, **kw):
        self._record("PUT", url, headers=headers or {}, content_len=len(content) if content is not None else 0,
                     json=json, timeout=timeout, **kw)
        if url == f"{obsu.API}/videos":
            if self.put_error:
                return R(self.put_error, {})
            return R(200, {"id": (json or {}).get("id")})
        if url in (LOCATION, self.location) or url.startswith("https://www.googleapis.com/upload/youtube/v3/videos"):
            self.location_urls_seen.add(url)
            if self.upload_redirect:
                return R(302, headers={"Location": "https://evil.example/steal"})
            if self.upload_exc:
                raise self.upload_exc
            rng = (headers or {}).get("Content-Range", "")
            part = rng.split(" ", 1)[1]
            start_end, total = part.split("/")
            start, end = [int(x) for x in start_end.split("-")]
            total = int(total)
            self.upload_chunks.append({"len": len(content or b""), "start": start, "end": end, "total": total,
                                       "headers": dict(headers or {}), "timeout": timeout, "kw": kw})
            if end + 1 < total:
                return R(308, headers={"Range": f"bytes=0-{end}"})
            return R(200, {"id": self.video_id})
        return R(404, {})


def with_http(yt, fn):
    old = (obsu.httpx.post, obsu.httpx.get, obsu.httpx.put)
    obsu.httpx.post, obsu.httpx.get, obsu.httpx.put = yt.post, yt.get, yt.put
    try:
        return fn()
    finally:
        obsu.httpx.post, obsu.httpx.get, obsu.httpx.put = old


put_calls = []
obsu.accounts.app_keys = lambda platform: ("synthetic-client", "synthetic-secret")
obsu.accounts._put = lambda acc: put_calls.append(dict(acc))

# ---------------------------------------------------------------- default disabled
check("the real adapter mode defaults to disabled", config.OBS_UPLOAD_MODE, "disabled")
check("the default adapter refuses before any account or network use", raises(lambda: obs._adapter(), obs.AdapterDisabled))
check("uploads flag is also a separate opt-in", (config.OBS_UPLOADS, config.OBS_OWNER_IDS), (False, ("u_test_owner",)))

# ---------------------------------------------------------------- only this owner's connected YouTube account
old_list, old_get = obs.accounts.list_accounts, obs.accounts.get
try:
    ctx.set_uid("u_test_owner")
    config.OBS_YT_CHANNEL = CHANNEL
    obs.accounts.list_accounts = lambda: [{"id": "yt_" + CHANNEL, "platform": "youtube", "name": "Se7en"}]
    obs.accounts.get = lambda aid: base_account() if aid == "yt_" + CHANNEL else None
    got_acc, why = obs._channel_account()
    check("the configured owner can resolve their exact YouTube account", (got_acc is not None, why), (True, ""))
    with ctx.as_user("u_other_owner"):
        check("another owner context cannot borrow the connected account",
              obs._channel_account(), (None, "This account is not a configured OBS Library owner."))
    obs.accounts.list_accounts = lambda: [{"id": "yt_" + CHANNEL, "platform": "youtube",
                                             "provider": "standalone", "name": "Se7en"}]
    check("a non-youtube provider account is refused", obs._channel_account()[0], None)
    obs.accounts.list_accounts = lambda: [{"id": "yt_" + CHANNEL, "platform": "youtube", "name": "Se7en"}]
    obs.accounts.get = lambda aid: base_account(platform="youtube_uploader")
    check("a provider mismatch after lookup is refused", obs._channel_account()[0], None)
finally:
    obs.accounts.list_accounts, obs.accounts.get = old_list, old_get

# ---------------------------------------------------------------- upload shapes, explicit audience, long chunked stream
small = BASE / "small.mp4"
small.write_bytes(b"x" * 2000)
long_file = BASE / "long.mp4"
long_size = obsu.UPLOAD_CHUNK + 12345
with long_file.open("wb") as f:
    block = b"v" * (1024 * 1024)
    left = long_size
    while left > 0:
        piece = block[:min(left, len(block))]
        f.write(piece)
        left -= len(piece)

yt = MockYT()
acc = base_account()
adapter = obsu.YouTubeAdapter(acc, CHANNEL)
check("adapter refuses a missing audience instead of guessing",
      raises(lambda: with_http(yt, lambda: adapter.upload_private(
          channel=CHANNEL, path=small, title="T", description="D", tags=[], privacy="private", made_for_kids=None)),
          obsu.AdapterError), True)
check("it did not even call channels without an audience", yt.calls, [])

def do_long_upload():
    return adapter.upload_private(channel=CHANNEL, path=long_file, title="A <clip>", description="Desc",
                                  tags=["One", "Two"], privacy="private", made_for_kids=False)
vid = with_http(yt, do_long_upload)
check("the upload returns the video id from the final response", vid, VIDEO_ID)
check("the upload was only sent to the validated Google location",
      (len(yt.location_urls_seen), next(iter(yt.location_urls_seen))), (1, LOCATION))
channel_calls = [c for c in yt.calls if c["url"] == f"{obsu.API}/channels"]
check("channels.list mine=true is checked first with the owner's token",
      (len(channel_calls), channel_calls[0]["params"], channel_calls[0]["headers"].get("Authorization")),
      (1, {"part": "snippet,contentDetails", "mine": "true"}, "Bearer owner-access"))
init_calls = [c for c in yt.calls if c["method"] == "POST" and c["url"] == obsu.UPLOAD_API]
check("videos.insert resumable init has the expected shape",
      (len(init_calls), init_calls[0]["params"], init_calls[0]["headers"].get("X-Upload-Content-Type"),
       init_calls[0]["headers"].get("X-Upload-Content-Length"),
       init_calls[0]["headers"].get("X-Upload-Content-Type")), (1, {"uploadType": "resumable", "part": "snippet,status"},
                                                               "video/mp4", str(long_size), "video/mp4"))
meta = yt.upload_meta
check("the insert is always private with the explicit audience",
      (meta["status"]["privacyStatus"], meta["status"]["selfDeclaredMadeForKids"],
       meta["snippet"]["title"], meta["snippet"]["description"], meta["snippet"]["tags"]),
      ("private", False, "A clip", "Desc", ["One", "Two"]))
check("the insert metadata never asks for public", meta["status"]["privacyStatus"] == "private", True)
check("the long file was streamed in bounded chunks, not read whole",
      (len(yt.upload_chunks) >= 2, max(c["len"] for c in yt.upload_chunks),
       sum(c["len"] for c in yt.upload_chunks), yt.upload_chunks[0]["start"], yt.upload_chunks[-1]["end"]),
      (True, obsu.UPLOAD_CHUNK, long_size, 0, long_size - 1))
check("every chunk carried auth, content-range, and a bounded timeout",
      all(c["headers"].get("Authorization") == "Bearer owner-access" and
          c["headers"].get("Content-Range") == f"bytes {c['start']}-{c['end']}/{long_size}" and
          c["timeout"] == obsu.UPLOAD_TIMEOUT and c["kw"].get("follow_redirects") is False
          for c in yt.upload_chunks), True)
check("no borrowed uploader token was ever sent",
      all("must-not-be-borrowed" not in json.dumps(c.get("headers") or {}) for c in yt.calls), True)
check("every HTTP call disabled redirects and had a timeout",
      all(c.get("follow_redirects") is False and c.get("timeout") is not None for c in yt.calls), True)

# ---------------------------------------------------------------- token refresh through the owner's connected account
yt2b = MockYT()
acc2b = base_account(expires=0, access_token="stale-access")
adapter2b = obsu.YouTubeAdapter(acc2b, CHANNEL)
put_calls.clear()
with_http(yt2b, lambda: adapter2b.upload_private(channel=CHANNEL, path=small, title="T", description="D",
                                                 tags=[], privacy="private", made_for_kids=True))
tok_calls = [c for c in yt2b.calls if c["url"] == obsu.TOKEN_URL]
check("an expired connected account refreshes its token once through Google",
      (len(tok_calls), tok_calls[0]["data"].get("grant_type"), tok_calls[0]["data"].get("refresh_token"),
       tok_calls[0]["data"].get("client_id")),
      (1, "refresh_token", "owner-refresh", "synthetic-client"))
check("the refreshed token is saved on the connected account and used for the API",
      (acc2b.get("access_token"), put_calls and put_calls[-1].get("access_token"),
       [c for c in yt2b.calls if c["url"] == f"{obsu.API}/channels"][0]["headers"].get("Authorization")),
      ("owner-access-2", "owner-access-2", "Bearer owner-access-2"))
check("made_for_kids true is sent only when explicitly chosen",
      yt2b.upload_meta["status"]["selfDeclaredMadeForKids"], True)
check("the standalone uploader token is never used",
      any("must-not-be-borrowed" in json.dumps(c.get("headers") or {}) for c in yt2b.calls), False)

# ---------------------------------------------------------------- auth destination and channel mismatch
for bad_location in ("http://www.googleapis.com/upload/youtube/v3/videos?upload_id=x",
                     "https://evil.example/upload/youtube/v3/videos?upload_id=x",
                     "https://www.googleapis.com.evil.example/upload/youtube/v3/videos?upload_id=x",
                     "https://www.googleapis.com/upload/other?upload_id=x"):
    ytb = MockYT()
    ytb.location = bad_location
    ad = obsu.YouTubeAdapter(base_account(), CHANNEL)
    blocked = raises(lambda y=ytb, a=ad: with_http(y, lambda: a.upload_private(
        channel=CHANNEL, path=small, title="T", description="D", tags=[], privacy="private", made_for_kids=False)),
        obsu.AdapterError)
    puts = [c for c in ytb.calls if c["method"] == "PUT"]
    check(f"rejects an unexpected upload destination ({bad_location.split('/')[2]})", (blocked, puts), (True, []))

yt_redir = MockYT()
yt_redir.upload_redirect = True
ad = obsu.YouTubeAdapter(base_account(), CHANNEL)
blocked = raises(lambda: with_http(yt_redir, lambda: ad.upload_private(
    channel=CHANNEL, path=small, title="T", description="D", tags=[], privacy="private", made_for_kids=False)),
    obsu.AdapterError)
check("a redirect on the upload PUT is refused without following it with auth",
      (blocked, len([c for c in yt_redir.calls if c["method"] == "PUT"]), yt_redir.location_urls_seen),
      (True, 1, {LOCATION}))

yt_wrong = MockYT()
yt_wrong.channel_id = OTHER_CHANNEL
ad = obsu.YouTubeAdapter(base_account(), CHANNEL)
check("channels.list returning a different channel id refuses before any upload",
      raises(lambda: with_http(yt_wrong, lambda: ad.upload_private(
          channel=CHANNEL, path=small, title="T", description="D", tags=[], privacy="private", made_for_kids=False)),
          obsu.AdapterError), True)
check("...and no upload init or PUT happened for the wrong channel",
      [c["method"] for c in yt_wrong.calls], ["GET"])

yt_vwrong = MockYT()
yt_vwrong.video_channel = OTHER_CHANNEL
ad = obsu.YouTubeAdapter(base_account(), CHANNEL)
res = with_http(yt_vwrong, lambda: ad.verify(VIDEO_ID, channel=CHANNEL, privacy="private", publish_at=None))
check("read-back rejects a video belonging to another channel", (res.get("ok"), "channel" in (res.get("why") or "")),
      (False, True))
check("schedule refuses a video belonging to another channel before update",
      raises(lambda: with_http(yt_vwrong, lambda: ad.schedule(VIDEO_ID, time.time() + 7200)),
             obsu.AdapterError), True)

# ---------------------------------------------------------------- read-back status checks
def readback_with(**changes):
    y = MockYT()
    y.video_status.update(changes)
    a = obsu.YouTubeAdapter(base_account(), CHANNEL)
    return a, with_http(y, lambda: a.verify(VIDEO_ID, channel=CHANNEL, privacy="private", publish_at=None))
a, res = readback_with()
check("read-back accepts private, matching channel, accepted processing status",
      (res.get("ok"), res.get("channel"), res.get("privacy"), res.get("upload_status")),
      (True, CHANNEL, "private", "uploaded"))
a, res = readback_with(privacyStatus="public")
check("read-back rejects a public video", res.get("ok"), False)
a, res = readback_with(uploadStatus="failed", failureReason="bad")
check("read-back rejects failed upload status", res.get("ok"), False)
a, res = readback_with(uploadStatus="processed", processingDetails={"processingStatus": "failed"})
check("read-back rejects failed processing status", res.get("ok"), False)
yt_pub = MockYT()
yt_pub.publish_at = "2026-12-15T03:00:00Z"
a = obsu.YouTubeAdapter(base_account(), CHANNEL)
res = with_http(yt_pub, lambda: a.verify(VIDEO_ID, channel=CHANNEL, privacy="private", publish_at=None))
check("upload read-back rejects a video that already has a schedule", res.get("ok"), False)

# ---------------------------------------------------------------- schedule: status only, preserved flags, time lead
yt_s = MockYT()
yt_s.video_status = {"privacyStatus": "private", "uploadStatus": "uploaded",
                     "embeddable": False, "license": "creativeCommon", "publicStatsViewable": False,
                     "selfDeclaredMadeForKids": True, "containsSyntheticMedia": True,
                     "failureReason": None, "rejectionReason": None}
at = time.time() + 7200
ad_s = obsu.YouTubeAdapter(base_account(), CHANNEL)
with_http(yt_s, lambda: ad_s.schedule(VIDEO_ID, at))
updates = [c for c in yt_s.calls if c["method"] == "PUT" and c["url"] == f"{obsu.API}/videos"]
check("schedule is a separate videos.update part=status call",
      (len(updates), updates[0]["params"], updates[0]["json"]["id"]), (1, {"part": "status"}, VIDEO_ID))
st = updates[0]["json"]["status"]
check("schedule keeps privacy private and sets publishAt",
      (st.get("privacyStatus"), st.get("publishAt")), ("private", obsu._utc_iso(at)))
check("schedule preserves the writable status flags",
      {k: st.get(k) for k in ("embeddable", "license", "publicStatsViewable", "selfDeclaredMadeForKids",
                              "containsSyntheticMedia")},
      {"embeddable": False, "license": "creativeCommon", "publicStatsViewable": False,
       "selfDeclaredMadeForKids": True, "containsSyntheticMedia": True})
check("schedule never sends read-only/failure fields or public",
      ("uploadStatus" in st or "failureReason" in st or st.get("privacyStatus") == "public"), False)

# read-back of the scheduled video matches
yt_s.publish_at = obsu._utc_iso(at)
res = with_http(yt_s, lambda: ad_s.verify(VIDEO_ID, channel=CHANNEL, privacy="private", publish_at=at))
check("schedule read-back verifies the same future time",
      (res.get("ok"), res.get("publish_at") is not None and abs(res["publish_at"] - at) <= 1.5), (True, True))
res_bad_time = with_http(yt_s, lambda: ad_s.verify(VIDEO_ID, channel=CHANNEL, privacy="private", publish_at=at + 3600))
check("schedule read-back rejects a different time", res_bad_time.get("ok"), False)

# no override of an existing schedule
yt_existing = MockYT()
yt_existing.publish_at = obsu._utc_iso(at)
ad_ex = obsu.YouTubeAdapter(base_account(), CHANNEL)
check("an already scheduled video is not overwritten",
      raises(lambda: with_http(yt_existing, lambda: ad_ex.schedule(VIDEO_ID, at + 3600)), obsu.AdapterError), True)
check("...and no schedule PUT was sent", [c for c in yt_existing.calls if c["method"] == "PUT"], [])

# no scheduling past/too soon, and re-check right before request
yt_soon = MockYT()
ad_soon = obsu.YouTubeAdapter(base_account(), CHANNEL)
check("a time inside the minimum lead is refused before read or update",
      raises(lambda: with_http(yt_soon, lambda: ad_soon.schedule(VIDEO_ID, time.time() + 120)), obsu.AdapterError), True)
check("...with no requests at all", yt_soon.calls, [])

clock = [100000.0]
orig_now = obsu._now
try:
    obsu._now = lambda: clock[0]
    yt_edge = MockYT()
    edge_at = clock[0] + obsu.MIN_SCHEDULE_LEAD + 50

    def advance_after_get():
        clock[0] = edge_at - 100       # by the time PUT would happen, the lead is gone
    yt_edge.after_video_get = advance_after_get
    ad_edge = obsu.YouTubeAdapter(base_account(expires=clock[0] + 5000), CHANNEL)
    blocked = raises(lambda: with_http(yt_edge, lambda: ad_edge.schedule(VIDEO_ID, edge_at)), obsu.AdapterError)
    check("the time is checked again right before the schedule request",
          (blocked, [c["method"] for c in yt_edge.calls if c["method"] == "PUT"]), (True, []))
finally:
    obsu._now = orig_now

# ---------------------------------------------------------------- slot scanning: paginated, bounded, fail closed
yt_slots = MockYT()
yt_slots.playlist_pages = [
    {"items": [{"contentDetails": {"videoId": "v1"}}], "nextPageToken": "p2",
     "pageInfo": {"totalResults": 2}},
    {"items": [{"snippet": {"resourceId": {"videoId": "v2"}}}], "pageInfo": {"totalResults": 2}},
]
yt_slots.slot_statuses = {"v1": "2026-12-15T03:00:00Z", "v2": None}
ad_slots = obsu.YouTubeAdapter(base_account(), CHANNEL)
slots = with_http(yt_slots, lambda: ad_slots.remote_slots(CHANNEL))
playlist_calls = [c for c in yt_slots.calls if c["url"] == f"{obsu.API}/playlistItems"]
video_calls = [c for c in yt_slots.calls if c["url"] == f"{obsu.API}/videos"]
expected_slot = obsu._parse_time("2026-12-15T03:00:00Z")
check("remote slots follow the authoritative uploads playlist across pages",
      (slots, [c["params"].get("pageToken") for c in playlist_calls],
       playlist_calls[0]["params"].get("playlistId"), playlist_calls[0]["params"].get("maxResults")),
      ([expected_slot], [None, "p2"], "UU_SYNTHETIC_UPLOADS", "50"))
check("remote slots read publishAt through videos.list status in one bounded batch",
      (len(video_calls), video_calls[0]["params"].get("part"), video_calls[0]["params"].get("id")),
      (1, "status", "v1,v2"))

# bounded page safety
yt_loop = MockYT()
yt_loop.playlist_loop = True
ad_loop = obsu.YouTubeAdapter(base_account(), CHANNEL)
old_pages = obsu.MAX_PLAYLIST_PAGES
try:
    obsu.MAX_PLAYLIST_PAGES = 2
    blocked = raises(lambda: with_http(yt_loop, lambda: ad_loop.remote_slots(CHANNEL)), obsu.AdapterError)
    calls_n = len([c for c in yt_loop.calls if c["url"] == f"{obsu.API}/playlistItems"])
finally:
    obsu.MAX_PLAYLIST_PAGES = old_pages
check("a playlist with too many pages fails closed at the bounded limit", (blocked, calls_n), (True, 2))

# error page fails closed
yt_err = MockYT()
yt_err.playlist_error = 500
ad_err = obsu.YouTubeAdapter(base_account(), CHANNEL)
check("a playlist error fails closed", raises(lambda: with_http(yt_err, lambda: ad_err.remote_slots(CHANNEL)),
                                              obsu.AdapterError), True)

# incomplete coverage (missing status item) fails closed
yt_inc = MockYT()
yt_inc.playlist_pages = [{"items": [{"contentDetails": {"videoId": "v1"}},
                                    {"contentDetails": {"videoId": "v2"}}]}]
yt_inc.slot_statuses = {"v1": "2026-12-15T03:00:00Z"}      # v2 missing from videos.list
ad_inc = obsu.YouTubeAdapter(base_account(), CHANNEL)
check("incomplete remote coverage fails closed",
      raises(lambda: with_http(yt_inc, lambda: ad_inc.remote_slots(CHANNEL)), obsu.AdapterError), True)

# missing playlist video id fails closed
yt_badpage = MockYT()
yt_badpage.playlist_pages = [{"items": [{"snippet": {}}]}]
ad_badpage = obsu.YouTubeAdapter(base_account(), CHANNEL)
check("an unreadable upload row fails closed",
      raises(lambda: with_http(yt_badpage, lambda: ad_badpage.remote_slots(CHANNEL)), obsu.AdapterError), True)

# wrong channel on slot scan fails closed
yt_ch = MockYT()
yt_ch.channel_id = OTHER_CHANNEL
ad_ch = obsu.YouTubeAdapter(base_account(), CHANNEL)
check("slot scan refuses a different connected channel",
      raises(lambda: with_http(yt_ch, lambda: ad_ch.remote_slots(CHANNEL)), obsu.AdapterError), True)
check("...without reading any playlist", [c["url"] for c in yt_ch.calls], [f"{obsu.API}/channels"])

# ---------------------------------------------------------------- an interrupted upload is not retried
yt_timeout = MockYT()
yt_timeout.upload_exc = httpx.ReadTimeout("timeout")
ad_timeout = obsu.YouTubeAdapter(base_account(), CHANNEL)
blocked = raises(lambda: with_http(yt_timeout, lambda: ad_timeout.upload_private(
    channel=CHANNEL, path=small, title="T", description="D", tags=[], privacy="private", made_for_kids=False)),
    obsu.AdapterError)
check("a timeout during upload fails closed with exactly one PUT, never a retry",
      (blocked, len([c for c in yt_timeout.calls if c["method"] == "PUT"])), (True, 1))
check("privacy is enforced in the adapter too",
      raises(lambda: with_http(MockYT(), lambda: obsu.YouTubeAdapter(base_account(), CHANNEL).upload_private(
          channel=CHANNEL, path=small, title="T", description="D", tags=[], privacy="public", made_for_kids=False)),
          obsu.AdapterError), True)

# ---------------------------------------------------------------- local schedule slot collision / ledger fail closed
config.OBS_UPLOADS = True
config.OBS_YT_CHANNEL = CHANNEL
ctx.set_uid("u_test_owner")
obs._ledger_save({"sh_x:upload": {"state": "verified", "sid": "sh_x", "remote_id": VIDEO_ID, "channel": CHANNEL}})
class FakeAdapter:
    def __init__(self, slots=None, error=False):
        self.slots, self.error, self.scheduled = slots or [], error, []
    def remote_slots(self, channel):
        if self.error:
            raise RuntimeError("remote read failed")
        return list(self.slots)
    def schedule(self, vid, publish_at):
        self.scheduled.append((vid, publish_at))
    def verify(self, vid, **k):
        return {"ok": True}

slot_at = time.time() + 7200
remote_fake = FakeAdapter(slots=[slot_at])
with patch.object(obs, "_adapter", lambda: remote_fake):
    prev = obs.schedule_preview("sh_x", slot_at)
    check("a remote slot already scheduled is shown as taken", prev["taken"], True)
    check("a remote slot collision is refused and never overwrites",
          raises(lambda: obs.schedule_private("sh_x", {"confirm": True, "publish_at": slot_at,
                                                      "confirm_token": prev["confirm_token"],
                                                      "at": prev["confirm_at"]}), obs.Busy), True)
    check("...and the adapter's schedule was not called", remote_fake.scheduled, [])

err_fake = FakeAdapter(error=True)
with patch.object(obs, "_adapter", lambda: err_fake):
    prev2 = obs.schedule_preview("sh_x", slot_at + 60)
    check("an incomplete/error remote scan fails closed as taken", prev2["taken"], True)
    check("...and schedule action refuses rather than guessing",
          raises(lambda: obs.schedule_private("sh_x", {"confirm": True, "publish_at": slot_at + 60,
                                                      "confirm_token": prev2["confirm_token"],
                                                      "at": prev2["confirm_at"]}), obs.Busy), True)
    check("...with no schedule call", err_fake.scheduled, [])

# local ledger already uses a slot -> preview shows taken
obs._ledger_save({
    "sh_x:upload": {"state": "verified", "sid": "sh_x", "remote_id": VIDEO_ID, "channel": CHANNEL},
    "sh_other:schedule": {"state": "verified", "sid": "sh_other", "remote_id": "v_other",
                          "publish_at": slot_at, "slot_utc": obs._utc(slot_at)},
})
with patch.object(obs, "_adapter", lambda: FakeAdapter()):
    check("the OBS ledger's own schedule also takes its slot",
          obs.schedule_preview("sh_x", slot_at)["taken"], True)

import shutil  # noqa: E402
shutil.rmtree(BASE, ignore_errors=True)
print("\n" + (f"FAILED: {', '.join(fails)}" if fails else "All OBS YouTube adapter checks passed."))
sys.exit(1 if fails else 0)
