# Private PeakCut on the homeserver

## Source audit

Upstream `79221a9` already had password and Google login, email confirmation and recovery, scrypt password hashes, database-backed sessions, and per-account workspaces. Its admin dashboard reported AI consumption and could disable regular users. Admin roles were assigned from the command line. Public signup and first-time Google sign-in could create users whenever accounts were enabled.

The existing JSON routes cover creators, clips, recordings, scheduling and posting. They use the browser session and workspace context. This fork reuses those routes, adds explicit read routes for recordings and resource monitoring, and authorizes bearer requests against a method-and-route allowlist before dispatch. Dashboard credentials and OAuth client secrets stay in their existing stores. [Agent API reference](agent-api.md)

The database upgrade adds `agent_tokens` and `agent_audit`. It uses the existing schema initialization and keeps account IDs and session hashes. Media, configuration files, storage paths, connected platforms and schedules keep their existing layout.

## Review and deployment

1. Review and test the PR on an isolated instance using an empty database or an approved isolated copy. Confirm native sign-in, password recovery, user and token lifecycle, workspace isolation, media and existing publishing callbacks. Keep the current Cloudflare Access policy in place during review and testing.
2. Before an approved rollout, record the deployed image or commit and back up the database, data volume and configuration. Build an image from the approved `homeserver` commit. Preserve the current volume mounts, secrets, Compose overrides and recorder profile. Retain the current CPU, RAM, worker, recording, storage and hardware acceleration settings.
3. Set these variables in the existing homeserver configuration. Keep the current HTTPS URL and TLS setup.

   ```dotenv
   PEAKCUT_ACCOUNTS=1
   PEAKCUT_ALLOW_SIGNUP=0
   PEAKCUT_UPDATE_CHECK=0
   PEAKCUT_UPDATE_BRANCH=homeserver
   ```

4. Keep the origin port on loopback or a private proxy network. The HTTPS reverse proxy must preserve the public host, append or replace `X-Forwarded-For` with the address it saw, and bypass caching for authentication, APIs and private media. With a trusted reverse proxy, use the existing `PEAKCUT_TRUST_PROXY` setting. Confirm that the proxy forwards `Authorization` and redirects public HTTP to HTTPS. Native sessions and agent tokens require no Cloudflare Access headers.
   For an HTTP origin behind an outer TLS terminator, pin the app-facing reverse proxy with
   `PEAKCUT_TRUSTED_PROXY_CIDRS`. If it preserves the outer request's scheme, pin the TLS terminator address
   observed by the reverse proxy with `PEAKCUT_TRUSTED_HTTPS_PEERS`. Use single-host CIDRs when addresses
   are stable. PeakCut requires an unambiguous `X-Forwarded-Proto: https` and, when set, a matching last
   address in `X-Forwarded-For`. Revalidate the addresses after replacing the proxy or tunnel connector.
5. Validate the production TLS and authentication path before changing Cloudflare Access. Confirm the reverse proxy forwards the correct visitor address for throttling. Verify the login and reset flow, session and token revocation, and an agent request using only the bearer header at an isolated validation origin. Recheck that publishing integrations can reach the short-lived signed media URLs they need.
6. If rollback is needed, reselect the previous image and configuration with the same mounts and database. An older build ignores the added tables. Keep the previous access policy available during any rollback.

Closed registration blocks public signup, redirects `/signup` to `/login`, and allows Google sign-in for identities already linked by Google subject. Existing password logins and SMTP-based recovery continue to work. Existing unlinked password accounts use password login and recovery. Native update checks and installation are locked in closed-registration mode, including when a previous `update.json` requested auto-updates. If this server uses an external image updater, exclude the PeakCut images when planning the rollout.

## Account operations

Sign in at `/admin/users`. Admins can create accounts, change another user's role or active status, set a new password, and revoke browser sessions. Account creation treats the administrator as the authority for the account's email. Disabling an account revokes its sessions and agent tokens. Re-enabling it allows a new login and newly issued tokens. A password reset or role change revokes browser sessions. Manage agent credentials separately under **Agent tokens**.

Promote a current account from the server shell if needed. On a new database, the first admin can be created with an interactive password prompt.

```sh
docker compose exec app python -m studio.admin grant owner@example.com
docker compose exec app python -m studio.admin create owner@example.com --admin
```

