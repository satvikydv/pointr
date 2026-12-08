"""Postgres storage for accounts (Neon in production).

Three tables: users, sessions (refresh-token hashes) and usage_ledger (one
row per billed model call, no content). The schema is created at startup and
every statement is idempotent, so a fresh database and an existing one take
the same path.

Kept off the request's critical path: access tokens are checked without the
database, and credit balances are served from Redis (credits.py), so Neon
waking from scale-to-zero never slows an answer.
"""
import datetime as dt

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    provider text NOT NULL,
    provider_user_id text NOT NULL,
    email text,
    plan text NOT NULL DEFAULT 'free',
    topup_credits bigint NOT NULL DEFAULT 0,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (provider, provider_user_id)
);
CREATE TABLE IF NOT EXISTS sessions (
    refresh_hash text PRIMARY KEY,
    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    revoked_at timestamptz
);
CREATE INDEX IF NOT EXISTS sessions_user ON sessions (user_id);
CREATE TABLE IF NOT EXISTS usage_ledger (
    id bigserial PRIMARY KEY,
    user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    request_id text NOT NULL,
    kind text NOT NULL,
    whiteboard boolean NOT NULL DEFAULT false,
    provider text NOT NULL,
    model text NOT NULL,
    input_tokens integer NOT NULL,
    cached_input_tokens integer NOT NULL,
    output_tokens integer NOT NULL,
    reasoning_tokens integer NOT NULL,
    cost_usd numeric(14, 8),
    credits bigint NOT NULL,
    pool text NOT NULL,
    byok boolean NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS usage_ledger_user_day ON usage_ledger (user_id, created_at);
"""


def day_bounds(day: dt.date) -> tuple[dt.datetime, dt.datetime]:
    start = dt.datetime(day.year, day.month, day.day, tzinfo=dt.timezone.utc)
    return start, start + dt.timedelta(days=1)


class PgStore:
    def __init__(self, pool):
        self.pool = pool

    @classmethod
    async def connect(cls, dsn: str) -> "PgStore":
        import asyncpg
        # Small pool: one API process on a t2.micro. Neon's pooled endpoint
        # does the real pooling.
        pool = await asyncpg.create_pool(dsn, min_size=0, max_size=5, command_timeout=10)
        return cls(pool)

    async def close(self):
        await self.pool.close()

    async def migrate(self):
        async with self.pool.acquire() as con:
            await con.execute(SCHEMA)

    async def upsert_user(self, provider: str, provider_user_id: str, email: str | None) -> dict:
        row = await self.pool.fetchrow(
            """
            INSERT INTO users (provider, provider_user_id, email) VALUES ($1, $2, $3)
            ON CONFLICT (provider, provider_user_id)
            DO UPDATE SET email = COALESCE(EXCLUDED.email, users.email)
            RETURNING id::text, plan, email, topup_credits
            """,
            provider, provider_user_id, email,
        )
        return dict(row)

    async def get_user(self, user_id: str) -> dict | None:
        row = await self.pool.fetchrow(
            "SELECT id::text, plan, email, topup_credits FROM users WHERE id = $1::uuid", user_id)
        return dict(row) if row else None

    async def create_session(self, user_id: str, refresh_hash: str, expires_at: dt.datetime):
        await self.pool.execute(
            "INSERT INTO sessions (refresh_hash, user_id, expires_at) VALUES ($1, $2::uuid, $3)",
            refresh_hash, user_id, expires_at)

    async def rotate_session(self, old_hash: str, new_hash: str, expires_at: dt.datetime) -> str | None:
        """Swaps a live refresh token for a new one and returns its user, or
        None. Presenting a token that was already rotated or revoked means
        it was copied: every session of that user is revoked."""
        async with self.pool.acquire() as con, con.transaction():
            row = await con.fetchrow(
                "SELECT user_id::text, expires_at, revoked_at FROM sessions WHERE refresh_hash = $1 FOR UPDATE",
                old_hash)
            if row is None:
                return None
            if row["revoked_at"] is not None:
                await con.execute(
                    "UPDATE sessions SET revoked_at = now() WHERE user_id = $1::uuid AND revoked_at IS NULL",
                    row["user_id"])
                return None
            if row["expires_at"] <= dt.datetime.now(dt.timezone.utc):
                return None
            await con.execute("UPDATE sessions SET revoked_at = now() WHERE refresh_hash = $1", old_hash)
            await con.execute(
                "INSERT INTO sessions (refresh_hash, user_id, expires_at) VALUES ($1, $2::uuid, $3)",
                new_hash, row["user_id"], expires_at)
            return row["user_id"]

    async def revoke_session(self, refresh_hash: str):
        await self.pool.execute(
            "UPDATE sessions SET revoked_at = now() WHERE refresh_hash = $1 AND revoked_at IS NULL", refresh_hash)

    async def credits_used(self, user_id: str, day: dt.date) -> int:
        start, end = day_bounds(day)
        value = await self.pool.fetchval(
            """SELECT COALESCE(SUM(credits), 0) FROM usage_ledger
               WHERE user_id = $1::uuid AND pool = 'daily' AND created_at >= $2 AND created_at < $3""",
            user_id, start, end)
        return int(value)

    async def insert_ledger(self, rows: list[dict]):
        if not rows:
            return
        await self.pool.executemany(
            """INSERT INTO usage_ledger (user_id, request_id, kind, whiteboard, provider, model,
                   input_tokens, cached_input_tokens, output_tokens, reasoning_tokens,
                   cost_usd, credits, pool, byok, created_at)
               VALUES ($1::uuid, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15)""",
            [(r["user_id"], r["request_id"], r["kind"], r["whiteboard"], r["provider"], r["model"],
              r["input_tokens"], r["cached_input_tokens"], r["output_tokens"], r["reasoning_tokens"],
              r["cost_usd"], r["credits"], r["pool"], r["byok"], r["created_at"]) for r in rows])
