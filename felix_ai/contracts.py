"""工具与意图的 JSON 契约（对外稳定接口）。

LLM 只允许输出这里已登记的动作，且参数必须通过必填/类型校验；
任何未登记动作在执行层直接拒绝（白名单）。
"""

from __future__ import annotations

from typing import Any

# 动作白名单：只读工具（批次2）+ 预留写动作（批次3，尚未实现执行）。
READ_TOOLS = {
    "get_price": {
        "description": "读取当前标记价/指数价及其有效性（symbol 可选，缺省当前唯一市场）",
        "params": {"symbol": {"type": "string", "required": False}},
    },
    "get_account": {
        "description": "读取指定钱包的账本资金桶（余额/可用/冻结/已实现盈亏）",
        "params": {"user": {"type": "string", "required": True}},
    },
    "get_positions": {
        "description": "读取持仓（可按钱包过滤），含名义价值/保证金/未实现盈亏",
        "params": {"user": {"type": "string", "required": False}},
    },
    "get_liquidation_price": {
        "description": "读取指定钱包各持仓的强平价与保证金率",
        "params": {"user": {"type": "string", "required": True}},
    },
    "get_funding_rate": {
        "description": "读取资金费率（当前数据源未接入时返回 available=false）",
        "params": {"base": {"type": "string", "required": False}},
    },
    "health_check": {
        "description": "账户体检：一次汇总余额/可用、全部持仓的浮动盈亏、强平价与距强平百分比",
        "params": {"user": {"type": "string", "required": True}},
    },
}

# 写动作仅登记契约，执行在批次3接入（必须经草稿确认闸门）。
WRITE_TOOLS = {
    "place_order": {
        "description": "提交下单草稿（未经用户确认不得上链/撮合）",
        "params": {
            "user": {"type": "string", "required": True},
            "base": {"type": "string", "required": True},
            "side": {"type": "string", "required": True, "enum": ["buy", "sell"]},
            "qty": {"type": "string", "required": True},
            "price": {"type": "string", "required": True},
            "tif": {"type": "string", "required": False, "enum": ["GTC", "IOC", "FOK"]},
        },
    },
    "cancel_order": {
        "description": "提交撤单草稿（未经用户确认不得执行）",
        "params": {
            "user": {"type": "string", "required": True},
            "order_id": {"type": "string", "required": True},
        },
    },
    "update_bot_config": {
        "description": "提交 Bot 运行配置草稿（开关/触发价/阈值，未经确认不得生效）",
        "params": {
            "bot_id": {"type": "string", "required": True, "enum": ["W", "X", "Y", "Z"]},
            "enabled": {"type": "string", "required": False, "enum": ["true", "false"]},
            "buy_trigger_enabled": {"type": "string", "required": False, "enum": ["true", "false"]},
            "buy_trigger_price": {"type": "string", "required": False},
            "buy_trigger_direction": {"type": "string", "required": False,
                                      "enum": ["BELOW_OR_EQUAL", "ABOVE_OR_EQUAL"]},
            "buy_trigger_order_type": {"type": "string", "required": False,
                                       "enum": ["MARKET", "LIMIT"]},
            "buy_limit_price": {"type": "string", "required": False},
            "buy_order_qty": {"type": "string", "required": False},
            "sell_trigger_enabled": {"type": "string", "required": False, "enum": ["true", "false"]},
            "sell_trigger_price": {"type": "string", "required": False},
            "sell_trigger_direction": {"type": "string", "required": False,
                                       "enum": ["BELOW_OR_EQUAL", "ABOVE_OR_EQUAL"]},
            "sell_trigger_order_type": {"type": "string", "required": False,
                                        "enum": ["MARKET", "LIMIT"]},
            "sell_limit_price": {"type": "string", "required": False},
            "sell_order_qty": {"type": "string", "required": False},
            "min_order_qty": {"type": "string", "required": False},
            "max_order_qty": {"type": "string", "required": False},
            "min_order_price": {"type": "string", "required": False},
            "max_order_price": {"type": "string", "required": False},
        },
    },
    "start_bot": {
        "description": "启动指定 Bot 进程（拉取 /api/bots 配置盯价并触发交易，未经确认不得启动）",
        "params": {
            "bot_id": {"type": "string", "required": True, "enum": ["W", "X", "Y", "Z"]},
        },
    },
    "stop_bot": {
        "description": "停止指定 Bot 进程（未经确认不得停止）",
        "params": {
            "bot_id": {"type": "string", "required": True, "enum": ["W", "X", "Y", "Z"]},
        },
    },
}

ALL_TOOLS = {**READ_TOOLS, **WRITE_TOOLS}

# 统一的意图结构：{"action": <白名单动作>, "params": {...}, "say": "给用户看的文字"}
INTENT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["action", "params"],
    "properties": {
        "action": {"type": "string", "enum": sorted(ALL_TOOLS.keys())},
        "params": {"type": "object"},
        "say": {"type": "string"},
        "confidence": {"type": "number"},
    },
    "additionalProperties": False,
}


class ContractError(ValueError):
    """意图/参数不符合契约。"""


def list_tools() -> dict[str, Any]:
    """对外暴露的工具契约（供前端/LLM function-calling 使用）。"""
    return {
        "read_tools": READ_TOOLS,
        "write_tools": WRITE_TOOLS,
        "intent_schema": INTENT_SCHEMA,
    }


def validate_intent(intent: dict[str, Any]) -> dict[str, Any]:
    """按白名单 + 必填/类型/枚举校验意图；返回规范化后的副本。"""
    if not isinstance(intent, dict):
        raise ContractError("intent must be an object")
    action = intent.get("action")
    if action not in ALL_TOOLS:
        raise ContractError("action not allowed: %r" % (action,))
    params = intent.get("params") or {}
    if not isinstance(params, dict):
        raise ContractError("params must be an object")

    spec = ALL_TOOLS[action]["params"]
    for key, rule in spec.items():
        if rule.get("required") and key not in params:
            raise ContractError("missing required param: %s" % key)
    for key, value in params.items():
        if key not in spec:
            raise ContractError("unknown param for %s: %s" % (action, key))
        if not isinstance(value, str):
            raise ContractError("param %s must be string" % key)
        enum = spec[key].get("enum")
        if enum and value not in enum:
            raise ContractError("param %s must be one of %s" % (key, enum))

    out = {"action": action, "params": dict(params)}
    if "say" in intent and intent["say"] is not None:
        out["say"] = str(intent["say"])
    if "confidence" in intent:
        out["confidence"] = float(intent["confidence"])
    return out
