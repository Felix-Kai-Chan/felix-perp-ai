"""功能1：对话式配置 Bot 阈值/开关（意图 -> 草稿 -> 确认 -> PUT /api/bots）。"""

from __future__ import annotations

import json
import threading
import unittest

from felix_ai.config import Config
from felix_ai.drafts import DraftService, ExecutorError, GoApiExecutor, MemoryDraftStore
from felix_ai.providers.mock import MockProvider
from felix_ai.server import make_server
from tests import ws_client
from tests.stub_api import StubApi

ADDR = "0x1111111111111111111111111111111111111111"
TERMINAL = {"draft", "done", "result", "message", "error", "executed", "cancelled"}


class BotIntentTest(unittest.TestCase):
    def p(self):
        return MockProvider()

    def test_set_buy_trigger_price(self) -> None:
        intent = self.p().parse_intent("把 W 号 bot 买入触发价设成 45000")
        self.assertEqual(intent["action"], "update_bot_config")
        self.assertEqual(intent["params"]["bot_id"], "W")
        self.assertEqual(intent["params"]["buy_trigger_price"], "45000")
        self.assertEqual(intent["params"]["buy_trigger_enabled"], "true")

    def test_toggle_bot(self) -> None:
        on = self.p().parse_intent("开启 X bot")
        self.assertEqual(on["params"], {"bot_id": "X", "enabled": "true"})
        off = self.p().parse_intent("关闭 Z bot")
        self.assertEqual(off["params"], {"bot_id": "Z", "enabled": "false"})

    def test_direction_and_order_type(self) -> None:
        intent = self.p().parse_intent("把 W bot 买入方向改成高于等于")
        self.assertEqual(intent["params"]["buy_trigger_direction"], "ABOVE_OR_EQUAL")
        intent2 = self.p().parse_intent("把 X bot 买入订单类型改成限价单")
        self.assertEqual(intent2["params"]["buy_trigger_order_type"], "LIMIT")

    def test_not_bot_text(self) -> None:
        self.assertIsNone(self.p().parse_intent("查一下 BTC 价格")["action"] == "update_bot_config" or None)

    def test_bot_process_intents(self) -> None:
        p = self.p()
        self.assertEqual(p.parse_intent("启动 W bot"),
                         {"action": "start_bot", "params": {"bot_id": "W"}})
        self.assertEqual(p.parse_intent("停止 X bot"),
                         {"action": "stop_bot", "params": {"bot_id": "X"}})
        # "开启/关闭" 仍是改配置开关，不是拉起/结束进程
        on = p.parse_intent("开启 Y bot")
        self.assertEqual(on["action"], "update_bot_config")
        self.assertEqual(on["params"]["enabled"], "true")
        off = p.parse_intent("关闭 Z bot")
        self.assertEqual(off["action"], "update_bot_config")
        self.assertEqual(off["params"]["enabled"], "false")


