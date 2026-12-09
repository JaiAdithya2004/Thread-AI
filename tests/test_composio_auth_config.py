"""Connecting an app must work whether or not it already has an auth config.

Composio's list endpoint returns configs flat (`id`). The code read the wrapped
form, so every app that already had a config failed with KeyError: 'auth_config'.
"""
import pytest
from brain.core.connectors import composio as c
from brain.core import resilience as r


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


# ── circuit breaker behaviour ────────────────────────────────────────────────


class _Resp:
    def __init__(self, status, text="", payload=None):
        self.status_code, self.text, self._p = status, text, payload or {}

    def json(self):
        return self._p

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


@pytest.fixture
def fresh_breaker(monkeypatch):
    b = r.CircuitBreaker("composio-test", failure_threshold=3, recovery_timeout=60)
    monkeypatch.setattr(c, "_composio_breaker", b)
    monkeypatch.setattr(r.time, "sleep", lambda s: None)  # no real backoff in tests
    return b


def test_client_errors_do_not_open_the_circuit_or_retry(monkeypatch, fresh_breaker):
    calls = []
    monkeypatch.setattr("requests.request", lambda *a, **k: calls.append(1) or _Resp(401, "bad key"))
    for _ in range(6):
        with pytest.raises(c.ComposioClientError) as e:
            c._get("/toolkits")
    assert "401" in str(e.value) and "bad key" in str(e.value)
    assert fresh_breaker.state == "closed"      # a rejected request is not an outage
    assert len(calls) == 6                      # and was not retried


def test_server_errors_open_the_circuit_and_it_names_the_cause(monkeypatch, fresh_breaker):
    monkeypatch.setattr("requests.request", lambda *a, **k: _Resp(503, "upstream down"))
    for _ in range(2):
        with pytest.raises(Exception):
            c._get("/toolkits")
    assert fresh_breaker.state == "open"
    with pytest.raises(r.CircuitOpen) as e:
        c._get("/toolkits")
    assert "last error" in str(e.value) and "503" in str(e.value)
