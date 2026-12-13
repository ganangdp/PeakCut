"""Admin dashboard and local account bootstrap.

    python -m studio.admin create someone@example.com --admin
    python -m studio.admin list
    python -m studio.admin grant someone@example.com
    python -m studio.admin revoke someone@example.com
"""
import argparse
import getpass
import shutil
import sys
import time
from collections import defaultdict

import sqlalchemy as sa

from . import auth, config, db

class Refused(ValueError):
    """Something an admin asked for that is not allowed. `status` is the HTTP status to answer with."""
    def __init__(self, msg, status=400):
        super().__init__(msg)
        self.status = status


def _day(t):
    return time.strftime("%Y-%m-%d", time.localtime(t))


def _log(c, admin_id: str, action: str, target_id: str = None, detail: str = ""):
    c.execute(db.admin_log.insert().values(t=time.time(), admin_id=admin_id, action=action[:30], target_id=target_id,
                                           detail=detail[:300]))


# ---------------------------------------------------------------- the dashboard
def overview() -> dict:
    from . import ai, auth, fetch_model, jobs, live, load, mailer, transcribe
    now = time.time()
    midnight = time.mktime(time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1))
    d7, d30 = now - 7 * 86400, now - 30 * 86400
    u, g = db.users.c, db.usage.c
    tok = g.tokens_in + g.tokens_out
    with db.engine.connect() as c:
        rows = c.execute(sa.select(db.users).order_by(u.created_at.desc())).all()
        n_users = c.execute(sa.select(sa.func.count()).select_from(db.users)).scalar()
        verified = {r[0] for r in c.execute(sa.select(db.email_ok.c.user_id))}
        used = {r[0]: (r[1], int(r[2] or 0)) for r in c.execute(sa.select(g.user_id, sa.func.count(), sa.func.sum(tok)).group_by(g.user_id))}
        calls_today = c.execute(sa.select(sa.func.count()).select_from(db.usage).where(g.t >= midnight)).scalar()

        days = [_day(now - 86400 * i) for i in range(29, -1, -1)]
        daily = {d: {"day": d, "signups": 0, "tokens": 0, "calls": 0} for d in days}
        for (created,) in c.execute(sa.select(u.created_at).where(u.created_at >= now - 31 * 86400)):
            if _day(created) in daily:
                daily[_day(created)]["signups"] += 1
        # one grouped query, not every call of the month pulled into Python: each day is a [start, next start) window
        starts = [time.mktime(time.strptime(d, "%Y-%m-%d")) for d in days]
        windows = [(sa.and_(g.t >= s, g.t < e) if e else g.t >= s, d) for s, e, d in zip(starts, starts[1:] + [None], days)]
        day_of = sa.case(*windows, else_="")
        for d, n_calls, n_tok in c.execute(sa.select(day_of, sa.func.count(), sa.func.sum(tok)).where(g.t >= starts[0])
                                           .group_by(sa.literal_column("1"))):
            if d in daily:
                daily[d]["tokens"] += int(n_tok or 0); daily[d]["calls"] += int(n_calls)          # noqa: E702
        by_purpose = [[r[0], r[1], int(r[2] or 0)] for r in c.execute(
            sa.select(g.purpose, sa.func.count(), sa.func.sum(tok)).group_by(g.purpose).order_by(sa.func.sum(tok).desc()).limit(12))]
        emails = {r.id: r.email for r in rows}
        log = [{"t": r._mapping["t"], "admin": emails.get(r.admin_id, ""), "action": r.action, "target": emails.get(r.target_id, ""),
                "detail": r.detail} for r in c.execute(sa.select(db.admin_log).order_by(db.admin_log.c.t.desc()).limit(40))]

    all_jobs = jobs.all_jobs()
    on_air = live.active()
    now_box = {"videos_running": sum(1 for j in all_jobs if j["status"] == "running"),
               "videos_waiting": sum(1 for j in all_jobs if j["status"] == "queued"),
               "clips_making": sum(1 for j in all_jobs for k in j.get("clips", []) if k.get("status") in ("queued", "rendering")),
               "live": len(on_air), "live_people": len({(s.job or {}).get("user") for s in on_air}),
               "live_per_user": config.MAX_LIVE_PER_USER, "live_total": config.MAX_LIVE_TOTAL}
    vids, clips = defaultdict(int), defaultdict(int)
    for j in all_jobs:
        vids[j["user"]] += 1
        clips[j["user"]] += sum(1 for k in j["clips"] if k.get("status") == "done")
    verify_on = config.VERIFY_EMAIL
    users = _rows_cache["users"] = [{"id": r.id, "email": r.email, "name": r.name, "role": "admin" if r.is_admin else "user", "disabled": bool(r.disabled),
              "verified": (not verify_on) or r.id in verified, "google": bool(r.google_sub),
              "created_at": r.created_at, "last_seen": r.last_seen,
              "ai_calls": used.get(r.id, (0, 0))[0], "tokens": used.get(r.id, (0, 0))[1],
              "videos": vids[r.id], "clips": clips[r.id]} for r in rows]
    _rows_cache["t"] = time.time()
    return {
        "totals": {"users": int(n_users), "verified": sum(1 for x in users if x["verified"]),
                   "disabled": sum(1 for x in users if x["disabled"]), "admins": sum(1 for x in users if x["role"] == "admin"),
                   "signups_today": sum(1 for x in users if x["created_at"] >= midnight),
                   "signups_7d": sum(1 for x in users if x["created_at"] >= d7),
                   "signups_30d": sum(1 for x in users if x["created_at"] >= d30),
                   "active_7d": sum(1 for x in users if (x["last_seen"] or 0) >= d7),
                   "ai_calls": sum(v[0] for v in used.values()), "ai_calls_today": int(calls_today),
                   "tokens": sum(v[1] for v in used.values()),
                   "videos": len(all_jobs), "clips": sum(clips.values()), "recording": len(live.active()),
                   "working": sum(1 for j in all_jobs if j["status"] in ("queued", "running"))},
        "daily": list(daily.values()), "by_purpose": by_purpose, "log": log, "now": now_box,
        "server": {"speech_model": transcribe.model_ready(),
                   "speech_more": {m[0]: fetch_model.ready(k) for k, m in fetch_model.MODELS.items() if k != fetch_model.DEFAULT},
                   "ai_key": ai.ready(), "ai_provider": ai.label(),
                   "ai_model": (ai.models() or [""])[0], "google": auth.google_ready(), "mail": mailer.ready(),
                   "free_gb": round(shutil.disk_usage(config.DATA_DIR).free / 1e9, 1),
                   "load": load.state(), "running": jobs.running_now(), "waiting": jobs.waiting_total(),
                   "database": config.DATABASE_URL.split(":", 1)[0].split("+")[0]}}


