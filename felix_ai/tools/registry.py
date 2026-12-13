"""工具注册与分发：把合法意图映射到只读工具，并生成给用户看的摘要。"""

from __future__ import annotations

from typing import Any, Optional

from .. import contracts
from . import readonly
from .api_client import ApiClient
from .readonly import ToolError


def dispatch(action: str, params: dict, client: ApiClient) -> dict:
    if action in contracts.WRITE_TOOLS:
        raise ToolError("write action %s is gated behind the confirm flow (batch3)" % action)
    if action == "get_price":
        return readonly.get_price(client)
    if action == "get_account":
        return readonly.get_account(client, params["user"])
    if action == "get_positions":
        return readonly.get_positions(client, params.get("user"))
    if action == "get_liquidation_price":
        return readonly.get_liquidation_price(client, params["user"])
    if action == "get_funding_rate":
        return readonly.get_funding_rate(params.get("base"))
    raise ToolError("unknown action: %s" % action)


def summarize(action: str, result: dict[str, Any]) -> str:
    if action == "get_price":
        mark = result.get("mark_price")
        index = result.get("index_price")
        source = result.get("index_source") or "Binance"
        mark_s = mark if mark is not None else "暂无"
        index_s = index if index is not None else "暂无"
        return "标记价 %s，指数价 %s（来源 %s）" % (mark_s, index_s, source)
    if action == "get_account":
        return "余额 %s / 可用 %s（单位 %s）" % (
            result.get("balance"), result.get("available"), result.get("unit"))
    if action == "get_positions":
        return "%d 个持仓，标记价 %s" % (result.get("count", 0), result.get("mark_price"))
    if action == "get_liquidation_price":
        rows = result.get("positions") or []
        if not rows:
            return "该地址当前无持仓"
        parts = [
            "%s %s 强平 %s" % (r.get("side"), r.get("qty"), r.get("liquidation_price"))
            for r in rows
        ]
        return "；".join(parts)
    if action == "get_funding_rate":
        if result.get("available"):
            return "资金费率 %s" % result.get("rate")
        return "资金费率暂未接入（%s）" % result.get("reason")
    return ""
