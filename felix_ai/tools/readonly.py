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
from decimal import Decimal, InvalidOperation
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


def _health_check(client: ApiClient, user: str) -> dict:
    """账户体检：余额 + 全部持仓的浮动盈亏与强平距离（一次聚合 3 个读工具的数据源）。

    两路数据分别容错：账户或行情任一路失败时，仍返回另一路信息并标记缺失项，
    避免一条链路抖动就让整个体检以 5xx 失败。side 兼容 LONG/SHORT 大写口径；
    unrealized_pnl 优先用行情返回的权威值（1e18 整数字符串）。
    """
    user = validate_user(user)
    acct: dict = {}
    acct_err: Optional[str] = None
    try:
        acct = _get_account(client, user)
    except ToolError as e:
        acct_err = str(e)
    pos: Optional[dict] = None
    pos_err: Optional[str] = None
    try:
        pos = _get_positions(client, user)
    except ToolError as e:
        pos_err = str(e)
    if acct_err and pos_err:
        raise ToolError(acct_err)

    mark = (pos or {}).get("mark_price")
    try:
        mark_f = float(mark) if mark is not None else None
    except (TypeError, ValueError):
        mark_f = None
    rows = []
    total_upnl = 0.0
    for it in (pos or {}).get("positions") or []:
        side = str(it.get("side") or "").lower()
        try:
            qty = float(it.get("qty") or 0)
            avg = float(it.get("avg_price") or 0)
            liq_raw = it.get("liquidation_price")
            liq = float(liq_raw) if liq_raw is not None else None
        except (TypeError, ValueError):
            continue
        upnl = None
        # 行情接口直接给出 unrealized_pnl（账本口径 1e18，整数字符串），优先采用。
        try:
            raw_upnl = it.get("unrealized_pnl")
            if raw_upnl is not None and str(raw_upnl) != "":
                upnl = float(Decimal(str(raw_upnl)) / Decimal(10**18))
        except (InvalidOperation, ValueError, TypeError):
            upnl = None
        if upnl is None and mark_f is not None and avg > 0 and side in ("long", "short"):
            upnl = (mark_f - avg) * qty if side == "long" else (avg - mark_f) * qty
        if upnl is not None:
            total_upnl += upnl
        dist = None
        if mark_f and liq is not None and mark_f > 0:
            dist = abs(mark_f - liq) / mark_f * 100.0
        rows.append({
            "side": side,
            "qty": qty,
            "avg_price": avg,
            "liquidation_price": liq,
            "unrealized_pnl": round(upnl, 2) if upnl is not None else None,
            "distance_to_liq_pct": round(dist, 2) if dist is not None else None,
            "can_liquidate": it.get("can_liquidate"),
        })
    return {
        "user": user,
        "unit": acct.get("unit"),
        "balance": acct.get("balance"),
        "available": acct.get("available"),
        "realized_pnl": acct.get("realized_pnl"),
        "mark_price": mark,
        "position_count": len(rows),
        "positions": rows,
        "total_unrealized_pnl": round(total_upnl, 2),
        "account_available_now": acct is not None and not acct_err,
        "positions_available_now": pos is not None,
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


def health_check(client: ApiClient, user: str) -> dict:
    try:
        return _health_check(client, user)
    except ApiError as e:
        raise ToolError(str(e)) from e
