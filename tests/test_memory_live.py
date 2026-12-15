"""短期记忆（多轮指代）+ live 真实下单（confirm 带钱包签名）的端到端测试。"""

from __future__ import annotations

import json
import threading
import unittest
from typing import List

from felix_ai.config import Config
from felix_ai.memory import ConversationMemory, render_history
from felix_ai.providers.mock import MockProvider
from felix_ai.server import make_server
from tests import ws_client
from tests.stub_api import StubApi

ADDR = "0x1111111111111111111111111111111111111111"
TERMINAL = {"draft", "done", "result", "message", "error", "executed", "cancelled"}


# ---------------- 单元：记忆 ----------------

class ConversationMemoryTest(unittest.TestCase):
    def test_append_and_trim(self) -> None:
        mem = ConversationMemory(max_turns=2)
        for i in range(10):
            mem.append("k", "user", "u%d" % i)
            mem.append("k", "assistant", "a%d" % i)
        items = mem.history("k")
        self.assertEqual(len(items), 4)  # 2 轮 * 2 条
        self.assertEqual(items[-1]["text"], "a9")

    def test_last_intent_is_structured(self) -> None:
        mem = ConversationMemory()
        mem.append("k", "assistant", "草稿已生成", {"action": "place_order", "params": {"qty": "0.5"}})
        self.assertEqual(mem.last_intent("k"), {"action": "place_order", "params": {"qty": "0.5"}})

    def test_render_history(self) -> None:
        text = render_history([
            {"role": "user", "text": "查价格"},
            {"role": "assistant", "text": "1 万", "intent": {"action": "get_price"}},
        ])
        self.assertIn("用户：查价格", text)
        self.assertIn("意图:get_price", text)


# ---------------- 单元：mock 指代解析 ----------------

class MockFollowupTest(unittest.TestCase):
    def test_half_reuses_last_place_order(self) -> None:
        p = MockProvider()
        hist = [{"role": "assistant", "text": "草稿",
                 "intent": {"action": "place_order",
                            "params": {"user": ADDR, "base": "BTC", "side": "buy", "qty": "0.5", "price": "3200"}}}]
        intent = p.parse_intent("再买一半", history=hist)
        self.assertIsNotNone(intent)
        self.assertEqual(intent["action"], "place_order")
        self.assertEqual(intent["params"]["qty"], "0.25")
        self.assertEqual(intent["params"]["side"], "buy")
        self.assertEqual(intent["params"]["user"], ADDR)

    def test_repeat_without_half_keeps_qty(self) -> None:
        p = MockProvider()
        hist = [{"intent": {"action": "place_order",
                            "params": {"user": ADDR, "base": "BTC", "side": "buy", "qty": "0.5", "price": "3200"}}}]
        intent = p.parse_intent("再卖", history=hist)
        self.assertEqual(intent["params"]["side"], "sell")
        self.assertEqual(intent["params"]["qty"], "0.5")

    def test_no_history_returns_none(self) -> None:
        self.assertIsNone(MockProvider().parse_intent("再买一半", history=[]))


# ---------------- 集成：WS 端到端 ----------------

def _serve(cfg: Config):
    httpd = make_server(cfg, provider=MockProvider())
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, thread


def _collect(sock, limit: int = 30) -> List[dict]:
    frames = []
    for _ in range(limit):
        msg = ws_client.recv_json(sock)
        frames.append(msg)
        if msg.get("type") in TERMINAL:
            break
    return frames


PAYLOAD = {
    "signature": "0x" + "ab" * 65,
    "nonce": "12345",
    "expiry": 1700000000,
    "client_order_id": "idem-abc",
    "maker": ADDR,
    "symbol": "BTC-PERP",
    "taker": "",
    "base_token": "0x" + "00" * 20,
    "quote_token": "0x" + "00" * 20,
    "is_long": True,
    "price": "320000000000",
    "qty": "50000000",
    "fee_rate": "0",
    "tif": "GTC",
}


class MultiTurnWsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.stub = StubApi().start()
        cls.cfg = Config(host="127.0.0.1", port=0, api_base=cls.stub.base_url,
                         llm_provider="mock", llm_streaming=True, ai_write_mode="dry_run")
        cls.httpd, cls.thread = _serve(cls.cfg)
        cls.port = cls.httpd.server_address[1]

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)
        cls.stub.stop()

    def test_followup_halves_quantity_in_same_connection(self) -> None:
        sock = ws_client.connect("127.0.0.1", self.port)
        try:
            ws_client.send_text(sock, json.dumps(
                {"type": "chat", "text": "下单 buy BTC 0.5 3200 %s" % ADDR, "stream": True}))
            first = _collect(sock)
            draft1 = [f for f in first if f.get("type") == "draft"]
            self.assertTrue(draft1, first)
            self.assertEqual(draft1[0]["draft"]["params"]["qty"], "0.5")

            # 同一连接：指代上一轮 -> 数量减半
            ws_client.send_text(sock, json.dumps({"type": "chat", "text": "再买一半", "stream": True}))
            second = _collect(sock)
            draft2 = [f for f in second if f.get("type") == "draft"]
            self.assertTrue(draft2, second)
            params = draft2[0]["draft"]["params"]
            self.assertEqual(params["qty"], "0.25")
            self.assertEqual(params["user"], ADDR)
        finally:
            ws_client.close(sock)


class LiveConfirmWsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.stub = StubApi().start()
        cls.cfg = Config(host="127.0.0.1", port=0, api_base=cls.stub.base_url,
                         llm_provider="mock", llm_streaming=True, ai_write_mode="live")
        cls.httpd, cls.thread = _serve(cls.cfg)
        cls.port = cls.httpd.server_address[1]

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)
        cls.stub.stop()

    def _new_draft(self, sock) -> dict:
        ws_client.send_text(sock, json.dumps(
            {"type": "chat", "text": "下单 buy BTC 0.5 3200 %s" % ADDR, "stream": True}))
        frames = _collect(sock)
        drafts = [f for f in frames if f.get("type") == "draft"]
        self.assertTrue(drafts, frames)
        return drafts[0]["draft"]

    def test_confirm_with_signature_hits_go_api(self) -> None:
        self.stub.orders.clear()
        sock = ws_client.connect("127.0.0.1", self.port)
        try:
            draft = self._new_draft(sock)
            ws_client.send_text(sock, json.dumps(
                {"type": "confirm", "draft_id": draft["id"], **PAYLOAD}))
            frames = _collect(sock)
            executed = [f for f in frames if f.get("type") == "executed"]
            self.assertTrue(executed, frames)
            self.assertTrue(executed[0]["result"]["ok"])
        finally:
            ws_client.close(sock)

        self.assertEqual(len(self.stub.orders), 1)
        body = self.stub.orders[0]["body"]
        self.assertEqual(body["signature"], PAYLOAD["signature"])
        self.assertEqual(body["price"], "320000000000")
        self.assertEqual(body["qty"], "50000000")
        self.assertEqual(body["is_long"], True)
        self.assertEqual(body["symbol"], "BTC-PERP")
        self.assertEqual(self.stub.orders[0]["idempotency_key"], body["client_order_id"])

    def test_confirm_with_mismatched_price_rejected(self) -> None:
        self.stub.orders.clear()
        sock = ws_client.connect("127.0.0.1", self.port)
        try:
            draft = self._new_draft(sock)
            bad = dict(PAYLOAD, price="999900000000")
            ws_client.send_text(sock, json.dumps(
                {"type": "confirm", "draft_id": draft["id"], **bad}))
            frames = _collect(sock)
            errors = [f for f in frames if f.get("type") == "error"]
            self.assertTrue(errors, frames)
            self.assertIn("不一致", errors[0]["error"])
        finally:
            ws_client.close(sock)
        self.assertEqual(self.stub.orders, [])  # 换单被拦在前端 → 从未提交

    def test_cancel_after_draft(self) -> None:
        sock = ws_client.connect("127.0.0.1", self.port)
        try:
            draft = self._new_draft(sock)
            ws_client.send_text(sock, json.dumps({"type": "cancel", "draft_id": draft["id"]}))
            frames = _collect(sock)
            self.assertTrue(any(f.get("type") == "cancelled" for f in frames), frames)
        finally:
            ws_client.close(sock)


if __name__ == "__main__":
    unittest.main()
