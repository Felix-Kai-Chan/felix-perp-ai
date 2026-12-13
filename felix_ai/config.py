"""配置：全部来自环境变量，带安全默认值。"""

from __future__ import annotations

import os
from dataclasses import dataclass


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_float(name: str, default: float) -> float:
    raw = _env(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = _env(name).lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Config:
    host: str = "0.0.0.0"
    port: int = 8095
    api_base: str = "http://127.0.0.1:8081"
    dsn: str = ""
    psql_bin: str = "psql"
    require_db: bool = False
    llm_provider: str = "mock"
    gemini_api_key: str = ""
    openrouter_api_key: str = ""
    llm_model: str = ""
    llm_timeout: float = 20.0
    alert_rules: str = ""
    alert_interval: float = 15.0
    alert_user: str = ""
    linkage_enabled: bool = True
    linkage_base: str = "BTC"
    linkage_reduce_ratio: str = "0.3"
    linkage_dedupe: int = 300

    def db_configured(self) -> bool:
        return bool(self.dsn)


def load() -> Config:
    return Config(
        host=_env("AI_HOST") or "0.0.0.0",
        port=int(_env("AI_PORT") or "8095"),
        api_base=_env("FELIX_API_BASE") or "http://127.0.0.1:8081",
        dsn=_env("DATABASE_URL") or _env("PG_DSN"),
        psql_bin=_env("PSQL_BIN") or "psql",
        require_db=_env_bool("AI_REQUIRE_DB", False),
        llm_provider=(_env("AI_LLM_PROVIDER") or "mock").lower(),
        gemini_api_key=_env("GEMINI_API_KEY"),
        openrouter_api_key=_env("OPENROUTER_API_KEY"),
        llm_model=_env("AI_LLM_MODEL"),
        llm_timeout=_env_float("AI_LLM_TIMEOUT", 20.0),
        alert_rules=_env("AI_ALERT_RULES"),
        alert_interval=_env_float("AI_ALERT_INTERVAL", 15.0),
        alert_user=_env("AI_ALERT_USER"),
        linkage_enabled=_env_bool("AI_LINKAGE", True),
        linkage_base=_env("AI_LINKAGE_BASE") or "BTC",
        linkage_reduce_ratio=_env("AI_LINKAGE_RATIO") or "0.3",
        linkage_dedupe=int(_env("AI_LINKAGE_DEDUPE") or "300"),
    )
