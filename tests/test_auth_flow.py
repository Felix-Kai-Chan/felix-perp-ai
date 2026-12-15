"""D3 端到端：未登录 → 拒连；已登录 → 地址以 token 为准。

这些用例不碰真 Go：用一个"会验 token 的假 API"，它的行为与 pkg/api/auth.go
的 resolveUser 保持一致（Bearer 缺失 → 401；user 与 token 地址不一致 → 403）。
"""

from __future__ import annotations

import base64
import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from felix_ai.config import Config
from felix_ai.server import make_server
from tests import ws_client

SESSION_ADDR = "0x1111111111111111111111111111111111111111"
ATTACKER_ADDR = "0x2222222222222222222222222222222222222222"


def token_for(address: str, ttl: int = 600) -> str:
    payload = {"sub": address, "exp": int(time.time()) + ttl}
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return body + ".fakesig"


class StubAuthApi:
    """极简 Go API 替身：/api/auth/status 强制登录，/api/account 校验 Bearer。"""

    def __init__(self, valid_tokens):
        self.valid_tokens = set(valid_tokens)
        self.seen_tokens = []
        api = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                return

            def _json(self, code, body):
                raw = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                parts = urlsplit(self.path)
                if parts.path == "/api/auth/status":
                    return self._json(200, {"required": True})
                token = (self.headers.get("Authorization") or "").replace("Bearer ", "").strip()
                api.seen_tokens.append(token)
                if parts.path == "/api/margin":
                    return self._json(200, {"mark_price": "44975.64539076", "positions": [],
                                            "user": SESSION_ADDR})
                if not token:
                    return self._json(401, {"error": "authentication required"})
                if token not in api.valid_tokens:
                    return self._json(401, {"error": "bad token"})
                user = parse_qs(parts.query).get("user", [""])[0]
                payload = json.loads(base64.urlsafe_b64decode(
                    token.split(".")[0] + "==").decode())
                if user and user.lower() != payload["sub"].lower():
                    return self._json(403, {"error": "user mismatch"})
                return self._json(200, {"user": payload["sub"]})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


class AuthFlowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.token = token_for(SESSION_ADDR)
        cls.stub = StubAuthApi({cls.token}).start()
        cls.cfg = Config(host="127.0.0.1", port=0, api_base=cls.stub.base_url,
                         llm_provider="mock", auth_mode="required")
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

    def _connect(self, token: str = ""):
        path = "/ws/chat" if not token else "/ws/chat?token=" + token
        return ws_client.connect("127.0.0.1", self.port, path)

    def test_connection_without_token_is_refused(self) -> None:
        sock = self._connect()
        try:
            msg = ws_client.recv_json(sock)
        finally:
            ws_client.close(sock)
        self.assertEqual(msg["type"], "error")
        self.assertEqual(msg["code"], "auth_required")

    def test_bad_token_is_refused(self) -> None:
        sock = self._connect(token_for(ATTACKER_ADDR, ttl=600))
        try:
            msg = ws_client.recv_json(sock)
        finally:
            ws_client.close(sock)
        self.assertEqual(msg["type"], "error")
        self.assertEqual(msg["code"], "auth_failed")

    def test_good_token_binds_address(self) -> None:
        sock = self._connect(self.token)
        try:
            authed = ws_client.recv_json(sock)
        finally:
            ws_client.close(sock)
        self.assertEqual(authed["type"], "authed")
        self.assertEqual(authed["address"].lower(), SESSION_ADDR)
        self.assertTrue(authed["verified"])

    def test_chat_uses_session_address_not_text(self) -> None:
        sock = self._connect(self.token)
        try:
            authed = ws_client.recv_json(sock)
            self.assertEqual(authed["type"], "authed")
            ws_client.send_text(sock, json.dumps(
                {"type": "chat", "text": "查强平 " + ATTACKER_ADDR, "stream": True}))
            frames = []
            while True:
                msg = ws_client.recv_json(sock)
                frames.append(msg)
                if msg["type"] in ("done", "error"):
                    break
        finally:
            ws_client.close(sock)

        done = frames[-1]
        self.assertEqual(done["type"], "done")
        # 关键断言：下发给 Go 的 user 只能是登录地址
        self.assertEqual(done["params"]["user"].lower(), SESSION_ADDR)
        self.assertIn("不一致", done["say"])

    def test_confirm_rejects_foreign_draft(self) -> None:
        sock = self._connect(self.token)
        try:
            ws_client.recv_json(sock)  # authed
            ws_client.send_text(sock, json.dumps({"type": "chat", "stream": True,
                                                 "text": "下单 buy ETH 0.5 3200 " + ATTACKER_ADDR}))
            draft = None
            while True:
                msg = ws_client.recv_json(sock)
                if msg["type"] == "draft":
                    draft = msg["draft"]
                    break
                if msg["type"] in ("done", "error"):
                    self.fail("expected a draft, got %s" % msg)
        finally:
            ws_client.close(sock)

        self.assertIsNotNone(draft)
        self.assertEqual(draft["user_addr"].lower(), SESSION_ADDR)

        # 另一个已登录会话（不同地址）试图确认这笔草稿
        other_token = token_for(ATTACKER_ADDR)
        self.stub.valid_tokens.add(other_token)
        sock2 = self._connect(other_token)
        try:
            ws_client.recv_json(sock2)  # authed
            ws_client.send_text(sock2, json.dumps({"type": "confirm", "draft_id": draft["id"]}))
            msg = ws_client.recv_json(sock2)
        finally:
            ws_client.close(sock2)
        self.assertEqual(msg["type"], "error")
        self.assertIn("不属于当前登录账户", msg["error"])


class AuthOffTest(unittest.TestCase):
    """开发环境（Go 不要求登录）：不强制 token，行为与之前一致。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.cfg = Config(host="127.0.0.1", port=0, api_base="http://127.0.0.1:9",
                         llm_provider="mock", auth_mode="off")
        cls.httpd = make_server(cls.cfg)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)

    def test_anonymous_chat_still_works(self) -> None:
        sock = ws_client.connect("127.0.0.1", self.port)
        try:
            ws_client.send_text(sock, "hello")
            msg = ws_client.recv_json(sock)
        finally:
            ws_client.close(sock)
        self.assertEqual(msg["type"], "message")


class HealthzAuthFieldTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.cfg = Config(host="127.0.0.1", port=0, api_base="http://127.0.0.1:9",
                         llm_provider="mock", auth_mode="off")
        cls.httpd = make_server(cls.cfg)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)

    def test_healthz_exposes_auth_mode(self) -> None:
        from urllib.request import urlopen

        with urlopen("http://127.0.0.1:%d/healthz" % self.port, timeout=5) as resp:
            body = json.loads(resp.read().decode())
        self.assertEqual(body["auth_mode"], "off")
        self.assertFalse(body["auth_required"])


if __name__ == "__main__":
    unittest.main()
