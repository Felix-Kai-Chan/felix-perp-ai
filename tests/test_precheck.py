"""下单前预检：公式必须与引擎 orderbook/pkg/margin 一致。

引擎口径（felix-perp-orderbook/pkg/margin/margin.go）：
  Leverage = 10, MMR = 0.5%
  LONG : liq = avg * (L-1) / (L * (1-MMR)) = avg * 9 / 9.95
  SHORT: liq = avg * (L+1) / (L * (1+MMR)) = avg * 11 / 10.05
逐仓模型：equity = initialMargin + pnl，强平价只由开仓均价决定。
"""

from __future__ import annotations

from decimal import Decimal
import unittest

from felix_ai.server import _engine_liq_price, _precheck_order
from felix_ai.tools.api_client import ApiClient
from tests.stub_api import StubApi

LONG_USER = "0x1111111111111111111111111111111111111111"   # stub 中：long 0.5 @ 45000, liq 31000
NO_POS_USER = "0x9999999999999999999999999999999999999999"  # stub 中无持仓


class EngineFormulaTest(unittest.TestCase):
    """公式复刻校验：用真实引擎返回值验证。"""

    def test_matches_engine_long(self) -> None:
        # 真实链上仓位：avg 47426.85833116 → 引擎 liquidation_price 42898.66582717
        liq = _engine_liq_price(Decimal("47426.85833116"), "long")
        self.assertEqual(str(liq), "42898.67")

    def test_matches_engine_short(self) -> None:
        # 真实链上仓位：avg 53000 → 引擎 liquidation_price 58009.95024875
        liq = _engine_liq_price(Decimal("53000"), "short")
        self.assertEqual(str(liq), "58009.95")

    def test_invalid_input(self) -> None:
        self.assertIsNone(_engine_liq_price(Decimal("0"), "long"))
        self.assertIsNone(_engine_liq_price(Decimal("-1"), "short"))
        self.assertIsNone(_engine_liq_price(Decimal("100"), "weird"))


class PrecheckTest(unittest.TestCase):
    def setUp(self) -> None:
        self.stub = StubApi().start()
        self.client = ApiClient(self.stub.base_url)

    def tearDown(self) -> None:
        self.stub.stop()

    # --- 无持仓：单纯开仓 ---

    def test_long_open_without_position(self) -> None:
        out = _precheck_order(self.client, {"side": "buy", "price": "3200", "qty": "0.5",
                                            "user": NO_POS_USER})
        self.assertEqual(out["notional_usdt"], "1600")
        self.assertEqual(out["required_margin_usdt"], "160")
        self.assertEqual(out["can_open"], True)
        self.assertEqual(out["available_usdt"], "900")
        self.assertEqual(out["post_qty"], "0.5")
        self.assertEqual(out["post_avg_price"], "3200")
        # liq = 3200 * 9 / 9.95
        self.assertEqual(out["est_liq_price"], "2894.47")
        self.assertIsNone(out["current_liq_price"])
        self.assertEqual(out["leverage"], 10)
        self.assertEqual(out["mmr_pct"], 0.5)

    def test_short_open_without_position(self) -> None:
        out = _precheck_order(self.client, {"side": "sell", "price": "3100", "qty": "0.2",
                                            "user": NO_POS_USER})
        # liq = 3100 * 11 / 10.05
        self.assertEqual(out["est_liq_price"], "3393.03")
        self.assertEqual(out["required_margin_usdt"], "62")

    # --- 有持仓：加仓 / 减仓 / 反向 ---

    def test_add_to_long_position(self) -> None:
        out = _precheck_order(self.client, {"side": "buy", "price": "46000", "qty": "0.5",
                                            "user": LONG_USER})
        # 合并均价 = (0.5*45000 + 0.5*46000) / 1.0 = 45500
        self.assertEqual(out["post_qty"], "1")
        self.assertEqual(out["post_avg_price"], "45500")
        # liq = 45500 * 9 / 9.95
        self.assertEqual(out["est_liq_price"], "41155.78")
        self.assertEqual(out["current_liq_price"], "31000")
        self.assertEqual(out["required_margin_usdt"], "2300")

    def test_reduce_long_position(self) -> None:
        out = _precheck_order(self.client, {"side": "sell", "price": "46000", "qty": "0.2",
                                            "user": LONG_USER})
        # 减仓：剩余 0.3，均价不变，不新增保证金
        self.assertEqual(out["post_qty"], "0.3")
        self.assertEqual(out["post_avg_price"], "45000")
        self.assertEqual(out["required_margin_usdt"], "0")
        self.assertEqual(out["est_liq_price"], "40703.52")
        self.assertEqual(out["can_open"], True)

    def test_flip_to_short(self) -> None:
        out = _precheck_order(self.client, {"side": "sell", "price": "46000", "qty": "0.8",
                                            "user": LONG_USER})
        # 先平 0.5 再反向开 0.3，均价按本次价起算
        self.assertEqual(out["post_qty"], "0.3")
        self.assertEqual(out["post_avg_price"], "46000")
        self.assertEqual(out["required_margin_usdt"], "3680")  # 0.8*46000/10
        # 空仓 liq = 46000 * 11 / 10.05
        self.assertEqual(out["est_liq_price"], "50348.26")

    # --- 边界 ---

    def test_insufficient_margin_still_shows_liq(self) -> None:
        # 引擎是逐仓模型：强平价与余额无关，保证金不足时仍显示（另给出 can_open=false）
        self.stub.handler.orders  # noqa: B018 - 仅确保 handler 已就绪
        out = _precheck_order(ApiClient(self.stub.base_url),
                              {"side": "buy", "price": "60000", "qty": "1",
                               "user": NO_POS_USER})
        self.assertEqual(out["can_open"], False)
        self.assertEqual(out["required_margin_usdt"], "6000")
        self.assertIsNotNone(out["est_liq_price"])

    def test_bad_params(self) -> None:
        self.assertIsNone(_precheck_order(self.client, {"side": "hold", "price": "1", "qty": "1"}))
        self.assertIsNone(_precheck_order(self.client, {"side": "buy", "price": "0", "qty": "1"}))
        self.assertIsNone(_precheck_order(self.client, {"side": "buy", "price": "1", "qty": "0"}))

    def test_price_range_flag(self) -> None:
        ok = _precheck_order(self.client, {"side": "buy", "price": "45000", "qty": "0.4",
                                           "user": NO_POS_USER})
        self.assertEqual(ok["price_in_range"], True)
        self.assertEqual(ok["price_min_usdt"], "100")
        self.assertEqual(ok["price_max_usdt"], "150000")
        bad = _precheck_order(self.client, {"side": "buy", "price": "0.4", "qty": "45000",
                                            "user": NO_POS_USER})
        self.assertEqual(bad["price_in_range"], False)


if __name__ == "__main__":
    unittest.main()
