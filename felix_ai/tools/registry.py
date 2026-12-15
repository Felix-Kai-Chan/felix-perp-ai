"""工具注册与分发：把合法意图映射到只读工具，并生成给用户看的摘要。"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from .. import contracts
from . import readonly
from .api_client import ApiClient
from .readonly import ToolError


def dispatch(action: str, params: dict, client: ApiClient) -> dict:
    if action in contracts.WRITE_TOOLS:
        raise ToolError("write action %s is gated behind the confirm flow" % action)
    if action == "get_price":
        return readonly.get_price(client, params.get("symbol"))
    if action == "get_account":
        return readonly.get_account(client, params["user"])
    if action == "get_positions":
        return readonly.get_positions(client, params.get("user"))
    if action == "get_liquidation_price":
        return readonly.get_liquidation_price(client, params["user"])
    if action == "get_funding_rate":
        return readonly.get_funding_rate(params.get("base"))
    if action == "health_check":
        return readonly.health_check(client, params["user"])
    raise ToolError("unknown action: %s" % action)


def _scale_from_unit(unit: Any) -> Decimal:
    """从 unit 字符串解析精度，如 USDT_1e18 -> 10^18。"""
    if not unit:
        return Decimal(1)
    text = str(unit)
    if "_1e" not in text:
        return Decimal(1)
    try:
        return Decimal(10) ** int(text.split("_1e", 1)[1])
    except (ValueError, IndexError):
        return Decimal(1)


def _money(value: Any, scale: Decimal = Decimal(1), digits: int = 2) -> str:
    if value is None:
        return "暂无"
    try:
        v = Decimal(str(value)) / scale
        return "{:,.{d}f}".format(v, d=digits)
    except (InvalidOperation, ValueError, TypeError):
        return str(value)


def summarize(action: str, result: dict[str, Any]) -> str:
    if action == "get_price":
        symbol = result.get("symbol") or "BTC"
        if not result.get("available", True):
            return str(result.get("reason") or "该市场暂未开放")
        mark = _money(result.get("mark_price"))
        index = result.get("index_price")
        source = result.get("index_source") or "Binance"
        if index is None:
            return "%s 标记价 %s USDT（指数源 %s，指数价暂未返回）" % (symbol, mark, source)
        return "%s 标记价 %s USDT，指数价 %s USDT（指数源 %s）" % (
            symbol, mark, _money(index), source)
    if action == "get_account":
        scale = _scale_from_unit(result.get("unit"))
        name = str(result.get("unit") or "USDT").split("_")[0] or "USDT"
        return "余额 %s %s / 可用 %s %s" % (
            _money(result.get("balance"), scale), name,
            _money(result.get("available"), scale), name)
    if action == "get_positions":
        return "%d 个持仓，标记价 %s USDT" % (
            result.get("count", 0), _money(result.get("mark_price")))
    if action == "get_liquidation_price":
        rows = result.get("positions") or []
        if not rows:
            return "该地址当前无持仓"
        parts = [
            "%s %s 强平 %s" % (r.get("side"), r.get("qty"), _money(r.get("liquidation_price")))
            for r in rows
        ]
        return "；".join(parts)
    if action == "get_funding_rate":
        if result.get("available"):
            return "资金费率 %s" % result.get("rate")
        return "资金费率暂未接入（%s）" % result.get("reason")
    if action == "health_check":
        scale = _scale_from_unit(result.get("unit"))
        name = str(result.get("unit") or "USDT").split("_")[0] or "USDT"
        if result.get("account_available_now") is False:
            parts = ["账户数据暂时不可用"]
        else:
            parts = ["余额 %s %s，可用 %s %s" % (
                _money(result.get("balance"), scale), name,
                _money(result.get("available"), scale), name)]
        if result.get("positions_available_now") is False:
            parts.append("持仓数据暂时不可用，请稍后重试")
            return "；".join(parts)
        count = result.get("position_count", 0)
        if count == 0:
            parts.append("当前无持仓")
        else:
            parts.append("%d 个持仓，浮动盈亏 %s %s" % (
                count, _money(result.get("total_unrealized_pnl"), Decimal(1)), name))
            for r in result.get("positions") or []:
                side = {"long": "多仓", "short": "空仓"}.get(str(r.get("side") or ""), str(r.get("side") or "未知"))
                seg = "%s %s，均价 %s" % (
                    side, r.get("qty"), _money(r.get("avg_price")))
                if r.get("liquidation_price") is not None:
                    seg += "，强平 %s" % _money(r.get("liquidation_price"))
                if r.get("distance_to_liq_pct") is not None:
                    seg += "（距强平 %s%%）" % _money(r.get("distance_to_liq_pct"))
                if r.get("can_liquidate"):
                    seg += " ⚠️ 可被强平"
                parts.append(seg)
        return "；".join(parts)
    return ""
