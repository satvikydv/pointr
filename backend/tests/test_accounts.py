"""Accounts and credits (billing phase 2), with in-memory Redis and storage
so no database is needed.

Run from backend/:  python -m unittest discover tests
"""
import asyncio
import base64
import datetime as dt
import json
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.accounts import abuse, billing, credits, oauth, runtime, tokens  # noqa: E402
from app.config import settings  # noqa: E402
from app.main import app  # noqa: E402
from app.rate_limit import rate_limit  # noqa: E402
from app.routes import analyze  # noqa: E402
from app.services import usage  # noqa: E402

SECRET = "s" * 40
ENABLED = dict(
    accounts_enabled=True, session_secret=SECRET, google_client_id="gid", google_client_secret="gsecret",
    github_client_id="hid", github_client_secret="hsecret", public_base_url="https://api.example.test",
    hosted_provider="openai", hosted_model="gpt-6-luna", openai_api_key="sk-pointr",
    free_daily_credits=100, credit_usd=0.0001, credit_markup=2.0,
    typical_credits={"ask": 5, "explain": 10, "agent_step": 5},
)


def run(coro):
    return asyncio.run(coro)


class FakeRedis:
    def __init__(self):
        self.data = {}

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.data:
            return None
        self.data[key] = str(value)
        return True

    async def getdel(self, key):
        return self.data.pop(key, None)

    async def incrby(self, key, amount):
        self.data[key] = str(int(self.data.get(key, 0)) + amount)
        return int(self.data[key])

    async def expire(self, key, secs):
        return True


class MemoryStore:
    def __init__(self):
        self.users, self.sessions, self.ledger, self.devices = {}, {}, [], set()
        self.fail_reads = False

    async def upsert_user(self, provider, provider_user_id, email, email_key=None):
        for u in self.users.values():
            if (u["provider"], u["provider_user_id"]) == (provider, provider_user_id):
                u["email"] = email or u["email"]
                u["email_key"] = email_key or u["email_key"]
                return self._public(u)
        uid = f"00000000-0000-0000-0000-{len(self.users) + 1:012d}"
        self.users[uid] = {"id": uid, "provider": provider, "provider_user_id": provider_user_id,
                           "email": email, "email_key": email_key, "plan": "free", "topup_credits": 0}
        return self._public(self.users[uid])

    async def find_user(self, provider, provider_user_id):
        for u in self.users.values():
            if (u["provider"], u["provider_user_id"]) == (provider, provider_user_id):
                return self._public(u)
        return None

    async def find_by_email_key(self, email_key):
        for u in self.users.values():
            if email_key and u["email_key"] == email_key:
                return {"id": u["id"], "provider": u["provider"]}
        return None

    async def device_users(self, device_id):
        return {uid for d, uid in self.devices if d == device_id}

    async def link_device(self, device_id, user_id):
        self.devices.add((device_id, user_id))

    def _public(self, u):
        return {k: u[k] for k in ("id", "plan", "email", "topup_credits")}

    async def get_user(self, user_id):
        u = self.users.get(user_id)
        return self._public(u) if u else None

    async def create_session(self, user_id, refresh_hash, expires_at):
        self.sessions[refresh_hash] = {"user_id": user_id, "expires_at": expires_at, "revoked": False}

    async def rotate_session(self, old_hash, new_hash, expires_at):
        s = self.sessions.get(old_hash)
        if s is None:
            return None
        if s["revoked"]:
            for other in self.sessions.values():
                if other["user_id"] == s["user_id"]:
                    other["revoked"] = True
            return None
        s["revoked"] = True
        self.sessions[new_hash] = {"user_id": s["user_id"], "expires_at": expires_at, "revoked": False}
        return s["user_id"]

    async def revoke_session(self, refresh_hash):
        if refresh_hash in self.sessions:
            self.sessions[refresh_hash]["revoked"] = True

    async def credits_used(self, user_id, day):
        if self.fail_reads:
            raise ConnectionError("neon asleep and unreachable")
        return sum(r["credits"] for r in self.ledger if r["user_id"] == user_id and r["pool"] == "daily")

    async def insert_ledger(self, rows):
        self.ledger.extend(rows)


