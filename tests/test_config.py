"""配置与 .env 加载：优先级必须是 进程环境 > .env 文件 > 代码默认。"""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest.mock import patch

from felix_ai import config


class DotenvParseTest(unittest.TestCase):
    def test_parse_basic(self) -> None:
        with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False) as fh:
            fh.write(
                "# comment\n"
                "\n"
                "A_KEY=1\n"
                "export B_KEY=two\n"
                'C_KEY="three"\n'
                "D_KEY='four'\n"
                "EMPTY=\n"
                "not a pair\n"
            )
            path = fh.name
        try:
            parsed = config._parse_env_file(path)
        finally:
            os.unlink(path)
        self.assertEqual(parsed["A_KEY"], "1")
        self.assertEqual(parsed["B_KEY"], "two")
        self.assertEqual(parsed["C_KEY"], "three")
        self.assertEqual(parsed["D_KEY"], "four")
        self.assertEqual(parsed["EMPTY"], "")
        self.assertNotIn("not a pair", parsed)

    def test_missing_file_is_silent(self) -> None:
        self.assertEqual(config._parse_env_file("/nonexistent/definitely/.env"), {})


class EnvPriorityTest(unittest.TestCase):
    KEYS = ("FELIX_TEST_DOTENV_ONLY", "FELIX_TEST_ALREADY_SET")

    def setUp(self) -> None:
        self._saved = {k: os.environ.get(k) for k in self.KEYS}
        for k in self.KEYS:
            os.environ.pop(k, None)

    def tearDown(self) -> None:
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_file_fills_gaps_only(self) -> None:
        with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False) as fh:
            fh.write("FELIX_TEST_DOTENV_ONLY=from-file\n")
            fh.write("FELIX_TEST_ALREADY_SET=from-file\n")
            path = fh.name
        try:
            os.environ["FELIX_TEST_ALREADY_SET"] = "from-shell"
            injected = config.load_env_file(path)
        finally:
            os.unlink(path)
        self.assertEqual(os.environ["FELIX_TEST_DOTENV_ONLY"], "from-file")
        # 已经存在的环境变量绝不能被文件覆盖，否则调试时会被文件锁死。
        self.assertEqual(os.environ["FELIX_TEST_ALREADY_SET"], "from-shell")
        self.assertIn("FELIX_TEST_DOTENV_ONLY", injected)
        self.assertNotIn("FELIX_TEST_ALREADY_SET", injected)


class LoadConfigTest(unittest.TestCase):
    def test_openai_defaults(self) -> None:
        with patch.dict(os.environ, {
            "AI_LLM_PROVIDER": "openai",
            "OPENAI_API_KEY": "sk-test",
        }, clear=False):
            cfg = config.load()
        self.assertEqual(cfg.llm_provider, "openai")
        self.assertEqual(cfg.openai_api_key, "sk-test")
        self.assertEqual(cfg.openai_base_url, "https://api.openai.com/v1")

    def test_streaming_default_on(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AI_STREAMING", None)
            cfg = config.load()
        self.assertTrue(cfg.llm_streaming)


if __name__ == "__main__":
    unittest.main()
