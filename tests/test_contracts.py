from __future__ import annotations

import unittest

from felix_ai import contracts


class ValidateIntentTest(unittest.TestCase):
    def test_read_tool_ok(self) -> None:
        out = contracts.validate_intent({"action": "get_price", "params": {}})
        self.assertEqual(out["action"], "get_price")

    def test_missing_required_param(self) -> None:
        with self.assertRaises(contracts.ContractError):
            contracts.validate_intent({"action": "get_account", "params": {}})

    def test_unknown_action_rejected(self) -> None:
        with self.assertRaises(contracts.ContractError):
            contracts.validate_intent({"action": "rm_rf", "params": {}})

    def test_unknown_param_rejected(self) -> None:
        with self.assertRaises(contracts.ContractError):
            contracts.validate_intent({"action": "get_price", "params": {"x": "1"}})

    def test_enum_rejected(self) -> None:
        with self.assertRaises(contracts.ContractError):
            contracts.validate_intent(
                {"action": "place_order", "params": {
                    "user": "0x1", "base": "ETH", "side": "hodl", "qty": "1", "price": "1"}}
            )


if __name__ == "__main__":
    unittest.main()
