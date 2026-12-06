"""Gmail episodes carry the date the mail was sent, not the time it was synced."""
from brain.core.connectors.composio import _normalize_result


def _mail(**kw):
    base = {"messageId": "m1", "sender": "a@b.c", "subject": "Hi",
            "messageText": "x" * 40}
    base.update(kw)
    return {"data": {"messages": [base]}}


def test_gmail_uses_message_timestamp():
    eps = _normalize_result("gmail", "GMAIL_FETCH_EMAILS",
                            _mail(messageTimestamp="2026-11-26T09:55:55Z"))
    assert eps[0]["occurred_at"] == "2026-11-26T09:55:55Z"


def test_two_emails_keep_their_own_order():
    a = _normalize_result("gmail", "x", _mail(messageTimestamp="2026-11-01T10:00:00Z"))[0]
    b = _normalize_result("gmail", "x", _mail(messageTimestamp="2026-11-02T10:00:00Z"))[0]
    assert a["occurred_at"] < b["occurred_at"]