class FakeLedger:
    def __init__(self):
        self.rows = []

    def enqueue(self, row):
        self.rows.append(row)


class Base(unittest.TestCase):
    def setUp(self):
        self.patch = mock.patch.multiple(settings, **ENABLED)
        self.patch.start()
        self.redis, self.store, self.ledger = FakeRedis(), MemoryStore(), FakeLedger()
        runtime.state.redis, runtime.state.store, runtime.state.ledger = self.redis, self.store, self.ledger

    def tearDown(self):
        self.patch.stop()
        runtime.state.redis = runtime.state.store = runtime.state.ledger = None


class TokenTests(Base):
    def test_access_token_round_trip(self):
        claims = tokens.verify_access(tokens.issue_access("u1", "free"))
        self.assertEqual((claims["sub"], claims["plan"]), ("u1", "free"))

    def test_expired_forged_or_foreign_tokens_are_refused(self):
        expired = tokens.issue_access("u1", "free", now=time.time() - 7200)
        with self.assertRaises(tokens.InvalidToken):
            tokens.verify_access(expired)
        good = tokens.issue_access("u1", "free")
        with mock.patch.object(settings, "session_secret", "x" * 40), self.assertRaises(tokens.InvalidToken):
            tokens.verify_access(good)
        with self.assertRaises(tokens.InvalidToken):
            tokens.verify_access("not.a.token")

    def test_refresh_tokens_are_stored_as_hashes(self):
        t = tokens.new_refresh()
        self.assertEqual(tokens.hash_refresh(t), tokens.hash_refresh(t))
        self.assertNotIn(t, tokens.hash_refresh(t))


class OAuthTests(Base):
    def test_pkce_matches_rfc_7636(self):
        self.assertEqual(oauth.pkce_challenge("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"),
                         "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM")

    def test_authorize_url(self):
        url = urlparse(oauth.authorize_url("google", "st", "ver"))
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        self.assertEqual(url.netloc, "accounts.google.com")
        self.assertEqual(q["client_id"], "gid")
        self.assertEqual(q["redirect_uri"], "https://api.example.test/auth/callback/google")
        self.assertEqual((q["state"], q["code_challenge"], q["code_challenge_method"]),
                         ("st", oauth.pkce_challenge("ver"), "S256"))

    def test_unconfigured_provider(self):
        with mock.patch.object(settings, "github_client_secret", ""):
            self.assertFalse(oauth.configured("github"))
        self.assertFalse(oauth.configured("myspace"))

    def fake_http(self, responses):
        class Res:
            def __init__(self, status, body):
                self.status_code, self._body = status, body
                self.content = b"x"

            def json(self):
                return self._body

        class Http:
            async def get(self_inner, url, headers=None):
                return Res(*responses[url])

            async def post(self_inner, url, data=None, headers=None):
                return Res(*responses[url])
        return Http()

    def test_google_unverified_email_is_not_kept(self):
        http = self.fake_http({"https://openidconnect.googleapis.com/v1/userinfo":
                               (200, {"sub": "123", "email": "a@b.c", "email_verified": False})})
        ident = run(oauth.fetch_identity("google", "tok", http))
        self.assertEqual((ident.provider_user_id, ident.email), ("123", None))

    def test_github_uses_the_primary_verified_email(self):
        http = self.fake_http({
            "https://api.github.com/user": (200, {"id": 42}),
            "https://api.github.com/user/emails": (200, [
                {"email": "old@x.y", "primary": False, "verified": True},
                {"email": "me@x.y", "primary": True, "verified": True}]),
        })
        ident = run(oauth.fetch_identity("github", "tok", http))
        self.assertEqual((ident.provider_user_id, ident.email), ("42", "me@x.y"))

    def test_failed_token_exchange_raises(self):
        http = self.fake_http({"https://oauth2.googleapis.com/token": (400, {"error": "invalid_grant"})})
        with self.assertRaises(oauth.OAuthError):
            run(oauth.exchange_code("google", "c", "v", http))


