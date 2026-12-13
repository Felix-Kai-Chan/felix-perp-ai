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
    def __init__(self, base_url: str, timeout: float | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        try:
            self.timeout = float(os.environ.get("AI_API_TIMEOUT", "") or timeout or 12.0)
        except ValueError:
            self.timeout = 12.0

    def get_json(self, path: str, params: dict | None = None,
                 timeout: float | None = None) -> Any:
        url = self.base_url + path
        if params:
            pairs = []
            for k, v in params.items():
                if v is None:
                    continue
                pairs.append("%s=%s" % (quote(str(k)), quote(str(v))))
            if pairs:
                url += ("&" if "?" in url else "?") + "&".join(pairs)
        req = Request(url, headers={"Accept": "application/json"})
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
