# OBS Library (optional, admin only, off by default)

This is one vertical feature in PeakCut: finished OBS `.mkv` recordings are listed from a fixed
server folder, turned into one clean long video, transcribed from the mic track, given an editable
game label, and used to make Shorts through PeakCut's ordinary job/render/editor pipeline. It is not
a second media engine.

Everything is **off by default**. With `PEAKCUT_OBS_LIBRARY` unset the existing menu, jobs, routes
and tests behave exactly as before. No OBS code runs on a list or on a timer.

## What is in this build

| Part | State |
|---|---|
| Admin-only gate, off by default, fail closed | Done |
| Signed-in admin + accounts on + confirmed email | Done; an agent token, unconfirmed account, non-admin, or `PEAKCUT_ACCOUNTS=0` gets **404** |
| Fixed recording root, opaque stable ids, no client paths | Done |
| Finalized listing: regular non-symlink `.mkv`, settle window, cached ffprobe, bounded pages | Done |
| No per-poll all-file probing | Done: probe result cached by file identity; only a few new files checked per listing |
| Track validation, order shown (1 game, 2 mic), preview original | Done |
| One heavy worker using PeakCut's load/disk/records/render/upload guards, 2-CPU ffmpeg cap | Done |
| Mic-only normalization + local ASR with real word timestamps + SRT/TXT | Done |
| Game + mic mix, H.264 stream copy, verified AAC stereo, no burnt-in subtitles | Done |
| Explicit game-only option for a silent/no mic; silent mic otherwise refused | Done |
| Atomic publish to app-owned folder; original read-only; idempotent retry; no overwrite on restart | Done |
| No automatic scan that runs ffmpeg | Done |
| Detect Game: explicit consent, few previewed frames, capability gating, local evidence fallback | Done |
| Platform and game fields, `unknown` when unsure, suggestion never auto-applied, manual label wins | Done |
| Shorts from processed MP4 through `jobs` + `render`, cached mic words (no re-transcription of the mix) | Done |
| Hand-cut Shorts when there is no useful dialogue; deduplicated actions; no auto-post | Done |
| Real YouTube Private upload / Schedule adapter | Implemented behind opt-in mode + uploads flag + owner allowlist; tested only against mocked HTTP |
| Upload path logic: allow-listed channel, second opt-in, server confirmation, persistent ledger, read-back, UTC/WIB, slot conflicts | Implemented; real adapter uses the owner's connected PeakCut account + refresh |
| YouTube audience confirmation | Required explicitly (checkbox + server boolean); never guessed; uploads always Private |
| Media serving | Uses opened-descriptor identity check before serving (addresses FileResponse path TOCTOU) |
| Existing Shorts scheduler/campaign code | Untouched |
| Docs, Compose override example, synthetic tests, desktop/mobile click-through | Done |

### Known limitations / not claimed

- **No live YouTube call was made in this build.** The real adapter is implemented and opt-in:
  it stays disabled unless `PEAKCUT_OBS_UPLOAD_MODE=youtube`, `PEAKCUT_OBS_UPLOADS=1`,
  `PEAKCUT_OBS_OWNER_IDS` includes the signed-in owner, and `PEAKCUT_OBS_YT_CHANNEL` is the exact
  immutable channel id. Every HTTP shape, chunked upload, redirect refusal, channel mismatch,
  read-back, schedule, and slot scan check passed against mocked HTTP stand-ins only. A real live
  validation on the staging copy with the Se7en channel remains required before production use.
- **A real upload can still fail ambiguously** (network loss mid-request). The ledger then marks the
  action `uncertain` and refuses any retry so a second video is never created; check YouTube Studio
  by hand. There is no automatic resume after ambiguity or restart.
- **Uploads use bounded resumable chunks** (8 MiB, 120 s per chunk) instead of reading a long file
  into memory. No real multi-hour upload was attempted here; the long-file test used a synthetic
  file just over one chunk size.
- **Slot availability scans at most 20 playlist pages / 1,000 uploads.** If coverage cannot be
  proven complete (error, incomplete page/video list, repeated page token, or more pages), the
  check fails closed and scheduling is refused.
- **OBS processing does not auto-resume after a restart.** An interrupted job is left stopped and
  nothing is republished; pressing Process again reuses a fully finished result or fails closed if
  a different result already exists. No duplicate output is ever written.
