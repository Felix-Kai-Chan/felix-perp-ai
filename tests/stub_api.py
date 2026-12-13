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
            return self._json({"error": "not found", "path": path}, 404)

    return Handler


class StubApi:
    def __init__(self) -> None:
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler())
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return "http://127.0.0.1:%d" % self.port

    def start(self) -> "StubApi":
        self.thread.start()
        return self

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
