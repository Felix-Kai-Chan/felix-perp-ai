from __future__ import annotations

import unittest

from felix_ai.alerts import Alert
from felix_ai.linkage import LinkageEngine


def alert(kind: str = "liquidation_buffer", rule_id: str = "liq") -> Alert:
    return Alert(rule_id, kind, "BTC", "12.5", "距强平仅 12.5%", 1000)


class FakeService:
    def __init__(self) -> None:
        self.calls = []

    def propose(self, *, user, action, params, say="", idem_key=None):
        draft = {
            "id": len(self.calls) + 1,
            "user_addr": user,
            "action": action,
            "params": params,
            "say": say,
            "status": "pending_confirm",
            "idem_key": idem_key,
        }
        self.calls.append(draft)
        return draft


class FakeHub:
    def __init__(self) -> None:
        self.sent = []

    def broadcast(self, message) -> int:
        self.sent.append(message)
        return 1


def positions(side="LONG", qty="0.1", margin_ratio="12.5"):
    return {"positions": [
        {"side": side, "qty": qty, "margin_ratio": margin_ratio, "liquidation_price": "58009"},
    ]}


class LinkageTest(unittest.TestCase):
    def make(self, *, user="0x" + "1" * 40, data=None, mark="47830.87",
             clock=None, hub=None, service=None):
        svc = service or FakeService()
        h = hub if hub is not None else FakeHub()
        engine = LinkageEngine(
            svc, h, user,
            fetch_positions=lambda: data if data is not None else positions(),
            fetch_mark=lambda: mark,
            clock=clock or (lambda: 1000.0),
        )
        return engine, svc, h

    def test_reduce_long_draft(self) -> None:
        engine, svc, _ = self.make()
        draft = engine.handle(alert())
        self.assertIsNotNone(draft)
        self.assertEqual(draft["action"], "place_order")
        self.assertEqual(draft["params"]["side"], "sell")
        self.assertEqual(draft["params"]["qty"], "0.030000")
        self.assertEqual(draft["params"]["price"], "47830.87")
        self.assertEqual(draft["params"]["tif"], "IOC")
        self.assertEqual(len(svc.calls), 1)

    def test_reduce_short_draft(self) -> None:
        engine, _, _ = self.make(data=positions(side="SHORT", qty="0.2"))
        draft = engine.handle(alert())
        self.assertEqual(draft["params"]["side"], "buy")
        self.assertEqual(draft["params"]["qty"], "0.060000")

    def test_price_alert_ignored(self) -> None:
        engine, svc, _ = self.make()
        self.assertIsNone(engine.handle(alert(kind="price_above")))
        self.assertEqual(svc.calls, [])

    def test_no_user_ignored(self) -> None:
        engine, svc, _ = self.make(user="")
        self.assertIsNone(engine.handle(alert()))
        self.assertEqual(svc.calls, [])

    def test_no_mark_ignored(self) -> None:
        engine, svc, _ = self.make(mark=None)
        self.assertIsNone(engine.handle(alert()))
        self.assertEqual(svc.calls, [])

    def test_no_positions_ignored(self) -> None:
        engine, svc, _ = self.make(data={"positions": []})
        self.assertIsNone(engine.handle(alert()))
        self.assertEqual(svc.calls, [])

    def test_zero_qty_ignored(self) -> None:
        engine, svc, _ = self.make(data=positions(qty="0"))
        self.assertIsNone(engine.handle(alert()))
        self.assertEqual(svc.calls, [])

    def test_dedupe_window(self) -> None:
        now = {"t": 1000.0}
        engine, svc, _ = self.make(clock=lambda: now["t"])
        self.assertIsNotNone(engine.handle(alert()))
        self.assertIsNone(engine.handle(alert()))
        now["t"] = 1200.0
        self.assertIsNone(engine.handle(alert()))
        now["t"] = 1400.0
        self.assertIsNotNone(engine.handle(alert()))
        self.assertEqual(len(svc.calls), 2)

    def test_picks_riskiest_position(self) -> None:
        data = {"positions": [
            {"side": "LONG", "qty": "0.1", "margin_ratio": "40"},
            {"side": "LONG", "qty": "0.2", "margin_ratio": "9"},
        ]}
        engine, _, _ = self.make(data=data)
        draft = engine.handle(alert())
        self.assertEqual(draft["params"]["qty"], "0.060000")

    def test_on_alert_broadcasts_draft(self) -> None:
        engine, _, hub = self.make()
        engine.on_alert(alert())
        self.assertEqual(hub.sent[0]["type"], "draft")
        self.assertEqual(hub.sent[0]["draft"]["action"], "place_order")

    def test_on_alert_no_broadcast_when_skipped(self) -> None:
        engine, _, hub = self.make()
        engine.on_alert(alert(kind="price_below"))
        self.assertEqual(hub.sent, [])


class PollerHookTest(unittest.TestCase):
    def test_poller_calls_on_alert(self) -> None:
        from felix_ai.alerts import AlertEngine, AlertPoller, AlertRule
        from decimal import Decimal

        seen = []
        engine = AlertEngine([AlertRule(id="r", kind="price_above", threshold=Decimal("1"), symbol="BTC")])
        poller = AlertPoller(engine, FakeHub(), fetcher=lambda: {"marks": {"BTC": "2"}},
                             on_alert=seen.append)  # type: ignore[arg-type]
        poller.tick()
        self.assertEqual(len(seen), 1)

    def test_poller_swallows_hook_error(self) -> None:
        from felix_ai.alerts import AlertEngine, AlertPoller, AlertRule
        from decimal import Decimal

        def boom(_a):
            raise RuntimeError("x")

        engine = AlertEngine([AlertRule(id="r", kind="price_above", threshold=Decimal("1"), symbol="BTC")])
        poller = AlertPoller(engine, FakeHub(), fetcher=lambda: {"marks": {"BTC": "2"}}, on_alert=boom)  # type: ignore[arg-type]
        self.assertEqual(len(poller.tick()), 1)


if __name__ == "__main__":
    unittest.main()
