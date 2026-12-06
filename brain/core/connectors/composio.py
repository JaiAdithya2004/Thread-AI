"""
Integration connector — 1,047+ app integrations.

Internal implementation detail. Never expose vendor name to users.
"""
import os
import datetime
from .base import Connector
from brain.core.resilience import retry, get_breaker

# Per-request billing context set by the API layer (see llm._ContextDict for why
# this is not a plain module-level dict).
from brain.core.llm import _ContextDict
_billing_ctx = _ContextDict("composio_billing_ctx")

def set_billing_context(account_id: str):
    _billing_ctx["account_id"] = account_id

def clear_billing_context():
    _billing_ctx.clear()

def _account_id() -> str:
    return _billing_ctx.get("account_id", "")

_BASE = "https://backend.composio.dev/api/v3.1"

# Actions to pull per app during backfill/poll.
# Maps composio app slug → list of action slugs to execute.
# Add more from: https://composio.dev/toolkits
_APP_ACTIONS = {
    "gmail": [
        ("GMAIL_FETCH_EMAILS", {"max_results": 100, "query": "category:primary"}),
    ],
    "slack": [
        ("SLACK_LIST_CHANNELS", {}),
        ("SLACK_FETCH_MESSAGES", {"limit": 100}),
    ],
    "notion": [
        ("NOTION_SEARCH_NOTION_PAGE", {"query": "", "page_size": 50}),
    ],
    # googlecalendar and github: synced by multi-step fetchers (composio_apps.py).
    "googledrive": [
        ("GOOGLEDRIVE_LIST_FILES", {"mime_type": "application/vnd.google-apps.document"}),
    ],
    "linear": [
        ("LINEAR_LIST_ISSUES", {"first": 50}),
    ],
    "jira": [
        ("JIRA_GET_ALL_ISSUES_FROM_A_PROJECT", {"max_results": 50}),
    ],
    "hubspot": [
        ("HUBSPOT_LIST_CONTACTS", {"limit": 50}),
    ],
}

def _github_special(execute, entity_id, since, st):
    from brain.core.connectors.composio_apps import github_fetch
    return github_fetch(execute, entity_id, since, st)


def _calendar_special(execute, entity_id, since, st):
    from brain.core.connectors.composio_apps import calendar_fetch
    return calendar_fetch(execute, entity_id, since, st)


# Apps synced by a multi-step fetcher instead of the flat action list above.
_SPECIAL_FETCHERS = {"github": _github_special, "googlecalendar": _calendar_special}

_composio_breaker = get_breaker("composio", failure_threshold=5, recovery_timeout=60.0)


def _headers():
    key = os.getenv("COMPOSIO_API_KEY", "")
    return {"x-api-key": key, "Content-Type": "application/json"}


class ComposioClientError(RuntimeError):
    """Composio rejected the request (bad key, bad input, not found).

    Deterministic, so it is neither retried nor counted against the circuit
    breaker: a rejected request says nothing about whether Composio is healthy,
    and counting it let two bad calls lock every user out for a minute."""


def _request(method, path, *, params=None, body=None, timeout=20):
    import requests
    with _composio_breaker:
        resp = requests.request(method, f"{_BASE}{path}", headers=_headers(),
                                params=params, json=body, timeout=timeout)
        # Only server faults, timeouts and rate limits count as an unhealthy service.
        if resp.status_code >= 500 or resp.status_code in (408, 429):
            resp.raise_for_status()
    if resp.status_code >= 400:
        raise ComposioClientError(
            f"Composio returned HTTP {resp.status_code}: {resp.text[:200]}")
    return resp.json()


@retry(max_attempts=3, base_delay=1.0, max_delay=16.0, jitter=0.4,
       reraise_on=(ComposioClientError,))
def _get(path, params=None):
    return _request("GET", path, params=params, timeout=20)


@retry(max_attempts=3, base_delay=1.0, max_delay=16.0, jitter=0.4,
       reraise_on=(ComposioClientError,))
def _post(path, body):
    return _request("POST", path, body=body, timeout=30)


