"""GitHub and Calendar sync: multi-step fetch, paging, normalization, coverage flags.

Uses fake replies shaped like the providers' APIs. They were NOT checked against a
live GitHub or Google Calendar connection."""
import datetime
from unittest import mock

from brain.core.connectors import composio as c
from brain.core.connectors import composio_apps as a


def _stats():
    return {"fetched": 0, "kept": 0, "pages": 0, "exhausted": None, "errors": []}


def _repo(i):
    return {"id": i, "full_name": f"acme/r{i}", "description": "d", "updated_at": "2026-11-01T00:00:00Z"}


def _issue(n, pr=False, state="open"):
    d = {"number": n, "title": f"Issue {n}", "state": state, "body": "details",
         "user": {"login": "ann"}, "labels": [{"name": "bug"}], "assignees": [{"login": "bob"}],
         "html_url": f"https://github.com/acme/r1/issues/{n}", "updated_at": "2026-11-02T00:00:00Z"}
    if pr:
        d["pull_request"] = {"url": "x"}
    return d


def test_github_walks_repos_then_each_repos_issues_and_prs():
    calls = []

    def fake(slug, args, entity_id=None):
        calls.append((slug, dict(args)))
        if slug.startswith("GITHUB_LIST_REPOSITORIES"):
            return {"data": {"details": [_repo(1), _repo(2)]}}      # nesting is not assumed
        if slug == "GITHUB_LIST_REPOSITORY_ISSUES":
            return {"data": [_issue(1), _issue(2, pr=True)]}
        return {"data": {"pull_requests": [dict(_issue(2, pr=True), merged_at="2026-11-03T00:00:00Z")]}}

    st = _stats()
    pairs = list(a.github_fetch(fake, "u", None, st))
    slugs = [s for s, _ in calls]
    assert slugs.count("GITHUB_LIST_REPOSITORY_ISSUES") == 2 and slugs.count("GITHUB_LIST_PULL_REQUESTS") == 2
    issue_call = next(args for s, args in calls if s == "GITHUB_LIST_REPOSITORY_ISSUES")
    assert issue_call["owner"] == "acme" and issue_call["repo"] == "r1" and issue_call["state"] == "all"
    assert st["exhausted"] is True and not st["errors"] and st["pages"] >= 5
    eps = [e for slug, res in pairs for e in c._normalize_result("github", slug, res)]
    ids = {e["external_id"] for e in eps}
    assert "github:repo:1" in ids and "github:issue:acme/r1#1" in ids
    assert "github:pr:acme/r1#2" in ids
    assert "github:issue:acme/r1#2" not in ids        # a PR returned by the issues list is not an issue
    pr = next(e for e in eps if e["external_id"] == "github:pr:acme/r1#2")
    assert "[merged]" in pr["body"] and "PR acme/r1#2" in pr["body"]
    iss = next(e for e in eps if e["external_id"] == "github:issue:acme/r1#1")
    assert "labels: bug" in iss["body"] and "assignees: bob" in iss["body"]


def test_github_pages_through_a_busy_repository_and_stops_at_the_end():
    def fake(slug, args, entity_id=None):
        if slug.startswith("GITHUB_LIST_REPOSITORIES"):
            return {"data": [_repo(1)]}
        if slug == "GITHUB_LIST_REPOSITORY_ISSUES":
            n = 100 if args["page"] < 3 else 7
            return {"data": [_issue(args["page"] * 1000 + i) for i in range(n)]}
        return {"data": []}
    st = _stats()
    pairs = list(a.github_fetch(fake, "u", None, st))
    issue_pages = [r for s, r in pairs if s == "GITHUB_LIST_REPOSITORY_ISSUES"]
    assert len(issue_pages) == 3 and st["exhausted"] is True


def test_github_runaway_repository_is_reported_partial_not_complete():
    def fake(slug, args, entity_id=None):
        if slug.startswith("GITHUB_LIST_REPOSITORIES"):
            return {"data": [_repo(1)]}
        if slug == "GITHUB_LIST_REPOSITORY_ISSUES":
            return {"data": [_issue(args["page"] * 1000 + i) for i in range(100)]}
        return {"data": []}
    st = _stats()
    list(a.github_fetch(fake, "u", None, st))
    assert st["exhausted"] is False


def test_one_unreadable_repository_does_not_stop_the_others():
    def fake(slug, args, entity_id=None):
        if slug.startswith("GITHUB_LIST_REPOSITORIES"):
            return {"data": [_repo(1), _repo(2)]}
        if args.get("repo") == "r1":
            raise RuntimeError("403 forbidden")
        return {"data": [_issue(5)]} if slug == "GITHUB_LIST_REPOSITORY_ISSUES" else {"data": []}
    st = _stats()
    pairs = list(a.github_fetch(fake, "u", None, st))
    assert any("acme/r1" in e for e in st["errors"])
    assert any(r["data"].get("repo") == "acme/r2" and r["data"]["items"] for _, r in pairs)


