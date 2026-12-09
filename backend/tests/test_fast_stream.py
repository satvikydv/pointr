"""Fast streams for explain: each provider asks for as little thinking /
reasoning as the model accepts, and falls back when a model refuses.

Run from backend/:  python -m unittest discover tests
"""
import asyncio
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx2 as httpx  # noqa: E402  (the HTTP client the openai SDK 3.x is built on)
from openai import BadRequestError  # noqa: E402

from app.services import gemini as gemini_mod  # noqa: E402
from app.services import openai_service  # noqa: E402


def bad_request():
    req = httpx.Request("POST", "https://api.openai.com/v1/responses")
    return BadRequestError("unsupported value", response=httpx.Response(400, request=req), body=None)


class Delta:
    type = "response.output_text.delta"

    def __init__(self, text):
        self.delta = text


class FakeStream:
    def __init__(self, pieces):
        self.pieces = pieces

    def __aiter__(self):
        async def gen():
            for p in self.pieces:
                yield Delta(p)
        return gen()


def collect(agen):
    async def go():
        return [x async for x in agen]
    return asyncio.run(go())


class OpenAIFastTests(unittest.TestCase):
    def setUp(self):
        openai_service._FAST_EFFORT.clear()

    def service(self, accepted):
        """A service whose create() accepts only these reasoning efforts
        (None = a call with no reasoning setting)."""
        svc = openai_service.OpenAIService("sk-test", "model-x")
        calls = []

        async def create(**kwargs):
            effort = kwargs.get("reasoning", {}).get("effort")
            calls.append(effort)
            if effort not in accepted:
                raise bad_request()
            return FakeStream(["ok"])

        svc.async_client = mock.Mock()
        svc.async_client.responses.create = create
        return svc, calls

    def test_lowest_accepted_effort_is_used_and_remembered(self):
        svc, calls = self.service({"minimal", "low"})
        self.assertEqual(collect(svc.analyze_stream(b"", "p", fast=True)), ["ok"])
        self.assertEqual(calls, ["none", "minimal"])
        calls.clear()
        collect(svc.analyze_stream(b"", "p", fast=True))
        self.assertEqual(calls, ["minimal"], "the second call goes straight to what worked")

    def test_non_reasoning_model_gets_no_reasoning_setting(self):
        svc, calls = self.service({None})
        self.assertEqual(collect(svc.analyze_stream(b"", "p", fast=True)), ["ok"])
        self.assertEqual(calls, ["none", "minimal", "low", None])
        self.assertIsNone(openai_service._FAST_EFFORT["model-x"])

    def test_not_fast_sends_no_reasoning_setting(self):
        svc, calls = self.service({None})
        collect(svc.analyze_stream(b"", "p"))
        self.assertEqual(calls, [None])

    def test_a_request_every_setting_refuses_still_reports_the_error(self):
        svc, _ = self.service(set())
        out = collect(svc.analyze_stream(b"", "p", fast=True))
        self.assertEqual(len(out), 1)
        self.assertTrue(out[0].startswith("Error communicating with OpenAI: 400"))


class GeminiFastTests(unittest.TestCase):
    def setUp(self):
        gemini_mod._NO_FAST_THINKING.clear()

    def test_thinking_setting_per_model_family(self):
        svc = gemini_mod.GeminiService("k", "gemini-2.5-flash")
        self.assertEqual(svc._fast_config().thinking_config.thinking_budget, 0)
        svc = gemini_mod.GeminiService("k", "gemini-3.6-flash")
        self.assertEqual(svc._fast_config().thinking_config.thinking_level.value.lower(), "minimal")

    def test_model_refusing_minimal_thinking_falls_back_and_is_remembered(self):
        svc = gemini_mod.GeminiService("k", "gemini-x")
        configs = []

        class Chunk:
            text = "ok"

        async def stream_once():
            yield Chunk()

        async def create(model, contents, config=None):
            configs.append(config)
            if config is not None:
                raise gemini_mod.genai_errors.ClientError(400, {"error": {"message": "thinking level not supported"}})
            return stream_once()

        svc.client = mock.Mock()
        svc.client.aio.models.generate_content_stream = create
        self.assertEqual(collect(svc.analyze_stream(b"", "p", fast=True)), ["ok"])
        self.assertEqual([c is None for c in configs], [False, True])
        self.assertIsNone(svc._fast_config())


if __name__ == "__main__":
    unittest.main()
