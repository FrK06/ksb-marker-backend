"""Firebase ID-token verification for the KSB Marker API.

Implements Spec 17 v5.2a sprints B2 (optional auth) and B2.1 (strict auth) on
the pre-modularisation monolith. This file moves to app/auth.py unchanged in B1.

Environment variables
---------------------
AUTH_MODE            "strict" (default) or "optional".
                     optional -> every request is served; the auth state is
                                 only logged (B2 behaviour).
                     strict   -> a missing or invalid token gets 401; a valid
                                 token outside the allowlist gets 403 (B2.1).
FIREBASE_PROJECT_ID  Firebase project that issues the tokens.
                     Default: webrag-451411.
AUTH_ALLOWED_EMAILS  Optional. Semicolon- or comma-separated email allowlist.
                     Empty -> any valid token for the project is accepted.
ALLOWED_ORIGINS      Optional. Semicolon- or comma-separated CORS origins.
                     Default: the two Firebase Hosting origins plus
                     http://localhost:3000.

Only the uid is logged, never the email address.

NOTE: l5/auth.py is an identical copy (the L5 service builds from l5/ on its
own, per ADR-013). Change both together.
"""

import logging
import os
import re
from typing import List, Optional

import firebase_admin
from fastapi import HTTPException, Request
from firebase_admin import auth as firebase_auth
from pydantic import BaseModel

logger = logging.getLogger("ksb_marker.auth")
if not logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
    logger.addHandler(_handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False

DEFAULT_ALLOWED_ORIGINS = [
    "https://webrag-451411.web.app",
    "https://webrag-451411.firebaseapp.com",
    "http://localhost:3000",
]


def _split(value: Optional[str]) -> List[str]:
    """Split a semicolon- or comma-separated env value into clean items."""
    return [item.strip() for item in re.split(r"[;,]", value or "") if item.strip()]


FIREBASE_PROJECT_ID = os.getenv("FIREBASE_PROJECT_ID", "webrag-451411")

AUTH_MODE = os.getenv("AUTH_MODE", "strict").strip().lower()
if AUTH_MODE not in ("strict", "optional"):
    raise ValueError("Environment variable 'AUTH_MODE' must be 'strict' or 'optional'")

AUTH_ALLOWED_EMAILS = {email.lower() for email in _split(os.getenv("AUTH_ALLOWED_EMAILS"))}

ALLOWED_ORIGINS = _split(os.getenv("ALLOWED_ORIGINS")) or DEFAULT_ALLOWED_ORIGINS

# Verification itself uses only the project ID and Google's public signing
# certificates, so no key file and no extra IAM role is needed. The Admin SDK
# still loads Application Default Credentials on first use: Cloud Run provides
# them automatically; for local runs do `gcloud auth application-default login`
# once, otherwise every token is logged as auth_state=invalid with
# error=DefaultCredentialsError.
if not firebase_admin._apps:
    firebase_admin.initialize_app(options={"projectId": FIREBASE_PROJECT_ID})

logger.info(
    "auth_config mode=%s project=%s allowlist_size=%d origins=%s",
    AUTH_MODE, FIREBASE_PROJECT_ID, len(AUTH_ALLOWED_EMAILS), ALLOWED_ORIGINS,
)


class CurrentUser(BaseModel):
    uid: str
    email: Optional[str] = None
    role: str = "dlc"


def _bearer_token(request: Request) -> Optional[str]:
    header = request.headers.get("Authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


def _reject(status_code: int, detail: str) -> None:
    headers = {"WWW-Authenticate": "Bearer"} if status_code == 401 else None
    raise HTTPException(status_code=status_code, detail=detail, headers=headers)


def get_current_user(request: Request) -> Optional[CurrentUser]:
    """FastAPI dependency for protected routes.

    Logs exactly one of four states per request:
    auth_state=valid | missing | invalid | forbidden.
    Returns the CurrentUser for a valid, allowed token. In optional mode it
    returns None for every other state instead of raising.
    """
    path = request.url.path
    strict = AUTH_MODE == "strict"

    token = _bearer_token(request)
    if token is None:
        logger.info("auth_state=missing mode=%s path=%s", AUTH_MODE, path)
        if strict:
            _reject(401, "Sign-in required. Please sign in again.")
        return None

    try:
        claims = firebase_auth.verify_id_token(token)
    except Exception as exc:  # expired, malformed, wrong project, bad signature
        logger.warning(
            "auth_state=invalid mode=%s path=%s error=%s",
            AUTH_MODE, path, type(exc).__name__,
        )
        if strict:
            _reject(401, "Your session is not valid. Please sign in again.")
        return None

    user = CurrentUser(
        uid=claims["uid"],
        email=(claims.get("email") or "").lower() or None,
        role=claims.get("role") or "dlc",
    )

    if AUTH_ALLOWED_EMAILS and user.email not in AUTH_ALLOWED_EMAILS:
        logger.warning("auth_state=forbidden mode=%s path=%s uid=%s", AUTH_MODE, path, user.uid)
        if strict:
            _reject(403, "This account is not authorised to use the KSB Marker.")
        return None

    logger.info("auth_state=valid mode=%s path=%s uid=%s", AUTH_MODE, path, user.uid)
    return user