def list_connected_apps(user_id: str = None):
    """Return list of apps connected in Composio.
    If user_id is given, only returns connections for that entity (per-user isolation)."""
    try:
        params = {}
        if user_id:
            # The filter is `user_ids`. Composio silently ignores an unknown
            # parameter such as `user_id`, which returned every user's connections
            # in the project to whoever asked.
            params["user_ids"] = user_id
        data = _get("/connected_accounts", params=params or None)
        if user_id:
            # Never rely on the remote filter alone for isolation: also drop any
            # row that is explicitly owned by someone else.
            data = dict(data, items=[
                i for i in (data.get("items") or [])
                if (i.get("user_id") or i.get("userId") or user_id) == user_id
            ])
        return [
            {
                "id":       item.get("id") or item.get("nanoid", ""),
                "app":      (item.get("toolkit", {}).get("slug") or item.get("appName", "")).lower(),
                "appName":  item.get("toolkit", {}).get("name") or item.get("appName", ""),
                "name":     item.get("toolkit", {}).get("name") or item.get("appName", ""),
                "logo":     item.get("toolkit", {}).get("meta", {}).get("logo", ""),
                "status":   item.get("status", ""),
                "user_id":  item.get("userId") or item.get("user_id") or user_id or "default",
            }
            for item in (data.get("items") or [])
            if item.get("status", "").upper() in ("ACTIVE", "INITIATED", "CONNECTED")
        ]
    except Exception as e:
        raise RuntimeError(f"Composio API error: {e}")


def list_all_apps():
    """Return full catalog of available Composio apps (toolkits)."""
    try:
        data = _get("/toolkits", params={"limit": 200})
        return [
            {
                "slug":        item.get("slug", ""),
                "name":        item.get("name", ""),
                "logo":        (item.get("meta") or {}).get("logo", ""),
                "description": (item.get("meta") or {}).get("description", ""),
                "categories":  [(c.get("name","")) for c in (item.get("meta") or {}).get("categories", [])],
                "tools_count": (item.get("meta") or {}).get("tools_count", 0),
            }
            for item in (data.get("items") or [])
            if item.get("deprecated") is not True and not item.get("no_auth")
        ]
    except Exception as e:
        raise RuntimeError(f"Composio API error: {e}")


def _ensure_auth_config(app_slug: str) -> str:
    """Get or create a composio-managed auth_config for an app. Returns auth_config id."""
    # Check if one already exists
    data = _get("/auth_configs", params={"toolkit_slug": app_slug})
    items = data.get("items") or []

    def _id(it):
        # The list endpoint returns each config flat (`id`); creation wraps it in
        # `auth_config`. Reading the wrapped form here crashed with KeyError for
        # every app that already had a config, i.e. every app after its first use.
        return it.get("id") or (it.get("auth_config") or {}).get("id")

    # Prefer an enabled, Composio-managed config; fall back to any that has an id.
    usable = [i for i in items if _id(i)]
    usable.sort(key=lambda i: (
        not i.get("is_composio_managed", False),
        (i.get("status") or "ENABLED") != "ENABLED",
    ))
    if usable:
        return _id(usable[0])
    # Create a new managed auth config
    body = {
        "toolkit": {"slug": app_slug},
        "auth_config": {"type": "use_composio_managed_auth", "name": f"{app_slug}-managed"},
    }
    result = _post("/auth_configs", body)
    return result["auth_config"]["id"]


def disconnect_app(connected_account_id: str):
    """Delete a connected account by its ID."""
    import requests
    resp = requests.delete(
        f"{_BASE}/connected_accounts/{connected_account_id}",
        headers=_headers(), timeout=15
    )
    resp.raise_for_status()
    return {"ok": True}


