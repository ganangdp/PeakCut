"""Closed signup, account administration and agent credentials against an isolated database."""
import hashlib
import os
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import httpx
import sqlalchemy as sa
from fastapi.testclient import TestClient

data = tempfile.TemporaryDirectory(prefix="pc-private-")
os.environ.update(
    PEAKCUT_DATA=data.name,
    DATABASE_URL=os.environ.get("PEAKCUT_TEST_DATABASE_URL", ""),
    PEAKCUT_ACCOUNTS="1",
    PEAKCUT_ALLOW_SIGNUP="0",
    PEAKCUT_VERIFY_EMAIL="1",
    PEAKCUT_PUBLIC_URL="https://peakcut.example.test",
    PEAKCUT_UPDATE_CHECK="1",
    PEAKCUT_TRUST_PROXY="1",
    PEAKCUT_TRUSTED_PROXY_CIDRS="198.51.100.40/32",
    PEAKCUT_TRUSTED_HTTPS_PEERS="192.0.2.19/32",
    GOOGLE_CLIENT_ID="fixture",
    GOOGLE_CLIENT_SECRET="fixture",
)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from studio import admin, agents, auth, config, ctx, db, jobs, mailer, server, storage, updates

BASE = config.PUBLIC_URL
ORIGIN = {"Origin": BASE}
PASSWORD = "original-test-password"
NEW_PASSWORD = "replacement-test-password"


def check(response, status):
    assert response.status_code == status, (response.request.method, response.request.url.path, response.status_code, response.text[:220])
    return response


def browser():
    return TestClient(server.app, base_url=BASE, follow_redirects=False)


def login(client, email, password=PASSWORD, code=200):
    return check(client.post("/api/auth/login", json={"email": email, "password": password}), code)


def admin_post(path, body=None, status=200):
    return check(owner.post("/api/admin/" + path, json=body or {}, headers=ORIGIN), status)


# Simulate a pre-upgrade database. init() must add its schema while preserving the existing users and credentials.
db.meta.create_all(db.engine, tables=[t for t in db.meta.sorted_tables if t.name not in {"agent_tokens", "agent_audit"}])
original, _ = auth._create("existing@example.test", "Existing", password_hash=auth.checked_password(PASSWORD))
auth.mark_verified(original.id)
google_user, _ = auth._create("google@example.test", "Existing Google", google_sub="known-google-sub")
db.init()
root = admin.create_user("admin@example.test", "Owner", PASSWORD, "admin")
assert root["verified"]
owner, anon, existing = browser(), browser(), browser()
assert check(anon.get("/"), 303).headers["location"] == "/login"
assert check(anon.get("/signup"), 303).headers["location"] == "/login"
assert not check(anon.get("/api/public"), 200).json()["allow_signup"]
assert "/signup" not in check(anon.get("/sitemap.xml"), 200).text
check(anon.post("/api/auth/signup", json={"email": "unknown@example.test", "password": PASSWORD}), 403)
check(anon.post("/api/auth/password", json={"new": NEW_PASSWORD}), 401)
check(anon.post("/api/auth/logout"), 401)
check(anon.get("/api/public/private"), 401)
check(anon.get("/api/resources"), 401)
check(anon.get("/media/x/clip01.mp4"), 401)
check(anon.get("/oauth/youtube/start"), 401)
check(anon.get("/api/admin/users"), 404)
assert check(anon.get("/healthz"), 200).json() == {"ok": True}
assert "strict-transport-security" in check(anon.get("/login"), 200).headers
assert "Secure" in login(existing, original.email).headers["set-cookie"]
login(owner, root["email"])
Path(config.DATA_DIR, "update.json").write_text('{"auto": true}')
assert not updates.ON and not updates.auto_on()
check(owner.put("/api/update/auto", json={"on": True}, headers=ORIGIN), 409)
check(owner.post("/api/update/install", json={}, headers=ORIGIN), 409)
print("PASS private routes, upstream user, HTTPS cookies and updater lock")


def google(client, sub, email):
    start = check(client.get("/auth/google/start"), 307)
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    info = {"sub": sub, "email": email, "email_verified": True, "name": "Google"}
    with patch.object(auth.httpx, "post", return_value=httpx.Response(200, json={"access_token": "fixture"})), \
         patch.object(auth.httpx, "get", return_value=httpx.Response(200, json=info)):
        return check(client.get("/auth/google/callback", params={"code": "test", "state": state}), 303)


google_browser = browser()
assert google(google_browser, "known-google-sub", "renamed@example.test").headers["location"] == "/app"
assert check(google_browser.get("/api/auth/me"), 200).json()["user"]["id"] == google_user.id
assert google(browser(), "new-sub", "unknown@example.test").headers["location"] == "/login?error=google"
assert google(browser(), "new-sub", original.email).headers["location"] == "/login?error=google"
assert auth.get_user(original.id).google_sub is None
with db.engine.connect() as c:
    assert c.execute(sa.select(sa.func.count()).select_from(db.users)).scalar() == 3
print("PASS Google sign-in works for linked accounts and creates no users")

