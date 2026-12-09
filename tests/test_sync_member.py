"""sync_member: per-app watermarks, first sync backfills, one failure does not stop others."""
import datetime
from unittest import mock
from brain.core import autosync

UTC = datetime.timezone.utc


class FakeBrain:
    def __init__(self, fail=()):
        self.calls, self.fail = [], set(fail)
        self.conn = mock.Mock()
    def backfill(self, source, team_id=None, app=None):
        self.calls.append(("backfill", app))
        if app in self.fail:
            raise RuntimeError("boom")
        return {"episodes": 5, "facts": 0}
    def sync(self, source, team_id=None, since=None, app=None):
        self.calls.append(("sync", app, since))
        if app in self.fail:
            raise RuntimeError("boom")
        return {"new_episodes": 1, "new_facts": 0}


def _run(states, brain, apps=("gmail", "github")):
    saved, failed = [], []
    def get_state(conn, ws, key): return states.get(key, {"last_synced_at": None, "locked_until": None})
    with mock.patch("brain.engine.Brain", return_value=brain), \
         mock.patch("brain.core.db.connect", return_value=mock.Mock()), \
         mock.patch("brain.core.db_pg.get_sync_state", side_effect=get_state), \
         mock.patch("brain.core.db_pg.set_sync_state", side_effect=lambda c, w, k, last_count=0: saved.append(k)), \
         mock.patch("brain.core.db_pg.set_sync_state_running"), \
         mock.patch("brain.core.db_pg.set_sync_state_failed", side_effect=lambda c, w, k, error="": failed.append(k)), \
         mock.patch.object(autosync, "extract_backlog", return_value=0):
        try:
            res = autosync.sync_member("ws", "u1", apps=list(apps))
        except RuntimeError as e:
            res = {"raised": str(e)}
    return res, saved, failed


def test_a_newly_connected_app_backfills_while_an_old_one_syncs_incrementally():
    gm = datetime.datetime(2026, 12, 6, tzinfo=UTC)
    brain = FakeBrain()
    res, saved, _ = _run({"composio:u1:gmail": {"last_synced_at": gm, "locked_until": None}}, brain)
    assert ("sync", "gmail", gm) in brain.calls and ("backfill", "github") in brain.calls
    assert "composio:u1:github" in saved and "composio:u1:gmail" in saved


def test_epoch_watermark_means_never_synced():
    brain = FakeBrain()
    epoch = datetime.datetime(1970, 1, 1, tzinfo=UTC)
    _run({"composio:u1:gmail": {"last_synced_at": epoch, "locked_until": None}}, brain, apps=("gmail",))
    assert brain.calls == [("backfill", "gmail")]


def test_one_failing_app_does_not_stop_the_others():
    brain = FakeBrain(fail={"github"})
    res, saved, failed = _run({}, brain)
    assert "composio:u1:github" in failed and "composio:u1:gmail" in saved
    assert res["apps"]["gmail"].get("first_sync") and "error" in res["apps"]["github"]


def test_all_apps_failing_raises_so_the_job_reports_it():
    res, _, failed = _run({}, FakeBrain(fail={"gmail", "github"}))
    assert "raised" in res and len(failed) == 2


def test_an_app_in_backoff_is_skipped():
    future = datetime.datetime.now(UTC) + datetime.timedelta(minutes=30)
    brain = FakeBrain()
    res, _, _ = _run({"composio:u1:github": {"last_synced_at": None, "locked_until": future}}, brain)
    assert res["apps"]["github"] == {"skipped": "backing off after failures"}
    assert ("backfill", "github") not in brain.calls
