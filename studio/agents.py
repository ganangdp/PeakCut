"""Scoped API access for agents. Each token acts in one PeakCut account's workspace."""
import hashlib
import re
import secrets
import time

import sqlalchemy as sa
from starlette.routing import Match

from . import auth, db

# Exact route and method pairs. New routes require an explicit scope before agents can use them.
OPERATIONS = {
    "creators:read": ("GET /api/creators", "GET /api/creators/{cid}/avatar"),
    "creators:write": ("POST /api/creators", "PUT /api/creators/{cid}"),
    "creators:delete": ("DELETE /api/creators/{cid}",),
    "recordings:read": ("GET /api/recordings",),
    "recordings:write": ("POST /api/creators/{cid}/live", "POST /api/live/{jid}/stop"),
    "jobs:read": ("GET /api/jobs", "GET /api/jobs/{jid}"),
    "jobs:write": ("POST /api/jobs", "POST /api/jobs/{jid}/cancel", "POST /api/jobs/{jid}/clip-anyway",
                   "POST /api/upload", "POST /api/upload/start", "PUT /api/upload/{upid}/{n}",
                   "POST /api/upload/{upid}/finish", "DELETE /api/upload/{upid}"),
    "clips:read": ("GET /media/{jid}/{name}", "HEAD /media/{jid}/{name}"),
    "clips:write": ("POST /api/live/{jid}/clip", "POST /api/jobs/{jid}/clips/{cid}/render",
                    "PUT /api/jobs/{jid}/clips/{cid}/text", "PATCH /api/jobs/{jid}/clips/{cid}",
                    "POST /api/jobs/{jid}/clips/{cid}/write", "POST /api/jobs/{jid}/clips/{cid}/copy"),
    "publishing:read": ("GET /api/accounts", "GET /api/schedule", "GET /api/overview"),
    "publishing:write": ("POST /api/posts", "POST /api/posts/{pid}/move", "POST /api/posts/{pid}/{action}"),
    "resources:read": ("GET /api/resources", "GET /api/usage"),
    "settings:read": ("GET /api/settings", "GET /api/templates"),
    "settings:write": ("PUT /api/settings", "POST /api/templates", "PUT /api/templates/{tid}",
                       "POST /api/templates/{tid}/default"),
    "server:read": ("GET /api/server/resources",),
}
_SCOPE_FOR = {op: scope for scope, operations in OPERATIONS.items() for op in operations}
READ = {scope for scope in OPERATIONS if scope.endswith(":read")} - {"server:read"}
ROLES = {"viewer": READ, "operator": set(OPERATIONS) - {"server:read"}, "monitor": READ | {"server:read"}}
_TOKEN = re.compile(r"pcat_[A-Za-z0-9_-]{43}")
RATE_LIMIT = 120


def route_access(routes, scope):
    for route in routes:
        if route.matches(scope)[0] == Match.FULL:
            path = getattr(route, "path", "")
            return path, _SCOPE_FOR.get(f"{scope['method']} {path}")
    return "", None


def _hash(token):
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def issue(c, uid, name, role, scopes, days):
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 80:
        raise auth.AuthError("Enter an agent name of up to 80 characters.")
    if not isinstance(role, str) or role not in ROLES:
        raise auth.AuthError("Choose a valid agent role.")
    if (not isinstance(scopes, list) or not scopes or not all(isinstance(s, str) for s in scopes)
            or not set(scopes) <= ROLES[role]):
        raise auth.AuthError("Choose at least one scope allowed by the agent role.")
    if type(days) is not int or not 1 <= days <= 90:
        raise auth.AuthError("Expiry must be between 1 and 90 days.")
    user = auth.locked_user(c, uid)
    if not user or user.disabled:
        raise auth.AuthError("Choose an active PeakCut account.")
    if not auth.is_verified(uid):
        raise auth.AuthError("Confirm the account's email before issuing a token.")
    now = time.time()
    token = "pcat_" + secrets.token_urlsafe(32)
    values = dict(id=secrets.token_hex(16), user_id=uid, name=name.strip(), role=role,
                  scopes=" ".join(sorted(set(scopes))), created_at=now, expires_at=now + days * 86400)
    c.execute(db.agent_tokens.insert().values(**values, token_hash=_hash(token)))
    return {**values, "token": token}


def identify(token):
    if not _TOKEN.fullmatch(token):
        return None
    t = db.agent_tokens.c
    with db.engine.connect() as c:
        return c.execute(sa.select(db.agent_tokens).where(t.token_hash == _hash(token))).first()


def owner(token):
    if token.revoked_at is not None or token.expires_at <= time.time():
        return None
    user = auth.get_user(token.user_id)
    return user if user and not user.disabled and auth.is_verified(user.id) else None


def permits(token, *scopes):
    allowed = ROLES.get(token.role, set()).intersection(token.scopes.split())
    return set(scopes) <= allowed


def revoke_user(c, uid):
    t = db.agent_tokens.c
    c.execute(db.agent_tokens.update().where(t.user_id == uid, t.revoked_at.is_(None)).values(revoked_at=time.time()))


def log_request(token, method, route, status):
    # Keep only route templates. Neither request URLs nor query strings, bodies or credentials are stored.
    with db.engine.begin() as c:
        c.execute(db.agent_audit.insert().values(t=time.time(), token_id=token.id, user_id=token.user_id,
                                                method=method[:10], route=route, status=status))


def inventory():
    t, u, a = db.agent_tokens.c, db.users.c, db.agent_audit.c
    with db.engine.connect() as c:
        columns = [col for col in db.agent_tokens.c if col.name != "token_hash"]
        tokens = c.execute(sa.select(*columns, u.email).select_from(
            db.agent_tokens.outerjoin(db.users, u.id == t.user_id)).order_by(t.created_at.desc())).mappings()
        return {"tokens": [dict(row) for row in tokens], "roles": {k: sorted(v) for k, v in ROLES.items()},
                "audit": [dict(row) for row in c.execute(sa.select(db.agent_audit).order_by(a.id.desc()).limit(50)).mappings()]}
