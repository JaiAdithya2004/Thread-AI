"""Admin endpoints must stay inside the caller's workspace, and plans must not be free."""
import json

import pytest

from brain.auth import Identity, require_admin


@pytest.fixture
def admin_for(api_client):
    from brain.wrappers import api

    def make(workspace_id):
        ident = Identity(user_id="user_admin", email="a@example.com", workspace_id=workspace_id,
                         team_id="shared", principals=["user_admin"], role="admin",
                         is_admin=True, is_guest=False)
        api.app.dependency_overrides[require_admin] = lambda: ident
        return api_client
    yield make
    api.app.dependency_overrides.pop(require_admin, None)


@pytest.fixture
def dead_jobs(pg_conn):
    """One dead-letter job per workspace, plus a global one with no workspace."""
    cur = pg_conn.cursor()
    ids = {}
    for name, kwargs in (("mine", {"ws": "ws_dlq_mine"}), ("other", {"ws": "ws_dlq_other"}),
                         ("global", {})):
        cur.execute("INSERT INTO dead_letter_jobs (job_name, kwargs, error, attempts) "
                    "VALUES ('sync_source', %s, 'boom', 3) RETURNING id", (json.dumps(kwargs),))
        ids[name] = cur.fetchone()["id"]
    pg_conn.commit()
    yield ids
    cur.execute("DELETE FROM dead_letter_jobs WHERE id = ANY(%s)", (list(ids.values()),))
    pg_conn.commit()
    cur.close()


def test_dead_letter_list_shows_only_the_callers_workspace(admin_for, dead_jobs):
    r = admin_for("ws_dlq_mine").get("/api/admin/dead-letter")
    assert r.status_code == 200
    seen = {row["id"] for row in r.json()}
    assert dead_jobs["mine"] in seen
    assert dead_jobs["other"] not in seen          # another tenant's job
    assert dead_jobs["global"] not in seen         # a job with no workspace


def test_cannot_discard_another_workspaces_job(admin_for, dead_jobs, pg_conn):
    r = admin_for("ws_dlq_mine").delete(f"/api/admin/dead-letter/{dead_jobs['other']}")
    assert r.status_code == 404
    cur = pg_conn.cursor()
    cur.execute("SELECT status FROM dead_letter_jobs WHERE id=%s", (dead_jobs["other"],))
    assert cur.fetchone()["status"] == "failed"    # untouched
    cur.close()


def test_can_discard_own_workspaces_job(admin_for, dead_jobs):
    r = admin_for("ws_dlq_mine").delete(f"/api/admin/dead-letter/{dead_jobs['mine']}")
    assert r.status_code == 200 and r.json()["discarded"] is True


def test_cannot_replay_another_workspaces_job(admin_for, dead_jobs):
    r = admin_for("ws_dlq_mine").post(f"/api/admin/dead-letter/{dead_jobs['other']}/replay")
    assert r.status_code == 404


def test_paid_plan_is_refused_without_billing(admin_for, monkeypatch):
    monkeypatch.delenv("BRAIN_ALLOW_UNPAID_PLAN_CHANGE", raising=False)
    c = admin_for("ws_dlq_mine")
    for plan in ("plan_team", "plan_business"):
        assert c.post("/api/subscription", json={"plan_id": plan}).status_code == 402
    assert c.post("/api/subscription", json={"plan_id": "plan_nope"}).status_code == 400