_rows_cache = {"t": 0.0, "users": []}
PER_PAGE = 50
SORTS = ("created_at", "last_seen", "tokens", "ai_calls", "videos", "clips")


def user_list(q: str = "", show: str = "all", sort: str = "created_at", page: int = 1) -> dict:
    """One page of accounts, searched and filtered across every account (not only the ones on screen).
    The numbers behind it are worked out at most every 20 seconds."""
    if time.time() - _rows_cache["t"] > 20:
        overview()
    rows = _rows_cache["users"]
    q = (q or "").strip().lower()[:100]
    if q:
        rows = [x for x in rows if q in x["email"].lower() or q in (x["name"] or "").lower() or q == x["id"].lower()]
    rows = {"disabled": [x for x in rows if x["disabled"]],
            "admins": [x for x in rows if x["role"] == "admin"]}.get(show, rows)
    sort = sort if sort in SORTS else "created_at"
    rows = sorted(rows, key=lambda x: x[sort] or 0, reverse=True)
    pages = max(1, -(-len(rows) // PER_PAGE))
    page = max(1, min(int(page or 1), pages))
    return {"users": rows[(page - 1) * PER_PAGE: page * PER_PAGE], "total": len(rows), "all": len(_rows_cache["users"]),
            "page": page, "pages": pages}


def resources(uid: str) -> dict:
    from . import ctx, jobs, storage
    with ctx.as_user(uid):
        videos = jobs.list_jobs()
    return {"storage_bytes": storage.user_bytes(uid),
            "active_recordings": sum(j["status"] == "live" for j in videos),
            "queued_jobs": sum(j["status"] == "queued" for j in videos),
            "running_jobs": sum(j["status"] == "running" for j in videos),
            "videos": len(videos),
            "clips": sum(clip.get("status") == "done" for j in videos for clip in j.get("clips", []))}


def user_detail(uid: str) -> dict:
    """One account's AI use. Not their videos, clips or connected accounts."""
    g = db.usage.c
    tok = g.tokens_in + g.tokens_out
    with db.engine.connect() as c:
        r = c.execute(sa.select(db.users).where(db.users.c.id == uid)).first()
        if not r:
            raise Refused("No such account", 404)
        recent = [{"t": x._mapping["t"], "tokens": int(x.tokens_in) + int(x.tokens_out), "purpose": x.purpose}
                  for x in c.execute(sa.select(db.usage).where(g.user_id == uid).order_by(g.t.desc()).limit(40))]
        by_purpose = [[x[0], int(x[1] or 0), x[2]] for x in c.execute(
            sa.select(g.purpose, sa.func.sum(tok), sa.func.count()).where(g.user_id == uid)
            .group_by(g.purpose).order_by(sa.func.sum(tok).desc()))]
        devices = c.execute(sa.select(sa.func.count()).select_from(db.sessions).where(
            db.sessions.c.user_id == uid, db.sessions.c.expires_at > time.time())).scalar()
    return {"id": r.id, "email": r.email, "name": r.name, "role": "admin" if r.is_admin else "user", "disabled": bool(r.disabled),
            "created_at": r.created_at, "last_seen": r.last_seen,
            "signed_in_devices": int(devices), "recent": recent, "by_purpose": by_purpose, "resources": resources(uid)}


# ---------------------------------------------------------------- actions
def create_user(email: str, name: str, password: str, role="user", actor=None) -> dict:
    if role not in ("user", "admin"):
        raise Refused("Choose the user or admin role.")
    password_hash = auth.checked_password(password)
    with db.engine.begin() as c:
        uid = auth.insert_user(c, email, name, password_hash, is_admin=(role == "admin"))
        c.execute(db.email_ok.insert().values(user_id=uid, verified_at=time.time()))
        config.user_dir(uid).mkdir(parents=True, exist_ok=True)
        _log(c, actor.id if actor else uid, "create", uid, role)
    _rows_cache["t"] = 0
    return auth.public(auth.get_user(uid))


def change_user(actor, uid: str, action: str, value=None) -> dict:
    if action == "disabled" and not isinstance(value, bool):
        raise Refused("Choose whether to disable the account.")
    if action == "role" and value not in ("user", "admin"):
        raise Refused("Choose the user or admin role.")
    if uid == actor.id and (action == "role" or action == "disabled"):
        raise Refused("You can't change your own role or account status.")
    if action == "password":
        value = auth.checked_password(value)

    with db.engine.begin() as c:
        db.lock_writes(c)
        # Lock both rows in a consistent order. A concurrent demotion or disable takes effect before any later edit.
        rows = {r.id: r for r in c.execute(sa.select(db.users).where(db.users.c.id.in_((actor.id, uid)))
                                         .order_by(db.users.c.id).with_for_update())}
        target, current_admin = rows.get(uid), rows.get(actor.id)
        if not current_admin or current_admin.disabled or not current_admin.is_admin:
            raise Refused("Not Found", 404)
        if not target:
            raise Refused("No such account", 404)
        if action == "password":
            auth.replace_password(c, uid, value)
        elif action == "role":
            c.execute(db.users.update().where(db.users.c.id == uid).values(is_admin=(value == "admin")))
        elif action == "disabled":
            c.execute(db.users.update().where(db.users.c.id == uid).values(disabled=value))
        elif action != "sessions":
            raise Refused("Not Found", 404)

        if action in ("role", "sessions") or (action == "disabled" and value):
            auth.revoke_sessions(c, uid)
        if action == "disabled" and value:
            from . import agents
            agents.revoke_user(c, uid)
            c.execute(db.email_tokens.delete().where(db.email_tokens.c.user_id == uid, db.email_tokens.c.purpose == "reset"))
        event = {"disabled": "disable" if value else "enable", "role": f"role:{value}",
                 "password": "password:reset", "sessions": "sessions:revoke"}[action]
        _log(c, actor.id, event, uid)
    auth.forget(uid)
    _rows_cache["t"] = 0
    return {"ok": True}


def set_disabled(admin, uid: str, off) -> dict:
    return {**change_user(admin, uid, "disabled", off), "disabled": off}


# ---------------------------------------------------------------- by hand, on the server
def set_admin(email: str, on: bool) -> bool:
    email = email.strip().lower()
    with db.engine.begin() as c:
        r = c.execute(sa.select(db.users).where(db.users.c.email == email)).first()
        if not r:
            return False
        c.execute(db.users.update().where(db.users.c.id == r.id).values(is_admin=on))
        if not on:
            c.execute(db.sessions.delete().where(db.sessions.c.user_id == r.id))
        _log(c, r.id, "role:admin" if on else "role:user", r.id, "set from the server command line")
    return True


def _cli(argv):
    db.init()
    if argv[:1] == ["create"]:
        parser = argparse.ArgumentParser(prog="python -m studio.admin create")
        parser.add_argument("email")
        parser.add_argument("--name", default="")
        parser.add_argument("--admin", action="store_true")
        args = parser.parse_args(argv[1:])
        password = getpass.getpass("Password: ")
        if password != getpass.getpass("Repeat password: "):
            print("Passwords do not match.", file=sys.stderr)
            return 1
        try:
            user = create_user(args.email, args.name, password, "admin" if args.admin else "user")
        except (auth.AuthError, Refused) as e:
            print(e, file=sys.stderr)
            return 1
        print(f"Created {user['email']} ({user['role']}).")
        return 0
    if argv[:1] == ["list"]:
        with db.engine.connect() as c:
            for r in c.execute(sa.select(db.users).order_by(db.users.c.created_at)):
                print(f"{'admin' if r.is_admin else 'user ':5}  {'disabled' if r.disabled else '        '}  {r.email}")
        return 0
    if len(argv) == 2 and argv[0] in ("grant", "revoke"):
        if not set_admin(argv[1], argv[0] == "grant"):
            print(f"No account with the email {argv[1]}. Create the account first.")
            return 1
        print(f"{argv[1]} is now {'an admin' if argv[0] == 'grant' else 'a normal user'}.")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1:]))