class AbuseTests(Base):
    def test_email_key_folds_aliases(self):
        self.assertEqual(abuse.email_key("Jane.Doe+x@GoogleMail.com"), "janedoe@gmail.com")
        self.assertEqual(abuse.email_key("jane.doe+x@work.io"), "jane.doe@work.io")
        self.assertIsNone(abuse.email_key(None))
        self.assertIsNone(abuse.email_key("not-an-email"))

    def test_disposable_domains_and_extra_blocklist(self):
        self.assertTrue(abuse.is_disposable("a@guerrillamail.com"))
        self.assertTrue(abuse.is_disposable("a@sub.mailinator.com"))
        self.assertFalse(abuse.is_disposable("a@notmailinator.com"))
        self.assertFalse(abuse.is_disposable("a@example.org"))
        with mock.patch.object(settings, "blocked_email_domains", ["Example.org"]):
            self.assertTrue(abuse.is_disposable("a@example.org"))


class CreditTests(Base):
    def test_credits_for_a_call(self):
        self.assertEqual(credits.credits_for(0.0002, "ask"), 4)     # 0.0002 x 2 / 0.0001
        self.assertEqual(credits.credits_for(0.0000001, "ask"), 1)  # never free
        self.assertEqual(credits.credits_for(None, "explain"), 10)  # unpriced: typical

    def test_counter_is_rebuilt_from_the_ledger_then_charged(self):
        self.store.ledger.append({"user_id": "u1", "pool": "daily", "credits": 30})
        self.assertEqual(run(credits.used("u1")), 30)
        run(credits.charge("u1", 7))
        self.assertEqual(run(credits.used("u1")), 37)
        self.assertEqual(run(credits.remaining("u1", "free")), 63)

    def test_unreadable_ledger_starts_from_zero(self):
        self.store.fail_reads = True
        self.assertEqual(run(credits.used("u1")), 0)

    def test_resets_at_next_utc_midnight(self):
        self.assertEqual(credits.resets_at(dt.date(2026, 12, 31)), "2027-01-01T00:00:00Z")


def req(**kw):
    base = dict(provider="openai", model="gpt-6-luna", gemini_api_key="", openai_api_key="")
    base.update(kw)
    return NS(**base)


class AdmitTests(Base):
    def make(self):
        calls = []

        def make_llm(provider, model, gkey, okey):
            calls.append((provider, model, gkey, okey))
            return f"llm:{provider}:{model}"
        return make_llm, calls

    def token(self, user="u1"):
        return "Bearer " + tokens.issue_access(user, "free")

    def test_disabled_is_byok_as_before(self):
        make_llm, calls = self.make()
        with mock.patch.object(settings, "accounts_enabled", False):
            a = run(billing.admit(req(openai_api_key="sk-user"), "ask", None, make_llm))
        self.assertEqual((a.byok, a.user_id, calls), (True, None, [("openai", "gpt-6-luna", "", "sk-user")]))

    def test_own_key_needs_no_account(self):
        make_llm, _ = self.make()
        a = run(billing.admit(req(openai_api_key="sk-user"), "ask", None, make_llm))
        self.assertTrue(a.byok)
        self.assertIsNone(a.user_id)

    def test_own_key_on_another_provider_does_not_count(self):
        make_llm, _ = self.make()
        with self.assertRaises(HTTPException) as e:
            run(billing.admit(req(gemini_api_key="g-key"), "ask", None, make_llm))
        self.assertEqual(e.exception.status_code, 401)

    def test_hosted_needs_sign_in(self):
        make_llm, _ = self.make()
        with self.assertRaises(HTTPException) as e:
            run(billing.admit(req(), "ask", None, make_llm))
        self.assertEqual((e.exception.status_code, e.exception.detail["error"]), (401, "sign_in_required"))
        with self.assertRaises(HTTPException) as e:
            run(billing.admit(req(), "ask", "Bearer junk", make_llm))
        self.assertEqual(e.exception.detail["error"], "invalid_token")

    def test_hosted_runs_on_pointrs_key(self):
        make_llm, calls = self.make()
        a = run(billing.admit(req(model="whatever-the-user-picked"), "ask", self.token(), make_llm))
        self.assertEqual((a.byok, a.user_id), (False, "u1"))
        self.assertEqual(calls, [("openai", "gpt-6-luna", settings.gemini_api_key, "sk-pointr")])

    def test_out_of_credits_is_402(self):
        make_llm, _ = self.make()
        run(credits.charge("u1", 96))  # 4 left, an explain typically needs 10
        with self.assertRaises(HTTPException) as e:
            run(billing.admit(req(), "explain", self.token(), make_llm))
        self.assertEqual(e.exception.status_code, 402)
        self.assertEqual(e.exception.detail["remaining"], 4)
        self.assertTrue(e.exception.detail["resets_at"].endswith("T00:00:00Z"))
        with self.assertRaises(HTTPException):  # an ask needs 5: still refused at 4
            run(billing.admit(req(), "ask", self.token(), make_llm))

    def test_ask_needs_its_own_typical_cost(self):
        make_llm, _ = self.make()
        run(credits.charge("u1", 95))  # exactly 5 left
        a = run(billing.admit(req(), "ask", self.token(), make_llm))
        self.assertFalse(a.byok)


