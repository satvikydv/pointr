"""Usage metering (billing step 1): token counts and cost of every model
call, logged per request kind, never with content; and the report that sums
them up.

Run from backend/:  python -m unittest discover tests
"""
import base64
import contextvars
import datetime as dt
import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app.rate_limit import rate_limit  # noqa: E402
from app.routes import analyze  # noqa: E402
from app.services import usage  # noqa: E402
import usage_report  # noqa: E402


def logged(fn):
    """Runs fn in an empty context (nothing left over from other tests) and
    returns the llm_usage lines it printed."""
    buf = io.StringIO()
    with redirect_stdout(buf):
        contextvars.Context().run(fn)
    return [json.loads(line) for line in buf.getvalue().splitlines() if '"llm_usage"' in line]


class CostTests(unittest.TestCase):
    def test_list_price_per_million_tokens(self):
        u = usage.Usage("openai", "gpt-6-luna", input_tokens=2000, output_tokens=500)
        self.assertAlmostEqual(usage.cost_usd(u, dt.date(2026, 12, 8)), (2000 * 0.10 + 500 * 0.50) / 1e6)

    def test_cached_input_is_cheaper(self):
        u = usage.Usage("openai", "gpt-6-luna", input_tokens=1000, cached_input_tokens=400)
        self.assertAlmostEqual(usage.cost_usd(u, dt.date(2026, 12, 8)), (600 * 0.10 + 400 * 0.01) / 1e6)

    def test_announced_price_change_applies_from_its_date(self):
        self.assertEqual(usage.price_on("gemini-3.6-flash", dt.date(2026, 12, 31)), (0.75, 0.075, 3.75))
        self.assertEqual(usage.price_on("gemini-3.6-flash", dt.date(2027, 1, 1)), (1.50, 0.15, 7.50))

    def test_model_without_a_price_has_no_cost(self):
        self.assertIsNone(usage.cost_usd(usage.Usage("openai", "some-new-model", input_tokens=10)))


class ProviderShapeTests(unittest.TestCase):
    def test_gemini_thinking_is_billed_as_output(self):
        u = usage.from_gemini("gemini-3.6-flash", NS(
            prompt_token_count=1200, candidates_token_count=300, thoughts_token_count=80,
            cached_content_token_count=None))
        self.assertEqual((u.input_tokens, u.cached_input_tokens, u.output_tokens, u.reasoning_tokens), (1200, 0, 380, 80))

    def test_openai_output_already_includes_reasoning(self):
        u = usage.from_openai("gpt-6-luna", NS(
            input_tokens=1500, output_tokens=400,
            input_tokens_details=NS(cached_tokens=100), output_tokens_details=NS(reasoning_tokens=60)))
        self.assertEqual((u.input_tokens, u.cached_input_tokens, u.output_tokens, u.reasoning_tokens), (1500, 100, 400, 60))

    def test_missing_usage_records_nothing(self):
        self.assertIsNone(usage.from_gemini("m", None))
        self.assertIsNone(usage.from_openai("m", None))
        self.assertEqual(logged(lambda: usage.record(None)), [])

    def test_odd_values_count_as_zero(self):
        u = usage.from_openai("gpt-6-luna", NS(input_tokens=None, output_tokens="n/a"))
        self.assertEqual((u.input_tokens, u.output_tokens, u.reasoning_tokens), (0, 0, 0))


class LogLineTests(unittest.TestCase):
    def test_line_carries_kind_tags_tokens_and_cost_only(self):
        def run():
            usage.begin("explain")
            usage.tag(whiteboard=True)
            usage.record(usage.Usage("openai", "gpt-6-luna", input_tokens=1000, output_tokens=100))
        [line] = logged(run)
        self.assertEqual(line["kind"], "explain")
        self.assertTrue(line["whiteboard"])
        self.assertTrue(line["byok"])
        self.assertEqual(len(line["request_id"]), 12)
        self.assertGreater(line["cost_usd"], 0)
        self.assertEqual(set(line), {
            "event", "kind", "request_id", "byok", "whiteboard", "provider", "model",
            "input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens", "cost_usd"})

    def test_call_outside_a_request_is_untagged(self):
        [line] = logged(lambda: usage.record(usage.Usage("gemini", "gemini-3.6-flash", input_tokens=1)))
        self.assertEqual(line["kind"], "untagged")

    def test_unpriced_model_logs_a_null_cost(self):
        [line] = logged(lambda: usage.record(usage.Usage("openai", "brand-new", input_tokens=1)))
        self.assertIsNone(line["cost_usd"])


