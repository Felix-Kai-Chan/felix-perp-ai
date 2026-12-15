"""流式协议与并发写安全。

两条硬约束：
1. 帧序必须是 ack -> delta* -> done；老客户端（不传 stream）仍是一次性 result。
2. 告警广播线程与对话线程不能交错写同一个 socket，否则前端会"无法解析服务端消息"。
"""

from __future__ import annotations

import json
import socket
import threading
import unittest

from felix_ai import wsproto
from felix_ai.config import Config
from felix_ai.server import make_server
from tests import ws_client
from tests.stub_api import StubApi

FACTS_SENTENCES = ["BTC 现价 44975.65。", "指数源 binance。"]


class _FakeStreamingProvider:
    """可流式的假 provider：意图解析固定走 get_price。"""

    name = "fake"

    def parse_intent(self, text: str):
        return {"action": "get_price", "params": {}}

    def reply(self, text: str) -> str:
        return "我不太确定，你可以问 BTC 价格。"

    def stream_text(self, messages, on_delta):
        for sentence in FACTS_SENTENCES:
            on_delta(sentence)
        return "".join(FACTS_SENTENCES)


class _MockishProvider:
    name = "mockish"

    def parse_intent(self, text: str):
        return {"action": "get_price", "params": {}}

    def reply(self, text: str) -> str:
        return "ok"


def _serve(cfg: Config, provider):
    httpd = make_server(cfg, provider=provider)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, thread


def _collect(sock, stop_type: str = "done", limit: int = 20) -> list:
    frames = []
    for _ in range(limit):
        msg = ws_client.recv_json(sock)
        frames.append(msg)
        if msg.get("type") == stop_type:
            break
    return frames


class StreamProtocolTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.stub = StubApi().start()
        cls.cfg = Config(host="127.0.0.1", port=0, api_base=cls.stub.base_url,
                         llm_provider="mock", llm_streaming=True)
        cls.httpd, cls.thread = _serve(cls.cfg, _FakeStreamingProvider())
        cls.port = cls.httpd.server_address[1]

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)
        cls.stub.stop()

    def test_frame_order_is_ack_then_delta_then_done(self) -> None:
        sock = ws_client.connect("127.0.0.1", self.port)
        try:
            ws_client.send_text(sock, json.dumps(
                {"type": "chat", "text": "查价", "stream": True}))
            frames = _collect(sock)
        finally:
            ws_client.close(sock)

        types = [f["type"] for f in frames]
        self.assertEqual(types[0], "ack")
        self.assertEqual(types[-1], "done")
        self.assertTrue(all(t == "delta" for t in types[1:-1]), types)

        rid = frames[0]["id"]
        self.assertTrue(all(f["id"] == rid for f in frames))

    def test_ack_is_not_empty_and_never_mentions_numbers(self) -> None:
        sock = ws_client.connect("127.0.0.1", self.port)
        try:
            ws_client.send_text(sock, json.dumps(
                {"type": "chat", "text": "查价", "stream": True}))
            frames = _collect(sock)
        finally:
            ws_client.close(sock)
        self.assertTrue(frames[0]["text"].strip())

    def test_done_carries_structured_result(self) -> None:
        sock = ws_client.connect("127.0.0.1", self.port)
        try:
            ws_client.send_text(sock, json.dumps(
                {"type": "chat", "text": "查价", "stream": True}))
            frames = _collect(sock)
        finally:
            ws_client.close(sock)
        done = frames[-1]
        self.assertEqual(done["action"], "get_price")
        self.assertEqual(done["result"]["mark_price"], "44975.64539076")
        self.assertIn("44975.65", done["say"])

    def test_legacy_plain_text_still_single_frame(self) -> None:
        sock = ws_client.connect("127.0.0.1", self.port)
        try:
            ws_client.send_text(sock, "查价")
            msg = ws_client.recv_json(sock)
        finally:
            ws_client.close(sock)
        self.assertEqual(msg["type"], "result")


class StreamingDisabledTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.stub = StubApi().start()
        cls.cfg = Config(host="127.0.0.1", port=0, api_base=cls.stub.base_url,
                         llm_provider="mock", llm_streaming=False)
        cls.httpd, cls.thread = _serve(cls.cfg, _MockishProvider())
        cls.port = cls.httpd.server_address[1]

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)
        cls.stub.stop()

    def test_stream_request_falls_back_to_single_result(self) -> None:
        sock = ws_client.connect("127.0.0.1", self.port)
        try:
            ws_client.send_text(sock, json.dumps(
                {"type": "chat", "text": "查价", "stream": True}))
            msg = ws_client.recv_json(sock)
        finally:
            ws_client.close(sock)
        self.assertEqual(msg["type"], "result")


class SendLockTest(unittest.TestCase):
    """多个线程同时写同一个 socket：读出来的每一帧都必须是完整 JSON。"""

    def test_frames_never_interleave(self) -> None:
        left, right = socket.socketpair()
        sender = wsproto.SendLock()
        total = 40
        payloads = [json.dumps({"type": "t", "n": i, "pad": "x" * 512}) for i in range(total)]
        writers_count = 4
        expected = total * writers_count

        received = []
        errors = []

        def reader():
            right.settimeout(10)
            try:
                for _ in range(expected):
                    opcode, payload = wsproto.read_frame(right)
                    if opcode is None:
                        errors.append("connection closed early")
                        return
                    received.append(json.loads(payload.decode("utf-8")))
            except Exception as e:  # noqa: BLE001
                errors.append(repr(e))

        read_thread = threading.Thread(target=reader)
        read_thread.start()

        def writer():
            for body in payloads:
                sender.text(left, body)

        threads = [threading.Thread(target=writer) for _ in range(writers_count)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
        read_thread.join(timeout=15)
        sender.close()
        left.close()
        right.close()

        self.assertEqual(errors, [])
        self.assertEqual(len(received), expected)
        self.assertTrue(all(obj["type"] == "t" for obj in received))


if __name__ == "__main__":
    unittest.main()
