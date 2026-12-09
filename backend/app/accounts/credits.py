"""Daily credit balances.

Spent credits per user per UTC day live in Redis (`credits:<user>:<day>`),
so checking a balance never waits on the database. Redis keeps nothing on
disk, so a missing counter is rebuilt from the ledger the first time it is
needed after a restart. The ledger in Postgres stays the source of truth.
"""
import asyncio
import datetime as dt
import math

from app.accounts import runtime
from app.config import settings

_KEEP_SECS = 2 * 86400


def today() -> dt.date:
    return dt.datetime.now(dt.timezone.utc).date()


def resets_at(day: dt.date | None = None) -> str:
    day = day or today()
    nxt = dt.datetime(day.year, day.month, day.day, tzinfo=dt.timezone.utc) + dt.timedelta(days=1)
    return nxt.isoformat().replace("+00:00", "Z")


def allowance(plan: str) -> int:
    # Pro and Max arrive with payments (phase 3); until then every account is Free.
    return settings.free_daily_credits


def credits_for(cost_usd: float | None, kind: str) -> int:
    """Credits for one model call: list-price cost x markup, in units of
    credit_usd, rounded up. A model with no listed price is charged the
    typical cost of its kind rather than nothing."""
    if cost_usd is None:
        return settings.typical_credits.get(kind, 5)
    return max(1, math.ceil(cost_usd * settings.credit_markup / settings.credit_usd))


def _key(user_id: str, day: dt.date) -> str:
    return f"credits:{user_id}:{day:%Y%m%d}"


async def used(user_id: str, day: dt.date | None = None) -> int:
    day = day or today()
    r = runtime.redis()
    key = _key(user_id, day)
    value = await r.get(key)
    if value is None:
        try:
            spent = await asyncio.wait_for(runtime.state.store.credits_used(user_id, day), timeout=5)
        except Exception as e:
            # The ledger can't be read (Neon unreachable): start from 0 rather
            # than lock everyone out. Logged, since it lets a day be re-spent.
            print(f"[credits] ledger read failed, starting from 0: {e}", flush=True)
            spent = 0
        # NX: a charge that landed meanwhile wins over the rebuilt value.
        await r.set(key, spent, ex=_KEEP_SECS, nx=True)
        value = await r.get(key)
    return int(value or 0)


async def remaining(user_id: str, plan: str) -> int:
    return allowance(plan) - await used(user_id)


async def charge(user_id: str, credits: int, day: dt.date | None = None):
    if credits <= 0:
        return
    r = runtime.redis()
    key = _key(user_id, day or today())
    await r.incrby(key, credits)
    await r.expire(key, _KEEP_SECS)