- **Preview tests are only for recordings up to 10 minutes.** Longer recordings can be processed
  explicitly; that path was not exercised with real multi-hour footage here (only synthetic short
  clips were tested).
- **Local OCR is optional.** It uses the system `tesseract` if present; nothing new is bundled.
  Without it the local suggestion comes from the file name and manual input.
- **ASR thread count** follows PeakCut's existing speech settings (`PEAKCUT_ASR_THREADS`); every
  ffmpeg call for OBS work is pinned to 2 threads and 1 filter thread. One OBS job runs at a time
  and none starts while a PeakCut video, live recording, upload, or peak load is in progress.
- **The AI vision path is capability-gated.** Only providers/models clearly able to look at pictures
  are allowed; anything uncertain falls back to the local editable suggestion. In this session only
  the stubbed detector and a synthetic title card were tested; no real AI call was made.
- **Only configured owner accounts see the OBS namespace.** All OBS state remains app-owned under
  `data/obs`; the allowlist is explicit and empty/unset fails closed even for another admin or an
  agent token. Another admin gets 404 on every page, API, and media route.
- **Only immediate children of the configured root are listed.** Subfolders are intentionally
  ignored.

## Security model

- OBS mic ASR always stays local. OBS clip making never sends raw audio or video to AI. By default a hand-cut clip uses original-language captions with no AI requests; AI moment selection/translation and metadata need an explicit per-job opt-in for sending mic transcript **text**. The ordinary clip publisher cannot post OBS clips; only the separately confirmed OBS uploader may be used.

- Gate helper `_obs_admin` before every page/API route, including all media reads. `obs.enabled_for`
  requires all of: `PEAKCUT_OBS_LIBRARY=1`, `PEAKCUT_ACCOUNTS=1`, the signed-in user's id in the
  configured `PEAKCUT_OBS_OWNER_IDS` allowlist (unset = closed, even for another admin), a signed-in
  admin, a confirmed email, no agent token, and an existing absolute `PEAKCUT_OBS_ROOT`. Failure
  returns 404 (nothing to discover).
- Browsers only send an opaque 32-hex id, scoped to this install by a random key in `data/obs`.
  The server re-scans the fixed root, checks the id, rejects symlinks/subfolders/non-MKV, and
  compares `(device, inode, size, mtime_ns)` before work and again before publishing.
- Media responses open the file once with `O_NOFOLLOW`-where-available, verify the opened
  descriptor's `(device, inode, size, mtime_ns)` and serve that same descriptor, so replacing the
  path after a check cannot swap what is served. This covers the original source, processed video,
  and transcripts.
- Originals are only read by ffprobe/ffmpeg. Nothing ever opens them for writing, moves, or deletes
  them. Output is written in a same-filesystem temporary folder and renamed into place atomically;
  an existing result is never overwritten.
- Errors shown to the browser are scrubbed of server paths and truncated.
- No client-supplied source path, channel, account, audience, or file exists in the OBS API.
  Confirmation tokens bind the server-side short file hash and explicit audience; Shorts use the
  processed output path chosen by the server.
- Uploads/schedules require all of: `PEAKCUT_OBS_OWNER_IDS` owner context, `PEAKCUT_OBS_UPLOADS=1`,
  `PEAKCUT_OBS_UPLOAD_MODE=youtube` (default `disabled`), a connected PeakCut account whose provider
  is exactly `youtube` and whose id is `yt_<PEAKCUT_OBS_YT_CHANNEL>`, per-action server
  confirmation, and (for upload) an explicit audience checkbox. The adapter verifies
  `channels.list mine=true` returns the expected immutable channel id before upload and refuses an
  unexpected resumable `Location`, redirect, or channel mismatch without sending the token
  elsewhere. The audience is stored as explicit `selfDeclaredMadeForKids`; nothing here sets
  `public`.
- Scheduling is a separate `videos.update part=status` only for a stored uploaded video whose
  read-back is private and on the allow-listed channel; it refuses an existing schedule, checks the
  minimum 30-minute lead again right before the request, and sends `privacyStatus=private` with
  `publishAt` while preserving writable status flags.
- Remote slot availability follows the channel's authoritative uploads playlist in bounded pages
  (max 20 pages / 1,000 videos), reads `status.publishAt`, and fails closed on any error or
  incomplete coverage; local PeakCut queue times and OBS ledger slots are also treated as taken.

## Future opt-in Compose override (not active)

