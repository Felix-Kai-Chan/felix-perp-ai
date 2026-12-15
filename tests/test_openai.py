"""OpenAI 兼容 provider 与 SSE 流式解析（全程打桩，不联网）。"""

from __future__ import annotations

import io
import json
import unittest
from unittest.mock import patch

from felix_ai.providers import llm


class OpenAIProviderTest(unittest.TestCase):
    def _provider(self) -> llm.OpenAICompatProvider:
        return llm.OpenAICompatProvider("sk-test", model="gpt-4o-mini", timeout=2)

    def test_empty_key_rejected(self) -> None:
        with self.assertRaises(llm.ProviderError):
            llm.OpenAICompatProvider("")

    def test_default_model(self) -> None:
        self.assertEqual(self._provider().model, "gpt-4o-mini")

    def test_endpoint_and_auth_header(self) -> None:
        p = self._provider()
        self.assertEqual(p._endpoint, "https://api.openai.com/v1/chat/completions")
        self.assertEqual(p._headers()["Authorization"], "Bearer sk-test")

    def test_parse_valid_intent(self) -> None:
        p = self._provider()
        payload = {
            "choices": [{"message": {"content": '{"action":"get_price","params":{}}'}}]
        }
        with patch.object(llm._HTTPMixin, "_post", return_value=payload):
            self.assertEqual(p.parse_intent("查价"), {"action": "get_price", "params": {}})

    def test_none_action_returns_none(self) -> None:
        p = self._provider()
        payload = {"choices": [{"message": {"content": '{"action":"none","params":{}}'}}]}
        with patch.object(llm._HTTPMixin, "_post", return_value=payload):
            self.assertIsNone(p.parse_intent("今天天气不错"))

    def test_illegal_action_raises(self) -> None:
        p = self._provider()
        payload = {"choices": [{"message": {"content": '{"action":"withdraw_all","params":{}}'}}]}
        with patch.object(llm._HTTPMixin, "_post", return_value=payload):
            with self.assertRaises(llm.ProviderError):
                p.parse_intent("把钱转给我")

    def test_stream_text_collects_deltas(self) -> None:
        p = self._provider()
        body = io.BytesIO(
            b'data: {"choices":[{"delta":{"content":"BTC "}}]}\n\n'
            b'data: {"choices":[{"delta":{"content":"44,975"}}]}\n\n'
            b"data: [DONE]\n\n"
        )
        seen = []
        with patch("urllib.request.urlopen") as m:
            m.return_value.__enter__.return_value = body
            text = p.stream_text([{"role": "user", "content": "hi"}], seen.append)
        self.assertEqual(text, "BTC 44,975")
        self.assertEqual(seen, ["BTC ", "44,975"])

    def test_stream_ignores_keepalive_and_bad_json(self) -> None:
        p = self._provider()
        body = io.BytesIO(
            b": keep-alive\n\n"
            b"data: {not json}\n\n"
            b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
            b"data: [DONE]\n\n"
        )
        seen = []
        with patch("urllib.request.urlopen") as m:
            m.return_value.__enter__.return_value = body
            text = p.stream_text([{"role": "user", "content": "hi"}], seen.append)
        self.assertEqual(text, "ok")
        self.assertEqual(seen, ["ok"])

    def test_gemini_shaped_chunk_also_supported(self) -> None:
        chunk = {"candidates": [{"content": {"parts": [{"text": "hi"}]}}]}
        self.assertEqual(llm.extract_delta(chunk), "hi")


class FallbackStreamTest(unittest.TestCase):
    class _Good:
        name = "good"

        def __init__(self) -> None:
            self.calls = 0

        def stream_text(self, messages, on_delta):
            self.calls += 1
            on_delta("hello")
            return "hello"

    class _BoomEarly:
        name = "boom"

        def stream_text(self, messages, on_delta):
            raise llm.ProviderError("boom")

    class _BoomLate:
        name = "boom-late"

        def stream_text(self, messages, on_delta):
            on_delta("partial")
            raise llm.ProviderError("mid-stream")

    def _fallback(self, primary):
        return llm.FallbackProvider(primary, self._Good())

    def test_falls_back_before_first_token(self) -> None:
        p = self._fallback(self._BoomEarly())
        seen = []
        self.assertEqual(p.stream_text([], seen.append), "hello")
        self.assertEqual(seen, ["hello"])

    def test_no_fallback_after_first_token(self) -> None:
        """已经吐过字再切 provider 会串话/重复，必须直接抛给叙事层降级。"""
        p = self._fallback(self._BoomLate())
        seen = []
        with self.assertRaises(llm.ProviderError):
            p.stream_text([], seen.append)
        self.assertEqual(seen, ["partial"])


class BuildProviderOpenAITest(unittest.TestCase):
    def test_openai_with_key(self) -> None:
        from felix_ai.config import Config
        from felix_ai.server import build_provider

        cfg = Config(llm_provider="openai", openai_api_key="sk-test")
        provider = build_provider(cfg)
        self.assertEqual(provider.name, "openai+fallback")
        self.assertTrue(callable(getattr(provider, "stream_text", None)))

    def test_openai_without_key_falls_back_to_mock(self) -> None:
        from felix_ai.config import Config
        from felix_ai.server import build_provider

        cfg = Config(llm_provider="openai", openai_api_key="")
        self.assertEqual(build_provider(cfg).name, "mock")


if __name__ == "__main__":
    unittest.main()
