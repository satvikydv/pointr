"""Short-lived single-use values in Redis: OAuth state and the one-time code
that hands a finished sign-in back to the app. Taking a value deletes it, so
each can be used once."""
import json

from app.accounts import runtime


async def put(key: str, value: dict, ttl_secs: int):
    await runtime.redis().set(key, json.dumps(value), ex=ttl_secs)


async def take(key: str) -> dict | None:
    raw = await runtime.redis().getdel(key)
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None
