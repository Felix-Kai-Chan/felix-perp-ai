"""Mock Provider：零依赖、确定性，用于离线测试与兜底演示。

支持：
- 只读意图：查价 / 查持仓 / 查强平 <地址> / 查余额 <地址> / 查费率
- 写意图（仅生成草稿，绝不直接执行）：
    下单 <buy|sell|买入|卖出> [<BASE>] <qty> <price> <地址>（数量/价格顺序可互换，按量级识别）
    撤单 <order_id> <地址>
真实 LLM（批次5）会替换这里的规则解析，但输出的意图结构保持一致。
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional

_ADDR_RE = re.compile(r"0x[0-9a-fA-F]{40}")
_BASE_RE = re.compile(r"^[A-Za-z]{2,6}$")
_NUM_RE = re.compile(r"^[0-9]+(\.[0-9]+)?$")

_PRICE_RE = re.compile(r"查价|价格|报价|现价|实时价|行情|币价|多少钱|多少|涨|跌|标记价|price|mark", re.I)
_FUNDING_RE = re.compile(r"费率|资金费|funding", re.I)
_LIQ_RE = re.compile(r"强平|liquidation|爆仓", re.I)
_ACCOUNT_RE = re.compile(r"账户|余额|balance|account|资金", re.I)
_POS_RE = re.compile(r"持仓|仓位|position", re.I)
# 指代/跟进语：复用上一轮意图（如"再买一半""再来一次""同样的"）
_FOLLOWUP_RE = re.compile(r"再(来|买|卖|下|次)|同样|一样|重复|again|same", re.I)
_HALF_RE = re.compile(r"一半|半数|half", re.I)
_NUM_IN_TEXT = re.compile(r"\d+(?:\.\d+)?")
_HEALTH_RE = re.compile(
    r"体检|总览|汇总|整体情况|账户状况|账户情况|仓位情况|持仓情况|"
    r"我的仓位|我的持仓|全部仓位|所有仓位|隔强平|距强平|盈亏和强平|盈亏.*强平|强平.*盈亏",
    re.I)
_BOT_RE = re.compile(r"\b[W-Z]\b|[W-Z]\s*号")
_BOT_FIELDS_RE = re.compile(
    r"(买入触发价|卖出触发价|买入方向|卖出方向|买入订单类型|卖出订单类型|"
    r"买入限价|卖出限价|买入数量|卖出数量|最小订单数量|最大订单数量|"
    r"最小订单价格|最大订单价格|开关|启用|禁用|开启|关闭|启动)", re.I)
_DIRECTION_MAP = {"高于等于": "ABOVE_OR_EQUAL", "低于等于": "BELOW_OR_EQUAL",
                  "above_or_equal": "ABOVE_OR_EQUAL", "below_or_equal": "BELOW_OR_EQUAL"}
_ORDER_TYPE_MAP = {"限价": "LIMIT", "市价": "MARKET", "limit": "LIMIT", "market": "MARKET"}

_SYMBOLS = ("BTC", "ETH", "SOL", "BNB", "DOGE")

_SIDE_MAP = {
    "buy": "buy", "买入": "buy", "做多": "buy", "long": "buy",
    "sell": "sell", "卖出": "sell", "做空": "sell", "short": "sell",
}


class MockProvider:
    name = "mock"

    def _addr(self, text: str) -> Optional[str]:
        m = _ADDR_RE.search(text)
        return m.group(0) if m else None

    def _tokens_after(self, body: str, keywords) -> Optional[list]:
        for kw in keywords:
            idx = body.find(kw)
            if idx >= 0:
                return body[idx + len(kw):].replace(",", " ").split()
        return None

    @staticmethod
    def _pick_price_qty(nums: List[str]) -> Optional[tuple]:
        """按量级把数字区分成 (qty, price)：>1000 通常是价格，<=1000 通常是数量。

        「下单 buy 45000 0.4 BTC」与「下单 buy BTC 0.4 45000」都应解析成
        qty=0.4 / price=45000。两个数字落在同一量级时无法判断，返回 None，
        由调用方按各自的书写顺序兜底（_parse_place 默认 qty 在前）。
        """
        if len(nums) < 2:
            return None
        price_candidates = [m for m in nums if float(m) > 1000]
        qty_candidates = [m for m in nums if 0 < float(m) <= 1000]
        if price_candidates and qty_candidates:
            return qty_candidates[0], price_candidates[0]
        return None

    def _parse_place(self, body: str) -> Optional[dict]:
        toks = self._tokens_after(body, ["下单", "place order", "place"])
        if toks is None:
            return None
        addr = self._addr(body)
        side = None
        base = None
        nums = []
        for tok in toks:
            low = tok.lower()
            if side is None and low in _SIDE_MAP:
                side = _SIDE_MAP[low]
                continue
            if _NUM_RE.match(tok):
                nums.append(tok)
                continue
            if base is None and _BASE_RE.match(tok):
                base = tok.upper()
                continue
        if side is None or base is None or len(nums) < 2:
            return None
        # 不假设用户先写数量再写价格：按量级区分（与 _parse_place_natural 一致），
        # 同量级时才按文档约定的「数量在前、价格在后」兜底。
        picked = self._pick_price_qty(nums)
        qty, price = picked if picked else (nums[0], nums[1])
        params = {"base": base, "side": side, "qty": qty, "price": price}
        if addr:
            params["user"] = addr
        return {"action": "place_order", "params": params}

    def _parse_cancel(self, body: str) -> Optional[dict]:
        toks = self._tokens_after(body, ["撤单", "cancel"])
        if toks is None:
            return None
        addr = self._addr(body)
        toks = [t for t in toks if not (addr and t == addr) and t.lower() not in ("order", "订单")]
        if not toks:
            return None
        # 真实订单号（ord-*/长哈希/纯数字）直接用；否则把“BTC 0.5 3200”这类描述整段保留，
        # 交给服务端按资产/价格/数量匹配开放订单。
        real_ids = [t for t in toks if re.match(r"^(ord[-_][A-Za-z0-9]+|[0-9a-fA-F]{8,}|[0-9]{6,})$", t)]
        if real_ids:
            order_id = real_ids[0]
        else:
            order_id = " ".join(toks)
        # 地址可选：登录用户由服务端用会话地址补全，未登录时会得到友好的登录提示。
        params = {"order_id": order_id}
        if addr:
            params["user"] = addr
        return {
            "action": "cancel_order",
            "params": params,
        }

    @staticmethod
    def _half_qty(qty: Optional[str]) -> str:
        """把数量缩减为一半（如 0.5 → 0.25）。"""
        if not qty:
            return qty
        try:
            d = Decimal(str(qty)) / 2
            s = format(d.normalize(), "f")
        except (InvalidOperation, ValueError, TypeError):
            return qty
        return s

    def _resolve_followup(self, body: str, history: List[dict]) -> Optional[dict]:
        """按上一轮意图复用："再买一半""再卖""同样再来一次"。"""
        last_intent = None
        for it in reversed(history or []):
            got = it.get("intent")
            if isinstance(got, dict) and got.get("action"):
                last_intent = got
                break
        if not last_intent:
            return None
        action = last_intent["action"]
        params = dict(last_intent.get("params") or {})
        if action == "place_order":
            # 方向优先以本次文本为准，否则复用上一轮
            if "卖" in body:
                params["side"] = "sell"
            elif "买" in body:
                params["side"] = "buy"
            if _HALF_RE.search(body):
                params["qty"] = self._half_qty(params.get("qty"))
            return {"action": "place_order", "params": params}
        if action in ("get_price", "get_account", "get_positions", "get_liquidation_price"):
            return dict(last_intent)
        return None

    def _num_after(self, kw: str, body: str) -> Optional[str]:
        """关键字后紧跟的第一个数字（如"买入触发价设成 45000"取 45000）。"""
        idx = body.find(kw)
        if idx < 0:
            return None
        m = _NUM_IN_TEXT.search(body[idx + len(kw):])
        return m.group(0) if m else None

    def _parse_bot_config(self, body: str) -> Optional[dict]:
        """解析 Bot 配置意图："把 W 号 bot 的买入触发价设成 45000" / "开启 X bot"。"""
        low = body.lower()
        if "bot" not in low:
            return None
        upper = body.upper()
        bot_id = None
        for ch in ("W", "X", "Y", "Z"):
            if ch in upper:
                bot_id = ch
                break
        if bot_id not in ("W", "X", "Y", "Z"):
            return None
        params: Dict[str, Any] = {"bot_id": bot_id}

        # 总开关
        if re.search(r"关闭|禁用|停用|关掉", body):
            params["enabled"] = "false"
        elif re.search(r"开启|启动|启用|打开", body):
            params["enabled"] = "true"

        side_prefix = ""
        if re.search(r"买入|buy", body, re.I):
            side_prefix = "buy_"
        elif re.search(r"卖出|sell", body, re.I):
            side_prefix = "sell_"

        # 触发价（开启触发时，默认把限价等同于触发价，方向/类型给合理缺省）
        if re.search(r"触发价", body) and side_prefix:
            num = self._num_after("触发价", body)
            if num:
                params[side_prefix + "trigger_price"] = num
                params[side_prefix + "trigger_enabled"] = "true"
                params.setdefault(side_prefix + "trigger_direction", "BELOW_OR_EQUAL" if side_prefix == "buy_" else "ABOVE_OR_EQUAL")
                params.setdefault(side_prefix + "trigger_order_type", "MARKET")
                params.setdefault(side_prefix + "limit_price", num)

        # 方向
        if re.search(r"方向", body) and side_prefix:
            for zh, val in _DIRECTION_MAP.items():
                if zh.lower() in low:
                    params[side_prefix + "trigger_direction"] = val
                    break

        # 订单类型
        if re.search(r"订单类型|类型", body) and side_prefix:
            for zh, val in _ORDER_TYPE_MAP.items():
                if zh in low:
                    params[side_prefix + "trigger_order_type"] = val
                    break

        # 限价
        if re.search(r"限价", body) and side_prefix:
            num = self._num_after("限价", body)
            if num:
                params[side_prefix + "limit_price"] = num

        # 下单数量（"数量" 关键字后的数字；避免把触发价的数字错当成数量）
        if re.search(r"数量", body) and side_prefix:
            num = self._num_after("数量", body)
            if num:
                params[side_prefix + "order_qty"] = num

        # 阈值区间（"最小订单数量" 等关键字后的数字）
        for zh, key in (("最小订单数量", "min_order_qty"), ("最大订单数量", "max_order_qty"),
                        ("最小订单价格", "min_order_price"), ("最大订单价格", "max_order_price")):
            if zh in body:
                num = self._num_after(zh, body)
                if num:
                    params[key] = num

        # 只有 bot_id 或只有开关之外的字段才认为意图成立
        if len(params) <= 1:
            return None
        return {"action": "update_bot_config", "params": params}

    def _parse_bot_process(self, body: str) -> Optional[dict]:
        """解析 Bot 进程启停："启动 W bot" / "停止 W bot"。

        与 `_parse_bot_config` 区分：开启/关闭/启用/禁用 是**改配置开关**，
        启动/停止 是**真正拉起/结束 Bot 进程**。
        """
        low = body.lower()
        if "bot" not in low:
            return None
        # 带阈值/触发价等配置词时，交给 _parse_bot_config 处理
        if re.search(r"触发价|数量|阈值|限价|订单类型|方向|开关", body):
            return None
        upper = body.upper()
        bot_id = None
        for ch in ("W", "X", "Y", "Z"):
            if ch in upper:
                bot_id = ch
                break
        if bot_id not in ("W", "X", "Y", "Z"):
            return None
        if re.search(r"停止|停掉|关停|\bstop\b", body, re.I):
            return {"action": "stop_bot", "params": {"bot_id": bot_id}}
        if re.search(r"启动|运行|拉起|\bstart\b", body, re.I):
            return {"action": "start_bot", "params": {"bot_id": bot_id}}
        return None

    def _parse_place_natural(self, body: str) -> Optional[dict]:
        """宽松的下单意图解析：支持"帮我在46000买入1BTC"、"在46000买入1 BTC"等中文语序。

        不强制"下单"/"place"开头，也不要求数字与币种分开写（"1BTC" 可识别）。
        价格/数量按大小启发式区分：>1000 通常为价格，<=1000 通常为数量。
        """
        side = None
        for kw, s in _SIDE_MAP.items():
            if kw.lower() in body.lower():
                side = s
                break
        if side is None:
            return None
        base = None
        upper = body.upper()
        for sym in _SYMBOLS:
            if sym in upper:
                base = sym
                break
        if base is None:
            return None
        num_strs = _NUM_IN_TEXT.findall(body)
        if len(num_strs) < 2:
            return None
        # 启发式区分价格与数量：>1000 通常为价格，<=1000 通常为数量。
        # 保留原始字符串，避免 1 变成 1.0 这种浮点噪声。
        picked = self._pick_price_qty(num_strs)
        if picked:
            qty, price = picked
        else:
            # 兜底：按出现顺序，前一个为价格，后一个为数量
            price = num_strs[0]
            qty = num_strs[1]
        addr = self._addr(body)
        params: Dict[str, Any] = {"base": base, "side": side, "qty": qty, "price": price}
        if addr:
            params["user"] = addr
        return {"action": "place_order", "params": params}

    def parse_intent(self, text: str,
                     history: Optional[List[dict]] = None) -> Optional[dict]:
        body = text or ""

        # Bot 进程启停优先（"启动/停止 W bot"）；"开启/关闭 X bot" 仍走配置开关
        bot_proc = self._parse_bot_process(body)
        if bot_proc:
            return bot_proc
        # Bot 配置意图优先于其他（避免"开启 X bot"被当成查询）
        bot_intent = self._parse_bot_config(body)
        if bot_intent:
            return bot_intent

        # 写意图优先（必须生成草稿，不直接执行）
        if "下单" in body or re.search(r"\bplace\b", body, re.I):
            return self._parse_place(body)
        # 自然语言下单（不强制"下单"/"place"开头，如"帮我在46000买入1BTC"）
        natural_place = self._parse_place_natural(body)
        if natural_place:
            return natural_place
        if "撤单" in body or re.search(r"\bcancel\b", body, re.I):
            return self._parse_cancel(body)

        addr = self._addr(body)
        if _FUNDING_RE.search(body):
            return {"action": "get_funding_rate", "params": {}}
        if _HEALTH_RE.search(body):
            return {"action": "health_check", "params": {"user": addr} if addr else {}}
        if _LIQ_RE.search(body):
            return {"action": "get_liquidation_price", "params": {"user": addr} if addr else {}}
        if _ACCOUNT_RE.search(body):
            return {"action": "get_account", "params": {"user": addr} if addr else {}}
        if _POS_RE.search(body):
            params = {"user": addr} if addr else {}
            return {"action": "get_positions", "params": params}
        if _PRICE_RE.search(body):
            params: dict = {}
            upper = body.upper()
            for sym in _SYMBOLS:
                if sym in upper:
                    params["symbol"] = sym
                    break
            return {"action": "get_price", "params": params}

        # 跟进语：复用上一轮意图
        resolved = self._resolve_followup(body, history)
        if resolved:
            return resolved

        return None

    def reply(self, text: str) -> str:
        body = (text or "").strip()
        if not body:
            return ("（mock 规则模式）你好，我可以查行情、持仓、强平、余额。例如：BTC 实时价格、"
                    "查强平 0x...、下单 buy BTC 0.01 47000 0x...。")
        if _ACCOUNT_RE.search(body) or _LIQ_RE.search(body):
            return "（mock 规则模式）请给我 0x 开头的钱包地址，例如：查强平 0xabc...。"
        return ("（mock 规则模式）这句我还没理解。可以试试：BTC 实时价格 / 查持仓 / "
                "查强平 0x... / 下单 buy BTC 0.01 47000 0x...。")
