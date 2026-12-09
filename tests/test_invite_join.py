"""Joining a workspace from an invite link: only the invited, verified email gets in."""
import datetime
import uuid

import pytest

from brain.auth import Identity, require_not_guest


@pytest.fixture
def client_for(api_client):
    from brain.wrappers import api

    def make(user_id, email):
        ident = Identity(user_id=user_id, email=email, workspace_id="ws_x", team_id="shared",
                         principals=[user_id], role="member", is_admin=False, is_guest=False)
        api.app.dependency_overrides[require_not_guest] = lambda: ident
        return api_client
    yield make
    api.app.dependency_overrides.pop(require_not_guest, None)


@pytest.fixture
def invite(pg_conn):
    """An account with one pending invitation for invitee@example.com; cleaned up after."""
    account_id, token = str(uuid.uuid4()), uuid.uuid4().hex
    cur = pg_conn.cursor()
    cur.execute("INSERT INTO accounts (id, type, name) VALUES (%s,'company','Test Co')", (account_id,))
    cur.execute(
        """INSERT INTO invitations (id, account_id, email, team_ids, role, token, invited_by, expires_at, status)
           VALUES (%s,%s,'invitee@example.com','[]','employee',%s,'owner_x',%s,'pending')""",
        (str(uuid.uuid4()), account_id, token,
         (datetime.datetime.utcnow() + datetime.timedelta(days=7)).isoformat()))
    pg_conn.commit()
    yield account_id, token
    for table in ("memberships", "invitations"):
        cur.execute(f"DELETE FROM {table} WHERE account_id=%s", (account_id,))
    cur.execute("DELETE FROM accounts WHERE id=%s", (account_id,))
    pg_conn.commit()
    cur.close()


def _members(pg_conn, account_id):
    cur = pg_conn.cursor()
    cur.execute("SELECT user_id FROM memberships WHERE account_id=%s AND status='active'", (account_id,))
    rows = [r["user_id"] for r in cur.fetchall()]
    cur.close()
    return rows


def test_the_invited_email_joins_and_a_repeat_is_harmless(client_for, invite, pg_conn):
    account_id, token = invite
    c = client_for("user_invitee", "Invitee@Example.com")        # case does not matter
    first = c.post(f"/api/invite/{token}/join")
    assert first.status_code == 200 and first.json()["joined"] is True
    again = c.post(f"/api/invite/{token}/join")
    assert again.status_code == 200 and again.json()["joined"] is False
    assert _members(pg_conn, account_id) == ["user_invitee"]


def test_another_email_cannot_use_the_link(client_for, invite, pg_conn):
    account_id, token = invite
    r = client_for("user_other", "someone@else.com").post(f"/api/invite/{token}/join")
    assert r.status_code == 403
    assert _members(pg_conn, account_id) == []


def test_a_user_without_a_verified_email_cannot_join(client_for, invite, pg_conn):
    account_id, token = invite
    r = client_for("user_unverified", "").post(f"/api/invite/{token}/join")
    assert r.status_code == 403
    assert _members(pg_conn, account_id) == []


def test_no_seat_means_no_join(client_for, invite, pg_conn):
    account_id, token = invite
    cur = pg_conn.cursor()
    for i in range(5):                                           # the free plan allows 5
        cur.execute("INSERT INTO memberships (id, user_id, account_id, role, status) "
                    "VALUES (%s,%s,%s,'employee','active')", (str(uuid.uuid4()), f"user_full_{i}", account_id))
    pg_conn.commit()
    r = client_for("user_invitee", "invitee@example.com").post(f"/api/invite/{token}/join")
    assert r.status_code == 402
    assert "user_invitee" not in _members(pg_conn, account_id)


def test_an_unknown_token_is_not_found(client_for):
    assert client_for("user_x", "x@example.com").post("/api/invite/nope/join").status_code == 404
