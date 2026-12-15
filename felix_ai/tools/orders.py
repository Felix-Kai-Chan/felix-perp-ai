"""写路径：POST/DELETE /api/orders（E）。

AI **不签名**。签名只能来自钱包（前端 eth_signTypedData_v4），
本模块只负责把"已经签好的订单"送进 Go API，并把 Go 的 4xx 翻译成用户能懂的话。
"""

from __future__ import annotations

import json
from typing import Any, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen


class OrderError(RuntimeError):
    """下单/撤单失败（网络、HTTP 4xx/5xx、解析）。"""

    def __init__(self, message: str, status: Optional[int] = None, body: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.body = body


# Go 侧 http.Error 的状态码 → 用户可读
_STATUS_HINTS = {
    400: "订单参数或签名无效（可能用了错误的网络/合约地址）",
    401: "未登录或 token 已过期",
    403: "保证金不足",
    404: "订单不存在",
    409: "订单号冲突（重复提交）",
    503: "交易已暂停",
}


def _request(method: str, url: str, body: Optional[dict], token: str,
             timeout: float, idem_key: Optional[str] = None) -> Any:
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = "Bearer " + token
    if idem_key:
        # Go 侧若支持幂等头则用；不支持也无害（client_order_id 本身即幂等键）
        headers["Idempotency-Key"] = idem_key
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except HTTPError as e:
        text = e.read().decode("utf-8", "replace")[:400]
        hint = _STATUS_HINTS.get(e.code, "下单失败")
        raise OrderError("%s（HTTP %s: %s）" % (hint, e.code, text.strip()[:160]),
                         status=e.code, body=text) from e
    except URLError as e:
        raise OrderError("连不上 API：%s" % e.reason) from e
    except OSError as e:
        raise OrderError("网络错误：%s" % e) from e
    if not raw.strip():
        return {}
    try:
        return json.loads(raw)
    except ValueError as e:
        raise OrderError("API 返回了非 JSON 内容") from e


def place_order(base_url: str, order: dict, token: str, timeout: float = 20.0,
                idem_key: Optional[str] = None) -> dict:
    return _request("POST", base_url.rstrip("/") + "/api/orders", order, token, timeout, idem_key)


def cancel_order(base_url: str, *, order_id: str, maker: str, sig: str, nonce: str,
                 expiry: str, token: str, timeout: float = 20.0) -> dict:
    q = "id=%s&maker=%s&sig=%s&nonce=%s&expiry=%s" % (
        quote(order_id), quote(maker), quote(sig), quote(nonce), quote(expiry))
    return _request("DELETE", base_url.rstrip("/") + "/api/orders?" + q, None, token, timeout)
