"""测试用的 Go API 桩（纯标准库），返回与真实 API 一致的字段形状。"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PRICE = {
    "mark_price": "44975.64539076",
    "index_price": "45022.81000000",
    "index_source": "binance",
    "valid": True,
    "mark_price_1e18": "44975645390761200000000",
}

MARGIN = {
    "mark_price": "44975.64539076",
    "unit": "USDT_1e18",
    "positions": [
        {
            "user_addr": "0x1111111111111111111111111111111111111111",
            "side": "long",
            "qty": 0.5,
            "avg_price": 45000.0,
            "liquidation_price": 31000.0,
            "margin_ratio": 0.12,
            "can_liquidate": False,
        },
        {
            "user_addr": "0x2222222222222222222222222222222222222222",
            "side": "short",
            "qty": 0.2,
            "avg_price": 44000.0,
            "liquidation_price": 52000.0,
            "margin_ratio": 0.08,
            "can_liquidate": False,
        },
    ],
}

ACCOUNT = {
    "user": "0x1111111111111111111111111111111111111111",
    "unit": "USDT_1e18",
    "balance": "1000000000000000000000",
    "available": "900000000000000000000",
    "order_reserved": "0",
    "position_reserved": "100000000000000000000",
    "reserved": "100000000000000000000",
    "realized_pnl": "0",
}


def _make_handler():
    class Handler(BaseHTTPRequestHandler):
        server_version = "StubAPI/1.0"

        # 记录收到的下单请求，供测试断言（类属性，测试实例间共享）
        orders: list = []
        bots: dict = {}
        bot_updates: list = []
        bot_calls: list = []

        def log_message(self, fmt, *args):  # noqa: A003
            return

        def _json(self, body, status=200):
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path == "/api/price":
                return self._json(PRICE)
            if path == "/api/margin":
                return self._json(MARGIN)
            if path == "/api/account":
                return self._json(ACCOUNT)
            if path.startswith("/api/bots/"):
                bot_id = path.rsplit("/", 1)[-1].upper()
                bot = dict(Handler.bots.get(bot_id) or {"bot_id": bot_id})
                return self._json(bot)
            if path == "/api/bots":
                return self._json({"bots": [dict(v) for v in Handler.bots.values()]})
            return self._json({"error": "not found", "path": path}, 404)

        def do_PUT(self):  # noqa: N802
            path = self.path.split("?", 1)[0]
            if not path.startswith("/api/bots/"):
                return self._json({"error": "not found", "path": path}, 404)
            bot_id = path.rsplit("/", 1)[-1].upper()
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            try:
                body = json.loads(raw.decode("utf-8"))
            except ValueError:
                return self._json({"error": "invalid json"}, 400)
            body["bot_id"] = bot_id
            Handler.bots[bot_id] = body
            Handler.bot_updates.append(body)
            return self._json(body)

        def do_POST(self):  # noqa: N802
            path = self.path.split("?", 1)[0]
            parts = path.split("/")
            if len(parts) == 5 and parts[1] == "api" and parts[2] == "bots":
                bot_id = parts[3].upper()
                kind = parts[4]
                if kind in ("start", "stop"):
                    Handler.bot_calls.append((kind, bot_id))
                    return self._json({"bot_id": bot_id, "running": kind == "start", "mode": "run"})
            if path != "/api/orders":
                return self._json({"error": "not found", "path": path}, 404)
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            try:
                body = json.loads(raw.decode("utf-8"))
            except ValueError:
                return self._json({"error": "invalid json"}, 400)
            Handler.orders.append({
                "body": body,
                "idempotency_key": self.headers.get("Idempotency-Key") or "",
            })
            return self._json({
                "status": "accepted",
                "client_order_id": body.get("client_order_id") or "",
                "order_id": "ord-1",
            }, 202)

    return Handler


class StubApi:
    def __init__(self) -> None:
        self.handler = _make_handler()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), self.handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return "http://127.0.0.1:%d" % self.port

    @property
    def orders(self) -> list:
        return self.handler.orders

    @property
    def bot_updates(self) -> list:
        return self.handler.bot_updates

    @property
    def bot_calls(self) -> list:
        return self.handler.bot_calls

    def set_bot(self, bot_id: str, **fields) -> None:
        base = {"bot_id": bot_id, "enabled": False,
                "buy_trigger_enabled": False, "buy_order_qty": "0",
                "sell_trigger_enabled": False, "sell_order_qty": "0"}
        base.update(fields)
        self.handler.bots[bot_id.upper()] = base

    def start(self) -> "StubApi":
        self.thread.start()
        return self

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
