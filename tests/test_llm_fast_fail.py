"""A model call that can never succeed must fail at once, not after three retries.

With no credit on the provider every search spent ~25 s retrying a 402 before it
fell back, which is slow enough to time out a hosted request."""
import pytest

from brain.core import llm, resilience

NO_CREDIT = ('litellm.APIError: APIError: OpenrouterException - {"error":{"message":'
             '"This request requires more credits, or fewer max_tokens.","code":402}}')


class _StatusError(Exception):
    def __init__(self, status, msg="boom"):
        super().__init__(msg)
        self.status_code = status


@pytest.mark.parametrize("exc", [
    _StatusError(401, "bad key"), _StatusError(402), _StatusError(403),
    _StatusError(404, "model not found"), _StatusError(400),
    RuntimeError(NO_CREDIT),
    RuntimeError("Missing Authentication header"),
])
def test_permanent_errors_are_recognised(exc):
    assert llm._is_permanent_llm_error(exc)


@pytest.mark.parametrize("exc", [
    _StatusError(429, "rate limited"), _StatusError(500), _StatusError(503),
    TimeoutError("timed out"), RuntimeError("connection reset"),
])
def test_transient_errors_are_still_retried(exc):
    assert not llm._is_permanent_llm_error(exc)


def _count_calls(monkeypatch, exc):
    calls = []

    def fake(**_kw):
        calls.append(1)
        raise exc

    monkeypatch.setattr(llm, "_completion", fake)
    monkeypatch.setattr(resilience.time, "sleep", lambda _s: None)
    with pytest.raises(type(exc)):
        llm._call_llm(model="x", messages=[])
    return len(calls)


def test_no_credit_is_tried_once(monkeypatch):
    assert _count_calls(monkeypatch, RuntimeError(NO_CREDIT)) == 1


def test_bad_key_is_tried_once(monkeypatch):
    assert _count_calls(monkeypatch, _StatusError(401, "bad key")) == 1


def test_rate_limit_is_still_retried(monkeypatch):
    assert _count_calls(monkeypatch, _StatusError(429, "rate limited")) == 3


def test_give_up_is_optional():
    calls = []

    @resilience.retry(max_attempts=2, base_delay=0, jitter=0)
    def f():
        calls.append(1)
        raise ValueError("x")

    with pytest.raises(ValueError):
        f()
    assert len(calls) == 2


# ── pool: wait for a free connection instead of failing at once ──────────────

def test_pool_waits_for_a_free_connection(monkeypatch):
    import psycopg2.pool
    from brain.core import db_pg

    class Pool:
        calls = 0

        def getconn(self):
            Pool.calls += 1
            if Pool.calls < 4:
                raise psycopg2.pool.PoolError("connection pool exhausted")
            return "conn"

    assert db_pg._getconn_waiting(Pool(), wait_s=5) == "conn"
    assert Pool.calls == 4


def test_pool_gives_up_after_the_wait(monkeypatch):
    import psycopg2.pool
    from brain.core import db_pg

    class Pool:
        def getconn(self):
            raise psycopg2.pool.PoolError("connection pool exhausted")

    with pytest.raises(psycopg2.pool.PoolError):
        db_pg._getconn_waiting(Pool(), wait_s=0.3)
