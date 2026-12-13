from __future__ import annotations

import threading
import unittest
from urllib.request import urlopen
import json

from felix_ai.config import Config
from felix_ai.server import make_server
from tests import ws_client
from tests.stub_api import StubApi


def _test_config(port: int = 0) -> Config:
    return Config(
        host="127.0.0.1",
        port=port,
        api_base="http://127.0.0.1:8081",
        psql_bin="psql",
        dsn="",
        require_db=False,
        llm_provider="mock",
    )


def _get_json(url: str) -> dict:
    with urlopen(url, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


class ServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.cfg = _test_config()
        cls.httpd = make_server(cls.cfg)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)

    def base(self) -> str:
        return "http://127.0.0.1:%d" % self.port

    def test_healthz(self) -> None:
        body = _get_json(self.base() + "/healthz")
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["service"], "felix-perp-ai")
        self.assertEqual(body["provider"], "mock")

    def test_tools_contract(self) -> None:
        body = _get_json(self.base() + "/api/ai/tools")
        self.assertIn("read_tools", body)
        self.assertIn("write_tools", body)
        self.assertIn("intent_schema", body)
        self.assertIn("get_price", body["read_tools"])

    def test_intent_endpoint_chat(self) -> None:
        body = _get_json(self.base() + "/api/ai/intent?text=hello")
        self.assertIsNone(body["intent"])

    def test_ws_chat_echo(self) -> None:
        sock = ws_client.connect("127.0.0.1", self.port)
        try:
            ws_client.send_text(sock, "hello")
            msg = ws_client.recv_json(sock)
            self.assertEqual(msg["type"], "message")
            self.assertIn("规则模式", msg["text"])
        finally:
            ws_client.close(sock)


class ToolServerTest(unittest.TestCase):
    """WS 对话触发只读工具（数据源为本地桩 API）。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.stub = StubApi().start()
        cls.cfg = Config(
            host="127.0.0.1",
            port=0,
            api_base=cls.stub.base_url,
            psql_bin="psql",
            dsn="",
            require_db=False,
            llm_provider="mock",
        )
        cls.httpd = make_server(cls.cfg)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)
        cls.stub.stop()

    def test_ws_price_tool(self) -> None:
        sock = ws_client.connect("127.0.0.1", self.port)
        try:
            ws_client.send_text(sock, "查价")
            msg = ws_client.recv_json(sock)
            self.assertEqual(msg["type"], "result")
            self.assertEqual(msg["action"], "get_price")
            self.assertEqual(msg["result"]["mark_price"], "44975.64539076")
            self.assertIn("标记价", msg["say"])
        finally:
            ws_client.close(sock)

    def test_ws_liquidation_tool(self) -> None:
        sock = ws_client.connect("127.0.0.1", self.port)
        try:
            user = "0x2222222222222222222222222222222222222222"
            ws_client.send_text(sock, "查强平 " + user)
            msg = ws_client.recv_json(sock)
            self.assertEqual(msg["type"], "result")
            self.assertEqual(msg["action"], "get_liquidation_price")
            self.assertEqual(msg["result"]["positions"][0]["liquidation_price"], 52000.0)
        finally:
            ws_client.close(sock)


class DraftFlowTest(unittest.TestCase):
    """WS 写操作：草稿 -> 确认执行 -> 不可重复确认；以及取消流程。"""

    LONG = "0x1111111111111111111111111111111111111111"

    @classmethod
    def setUpClass(cls) -> None:
        cls.cfg = _test_config()
        cls.httpd = make_server(cls.cfg)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)

    def _talk(self, payload) -> dict:
        sock = ws_client.connect("127.0.0.1", self.port)
        try:
            if isinstance(payload, str):
                ws_client.send_text(sock, payload)
            else:
                ws_client.send_text(sock, json.dumps(payload))
            return ws_client.recv_json(sock)
        finally:
            ws_client.close(sock)

    def test_place_confirm_execute(self) -> None:
        msg = self._talk("下单 buy ETH 0.5 3200 " + self.LONG)
        self.assertEqual(msg["type"], "draft")
        self.assertEqual(msg["draft"]["status"], "pending_confirm")
        draft_id = msg["draft"]["id"]

        out = self._talk({"type": "confirm", "draft_id": draft_id})
        self.assertEqual(out["type"], "executed")
        self.assertEqual(out["draft"]["status"], "done")
        self.assertTrue(out["result"]["ok"])
        self.assertFalse(out["result"]["executed"])  # dry-run 执行器

        again = self._talk({"type": "confirm", "draft_id": draft_id})
        self.assertEqual(again["type"], "error")

    def test_cancel_flow(self) -> None:
        msg = self._talk("下单 sell ETH 0.2 3100 " + self.LONG)
        self.assertEqual(msg["type"], "draft")
        draft_id = msg["draft"]["id"]

        out = self._talk({"type": "cancel", "draft_id": draft_id})
        self.assertEqual(out["type"], "cancelled")
        self.assertEqual(out["draft"]["status"], "cancelled")

        after = self._talk({"type": "confirm", "draft_id": draft_id})
        self.assertEqual(after["type"], "error")

    def test_cancel_order_draft(self) -> None:
        msg = self._talk("撤单 ord_123 " + self.LONG)
        self.assertEqual(msg["type"], "draft")
        self.assertEqual(msg["draft"]["action"], "cancel_order")
        self.assertEqual(msg["draft"]["params"]["order_id"], "ord_123")


if __name__ == "__main__":
    unittest.main()
