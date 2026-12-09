"""GitHub and Google Calendar sync for the Composio connector.

These two apps cannot be synced with one flat request, which is why the original
config (list repositories; list issues with no repository; list calendar names)
returned almost nothing useful:

* GitHub issues and pull requests are listed per repository, so the sync lists the
  repositories first and then walks each one's issues and pull requests, page by
  page.
* Calendar events are listed over a time window, not "all of them".

Responses are searched for records by their fields (`_find_dicts`) instead of by a
fixed path. The exact nesting of Composio's reply is not guaranteed, and a parser
that assumes one shape silently returns nothing when it is wrong.

Each fetcher is a generator of (action_slug, raw_result) pairs, the same shape the
connector's other paths produce, and records what it reached in `st` (the coverage
stats): items fetched, pages, whether it reached the end, and any errors.
"""
import datetime
import sys

REPO_CAP = 50          # most recently updated repositories per sync
PAGE_SIZE = 100
PAGES_PER_REPO = 10    # 1,000 issues / pull requests per repository per sync
WINDOW_PAST_DAYS = 90
WINDOW_FUTURE_DAYS = 180


def _find_dicts(data, predicate, depth: int = 0, limit: int = 5000):
    """Records anywhere inside a reply that satisfy `predicate`.

    Does not descend into a record once it matches, so a pull request's nested
    `head.repo` is not mistaken for a repository of its own."""
    found = []

    def walk(node, d):
        if len(found) >= limit or d > 8:
            return
        if isinstance(node, dict):
            if predicate(node):
                found.append(node)
                return
            for v in node.values():
                walk(v, d + 1)
        elif isinstance(node, list):
            for v in node:
                walk(v, d + 1)

    walk(data, depth)
    return found


def _is_repo(d):
    return "full_name" in d and "id" in d


def _is_issue(d):
    return "number" in d and "title" in d


def _is_event(d):
    return "start" in d and ("summary" in d or "id" in d)


def _iso(since):
    return since.strftime("%Y-%m-%dT%H:%M:%SZ") if since else None


# ── GitHub ────────────────────────────────────────────────────────────────────

def github_fetch(execute, entity_id: str, since, st: dict):
    """Repositories, then every repository's issues and pull requests."""
    st["exhausted"] = True
    repos = []
    page = 1
    while page <= 3:                                   # 3 pages x 100 repos, then capped
        res = execute("GITHUB_LIST_REPOSITORIES_FOR_THE_AUTHENTICATED_USER",
                      {"per_page": PAGE_SIZE, "page": page, "sort": "updated",
                       "affiliation": "owner,collaborator,organization_member"},
                      entity_id=entity_id)
        batch = _find_dicts(res.get("data", res), _is_repo)
        st["pages"] += 1
        repos.extend(batch)
        yield "GITHUB_LIST_REPOSITORIES_FOR_THE_AUTHENTICATED_USER", \
            {"data": {"kind": "repo", "items": batch}}
        if len(batch) < PAGE_SIZE:
            break
        page += 1
    else:
        st["exhausted"] = False                        # more repositories than we read
    if len(repos) > REPO_CAP:
        repos = repos[:REPO_CAP]
        st["exhausted"] = False

    for repo in repos:
        full = repo.get("full_name") or ""
        owner, _, name = full.partition("/")
        if not owner or not name:
            continue
        for kind, slug, args in (
            ("issue", "GITHUB_LIST_REPOSITORY_ISSUES",
             {"owner": owner, "repo": name, "state": "all", "per_page": PAGE_SIZE,
              **({"since": _iso(since)} if since else {})}),
            ("pr", "GITHUB_LIST_PULL_REQUESTS",
             {"owner": owner, "repo": name, "state": "all", "sort": "updated",
              "direction": "desc", "per_page": PAGE_SIZE}),
        ):
            for page in range(1, PAGES_PER_REPO + 1):
                try:
                    res = execute(slug, dict(args, page=page), entity_id=entity_id)
                except Exception as exc:
                    # One repository the account cannot read must not stop the rest.
                    st["errors"].append(f"{full} {kind}: {str(exc)[:120]}")
                    print(f"[integrations] github {full} {kind} error: {exc}", file=sys.stderr)
                    break
                batch = _find_dicts(res.get("data", res), _is_issue)
                st["pages"] += 1
                yield slug, {"data": {"kind": kind, "repo": full, "items": batch}}
                # PRs come newest-updated first: once a page is entirely older than
                # the watermark there is nothing newer further on.
                if kind == "pr" and since and batch and all(
                        _parse_ts(i.get("updated_at")) and _parse_ts(i.get("updated_at")) < since
                        for i in batch):
                    break
                if len(batch) < PAGE_SIZE:
                    break
            else:
                st["exhausted"] = False                # hit the per-repository page cap


def _parse_ts(value):
    if not value:
        return None
    try:
        t = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return t.replace(tzinfo=None) if t.tzinfo else t
    except ValueError:
        return None


