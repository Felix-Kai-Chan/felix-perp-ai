"""数据库访问：通过 psql 子进程执行（保持零第三方依赖）。

说明：系统 Python 未安装 psycopg，且现有 market_data 服务同样坚持纯标准库，
因此这里用 `psql` 命令行完成建表与查询。调用方可通过参数注入 run 函数便于测试。
"""

from __future__ import annotations

import os
import subprocess
from typing import Callable, List, Sequence

SCHEMA_PATH = os.path.join(os.path.dirname(__file__), "schema.sql")


class DBError(RuntimeError):
    pass


def load_schema_sql(path: str = SCHEMA_PATH) -> str:
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def build_psql_argv(psql_bin: str, dsn: str, extra: Sequence[str] = ()) -> List[str]:
    argv = [psql_bin, dsn, "-v", "ON_ERROR_STOP=1", "-X", "-q", "-t", "-A"]
    argv.extend(extra)
    return argv


def ensure_schema(
    psql_bin: str,
    dsn: str,
    *,
    sql: str | None = None,
    run: Callable[..., "subprocess.CompletedProcess"] | None = None,
) -> str:
    """执行 schema.sql（幂等）。返回 psql stdout；失败抛 DBError。"""
    if not dsn:
        raise DBError("DATABASE_URL / PG_DSN not configured")
    if sql is None:
        sql = load_schema_sql()
    argv = build_psql_argv(psql_bin, dsn, extra=["-f", "-"])
    runner = run or subprocess.run
    try:
        cp = runner(argv, input=sql, text=True, capture_output=True)
    except FileNotFoundError as e:
        raise DBError("psql binary not found: %s" % psql_bin) from e
    if getattr(cp, "returncode", 1) != 0:
        raise DBError("psql failed (rc=%s): %s" % (cp.returncode, (cp.stderr or "").strip()))
    return cp.stdout or ""


def exec_sql(
    psql_bin: str,
    dsn: str,
    sql: str,
    *,
    variables: dict | None = None,
    run: Callable[..., "subprocess.CompletedProcess"] | None = None,
) -> str:
    """执行单条 SQL，返回去除首尾空白的 stdout。

    变量通过 psql `-v name=value` 传入，在 SQL 内用 `:'name'` 做安全字面量引用，
    避免字符串拼接导致的注入。
    """
    if not dsn:
        raise DBError("DATABASE_URL / PG_DSN not configured")
    argv = build_psql_argv(psql_bin, dsn)
    for key, value in (variables or {}).items():
        argv.extend(["-v", "%s=%s" % (key, value)])
    argv.extend(["-c", sql])
    runner = run or subprocess.run
    try:
        cp = runner(argv, text=True, capture_output=True)
    except FileNotFoundError as e:
        raise DBError("psql binary not found: %s" % psql_bin) from e
    if getattr(cp, "returncode", 1) != 0:
        raise DBError("psql failed (rc=%s): %s" % (cp.returncode, (cp.stderr or "").strip()))
    return (cp.stdout or "").strip()