Do not add this to the shipped `docker-compose.yml`. Use it as a separate override only after the
manual rollout gates below. It mounts **exactly** `/media/data/OBS/recording` read-only at
`/obs-in`; output goes to the app's own data folder or a separately scoped `/obs-out`. There is no
Docker socket, no host command RPC, no extra published port, and no broad mount.

```yaml
# docker-compose.obs.yml (example only; pass with -f docker-compose.yml -f docker-compose.obs.yml)
services:
  peakcut:
    environment:
      PEAKCUT_OBS_LIBRARY: "1"
      PEAKCUT_OBS_OWNER_IDS: "u_replace_with_owner_user_id"  # required; unset closes the library
      PEAKCUT_OBS_ROOT: /obs-in
      # Optional, separately scoped writable output:
      # PEAKCUT_OBS_OUT: /obs-out
      PEAKCUT_OBS_LANG: id
      PEAKCUT_OBS_CPU_THREADS: "2"
      PEAKCUT_OBS_GAME_AI: "0"       # turn on only after reviewing consent and the provider
      PEAKCUT_OBS_UPLOADS: "0"       # keep 0 until the mocked-only adapter is live-validated on staging
      PEAKCUT_OBS_UPLOAD_MODE: "disabled" # default disabled; only "youtube" opts in after review
      # PEAKCUT_OBS_YT_CHANNEL: "UC..." # exact immutable Se7en channel id; checked via channels.list mine=true
    volumes:
      - type: bind
        source: /media/data/OBS/recording
        target: /obs-in
        read_only: true
      # Only if PEAKCUT_OBS_OUT=/obs-out:
      # - type: bind
      #   source: /srv/peakcut-obs-out
      #   target: /obs-out
```

Keep `PEAKCUT_ACCOUNTS=1` and use only admin accounts. Do not expose any new route publicly; admin
routes stay behind PeakCut's normal sign-in and the admin gate.

## Manual rollout gates

1. Keep `PEAKCUT_OBS_LIBRARY=0` in production until this branch is reviewed and merged.
2. On a staging copy, set up the override above with a **synthetic** fixture folder first; verify
   list, preview, process, transcript, label, Shorts and mock-only uploads.
3. Confirm no other worker or timer processes `/obs-in`, and that the OBS recording folder is
   mounted read-only.
4. Watch one explicit short test (10 minutes or less) with the real speech model. Check SRT/TXT
   and the mixed MP4 by ear before allowing longer recordings.
5. Keep `PEAKCUT_OBS_GAME_AI=0`, `PEAKCUT_OBS_UPLOADS=0` and `PEAKCUT_OBS_UPLOAD_MODE=disabled`
   until the mocked adapter is live-validated on staging. Do not enable real uploads from this
   build without that review.
6. Roll back by setting `PEAKCUT_OBS_LIBRARY=0` (or removing the override): no existing menu or job
   changes, and originals are untouched.

### Remaining live validation (not done in this session)

Before production opt-in, on staging only, with the real Se7en channel and synthetic/short clip:

1. Connect the owner's PeakCut YouTube account; set `PEAKCUT_OBS_OWNER_IDS` to that owner,
   `PEAKCUT_OBS_YT_CHANNEL` to the exact immutable Se7en channel id, `PEAKCUT_OBS_UPLOADS=1`,
   `PEAKCUT_OBS_UPLOAD_MODE=youtube`. Keep `PEAKCUT_OBS_LIBRARY=0` for everyone else; watch the
   server log for any Google API error.
2. Run one explicit private upload of a synthetic/short Short; confirm in YouTube Studio that it is
   Private, has the chosen audience flag, and its title/description/tags match; confirm the ledger
   reaches `verified` only after read-back shows the expected channelId/video id/private/accepted
   processing status.
3. Test token refresh by waiting for/expiring the access token (or reconnecting) and confirm the
   stored PeakCut account updates and the next read-back works.
4. Test a future schedule at least 30 minutes ahead: confirm Studio shows Private with the exact
   publish time and preserved writable flags; confirm a second schedule attempt on the same video
   and a slot collision are refused. Never test by setting public.
5. Test fail-closed paths with the real account where safe: wrong channel account connection,
   missing audience checkbox, uploads/mode flag off, and an intentional interrupted upload. Verify
   the ledger says `uncertain` and retry is refused (check Studio by hand; do not re-upload).
