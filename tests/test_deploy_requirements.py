"""The deployed function installs api/requirements.txt, not the root file.

A package missing from it only shows up in production, as a 401 on every request
(PyJWT cannot verify Clerk's RS256 tokens without `cryptography`). These tests
fail fast instead.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _names(path: Path) -> set:
    out = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            out.add(re.split(r"[<>=\[ ;]", line, 1)[0].lower())
    return out


def test_deployed_requirements_include_what_sign_in_needs():
    deployed = _names(ROOT / "api" / "requirements.txt")
    for pkg in ("pyjwt", "cryptography", "requests", "psycopg2-binary", "fastapi"):
        assert pkg in deployed, f"{pkg} missing from api/requirements.txt"


def test_clerk_rs256_verification_is_available():
    import jwt
    assert hasattr(jwt.algorithms, "RSAAlgorithm")