def register_webhook_trigger(app_slug: str, entity_id: str, webhook_url: str) -> str:
    """
    Subscribe to push events for an app+entity via the triggers API.
    Returns the composio trigger_id, or empty string if registration fails
    (non-fatal - poll loop still works).
    """
    try:
        # Find the default trigger for this app (e.g. GMAIL_NEW_EMAIL)
        triggers_data = _get("/triggers", params={"toolkit_slug": app_slug, "limit": 10})
        triggers = triggers_data.get("items") or triggers_data.get("triggers") or []
        if not triggers:
            return ""
        trigger_slug = triggers[0].get("slug") or triggers[0].get("name", "")
        if not trigger_slug:
            return ""

        body = {
            "triggerName": trigger_slug,
            "entityId": entity_id,
            "config": {"webhook_url": webhook_url},
        }
        result = _post("/triggers/subscribe", body)
        trigger_id = result.get("triggerId") or result.get("trigger_id") or ""
        return trigger_id
    except Exception as e:
        import sys
        print(f"[integrations] webhook registration failed for {app_slug}: {e}", file=sys.stderr)
        return ""


def deregister_webhook_trigger(trigger_id: str) -> bool:
    """
    Unsubscribe a webhook trigger by its composio trigger_id.
    Non-fatal on failure.
    """
    if not trigger_id:
        return False
    try:
        import requests
        resp = requests.delete(
            f"{_BASE}/triggers/{trigger_id}",
            headers=_headers(), timeout=15,
        )
        resp.raise_for_status()
        return True
    except Exception as e:
        import sys
        print(f"[integrations] webhook deregistration failed for {trigger_id}: {e}", file=sys.stderr)
        return False


def get_connect_url(app_slug: str, user_id: str = "default", redirect_url: str = None):
    """Initiate OAuth for an app. Returns a URL the user opens in browser."""
    try:
        auth_config_id = _ensure_auth_config(app_slug)
        body = {
            "auth_config_id": auth_config_id,
            "user_id": user_id,
            "callback_url": redirect_url or "http://localhost:7070",
        }
        data = _post("/connected_accounts/link", body)
        return data.get("redirect_url") or data.get("redirectUrl") or ""
    except Exception as e:
        raise RuntimeError(f"Could not initiate OAuth for {app_slug}: {e}")


def execute_action(action_slug: str, arguments: dict, entity_id: str = "default",
                   connected_account_id: str = None):
    """Execute a Composio action and return raw result."""
    body = {
        "arguments": arguments,
        "user_id": entity_id,
    }
    if connected_account_id:
        body["connectedAccountId"] = connected_account_id
    return _post(f"/tools/execute/{action_slug}", body)


def _gmail_pages(args: dict, entity_id: str, since, max_pages: int = 100, state: dict = None):
    """Yield one raw result per page of GMAIL_FETCH_EMAILS until Gmail has no more.

    One request returns only part of a mailbox: the first sync used to ask once for
    100 and stopped there, and a later sync could never reach mail beyond its first
    page. Pages are kept small (a large page is refused as too big) and followed via
    nextPageToken. The category filter is kept on later syncs too, and the date
    window starts a day early because Gmail's `after:` has day granularity; the
    overlap is harmless since ingestion de-duplicates by content."""
    import sys
    args = dict(args, max_results=25)
    if since is not None:
        day = (since - datetime.timedelta(days=1)).strftime("%Y/%m/%d")
        args["query"] = f"{args.get('query') or 'category:primary'} after:{day}"
    token = None
    for page in range(max_pages):
        a = dict(args)
        if token:
            a["page_token"] = token
        res = execute_action("GMAIL_FETCH_EMAILS", a, entity_id=entity_id)
        data = res.get("data") if isinstance(res, dict) else None
        if state is not None:
            state["pages"] = state.get("pages", 0) + 1
            state["fetched"] = state.get("fetched", 0) + (
                len(data.get("messages") or []) if isinstance(data, dict) else 0)
        yield res
        token = data.get("nextPageToken") if isinstance(data, dict) else None
        if not token:
            if state is not None:
                state["exhausted"] = True     # Gmail said there is nothing further
            return
    if state is not None:
        state["exhausted"] = False            # stopped by the page cap, not by the end
    print(f"[integrations] gmail: stopped after {max_pages} pages; more mail remains "
          "and will be picked up on a later sync", file=sys.stderr)


