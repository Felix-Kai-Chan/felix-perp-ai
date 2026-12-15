"""极简 WebSocket(RFC6455) 服务端/客户端协议实现（纯标准库）。

只覆盖本项目需要的能力：握手、文本帧、ping/pong、close、分片累积。
不处理二进制帧扩展、压缩扩展（permessage-deflate）。
"""

from __future__ import annotations

import base64
import hashlib
import os
import socket
import threading
from typing import Optional, Tuple

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

OP_CONT = 0x0
OP_TEXT = 0x1
OP_BINARY = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA


def accept_key(sec_key: str) -> str:
    digest = hashlib.sha1((sec_key + GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def _recv_exact(sock: socket.socket, n: int) -> Optional[bytes]:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf


def server_handshake(sock: socket.socket, headers) -> bool:
    """完成服务端握手；headers 支持 dict 或 email.message.Message。"""
    key = headers.get("Sec-WebSocket-Key")
    upgrade = (headers.get("Upgrade") or "").lower()
    if not key or upgrade != "websocket":
        return False
    resp = (
        "HTTP/1.1 101 Switching Protocols\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        "Sec-WebSocket-Accept: %s\r\n\r\n" % accept_key(key)
    )
    sock.sendall(resp.encode("ascii"))
    return True


def client_handshake(sock: socket.socket, host: str, path: str) -> Tuple[bool, str]:
    """客户端握手；返回 (ok, 服务端返回的 accept 值)。"""
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    req = (
        "GET %s HTTP/1.1\r\n"
        "Host: %s\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        "Sec-WebSocket-Key: %s\r\n"
        "Sec-WebSocket-Version: 13\r\n\r\n" % (path, host, key)
    )
    sock.sendall(req.encode("ascii"))
    raw = b""
    while b"\r\n\r\n" not in raw:
        chunk = sock.recv(1)
        if not chunk:
            return False, ""
        raw += chunk
    text = raw.decode("latin-1")
    if "101" not in text.split("\r\n", 1)[0]:
        return False, ""
    got = ""
    for line in text.split("\r\n"):
        if line.lower().startswith("sec-websocket-accept:"):
            got = line.split(":", 1)[1].strip()
    return got == accept_key(key), got


def read_frame(sock: socket.socket) -> Tuple[Optional[int], bytes]:
    """读取一个完整消息（自动累积分片）。返回 (opcode, payload)；连接关闭返回 (None, b'')。"""
    opcode_acc: Optional[int] = None
    payload_acc = b""
    while True:
        hdr = _recv_exact(sock, 2)
        if hdr is None:
            return None, b""
        b0, b1 = hdr[0], hdr[1]
        fin = bool(b0 & 0x80)
        opcode = b0 & 0x0F
        masked = bool(b1 & 0x80)
        length = b1 & 0x7F
        if length == 126:
            ext = _recv_exact(sock, 2)
            if ext is None:
                return None, b""
            length = int.from_bytes(ext, "big")
        elif length == 127:
            ext = _recv_exact(sock, 8)
            if ext is None:
                return None, b""
            length = int.from_bytes(ext, "big")

        mask = _recv_exact(sock, 4) if masked else None
        payload = _recv_exact(sock, length) if length else b""
        if payload is None:
            return None, b""
        if mask:
            payload = bytes(payload[i] ^ mask[i % 4] for i in range(len(payload)))

        if opcode == OP_CONT:
            payload_acc += payload
            if fin:
                return opcode_acc, payload_acc
            continue
        if not fin:
            opcode_acc = opcode
            payload_acc = payload
            continue
        return opcode, payload


def _build_frame(opcode: int, payload: bytes, mask: Optional[bytes]) -> bytes:
    header = bytearray()
    header.append(0x80 | opcode)
    n = len(payload)
    mask_bit = 0x80 if mask else 0x00
    if n < 126:
        header.append(mask_bit | n)
    elif n < 65536:
        header.append(mask_bit | 126)
        header += n.to_bytes(2, "big")
    else:
        header.append(mask_bit | 127)
        header += n.to_bytes(8, "big")
    if mask:
        header += mask
        payload = bytes(payload[i] ^ mask[i % 4] for i in range(len(payload)))
    return bytes(header) + payload


def send_text(sock: socket.socket, text: str) -> None:
    sock.sendall(_build_frame(OP_TEXT, text.encode("utf-8"), None))


class SendLock:
    """把一个 socket 的所有写操作串行化。

    告警广播在后台线程、对话回复在连接线程，两者并发 `sendall` 会让帧交错，
    客户端表现就是"偶发无法解析"。所有写路径都必须经过同一把锁。
    """

    __slots__ = ("lock", "closed")

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.closed = False

    def call(self, fn) -> None:
        """在锁内执行一次写操作（ping/pong/close 等非常规帧）。"""
        with self.lock:
            if self.closed:
                return
            fn()

    def text(self, sock: socket.socket, text: str) -> None:
        self.call(lambda: send_text(sock, text))

    def close(self) -> None:
        with self.lock:
            self.closed = True


def send_client_text(sock: socket.socket, text: str) -> None:
    sock.sendall(_build_frame(OP_TEXT, text.encode("utf-8"), os.urandom(4)))


def send_pong(sock: socket.socket, payload: bytes = b"") -> None:
    sock.sendall(_build_frame(OP_PONG, payload, None))


def send_close(sock: socket.socket, code: int = 1000) -> None:
    sock.sendall(_build_frame(OP_CLOSE, code.to_bytes(2, "big"), None))
