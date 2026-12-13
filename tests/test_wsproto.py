from __future__ import annotations

import unittest

from felix_ai import wsproto


class AcceptKeyTest(unittest.TestCase):
    def test_rfc6455_vector(self) -> None:
        # RFC6455 §1.3 官方示例
        self.assertEqual(
            wsproto.accept_key("dGhlIHNhbXBsZSBub25jZQ=="),
            "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=",
        )


class FrameTest(unittest.TestCase):
    def test_build_and_parse_roundtrip(self) -> None:
        # server->client 帧未加掩码，直接解析
        import socket

        from felix_ai import wsproto as w

        a, b = socket.socketpair()
        try:
            w.send_text(a, "hello")
            op, payload = w.read_frame(b)
            self.assertEqual(op, w.OP_TEXT)
            self.assertEqual(payload, b"hello")
        finally:
            a.close()
            b.close()

    def test_masked_client_frame(self) -> None:
        import socket

        from felix_ai import wsproto as w

        a, b = socket.socketpair()
        try:
            w.send_client_text(a, "ping-payload")
            op, payload = w.read_frame(b)
            self.assertEqual(op, w.OP_TEXT)
            self.assertEqual(payload, b"ping-payload")
        finally:
            a.close()
            b.close()


if __name__ == "__main__":
    unittest.main()