def _filter_since(episodes: list, since: datetime.datetime) -> list:
    """Drop episodes whose occurred_at is older than `since`. Keeps episodes
    with unparseable or missing timestamps (safer to over-ingest than miss)."""
    out = []
    for ep in episodes:
        ts_raw = ep.get("occurred_at")
        if not ts_raw:
            out.append(ep)
            continue
        try:
            ts_str = str(ts_raw).replace("Z", "+00:00")
            ts = datetime.datetime.fromisoformat(ts_str)
            if ts.tzinfo is not None:
                ts = ts.replace(tzinfo=None)
            if ts >= since:
                out.append(ep)
        except Exception:
            out.append(ep)
    return out


def _normalize_result(app, action, raw_result) -> list:
    """Convert a Composio action result → list of Episode dicts."""
    episodes = []
    data = raw_result.get("response") or raw_result.get("data") or raw_result

    now = datetime.datetime.utcnow().isoformat()

    # GitHub and Calendar results come from multi-step fetchers (composio_apps) that
    # tag what they carry; they are shaped there, not guessed here.
    if app == "github" and isinstance(data, dict) and data.get("kind"):
        from brain.core.connectors.composio_apps import normalize_github
        return normalize_github(data, now)
    if app == "googlecalendar" and isinstance(data, dict) and "events" in data:
        from brain.core.connectors.composio_apps import normalize_calendar
        return normalize_calendar(data, now)

    if app == "gmail":
        # GMAIL_FETCH_EMAILS returns a list of email objects
        emails = data if isinstance(data, list) else data.get("messages", [])
        for email in emails:
            subject = email.get("subject") or "(no subject)"
            sender  = email.get("sender") or email.get("from", "unknown")
            body    = email.get("messageText") or email.get("body", "")
            # Composio names it messageTimestamp (ISO, when the mail was sent). Falling
            # back to "now" stamps every email with the sync time, so reconcile cannot
            # tell which email is newer and may drop the newer fact.
            date    = (email.get("messageTimestamp") or email.get("timestamp")
                       or email.get("date") or now)
            msg_id  = email.get("messageId") or email.get("id", "")
            if not body or len(body) < 20:
                continue
            episodes.append({
                "source":      "composio:gmail",
                "external_id": f"gmail:{msg_id}",
                "title":       subject,
                "body":        f"From: {sender}\nSubject: {subject}\n\n{body[:2000]}",
                "author":      sender,
                "url":         f"https://mail.google.com/mail/u/0/#inbox/{msg_id}",
                "occurred_at": date,
                "acl":         ["everyone"],
            })

    elif app == "slack":
        messages = data if isinstance(data, list) else data.get("messages", [])
        for msg in messages:
            text    = msg.get("text") or msg.get("content", "")
            user    = msg.get("user") or msg.get("username", "unknown")
            ts      = msg.get("ts") or msg.get("timestamp", now)
            channel = msg.get("channel", "")
            if not text or len(text) < 10:
                continue
            episodes.append({
                "source":      "composio:slack",
                "external_id": f"slack:{channel}:{ts}",
                "title":       f"#{channel}",
                "body":        text,
                "author":      user,
                "url":         "",
                "occurred_at": ts,
                "acl":         ["everyone"],
            })

    elif app in ("notion",):
        pages = data if isinstance(data, list) else data.get("pages", data.get("results", []))
        for page in pages:
            title   = page.get("title") or page.get("name") or "(untitled)"
            content = page.get("content") or page.get("body") or page.get("text", "")
            url     = page.get("url", "")
            edited  = page.get("lastEditedTime") or page.get("last_edited_time", now)
            pid     = page.get("id", "")
            if not content or len(content) < 30:
                continue
            episodes.append({
                "source":      "composio:notion",
                "external_id": f"notion:{pid}",
                "title":       title,
                "body":        f"{title}\n\n{content[:3000]}",
                "author":      "notion-user",
                "url":         url,
                "occurred_at": edited,
                "acl":         ["everyone"],
            })

    elif app == "github":
        items = data if isinstance(data, list) else data.get("items", data.get("repositories", []))
        for item in items:
            title = item.get("full_name") or item.get("title") or item.get("name", "")
            body  = item.get("body") or item.get("description") or ""
            url   = item.get("html_url") or item.get("url", "")
            date  = item.get("updated_at") or item.get("created_at", now)
            iid   = str(item.get("id") or item.get("number", ""))
            if not title:
                continue
            episodes.append({
                "source":      "composio:github",
                "external_id": f"github:{iid}",
                "title":       title,
                "body":        f"{title}\n\n{body[:2000]}" if body else title,
                "author":      (item.get("user") or {}).get("login", ""),
                "url":         url,
                "occurred_at": date,
                "acl":         ["everyone"],
            })

    elif app in ("linear", "jira"):
        items = data if isinstance(data, list) else data.get("issues", data.get("nodes", []))
        for item in items:
            title  = item.get("title") or item.get("summary", "")
            desc   = item.get("description") or ""
            url    = item.get("url") or item.get("htmlUrl", "")
            date   = item.get("updatedAt") or item.get("updated", now)
            status = item.get("state", {})
            state  = (status.get("name") if isinstance(status, dict) else str(status)) or ""
            iid    = str(item.get("id") or item.get("key", ""))
            if not title:
                continue
            episodes.append({
                "source":      f"composio:{app}",
                "external_id": f"{app}:{iid}",
                "title":       title,
                "body":        f"{title} [{state}]\n\n{desc[:2000]}" if desc else f"{title} [{state}]",
                "author":      (item.get("assignee") or {}).get("name", "") if isinstance(item.get("assignee"), dict) else "",
                "url":         url,
                "occurred_at": date,
                "acl":         ["everyone"],
            })

    else:
        # Generic fallback — dump raw JSON as body so it still gets extracted
        import json
        import hashlib
        body_text = json.dumps(data, indent=2)[:3000] if data else ""
        if body_text:
            stable_hash = hashlib.sha256(
                json.dumps(data, sort_keys=True).encode()
            ).hexdigest()[:16]
            episodes.append({
                "source":      f"composio:{app}",
                "external_id": f"composio:{app}:{action}:{stable_hash}",
                "title":       f"{app} - {action}",
                "body":        body_text,
                "author":      app,
                "url":         "",
                "occurred_at": now,
                "acl":         ["everyone"],
            })

    return episodes


