"""Sign-in for the desktop app.

  1. The app opens the browser at /auth/start?provider=google&app_state=<x>
     (app_state is a random value the app keeps, to recognise its own flow).
  2. The browser goes through Google or GitHub and comes back to
     /auth/callback/<provider>, where the account is created or found.
  3. That page sends the browser on to pointr://auth?code=<one-time code>
     &state=<app_state>, which Windows hands to the app.
  4. The app swaps the code for its tokens at POST /auth/exchange.

/auth/refresh rotates the refresh token, /auth/logout revokes it, and
/api/me reports the account and today's credits. Everything returns 404
while accounts are disabled.
"""
import datetime as dt
import html
from urllib.parse import urlencode

import httpx2 as httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field

from app.accounts import abuse, billing, credits, kv, oauth, runtime, tokens
from app.config import settings
from app.rate_limit import rate_limit
from app.security import verify_client_key

router = APIRouter()
me_router = APIRouter()

STATE_TTL = 600
CODE_TTL = 120


def _enabled():
    if not settings.accounts_enabled:
        raise HTTPException(status_code=404)


def _page(title: str, body: str, redirect: str | None = None) -> HTMLResponse:
    """The small page the browser shows at the end of sign-in."""
    refresh = f'<meta http-equiv="refresh" content="0;url={html.escape(redirect)}">' if redirect else ""
    link = f'<p><a href="{html.escape(redirect)}">Open Pointr</a></p>' if redirect else ""
    return HTMLResponse(
        f"<!doctype html><html><head><meta charset='utf-8'><title>{html.escape(title)}</title>{refresh}"
        "<style>body{font-family:system-ui,sans-serif;background:#12151c;color:#eef1f7;display:grid;"
        "place-items:center;height:100vh;margin:0}main{text-align:center}a{color:#7aa2ff}</style></head>"
        f"<body><main><h1>{html.escape(title)}</h1><p>{html.escape(body)}</p>{link}</main></body></html>",
        status_code=200 if redirect else 400,
    )


@router.get("/auth/start", dependencies=[Depends(_enabled), Depends(rate_limit)])
async def start(provider: str, app_state: str):
    if provider not in oauth.PROVIDERS or not oauth.configured(provider):
        raise HTTPException(status_code=400, detail="Unknown sign-in provider")
    if not 16 <= len(app_state) <= 128:
        raise HTTPException(status_code=400, detail="Bad app_state")
    state, verifier = tokens.new_code(), tokens.new_code()
    await kv.put(f"oauth:{state}", {"provider": provider, "verifier": verifier, "app_state": app_state}, STATE_TTL)
    return RedirectResponse(oauth.authorize_url(provider, state, verifier), status_code=302)


async def _http() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=10)


@router.get("/auth/callback/{provider}", dependencies=[Depends(_enabled)])
async def callback(provider: str, request: Request, code: str = "", state: str = "", error: str = ""):
    pending = await kv.take(f"oauth:{state}") if state else None
    if not pending or pending.get("provider") != provider:
        return _page("Sign-in expired", "Start signing in again from Pointr.")
    if error or not code:
        return _page("Sign-in cancelled", "You can close this tab and try again from Pointr.")
    try:
        async with await _http() as http:
            token = await oauth.exchange_code(provider, code, pending["verifier"], http)
            identity = await oauth.fetch_identity(provider, token, http)
    except (oauth.OAuthError, httpx.HTTPError, KeyError, ValueError) as e:
        print(f"[auth] {provider} sign-in failed: {e}", flush=True)
        return _page("Sign-in failed", "Something went wrong talking to the provider. Try again from Pointr.")

    store = runtime.state.store
    key = abuse.email_key(identity.email)
    if await store.find_user(identity.provider, identity.provider_user_id) is None:
        # A new account: one per verified, non-disposable inbox.
        refusal = abuse.new_account_refusal(identity.email)
        if refusal:
            return _page(*refusal)
        other = await store.find_by_email_key(key)
        if other:
            return _page(*abuse.duplicate_email_message(other["provider"]))
    user = await store.upsert_user(identity.provider, identity.provider_user_id, identity.email, key)
    one_time = tokens.new_code()
    await kv.put(f"authcode:{one_time}", {"user_id": user["id"]}, CODE_TTL)
    target = "pointr://auth?" + urlencode({"code": one_time, "state": pending["app_state"]})
    return _page("Signed in", "You can go back to Pointr now.", redirect=target)


class CodeBody(BaseModel):
    code: str
    # Hashed machine id from the app (never the raw id), for the per-device
    # cap on free accounts.
    device: str = Field(min_length=16, max_length=128)


class RefreshBody(BaseModel):
    refresh_token: str


async def _session_for(user: dict) -> dict:
    refresh = tokens.new_refresh()
    expires = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=settings.refresh_ttl_days)
    await runtime.state.store.create_session(user["id"], tokens.hash_refresh(refresh), expires)
    return _tokens_body(user, refresh)


def _tokens_body(user: dict, refresh: str) -> dict:
    return {
        "access_token": tokens.issue_access(user["id"], user["plan"]),
        "refresh_token": refresh,
        "expires_in": settings.session_ttl_secs,
        "user": {"id": user["id"], "email": user.get("email"), "plan": user["plan"]},
    }


@router.post("/auth/exchange", dependencies=[Depends(_enabled), Depends(verify_client_key), Depends(rate_limit)])
async def exchange(body: CodeBody):
    found = await kv.take(f"authcode:{body.code}")
    if not found:
        raise HTTPException(status_code=401, detail={"error": "invalid_code"})
    user = await runtime.state.store.get_user(found["user_id"])
    if not user:
        raise HTTPException(status_code=401, detail={"error": "invalid_code"})
    await abuse.check_device(runtime.state.store, body.device, user)
    return await _session_for(user)


@router.post("/auth/refresh", dependencies=[Depends(_enabled), Depends(verify_client_key), Depends(rate_limit)])
async def refresh(body: RefreshBody):
    new = tokens.new_refresh()
    expires = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=settings.refresh_ttl_days)
    user_id = await runtime.state.store.rotate_session(
        tokens.hash_refresh(body.refresh_token), tokens.hash_refresh(new), expires)
    user = await runtime.state.store.get_user(user_id) if user_id else None
    if not user:
        raise HTTPException(status_code=401, detail={"error": "invalid_refresh"})
    return _tokens_body(user, new)


@router.post("/auth/logout", status_code=204, dependencies=[Depends(_enabled), Depends(verify_client_key)])
async def logout(body: RefreshBody):
    await runtime.state.store.revoke_session(tokens.hash_refresh(body.refresh_token))


@me_router.get("/me", dependencies=[Depends(_enabled)])
async def me(authorization: str | None = Header(default=None)):
    claims = billing.claims_from(authorization)
    if not claims:
        raise HTTPException(status_code=401, detail={"error": "sign_in_required"})
    user = await runtime.state.store.get_user(claims["sub"])
    if not user:
        raise HTTPException(status_code=401, detail={"error": "invalid_token"})
    allowance = credits.allowance(user["plan"])
    used = await credits.used(user["id"])
    return {
        "user": {"id": user["id"], "email": user.get("email"), "plan": user["plan"]},
        "credits": {
            "allowance": allowance,
            "used": used,
            "remaining": max(0, allowance - used),
            "resets_at": credits.resets_at(),
        },
    }
