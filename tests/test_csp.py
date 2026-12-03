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
