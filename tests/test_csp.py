"""The page's security policy must let Clerk start.

With `script-src 'self'` the Clerk script (loaded from jsDelivr) is blocked, Clerk
never initialises, and the sign-in form falls back to the dev shortcut. Every
request then carries a token the server rejects and the user is bounced.
"""
import base64

from brain.wrappers import api


def _policy(monkeypatch, pk="pk_test_" + base64.b64encode(b"example-app-1.clerk.accounts.dev$").decode().rstrip("=")):
    monkeypatch.setenv("CLERK_PUBLISHABLE_KEY", pk)
    return api._content_security_policy()


def _directive(policy: str, name: str) -> str:
    for part in policy.split(";"):
        part = part.strip()
        if part.startswith(name + " "):
            return part
    return ""


def test_clerk_script_and_api_are_allowed(monkeypatch):
    p = _policy(monkeypatch)
    assert "https://cdn.jsdelivr.net" in _directive(p, "script-src")
    assert "https://example-app-1.clerk.accounts.dev" in _directive(p, "connect-src")
    assert "https://example-app-1.clerk.accounts.dev" in _directive(p, "script-src")


def test_policy_is_still_restrictive(monkeypatch):
    p = _policy(monkeypatch)
    assert "default-src 'self'" in p
    assert "frame-ancestors 'none'" in p
    assert "*;" not in p and " * " not in p and "script-src *" not in p


def test_policy_without_a_clerk_key_still_builds(monkeypatch):
    monkeypatch.delenv("CLERK_PUBLISHABLE_KEY", raising=False)
    assert "script-src" in api._content_security_policy()


def test_clerk_script_tag_carries_the_publishable_key(monkeypatch):
    """Clerk reads its key when the script runs; injecting it later is too late."""
    from fastapi.testclient import TestClient
    pk = "pk_test_" + base64.b64encode(b"example-app-1.clerk.accounts.dev$").decode().rstrip("=")
    monkeypatch.setenv("CLERK_PUBLISHABLE_KEY", pk)
    html = TestClient(api.app).get("/app").text
    tag = html[html.index("<script data-clerk-publishable-key"):]
    tag = tag[: tag.index(">")]
    assert pk in tag and "clerk.browser.js" in tag
    assert "@5/" not in tag   # pinned, not floating


def test_page_uses_clerk_v5_client_resources():
    """In clerk-js v5 signIn/signUp live on Clerk.client; Clerk.signIn is undefined,
    which made every email sign-in fail before reaching Clerk."""
    from pathlib import Path
    page = (Path(api.__file__).parent / "webapp" / "index.html").read_text(encoding="utf-8")
    assert "_clerk.signIn" not in page and "_clerk.signUp" not in page
    assert "_clerk.client.signIn.create" in page
    assert "_clerk.client.signUp.create" in page


def test_signup_supplies_a_username_when_clerk_requires_one():
    from pathlib import Path
    page = (Path(api.__file__).parent / "webapp" / "index.html").read_text(encoding="utf-8")
    assert "_supplyUsername" in page and "includes('username')" in page
