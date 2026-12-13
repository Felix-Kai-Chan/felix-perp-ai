"""测试用极简 WebSocket 客户端（纯标准库）。"""

from __future__ import annotations

import json
import socket

from felix_ai import wsproto


def connect(host: str, port: int, path: str = "/ws/chat") -> socket.socket:
    sock = socket.create_connection((host, port), timeout=5)
    ok, _ = wsproto.client_handshake(sock, "%s:%d" % (host, port), path)
    if not ok:
        sock.close()
        raise RuntimeError("websocket handshake failed")
    return sock


def send_text(sock: socket.socket, text: str) -> None:
    wsproto.send_client_text(sock, text)


def recv_json(sock: socket.socket) -> dict:
    opcode, payload = wsproto.read_frame(sock)
    if opcode is None:
        raise RuntimeError("connection closed")
    return json.loads(payload.decode("utf-8"))


def close(sock: socket.socket) -> None:
    try:
        wsproto.send_close(sock)
    except OSError:
        pass
    sock.close()
