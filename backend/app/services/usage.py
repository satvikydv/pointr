"""Token usage and cost of every model call, for pricing the hosted plans.

Step 1 of the billing rollout is measurement only: each model call writes one
JSON line to stdout (`"event": "llm_usage"`), next to the existing
`request_timing` lines, with the request's kind, the model, its token counts
and what it cost at list price. Nothing is charged. A week of these lines
sets the free allowance and the plan prices (scripts/usage_report.py sums
them up).

Like request_timing, a line never carries content: no prompt, screenshot,
answer or key. Only the kind of request, the model, token counts and cost.

The request's kind is set once where the request starts (`begin("explain")`)
and read wherever the model is called, through a context variable, so the
provider services don't need it passed down. Later steps keep this shape and
write the same record to the usage ledger instead of (or as well as) stdout.
"""
from __future__ import annotations

import contextvars
import datetime as dt
import json
import uuid
from dataclasses import dataclass

# List prices in USD per 1M tokens, Standard (paid) tier, as published on
# 2026-12-08 by https://developers.openai.com/api/docs/models/gpt-6-luna and
# https://ai.google.dev/gemini-api/docs/pricing. Each model is a list of
# (first day the price applies, input, cached input, output) with the newest
# last, because some prices are already announced to change. Output prices
# include reasoning / thinking tokens, which both providers bill as output.
PRICES: dict[str, list[tuple[dt.date, float, float, float]]] = {
    "gpt-6-luna": [(dt.date(2026, 1, 1), 0.10, 0.01, 0.50)],
    "gemini-3.6-flash": [
        (dt.date(2026, 1, 1), 0.75, 0.075, 3.75),
        (dt.date(2027, 1, 1), 1.50, 0.15, 7.50),
    ],
    "gemini-3.8-flash": [
        (dt.date(2026, 1, 1), 0.75, 0.075, 3.75),
        (dt.date(2027, 1, 1), 1.50, 0.15, 7.50),
    ],
    "gemini-3.5-flash-lite": [(dt.date(2026, 1, 1), 0.30, 0.03, 2.50)],
    "gemini-3.1-flash-lite": [(dt.date(2026, 1, 1), 0.25, 0.025, 1.50)],
}


@dataclass
class Usage:
    """One model call's tokens, normalised across providers.

    `input_tokens` includes the cached ones; `output_tokens` is everything
    billed as output, reasoning included; `reasoning_tokens` is the part of
    it spent thinking, kept for insight only."""
    provider: str
    model: str
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0


def price_on(model: str, day: dt.date) -> tuple[float, float, float] | None:
    """(input, cached input, output) per 1M tokens on `day`, or None for a
    model with no listed price (logged with a null cost, so it shows up)."""
    rows = PRICES.get(model)
    if not rows:
        return None
    current = None
    for since, inp, cached, out in rows:
        if since <= day:
            current = (inp, cached, out)
    return current


def cost_usd(u: Usage, day: dt.date | None = None) -> float | None:
    price = price_on(u.model, day or dt.datetime.now(dt.timezone.utc).date())
    if price is None:
        return None
    inp, cached, out = price
    uncached = max(0, u.input_tokens - u.cached_input_tokens)
    return (uncached * inp + u.cached_input_tokens * cached + u.output_tokens * out) / 1_000_000


# --- request context -------------------------------------------------------

_meta: contextvars.ContextVar[dict | None] = contextvars.ContextVar("usage_meta", default=None)


def begin(kind: str, byok: bool = True, user_id: str | None = None) -> dict:
    """Marks the start of a request of this kind (ask, explain, agent_step,
    agent_task). Every model call made in the same context afterwards is
    logged under it. `byok` is False only for a request running on Pointr's
    key; `user_id` is the signed-in account, if any. The user id goes to the
    sinks (billing) but never into the stdout line."""
    meta = {"kind": kind, "request_id": uuid.uuid4().hex[:12], "byok": byok}
    if user_id:
        meta["_user_id"] = user_id
    _meta.set(meta)
    return meta


# Called with every recorded call (the logged line, the Usage, the user id):
# billing registers one to charge credits and write the ledger.
_sinks: list = []


def add_sink(fn) -> None:
    if fn not in _sinks:
        _sinks.append(fn)


def remove_sink(fn) -> None:
    if fn in _sinks:
        _sinks.remove(fn)


def tag(**fields) -> None:
    """Adds detail learned during the request (e.g. whiteboard=True) to
    every call logged after this point."""
    meta = _meta.get()
    if meta is not None:
        meta.update(fields)


def _int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def from_gemini(model: str, usage_metadata) -> Usage | None:
    """Gemini reports thinking separately from the answer
    (thoughts_token_count vs candidates_token_count); both are billed as output."""
    if usage_metadata is None:
        return None
    thoughts = _int(getattr(usage_metadata, "thoughts_token_count", 0))
    return Usage(
        provider="gemini",
        model=model,
        input_tokens=_int(getattr(usage_metadata, "prompt_token_count", 0)),
        cached_input_tokens=_int(getattr(usage_metadata, "cached_content_token_count", 0)),
        output_tokens=_int(getattr(usage_metadata, "candidates_token_count", 0)) + thoughts,
        reasoning_tokens=thoughts,
    )


def from_openai(model: str, usage) -> Usage | None:
    """OpenAI's output_tokens already include reasoning tokens."""
    if usage is None:
        return None
    in_details = getattr(usage, "input_tokens_details", None)
    out_details = getattr(usage, "output_tokens_details", None)
    return Usage(
        provider="openai",
        model=model,
        input_tokens=_int(getattr(usage, "input_tokens", 0)),
        cached_input_tokens=_int(getattr(in_details, "cached_tokens", 0)),
        output_tokens=_int(getattr(usage, "output_tokens", 0)),
        reasoning_tokens=_int(getattr(out_details, "reasoning_tokens", 0)),
    )


def record(u: Usage | None) -> None:
    """Writes one llm_usage line. Never raises: metering must not break a
    request."""
    if u is None:
        return
    try:
        meta = _meta.get() or {"kind": "untagged"}
        user_id = meta.get("_user_id")
        cost = cost_usd(u)
        line = {
            "event": "llm_usage",
            **{k: v for k, v in meta.items() if not k.startswith("_")},
            "provider": u.provider,
            "model": u.model,
            "input_tokens": u.input_tokens,
            "cached_input_tokens": u.cached_input_tokens,
            "output_tokens": u.output_tokens,
            "reasoning_tokens": u.reasoning_tokens,
            "cost_usd": round(cost, 8) if cost is not None else None,
        }
        print(json.dumps(line), flush=True)
    except Exception as e:  # pragma: no cover - defensive
        print(f"[usage] failed to record: {e}", flush=True)
        return
    for sink in list(_sinks):
        try:
            sink(line, u, user_id)
        except Exception as e:
            print(f"[usage] sink failed: {e}", flush=True)
