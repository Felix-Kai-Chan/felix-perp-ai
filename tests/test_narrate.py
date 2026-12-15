"""叙事层：数字白名单是核心约束 —— LLM 不许说出 facts 之外的数量。"""

from __future__ import annotations

import unittest

from felix_ai.narrate import Narrator, build_messages, number_set, split_sentences

FACTS = "BTC 标记价 44975.65，指数价 45022.81（指数源 binance）"


class NumberSetTest(unittest.TestCase):
    def test_normalizes_thousands_and_trailing_zeros(self) -> None:
        self.assertEqual(number_set("44,975.650"), {"44975.65"})
        self.assertIn("0.5", number_set("买入 0.50"))


class SplitSentenceTest(unittest.TestCase):
    def test_keeps_tail(self) -> None:
        sentences, tail = split_sentences("第一句。第二句。未完")
        self.assertEqual(sentences, ["第一句。", "第二句。"])
        self.assertEqual(tail, "未完")

    def test_no_boundary(self) -> None:
        self.assertEqual(split_sentences("正在输"), ([], "正在输"))


class _Streaming:
    name = "fake"

    def __init__(self, chunks, fail_after=None):
        self.chunks = chunks
        self.fail_after = fail_after
        self.seen_messages = None

    def stream_text(self, messages, on_delta):
        self.seen_messages = messages
        for i, chunk in enumerate(self.chunks):
            if self.fail_after is not None and i >= self.fail_after:
                raise RuntimeError("boom")
            on_delta(chunk)
        return "".join(self.chunks)

class _NoStream:
    name = "mock"

    def parse_intent(self, text):
        return None

    def reply(self, text):
        return "fallback"


class NarratorTest(unittest.TestCase):
    def test_streams_sentences_and_allows_known_numbers(self) -> None:
        provider = _Streaming(["BTC 现价 44975.65。", "指数源是 binance。"])
        seen = []
        Narrator(provider).stream(FACTS, "btc 多少钱", FACTS, seen.append)
        self.assertEqual(seen, ["BTC 现价 44975.65。", "指数源是 binance。"])

    def test_hallucinated_number_falls_back_to_template(self) -> None:
        provider = _Streaming(["BTC 要涨到 120000 了。"])
        seen = []
        Narrator(provider).stream(FACTS, "btc 多少钱", FACTS, seen.append)
        self.assertEqual(seen, [FACTS])

    def test_number_from_question_is_allowed(self) -> None:
        provider = _Streaming(["你想买 0.5 个，现价 44975.65。"])
        seen = []
        Narrator(provider).stream(FACTS, "我买 0.5 个 btc", FACTS, seen.append)
        self.assertEqual(len(seen), 1)

    def test_provider_without_stream_uses_template(self) -> None:
        seen = []
        out = Narrator(_NoStream()).stream(FACTS, "btc", FACTS, seen.append)
        self.assertEqual(out, FACTS)
        self.assertEqual(seen, [FACTS])

    def test_stream_error_before_any_sentence_falls_back(self) -> None:
        seen = []
        Narrator(_Streaming(["x"], fail_after=0)).stream(FACTS, "q", FACTS, seen.append)
        self.assertEqual(seen, [FACTS])

    def test_stream_error_keeps_already_said_sentences(self) -> None:
        provider = _Streaming(["BTC 现价 44975.65。", "后文被截断"], fail_after=1)
        seen = []
        Narrator(provider).stream(FACTS, "q", FACTS, seen.append)
        self.assertEqual(seen, ["BTC 现价 44975.65。"])

    def test_messages_mark_facts_as_data(self) -> None:
        messages = build_messages(FACTS, "btc 多少钱")
        self.assertEqual(messages[0]["role"], "system")
        self.assertIn("<data>", messages[1]["content"])
        self.assertIn(FACTS, messages[1]["content"])


if __name__ == "__main__":
    unittest.main()