def test_incremental_github_sends_since_to_the_issue_list():
    seen = {}
    def fake(slug, args, entity_id=None):
        if slug.startswith("GITHUB_LIST_REPOSITORIES"):
            return {"data": [_repo(1)]}
        if slug == "GITHUB_LIST_REPOSITORY_ISSUES":
            seen.update(args)
        return {"data": []}
    list(a.github_fetch(fake, "u", datetime.datetime(2026, 11, 5, 8, 30), _stats()))
    assert seen["since"] == "2026-11-05T08:30:00Z"


def _event(i, **kw):
    return dict({"id": f"e{i}", "summary": f"Standup {i}", "status": "confirmed",
                 "start": {"dateTime": "2026-12-08T09:00:00+05:30"},
                 "end": {"dateTime": "2026-12-08T09:30:00+05:30"},
                 "organizer": {"email": "boss@acme.com"}, "location": "Meet",
                 "attendees": [{"email": "me@acme.com", "responseStatus": "accepted"}],
                 "description": "Daily sync", "updated": "2026-12-01T10:00:00Z",
                 "htmlLink": "https://calendar.google.com/e"}, **kw)


def test_calendar_requests_a_window_and_shapes_events():
    seen = {}
    def fake(slug, args, entity_id=None):
        seen.update(args)
        return {"data": {"calendars": [{"id": "primary", "items": [_event(1), _event(2, status="cancelled")]}]}}
    st = _stats()
    (slug, res), = list(a.calendar_fetch(fake, "u", None, st))
    assert seen["time_min"] < seen["time_max"] and seen["single_events"] is True
    eps = c._normalize_result("googlecalendar", slug, res)
    assert len(eps) == 1                                  # the cancelled event is dropped
    e = eps[0]
    assert e["title"] == "Standup 1" and "Attendees: me@acme.com (accepted)" in e["body"]
    assert "When: 2026-12-08T09:00:00+05:30" in e["body"] and e["occurred_at"] == "2026-12-01T10:00:00Z"
    assert st["exhausted"] is True


def test_calendar_hitting_the_per_calendar_cap_is_reported_partial():
    def fake(slug, args, entity_id=None):
        return {"data": {"events": [_event(i) for i in range(250)]}}
    st = _stats()
    list(a.calendar_fetch(fake, "u", None, st))
    assert st["exhausted"] is False


def test_a_moved_event_keeps_its_id_so_ingestion_replaces_it():
    first = c._normalize_result("googlecalendar", "x", {"data": {"events": [_event(1)]}})[0]
    moved = c._normalize_result("googlecalendar", "x", {"data": {"events": [
        _event(1, start={"dateTime": "2026-12-09T09:00:00+05:30"}, updated="2026-12-02T10:00:00Z")]}})[0]
    assert first["external_id"] == moved["external_id"] and first["body"] != moved["body"]


def test_connector_runs_the_special_fetchers_and_records_coverage():
    def fake(slug, args, entity_id=None):
        if slug.startswith("GITHUB_LIST_REPOSITORIES"):
            return {"data": [_repo(1)]}
        if slug == "GITHUB_LIST_REPOSITORY_ISSUES":
            return {"data": [_issue(1)]}
        return {"data": []}
    with mock.patch.dict("os.environ", {"COMPOSIO_API_KEY": "k"}), \
         mock.patch.object(c, "execute_action", side_effect=fake), \
         mock.patch.object(c, "list_connected_apps",
                           return_value=[{"app": "github", "user_id": "u1"}]):
        conn = c.ComposioConnector(app="github", user_id="u1")
        eps = conn.backfill()
    assert {e["external_id"] for e in eps} >= {"github:repo:1", "github:issue:acme/r1#1"}
    assert all(e["acl"] == "u1" and e["visibility"] == "private" for e in eps)
    st = conn.stats["github"]
    assert st["exhausted"] is True and st["fetched"] == len(eps) and st["pages"] >= 3


def test_an_aware_watermark_from_the_database_does_not_break_an_incremental_sync():
    """since arrives timezone-aware from Postgres; comparing it with naive timestamps raised."""
    def fake(slug, args, entity_id=None):
        if slug.startswith("GITHUB_LIST_REPOSITORIES"):
            return {"data": [_repo(1)]}
        if slug == "GITHUB_LIST_PULL_REQUESTS":
            return {"data": [dict(_issue(3, pr=True), updated_at="2026-01-01T00:00:00Z")]}
        return {"data": []}
    since = datetime.datetime(2026, 12, 1, tzinfo=datetime.timezone.utc)
    with mock.patch.dict("os.environ", {"COMPOSIO_API_KEY": "k"}), \
         mock.patch.object(c, "execute_action", side_effect=fake), \
         mock.patch.object(c, "list_connected_apps", return_value=[{"app": "github", "user_id": "u1"}]):
        conn = c.ComposioConnector(app="github", user_id="u1")
        eps = conn.poll(since=since)
    assert conn.stats["github"]["errors"] == []
    assert not any(e["external_id"].startswith("github:pr:") for e in eps)   # older than the watermark


def test_calendar_events_get_their_own_extraction_criteria():
    from brain.core.extract import criteria_for
    assert "attendees" in criteria_for("composio:googlecalendar").lower()
    assert criteria_for("composio:googlecalendar") != criteria_for("composio:slack")
