"""只读 SQLite 驱动。问数路径上只有这里调用 sqlite3.connect。

不改 SQL、不补引号。调用方已经渲染好语句并绑定参数。
Phase 17 的可写会话库不走这里。
"""
from __future__ import annotations
import sqlite3
from pathlib import Path
from typing import Any

_ALLOWED = frozenset({"select", "pragma"})
_TIMEOUT_MS_MAX = 60_000


class ConnectorError(Exception):
    """驱动打开或执行失败。调用方据此退回，不把 sqlite3 带进上层。"""


def open_sqlite(path: Path, config: dict[str, Any]) -> "SqliteConnector":
    query_only, timeout_seconds = _sqlite_settings(config)
    return SqliteConnector(Path(path), query_only=query_only, timeout_seconds=timeout_seconds)


class SqliteConnector:
    def __init__(self, path: Path, *, query_only: bool, timeout_seconds: float):
        self.path = path
        self.query_only = query_only
        self.timeout_seconds = timeout_seconds

    def execute(self, sql: str, params: list[Any] | tuple[Any, ...] = ()) -> tuple[list[str], list[tuple]]:
        statement = str(sql or "").lstrip()
        head = statement.split(None, 1)[0].casefold() if statement else ""
        if head not in _ALLOWED:
            raise ValueError(f"statement not allowed: {head!r}")
        try:
            con = sqlite3.connect(
                f"file:{self.path}?mode=ro",
                uri=True,
                timeout=self.timeout_seconds,
            )
            try:
                if self.query_only:
                    con.execute("PRAGMA query_only=ON")
                cursor = con.execute(sql, tuple(params))
                cols = [d[0] for d in cursor.description] if cursor.description else []
                rows = cursor.fetchall()
            finally:
                con.close()
        except sqlite3.Error as exc:
            raise ConnectorError(str(exc)) from exc
        return cols, rows


def _sqlite_settings(config: dict[str, Any]) -> tuple[bool, float]:
    raw = (config or {}).get("sqlite")
    if not isinstance(raw, dict):
        raise ValueError("config.sqlite is required")
    if "query_only" not in raw or "busy_timeout_ms" not in raw:
        raise ValueError("config.sqlite.query_only and busy_timeout_ms are required")
    query_only = raw["query_only"]
    if not isinstance(query_only, bool):
        raise ValueError("config.sqlite.query_only must be a boolean")
    timeout_ms = raw["busy_timeout_ms"]
    if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int):
        raise ValueError("config.sqlite.busy_timeout_ms must be an integer")
    if not 0 <= timeout_ms <= _TIMEOUT_MS_MAX:
        raise ValueError(f"config.sqlite.busy_timeout_ms must be between 0 and {_TIMEOUT_MS_MAX}")
    return query_only, timeout_ms / 1000
