from __future__ import annotations

import unittest

from felix_ai.tools import registry, readonly
from felix_ai.tools.api_client import ApiClient
from felix_ai.tools.readonly import ToolError
from tests.stub_api import StubApi

LONG = "0x1111111111111111111111111111111111111111"
SHORT = "0x2222222222222222222222222222222222222222"


class ReadOnlyToolsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.stub = StubApi().start()
        cls.client = ApiClient(cls.stub.base_url)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.stub.stop()

    def test_get_price(self) -> None:
        out = readonly.get_price(self.client)
        self.assertEqual(out["mark_price"], "44975.64539076")
        self.assertEqual(out["index_source"].lower(), "binance")
        self.assertTrue(out["valid"])

    def test_get_account(self) -> None:
        out = readonly.get_account(self.client, LONG)
        self.assertEqual(out["balance"], "1000000000000000000000")
        self.assertEqual(out["unit"], "USDT_1e18")

    def test_get_account_invalid_address(self) -> None:
        with self.assertRaises(ToolError):
            readonly.get_account(self.client, "0xabc")

    def test_get_positions_all(self) -> None:
        out = readonly.get_positions(self.client)
        self.assertEqual(out["count"], 2)

    def test_get_positions_filtered(self) -> None:
        out = readonly.get_positions(self.client, LONG)
        self.assertEqual(out["count"], 1)
        self.assertEqual(out["positions"][0]["side"], "long")

    def test_get_liquidation_price(self) -> None:
        out = readonly.get_liquidation_price(self.client, SHORT)
        self.assertEqual(len(out["positions"]), 1)
        self.assertEqual(out["positions"][0]["liquidation_price"], 52000.0)

    def test_funding_not_available(self) -> None:
        out = readonly.get_funding_rate("ETH")
        self.assertFalse(out["available"])
        self.assertEqual(out["base"], "ETH")


class RegistryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.stub = StubApi().start()
        cls.client = ApiClient(cls.stub.base_url)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.stub.stop()

    def test_dispatch_price_and_summary(self) -> None:
        result = registry.dispatch("get_price", {}, self.client)
        say = registry.summarize("get_price", result)
        self.assertIn("标记价", say)

    def test_dispatch_write_gated(self) -> None:
        with self.assertRaises(ToolError):
            registry.dispatch("place_order", {
                "user": LONG, "base": "ETH", "side": "buy", "qty": "1", "price": "1"}, self.client)


if __name__ == "__main__":
    unittest.main()
