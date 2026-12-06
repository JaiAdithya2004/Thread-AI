"""
One-shot connector sync. Runs a single incremental pass and exits.

Why this exists
---------------
The arq worker (brain/worker.py) needs Redis and a long-running process. That
is the right design for webhook ingestion and retry backoff, but it needs a
host that keeps a process alive — which rules out serverless platforms.

This script does the same incremental sync in a single pass, with no queue and
no daemon, so any scheduler can drive it: GitHub Actions, a Vercel cron, a
systemd timer, or a manual run. It reuses the same watermark in
connector_sync_state, so it interoperates with the worker rather than
competing with it — whichever runs last simply advances the watermark.

Usage:
    python scripts/db/sync_once.py                    # sync every workspace
    python scripts/db/sync_once.py --workspace ws_demo
    python scripts/db/sync_once.py --dry-run          # report what would sync

Exit codes:
    0  all workspaces synced (or nothing to do)
    1  one or more workspaces failed
"""
import argparse
import os
import sys
import time
import traceback

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def _load_env():
    """Load .env when present. Absent in CI, where secrets are already exported."""
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except Exception:
        pass


from brain.core.autosync import (  # noqa: E402
    discover_targets as _discover_targets, sync_member as sync_target,
)


def main() -> int:
    p = argparse.ArgumentParser(description="One-shot connector sync")
    # No BRAIN_WORKSPACE default: that variable pinned the scheduled job to a single
    # workspace, so every other customer's data went stale. Pass --workspace to narrow.
    p.add_argument("--workspace", default=None,
                   help="Only sync this workspace. Default: every member of every workspace.")
    p.add_argument("--source", default="composio")
    p.add_argument("--team", default="shared")
    p.add_argument("--dry-run", action="store_true",
                   help="Report what would be synced without calling the provider.")
    args = p.parse_args()

    _load_env()
    if not os.getenv("DATABASE_URL"):
        print("ERROR: DATABASE_URL is not set", file=sys.stderr)
        return 1

    from brain.core import db as _db
    conn = _db.connect()
    targets = _discover_targets(conn, args.workspace)
    conn.close()

    if not targets:
        print("no members to sync")
        return 0

    print(f"syncing {len(targets)} member(s) from '{args.source}'")
    failures = synced = 0
    for ws, user in targets:
        t0 = time.perf_counter()
        if args.dry_run:
            print(f"  [dry-run] would sync {user} in {ws}")
            continue
        try:
            r = sync_target(ws, user, source=args.source, team_id=args.team)
            if r.get("skipped"):
                print(f"  skip {user}: {r['skipped']}")
                continue
            synced += 1
            print(f"  OK   {user}: +{r.get('new_episodes', 0)} episodes, "
                  f"+{r.get('new_facts', 0)} facts  ({time.perf_counter()-t0:.1f}s)")
        except Exception as exc:
            failures += 1
            # Keep going: one bad member must not block the rest.
            print(f"  FAIL {user}: {type(exc).__name__}: {str(exc)[:160]}", file=sys.stderr)

    if failures:
        print(f"\n{failures}/{len(targets)} member(s) failed", file=sys.stderr)
        return 1
    print(f"\nsynced {synced} member(s)")
    return 0

if __name__ == "__main__":
    sys.exit(main())
