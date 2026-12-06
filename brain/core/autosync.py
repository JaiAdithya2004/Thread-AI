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


def extract_backlog(brain, max_rounds: int = 10) -> int:
    """extract.run handles 20 episodes a call; drain what a first sync left."""
    from brain.core import extract
    total = 0
    for _ in range(max_rounds):
        n = extract.run(brain.conn, brain.ws)
        total += n or 0
        if not n:
            break
    return total


def sync_member(ws: str, user: str, source: str = "composio", team_id: str = "shared") -> dict:
    """Incremental sync for one member. Returns {"skipped": reason} when there is nothing to do."""
    import datetime
    from brain.engine import Brain
    from brain.core import db as _db
    from brain.core.db_pg import (
        get_sync_state, set_sync_state,
        set_sync_state_running, set_sync_state_failed,
    )

    key = state_key(user, source)
    conn = _db.connect()
    try:
        state = get_sync_state(conn, ws, key)
        locked = state.get("locked_until")
        if locked is not None:
            now = datetime.datetime.now(locked.tzinfo) if locked.tzinfo else datetime.datetime.utcnow()
            if locked > now:
                return {"skipped": "backing off after failures"}
        since = state["last_synced_at"]
        # The epoch default means "never synced": let Brain.sync backfill instead.
        if since is not None and since.year <= 1970:
            since = None
        set_sync_state_running(conn, ws, key, job_id="sync_once")
    finally:
        conn.close()

    brain = Brain(workspace_id=ws, team_id=team_id, caller=user, principals=[user, "everyone"])
    try:
        result = brain.sync(source, team_id=team_id, since=since)
        if result.get("error"):
            raise RuntimeError(result["error"])
        result["new_facts"] = (result.get("new_facts") or 0) + extract_backlog(brain)
        wconn = _db.connect()
        # Watermark advances only on success, so a failed pass refetches its
        # window on the next run instead of silently skipping it.
        set_sync_state(wconn, ws, key, last_count=result.get("new_episodes", 0))
        wconn.close()
        return result
    except Exception as exc:
        err = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        fconn = _db.connect()
        set_sync_state_failed(fconn, ws, key, error=err[:2000])
        fconn.close()
        raise
    finally:
        try:
            brain.conn.close()
        except Exception:
            pass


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
