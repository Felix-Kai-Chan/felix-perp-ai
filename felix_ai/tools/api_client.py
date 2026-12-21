"""只读数据的 HTTP 客户端（纯标准库 urllib）。

数据源固定为现有 Go API，不直接访问交易所或链上，保持旁路低风险。
"""

from __future__ import annotations

import json
import os
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen


class ApiError(RuntimeError):
    """调用现有 Go API 失败（网络/HTTP/解析）。"""


class ApiClient:
    def __init__(self, base_url: str, timeout: float | None = None,
                 token: str | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        # Go 侧开启鉴权后必须带 Bearer；空 token 时保持原有匿名只读行为。
        self.token = (token if token is not None else os.environ.get("FELIX_API_TOKEN", "")).strip()
        try:
            self.timeout = float(os.environ.get("AI_API_TIMEOUT", "") or timeout or 12.0)
        except ValueError:
            self.timeout = 12.0

    def get_json(self, path: str, params: dict | None = None,
                 timeout: float | None = None,
                 token: str | None = None) -> Any:
        url = self.base_url + path
        if params:
            pairs = []
            for k, v in params.items():
                if v is None:
                    continue
                pairs.append("%s=%s" % (quote(str(k)), quote(str(v))))
            if pairs:
                url += ("&" if "?" in url else "?") + "&".join(pairs)
        headers = {"Accept": "application/json"}
        tokens = self.token if token is None else token.strip()
        if tokens:
            headers["Authorization"] = "Bearer " + tokens
        req = Request(url, headers=headers)
        try:
            with urlopen(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read().decode("utf-8")
        except HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:300]
            raise ApiError("HTTP %s for %s: %s" % (e.code, path, body)) from e
        except URLError as e:
            raise ApiError("cannot reach api %s: %s" % (url, e.reason)) from e
        except OSError as e:
            raise ApiError("network error for %s: %s" % (path, e)) from e
        try:
            return json.loads(raw)
        except ValueError as e:
            raise ApiError("bad json from %s: %s" % (path, e)) from e

    def post_json(self, path: str, body: dict | None = None,
                  timeout: float | None = None,
                  token: str | None = None,
                  extra_headers: dict | None = None) -> Any:
        return self._write_json("POST", path, body, timeout, token, extra_headers)

    def put_json(self, path: str, body: dict | None = None,
                 timeout: float | None = None,
                 token: str | None = None,
                 extra_headers: dict | None = None) -> Any:
        return self._write_json("PUT", path, body, timeout, token, extra_headers)

    def cancel_order(self, *, order_id: str, maker: str, sig: str, nonce: str,
                     expiry: str, timeout: float | None = None,
                     token: str | None = None, idem_key: str | None = None) -> Any:
        """DELETE /api/orders，撤单签名（sig/nonce/expiry）由前端钱包提供。"""
        params = [("id", order_id), ("maker", maker), ("sig", sig),
                  ("nonce", nonce), ("expiry", expiry)]
        query = "&".join("%s=%s" % (quote(str(k)), quote(str(v))) for k, v in params)
        url = self.base_url + "/api/orders?" + query
        headers = {"Accept": "application/json"}
        tok = self.token if token is None else token.strip()
        if tok:
            headers["Authorization"] = "Bearer " + tok
        req = Request(url, headers=headers, method="DELETE")
        try:
            with urlopen(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read().decode("utf-8")
        except HTTPError as e:
            bodyerr = e.read().decode("utf-8", "replace")[:300]
            raise ApiError("HTTP %s for %s: %s" % (e.code, "/api/orders", bodyerr)) from e
        except URLError as e:
            raise ApiError("cannot reach api %s: %s" % (url, e.reason)) from e
        except OSError as e:
            raise ApiError("network error for %s: %s" % ("/api/orders", e)) from e
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError as e:
            raise ApiError("bad json from %s: %s" % ("/api/orders", e)) from e

    def _write_json(self, method: str, path: str, body: dict | None,
                    timeout: float | None, token: str | None,
                    extra_headers: dict | None) -> Any:
        url = self.base_url + path
        data = json.dumps(body or {}).encode("utf-8")
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        tok = self.token if token is None else token.strip()
        if tok:
            headers["Authorization"] = "Bearer " + tok
        if extra_headers:
            headers.update(extra_headers)
        req = Request(url, data=data, headers=headers, method=method)
        try:
            with urlopen(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read().decode("utf-8")
        except HTTPError as e:
            bodyerr = e.read().decode("utf-8", "replace")[:300]
            raise ApiError("HTTP %s for %s: %s" % (e.code, path, bodyerr)) from e
        except URLError as e:
            raise ApiError("cannot reach api %s: %s" % (url, e.reason)) from e
        except OSError as e:
            raise ApiError("network error for %s: %s" % (path, e)) from e
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError as e:
            raise ApiError("bad json from %s: %s" % (path, e)) from e
