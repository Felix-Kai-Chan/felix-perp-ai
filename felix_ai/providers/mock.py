"""Mock Provider：零依赖、确定性，用于离线测试与兜底演示。

支持：
- 只读意图：查价 / 查持仓 / 查强平 <地址> / 查余额 <地址> / 查费率
- 写意图（仅生成草稿，绝不直接执行）：
    下单 <buy|sell|买入|卖出> <BASE> <qty> <price> <地址>
    撤单 <order_id> <地址>
真实 LLM（批次5）会替换这里的规则解析，但输出的意图结构保持一致。
"""

from __future__ import annotations

import re
from typing import Optional

_ADDR_RE = re.compile(r"0x[0-9a-fA-F]{40}")
_BASE_RE = re.compile(r"^[A-Za-z]{2,6}$")
_NUM_RE = re.compile(r"^[0-9]+(\.[0-9]+)?$")

_PRICE_RE = re.compile(r"查价|价格|报价|现价|实时价|行情|币价|多少钱|多少|涨|跌|标记价|price|mark", re.I)
_FUNDING_RE = re.compile(r"费率|资金费|funding", re.I)
_LIQ_RE = re.compile(r"强平|liquidation|爆仓", re.I)
_ACCOUNT_RE = re.compile(r"账户|余额|balance|account", re.I)
_POS_RE = re.compile(r"持仓|仓位|position", re.I)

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

    def _parse_place(self, body: str) -> Optional[dict]:
        toks = self._tokens_after(body, ["下单", "place order", "place"])
        if toks is None:
            return None
        addr = self._addr(body)
        if not addr:
            return None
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
        return {
            "action": "place_order",
            "params": {
                "user": addr,
                "base": base,
                "side": side,
                "qty": nums[0],
                "price": nums[1],
            },
        }

    def _parse_cancel(self, body: str) -> Optional[dict]:
        toks = self._tokens_after(body, ["撤单", "cancel"])
        if toks is None:
            return None
        addr = self._addr(body)
        if not addr:
            return None
        order_id = None
        for tok in toks:
            if tok == addr or tok.lower() == "order":
                continue
            if re.match(r"^[A-Za-z0-9:_-]{3,}$", tok):
                order_id = tok
                break
        if not order_id:
            return None
        return {
            "action": "cancel_order",
            "params": {"user": addr, "order_id": order_id},
        }

    def parse_intent(self, text: str) -> Optional[dict]:
        body = text or ""

        # 写意图优先（必须生成草稿，不直接执行）
        if "下单" in body or re.search(r"\bplace\b", body, re.I):
            return self._parse_place(body)
        if "撤单" in body or re.search(r"\bcancel\b", body, re.I):
            return self._parse_cancel(body)

        addr = self._addr(body)
        if _FUNDING_RE.search(body):
            return {"action": "get_funding_rate", "params": {}}
        if _LIQ_RE.search(body):
            if not addr:
                return None
            return {"action": "get_liquidation_price", "params": {"user": addr}}
        if _ACCOUNT_RE.search(body):
            if not addr:
                return None
            return {"action": "get_account", "params": {"user": addr}}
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
