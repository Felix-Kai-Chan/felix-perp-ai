"""E：写路径——草稿只到 pending_confirm，确认后才提交；live 模式签名由 confirm 带入。

这里用假 ApiClient，不触网。
"""

from __future__ import annotations

import unittest
from typing import Any, Dict

from felix_ai import drafts
from felix_ai.drafts import (
    ConfirmRejected,
    DraftNotFound,
    DraftService,
    ExecutorError,
    GoApiExecutor,
    MemoryDraftStore,
)
from felix_ai.tools.api_client import ApiError

ADDR = "0x1111111111111111111111111111111111111111"


class FakeClient:
    base_url = "http://fake"
    token = ""
    timeout = 20.0

    def __init__(self, response: Any = None, error: str | None = None):
        self.response = response
        self.error = error
        self.last_body: Dict[str, Any] | None = None
        self.last_headers: Dict[str, str] | None = None
        self.calls = 0

    def get_json(self, path, params=None, timeout=None, token=None):
        return self.response

    def post_json(self, path, body=None, timeout=None, token=None, extra_headers=None):
        self.calls += 1
        self.last_body = body
        self.last_headers = extra_headers or {}
        if self.error:
            raise ApiError(self.error)
        return self.response

    def cancel_order(self, *, order_id, maker, sig, nonce, expiry, timeout=None, token=None,
                     idem_key=None):
        self.calls += 1
        self.last_body = {
            "order_id": order_id, "maker": maker, "sig": sig, "nonce": nonce, "expiry": expiry,
        }
        self.last_headers = {}
        if self.error:
            raise ApiError(self.error)
        return {"ok": True, "cancelled": order_id}


def place_order_params(**over) -> dict:
    base = {"user": ADDR, "base": "BTC", "side": "buy", "qty": "0.5", "price": "3200"}
    base.update(over)
    return base


def signed_order(**over) -> dict:
    base = {
        "signature": "0x" + "11" * 65,
        "nonce": "7",
        "expiry": 1700000000,
        "client_order_id": "abc",
        "maker": ADDR,
        "symbol": "BTC-PERP",
        "is_long": True,
        "price": "320000000000",
        "qty": "50000000",
        "fee_rate": "0",
        "tif": "GTC",
        "base_token": "",
        "quote_token": "",
    }
    base.update(over)
    return base


class GoApiExecutorTest(unittest.TestCase):
    def test_live_mode_field(self) -> None:
        self.assertEqual(GoApiExecutor(FakeClient()).mode, "live")
        self.assertEqual(drafts.DryRunExecutor().mode, "dry_run")

    def test_place_order_forwards_signed_fields(self) -> None:
        client = FakeClient({"status": "accepted"})
        ex = GoApiExecutor(client)  # type: ignore[arg-type]
        out = ex.execute("place_order", place_order_params(),
                         idem_key="abc", signed_order=signed_order())
        self.assertTrue(out["executed"])
        self.assertEqual(client.last_body["maker"], ADDR)
        self.assertTrue(client.last_body["is_long"])
        self.assertEqual(client.last_body["signature"], "0x" + "11" * 65)
        self.assertEqual(client.last_headers["Idempotency-Key"], "abc")
        self.assertEqual(client.last_body["client_order_id"], "abc")
        # 价格/数量按 1e8 精度整数发给 Go
        self.assertEqual(client.last_body["price"], "320000000000")
        self.assertEqual(client.last_body["qty"], "50000000")

    def test_side_sell_maps_to_short(self) -> None:
        client = FakeClient({"status": "accepted"})
        GoApiExecutor(client).execute("place_order", place_order_params(side="sell"),
                                      signed_order=signed_order(is_long=False))  # type: ignore[arg-type]
        self.assertFalse(client.last_body["is_long"])

    def test_upstream_error_raises_executor_error(self) -> None:
        client = FakeClient(error='HTTP 400 for /api/orders: {"error":"bad signature"}')
        with self.assertRaises(ExecutorError):
            GoApiExecutor(client).execute("place_order", place_order_params(),
                                          signed_order=signed_order())  # type: ignore[arg-type]

    def test_price_out_of_range_error_is_friendly(self) -> None:
        client = FakeClient(
            error="HTTP 400 for /api/orders: invalid request: "
                  "BTC-PERP price outside configured market range")
        with self.assertRaises(ExecutorError) as ctx:
            GoApiExecutor(client).execute("place_order", place_order_params(price="0.4", qty="45000"),
                                          signed_order=signed_order())  # type: ignore[arg-type]
        msg = str(ctx.exception)
        self.assertIn("价格超出允许范围", msg)
        self.assertIn("100", msg)
        self.assertIn("150,000", msg)

    def test_cancel_forwards_to_go_api(self) -> None:
        client = FakeClient({"status": "accepted"})
        out = GoApiExecutor(client).execute("cancel_order",
                                            {"user": ADDR, "order_id": "ord-123"},
                                            signed_order=signed_order(order_id="ord-123"))  # type: ignore[arg-type]
        self.assertTrue(out["executed"])
        self.assertEqual(out["result"]["ok"], True)
        self.assertEqual(client.last_body["order_id"], "ord-123")
        self.assertEqual(client.last_body["maker"], ADDR)
        self.assertEqual(client.last_body["sig"], "0x" + "11" * 65)

    def test_cancel_resolves_descriptive_order_id(self) -> None:
        # "撤单 43000 BTC的做空"：按开放订单 price/qty（1e8 缩放）匹配到真实 order_id
        client = FakeClient({"orders": [{
            "order_id": "real-43000",
            "side": "sell",
            "price": "4300000000000",      # 43000 * 1e8
            "original_qty": "100000000",   # 1 * 1e8
            "remaining_qty": "100000000",
            "status": "OPEN",
        }]})
        rid = GoApiExecutor(client)._resolve_order_id(
            "43000 BTC的做空。", {"user": ADDR}, ADDR)
        self.assertEqual(rid, "real-43000")

    def test_cancel_no_open_order_raises(self) -> None:
        client = FakeClient({"orders": []})
        with self.assertRaises(ExecutorError):
            GoApiExecutor(client)._resolve_order_id(
                "43000 BTC的做空。", {"user": ADDR}, ADDR)

    def test_unknown_action_raises(self) -> None:
        with self.assertRaises(ExecutorError):
            GoApiExecutor(FakeClient()).execute("get_price", {},
                                                signed_order=signed_order())  # type: ignore[arg-type]


