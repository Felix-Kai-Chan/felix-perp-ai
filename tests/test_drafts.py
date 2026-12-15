from __future__ import annotations

import unittest

from felix_ai import drafts, state

LONG = "0x1111111111111111111111111111111111111111"
PARAMS = {"user": LONG, "base": "ETH", "side": "buy", "qty": "0.5", "price": "3200"}


class FailingExecutor:
    def execute(self, action, params, **kwargs):
        raise RuntimeError("boom")


def _service(executor=None):
    store = drafts.MemoryDraftStore()
    return drafts.DraftService(store, executor or drafts.DryRunExecutor()), store


class ProposeTest(unittest.TestCase):
    def test_propose_pending(self) -> None:
        svc, _ = _service()
        d = svc.propose(user=LONG, action="place_order", params=PARAMS, say="x")
        self.assertEqual(d["status"], state.PENDING)
        self.assertIsInstance(d["id"], int)

    def test_idempotent_propose(self) -> None:
        svc, _ = _service()
        d1 = svc.propose(user=LONG, action="place_order", params=PARAMS, idem_key="k1")
        d2 = svc.propose(user=LONG, action="place_order", params=PARAMS, idem_key="k1")
        self.assertEqual(d1["id"], d2["id"])


class ConfirmTest(unittest.TestCase):
    def test_confirm_executes_and_audits(self) -> None:
        svc, store = _service()
        d = svc.propose(user=LONG, action="place_order", params=PARAMS)
        out = svc.confirm(d["id"])
        self.assertTrue(out["result"]["ok"])
        self.assertEqual(out["draft"]["status"], state.DONE)
        events = [a["event"] for a in store.audits()]
        self.assertIn("proposed", events)
        self.assertIn("confirmed", events)
        self.assertIn("done", events)

    def test_double_confirm_rejected(self) -> None:
        svc, _ = _service()
        d = svc.propose(user=LONG, action="place_order", params=PARAMS)
        svc.confirm(d["id"])
        with self.assertRaises(drafts.ConfirmRejected):
            svc.confirm(d["id"])

    def test_executor_failure_marks_failed(self) -> None:
        svc, store = _service(FailingExecutor())
        d = svc.propose(user=LONG, action="place_order", params=PARAMS)
        out = svc.confirm(d["id"])
        self.assertFalse(out["result"]["ok"])
        self.assertEqual(out["draft"]["status"], state.FAILED)
        self.assertIn("failed", [a["event"] for a in store.audits()])

    def test_confirm_missing_draft(self) -> None:
        svc, _ = _service()
        with self.assertRaises(drafts.DraftNotFound):
            svc.confirm(999)


class CancelTest(unittest.TestCase):
    def test_cancel_pending(self) -> None:
        svc, _ = _service()
        d = svc.propose(user=LONG, action="place_order", params=PARAMS)
        c = svc.cancel(d["id"])
        self.assertEqual(c["status"], state.CANCELLED)

    def test_confirm_after_cancel_rejected(self) -> None:
        svc, _ = _service()
        d = svc.propose(user=LONG, action="place_order", params=PARAMS)
        svc.cancel(d["id"])
        with self.assertRaises(drafts.ConfirmRejected):
            svc.confirm(d["id"])

    def test_cancel_done_rejected(self) -> None:
        svc, _ = _service()
        d = svc.propose(user=LONG, action="place_order", params=PARAMS)
        svc.confirm(d["id"])
        with self.assertRaises(drafts.DraftError):
            svc.cancel(d["id"])


if __name__ == "__main__":
    unittest.main()
