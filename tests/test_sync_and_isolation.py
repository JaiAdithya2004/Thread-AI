"""Sync and connection isolation, tested below the provider stub.

Regression: Composio ignores an unknown `user_id` filter and returned every user's
connections, and the connector fell back to everyone's connections when a user had
none. The earlier scoping tests stubbed list_connected_apps itself, so they could not
see either. These stub only the HTTP call.
"""
import pytest

import brain.core.connectors.composio as comp
from brain import engine


# ── the connection list ──────────────────────────────────────────────────────

def _item(i, owner, app="gmail", status="ACTIVE"):
    return {"id": i, "user_id": owner, "status": status,
            "toolkit": {"slug": app, "name": app.title(), "meta": {}}}


def test_listing_uses_the_user_ids_filter_and_drops_rows_owned_by_others(monkeypatch):
    seen = {}

    def fake_get(path, params=None):
        seen["params"] = params
        # a provider that ignores the filter and returns everyone's rows
        return {"items": [_item("a1", "alice"), _item("b1", "bob", "slack")]}

    monkeypatch.setattr(comp, "_get", fake_get)
    out = comp.list_connected_apps(user_id="alice")
    assert seen["params"] == {"user_ids": "alice"}          # not the ignored `user_id`
    assert [a["id"] for a in out] == ["a1"]                  # and never someone else's row


def test_unfiltered_listing_is_still_possible_for_internal_use(monkeypatch):
    monkeypatch.setattr(comp, "_get", lambda p, params=None: {"items": [_item("a1", "alice"), _item("b1", "bob")]})
    assert len(comp.list_connected_apps()) == 2


def test_connector_never_falls_back_to_everyones_connections(monkeypatch):
    monkeypatch.setenv("COMPOSIO_API_KEY", "x")
    calls = []

    def fake_list(user_id=None):
        calls.append(user_id)
        return [] if user_id == "carol" else [{"app": "gmail", "id": "a1", "user_id": "alice"}]

    monkeypatch.setattr(comp, "list_connected_apps", fake_list)
    assert comp.ComposioConnector(user_id="carol")._connected_apps() == []
    assert calls == ["carol"]                                # no second, unscoped call


def test_connector_with_no_identity_connects_to_nothing(monkeypatch):
    monkeypatch.setenv("COMPOSIO_API_KEY", "x")
    monkeypatch.setattr(comp, "list_connected_apps", lambda user_id=None: pytest.fail("must not list"))
    assert comp.ComposioConnector()._connected_apps() == []


# ── the sync request ─────────────────────────────────────────────────────────

def test_sync_request_accepts_an_optional_app_and_validates_it():
    from brain.wrappers.api import SyncRequest
    assert SyncRequest(source="composio").app == ""
    assert SyncRequest(source="composio", app="gmail").app == "gmail"
    with pytest.raises(Exception):
        SyncRequest(source="composio", app="gmail; drop table")


# ── first sync backfills; later syncs are incremental ───────────────────────

class _Cur:
    def __init__(self, found):
        self.found = found

    def execute(self, *a, **k):
        pass

    def fetchone(self):
        return {"x": 1} if self.found else None

    def close(self):
        pass


class _Conn:
    def __init__(self, found):
        self.found = found

    def cursor(self):
        return _Cur(self.found)

    def rollback(self):
        pass


def _brain(has_episodes):
    b = engine.Brain.__new__(engine.Brain)
    b.conn, b.ws, b.caller, b.team_id, b.account_id = _Conn(has_episodes), "ws_x", "alice", "t", ""
    return b


@pytest.fixture
def stubs(monkeypatch):
    log = {}

    class Conn:
        def __init__(self, app=None, user_id=None):
            log["app"], log["user"] = app, user_id

        def backfill(self):
            log["mode"] = "backfill"
            return [{"id": 1}]

        def poll(self, since=None):
            log["mode"] = "poll"
            return [{"id": 1}]

    monkeypatch.setitem(engine.REGISTRY, "composio", Conn)
    monkeypatch.setattr(engine.db, "ensure_team", lambda *a, **k: None)
    monkeypatch.setattr(engine.ingest, "run", lambda *a, **k: 1)
    monkeypatch.setattr(engine.extract, "run", lambda *a, **k: 2)
    monkeypatch.setattr(engine, "USE_ASYNC_WORKER", False)
    return log


def test_first_sync_pulls_full_history(stubs):
    res = _brain(has_episodes=False).sync("composio", app="gmail")
    assert stubs["mode"] == "backfill" and stubs["app"] == "gmail" and stubs["user"] == "alice"
    assert res["first_sync"] is True and res["new_episodes"] == 1 and res["new_facts"] == 2


def test_later_syncs_are_incremental(stubs):
    res = _brain(has_episodes=True).sync("composio", app="gmail")
    assert stubs["mode"] == "poll" and "first_sync" not in res
