from __future__ import annotations

import unittest

from felix_ai.providers.mock import MockProvider

LONG = "0x1111111111111111111111111111111111111111"


class MockIntentTest(unittest.TestCase):
    def setUp(self) -> None:
        self.p = MockProvider()

    def test_price(self) -> None:
        out = self.p.parse_intent("现在 ETH 价格多少")
        self.assertEqual(out["action"], "get_price")

    def test_price_short_form(self) -> None:
        out = self.p.parse_intent("查价")
        self.assertEqual(out["action"], "get_price")

    def test_funding(self) -> None:
        out = self.p.parse_intent("查一下资金费率")
        self.assertEqual(out["action"], "get_funding_rate")

    def test_positions_all(self) -> None:
        out = self.p.parse_intent("帮我看看持仓")
        self.assertEqual(out["action"], "get_positions")
        self.assertEqual(out["params"], {})

    def test_positions_with_address(self) -> None:
        out = self.p.parse_intent("查持仓 %s" % LONG)
        self.assertEqual(out["action"], "get_positions")
        self.assertEqual(out["params"]["user"], LONG)

    def test_liquidation_requires_address(self) -> None:
        out = self.p.parse_intent("查强平")
        self.assertEqual(out["action"], "get_liquidation_price")
        self.assertEqual(out["params"], {})
        out = self.p.parse_intent("查强平 %s" % LONG)

    def test_place_natural(self) -> None:
        out = self.p.parse_intent("帮我在 46000 买入1BTC")
        self.assertEqual(out["action"], "place_order")
        self.assertEqual(out["params"]["side"], "buy")
        self.assertEqual(out["params"]["base"], "BTC")
        self.assertEqual(out["params"]["qty"], "1")
        self.assertEqual(out["params"]["price"], "46000")

    def test_place_natural_short(self) -> None:
        out = self.p.parse_intent("在 46000 买入 1 BTC")
        self.assertEqual(out["action"], "place_order")
        self.assertEqual(out["params"]["side"], "buy")
        self.assertEqual(out["params"]["base"], "BTC")
        self.assertEqual(out["params"]["qty"], "1")
        self.assertEqual(out["params"]["price"], "46000")

    def test_place_natural_sell(self) -> None:
        out = self.p.parse_intent("卖出 2 BTC 50000")
        self.assertEqual(out["action"], "place_order")
        self.assertEqual(out["params"]["side"], "sell")
        self.assertEqual(out["params"]["base"], "BTC")
        self.assertEqual(out["params"]["qty"], "2")
        self.assertEqual(out["params"]["price"], "50000")

    def test_place_with_address(self) -> None:
        out = self.p.parse_intent("帮我在 46000 买入1BTC %s" % LONG)
        self.assertEqual(out["action"], "place_order")
        self.assertEqual(out["params"]["user"], LONG)

    def test_account_requires_address(self) -> None:
        out = self.p.parse_intent("查余额")
        self.assertEqual(out["action"], "get_account")
        self.assertEqual(out["params"], {})
        out = self.p.parse_intent("查余额 %s" % LONG)
        self.assertEqual(out["action"], "get_account")
        self.assertEqual(out["params"]["user"], LONG)

    def test_place_order(self) -> None:
        out = self.p.parse_intent("下单 buy ETH 0.5 3200 %s" % LONG)
        self.assertEqual(out["action"], "place_order")
        self.assertEqual(out["params"], {
            "user": LONG, "base": "ETH", "side": "buy", "qty": "0.5", "price": "3200"})

    def test_place_order_chinese_side(self) -> None:
        out = self.p.parse_intent("下单 买入 ETH 1 3000 %s" % LONG)
        self.assertEqual(out["params"]["side"], "buy")

    def test_place_order_price_before_qty(self) -> None:
        # 用户口述「下单 buy 45000 0.4 BTC」：价格在前、数量在后、币种在最后也要认对
        out = self.p.parse_intent("下单 buy 45000 0.4 BTC")
        self.assertEqual(out["action"], "place_order")
        self.assertEqual(out["params"], {
            "base": "BTC", "side": "buy", "qty": "0.4", "price": "45000"})

    def test_place_order_price_before_qty_with_address(self) -> None:
        out = self.p.parse_intent("下单 sell 50000 1.5 ETH %s" % LONG)
        self.assertEqual(out["params"], {
            "user": LONG, "base": "ETH", "side": "sell", "qty": "1.5", "price": "50000"})

    def test_place_order_same_magnitude_keeps_qty_first(self) -> None:
        # 两个数同量级无法按大小区分，按文档约定「数量在前、价格在后」兜底
        out = self.p.parse_intent("下单 buy ETH 0.5 800")
        self.assertEqual(out["params"]["qty"], "0.5")
        self.assertEqual(out["params"]["price"], "800")

    def test_place_order_missing_price(self) -> None:
        self.assertIsNone(self.p.parse_intent("下单 buy ETH 0.5 %s" % LONG))

    def test_cancel_order(self) -> None:
        out = self.p.parse_intent("撤单 ord_123 %s" % LONG)
        self.assertEqual(out["action"], "cancel_order")
        self.assertEqual(out["params"], {"user": LONG, "order_id": "ord_123"})

    def test_chat_returns_none(self) -> None:
        self.assertIsNone(self.p.parse_intent("你好呀"))


if __name__ == "__main__":
    unittest.main()
