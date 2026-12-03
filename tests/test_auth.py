"""Release-gate checks for auth.py (run: python -m pytest tests/test_auth.py -v).

Covers every auth state in both modes without calling Firebase: the token
verifier is replaced by a stub. Run from the backend repo root.
"""
import importlib
import sys
from pathlib import Path

import pytest
from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

GOOD = {"uid": "uid_good", "email": "Staff@Example.com"}


def build(monkeypatch, mode, allowlist=""):
    monkeypatch.setenv("AUTH_MODE", mode)
    monkeypatch.setenv("AUTH_ALLOWED_EMAILS", allowlist)
    monkeypatch.delenv("ALLOWED_ORIGINS", raising=False)
    import auth
    auth = importlib.reload(auth)

    def fake_verify(token):
        if token == "good":
            return dict(GOOD)
        raise ValueError("bad token")

    monkeypatch.setattr(auth.firebase_auth, "verify_id_token", fake_verify)

    app = FastAPI()
    app.add_middleware(
        CORSMiddleware,
        allow_origins=auth.ALLOWED_ORIGINS,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
    )

    @app.post("/assess")
    def assess(user=Depends(auth.get_current_user)):
        return {"uid": user.uid if user else None}

    @app.get("/health")
    def health():
        return {"status": "ok"}

    return TestClient(app)


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def test_strict_is_the_default(monkeypatch):
    monkeypatch.delenv("AUTH_MODE", raising=False)
    import auth
    assert importlib.reload(auth).AUTH_MODE == "strict"


def test_unknown_mode_refuses_to_start(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "off")
    import auth
    with pytest.raises(ValueError):
        importlib.reload(auth)


def test_strict_missing_token_is_401(monkeypatch):
    res = build(monkeypatch, "strict").post("/assess")
    assert res.status_code == 401
    assert res.headers["www-authenticate"] == "Bearer"


def test_strict_invalid_token_is_401(monkeypatch):
    assert build(monkeypatch, "strict").post("/assess", headers=bearer("bad")).status_code == 401


def test_strict_non_bearer_scheme_is_401(monkeypatch):
    res = build(monkeypatch, "strict").post("/assess", headers={"Authorization": "Basic good"})
    assert res.status_code == 401


def test_strict_valid_token_is_200(monkeypatch):
    res = build(monkeypatch, "strict").post("/assess", headers=bearer("good"))
    assert res.status_code == 200 and res.json() == {"uid": "uid_good"}


def test_strict_allowlist_blocks_other_accounts(monkeypatch):
    client = build(monkeypatch, "strict", allowlist="someone.else@example.com")
    assert client.post("/assess", headers=bearer("good")).status_code == 403


def test_strict_allowlist_is_case_insensitive_and_accepts_both_separators(monkeypatch):
    for allowlist in ("a@example.com;staff@example.com", "a@example.com, STAFF@example.com"):
        client = build(monkeypatch, "strict", allowlist=allowlist)
        assert client.post("/assess", headers=bearer("good")).status_code == 200


@pytest.mark.parametrize("headers", [{}, bearer("bad"), bearer("good")])
def test_optional_mode_never_blocks(monkeypatch, headers):
    assert build(monkeypatch, "optional").post("/assess", headers=headers).status_code == 200


def test_optional_mode_reports_no_user_when_outside_allowlist(monkeypatch):
    client = build(monkeypatch, "optional", allowlist="someone.else@example.com")
    assert client.post("/assess", headers=bearer("good")).json() == {"uid": None}


def test_health_stays_public(monkeypatch):
    assert build(monkeypatch, "strict").get("/health").status_code == 200


def test_cors_allows_hosting_origin_and_blocks_others(monkeypatch):
    client = build(monkeypatch, "strict")
    preflight = {"Access-Control-Request-Method": "POST",
                 "Access-Control-Request-Headers": "authorization"}
    ok = client.options("/assess", headers={"Origin": "https://webrag-451411.web.app", **preflight})
    assert ok.status_code == 200
    assert ok.headers["access-control-allow-origin"] == "https://webrag-451411.web.app"
    bad = client.options("/assess", headers={"Origin": "https://evil.example", **preflight})
    assert bad.status_code == 400
    assert "access-control-allow-origin" not in bad.headers
