"""Gmail sync follows every page and keeps its filters on incremental syncs."""
import datetime
from unittest import mock
from brain.core.connectors import composio as c


def _page(n, token=None):
    msgs = [{"messageId": f"m{n}-{i}", "sender": "a@b.c", "subject": "s",
             "messageText": "x" * 40, "messageTimestamp": "2026-11-01T10:00:00Z"} for i in range(2)]
    return {"data": {"messages": msgs, **({"nextPageToken": token} if token else {})}}


def test_pages_are_followed_until_gmail_has_no_more():
    seq = [_page(1, "t1"), _page(2, "t2"), _page(3)]
    calls = []
    def fake(slug, args, entity_id="x"):
        calls.append(dict(args))
        return seq[len(calls) - 1]
    with mock.patch.object(c, "execute_action", side_effect=fake):
        pages = list(c._gmail_pages({"query": "category:primary"}, "u", None))
    assert len(pages) == 3
    assert "page_token" not in calls[0] and calls[1]["page_token"] == "t1" and calls[2]["page_token"] == "t2"
    assert all(a["max_results"] == 25 for a in calls)


def test_incremental_keeps_primary_filter_and_starts_a_day_early():
    seen = {}
    def fake(slug, args, entity_id="x"):
        seen.update(args)
        return _page(1)
    since = datetime.datetime(2026, 11, 10, 8, 0)
    with mock.patch.object(c, "execute_action", side_effect=fake):
        list(c._gmail_pages({"query": "category:primary"}, "u", since))
    assert seen["query"] == "category:primary after:2026/11/09"


def test_page_cap_stops_a_runaway_loop():
    def fake(slug, args, entity_id="x"):
        return _page(1, "again")
    with mock.patch.object(c, "execute_action", side_effect=fake):
        assert len(list(c._gmail_pages({}, "u", None, max_pages=4))) == 4
