from __future__ import annotations

import json
import unittest

from felix_ai import drafts


class PgDraftStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.calls = []
        self._orig = drafts.exec_sql

        def fake(psql_bin, dsn, sql, variables=None, run=None):
            self.calls.append((sql.strip(), dict(variables or {})))
            s = sql.strip()
            if s.startswith("INSERT INTO ai_drafts"):
                return "7"
            if s.startswith("SELECT row_to_json"):
                return json.dumps({
                    "id": 7,
                    "user_addr": "0x1111111111111111111111111111111111111111",
                    "action": "place_order",
                    "params": {"side": "buy"},
                    "say": "x",
                    "status": "draft",
                    "idem_key": "k",
                    "result": None,
                })
            if s.startswith("UPDATE ai_drafts"):
                return "7"
            return ""

        drafts.exec_sql = fake
        self.store = drafts.PgDraftStore("psql", "dsn")

    def tearDown(self) -> None:
        drafts.exec_sql = self._orig

    def test_create_returns_draft(self) -> None:
        d = self.store.create(
            user="0x1111111111111111111111111111111111111111",
            action="place_order",
            params={"side": "buy"},
            say="x",
            idem_key="k",
        )
        self.assertEqual(d["id"], 7)
        self.assertEqual(d["status"], "draft")
        self.assertTrue(self.calls[0][0].startswith("INSERT INTO ai_drafts"))
        self.assertEqual(self.calls[0][1]["idem"], "k")

    def test_update_status_true(self) -> None:
        ok = self.store.update_status(7, "draft", "pending_confirm", None)
        self.assertTrue(ok)

    def test_audit_insert(self) -> None:
        self.store.audit(7, "0x1", "proposed", {"a": 1})
        sql, _ = self.calls[-1]
        self.assertTrue(sql.startswith("INSERT INTO ai_audit"))


if __name__ == "__main__":
    unittest.main()
