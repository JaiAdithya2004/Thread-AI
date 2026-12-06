"""Per-member auto-sync: who gets synced, and when a page-open sync is skipped."""
import datetime
from unittest import mock

from brain.core import autosync

UTC = datetime.timezone.utc


def test_discover_targets_only_members_with_connections():
    apps = [{"user_id": "user_a"}, {"user_id": "user_a"}, {"user_id": "user_b"},
            {"user_id": "default"}, {"user_id": None}]
    wsmap = {"user_a": "ws_a", "user_b": None}   # user_b has no workspace yet
    with mock.patch("brain.core.connectors.composio.list_connected_apps", return_value=apps), \
         mock.patch("brain.core.db_pg.workspace_for_user", side_effect=lambda u: wsmap.get(u)):
        assert autosync.discover_targets(None) == [("ws_a", "user_a")]
        assert autosync.discover_targets(None, explicit_ws="ws_other") == []


def test_state_key_keeps_users_apart():
    assert autosync.state_key("u1", "composio") != autosync.state_key("u2", "composio")


def _fresh(state):
    conn = mock.Mock()
    with mock.patch("brain.core.db.connect", return_value=conn), \
         mock.patch("brain.core.db_pg.get_sync_state", return_value=state):
        return autosync.is_fresh("ws", "u")


def test_is_fresh_after_recent_sync():
    now = datetime.datetime.now(UTC)
    assert _fresh({"status": "idle", "last_synced_at": now - datetime.timedelta(seconds=60)})


def test_is_stale_after_long_gap_or_never():
    now = datetime.datetime.now(UTC)
    assert not _fresh({"status": "idle", "last_synced_at": now - datetime.timedelta(hours=1)})
    assert not _fresh({"status": "idle", "last_synced_at": None})
    assert not _fresh({"status": "idle", "last_synced_at": datetime.datetime(1970, 1, 1, tzinfo=UTC)})


def test_running_sync_counts_as_fresh_but_a_stuck_one_does_not():
    now = datetime.datetime.now(UTC)
    base = {"status": "running", "last_synced_at": None}
    assert _fresh({**base, "last_run_started_at": now - datetime.timedelta(minutes=2)})
    assert not _fresh({**base, "last_run_started_at": now - datetime.timedelta(hours=2)})
