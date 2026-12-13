from __future__ import annotations

import unittest
from decimal import Decimal

from felix_ai.alerts import AlertEngine, AlertPoller, AlertRule, AlertHub, parse_rules


def _price_rule(kind: str, threshold: str, cooldown: int = 60) -> AlertRule:
    return AlertRule(id="r1", kind=kind, threshold=Decimal(threshold), symbol="BTC", cooldown=cooldown)


class ParseRulesTest(unittest.TestCase):
    def test_empty(self) -> None:
        self.assertEqual(parse_rules(""), [])

    def test_invalid_json(self) -> None:
        self.assertEqual(parse_rules("{oops"), [])

    def test_skips_unknown_kind(self) -> None:
        self.assertEqual(parse_rules('[{"kind":"moon","threshold":"1"}]'), [])

    def test_skips_missing_threshold(self) -> None:
        self.assertEqual(parse_rules('[{"kind":"price_above"}]'), [])

    def test_parses(self) -> None:
        rules = parse_rules('[{"id":"a","kind":"price_above","symbol":"BTC","threshold":"70000","cooldown":30}]')
        self.assertEqual(len(rules), 1)
        self.assertEqual(rules[0].id, "a")
        self.assertEqual(rules[0].threshold, Decimal("70000"))
        self.assertEqual(rules[0].cooldown, 30)


class AlertEngineTest(unittest.TestCase):
    def test_price_above_hit(self) -> None:
        engine = AlertEngine([_price_rule("price_above", "70000")], clock=lambda: 1000)
        alerts = engine.evaluate({"marks": {"BTC": "71000"}})
        self.assertEqual(len(alerts), 1)
        self.assertIn("突破", alerts[0].text)

    def test_price_above_miss(self) -> None:
        engine = AlertEngine([_price_rule("price_above", "70000")])
        self.assertEqual(engine.evaluate({"marks": {"BTC": "69000"}}), [])

    def test_price_below_hit(self) -> None:
        engine = AlertEngine([_price_rule("price_below", "60000")])
        alerts = engine.evaluate({"marks": {"BTC": "59000"}})
        self.assertEqual(len(alerts), 1)
        self.assertIn("跌破", alerts[0].text)

    def test_missing_symbol_no_alert(self) -> None:
        engine = AlertEngine([_price_rule("price_above", "1")])
        self.assertEqual(engine.evaluate({"marks": {}}), [])

    def test_cooldown_suppresses_repeat(self) -> None:
        now = {"t": 1000.0}
        engine = AlertEngine([_price_rule("price_above", "70000", cooldown=60)], clock=lambda: now["t"])
        first = engine.evaluate({"marks": {"BTC": "71000"}})
        second = engine.evaluate({"marks": {"BTC": "71000"}})
        now["t"] = 1030.0
        third = engine.evaluate({"marks": {"BTC": "71000"}})
        now["t"] = 1100.0
        fourth = engine.evaluate({"marks": {"BTC": "71000"}})
        self.assertEqual((len(first), len(second), len(third), len(fourth)), (1, 0, 0, 1))

    def test_liquidation_buffer(self) -> None:
        rule = AlertRule(id="liq", kind="liquidation_buffer", threshold=Decimal("15"))
        engine = AlertEngine([rule])
        hit = engine.evaluate({"liquidation": {"distance_pct": "12.5"}})
        miss = AlertEngine([rule]).evaluate({"liquidation": {"distance_pct": "25"}})
        self.assertEqual(len(hit), 1)
        self.assertIn("强平", hit[0].text)
        self.assertEqual(miss, [])


class _FakeHub:
    def __init__(self) -> None:
        self.sent = []

    def broadcast(self, message) -> int:
        self.sent.append(message)
        return 1


class AlertPollerTest(unittest.TestCase):
    def test_tick_broadcasts(self) -> None:
        engine = AlertEngine([_price_rule("price_above", "70000")])
        hub = _FakeHub()
        poller = AlertPoller(engine, hub, fetcher=lambda: {"marks": {"BTC": "71000"}})  # type: ignore[arg-type]
        alerts = poller.tick()
        self.assertEqual(len(alerts), 1)
        self.assertEqual(hub.sent[0]["type"], "alert")

    def test_fetch_error_is_swallowed(self) -> None:
        engine = AlertEngine([_price_rule("price_above", "1")])
        hub = _FakeHub()
        poller = AlertPoller(engine, hub, fetcher=lambda: (_ for _ in ()).throw(RuntimeError("boom")))  # type: ignore[arg-type]
        self.assertEqual(poller.tick(), [])
        self.assertEqual(hub.sent, [])


class AlertHubTest(unittest.TestCase):
    def test_register_unregister(self) -> None:
        hub = AlertHub()
        sock = object()
        hub.register(sock)
        self.assertEqual(hub.size(), 1)
        hub.unregister(sock)
        self.assertEqual(hub.size(), 0)

    def test_broadcast_drops_dead_clients(self) -> None:
        from unittest.mock import patch

        hub = AlertHub()

        class Good:
            pass

        class Bad:
            pass

        good, bad = Good(), Bad()

        def fake_send(sock, raw):
            if sock is bad:
                raise ConnectionError("closed")

        hub.register(good)
        hub.register(bad)
        with patch("felix_ai.wsproto.send_text", side_effect=fake_send):
            sent = hub.broadcast({"type": "alert"})
        self.assertEqual(sent, 1)
        self.assertEqual(hub.size(), 1)


if __name__ == "__main__":
    unittest.main()