check(existing.post("/api/admin/users", json={"email": "other@example.test"}, headers=ORIGIN), 404)
check(owner.post("/api/admin/users", json={"email": "other@example.test"}), 403)
check(owner.post("/api/admin/users", json={"email": "other@example.test"}, headers={"Origin": "https://else.example.test"}), 403)
member = admin_post("users", {"email": "member@example.test", "password": PASSWORD}, 201).json()
member_route = "users/" + member["id"] + "/"
assert member["role"] == "user" and member["verified"]
admin_post("users", {"email": member["email"].upper(), "password": PASSWORD}, 400)
admin_post("users/" + root["id"] + "/disabled", {"disabled": True}, 400)
admin_post("users/" + root["id"] + "/role", {"role": "user"}, 400)
member_client = browser()
login(member_client, member["email"])
check(member_client.get("/api/resources"), 200)
admin_post(member_route + "sessions")
check(member_client.get("/api/resources"), 401)
admin_post(member_route + "role", {"role": "admin"})
login(member_client, member["email"])
check(member_client.get("/api/admin/agent-tokens"), 200)
admin_post(member_route + "role", {"role": "user"})
check(member_client.get("/api/admin/agent-tokens"), 404)
login(member_client, member["email"])
old_link = auth._make_link(member["id"], "reset", 3600)
admin_post(member_route + "password", {"password": NEW_PASSWORD})
check(member_client.get("/api/resources"), 401)
check(anon.post("/api/auth/reset", json={"token": old_link, "password": PASSWORD}), 400)
login(browser(), member["email"], code=400)
login(member_client, member["email"], NEW_PASSWORD)
with patch.object(mailer, "send", return_value=True) as send:
    check(anon.post("/api/auth/forgot", json={"email": member["email"]}), 200)
    link = parse_qs(urlparse(send.call_args.args[5]).query)["t"][0]
check(anon.post("/api/auth/reset", json={"token": link, "password": PASSWORD}), 200)
check(anon.post("/api/auth/reset", json={"token": link, "password": NEW_PASSWORD}), 400)
check(member_client.get("/api/resources"), 401)
for _ in range(8):
    login(browser(), "brute-force@example.test", "wrong password", code=400)
login(browser(), "BRUTE-FORCE@example.test", "wrong password", code=429)
print("PASS admin permissions, same-origin checks, role changes, resets, immediate session revocation and brute-force limit")

with ctx.as_user(original.id):
    private_job = jobs.create({"url": "https://youtu.be/abcdefghijk"}, {}, enqueue=False)
with ctx.as_user(member["id"]):
    own_job = jobs.create({"url": "https://youtu.be/abcdefghijk"}, {}, enqueue=False)
    data_file = config.user_dir(member["id"]) / "resource-fixture.bin"
    data_file.write_bytes(b"data")
    clip_dir = Path(own_job["dir"]) / "clips"
    clip_dir.mkdir(exist_ok=True)
    (clip_dir / "clip01.mp4").write_bytes(b"fixture clip")
storage.forget_user_size(member["id"])
detail = check(owner.get("/api/admin/users/" + member["id"]), 200).json()["resources"]
assert detail["storage_bytes"] >= 4 and detail["videos"] == 1


def issue(name, role, scopes, email=None, status=201):
    return admin_post("agent-tokens", {"email": email or member["email"], "name": name, "role": role,
                                     "scopes": scopes, "days": 7}, status).json()


issue("bad role", "admin", ["jobs:read"], status=400)
issue("bad scope", "viewer", ["jobs:write"], status=400)
issue("server scope", "operator", ["server:read"], status=400)
viewer = issue("Muse", "viewer", ["jobs:read", "resources:read", "recordings:read", "clips:read"])
operator = issue("Hermes", "operator", ["creators:write", "creators:delete", "settings:write", "publishing:read"])
monitor = issue("Codex", "monitor", ["server:read"], email=root["email"])
dot = issue("Dot", "viewer", ["jobs:read"])
assert len({t["token"] for t in (viewer, operator, monitor, dot)}) == 4
assert all(t["expires_at"] >= time.time() + 6 * 86400 for t in (viewer, operator, monitor, dot))


def agent(token, method, path, code=200, client=None, **kwargs):
    return check((client or browser()).request(method, path, headers={"Authorization": "Bearer " + token},
                                                **kwargs), code)


