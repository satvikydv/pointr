"""What the accounts code needs at runtime, set once at startup (main.py)
when accounts are enabled, and replaced with fakes in tests."""
from dataclasses import dataclass


@dataclass
class Runtime:
    store: object = None   # PgStore
    redis: object = None   # redis.asyncio.Redis
    ledger: object = None  # LedgerWriter


state = Runtime()


def redis():
    if state.redis is None:
        from app.rate_limit import _get_redis
        state.redis = _get_redis()
    return state.redis
