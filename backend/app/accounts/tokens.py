"""Session tokens.

Access token: a short-lived JWT (HS256, settings.session_ttl_secs) naming the
user and their plan, checked on every request without touching the database
(Neon may be asleep). Refresh token: a long random string the app keeps in
DPAPI; the database stores only its SHA-256, so a database leak doesn't hand
out sessions. Refresh tokens rotate on every use.
"""
import hashlib
import secrets
import time

import jwt

from app.config import settings

_AUDIENCE = "pointr-app"
_ISSUER = "pointr-api"


class InvalidToken(Exception):
    pass


def issue_access(user_id: str, plan: str, now: float | None = None) -> str:
    now = time.time() if now is None else now
    claims = {
        "sub": user_id,
        "plan": plan,
        "iat": int(now),
        "exp": int(now) + settings.session_ttl_secs,
        "aud": _AUDIENCE,
        "iss": _ISSUER,
    }
    return jwt.encode(claims, settings.session_secret, algorithm="HS256")


def verify_access(token: str) -> dict:
    """The token's claims, or InvalidToken if it is forged, expired or not
    ours."""
    try:
        return jwt.decode(
            token, settings.session_secret, algorithms=["HS256"],
            audience=_AUDIENCE, issuer=_ISSUER, options={"require": ["sub", "exp"]},
        )
    except jwt.PyJWTError as e:
        raise InvalidToken(str(e)) from e


def new_refresh() -> str:
    return secrets.token_urlsafe(32)


def hash_refresh(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_code() -> str:
    """One-time codes and OAuth state values."""
    return secrets.token_urlsafe(32)
