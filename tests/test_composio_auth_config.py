"""Connecting an app must work whether or not it already has an auth config.

Composio's list endpoint returns configs flat (`id`). The code read the wrapped
form, so every app that already had a config failed with KeyError: 'auth_config'.
"""
from brain.core.connectors import composio as c


def test_existing_flat_config_is_reused(monkeypatch):
    monkeypatch.setattr(c, "_get", lambda p, params=None: {"items": [
        {"id": "ac_other", "is_composio_managed": False, "status": "ENABLED"},
        {"id": "ac_managed", "is_composio_managed": True, "status": "ENABLED"},
    ]})
    monkeypatch.setattr(c, "_post", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not create")))
    assert c._ensure_auth_config("gmail") == "ac_managed"


def test_disabled_config_is_not_preferred(monkeypatch):
    monkeypatch.setattr(c, "_get", lambda p, params=None: {"items": [
        {"id": "ac_off", "is_composio_managed": True, "status": "DISABLED"},
        {"id": "ac_on", "is_composio_managed": True, "status": "ENABLED"},
    ]})
    assert c._ensure_auth_config("slack") == "ac_on"


def test_wrapped_shape_still_accepted(monkeypatch):
    monkeypatch.setattr(c, "_get", lambda p, params=None: {"items": [{"auth_config": {"id": "ac_wrapped"}}]})
    assert c._ensure_auth_config("notion") == "ac_wrapped"


def test_creates_when_none_exists(monkeypatch):
    monkeypatch.setattr(c, "_get", lambda p, params=None: {"items": []})
    monkeypatch.setattr(c, "_post", lambda path, body: {"auth_config": {"id": "ac_new"}})
    assert c._ensure_auth_config("zendesk") == "ac_new"
