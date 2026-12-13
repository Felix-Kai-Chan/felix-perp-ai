from __future__ import annotations

import subprocess
import unittest

from felix_ai import db


class SchemaTest(unittest.TestCase):
    def test_schema_contains_core_tables(self) -> None:
        sql = db.load_schema_sql()
        for table in ("ai_sessions", "ai_drafts", "ai_audit"):
            self.assertIn("CREATE TABLE IF NOT EXISTS %s" % table, sql)
        self.assertIn("ai_drafts_idem_key_uniq", sql)
        self.assertIn("ai_drafts_status_chk", sql)


class PsqlArgvTest(unittest.TestCase):
    def test_argv_prefix(self) -> None:
        argv = db.build_psql_argv("psql", "postgres://x")
        self.assertEqual(argv[0], "psql")
        self.assertEqual(argv[1], "postgres://x")
        self.assertIn("ON_ERROR_STOP=1", argv)


class EnsureSchemaTest(unittest.TestCase):
    def test_requires_dsn(self) -> None:
        with self.assertRaises(db.DBError):
            db.ensure_schema("psql", "")

    def test_runs_psql_with_stdin(self) -> None:
        captured = {}

        def fake_run(argv, input=None, text=None, capture_output=None):
            captured["argv"] = argv
            captured["input"] = input
            return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")

        out = db.ensure_schema("psql", "postgres://x", run=fake_run)
        self.assertEqual(out, "ok")
        self.assertEqual(captured["argv"][-2:], ["-f", "-"])
        self.assertIn("CREATE TABLE IF NOT EXISTS ai_drafts", captured["input"])

    def test_raises_on_nonzero(self) -> None:
        def fake_run(argv, input=None, text=None, capture_output=None):
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="boom")

        with self.assertRaises(db.DBError):
            db.ensure_schema("psql", "postgres://x", run=fake_run)


if __name__ == "__main__":
    unittest.main()