class ConfirmGateTest(unittest.TestCase):
    def svc(self, executor) -> DraftService:
        return DraftService(MemoryDraftStore(), executor)

    def test_draft_never_executes_before_confirm(self) -> None:
        client = FakeClient({"status": "accepted"})
        svc = self.svc(GoApiExecutor(client))  # type: ignore[arg-type]
        draft = svc.propose(user=ADDR, action="place_order", params=place_order_params(), say="")
        self.assertEqual(draft["status"], "pending_confirm")
        self.assertEqual(client.calls, 0)  # 草稿阶段绝不下单

    def test_confirm_passes_wallet_signature(self) -> None:
        client = FakeClient({"status": "accepted"})
        svc = self.svc(GoApiExecutor(client))  # type: ignore[arg-type]
        draft = svc.propose(user=ADDR, action="place_order", params=place_order_params(), say="")
        out = svc.confirm(draft["id"], signed_order=signed_order())
        self.assertTrue(out["result"]["ok"])
        self.assertTrue(out["result"]["executed"])
        self.assertEqual(client.last_body["signature"], "0x" + "11" * 65)
        self.assertEqual(client.last_body["nonce"], "7")

    def test_failed_execution_marked_not_ok(self) -> None:
        client = FakeClient(error='HTTP 400 for /api/orders: {"error":"signature must be 65 bytes"}')
        svc = self.svc(GoApiExecutor(client))  # type: ignore[arg-type]
        draft = svc.propose(user=ADDR, action="place_order", params=place_order_params(), say="")
        out = svc.confirm(draft["id"], signed_order=signed_order())
        self.assertFalse(out["result"]["ok"])
        self.assertIn("signature", out["result"]["error"])
        self.assertEqual(out["draft"]["status"], "failed")

    def test_double_confirm_rejected(self) -> None:
        client = FakeClient({"status": "accepted"})
        svc = self.svc(GoApiExecutor(client))  # type: ignore[arg-type]
        draft = svc.propose(user=ADDR, action="place_order", params=place_order_params(), say="")
        svc.confirm(draft["id"], signed_order=signed_order())
        with self.assertRaises(drafts.DraftError):
            svc.confirm(draft["id"], signed_order=signed_order())
        self.assertEqual(client.calls, 1)  # 不会重复下单

    def test_signature_mismatch_rejected(self) -> None:
        client = FakeClient({"status": "accepted"})
        svc = self.svc(GoApiExecutor(client))  # type: ignore[arg-type]
        draft = svc.propose(user=ADDR, action="place_order", params=place_order_params(), say="")
        # 签名订单价格与草稿不符
        bad = dict(signed_order(), price="999000000000")
        with self.assertRaises(ConfirmRejected):
            svc.confirm(draft["id"], signed_order=bad)

    def test_unknown_draft(self) -> None:
        svc = self.svc(drafts.DryRunExecutor())
        with self.assertRaises(DraftNotFound):
            svc.confirm(999)


if __name__ == "__main__":
    unittest.main()
