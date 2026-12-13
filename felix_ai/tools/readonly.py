"""只读工具：查价 / 查账户 / 查仓 / 查强平 / 查费率。

只调用现有 Go API：
- GET /api/price
- GET /api/account?user=
- GET /api/margin
资金费率当前无公开接口，返回 available=false（诚实占位，不编造数据）。
"""

from __future__ import annotations

import os
import re
import time
from typing import Any, Optional

from .api_client import ApiClient, ApiError

_ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


class ToolError(ValueError):
    """工具入参不合法或数据源不可用。"""


def validate_user(user: str) -> str:
    if not isinstance(user, str) or not _ADDR_RE.match(user):
        raise ToolError("invalid address: %r" % (user,))
    return user


def _market_symbol(data: dict) -> str:
    raw = str(data.get("base") or data.get("symbol") or "BTC-PERP").upper()
    return raw.split("-")[0] or "BTC"


def _want_index() -> bool:
    return os.environ.get("AI_PRICE_INDEX", "").strip().lower() in {"1", "true", "yes", "on"}


_MARK_CACHE: dict = {}
_MARK_TTL = 3.0


def _mark_snapshot(client: ApiClient) -> dict:
    """标记价走 /api/margin（约 0.2s）；不可用时退到 /api/price（约 5s）。"""
    now = time.time()
    key = id(client)
    cached = _MARK_CACHE.get(key)
    if cached and now - cached[0] < _MARK_TTL:
        return cached[1]
    try:
        margin = client.get_json("/api/margin")
        out = {
            "mark_price": margin.get("mark_price"),
            "symbol": margin.get("symbol") or "BTC-PERP",
            "valid": margin.get("mark_price") is not None,
        }
        _MARK_CACHE[key] = (now, out)
        return out
    except ApiError:
        data = client.get_json("/api/price")
        return {
            "mark_price": data.get("mark_price"),
            "symbol": data.get("symbol") or "BTC-PERP",
            "valid": bool(data.get("valid", True)),
        }


def _index_snapshot(client: ApiClient) -> dict:
    """指数价需 RPC（约 5s），默认不查；AI_PRICE_INDEX=1 时开启。"""
    if not _want_index():
        return {"index_price": None, "index_source": "Binance"}
    try:
        data = client.get_json("/api/price", timeout=6.0)
    except ApiError:
        return {"index_price": None, "index_source": "Binance"}
    return {
        "index_price": data.get("index_price"),
        "index_source": data.get("index_source") or "Binance",
    }


def _get_price(client: ApiClient, symbol: Optional[str] = None) -> dict:
    mark = _mark_snapshot(client)
    market = _market_symbol(mark)
    want = (symbol or market).upper().split("-")[0]
    if want and want != market:
        return {
            "symbol": want,
            "available": False,
            "reason": "当前仅上线 %s 永续，%s 暂未开放" % (market, want),
        }
    index = _index_snapshot(client)
    return {
        "symbol": market,
        "available": True,
        "mark_price": mark.get("mark_price"),
        "index_price": index.get("index_price"),
        "index_source": index.get("index_source") or "Binance",
        "valid": bool(mark.get("valid")),
    }


def _get_account(client: ApiClient, user: str) -> dict:
    user = validate_user(user)
    data = client.get_json("/api/account", {"user": user})
    return {
        "user": data.get("user", user),
        "unit": data.get("unit"),
        "balance": data.get("balance"),
        "available": data.get("available"),
        "order_reserved": data.get("order_reserved"),
        "position_reserved": data.get("position_reserved"),
        "reserved": data.get("reserved"),
        "realized_pnl": data.get("realized_pnl"),
    }


def _positions_raw(client: ApiClient) -> dict:
    data = client.get_json("/api/margin")
    return data


def _filter_positions(data: dict, user: Optional[str]) -> list:
    items = data.get("positions") or []
    if user is None:
        return list(items)
    u = user.lower()
    return [it for it in items if str(it.get("user_addr", "")).lower() == u]


def _get_positions(client: ApiClient, user: Optional[str]) -> dict:
    if user is not None:
        validate_user(user)
    data = _positions_raw(client)
    items = _filter_positions(data, user)
    return {
        "mark_price": data.get("mark_price"),
        "user": user,
        "count": len(items),
        "positions": items,
    }


def _get_liquidation_price(client: ApiClient, user: str) -> dict:
    user = validate_user(user)
    data = _positions_raw(client)
    items = _filter_positions(data, user)
    rows = [
        {
            "side": it.get("side"),
            "qty": it.get("qty"),
            "avg_price": it.get("avg_price"),
            "liquidation_price": it.get("liquidation_price"),
            "margin_ratio": it.get("margin_ratio"),
            "can_liquidate": it.get("can_liquidate"),
        }
        for it in items
    ]
    return {"user": user, "mark_price": data.get("mark_price"), "positions": rows}


def _get_funding_rate(base: Optional[str]) -> dict:
    return {
        "available": False,
        "base": base,
        "reason": "funding rate endpoint not wired yet; will read on-chain fundingStates in a later batch",
    }


# ---- 对外统一入口 ----

def get_price(client: ApiClient, symbol: Optional[str] = None) -> dict:
    try:
        return _get_price(client, symbol)
    except ApiError as e:
        raise ToolError(str(e)) from e


def get_account(client: ApiClient, user: str) -> dict:
    try:
        return _get_account(client, user)
    except ApiError as e:
        raise ToolError(str(e)) from e


def get_positions(client: ApiClient, user: Optional[str] = None) -> dict:
    try:
        return _get_positions(client, user)
    except ApiError as e:
        raise ToolError(str(e)) from e


def get_liquidation_price(client: ApiClient, user: str) -> dict:
    try:
        return _get_liquidation_price(client, user)
    except ApiError as e:
        raise ToolError(str(e)) from e


def get_funding_rate(base: Optional[str] = None) -> dict:
    return _get_funding_rate(base)
