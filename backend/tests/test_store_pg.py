"""PgStore against a real Postgres. Skipped unless TEST_DATABASE_URL is set,
e.g. with the local compose service:

    docker compose up -d postgres
    TEST_DATABASE_URL=postgresql://pointr:pointr@localhost:5432/pointr python -m unittest tests.test_store_pg

Each run uses its own throwaway schema, so it never touches real data.
"""
import asyncio
import datetime as dt
import os
import sys
import unittest
import uuid
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.accounts.store import PgStore  # noqa: E402

DSN = os.environ.get("TEST_DATABASE_URL")


@unittest.skipUnless(DSN, "TEST_DATABASE_URL not set")
class PgStoreTests(unittest.TestCase):
    def test_everything_against_real_postgres(self):
        asyncio.run(self.scenario())

    async def scenario(self):
        import asyncpg
        schema = f"test_{uuid.uuid4().hex[:10]}"
        admin = await asyncpg.connect(DSN)
        await admin.execute(f"CREATE SCHEMA {schema}")
        try:
            pool = await asyncpg.create_pool(DSN, min_size=1, max_size=2,
                                             server_settings={"search_path": schema})
            store = PgStore(pool)
            await store.migrate()
            await store.migrate()  # idempotent

            a = await store.upsert_user("google", "g-1", "me@x.y")
            again = await store.upsert_user("google", "g-1", None)  # no email this time: keep the old one
            self.assertEqual(a["id"], again["id"])
            self.assertEqual(again["email"], "me@x.y")
            self.assertEqual(a["plan"], "free")
            other = await store.upsert_user("github", "g-1", None)  # same id, other provider
            self.assertNotEqual(a["id"], other["id"])
            self.assertEqual((await store.get_user(a["id"]))["email"], "me@x.y")
            self.assertIsNone(await store.get_user(str(uuid.uuid4())))

            # Email keys and lookups used by the abuse checks.
            await store.upsert_user("google", "g-1", None, "me@x.y")
            self.assertEqual((await store.find_user("google", "g-1"))["id"], a["id"])
            self.assertIsNone(await store.find_user("google", "nobody"))
            self.assertEqual(await store.find_by_email_key("me@x.y"), {"id": a["id"], "provider": "google"})
            self.assertIsNone(await store.find_by_email_key("else@x.y"))
            self.assertEqual(await store.device_users("dev-1"), set())
            await store.link_device("dev-1", a["id"])
            await store.link_device("dev-1", a["id"])  # twice is fine
            await store.link_device("dev-1", other["id"])
            self.assertEqual(await store.device_users("dev-1"), {a["id"], other["id"]})

            later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=30)
            await store.create_session(a["id"], "h1", later)
            self.assertEqual(await store.rotate_session("h1", "h2", later), a["id"])
            await store.create_session(a["id"], "h3", later)  # a second device
            # Replaying the rotated token ends every session of the user.
            self.assertIsNone(await store.rotate_session("h1", "h4", later))
            self.assertIsNone(await store.rotate_session("h2", "h5", later))
            self.assertIsNone(await store.rotate_session("h3", "h6", later))
            self.assertIsNone(await store.rotate_session("unknown", "h7", later))

            past = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=1)
            await store.create_session(a["id"], "old", past)
            self.assertIsNone(await store.rotate_session("old", "h8", later), "expired token refused")
            await store.create_session(a["id"], "live", later)
            await store.revoke_session("live")
            self.assertIsNone(await store.rotate_session("live", "h9", later))

            now = dt.datetime.now(dt.timezone.utc)
            row = lambda credits, pool="daily", when=now: {
                "user_id": a["id"], "request_id": "r", "kind": "ask", "whiteboard": False,
                "provider": "openai", "model": "gpt-6-luna", "input_tokens": 1000,
                "cached_input_tokens": 0, "output_tokens": 200, "reasoning_tokens": 0,
                "cost_usd": Decimal("0.0002"), "credits": credits, "pool": pool, "byok": False,
                "created_at": when}
            await store.insert_ledger([
                row(4), row(6), row(50, pool="topup"), row(9, when=now - dt.timedelta(days=1)),
                {**row(0), "cost_usd": None},  # unpriced model
            ])
            self.assertEqual(await store.credits_used(a["id"], now.date()), 10)
            self.assertEqual(await store.credits_used(a["id"], (now - dt.timedelta(days=1)).date()), 9)
            await pool.close()
        finally:
            await admin.execute(f"DROP SCHEMA {schema} CASCADE")
            await admin.close()


if __name__ == "__main__":
    unittest.main()
