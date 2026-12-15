"""执行器：把"用户已确认的草稿"变成真实下单。

安全边界：
- **AI 从不持有私钥、也从不签名**；`signed_order` 必须由前端钱包（eth_signTypedData_v4）
  产出，AI 只做一致性校验后转发给 Go API。
- 校验 `maker == 登录地址`，并校验签名订单的 side/symbol/数量/价格与草稿一致，
  防止"确认了一个草稿、实际提交另一笔订单"。
- 幂等：草稿的 idem_key 同时作为 `client_order_id` 与 `Idempotency-Key`，
  重复确认不会产生第二笔订单。
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from .tools import orders

LOG = logging.getLogger("felix_ai")


class OrderMismatch(RuntimeError):
    """签名订单与草稿不一致（或 maker 不是登录账户）。"""


def _num(v: Any) -> Optional[float]:
    try:
        return float(str(v))
    except (TypeError, ValueError):
        return None


def _norm_scale(x: float) -> float:
    """把 1e18 / 1e8 整数标度统一成人读小数（草稿侧本来就是人读值）。"""
    if abs(x) > 1_000_000_000_000_000:
        return x / 1e18
    if abs(x) > 1_000_000:
        return x / 1e8
    return x


def verify_signed_order(draft: Dict[str, Any], order: Dict[str, Any], address: Optional[str]) -> None:
    """确认签名订单确实就是"用户看见并点确认"的那一笔。"""
    if not isinstance(order, dict):
        raise OrderMismatch("缺少签名订单")
    for key in ("maker", "signature", "symbol", "price", "qty", "nonce", "expiry"):
        if not str(order.get(key) or "").strip():
            raise OrderMismatch("签名订单缺少字段：%s" % key)
    maker = str(order.get("maker") or "")
    if address and maker.lower() != address.lower():
        raise OrderMismatch("签名账户与当前登录账户不一致")

    params = draft.get("params") or {}
    want_user = str(params.get("user") or "")
    if want_user and maker.lower() != want_user.lower():
        raise OrderMismatch("签名账户与草稿账户不一致")

    want_long = str(params.get("side") or "").lower() == "buy"
    if order.get("is_long") is not None and bool(order.get("is_long")) != want_long:
        raise OrderMismatch("方向与草稿不一致")

    want_symbol = str(params.get("base") or "").upper()
    got_symbol = str(order.get("symbol") or "").upper()
    if want_symbol and got_symbol and want_symbol not in got_symbol:
        raise OrderMismatch("交易对与草稿不一致（草稿 %s，签名 %s）" % (want_symbol, got_symbol))

    for field, key in (("price", "price"), ("qty", "qty")):
        a, b = _num(params.get(field)), _num(order.get(key))
        if a is None or b is None:
            raise OrderMismatch("无法比较 %s" % field)
        # 两侧都可能有两种标度（1e8 / 1e18 / 人读），各自归一化后再比
        a, b = _norm_scale(a), _norm_scale(b)
        if abs(a - b) > max(1e-9, abs(a) * 1e-6):
            raise OrderMismatch("%s 与草稿不一致（草稿 %s，签名 %s）"
                                % (field, params.get(field), order.get(key)))


class GoApiExecutor:
    """把签名订单提交到 Go API 的执行器（live）。"""

    mode = "live"

    def __init__(self, base_url: str, token: str, timeout: float = 20.0) -> None:
        self.base_url = base_url
        self.token = token
        self.timeout = timeout

    def execute(self, action: str, params: Dict[str, Any],
                signed_order: Optional[Dict[str, Any]] = None,
                idem_key: Optional[str] = None) -> Dict[str, Any]:
        if action != "place_order":
            raise orders.OrderError("暂只支持 place_order 的真执行（%s 待接）" % action)
        if not signed_order:
            raise OrderMismatch("缺少签名订单")
        payload = dict(signed_order)
        if idem_key and not payload.get("client_order_id"):
            payload["client_order_id"] = idem_key
        LOG.info("submitting signed order %s to %s",
                 payload.get("client_order_id"), self.base_url)
        return orders.place_order(self.base_url, payload, token=self.token,
                                  timeout=self.timeout, idem_key=idem_key)


class LiveExecutorIfAllowed:
    """按模式二选一：dry_run 永远走模拟，只有显式 live 才碰真 API。"""

    def __init__(self, mode: str, base_url: str, token: str) -> None:
        self.mode = "live" if mode == "live" else "dry_run"
        self._live = GoApiExecutor(base_url, token) if self.mode == "live" else None

    def execute(self, action: str, params: Dict[str, Any],
                signed_order: Optional[Dict[str, Any]] = None,
                idem_key: Optional[str] = None) -> Dict[str, Any]:
        if self._live is not None:
            return self._live.execute(action, params, signed_order, idem_key)
        return {
            "executed": False,
            "mode": "dry_run",
            "action": action,
            "params": params,
            "note": "AI_WRITE_MODE 不是 live，未真实下单",
        }
