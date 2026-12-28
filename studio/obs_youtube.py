"""The opt-in YouTube adapter for the OBS Library.

It uses only the signed-in owner's connected PeakCut YouTube account (never a separate uploader token),
keeps uploads private, streams resumable uploads in bounded chunks, and refuses to guess when a request
could have reached YouTube but its outcome is unknown. All network calls are plain httpx calls with
follow_redirects=False so tests can stand in for the HTTP layer without touching YouTube.
"""
import datetime as dt
import math
import re
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from . import accounts, ctx

API = "https://www.googleapis.com/youtube/v3"
UPLOAD_API = "https://www.googleapis.com/upload/youtube/v3/videos"
TOKEN_URL = "https://oauth2.googleapis.com/token"

UPLOAD_CHUNK = 8 * 1024 * 1024          # bounded piece size; never read a long recording into memory at once
API_TIMEOUT = 30
UPLOAD_TIMEOUT = 120                    # one bounded request per chunk
MIN_SCHEDULE_LEAD = 30 * 60             # checked again right before videos.update
MAX_PLAYLIST_PAGES = 20                 # at most 1,000 uploads checked for slot conflicts
MAX_PLAYLIST_VIDEOS = 1000
OFFICIAL_UPLOAD_HOSTS = {"www.googleapis.com", "youtube.googleapis.com"}
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
WRITABLE_STATUS = ("embeddable", "license", "publicStatsViewable", "selfDeclaredMadeForKids",
                   "containsSyntheticMedia")


class AdapterError(RuntimeError):
    pass


def _now() -> float:
    return time.time()


def _request(method: str, url: str, what: str, **kw):
    kw.setdefault("follow_redirects", False)
    try:
        return getattr(httpx, method)(url, **kw)
    except AdapterError:
        raise
    except Exception:  # noqa: BLE001 - never show a token, URL or raw transport error to the page
        raise AdapterError(f"{what} could not reach YouTube.") from None


def _header(resp, name: str) -> str:
    headers = getattr(resp, "headers", None) or {}
    try:
        got = headers.get(name)
        if got is None:
            got = headers.get(name.lower())
        if got is not None:
            return str(got)
    except Exception:  # noqa: BLE001
        pass
    want = name.lower()
    try:
        for k, v in headers.items():
            if str(k).lower() == want:
                return str(v)
    except Exception:  # noqa: BLE001
        pass
    return ""


def _json(resp, what: str) -> dict:
    if getattr(resp, "status_code", 0) not in (200, 201):
        raise AdapterError(f"{what} failed ({getattr(resp, 'status_code', 'no answer')}).")
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001
        raise AdapterError(f"{what} returned an unreadable answer.") from None
    if not isinstance(data, dict):
        raise AdapterError(f"{what} returned an unexpected answer.")
    return data


def _parse_time(value) -> float:
    text = str(value or "").strip()
    if not text:
        raise ValueError("empty time")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    got = dt.datetime.fromisoformat(text)
    if got.tzinfo is None:
        got = got.replace(tzinfo=dt.timezone.utc)
    return got.timestamp()


def _utc_iso(t: float) -> str:
    got = dt.datetime.fromtimestamp(float(t), dt.timezone.utc).replace(microsecond=0)
    return got.isoformat(timespec="seconds").replace("+00:00", "Z")


def _safe_upload_location(value) -> str:
    """Only an HTTPS upload session address on an official Google API host may receive the bearer token."""
    text = str(value or "").strip()
    if not text:
        raise AdapterError("YouTube did not return an upload address. Nothing was uploaded.")
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        raise AdapterError("YouTube returned an invalid upload address. Nothing was uploaded.") from None
    host = (parts.hostname or "").lower()
    if (parts.scheme != "https" or host not in OFFICIAL_UPLOAD_HOSTS or port not in (None, 443)
            or parts.username is not None or parts.password is not None
            or parts.path.rstrip("/") != "/upload/youtube/v3/videos" or parts.fragment):
        raise AdapterError("YouTube returned an unexpected upload address. Nothing was uploaded.")
    return text


def _range_ends(resp) -> int | None:
    raw = _header(resp, "Range")
    m = re.fullmatch(r"\s*bytes=0-(\d+)\s*", raw or "")
    return int(m.group(1)) if m else None