agent(viewer["token"], "GET", "/api/jobs/" + own_job["id"])
agent(viewer["token"], "GET", "/api/jobs/" + private_job["id"], 404)
clip = agent(viewer["token"], "GET", f'/media/{own_job["id"]}/clip01.mp4')
assert clip.content == b"fixture clip" and clip.headers["cache-control"] == "no-store"
assert agent(viewer["token"], "HEAD", f'/media/{own_job["id"]}/clip01.mp4').content == b""
plain = TestClient(server.app, base_url="http://peakcut.example.test", client=("198.51.100.8", 40000))
agent(viewer["token"], "GET", "/api/jobs", 403, client=plain)
proxy = TestClient(server.app, base_url="http://peakcut.example.test", client=("198.51.100.40", 40000))
bearer = {"Authorization": "Bearer " + viewer["token"]}
forwarded = {**bearer, "X-Forwarded-Proto": "https", "X-Forwarded-For": "203.0.113.10, 192.0.2.19"}
check(proxy.get("/api/jobs", headers=forwarded), 200)
check(plain.get("/api/jobs", headers=forwarded), 403)
check(proxy.get("/api/jobs", headers={**forwarded, "X-Forwarded-For": "192.0.2.19, 203.0.113.10"}), 403)
check(proxy.get("/api/jobs", headers={**forwarded, "X-Forwarded-Proto": "http"}), 403)
check(proxy.get("/api/jobs", headers={**bearer, "X-Forwarded-Proto": "https"}), 403)
check(proxy.get("/api/jobs", headers=[*forwarded.items(), ("X-Forwarded-Proto", "http")]), 403)
print("PASS forwarded HTTPS requires a trusted proxy, trusted ingress peer and unambiguous HTTPS scheme")
agent(viewer["token"], "GET", "/api/recordings")
agent(viewer["token"], "GET", "/api/resources")
agent(viewer["token"], "GET", "/api/settings", 403)
agent(viewer["token"], "GET", "/api/jobs/", 403)
agent(viewer["token"], "POST", "/api/jobs", 403, json={})
agent(viewer["token"], "GET", "/api/admin/users", 403, client=owner)
agent(viewer["token"] + "fake", "GET", "/api/jobs", 401, client=owner)
streamer = agent(operator["token"], "POST", "/api/creators", json={"name": "Someone"}).json()
streamer_path = "/api/creators/" + streamer["id"]
agent(operator["token"], "DELETE", streamer_path, 403)
agent(operator["token"], "DELETE", streamer_path, params={"keep_videos": 1})
agent(operator["token"], "POST", "/api/creators", 403, json={"name": "Someone", "auto_watch": True})
agent(operator["token"], "POST", "/api/creators", 403, json={"name": "Someone", "autopost": True})
agent(operator["token"], "GET", "/api/schedule", params={"start": 0, "end": 100})
agent(operator["token"], "POST", "/api/posts", 403, json={})
agent(operator["token"], "PUT", "/api/settings", json={"digest_hour": 3})
agent(operator["token"], "PUT", "/api/settings", 403, json={"paused": False})
agent(operator["token"], "PUT", "/api/settings", 403, json={"telegram_token": "test"})
agent(monitor["token"], "GET", "/api/server/resources")
agent(monitor["token"], "GET", "/api/ai", 403, client=owner)
agent(monitor["token"], "PUT", "/api/update/auto", 403, client=owner, json={"on": True})
agent(viewer["token"], "GET", "/api/server/resources", 403)
with db.engine.connect() as c:
    row = c.execute(sa.select(db.agent_tokens).where(db.agent_tokens.c.id == viewer["id"])).first()
    assert row.token_hash == hashlib.sha256(viewer["token"].encode()).hexdigest()
inventory = check(owner.get("/api/admin/agent-tokens"), 200).json()
assert viewer["token"] not in str(inventory) and "token_hash" not in str(inventory)
assert any(r["token_id"] == viewer["id"] and r["route"] == "/api/jobs/{jid}" and r["status"] == 404
           for r in inventory["audit"])
assert private_job["id"] not in str(inventory["audit"])
print("PASS token ownership, hashed storage, explicit scopes, scoped settings, no admin inheritance and redacted audit")

with patch.object(agents, "RATE_LIMIT", 2):
    agent(dot["token"], "GET", "/api/jobs")
    agent(dot["token"], "GET", "/api/jobs")
    assert agent(dot["token"], "GET", "/api/jobs", 429).headers["retry-after"] == "60"
agent(viewer["token"], "GET", "/api/jobs")
admin_post("agent-tokens/" + viewer["id"] + "/revoke")
agent(viewer["token"], "GET", "/api/jobs", 401)
with db.engine.begin() as c:
    c.execute(db.agent_tokens.update().where(db.agent_tokens.c.id == monitor["id"]).values(expires_at=time.time() - 1))
agent(monitor["token"], "GET", "/api/server/resources", 401)
admin_post(member_route + "disabled", {"disabled": True})
agent(operator["token"], "GET", "/api/schedule", 401, params={"start": 0, "end": 100})
login(browser(), member["email"], code=400)
admin_post(member_route + "disabled", {"disabled": False})
login(member_client, member["email"])
agent(operator["token"], "GET", "/api/schedule", 401, params={"start": 0, "end": 100})
assert check(member_client.get("/api/jobs/" + own_job["id"]), 200).json()["id"] == own_job["id"]
registered = {f"{method} {r.path}" for r in server.app.routes for method in (r.methods or set())}
for scope, operations in agents.OPERATIONS.items():
    assert set(operations) - registered <= {"HEAD /media/{jid}/{name}"}, scope
print("PASS rate limiting, expiry, disable, re-enable, token revocation and preserved jobs")

db.engine.dispose()
data.cleanup()