def normalize_github(data: dict, now: str) -> list:
    kind = data.get("kind")
    repo = data.get("repo", "")
    out = []
    for item in data.get("items") or []:
        if kind == "repo":
            title = item.get("full_name") or item.get("name") or ""
            desc = item.get("description") or ""
            extra = ", ".join(x for x in (item.get("language"),
                                          "archived" if item.get("archived") else "") if x)
            if not title:
                continue
            out.append({
                "source": "composio:github", "external_id": f"github:repo:{item.get('id')}",
                "title": title,
                "body": f"Repository {title}" + (f" ({extra})" if extra else "")
                        + (f"\n\n{desc[:1500]}" if desc else ""),
                "author": (item.get("owner") or {}).get("login", ""),
                "url": item.get("html_url", ""),
                "occurred_at": item.get("updated_at") or item.get("pushed_at") or now,
                "acl": ["everyone"],
            })
            continue
        if kind == "issue" and "pull_request" in item:
            continue            # the issues list also returns PRs; the PR list has them in full
        number, title = item.get("number"), item.get("title") or ""
        if not title:
            continue
        label = "PR" if kind == "pr" else "Issue"
        state = "merged" if item.get("merged_at") else (item.get("state") or "")
        labels = ", ".join(lb.get("name", "") for lb in (item.get("labels") or [])
                           if isinstance(lb, dict))
        assignees = ", ".join(a.get("login", "") for a in (item.get("assignees") or [])
                              if isinstance(a, dict))
        head = f"{label} {repo}#{number}: {title} [{state}]"
        meta = "; ".join(x for x in (
            f"labels: {labels}" if labels else "",
            f"assignees: {assignees}" if assignees else "",
            f"comments: {item.get('comments')}" if item.get("comments") else "") if x)
        body = (item.get("body") or "")[:2500]
        out.append({
            "source": "composio:github",
            "external_id": f"github:{kind}:{repo}#{number}",
            "title": f"{repo}#{number} {title}",
            "body": head + (f"\n{meta}" if meta else "") + (f"\n\n{body}" if body else ""),
            "author": (item.get("user") or {}).get("login", ""),
            "url": item.get("html_url", ""),
            "occurred_at": item.get("updated_at") or item.get("created_at") or now,
            "acl": ["everyone"],
        })
    return out


# ── Google Calendar ───────────────────────────────────────────────────────────

def calendar_fetch(execute, entity_id: str, since, st: dict):
    """Events across every calendar in a window around today.

    Events are re-read over the whole window on each sync (a meeting moved last week
    is still inside it) and the connector's `since` filter then keeps only those
    changed since the last sync. A moved or edited event is a new version of the same
    event id, which ingestion records as a replacement of the old one."""
    now = datetime.datetime.utcnow()
    start = now - datetime.timedelta(days=WINDOW_PAST_DAYS)
    end = now + datetime.timedelta(days=WINDOW_FUTURE_DAYS)
    res = execute("GOOGLECALENDAR_EVENTS_LIST_ALL_CALENDARS",
                  {"time_min": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                   "time_max": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                   "single_events": True, "response_detail": "full",
                   "max_results_per_calendar": 250},
                  entity_id=entity_id)
    st["pages"] += 1
    data = res.get("data", res)
    events = _find_dicts(data, _is_event)
    # The action has no page token. Reaching the per-calendar cap on any calendar
    # means events may be missing, so report it instead of claiming completeness.
    st["exhausted"] = False if len(events) >= 250 else True
    yield "GOOGLECALENDAR_EVENTS_LIST_ALL_CALENDARS", {"data": {"events": events}}


def _when(node):
    if isinstance(node, dict):
        return node.get("dateTime") or node.get("date") or ""
    return str(node or "")


def normalize_calendar(data: dict, now: str) -> list:
    out = []
    for ev in data.get("events") or []:
        if (ev.get("status") or "") == "cancelled":
            continue
        summary = ev.get("summary") or "(no title)"
        start, end = _when(ev.get("start")), _when(ev.get("end"))
        attendees = ", ".join(
            f"{a.get('displayName') or a.get('email', '')}"
            + (f" ({a['responseStatus']})" if a.get("responseStatus") else "")
            for a in (ev.get("attendees") or []) if isinstance(a, dict))
        organizer = (ev.get("organizer") or {}).get("email", "") \
            if isinstance(ev.get("organizer"), dict) else ""
        lines = [f"Meeting: {summary}", f"When: {start} to {end}"]
        if ev.get("location"):
            lines.append(f"Where: {ev['location']}")
        if organizer:
            lines.append(f"Organizer: {organizer}")
        if attendees:
            lines.append(f"Attendees: {attendees}")
        desc = (ev.get("description") or "")[:1500]
        out.append({
            "source": "composio:googlecalendar",
            "external_id": f"calendar:{ev.get('calendarId') or organizer or 'primary'}:{ev.get('id')}",
            "title": summary,
            "body": "\n".join(lines) + (f"\n\n{desc}" if desc else ""),
            "author": organizer,
            "url": ev.get("htmlLink", ""),
            "occurred_at": ev.get("updated") or start or now,
            "acl": ["everyone"],
        })
    return out
