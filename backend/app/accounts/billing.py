"""Who pays for a request, and charging for it afterwards.

admit() runs before a model-calling route does any work:
  - accounts off: BYOK exactly as before, no questions asked;
  - the request brings its own key for its provider: BYOK, free and
    unlimited (signed in or not);
  - no key of its own: runs on Pointr's key, needs a signed-in account (401)
    with enough credits left today (402), within its per-minute limit (429).

sink() is registered with services.usage: every model call made for a
signed-in user is charged to their daily credits (hosted calls only; BYOK
costs 0) and queued for the usage ledger.
"""
import asyncio
import datetime as dt
from dataclasses import dataclass
from decimal import Decimal

from fastapi import HTTPException

from app.accounts import abuse, credits, runtime, tokens
from app.config import settings
from app.services.llm import get_llm, normalize_provider


@dataclass
class Admission:
    llm: object
    user_id: str | None
    byok: bool
    plan: str | None = None


def _own_key(req) -> str:
    if normalize_provider(getattr(req, "provider", None)) == "openai":
        return getattr(req, "openai_api_key", "") or ""
    return getattr(req, "gemini_api_key", "") or ""


def claims_from(authorization: str | None) -> dict | None:
    """The signed-in user's token claims, None when no token was sent, or 401
    for a token that is bad or expired (the app then refreshes it)."""
    if not authorization:
        return None
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(status_code=401, detail={"error": "invalid_token"})
    try:
        return tokens.verify_access(token)
    except tokens.InvalidToken:
        raise HTTPException(status_code=401, detail={"error": "invalid_token"})


async def admit(req, kind: str, authorization: str | None, make_llm=get_llm) -> Admission:
    """`make_llm` is the route's own get_llm, so tests that replace it there
    keep working."""
    if not settings.accounts_enabled:
        return Admission(make_llm(req.provider, req.model, req.gemini_api_key, req.openai_api_key), None, True)

    claims = claims_from(authorization)
    user_id = claims["sub"] if claims else None
    plan = claims.get("plan", "free") if claims else None

    if _own_key(req):
        return Admission(make_llm(req.provider, req.model, req.gemini_api_key, req.openai_api_key), user_id, True, plan)

    if not claims:
        raise HTTPException(status_code=401, detail={"error": "sign_in_required"})
    await abuse.user_rate_limit(user_id)
    left = await credits.remaining(user_id, plan)
    if left < settings.typical_credits.get(kind, 5):
        raise HTTPException(status_code=402, detail={
            "error": "out_of_credits", "remaining": max(0, left), "resets_at": credits.resets_at(),
        })
    llm = make_llm(settings.hosted_provider, settings.hosted_model,
                   settings.gemini_api_key, settings.openai_api_key)
    return Admission(llm, user_id, False, plan)


_pending: set = set()


def _spawn(coro):
    """Runs a charge in the background of the current event loop, keeping a
    reference until it finishes. Outside a loop (the Celery worker), there is
    nothing signed in to charge."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        coro.close()
        return
    task = loop.create_task(coro)
    _pending.add(task)
    task.add_done_callback(_pending.discard)


def sink(line: dict, u, user_id: str | None):
    if not user_id:
        return
    byok = bool(line.get("byok", True))
    cost = line.get("cost_usd")
    charged = 0 if byok else credits.credits_for(cost, line.get("kind", ""))
    if charged:
        _spawn(credits.charge(user_id, charged))
    if runtime.state.ledger is not None:
        runtime.state.ledger.enqueue({
            "user_id": user_id,
            "request_id": line.get("request_id", ""),
            "kind": line.get("kind", "untagged"),
            "whiteboard": bool(line.get("whiteboard", False)),
            "provider": u.provider,
            "model": u.model,
            "input_tokens": u.input_tokens,
            "cached_input_tokens": u.cached_input_tokens,
            "output_tokens": u.output_tokens,
            "reasoning_tokens": u.reasoning_tokens,
            "cost_usd": Decimal(str(cost)) if cost is not None else None,
            "credits": charged,
            "pool": "daily",
            "byok": byok,
            "created_at": dt.datetime.now(dt.timezone.utc),
        })
