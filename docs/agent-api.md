# PeakCut agent API

Use **Admin → Agent tokens** to issue a separate token for Muse, Rorschach/Dot, Hermes and Codex according to their individual jobs. Each token belongs to one existing PeakCut account and can access only that account's workspace. Bind a token to the account that owns the creators, videos or publishing destinations the agent needs. Otherwise, create a dedicated regular account for the agent's own workspace.

Choose the role, the minimum scopes and an expiry of 1–90 days. Copy the secret on issue and put it in the agent's secret store as `PEAKCUT_TOKEN`. Set `PEAKCUT_URL` to the instance's HTTPS address. Requests include `Authorization: Bearer <token>`. Token secrets are stored as SHA-256 hashes. Revocation and expiry are checked on each request.

| Role | Available scopes |
| --- | --- |
| `viewer` | Explicit workspace read scopes |
| `operator` | Explicit workspace read and write scopes |
| `monitor` | Explicit workspace read scopes plus `server:read` |

All roles require scopes to be selected at issue time. An agent role confers no browser or dashboard access. Admins can revoke each token independently. Token activity shows request method, route template, timestamp and HTTP status. Query strings, bodies, credentials and raw path parameters are excluded. The dashboard shows the latest 50 audit events. Requests denied before token identification and requests rejected by the rate limiter are excluded from the agent activity table.

## Supported operations

Use the exact paths below and substitute existing IDs where indicated. Send JSON with `Content-Type: application/json` except for the upload operations.

| Scope | Method and path | Use |
| --- | --- | --- |
| `creators:read` | `GET /api/creators`, `GET /api/creators/{cid}/avatar` | Streamers, channels and recording status |
| `creators:write` | `POST /api/creators`, `PUT /api/creators/{cid}` | Create or edit a streamer, e.g. `{"name":"Streamer","channels":{"twitch":"https://www.twitch.tv/example"}}`. `auto_watch` also requires `recordings:write`. Publishing policies and campaign selection require `publishing:write`. |
| `creators:delete` | `DELETE /api/creators/{cid}?keep_videos=1` | Remove an idle streamer and retain its videos and clips |
| `recordings:read` | `GET /api/recordings` | Active and historical live recording jobs |
| `recordings:write` | `POST /api/creators/{cid}/live`, `POST /api/live/{jid}/stop` | Start with an optional channel or stop with optional `{"auto":"skip"}` or `{"auto":"off"}` |
| `jobs:read` | `GET /api/jobs`, `GET /api/jobs/{jid}` | Poll status and read generated clip metadata, scores and review results where available |
| `jobs:write` | `POST /api/jobs`, `POST /api/jobs/{jid}/cancel`, `POST /api/jobs/{jid}/clip-anyway` | Queue a video with `url`, optional `creator` and `options`, cancel it, or request a fallback clip |
| `jobs:write` | `POST /api/upload`, `POST /api/upload/start`, `PUT /api/upload/{upid}/{n}`, `POST /api/upload/{upid}/finish`, `DELETE /api/upload/{upid}` | Multipart upload with `file`, optional JSON `options` and `creator`; or upload in numbered binary parts |
| `clips:read` | `GET /media/{jid}/{name}` | Review clip video or cover by the file name returned with the job. Supports range requests. |
| `clips:write` | `POST /api/live/{jid}/clip`, `POST /api/jobs/{jid}/clips/{cid}/render`, `PUT /api/jobs/{jid}/clips/{cid}/text`, `PATCH /api/jobs/{jid}/clips/{cid}`, `POST /api/jobs/{jid}/clips/{cid}/write`, `POST /api/jobs/{jid}/clips/{cid}/copy` | Request a live clip, edit title or description, regenerate text, rerender or copy a clip |
| `publishing:read` | `GET /api/accounts`, `GET /api/overview`, `GET /api/schedule?start=…&end=…` | List connected destinations and planned posts. Schedule bounds are Unix seconds. |
| `publishing:write` | `POST /api/posts`, `POST /api/posts/{pid}/move`, `POST /api/posts/{pid}/{action}` | Enqueue using `job`, `clip`, destination `accounts` and optional `at` or `now`; move using `at`; invoke `cancel`, `retry` or `now` on a post |
| `resources:read` | `GET /api/resources`, `GET /api/usage` | Workspace storage, recordings, jobs, clips and AI usage |
| `settings:read` | `GET /api/settings`, `GET /api/templates` | Workspace preferences, redacted alert settings and clip templates |
| `settings:write` | `PUT /api/settings`, `POST /api/templates`, `PUT /api/templates/{tid}`, `POST /api/templates/{tid}/default` | Templates and `digest_hour`; changes to `paused` or `day_limit` also need `publishing:write` |
| `server:read` | `GET /api/server/resources` | Shared CPU, free RAM and disk, queue depth and runtime worker/recording limits |

For uploads in parts, send `name`, `size` in bytes and optional `options` and `creator` to `/api/upload/start`. Use the returned upload ID and part size. Send raw bodies with `Content-Type: application/octet-stream`, starting at index zero. Call `/finish` after every part succeeds.

Publishing uses destinations connected through a browser session. A recording or job can feed existing workspace automation, including configured auto-publishing. Grant operational scopes on a shared workspace only when the agent may trigger those existing workflows. Instance provisioning, credentials, storage moves, updater and account-management routes require their existing operator or dashboard access.

```sh
curl --fail-with-body -sS \
  -H "Authorization: Bearer ${PEAKCUT_TOKEN}" \
  "${PEAKCUT_URL}/api/jobs"
```

- **401** means the token is invalid, expired, revoked or its account is unavailable.
- **403** means the operation requires a different scope or credential.
- **404** may mean the object is absent from the token's workspace.
- **429** means the request limit has been reached. Honor `Retry-After` when present. The agent gate allows up to 120 requests per token per minute and 600 bearer requests per visitor address per minute. Login and workflow endpoints also have their own limits.

Rotate by issuing a replacement, updating the agent's secret and revoking the previous token. Keep credentials in headers and exclude authorization headers from application logs, proxy logs and agent transcripts.
