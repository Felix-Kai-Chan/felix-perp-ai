"""登录后「我的」类请求不需要再说地址：user 必须在校验前就被填好。

（回归用例：mock provider 解析 "查我的余额" 时不会带地址，
 若把 user 注入放到 validate_intent 之后，会先命中 missing required param。）
"""

from __future__ import annotations

import json
import threading
import unittest

from felix_ai.config import Config
from felix_ai.server import make_server
from tests import ws_client
from tests.test_auth_flow import SESSION_ADDR, StubAuthApi, token_for


class _SessionIntentProvider:
    """模拟真实 LLM：识别"查我的余额"，但**不**从话里抽地址。"""

    name = "fake"

    def parse_intent(self, text: str):
        if "余额" in text:
            return {"action": "get_account", "params": {}}
        if "持仓" in text:
            return {"action": "get_positions", "params": {}}
        return None

    def reply(self, text: str) -> str:
        return "ok"


class PrefillUserTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.token = token_for(SESSION_ADDR)
        cls.stub = StubAuthApi({cls.token}).start()
        cls.cfg = Config(host="127.0.0.1", port=0, api_base=cls.stub.base_url,
                         llm_provider="mock", auth_mode="required")
        cls.httpd = make_server(cls.cfg, provider=_SessionIntentProvider())
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)
        cls.stub.stop()

    def _ask(self, text: str) -> dict:
        sock = ws_client.connect("127.0.0.1", self.port, "/ws/chat?token=" + self.token)
        try:
            ws_client.recv_json(sock)  # authed
            ws_client.send_text(sock, text)
            return ws_client.recv_json(sock)
        finally:
            ws_client.close(sock)

    def test_account_without_address_uses_session(self) -> None:
        msg = self._ask("查一下我的余额")
        self.assertEqual(msg["type"], "result")
        self.assertEqual(msg["params"]["user"].lower(), SESSION_ADDR)

    def test_positions_without_address_is_scoped(self) -> None:
        msg = self._ask("看下我的持仓")
        self.assertEqual(msg["type"], "result")
        self.assertEqual(msg["params"]["user"].lower(), SESSION_ADDR)


if __name__ == "__main__":
    unittest.main()
