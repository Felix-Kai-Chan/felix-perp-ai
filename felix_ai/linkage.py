"""alert → 草稿联动：把"强平缓冲不足"的提醒转成可确认的减仓草稿。

安全边界（硬性）：
- 只生成 pending_confirm 草稿，绝不自动执行；必须用户在前端点「确认执行」。
- 只处理 liquidation_buffer；价格越界只播报、不生成交易。
- 无用户地址 / 无持仓 / 无标记价 / 数量为 0 时一律不起草。
- 同一 rule_id 在窗口期内只起草一次，避免刷屏。
"""

from __future__ import annotations

import logging
import time
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from typing import Any, Callable, Dict, Optional

from . import contracts
from .alerts import Alert

LOG = logging.getLogger("felix_ai.linkage")

_QTY_STEP = Decimal("0.000001")


def _dec(raw: Any) -> Optional[Decimal]:
    try:
        return Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        return None


class LinkageEngine:
    def __init__(
        self,
        service: Any,
        hub: Any,
        user: str,
        *,
        api_client: Any = None,
        base: str = "BTC",
        reduce_ratio: Decimal = Decimal("0.3"),
        dedupe_seconds: int = 300,
        clock: Callable[[], float] = time.time,
        fetch_positions: Optional[Callable[[], Dict[str, Any]]] = None,
        fetch_mark: Optional[Callable[[], Optional[str]]] = None,
    ) -> None:
        self.service = service
        self.hub = hub
        self.api_client = api_client
        self.user = (user or "").strip()
        self.base = base or "BTC"
        self.reduce_ratio = reduce_ratio
        self.dedupe_seconds = dedupe_seconds
        self.clock = clock
        self._fetch_positions = fetch_positions or self._default_positions
        self._fetch_mark = fetch_mark or self._default_mark
        self._last: Dict[str, float] = {}

    # ---- 默认取数（走现有只读工具） ----

    def _default_positions(self) -> Dict[str, Any]:
        from .tools import registry

        return registry.dispatch("get_positions", {"user": self.user}, self.api_client)

    def _default_mark(self) -> Optional[str]:
        from .tools import registry

        price = registry.dispatch("get_price", {}, self.api_client)
        mark = price.get("mark_price")
        return None if mark is None else str(mark)

    # ---- 主流程 ----

    def on_alert(self, alert: Alert) -> Optional[Dict[str, Any]]:
        draft = self.handle(alert)
        if draft is not None and self.hub is not None:
            self.hub.broadcast({
                "type": "draft",
                "action": draft.get("action"),
                "draft": draft,
                "ts": int(self.clock()),
            })
        return draft

    def handle(self, alert: Alert) -> Optional[Dict[str, Any]]:
        if alert.kind != "liquidation_buffer":
            return None
        if not self.user:
            LOG.info("linkage skipped: no AI_ALERT_USER configured")
            return None
        now = self.clock()
        last = self._last.get(alert.rule_id)
        if last is not None and now - last < self.dedupe_seconds:
            return None

        try:
            data = self._fetch_positions()
        except Exception as exc:  # noqa: BLE001
            LOG.warning("linkage positions fetch failed: %s", exc)
            return None
        position = self._pick_position(data)
        if position is None:
            return None

        mark = self._fetch_mark()
        if mark is None:
            LOG.info("linkage skipped: mark price unavailable")
            return None

        raw_qty = _dec(position.get("qty"))
        if raw_qty is None or raw_qty <= 0:
            return None
        qty = (raw_qty * self.reduce_ratio).quantize(_QTY_STEP, rounding=ROUND_DOWN)
        if qty <= 0:
            return None

        side = "sell" if str(position.get("side", "")).upper() == "LONG" else "buy"
        intent = {
            "action": "place_order",
            "params": {
                "user": self.user,
                "base": self.base,
                "side": side,
                "qty": format(qty, "f"),
                "price": mark,
                "tif": "IOC",
            },
        }
        try:
            valid = contracts.validate_intent(intent)
        except contracts.ContractError as exc:
            LOG.warning("linkage intent rejected: %s", exc)
            return None

        say = "强平缓冲不足（%s%%），建议减仓 %s %s 以降低风险" % (
            position.get("margin_ratio", "?"), format(qty, "f"), self.base)
        bucket = int(now // max(self.dedupe_seconds, 1))
        try:
            draft = self.service.propose(
                user=self.user,
                action=valid["action"],
                params=valid["params"],
                say=say,
                idem_key="linkage:%s:%d" % (alert.rule_id, bucket),
            )
        except Exception as exc:  # noqa: BLE001
            LOG.warning("linkage draft failed: %s", exc)
            return None

        self._last[alert.rule_id] = now
        LOG.info("linkage draft #%s created for %s", draft.get("id"), alert.rule_id)
        return draft

    @staticmethod
    def _pick_position(data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        items = data.get("positions") or []
        candidates = [p for p in items if (_dec(p.get("qty")) or Decimal(0)) > 0]
        if not candidates:
            return None
        return min(candidates, key=lambda p: _dec(p.get("margin_ratio")) or Decimal("1e9"))