6. Confirm the server never logs tokens or raw provider bodies, and that only the configured owner
   id can open `/obs` or any `/api/obs` / media route (test with a second admin account).

## Tests

Focused tests (not the whole suite; each uses synthetic temp folders and no live network):

```sh
python tests/test_obs.py          # gate/owner allowlist, paths, ffmpeg 2-track smoke, game stub, Shorts,
                                   # mocked upload/schedule, concurrent/ambiguous refusal, descriptor identity
python tests/test_obs_routes.py   # FastAPI owner/other-admin route gate, listing, source, descriptor media, label
python tests/test_obs_youtube.py  # real adapter HTTP shapes mocked, chunked long upload, refresh, wrong
                                   # destination/channel, read-back, schedule lead/flags, bounded slot scan
```

`tests/run.py` includes all three. The processing test makes an 8-second synthetic MKV with synthetic
audio, stubs the speech recognizer, and checks stream layout and original identity. The adapter
tests replace `httpx` with stand-ins only; no network, no real credential/config file, no YouTube
requests, and no personal media were used.

Exact focused test evidence from the final offline run (dead proxy env and mocked HTTP; no live
service was contacted):

- `tests/test_obs.py`: **87 PASS, 0 FAIL** (`All OBS checks passed.`)
- `tests/test_obs_routes.py`: **30 PASS, 0 FAIL** (`All OBS route checks passed.`)
- `tests/test_obs_youtube.py`: **65 PASS, 0 FAIL** (`All OBS YouTube adapter checks passed.`)

Isolated browser click-through was run against a throwaway synthetic server (synthetic MKV only)
with all non-local browser requests blocked: **22/22 checks passed** at desktop 1366×768 and
mobile 390×844 — sign-in, OBS page title/sidebar or hidden mobile sidebar, no horizontal overflow,
synthetic recording listed, detail track roles shown, consent checkbox initially unchecked,
local-only game detection without consent, manual label saved, and no uncaught page errors. The
screenshot is not committed.

## Configuration

See `.env.example` under "OBS Library". Key ones:

- `PEAKCUT_OBS_LIBRARY` (default 0), `PEAKCUT_OBS_OWNER_IDS` (**required owner user id allowlist;
  unset = closed**), `PEAKCUT_OBS_ROOT`, `PEAKCUT_OBS_OUT`
- `PEAKCUT_OBS_SETTLE` (default 300 s, min 60), `PEAKCUT_OBS_TEST_MAX` (default 600 s)
- `PEAKCUT_OBS_LANG` (default `id`), `PEAKCUT_OBS_CPU_THREADS` (default 2),
  `PEAKCUT_OBS_MIN_FREE_GB` (default 3)
- `PEAKCUT_OBS_GAME_AI` (default 0), `PEAKCUT_OBS_UPLOADS` (default 0, separate opt-in),
  `PEAKCUT_OBS_YT_CHANNEL` (immutable channel id), `PEAKCUT_OBS_UPLOAD_MODE` (default `disabled`;
  `youtube` opts into the real adapter after review)

Development and tests must use synthetic fixtures. Never mount or read `/media/data/OBS/recording`
during development.

## Progress log (2026-12-14)

1. Gate + library listing + opaque ids + source preview: done; unit and HTTP route checks pass.
2. Real ffmpeg two-track synthetic processing (mic-only transcript stub, mix, stream-copy, verify,
   atomic publish, idempotent retry, silent-mic refusal, game-only): done.
3. Detect Game consent, capability gating, local fallback, editable/manual label, stub + synthetic
   title-card check: done.
4. Shorts through the ordinary job pipeline (hand-cut and cached-words moment finding), dedupe,
   no re-transcription of the mix: done.
5. Upload ledger/confirmation/allowlist/slot/read-back logic with a fake adapter; real adapter
   left explicitly disabled: done in milestone 1.
6. Owner user-id privacy allowlist (unset closes even for another admin/agent token), audience
   checkbox explicit confirmation, descriptor-identity media serving, and the real opt-in YouTube
   adapter with mocked-HTTP tests: done in milestone 2.
7. Desktop + mobile synthetic browser checks against an offline throwaway server: done in
   milestone 2 (see Tests).
8. Not done / not claimed: live YouTube upload/schedule validation against the real Se7en channel,
   real AI vision call, real multi-hour recording or multi-hour upload run, production Compose
   change, deployment, commit/push/PR.
