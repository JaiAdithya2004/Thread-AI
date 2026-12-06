"""Per-member connector sync, shared by the scheduled job and the web app.

Connections belong to a person (Composio keeps them per user and every episode a
connector writes is owned by that user), so the unit of sync is the member. Each
member has their own watermark and failure backoff in connector_sync_state, stored
under the source name "composio:<user_id>".
"""
import datetime
import traceback


def discover_targets(conn, explicit_ws=None):
    """(workspace, user) pairs to sync.

    Connections belong to a person, not a workspace: Composio holds them per user
    and every episode a connector writes is owned by that user. So the unit of
    sync is the member; a per-workspace pass has no user and sees no connected apps."""
    from brain.core.db_pg import workspace_for_user
    from brain.core.connectors.composio import list_connected_apps
    # One Composio call lists every connection; only those users are worth a pass.
    users = sorted({a.get("user_id") for a in list_connected_apps()
                    if a.get("user_id") and a.get("user_id") != "default"})
    targets = []
    for u in users:
        try:
            ws = workspace_for_user(u)
        except Exception:
            ws = None
        if ws and (not explicit_ws or ws == explicit_ws):
            targets.append((ws, u))
    return targets


def state_key(user: str, source: str) -> str:
    # connector_sync_state is keyed (workspace, source); the user rides in the
    # source so each person has their own watermark and failure backoff.
    return f"{source}:{user}"


def _pending(brain) -> int:
    cur = brain.conn.cursor()
    cur.execute("SELECT count(*) AS n FROM episodes WHERE workspace_id=%s AND extracted=0",
                (brain.ws,))
    n = cur.fetchone()["n"]
    cur.close()
    return n


def extract_backlog(brain, max_rounds: int = 40) -> int:
    """Drain episodes waiting for extraction. extract.run handles 20 a call.

    Loops on what is still PENDING, not on facts produced: a batch of 20 holidays can
    legitimately yield no facts while the next batch holds real meetings. Stops when
    nothing is pending or a round made no progress (the model is failing or rate
    limited), so a stuck backlog cannot spin forever."""
    from brain.core import extract
    total = 0
    left = _pending(brain)
    for _ in range(max_rounds):
        if not left:
            break
        total += extract.run(brain.conn, brain.ws) or 0
        now_left = _pending(brain)
        if now_left >= left:
            break
        left = now_left
    return total


def _app_key(user: str, app: str, source: str = "composio") -> str:
    # One watermark per app: a newly connected app has none, so its first sync pulls
    # its whole history instead of only what changed since another app last synced.
    return f"{source}:{user}:{app}"


def sync_member(ws: str, user: str, source: str = "composio", team_id: str = "shared",
                apps: list = None) -> dict:
    """Sync every app this member has connected, each from its own watermark.

    A first sync of an app backfills its full history; later syncs fetch changes
    since that app's last success. One app failing is recorded against that app
    (with its own backoff) and does not stop the others."""
    import datetime
    from brain.engine import Brain
    from brain.core import db as _db
    from brain.core.connectors.composio import list_connected_apps
    from brain.core.db_pg import (
        get_sync_state, set_sync_state,
        set_sync_state_running, set_sync_state_failed,
    )

    if apps is None:
        apps = sorted({a["app"] for a in list_connected_apps(user_id=user) if a.get("app")})
    if not apps:
        return {"skipped": "no connected apps"}

    brain = Brain(workspace_id=ws, team_id=team_id, caller=user, principals=[user, "everyone"])
    total = {"source": source, "new_episodes": 0, "new_facts": 0, "apps": {}}
    errors = []
    try:
        for app in apps:
            key = _app_key(user, app, source)
            conn = _db.connect()
            try:
                state = get_sync_state(conn, ws, key)
                locked = state.get("locked_until")
                if locked is not None:
                    now = (datetime.datetime.now(locked.tzinfo) if locked.tzinfo
                           else datetime.datetime.utcnow())
                    if locked > now:
                        total["apps"][app] = {"skipped": "backing off after failures"}
                        continue
                since = state.get("last_synced_at")
                if since is not None and since.year <= 1970:
                    since = None                     # epoch default = never synced
                set_sync_state_running(conn, ws, key, job_id="sync_once")
            finally:
                conn.close()
            try:
                if since is None:
                    res = brain.backfill(source, team_id=team_id, app=app)
                    res = {"new_episodes": res.get("episodes", 0), "new_facts": res.get("facts", 0),
                           "first_sync": True, **({"error": res["error"]} if res.get("error") else {})}
                else:
                    res = brain.sync(source, team_id=team_id, since=since, app=app)
                if res.get("error"):
                    raise RuntimeError(res["error"])
                res["new_facts"] = (res.get("new_facts") or 0) + extract_backlog(brain)
                wconn = _db.connect()
                # Advances only on success, so a failed pass refetches its window.
                set_sync_state(wconn, ws, key, last_count=res.get("new_episodes", 0))
                wconn.close()
                total["apps"][app] = res
                total["new_episodes"] += res.get("new_episodes", 0)
                total["new_facts"] += res.get("new_facts", 0)
            except Exception as exc:
                err = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
                fconn = _db.connect()
                set_sync_state_failed(fconn, ws, key, error=err[:2000])
                fconn.close()
                errors.append(f"{app}: {str(exc)[:160]}")
                total["apps"][app] = {"error": str(exc)[:160]}
    finally:
        try:
            brain.conn.close()
        except Exception:
            pass

    if any("error" not in v for v in total["apps"].values()):
        # Freshness for the page-open check: at least one app synced.
        c2 = _db.connect()
        try:
            set_sync_state(c2, ws, state_key(user, source), last_count=total["new_episodes"])
        finally:
            c2.close()
    if errors:
        total["error"] = "; ".join(errors)
        if not any("error" not in v for v in total["apps"].values()):
            raise RuntimeError(total["error"])
    return total


def is_fresh(ws: str, user: str, max_age_s: int = 300, source: str = "composio") -> bool:
    """True if this member synced within max_age_s or a sync is running now.
    Lets the page ask for a sync every time it opens without hammering the provider."""
    from brain.core import db as _db
    from brain.core.db_pg import get_sync_state
    conn = _db.connect()
    try:
        st = get_sync_state(conn, ws, state_key(user, source))
    finally:
        conn.close()
    now = datetime.datetime.now(datetime.timezone.utc)

    def _aware(d):
        return d if d is None or d.tzinfo else d.replace(tzinfo=datetime.timezone.utc)

    started = _aware(st.get("last_run_started_at"))
    if st.get("status") == "running" and started and (now - started).total_seconds() < 900:
        return True
    last = _aware(st.get("last_synced_at"))
    return bool(last and last.year > 1970 and (now - last).total_seconds() < max_age_s)