The user panel shows AI calls and token usage, bytes stored, active recordings, queued and running jobs, clip totals and sessions. Server CPU and free RAM are reported for the shared process and host. Login limits run inside the web process. Keep one application process so all requests share those counters. The separate recorder can still run as configured.

Public paths are limited to authentication entry points, legal pages, static branding/assets, health, and publishing callbacks. Media delivery to external platforms uses signed, time-limited URLs, and Meta webhooks validate platform signatures. The public health endpoint reports availability. The loopback health check can also report active work for maintenance decisions.

## Intel Quick Sync for clip encoding

On an Intel Linux staging host, add `deploy/docker-compose.qsv.yml` to the existing Compose file list. The
overlay builds the image with Intel's iHD media driver and Quick Sync runtime. It exposes one render node to
the app. The recorder uses the same image and retains its existing profile. Speech recognition uses the
existing ASR provider.

The default host device is `/dev/dri/renderD128`. If the Intel render node has a different name, set
`PEAKCUT_QSV_RENDER_DEVICE` in the staging environment. Confirm the node exists before starting the app with
the overlay. Use the base Compose files on a host without an Intel render node.

From an isolated staging checkout with its own `.env`, validate and build the configuration:

```sh
export PEAKCUT_QSV_IMAGE=peakcut-app:qsv-staging
docker compose -p peakcut-qsv-staging -f docker-compose.yml -f deploy/docker-compose.qsv.yml config --quiet
docker compose -p peakcut-qsv-staging -f docker-compose.yml -f deploy/docker-compose.qsv.yml build app
```

Include any staging resource overrides before the Quick Sync overlay in both commands. Run a synthetic encode to
check the hardware before starting PeakCut or attaching its data volumes:

```sh
docker run --rm --network none \
  --device "${PEAKCUT_QSV_RENDER_DEVICE:-/dev/dri/renderD128}:/dev/dri/renderD128" \
  -e LIBVA_DRIVER_NAME=iHD --entrypoint ffmpeg "$PEAKCUT_QSV_IMAGE" \
  -v error -f lavfi -i testsrc2=size=320x180:rate=15:duration=2 \
  -pix_fmt nv12 -c:v h264_qsv -global_quality 23 -preset fast -f null -
```

After deployment to staging, render a clip with subtitles while recording. PeakCut tries `h264_qsv` first
and falls back to `libx264` if the encoder fails. Test this alongside Indonesian transcription to measure
the total CPU load before rollout.

## Indonesian speech recognition

Under **Settings → Speech models**, add **Indonesian**, then select it as the spoken language for a video or creator.
The CLI equivalent is `python -m studio.fetch_model id`. This installs Dolphin Small CTC INT8 for sherpa-onnx.
The download is about 192 MB and takes about 250 MB on disk after extraction. PeakCut verifies the release archive
with SHA-256 before installing it. English is still the default. Each ASR process keeps one copy of the Indonesian
model so it can share CPU with recording and rendering. [Dolphin release documentation](https://k2-fsa.github.io/sherpa/onnx/Dolphin/pretrained.html#sherpa-onnx-dolphin-small-ctc-multi-lang-int8-2025-04-02)

If an earlier build of the fork downloaded Whisper Small, add Indonesian again to install Dolphin into its own folder.
Existing jobs and creators still use the same `id` language code. Their saved transcripts and the earlier model
folder stay on disk.

On a separate ASR worker, add `id` to `PEAKCUT_ASR_LANGS`, build the worker from the same revision and pre-download
the model inside that worker (`docker compose -f deploy/gpu/docker-compose.yml exec asr python -m studio.fetch_model id`).
Install Dolphin on the main instance for fallback when the worker is unavailable or still uses the older model.
Test accuracy and subtitle timing with your own streams in staging.

## Verification

Run `python tests/run.py` for the upstream regression suite plus private-access coverage. Run `python tests/test_private_access.py` for the isolated security suite. The GitHub workflow exercises the security suite against SQLite and PostgreSQL and runs upstream authentication, admin, updater and scheduler regressions.

The design follows OWASP guidance on per-endpoint access checks, HTTPS, audit logging and throttling. [REST Security Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/REST_Security_Cheat_Sheet.html), [Authentication Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Authentication_Cheat_Sheet.html)
