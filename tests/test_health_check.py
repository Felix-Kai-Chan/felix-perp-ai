"""功能4：一句话体检（health_check 聚合）。"""

from __future__ import annotations

import unittest

from felix_ai.providers.mock import MockProvider
from felix_ai.tools import registry
from felix_ai.tools.api_client import ApiClient
from tests.stub_api import StubApi

USER = "0x1111111111111111111111111111111111111111"


class HealthIntentTest(unittest.TestCase):
    def test_health_phrases(self) -> None:
        p = MockProvider()
        for text in ("帮我体检一下", "账户总览", "查一下我所有仓位的盈亏和强平距离",
                     "我的仓位情况怎么样 " + USER):
            intent = p.parse_intent(text)
            self.assertIsNotNone(intent, text)
            self.assertEqual(intent["action"], "health_check", text)

    def test_plain_position_query_unchanged(self) -> None:
        p = MockProvider()
        intent = p.parse_intent("查持仓 " + USER)
        self.assertEqual(intent["action"], "get_positions")
        intent2 = p.parse_intent("查强平 " + USER)
        self.assertEqual(intent2["action"], "get_liquidation_price")


class HealthToolTest(unittest.TestCase):
    def setUp(self) -> None:
        self.stub = StubApi().start()
        self.client = ApiClient(self.stub.base_url)

    def tearDown(self) -> None:
        self.stub.stop()

    def test_aggregates_account_and_positions(self) -> None:
        res = registry.dispatch("health_check", {"user": USER}, self.client)
        self.assertEqual(res["position_count"], 1)  # stub 中该地址只有 1 个 long 持仓
        self.assertEqual(res["balance"], "1000000000000000000000")
        self.assertEqual(res["available"], "900000000000000000000")
        self.assertEqual(res["mark_price"], "44975.64539076")
        pos = res["positions"][0]
        self.assertEqual(pos["side"], "long")
        # 浮盈 = (44975.64539076 - 45000) * 0.5 ≈ -12.18
        self.assertAlmostEqual(pos["unrealized_pnl"], -12.18, places=1)
        # 距强平 = |44975.64539076 - 31000| / 44975.64539076 ≈ 31.07%
        self.assertAlmostEqual(pos["distance_to_liq_pct"], 31.07, places=1)
        self.assertAlmostEqual(res["total_unrealized_pnl"], -12.18, places=1)

    def test_summary_text_is_human_readable(self) -> None:
        res = registry.dispatch("health_check", {"user": USER}, self.client)
        said = registry.summarize("health_check", res)
        self.assertIn("余额", said)
        self.assertIn("1 个持仓", said)
        self.assertIn("强平", said)
        self.assertIn("距强平", said)
        # 不泄漏 1e18 原始值
        self.assertNotIn("1e18", said)
        self.assertNotIn("1000000000000000000000", said)

    def test_empty_address_rejected(self) -> None:
        from felix_ai.tools.readonly import ToolError
        with self.assertRaises(ToolError):
            registry.dispatch("health_check", {"user": "not-an-address"}, self.client)


if __name__ == "__main__":
    unittest.main()