class UsageLLM:
    """Streams one whiteboard step, then reports usage the way a provider
    service does at the end of its stream."""
    provider = "fake"
    model = "gpt-6-luna"

    async def analyze_stream(self, image_bytes, prompt, fast=False):
        yield '{"narration": "Draw it.", "board": [{"type": "box", "x": 1, "y": 1, "label": "A"}]}\n'
        usage.record(usage.Usage("openai", self.model, input_tokens=900, output_tokens=200))


class ExplainRouteTests(unittest.TestCase):
    def test_explain_stream_is_logged_as_a_whiteboard_explain(self):
        app.dependency_overrides[rate_limit] = lambda: None

        async def fake_record(*a, **k):
            pass

        async def fake_context(request):
            return ""

        png = base64.b64encode(bytes.fromhex(
            "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
            "0000000d4944415478da63fcffff3f0300050001fe0d0aed4c0000000049454e44ae426082")).decode()
        body = {
            "screenshot_base64": png, "cursor_position": {"x_norm": 0.5, "y_norm": 0.5},
            "screen_resolution": {"width": 100, "height": 100}, "active_window_title": "x",
            "query_text": "dns", "session_id": "s", "thread_id": "t", "timestamp": "2026-01-01T00:00:00Z",
        }
        buf = io.StringIO()
        try:
            with mock.patch.object(analyze, "arecord_exchange", fake_record), \
                 mock.patch.object(analyze, "build_session_context_block", fake_context), \
                 mock.patch.object(analyze, "get_llm", return_value=UsageLLM()), \
                 redirect_stdout(buf):
                res = TestClient(app).post("/api/analyze-explain-stream", json=body)
        finally:
            app.dependency_overrides.clear()
        self.assertEqual(res.status_code, 200)
        lines = [json.loads(l) for l in buf.getvalue().splitlines() if '"llm_usage"' in l]
        self.assertEqual(len(lines), 1)
        self.assertEqual((lines[0]["kind"], lines[0]["whiteboard"]), ("explain", True))
        self.assertNotIn("dns", json.dumps(lines[0]), "no request content in the log line")


class ReportTests(unittest.TestCase):
    def lines(self):
        rec = lambda **k: json.dumps({"event": "llm_usage", "byok": True, **k})
        return [
            "api-1  | " + rec(kind="ask", request_id="a1", model="gpt-6-luna", input_tokens=1000, output_tokens=100, reasoning_tokens=0, cost_usd=0.00015),
            rec(kind="ask", request_id="a2", model="gpt-6-luna", input_tokens=3000, output_tokens=300, reasoning_tokens=0, cost_usd=0.00045),
            rec(kind="agent_task", request_id="t1", model="gpt-6-luna", input_tokens=1000, output_tokens=50, reasoning_tokens=0, cost_usd=0.0001),
            rec(kind="agent_task", request_id="t1", model="gpt-6-luna", input_tokens=2000, output_tokens=50, reasoning_tokens=0, cost_usd=0.0002),
            rec(kind="explain", request_id="e1", model="new-model", input_tokens=10, output_tokens=10, reasoning_tokens=0, cost_usd=None),
            '{"event": "request_timing", "path": "/api/analyze-screen-stream"}',
            "some other log line",
        ]

    def test_calls_of_one_request_are_summed(self):
        reqs = {r["kind"]: r for r in usage_report.by_request(list(usage_report.parse(self.lines())))}
        self.assertEqual(reqs["agent_task"]["calls"], 2)
        self.assertAlmostEqual(reqs["agent_task"]["cost"], 0.0003)
        self.assertIsNone(reqs["explain"]["cost"])

    def test_report_has_one_row_per_kind_and_model(self):
        text = usage_report.report(usage_report.by_request(list(usage_report.parse(self.lines()))))
        rows = text.splitlines()[2:]
        self.assertEqual(len(rows), 3)
        ask = next(r for r in rows if r.startswith("ask"))
        self.assertIn("0.000300", ask)  # average of 0.00015 and 0.00045
        self.assertIn("no price", next(r for r in rows if r.startswith("explain")))


if __name__ == "__main__":
    unittest.main()
