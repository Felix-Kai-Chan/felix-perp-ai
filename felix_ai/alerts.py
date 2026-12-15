"""主动播报：规则引擎 + WS 广播。

规则来自环境变量 `AI_ALERT_RULES`（JSON 数组），例如：
[
  {"id":"btc-high","kind":"price_above","symbol":"BTC","threshold":"70000"},
  {"id":"liq-thin","kind":"liquidation_buffer","threshold":"15","cooldown":120}
]

支持 kind：
- price_above：标记价格 >= threshold
- price_below：标记价格 <= threshold
- liquidation_buffer：距强平百分比 <= threshold（越小越危险）

引擎只做纯计算：输入快照，输出 alert 列表；冷却按 rule.id 去重，避免刷屏。
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Dict, Iterable, List, Optional

KINDS = {"price_above", "price_below", "liquidation_buffer"}


@dataclass(frozen=True)
class AlertRule:
    id: str
    kind: str
    threshold: Decimal
    symbol: str = ""
    cooldown: int = 60


@dataclass
class Alert:
    rule_id: str
    kind: str
    symbol: str
    value: str
    text: str
    ts: int

    def as_dict(self) -> Dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "kind": self.kind,
            "symbol": self.symbol,
            "value": self.value,
            "text": self.text,
            "ts": self.ts,
        }


def _dec(raw: Any) -> Optional[Decimal]:
    try:
        return Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        return None


def parse_rules(raw: str) -> List[AlertRule]:
    raw = (raw or "").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(data, list):
        return []
    rules: List[AlertRule] = []
    for i, item in enumerate(data):
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "")
        if kind not in KINDS:
            continue
        threshold = _dec(item.get("threshold"))
        if threshold is None:
            continue
        rules.append(AlertRule(
            id=str(item.get("id") or "rule-%d" % i),
            kind=kind,
            threshold=threshold,
            symbol=str(item.get("symbol") or ""),
            cooldown=int(item.get("cooldown") or 60),
        ))
    return rules


def _fmt(value: Decimal) -> str:
    text = format(value.normalize(), "f")
    return text


class AlertEngine:
    def __init__(self, rules: Iterable[AlertRule],
                 clock: Callable[[], float] = time.time) -> None:
        self.rules = list(rules)
        self.clock = clock
        self._last: Dict[str, float] = {}

    def evaluate(self, snapshot: Dict[str, Any]) -> List[Alert]:
        marks: Dict[str, Any] = snapshot.get("marks") or {}
        liq = snapshot.get("liquidation") or {}
        now = self.clock()
        out: List[Alert] = []
        for rule in self.rules:
            last = self._last.get(rule.id)
            if last is not None and now - last < rule.cooldown:
                continue
            alert = self._match(rule, marks, liq, int(now))
            if alert is None:
                continue
            self._last[rule.id] = now
            out.append(alert)
        return out

    def _match(self, rule: AlertRule, marks: Dict[str, Any],
               liq: Dict[str, Any], now: int) -> Optional[Alert]:
        if rule.kind in ("price_above", "price_below"):
            mark = _dec(marks.get(rule.symbol))
            if mark is None:
                return None
            hit = mark >= rule.threshold if rule.kind == "price_above" else mark <= rule.threshold
            if not hit:
                return None
            word = "突破" if rule.kind == "price_above" else "跌破"
            text = "%s 标记价格 %s 已%s %s" % (rule.symbol, _fmt(mark), word, _fmt(rule.threshold))
            return Alert(rule.id, rule.kind, rule.symbol, _fmt(mark), text, now)

        distance = _dec(liq.get("distance_pct"))
        if distance is None:
            return None
        if distance > rule.threshold:
            return None
        text = "距强平仅 %s%%（阈值 %s%%），请检查保证金" % (_fmt(distance), _fmt(rule.threshold))
        return Alert(rule.id, rule.kind, str(liq.get("symbol") or ""), _fmt(distance), text, now)


class AlertHub:
    """线程安全的 WS 客户端集合；广播失败自动剔除。

    每个连接绑定一个 `SendLock`，与对话回复线程共用，
    避免两条线程同时 `sendall` 导致帧交错。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._senders: Dict[Any, Any] = {}

    def register(self, sock: Any, sender: Any = None) -> Any:
        from . import wsproto

        with self._lock:
            known = self._senders.get(sock)
            if known is not None:
                return known
            sender = sender or wsproto.SendLock()
            self._senders[sock] = sender
            return sender

    def sender(self, sock: Any) -> Any:
        return self._senders.get(sock)

    def unregister(self, sock: Any) -> None:
        with self._lock:
            sender = self._senders.pop(sock, None)
        if sender is not None:
            sender.close()

    def size(self) -> int:
        with self._lock:
            return len(self._senders)

    def broadcast(self, message: Dict[str, Any]) -> int:
        raw = json.dumps(message, ensure_ascii=False)
        dead: List[Any] = []
        sent = 0
        with self._lock:
            items = list(self._senders.items())
        for sock, sender in items:
            if getattr(sender, "closed", False):
                dead.append(sock)
                continue
            try:
                sender.text(sock, raw)
                sent += 1
            except (OSError, ConnectionError):
                dead.append(sock)
        for sock in dead:
            self.unregister(sock)
        return sent


class AlertPoller:
    """后台轮询：拉快照 -> 规则评估 -> WS 广播。可注入 fetcher 便于测试。"""

    def __init__(self, engine: AlertEngine, hub: AlertHub,
                 fetcher: Callable[[], Dict[str, Any]],
                 interval: float = 15.0,
                 on_alert: Optional[Callable[[Alert], None]] = None) -> None:
        self.engine = engine
        self.hub = hub
        self.fetcher = fetcher
        self.interval = interval
        self.on_alert = on_alert
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def tick(self) -> List[Alert]:
        try:
            snapshot = self.fetcher()
        except Exception:  # noqa: BLE001 - 轮询不能因上游抖动退出
            return []
        alerts = self.engine.evaluate(snapshot)
        for a in alerts:
            self.hub.broadcast({"type": "alert", "alert": a.as_dict(), "ts": a.ts})
            if self.on_alert is not None:
                try:
                    self.on_alert(a)
                except Exception:  # noqa: BLE001 - 联动失败不能影响播报主流程
                    pass
        return alerts

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="alert-poller", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            self.tick()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None
