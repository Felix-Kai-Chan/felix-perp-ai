"""运行配置：全部来自环境变量，缺省值面向本地演示。"""

from __future__ import annotations

import os
from dataclasses import dataclass


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


@dataclass(frozen=True)
class Config:
    host: str
    port: int
    api_base: str
    psql_bin: str
    dsn: str
    require_db: bool
    llm_provider: str

    def db_configured(self) -> bool:
        return bool(self.dsn)


def load() -> Config:
    return Config(
        host=os.getenv("AI_HOST", "127.0.0.1"),
        port=_int_env("AI_PORT", 8095),
        api_base=os.getenv("AI_API_BASE", "http://127.0.0.1:8081").rstrip("/"),
        psql_bin=os.getenv("AI_PSQL_BIN", "psql"),
        dsn=(os.getenv("DATABASE_URL") or os.getenv("PG_DSN") or "").strip(),
        require_db=os.getenv("AI_REQUIRE_DB", "0") == "1",
        llm_provider=os.getenv("AI_LLM_PROVIDER", "mock"),
    )
