"""Keyword search scope/semantics and the deployment base URL."""
import pytest

from brain.core import db_pg
from brain.wrappers import api


# ── keyword search ───────────────────────────────────────────────────────────

def test_question_becomes_an_or_query_not_an_and_query():
    q = db_pg.fts_or_query("What decisions were made recently?")
    assert q == "what | decisions | were | made | recently"


def test_tokens_are_alphanumeric_only_so_no_tsquery_operators_leak():
    q = db_pg.fts_or_query("pricing & (refunds) | !shipping :* ' ; drop table")
    assert set(q.replace(" | ", " ").split()) <= {
        "pricing", "refunds", "shipping", "drop", "table"}
    for ch in "&()!:*';":
        assert ch not in q


def test_empty_and_one_letter_queries_produce_no_search():
    assert db_pg.fts_or_query("") == ""
    assert db_pg.fts_or_query("? ! a") == ""


def test_terms_are_capped_and_deduplicated():
    q = db_pg.fts_or_query("alpha alpha " + " ".join(f"w{i}" for i in range(40)))
    parts = q.split(" | ")
    assert len(parts) == 12 and parts.count("alpha") == 1


class _Cur:
    def __init__(self):
        self.sql, self.params = "", None

    def execute(self, sql, params=None):
        self.sql, self.params = sql, params

    def fetchall(self):
        return [{"id": "f1"}]

    def close(self):
        pass


class _Conn:
    def __init__(self):
        self.cur = _Cur()

    def cursor(self):
        return self.cur


def test_search_is_scoped_to_the_workspace_before_ranking():
    conn = _Conn()
    ids = db_pg.search_fts(conn, "pricing decision", 30, workspace_id="ws_a")
    assert ids == ["f1"]
    assert "workspace_id = %s" in conn.cur.sql
    assert "ws_a" in conn.cur.params
    assert "to_tsquery('english'" in conn.cur.sql and "plainto" not in conn.cur.sql
    assert conn.cur.params[0] == "pricing | decision"


def test_search_without_a_workspace_is_unscoped_and_empty_query_skips_the_db():
    conn = _Conn()
    db_pg.search_fts(conn, "pricing")
    assert "workspace_id" not in conn.cur.sql
    conn2 = _Conn()
    assert db_pg.search_fts(conn2, "?!") == []
    assert conn2.cur.sql == ""


# ── deployment base URL ──────────────────────────────────────────────────────

class _Req:
    def __init__(self, headers):
        self.headers = headers


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("APP_BASE_URL", "VERCEL_PROJECT_PRODUCTION_URL"):
        monkeypatch.delenv(k, raising=False)


def test_explicit_setting_wins(monkeypatch):
    monkeypatch.setenv("APP_BASE_URL", "https://thread.example.com/")
    assert api._app_base_url(_Req({"host": "other.example"})) == "https://thread.example.com"


def test_placeholder_setting_is_ignored(monkeypatch):
    monkeypatch.setenv("APP_BASE_URL", "https://your-app.vercel.app")
    monkeypatch.setenv("VERCEL_PROJECT_PRODUCTION_URL", "thebrain-ivory.vercel.app")
    assert api._app_base_url() == "https://thebrain-ivory.vercel.app"


def test_unset_falls_back_to_the_request_host_not_localhost():
    req = _Req({"x-forwarded-host": "thebrain-ivory.vercel.app", "x-forwarded-proto": "https"})
    assert api._app_base_url(req) == "https://thebrain-ivory.vercel.app"


def test_local_development_still_gets_localhost():
    assert api._app_base_url(_Req({"host": "localhost:7070"})) == "http://localhost:7070"
    assert api._app_base_url() == "http://localhost:7070"
