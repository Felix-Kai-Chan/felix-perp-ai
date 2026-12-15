"""配置：全部来自环境变量，带安全默认值。

零第三方依赖：`.env` 由本模块内 ~30 行的最小解析器加载，不引入 python-dotenv。
优先级：进程环境变量 > `felix-perp-ai/.env` > 代码默认值（12-factor）。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Dict, Optional

ENV_FILE = ".env"
_DOTENV_LOADED = False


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


def _parse_env_file(path: str) -> Dict[str, str]:
    """解析 KEY=VALUE 行；忽略注释/空行，容忍 `export ` 前缀与成对引号。"""
    out: Dict[str, str] = {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError:
        return out
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, _, value = line.partition("=")
        key = key.strip()
        if not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        out[key] = value
    return out


def load_env_file(path: Optional[str] = None) -> Dict[str, str]:
    """把 `.env` 里**尚未设置**的变量注入 os.environ；返回实际注入的键。

    只补空缺是刻意的：`AI_LLM_PROVIDER=gemini python3 -m felix_ai.server`
    必须能压过文件里的值，否则调试时会被文件锁死。
    """
    global _DOTENV_LOADED
    target = path or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ENV_FILE)
    values = _parse_env_file(target)
    injected: Dict[str, str] = {}
    for key, value in values.items():
        if os.environ.get(key, "").strip():
            continue
        os.environ[key] = value
        injected[key] = value
    _DOTENV_LOADED = True
    return injected


@dataclass(frozen=True)
class Config:
    host: str = "0.0.0.0"
    port: int = 8095
    api_base: str = "http://127.0.0.1:8081"
    api_token: str = ""
    dsn: str = ""
    psql_bin: str = "psql"
    require_db: bool = False
    llm_provider: str = "mock"
    gemini_api_key: str = ""
    openrouter_api_key: str = ""
    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    llm_model: str = ""
    llm_timeout: float = 8.0
    llm_streaming: bool = True
    auth_mode: str = "auto"
    ai_write_mode: str = "dry_run"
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
    if not _DOTENV_LOADED:
        load_env_file()
    return Config(
        host=_env("AI_HOST") or "0.0.0.0",
        port=int(_env("AI_PORT") or "8095"),
        api_base=_env("FELIX_API_BASE") or "http://127.0.0.1:8081",
        api_token=_env("FELIX_API_TOKEN"),
        dsn=_env("DATABASE_URL") or _env("PG_DSN"),
        psql_bin=_env("PSQL_BIN") or "psql",
        require_db=_env_bool("AI_REQUIRE_DB", False),
        llm_provider=(_env("AI_LLM_PROVIDER") or "mock").lower(),
        gemini_api_key=_env("GEMINI_API_KEY"),
        openrouter_api_key=_env("OPENROUTER_API_KEY"),
        openai_api_key=_env("OPENAI_API_KEY"),
        openai_base_url=_env("OPENAI_BASE_URL") or "https://api.openai.com/v1",
        llm_model=_env("AI_LLM_MODEL"),
        llm_timeout=_env_float("AI_LLM_TIMEOUT", 8.0),
        llm_streaming=_env_bool("AI_STREAMING", True),
        auth_mode=(_env("AI_AUTH_MODE") or "auto").lower(),
        ai_write_mode=(_env("AI_WRITE_MODE") or "dry_run").lower(),
        alert_rules=_env("AI_ALERT_RULES"),
        alert_interval=_env_float("AI_ALERT_INTERVAL", 15.0),
        alert_user=_env("AI_ALERT_USER"),
        linkage_enabled=_env_bool("AI_LINKAGE", True),
        linkage_base=_env("AI_LINKAGE_BASE") or "BTC",
        linkage_reduce_ratio=_env("AI_LINKAGE_RATIO") or "0.3",
        linkage_dedupe=int(_env("AI_LINKAGE_DEDUPE") or "300"),
    )