def _validate_video_id(value) -> str:
    vid = str(value or "").strip()
    if not VIDEO_ID.fullmatch(vid):
        raise AdapterError("YouTube did not return a valid video id. Check YouTube Studio; do not upload again.")
    return vid


def _status_accepted(status: dict) -> tuple:
    if not isinstance(status, dict):
        return False, "YouTube did not return the video's status."
    upload_status = status.get("uploadStatus")
    if upload_status not in ("uploaded", "processed"):
        return False, "YouTube has not accepted this video (its upload status is not uploaded or processed)."
    if status.get("failureReason") or status.get("rejectionReason"):
        return False, "YouTube reported that this video failed or was rejected."
    details = status.get("processingDetails")
    if isinstance(details, dict):
        proc = details.get("processingStatus")
        if proc is not None and proc not in ("processing", "succeeded"):
            return False, "YouTube reported that processing this video failed."
    return True, ""


class YouTubeAdapter:
    """Real adapter fed a connected PeakCut account and the configured immutable channel id."""

    def __init__(self, account: dict, channel: str):
        self.account = account
        self.channel = str(channel or "")
        if not self.channel:
            raise AdapterError("No YouTube channel id is configured.")
        if not isinstance(account, dict) or account.get("platform") != "youtube":
            raise AdapterError("The connected account is not a YouTube account.")
        if account.get("id") != "yt_" + self.channel:
            raise AdapterError("The connected account does not match the allow-listed channel.")
        if account.get("provider", "youtube") != "youtube":
            raise AdapterError("The connected account is not a YouTube provider account.")

    # ---------------------------------------------------------------- sign-in and channel
    def _token(self) -> str:
        acc = self.account
        if acc.get("access_token") and float(acc.get("expires") or 0) > _now():
            return str(acc["access_token"])
        refresh = str(acc.get("refresh_token") or "")
        if not refresh:
            raise AdapterError("The connected YouTube account has no long-lived sign-in. Reconnect it.")
        client_id, client_secret = accounts.app_keys("google")
        if not client_id or not client_secret:
            raise AdapterError("Google sign-in is not set up on this server.")
        resp = _request("post", TOKEN_URL, "Refreshing the YouTube sign-in", data={
            "client_id": client_id, "client_secret": client_secret, "refresh_token": refresh,
            "grant_type": "refresh_token"}, timeout=API_TIMEOUT)
        data = _json(resp, "Refreshing the YouTube sign-in")
        token = str(data.get("access_token") or "")
        if not token:
            raise AdapterError("Google did not return a renewed YouTube sign-in.")
        acc["access_token"] = token
        acc["expires"] = _now() + int(data.get("expires_in") or 3600) - 60
        if data.get("refresh_token"):
            acc["refresh_token"] = str(data["refresh_token"])
        if ctx.uid_or_none():
            accounts._put(acc)
        return token

    def _auth(self, token=None) -> dict:
        return {"Authorization": f"Bearer {token or self._token()}"}

    def _channel_item(self) -> dict:
        if self.channel != str(self.account.get("id") or "").removeprefix("yt_"):
            raise AdapterError("The configured channel does not match the connected account.")
        resp = _request("get", f"{API}/channels", "Checking the YouTube channel",
                        params={"part": "snippet,contentDetails", "mine": "true"},
                        headers=self._auth(), timeout=API_TIMEOUT)
        data = _json(resp, "Checking the YouTube channel")
        items = data.get("items")
        if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
            raise AdapterError("YouTube did not return exactly one channel for this account.")
        item = items[0]
        if str(item.get("id") or "") != self.channel:
            raise AdapterError("The connected YouTube account is not the allow-listed channel.")
        return item

    def _uploads_playlist(self, item: dict) -> str:
        details = item.get("contentDetails") if isinstance(item, dict) else {}
        related = details.get("relatedPlaylists") if isinstance(details, dict) else {}
        uploads = related.get("uploads") if isinstance(related, dict) else ""
        if not isinstance(uploads, str) or not uploads.strip():
            raise AdapterError("YouTube did not return the channel's uploads playlist.")
        return uploads.strip()

    # ---------------------------------------------------------------- upload
    def upload_private(self, channel, path, title, description, tags, privacy="private", made_for_kids=None):
        if str(channel or "") != self.channel:
            raise AdapterError("Uploads are only allowed to the allow-listed channel.")
        if privacy != "private":
            raise AdapterError("Only a private upload is allowed.")
        if not isinstance(made_for_kids, bool):
            raise AdapterError("The audience must be confirmed explicitly; it is never guessed.")
        file_path = Path(path)
        try:
            st = file_path.stat()
        except OSError:
            raise AdapterError("The clip file could not be read.") from None
        if not file_path.is_file() or st.st_size <= 0:
            raise AdapterError("The clip file is empty or not readable.")
        size = int(st.st_size)
        self._channel_item()             # immutable channel check happens before any upload starts

        clean_title = re.sub(r"[<>]", "", str(title or "")).strip()[:100] or "Short"
        clean_desc = re.sub(r"[<>]", "", str(description or ""))[:4900]
        clean_tags = [re.sub(r"[<>]", "", str(t))[:40] for t in (tags or []) if str(t).strip()][:15]
        meta = {
            "snippet": {"title": clean_title, "description": clean_desc, "tags": clean_tags, "categoryId": "20"},
            "status": {"privacyStatus": "private", "selfDeclaredMadeForKids": made_for_kids,
                       "embeddable": True, "publicStatsViewable": True, "license": "youtube",
                       "containsSyntheticMedia": False},
        }
        init = _request("post", UPLOAD_API, "Starting the YouTube upload",
                        params={"uploadType": "resumable", "part": "snippet,status"}, json=meta,
                        headers={"Authorization": f"Bearer {self._token()}",
                                 "Content-Type": "application/json",
                                 "X-Upload-Content-Type": "video/mp4",
                                 "X-Upload-Content-Length": str(size)},
                        timeout=60)
        if getattr(init, "status_code", 0) not in (200, 201):
            raise AdapterError(f"Starting the YouTube upload failed ({getattr(init, 'status_code', 'no answer')}). "
                               "Nothing was uploaded.")
        location = _safe_upload_location(_header(init, "Location"))

        started = 0
        with file_path.open("rb") as source:
            while started < size:
                want = min(UPLOAD_CHUNK, size - started)
                chunk = source.read(want)
                if len(chunk) != want:
                    raise AdapterError("The clip changed while it was being uploaded. Check YouTube Studio; "
                                       "do not upload again.")
                end = started + len(chunk) - 1
                headers = {"Authorization": f"Bearer {self._token()}", "Content-Type": "video/mp4",
                           "Content-Length": str(len(chunk)),
                           "Content-Range": f"bytes {started}-{end}/{size}"}
                try:
                    resp = httpx.put(location, content=chunk, headers=headers, timeout=UPLOAD_TIMEOUT,
                                     follow_redirects=False)
                except Exception:  # noqa: BLE001 - the outcome is unknown: never retry or re-upload
                    raise AdapterError("The upload was interrupted. Check YouTube Studio; do not upload again.") from None
                code = getattr(resp, "status_code", 0)
                if code == 308:             # Resume Incomplete is the expected "more pieces" answer, not a redirect
                    if end == size - 1:
                        raise AdapterError("YouTube did not confirm the last piece of the upload. "
                                           "Check YouTube Studio; do not upload again.")
                    if _range_ends(resp) != end:
                        raise AdapterError("YouTube did not confirm the uploaded piece. "
                                           "Check YouTube Studio; do not upload again.")
                    started = end + 1
                    continue
                if 300 <= code < 400:
                    raise AdapterError("YouTube tried to redirect the upload. It was stopped without sending the "
                                       "sign-in to another address. Check YouTube Studio; do not upload again.")
                if code in (200, 201):
                    if end != size - 1:
                        raise AdapterError("YouTube ended the upload before the whole clip was sent. "
                                           "Check YouTube Studio; do not upload again.")
                    data = _json(resp, "Finishing the YouTube upload")
                    return _validate_video_id(data.get("id"))
                raise AdapterError(f"The YouTube upload failed ({code}). Check YouTube Studio; do not upload again.")
        raise AdapterError("The YouTube upload ended without a video id. Check YouTube Studio; do not upload again.")

    # ---------------------------------------------------------------- read-back
    def _video(self, video_id: str, parts: str) -> dict | None:
        vid = _validate_video_id(video_id)
        resp = _request("get", f"{API}/videos", "Reading the YouTube video back",
                        params={"part": parts, "id": vid}, headers=self._auth(), timeout=API_TIMEOUT)
        data = _json(resp, "Reading the YouTube video back")
        items = data.get("items")
        if not isinstance(items, list):
            raise AdapterError("YouTube returned an unexpected video read-back.")
        matches = [it for it in items if isinstance(it, dict) and str(it.get("id") or "") == vid]
        if len(items) != 1 or len(matches) != 1:
            return None
        return matches[0]

    def verify(self, video_id, channel, title=None, privacy="private", publish_at=None):
        vid = str(video_id or "").strip()
        channel = str(channel or "")
        if channel != self.channel:
            return {"ok": False, "why": "The video channel does not match the allow-listed channel."}
        if privacy != "private":
            return {"ok": False, "why": "Only a private video can be verified here."}
        if not VIDEO_ID.fullmatch(vid):
            return {"ok": False, "why": "That video id is not valid."}
        item = self._video(vid, "snippet,status,processingDetails")
        if not item:
            return {"ok": False, "why": "YouTube did not return that video."}
        if str(item.get("id") or "") != vid:
            return {"ok": False, "why": "YouTube returned a different video id."}
        snippet = item.get("snippet") if isinstance(item.get("snippet"), dict) else {}
        if str(snippet.get("channelId") or "") != self.channel:
            return {"ok": False, "why": "The video is not on the allow-listed channel."}
        status = item.get("status") if isinstance(item.get("status"), dict) else {}
        if status.get("privacyStatus") != "private":
            return {"ok": False, "why": "The video is not private."}
        got_publish = status.get("publishAt")
        if publish_at is None:
            if got_publish:
                return {"ok": False, "why": "The video already has a schedule; a new private upload must not."}
        else:
            if not got_publish:
                return {"ok": False, "why": "YouTube did not show the requested schedule time."}
            try:
                got_at = _parse_time(got_publish)
                want_at = float(publish_at)
            except (TypeError, ValueError):
                return {"ok": False, "why": "YouTube returned an unreadable schedule time."}
            if not math.isfinite(want_at) or abs(got_at - want_at) > 1.5:
                return {"ok": False, "why": "YouTube showed a different schedule time."}
        ok, why = _status_accepted(status)
        if not ok:
            return {"ok": False, "why": why}
        return {"ok": True, "id": vid, "channel": self.channel, "privacy": "private",
                "publish_at": _parse_time(got_publish) if got_publish else None,
                "upload_status": status.get("uploadStatus"),
                "processing_status": ((status.get("processingDetails") or {}).get("processingStatus")
                                      if isinstance(status.get("processingDetails"), dict) else None)}

    # ---------------------------------------------------------------- schedule (separate action)
    def schedule(self, video_id, publish_at):
        vid = _validate_video_id(video_id)
        try:
            at = float(publish_at)
        except (TypeError, ValueError):
            raise AdapterError("That schedule time is not valid.") from None
        if not math.isfinite(at):
            raise AdapterError("That schedule time is not valid.")
        if at < _now() + MIN_SCHEDULE_LEAD:
            raise AdapterError("A schedule must be at least 30 minutes from now. Nothing was scheduled.")
        item = self._video(vid, "snippet,status")
        if not item:
            raise AdapterError("That uploaded video is not on YouTube. Nothing was scheduled.")
        snippet = item.get("snippet") if isinstance(item.get("snippet"), dict) else {}
        if str(snippet.get("channelId") or "") != self.channel:
            raise AdapterError("That video is not on the allow-listed channel. Nothing was scheduled.")
        status = item.get("status") if isinstance(item.get("status"), dict) else {}
        if status.get("privacyStatus") != "private":
            raise AdapterError("Only a stored private video may be scheduled. Nothing was scheduled.")
        if status.get("publishAt"):
            raise AdapterError("That video already has a schedule. Nothing was replaced.")
        ok, why = _status_accepted(status)
        if not ok:
            raise AdapterError(why + " Nothing was scheduled.")
        new_status = {k: status[k] for k in WRITABLE_STATUS if k in status and status[k] is not None}
        new_status.update(privacyStatus="private", publishAt=_utc_iso(at))
        token = self._token()
        # Check the clock again immediately before the request that changes the schedule.
        if at < _now() + MIN_SCHEDULE_LEAD:
            raise AdapterError("A schedule must be at least 30 minutes from now. Nothing was scheduled.")
        resp = _request("put", f"{API}/videos", "Setting the YouTube schedule",
                        params={"part": "status"}, json={"id": vid, "status": new_status},
                        headers={**self._auth(token), "Content-Type": "application/json"}, timeout=60)
        if getattr(resp, "status_code", 0) not in (200, 201):
            raise AdapterError(f"Setting the YouTube schedule failed ({getattr(resp, 'status_code', 'no answer')}). "
                               "Check YouTube Studio; do not try again.")
        return True

    # ---------------------------------------------------------------- slot availability
    def remote_slots(self, channel):
        if str(channel or "") != self.channel:
            raise AdapterError("The channel does not match the allow-listed channel.")
        uploads = self._uploads_playlist(self._channel_item())
        video_ids, seen_ids, seen_tokens = [], set(), set()
        page_token, pages, raw_rows = None, 0, 0
        while True:
            if pages >= MAX_PLAYLIST_PAGES:
                raise AdapterError("Too many uploads to check for a free slot safely; nothing was scheduled.")
            params = {"part": "snippet,contentDetails", "playlistId": uploads, "maxResults": "50"}
            if page_token:
                params["pageToken"] = page_token
            resp = _request("get", f"{API}/playlistItems", "Reading the channel's uploads playlist",
                            params=params, headers=self._auth(), timeout=API_TIMEOUT)
            data = _json(resp, "Reading the channel's uploads playlist")
            pages += 1
            items = data.get("items")
            if not isinstance(items, list):
                raise AdapterError("YouTube returned an unexpected uploads playlist answer.")
            for it in items:
                raw_rows += 1
                if not isinstance(it, dict):
                    raise AdapterError("YouTube returned an incomplete uploads list.")
                vid = (((it.get("contentDetails") or {}).get("videoId")
                        if isinstance(it.get("contentDetails"), dict) else None)
                       or ((((it.get("snippet") or {}).get("resourceId") or {}).get("videoId"))
                           if isinstance(it.get("snippet"), dict) else None))
                if not vid or not VIDEO_ID.fullmatch(str(vid)):
                    raise AdapterError("YouTube returned an incomplete uploads list.")
                vid = str(vid)
                if vid not in seen_ids:
                    seen_ids.add(vid)
                    video_ids.append(vid)
                if len(video_ids) > MAX_PLAYLIST_VIDEOS:
                    raise AdapterError("Too many uploads to check for a free slot safely; nothing was scheduled.")
            page_info = data.get("pageInfo")
            if isinstance(page_info, dict) and isinstance(page_info.get("totalResults"), int):
                if page_info["totalResults"] > raw_rows and not data.get("nextPageToken"):
                    raise AdapterError("YouTube's uploads playlist was incomplete; nothing was scheduled.")
                if page_info["totalResults"] > MAX_PLAYLIST_VIDEOS:
                    raise AdapterError("Too many uploads to check for a free slot safely; nothing was scheduled.")
            token = data.get("nextPageToken")
            if not token:
                break
            token = str(token)
            if token in seen_tokens:
                raise AdapterError("YouTube repeated a playlist page; nothing was scheduled.")
            seen_tokens.add(token)
            page_token = token
        slots = []
        for i in range(0, len(video_ids), 50):
            batch = video_ids[i:i + 50]
            resp = _request("get", f"{API}/videos", "Reading scheduled YouTube slots",
                            params={"part": "status", "id": ",".join(batch)},
                            headers=self._auth(), timeout=API_TIMEOUT)
            data = _json(resp, "Reading scheduled YouTube slots")
            items = data.get("items")
            if not isinstance(items, list):
                raise AdapterError("YouTube returned an incomplete list of videos; nothing was scheduled.")
            got_ids = set()
            for it in items:
                if not isinstance(it, dict) or not it.get("id"):
                    raise AdapterError("YouTube returned an incomplete list of videos; nothing was scheduled.")
                vid = str(it["id"])
                if vid not in batch:
                    continue
                got_ids.add(vid)
                status = it.get("status") if isinstance(it.get("status"), dict) else {}
                publish_at = status.get("publishAt")
                if publish_at:
                    try:
                        slots.append(_parse_time(publish_at))
                    except (TypeError, ValueError):
                        raise AdapterError("YouTube returned an unreadable schedule time; nothing was scheduled.") from None
            if got_ids != set(batch):
                raise AdapterError("YouTube's uploads list was incomplete while checking slots; nothing was scheduled.")
        return sorted(slots)