class SinkTests(Base):
    def line(self, byok, cost=0.0002, kind="ask"):
        return {"byok": byok, "cost_usd": cost, "kind": kind, "request_id": "r1"}

    def u(self):
        return usage.Usage("openai", "gpt-6-luna", input_tokens=1000, output_tokens=200)

    def test_hosted_call_is_charged_and_ledgered(self):
        async def go():
            billing.sink(self.line(byok=False), self.u(), "u1")
            await asyncio.sleep(0)
            return await credits.used("u1")
        self.assertEqual(run(go()), 4)
        [row] = self.ledger.rows
        self.assertEqual((row["credits"], row["byok"], row["pool"], row["kind"]), (4, False, "daily", "ask"))

    def test_byok_call_of_a_signed_in_user_costs_nothing(self):
        async def go():
            billing.sink(self.line(byok=True), self.u(), "u1")
            await asyncio.sleep(0)
            return await credits.used("u1")
        self.assertEqual(run(go()), 0)
        self.assertEqual(self.ledger.rows[0]["credits"], 0)

    def test_anonymous_call_is_not_ledgered(self):
        billing.sink(self.line(byok=True), self.u(), None)
        self.assertEqual(self.ledger.rows, [])


PNG = base64.b64encode(bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d4944415478da63fcffff3f0300050001fe0d0aed4c0000000049454e44ae426082")).decode()


def body(**kw):
    b = {"screenshot_base64": PNG, "cursor_position": {"x_norm": 0.5, "y_norm": 0.5},
         "screen_resolution": {"width": 100, "height": 100}, "active_window_title": "x",
         "query_text": "dns", "session_id": "s", "thread_id": "t", "timestamp": "2026-01-01T00:00:00Z",
         "provider": "openai", "model": "gpt-6-luna"}
    b.update(kw)
    return b


class HostedLLM:
    provider = "openai"
    model = "gpt-6-luna"

    async def analyze_stream(self, image_bytes, prompt, fast=False):
        yield '{"narration": "One."}\n'
        usage.record(usage.Usage("openai", self.model, input_tokens=1000, output_tokens=200))


class RouteTests(Base):
    def setUp(self):
        super().setUp()
        app.dependency_overrides[rate_limit] = lambda: None
        usage.add_sink(billing.sink)
        self.client = TestClient(app, follow_redirects=False)

    def tearDown(self):
        usage.remove_sink(billing.sink)
        app.dependency_overrides.clear()
        super().tearDown()

    def callback(self, provider="google", uid="g-1", email="me@x.y"):
        res = self.client.get("/auth/start", params={"provider": provider, "app_state": "a" * 24})
        self.assertEqual(res.status_code, 302)
        state = parse_qs(urlparse(res.headers["location"]).query)["state"][0]

        async def exchange_code(p, code, verifier, http):
            return "provider-token"

        async def fetch_identity(p, token, http):
            return oauth.Identity(p, uid, email)

        with mock.patch.object(oauth, "exchange_code", exchange_code), \
             mock.patch.object(oauth, "fetch_identity", fetch_identity):
            page = self.client.get(f"/auth/callback/{provider}", params={"code": "c", "state": state})
        return page, state

    def sign_in(self, provider="google", uid="g-1", email="me@x.y", device="d" * 32, expect=200):
        page, state = self.callback(provider, uid, email)
        self.assertEqual(page.status_code, 200, page.text)
        target = page.text.split('url=')[1].split('"')[0].replace("&amp;", "&")
        q = parse_qs(urlparse(target).query)
        self.assertTrue(target.startswith("pointr://auth?"))
        self.assertEqual(q["state"][0], "a" * 24)
        res = self.client.post("/auth/exchange", json={"code": q["code"][0], "device": device})
        self.assertEqual(res.status_code, expect, res.text)
        return res.json(), q["code"][0], state

    def test_full_sign_in(self):
        session, code, state = self.sign_in()
        self.assertEqual(session["user"]["email"], "me@x.y")
        self.assertEqual(session["user"]["plan"], "free")
        # The one-time code and the OAuth state are both single use.
        self.assertEqual(self.client.post("/auth/exchange", json={"code": code, "device": "d" * 32}).status_code, 401)
        replay = self.client.get("/auth/callback/google", params={"code": "c", "state": state})
        self.assertIn("Sign-in expired", replay.text)
        me = self.client.get("/api/me", headers={"Authorization": "Bearer " + session["access_token"]})
        self.assertEqual(me.json()["credits"]["remaining"], 100)

    def test_same_identity_is_the_same_account(self):
        a, _, _ = self.sign_in()
        b, _, _ = self.sign_in()
        self.assertEqual(a["user"]["id"], b["user"]["id"])

    def test_refresh_rotates_and_a_reused_token_ends_every_session(self):
        session, _, _ = self.sign_in()
        first = session["refresh_token"]
        rotated = self.client.post("/auth/refresh", json={"refresh_token": first})
        self.assertEqual(rotated.status_code, 200)
        second = rotated.json()["refresh_token"]
        # Someone replays the old one: refused, and the live one dies too.
        self.assertEqual(self.client.post("/auth/refresh", json={"refresh_token": first}).status_code, 401)
        self.assertEqual(self.client.post("/auth/refresh", json={"refresh_token": second}).status_code, 401)

    def test_logout_revokes(self):
        session, _, _ = self.sign_in()
        self.assertEqual(self.client.post("/auth/logout", json={"refresh_token": session["refresh_token"]}).status_code, 204)
        self.assertEqual(self.client.post("/auth/refresh", json={"refresh_token": session["refresh_token"]}).status_code, 401)

    def test_cancelled_sign_in(self):
        res = self.client.get("/auth/start", params={"provider": "google", "app_state": "a" * 24})
        state = parse_qs(urlparse(res.headers["location"]).query)["state"][0]
        page = self.client.get("/auth/callback/google", params={"state": state, "error": "access_denied"})
        self.assertIn("Sign-in cancelled", page.text)

    def test_bad_start_requests(self):
        self.assertEqual(self.client.get("/auth/start", params={"provider": "myspace", "app_state": "a" * 24}).status_code, 400)
        self.assertEqual(self.client.get("/auth/start", params={"provider": "google", "app_state": "short"}).status_code, 400)

    def test_hosted_explain_is_charged_end_to_end(self):
        session, _, _ = self.sign_in()
        auth = {"Authorization": "Bearer " + session["access_token"]}
        with mock.patch.object(analyze, "get_llm", return_value=HostedLLM()), \
             mock.patch.object(analyze, "arecord_exchange", mock.AsyncMock()), \
             mock.patch.object(analyze, "build_session_context_block", mock.AsyncMock(return_value="")):
            res = self.client.post("/api/analyze-explain-stream", json=body(), headers=auth)
        self.assertEqual(res.status_code, 200)
        # cost = (1000 x 0.10 + 200 x 0.50) / 1e6 = 0.0002 -> 4 credits
        for _ in range(50):
            me = self.client.get("/api/me", headers=auth).json()
            if me["credits"]["used"]:
                break
            time.sleep(0.02)
        self.assertEqual(me["credits"]["used"], 4)
        [row] = self.ledger.rows
        self.assertEqual((row["kind"], row["byok"], row["credits"]), ("explain", False, 4))

    def test_hosted_request_without_sign_in_is_401_and_without_credits_402(self):
        with mock.patch.object(analyze, "get_llm", return_value=HostedLLM()):
            self.assertEqual(self.client.post("/api/analyze-explain-stream", json=body()).status_code, 401)
            session, _, _ = self.sign_in()
            run(credits.charge(session["user"]["id"], 100))
            res = self.client.post("/api/analyze-explain-stream", json=body(),
                                   headers={"Authorization": "Bearer " + session["access_token"]})
        self.assertEqual(res.status_code, 402)
        self.assertEqual(res.json()["detail"]["error"], "out_of_credits")

    def test_new_account_needs_a_verified_regular_email(self):
        page, _ = self.callback(email=None)
        self.assertIn("Verified email needed", page.text)
        page, _ = self.callback(uid="g-2", email="x@mailinator.com")
        self.assertIn("Email not accepted", page.text)
        page, _ = self.callback(uid="g-3", email="x@eu.yopmail.com")
        self.assertIn("Email not accepted", page.text)
        self.assertEqual(self.store.users, {})

    def test_existing_account_signs_in_even_without_an_email(self):
        self.sign_in(uid="g-1", email="me@x.y")
        self.sign_in(uid="g-1", email=None)

    def test_one_account_per_inbox_across_providers_and_aliases(self):
        self.sign_in(provider="google", uid="g-1", email="Jane.Doe@gmail.com")
        for email in ("janedoe@gmail.com", "jane.doe+pointr@googlemail.com"):
            page, _ = self.callback(provider="github", uid="h-1", email=email)
            self.assertIn("Sign in with Google instead", page.text)
        self.assertEqual(len(self.store.users), 1)

    def test_free_accounts_per_device_are_capped(self):
        self.sign_in(uid="g-1", email="a@x.y")
        self.sign_in(uid="g-2", email="b@x.y")
        res, _, _ = self.sign_in(uid="g-3", email="c@x.y", expect=403)
        self.assertEqual(res["detail"]["error"], "device_limit")
        # The ones already on this device keep working, and other devices are unaffected.
        self.sign_in(uid="g-1", email="a@x.y")
        self.sign_in(uid="g-3", email="c@x.y", device="e" * 32)

    def test_exchange_needs_a_device(self):
        page, _ = self.callback()
        code = parse_qs(urlparse(page.text.split('url=')[1].split('"')[0].replace("&amp;", "&")).query)["code"][0]
        self.assertEqual(self.client.post("/auth/exchange", json={"code": code}).status_code, 422)

    def test_hosted_requests_are_rate_limited_per_account(self):
        session, _, _ = self.sign_in()
        auth = {"Authorization": "Bearer " + session["access_token"]}
        with mock.patch.object(settings, "user_rate_limit_per_minute", 2), \
             mock.patch.object(analyze, "get_llm", return_value=HostedLLM()), \
             mock.patch.object(analyze, "arecord_exchange", mock.AsyncMock()), \
             mock.patch.object(analyze, "build_session_context_block", mock.AsyncMock(return_value="")):
            codes = [self.client.post("/api/analyze-explain-stream", json=body(), headers=auth).status_code
                     for _ in range(3)]
            own_key = self.client.post("/api/analyze-explain-stream", json=body(openai_api_key="sk-user"),
                                       headers=auth).status_code
        self.assertEqual(codes, [200, 200, 429])
        self.assertEqual(own_key, 200)  # requests on the user's own key aren't counted

    def test_agent_tasks_need_an_own_key_when_accounts_are_on(self):
        res = self.client.post("/api/agent/task", json={"task_description": "x", "session_id": "s", "provider": "openai"})
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.json()["detail"]["error"], "own_key_required")

    def test_everything_is_404_while_disabled(self):
        with mock.patch.object(settings, "accounts_enabled", False):
            self.assertEqual(self.client.get("/auth/start", params={"provider": "google", "app_state": "a" * 24}).status_code, 404)
            self.assertEqual(self.client.get("/api/me").status_code, 404)


if __name__ == "__main__":
    unittest.main()