class ComposioConnector(Connector):
    """
    Universal connector backed by Composio's 1,047+ app catalog.

    Usage:
      - Set COMPOSIO_API_KEY in .env
      - Connect apps at composio.dev/dashboard
      - Call backfill() or sync() and all connected apps are ingested
    """
    source = "composio"

    def __init__(self, app: str = None, user_id: str = None):
        """
        app:     optional Composio app slug to restrict to one app (e.g. "gmail").
        user_id: the caller's user identity — used as Composio entity_id so each
                 user's OAuth connection is isolated from teammates.
        """
        if not os.getenv("COMPOSIO_API_KEY"):
            raise RuntimeError(
                "COMPOSIO_API_KEY is not set.\n"
                "Sign up at composio.dev and add your API key to .env"
            )
        self.app = app
        self.user_id = user_id or "default"
        self._connected = None
        # Per-app account of the last fetch: what came back, whether it reached the
        # end, what failed. Read by the engine to build the coverage report.
        self.stats = {}

    def _connected_apps(self):
        if self._connected is None:
            # Filter to this user's connections only (per-user isolation)
            # Only this user's connections. There is deliberately no fallback to
            # "everyone's": a user with none of their own used to sync every other
            # user's mailbox into their workspace.
            self._connected = list_connected_apps(user_id=self.user_id) \
                if self.user_id and self.user_id != "default" else []
        return self._connected

    def backfill(self):
        return list(self._fetch(since=None))

    def poll(self, since: datetime.datetime = None):
        """Incremental poll. `since` is the last_synced_at watermark from DB.
        Defaults to 24h ago if not provided."""
        if since is None:
            since = datetime.datetime.utcnow() - datetime.timedelta(hours=24)
        return list(self._fetch(since=since))

    def normalize(self, raw):
        """Webhook path: raw Composio event → Episode dict."""
        app = raw.get("app", "composio")
        action = raw.get("action", "")
        results = _normalize_result(app, action, raw.get("data", {}))
        return results[0] if results else {
            "source": f"composio:{app}", "external_id": "",
            "title": action, "body": str(raw), "author": app,
            "url": "", "occurred_at": datetime.datetime.utcnow().isoformat(),
            "acl": ["everyone"],
        }

    def _fetch(self, since: datetime.datetime = None):
        connected = self._connected_apps()
        if not connected:
            raise RuntimeError(
                "No apps connected yet. Connect an integration from the Integrations tab."
            )

        # The watermark comes from the database timezone-aware, while the timestamps
        # compared against it are naive UTC. Mixing them raises, and a swallowed
        # error there silently disabled the "newer than" filter. Use naive UTC.
        if since is not None and since.tzinfo is not None:
            since = since.astimezone(datetime.timezone.utc).replace(tzinfo=None)

        acct_id = _account_id()
        total_calls = 0
        total_items = 0

        # Connector data is personal: one person's mailbox, calendar or
        # repositories are not their team's to read. Episodes are scoped to the
        # user who connected the account, and the facts extracted from them are
        # marked private to that owner.
        #
        # "default" means no caller identity reached the connector. Falling back
        # to "everyone" there would publish a mailbox to the whole workspace, so
        # the data stays owned by that sentinel and remains private rather than
        # becoming visible to all.
        acl_owner = self.user_id or "default"

        for account in connected:
            app = account["app"]
            if self.app and app != self.app:
                continue
            entity_id = account.get("user_id") or self.user_id
            actions = _APP_ACTIONS.get(app, [])
            st = self.stats.setdefault(app, {"fetched": 0, "kept": 0, "pages": 0,
                                             "exhausted": None, "errors": []})
            # Apps that need several dependent requests (list repos, then each repo's
            # issues) have their own fetcher, which records its own paging in `st`.
            special = app in _SPECIAL_FETCHERS
            if special:
                actions = [(app + "_sync", {})]
            for action_slug, args in actions:
                try:
                    if special:
                        page_state = {}
                        results = _SPECIAL_FETCHERS[app](execute_action, entity_id, since, st)
                    elif action_slug == "GMAIL_FETCH_EMAILS":
                        page_state = {}
                        results = _gmail_pages(args, entity_id, since, state=page_state)
                    else:
                        page_state = None
                        results = [execute_action(action_slug, args, entity_id=entity_id)]
                    for result in results:
                        if special:                      # (action_slug, raw result) pairs
                            action_slug, result = result
                        total_calls += 1
                        eps = list(_normalize_result(app, action_slug, result))
                        # Filter to items newer than watermark when possible
                        if since is not None:
                            eps = _filter_since(eps, since)
                        total_items += len(eps)
                        st["kept"] += len(eps)
                        if special:
                            st["fetched"] += len(eps)
                        elif page_state is None:       # no paging info for this app
                            st["fetched"] += len(eps)
                            st["pages"] += 1
                        for ep in eps:
                            ep["acl"] = acl_owner
                            # Carried through ingestion so extracted facts inherit
                            # ownership and stay private to the connecting user.
                            ep["owner_id"] = acl_owner
                            ep["visibility"] = "private"
                            yield ep
                    if page_state and not special:
                        st["fetched"] += page_state.get("fetched", 0)
                        st["pages"] += page_state.get("pages", 0)
                        st["exhausted"] = page_state.get("exhausted")
                except Exception as e:
                    import sys
                    st["errors"].append(f"{action_slug}: {str(e)[:160]}")
                    print(f"[integrations] {app}/{action_slug} error: {e}", file=sys.stderr)

        # Meter this run (fire-and-forget)
        try:
            from brain.core.db import BACKEND
            if BACKEND == "postgres" and acct_id:
                from brain.core.db_pg import record_integration_usage
                record_integration_usage(
                    account_id=acct_id,
                    provider="integrations",
                    api_calls=total_calls,
                    backfill_items=total_items if since is None else 0,
                    connected_accounts=len(connected),
                )
        except Exception as e:
            import sys
            print(f"[integrations] metering write failed: {e}", file=sys.stderr)
