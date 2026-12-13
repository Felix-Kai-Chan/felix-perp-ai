from __future__ import annotations

import unittest

from felix_ai.config import Config
from felix_ai.providers import llm
from felix_ai.providers.mock import MockProvider


def _gemini_resp(content: str) -> dict:
    return {"candidates": [{"content": {"parts": [{"text": content}]}}]}


def _openrouter_resp(content: str) -> dict:
    return {"choices": [{"message": {"content": content}}]}


class ExtractJsonTest(unittest.TestCase):
    def test_plain(self) -> None:
        self.assertEqual(llm.extract_json('{"action":"get_price","params":{}}'),
                         {"action": "get_price", "params": {}})

    def test_fenced(self) -> None:
        self.assertEqual(llm.extract_json('```json\n{"action":"get_price","params":{}}\n```'),
                         {"action": "get_price", "params": {}})

    def test_embedded(self) -> None:
        self.assertEqual(llm.extract_json('我理解为 {"action":"get_price","params":{}} 请确认'),
                         {"action": "get_price", "params": {}})

    def test_garbage(self) -> None:
        self.assertIsNone(llm.extract_json("no json here"))


class GeminiProviderTest(unittest.TestCase):
    def _provider(self) -> llm.GeminiProvider:
        return llm.GeminiProvider("test-key", model="gemini-2.0-flash")

    def test_parse_valid(self) -> None:
        p = self._provider()
        p._post = lambda url, body, headers: _gemini_resp('{"action":"get_price","params":{}}')  # type: ignore[assignment]
        self.assertEqual(p.parse_intent("查价"), {"action": "get_price", "params": {}})

    def test_none_action(self) -> None:
        p = self._provider()
        p._post = lambda url, body, headers: _gemini_resp('{"action":"none","params":{}}')  # type: ignore[assignment]
        self.assertIsNone(p.parse_intent("随便聊聊"))

    def test_retry_then_success(self) -> None:
        p = self._provider()
        calls = {"n": 0}

        def fake(url, body, headers):
            calls["n"] += 1
            if calls["n"] == 1:
                return _gemini_resp("not json")
            return _gemini_resp('{"action":"get_price","params":{}}')

        p._post = fake  # type: ignore[assignment]
        self.assertEqual(p.parse_intent("查价"), {"action": "get_price", "params": {}})
        self.assertEqual(calls["n"], 2)

    def test_retry_exhausted(self) -> None:
        p = self._provider()
        p._post = lambda url, body, headers: _gemini_resp("still not json")  # type: ignore[assignment]
        with self.assertRaises(llm.ProviderError):
            p.parse_intent("查价")

    def test_invalid_intent_rejected(self) -> None:
        p = self._provider()
        p._post = lambda url, body, headers: _gemini_resp(  # type: ignore[assignment]
            '{"action":"place_order","params":{"user":"0x1"}}')
        with self.assertRaises(llm.ProviderError):
            p.parse_intent("下单")

    def test_empty_key_rejected(self) -> None:
        with self.assertRaises(llm.ProviderError):
            llm.GeminiProvider("")


class OpenRouterProviderTest(unittest.TestCase):
    def test_parse_valid(self) -> None:
        p = llm.OpenRouterProvider("test-key")
        p._post = lambda url, body, headers: _openrouter_resp(  # type: ignore[assignment]
            '{"action":"get_price","params":{}}')
        self.assertEqual(p.parse_intent("查价"), {"action": "get_price", "params": {}})


class FallbackProviderTest(unittest.TestCase):
    class _Boom:
        name = "boom"

        def parse_intent(self, text):
            raise llm.ProviderError("down")

        def reply(self, text):
            raise llm.ProviderError("down")

    def test_falls_back_on_error(self) -> None:
        errors = []
        p = llm.FallbackProvider(self._Boom(), MockProvider(), on_error=errors.append)  # type: ignore[arg-type]
        out = p.parse_intent("查价")
        self.assertEqual(out, {"action": "get_price", "params": {}})
        self.assertEqual(len(errors), 1)

    def test_reply_falls_back(self) -> None:
        p = llm.FallbackProvider(self._Boom(), MockProvider())  # type: ignore[arg-type]
        self.assertIn("mock", p.reply("你好").lower())


class BuildProviderTest(unittest.TestCase):
    def test_mock_default(self) -> None:
        from felix_ai.server import build_provider
        p = build_provider(Config(llm_provider="mock"))
        self.assertIsInstance(p, MockProvider)

    def test_gemini_without_key_falls_back(self) -> None:
        from felix_ai.server import build_provider
        p = build_provider(Config(llm_provider="gemini", gemini_api_key=""))
        self.assertIsInstance(p, MockProvider)

    def test_gemini_with_key_wraps_fallback(self) -> None:
        from felix_ai.server import build_provider
        p = build_provider(Config(llm_provider="gemini", gemini_api_key="k"))
        self.assertTrue(p.name.endswith("+fallback"))
        self.assertIsInstance(p, llm.FallbackProvider)

    def test_openrouter_with_key(self) -> None:
        from felix_ai.server import build_provider
        p = build_provider(Config(llm_provider="openrouter", openrouter_api_key="k"))
        self.assertIsInstance(p, llm.FallbackProvider)

    def test_unknown_provider_falls_back(self) -> None:
        from felix_ai.server import build_provider
        p = build_provider(Config(llm_provider="nope"))
        self.assertIsInstance(p, MockProvider)


if __name__ == "__main__":
    unittest.main()
