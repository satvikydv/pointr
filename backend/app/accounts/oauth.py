"""Google and GitHub sign-in: the OAuth 2.0 authorization-code flow with PKCE.

Written directly rather than through a library: two providers, three calls
each (authorize redirect, code-for-token exchange, who-is-this lookup), and
the state lives in Redis rather than in a cookie session.
"""
import base64
import hashlib
from dataclasses import dataclass
from urllib.parse import urlencode

import httpx2 as httpx

from app.config import settings

PROVIDERS = {
    "google": {
        "authorize": "https://accounts.google.com/o/oauth2/v2/auth",
        "token": "https://oauth2.googleapis.com/token",
        "scope": "openid email",
    },
    "github": {
        "authorize": "https://github.com/login/oauth/authorize",
        "token": "https://github.com/login/oauth/access_token",
        "scope": "read:user user:email",
    },
}


class OAuthError(Exception):
    pass


@dataclass
class Identity:
    provider: str
    provider_user_id: str
    email: str | None


def _client(provider: str) -> tuple[str, str]:
    if provider == "google":
        return settings.google_client_id, settings.google_client_secret
    if provider == "github":
        return settings.github_client_id, settings.github_client_secret
    raise OAuthError(f"unknown provider {provider!r}")


def configured(provider: str) -> bool:
    try:
        cid, secret = _client(provider)
    except OAuthError:
        return False
    return bool(cid and secret)


def redirect_uri(provider: str) -> str:
    return f"{settings.public_base_url}/auth/callback/{provider}"


def pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def authorize_url(provider: str, state: str, verifier: str) -> str:
    cid, _ = _client(provider)
    params = {
        "client_id": cid,
        "redirect_uri": redirect_uri(provider),
        "response_type": "code",
        "scope": PROVIDERS[provider]["scope"],
        "state": state,
        "code_challenge": pkce_challenge(verifier),
        "code_challenge_method": "S256",
    }
    if provider == "google":
        params["prompt"] = "select_account"
    return f"{PROVIDERS[provider]['authorize']}?{urlencode(params)}"


async def exchange_code(provider: str, code: str, verifier: str, http: httpx.AsyncClient) -> str:
    """The provider's access token for this sign-in."""
    cid, secret = _client(provider)
    res = await http.post(
        PROVIDERS[provider]["token"],
        data={
            "client_id": cid,
            "client_secret": secret,
            "code": code,
            "redirect_uri": redirect_uri(provider),
            "grant_type": "authorization_code",
            "code_verifier": verifier,
        },
        headers={"Accept": "application/json"},
    )
    body = res.json() if res.content else {}
    token = body.get("access_token") if isinstance(body, dict) else None
    if res.status_code != 200 or not token:
        raise OAuthError(f"{provider} token exchange failed ({res.status_code})")
    return token


async def fetch_identity(provider: str, access_token: str, http: httpx.AsyncClient) -> Identity:
    auth = {"Authorization": f"Bearer {access_token}", "Accept": "application/json"}
    if provider == "google":
        res = await http.get("https://openidconnect.googleapis.com/v1/userinfo", headers=auth)
        if res.status_code != 200:
            raise OAuthError(f"google userinfo failed ({res.status_code})")
        info = res.json()
        email = info.get("email") if info.get("email_verified") else None
        return Identity("google", str(info["sub"]), email)

    res = await http.get("https://api.github.com/user", headers=auth)
    if res.status_code != 200:
        raise OAuthError(f"github user failed ({res.status_code})")
    user = res.json()
    email = None
    emails = await http.get("https://api.github.com/user/emails", headers=auth)
    if emails.status_code == 200:
        for e in emails.json():
            if e.get("primary") and e.get("verified"):
                email = e.get("email")
                break
    return Identity("github", str(user["id"]), email)