class BotExecutorTest(unittest.TestCase):
    def setUp(self) -> None:
        self.stub = StubApi().start()
        self.stub.handler.bots.clear()
        self.stub.handler.bot_updates.clear()
        self.stub.handler.bot_calls.clear()
        self.stub.set_bot("W", enabled=False, buy_order_qty="100000000000000000")

    def tearDown(self) -> None:
        self.stub.stop()

    def _client(self):
        from felix_ai.tools.api_client import ApiClient
        return ApiClient(self.stub.base_url)

    def test_merges_into_existing_config(self) -> None:
        svc = DraftService(MemoryDraftStore(), GoApiExecutor(self._client()))
        draft = svc.propose(user="", action="update_bot_config",
                            params={"bot_id": "W", "buy_trigger_price": "45000"}, say="")
        out = svc.confirm(draft["id"])
        self.assertTrue(out["result"]["ok"])
        body = self.stub.bot_updates[-1]
        # 人读价被转成 1e18 整数串
        self.assertEqual(body["buy_trigger_price"], "45000000000000000000000")
        # 未提及的字段保留原值（GET 合并而非覆盖）
        self.assertEqual(body["buy_order_qty"], "100000000000000000")
        self.assertEqual(body["enabled"], False)

    def test_toggle_enabled(self) -> None:
        svc = DraftService(MemoryDraftStore(), GoApiExecutor(self._client()))
        draft = svc.propose(user="", action="update_bot_config",
                            params={"bot_id": "W", "enabled": "true"}, say="")
        out = svc.confirm(draft["id"])
        self.assertTrue(out["result"]["ok"])
        self.assertEqual(self.stub.bot_updates[-1]["enabled"], True)

    def test_bad_bot_id_rejected(self) -> None:
        ex = GoApiExecutor(self._client())
        with self.assertRaises(ExecutorError):
            ex.execute("update_bot_config", {"bot_id": "Q", "enabled": "true"})

    def test_start_bot_calls_process_endpoint(self) -> None:
        ex = GoApiExecutor(self._client())
        out = ex.execute("start_bot", {"bot_id": "W"})
        self.assertTrue(out["executed"])
        self.assertIn(("start", "W"), self.stub.bot_calls)

    def test_stop_bot_calls_process_endpoint(self) -> None:
        ex = GoApiExecutor(self._client())
        ex.execute("stop_bot", {"bot_id": "Z"})
        self.assertIn(("stop", "Z"), self.stub.bot_calls)


class BotDraftWsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.stub = StubApi().start()
        cls.stub.handler.bots.clear()
        cls.stub.set_bot("W", enabled=False)
        cls.cfg = Config(host="127.0.0.1", port=0, api_base=cls.stub.base_url,
                         llm_provider="mock", llm_streaming=True, ai_write_mode="live")
        cls.httpd = make_server(cls.cfg, provider=MockProvider())
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.port = cls.httpd.server_address[1]

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)
        cls.stub.stop()

    def _collect(self, sock, limit=30):
        frames = []
        for _ in range(limit):
            msg = ws_client.recv_json(sock)
            frames.append(msg)
            if msg.get("type") in TERMINAL:
                break
        return frames

    def test_chat_creates_draft_then_confirm_applies(self) -> None:
        sock = ws_client.connect("127.0.0.1", self.port)
        try:
            ws_client.send_text(sock, json.dumps(
                {"type": "chat", "text": "把 W bot 买入触发价设成 45000", "stream": True}))
            frames = self._collect(sock)
            drafts = [f for f in frames if f.get("type") == "draft"]
            self.assertTrue(drafts, frames)
            draft = drafts[0]["draft"]
            self.assertEqual(draft["action"], "update_bot_config")
            self.assertEqual(draft["status"], "pending_confirm")

            ws_client.send_text(sock, json.dumps({"type": "confirm", "draft_id": draft["id"]}))
            frames2 = self._collect(sock)
            executed = [f for f in frames2 if f.get("type") == "executed"]
            self.assertTrue(executed, frames2)
            self.assertTrue(executed[0]["result"]["ok"])
        finally:
            ws_client.close(sock)
        self.assertTrue(self.stub.bot_updates)
        self.assertEqual(self.stub.bot_updates[-1]["buy_trigger_price"], "45000000000000000000000")

    def test_draft_canceled_does_not_touch_api(self) -> None:
        before = len(self.stub.bot_updates)
        sock = ws_client.connect("127.0.0.1", self.port)
        try:
            ws_client.send_text(sock, json.dumps(
                {"type": "chat", "text": "开启 W bot", "stream": True}))
            frames = self._collect(sock)
            draft = [f for f in frames if f.get("type") == "draft"][0]["draft"]
            ws_client.send_text(sock, json.dumps({"type": "cancel", "draft_id": draft["id"]}))
            self._collect(sock)
        finally:
            ws_client.close(sock)
        self.assertEqual(len(self.stub.bot_updates), before)


if __name__ == "__main__":
    unittest.main()
