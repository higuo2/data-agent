"""只读数据库 Connector 抽象与实现（SQLite / MySQL）。

问数与离线只读扫库路径统一走这里的 ReadOnlyConnector 契约与 open_connector 工厂。
不改写业务 SQL、不补业务条件；调用方已经渲染好语句并绑定参数。
"""
from __future__ import annotations
import os
import re
import sqlite3
from pathlib import Path
from typing import Any, Callable, Protocol, runtime_checkable
from urllib.parse import quote as _uri_quote

_SQLITE_ALLOWED = frozenset({"select", "pragma"})
_MYSQL_ALLOWED = frozenset({"select"})
_TIMEOUT_MS_MAX = 60_000
_MYSQL_TIMEOUT_MAX = 60
_STRICT_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_FORBIDDEN_IDENT_CHARS = frozenset(";'\"`\\?.#")
_MAX_IDENT_LEN = 128
_ENV_NAME_RE = re.compile(r"^[A-Z0-9_]+$")
_SUPPORTED_ENGINES = frozenset({"sqlite", "mysql"})


def is_strict_identifier(ident: str) -> bool:
    """严格 ASCII 标识符（仅用于 system_id 与内部 SQL 别名如 metric_0 / dim_0）。"""
    return isinstance(ident, str) and bool(_STRICT_IDENT_RE.fullmatch(ident))


def is_safe_identifier(ident: str) -> bool:
    """安全数据库表/列名校验：支持真实库中含空格、连字符、括号、% 等字符的列名，
    同时硬拒绝空串、首尾空白、控制字符、分号/引号/注释符/反斜杠/问号/点号。"""
    if not isinstance(ident, str):
        return False
    if not (1 <= len(ident) <= _MAX_IDENT_LEN) or ident != ident.strip():
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 or ch in _FORBIDDEN_IDENT_CHARS for ch in ident):
        return False
    if "--" in ident or "/*" in ident or "*/" in ident:
        return False
    return True


class ConnectorError(Exception):
    """驱动打开、元数据探测或只读执行失败。调用方据此退回，不把底层驱动异常泄漏到上层。"""


@runtime_checkable
class ReadOnlyConnector(Protocol):
    """引擎无关的统一只读连接器契约：查询 + 元数据自省。"""

    engine: str

    def execute(self, sql: str, params: list[Any] | tuple[Any, ...] = ()) -> tuple[list[str], list[tuple]]: ...

    def list_tables(self) -> list[str]: ...

    def describe_table(self, table_name: str) -> list[dict[str, Any]]: ...

    def list_foreign_keys(self, table_name: str) -> list[dict[str, str]]: ...


def quote_identifier(
    ident: str,
    engine: str = "sqlite",
    *,
    allowlist: set[str] | frozenset[str] | None = None,
) -> str:
    """按引擎安全转义标识符（SQLite 双引号 / MySQL 反引号），安全字符校验 + 可选目录精确白名单 + 严格引号转义。"""
    if not is_safe_identifier(ident):
        raise ValueError(f"identifier not allowed: {ident!r}")
    if allowlist is not None and ident not in allowlist:
        raise ValueError(f"identifier not in allowlist: {ident!r}")
    eng = str(engine or "sqlite").casefold()
    if eng == "mysql":
        escaped = ident.replace("`", "``")
        return f"`{escaped}`"
    if eng == "sqlite":
        escaped = ident.replace('"', '""')
        return f'"{escaped}"'
    raise ValueError(f"unsupported engine: {engine!r}")


def cast_text_expr(qualified_col: str, engine: str = "sqlite") -> str:
    """按引擎返回将列转为字符串比较的安全表达式。"""
    eng = str(engine or "sqlite").casefold()
    if eng == "mysql":
        return f"CAST({qualified_col} AS CHAR)"
    if eng == "sqlite":
        return f"CAST({qualified_col} AS TEXT)"
    raise ValueError(f"unsupported engine: {engine!r}")


def _check_single_statement(sql: str, allowed_heads: frozenset[str]) -> str:
    statement = str(sql or "").strip()
    if not statement:
        raise ValueError("statement not allowed: ''")
    head = statement.split(None, 1)[0].casefold()
    if head not in allowed_heads:
        raise ValueError(f"statement not allowed: {head!r}")
    # 拒绝多语句拼接（仅忽略单引号字符串字面量内的分号）
    in_single = False
    for ch in statement:
        if ch == "'":
            in_single = not in_single
        elif ch == ";" and not in_single:
            raise ValueError("multi-statement SQL is not allowed")
    return statement


def _qmark_to_pyformat(sql: str) -> str:
    """将位置占位符 ? 安全转换为 PyMySQL 的 %s，并转义所有字面 %（含 DATE_FORMAT('%Y-%m') 内部）以适配 PyMySQL %s 格式化。"""
    out: list[str] = []
    in_single = False
    for ch in sql:
        if ch == "'":
            in_single = not in_single
            out.append(ch)
        elif ch == "?" and not in_single:
            out.append("%s")
        elif ch == "%":
            out.append("%%")
        else:
            out.append(ch)
    return "".join(out)


def open_sqlite(path: Path, config: dict[str, Any]) -> "SqliteConnector":
    query_only, timeout_seconds = _sqlite_settings(config)
    return SqliteConnector(Path(path), query_only=query_only, timeout_seconds=timeout_seconds)


def open_mysql(spec: dict[str, Any], config: dict[str, Any], *, driver: Any = None) -> "MySQLConnector":
    conn = _validate_mysql_spec(spec)
    settings = _mysql_settings(config)
    return MySQLConnector(
        host=conn["host"],
        host_env=conn.get("host_env", ""),
        port=conn["port"],
        database=conn["database"],
        user=conn["user"],
        password_env=conn["password_env"],
        connect_timeout=settings["connect_timeout_seconds"],
        read_timeout=settings["read_timeout_seconds"],
        charset=settings["charset"],
        driver=driver,
    )


def open_connector(target: Any, config: dict[str, Any]) -> ReadOnlyConnector:
    """统一只读连接器工厂：支持 SQLite Path/spec 与 MySQL spec；未知引擎或缺失驱动明确报错，永不退回 SQLite。"""
    if isinstance(target, (Path, str)):
        return open_sqlite(Path(target), config)
    if isinstance(target, dict):
        engine = str(target.get("engine") or "sqlite").casefold()
        if engine == "sqlite":
            db_file = target.get("database_file")
            if not db_file:
                raise ValueError("sqlite target requires database_file")
            return open_sqlite(Path(db_file), config)
        if engine == "mysql":
            return open_mysql(target, config)
        raise ValueError(f"unsupported engine: {engine!r}")
    # 兼容直接传入 Table 或带 target/engine 属性的对象
    if hasattr(target, "target"):
        return open_connector(getattr(target, "target"), config)
    if hasattr(target, "database_file"):
        return open_sqlite(Path(getattr(target, "database_file")), config)
    raise ValueError(f"unsupported connector target: {type(target).__name__}")


class SqliteConnector:
    engine = "sqlite"

    def __init__(self, path: Path, *, query_only: bool, timeout_seconds: float):
        self.path = path
        self.query_only = query_only
        self.timeout_seconds = timeout_seconds

    def execute(self, sql: str, params: list[Any] | tuple[Any, ...] = ()) -> tuple[list[str], list[tuple]]:
        statement = _check_single_statement(sql, _SQLITE_ALLOWED)
        try:
            quoted_path = _uri_quote(str(self.path), safe="/:\\")
            con = sqlite3.connect(
                f"file:{quoted_path}?mode=ro",
                uri=True,
                timeout=self.timeout_seconds,
            )
            try:
                if self.query_only:
                    con.execute("PRAGMA query_only=ON")
                cursor = con.execute(statement, tuple(params))
                cols = [d[0] for d in cursor.description] if cursor.description else []
                rows = cursor.fetchall()
            finally:
                con.close()
        except sqlite3.Error as exc:
            raise ConnectorError(str(exc)) from exc
        return cols, rows

    def list_tables(self) -> list[str]:
        _, rows = self.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
        return [str(row[0]) for row in rows if row and row[0]]

    def describe_table(self, table_name: str) -> list[dict[str, Any]]:
        quoted = quote_identifier(table_name, self.engine)
        _, info = self.execute(f"PRAGMA table_info({quoted})")
        columns = [
            {
                "name": str(row[1]),
                "type": str(row[2] or ""),
                "nullable": not bool(row[3]),
                "primary_key": bool(row[5]),
                "description": "",
            }
            for row in info
            if row and row[1]
        ]
        if not columns:
            raise ConnectorError(f"table {table_name!r} not found or has no columns")
        return columns

    def list_foreign_keys(self, table_name: str) -> list[dict[str, str]]:
        quoted = quote_identifier(table_name, self.engine)
        _, fks = self.execute(f"PRAGMA foreign_key_list({quoted})")
        return [
            {
                "column": str(row[3]),
                "references_table": str(row[2]),
                "references_column": str(row[4]),
            }
            for row in fks
            if row and len(row) >= 5 and row[3] and row[2] and row[4]
        ]


class MySQLConnector:
    """只读 MySQL Connector：仅允许 SELECT，密码仅从环境变量读取，强制 SET SESSION TRANSACTION READ ONLY。"""

    engine = "mysql"

    def __init__(
        self,
        *,
        host: str,
        port: int,
        database: str,
        user: str,
        password_env: str,
        host_env: str = "",
        connect_timeout: int = 10,
        read_timeout: int = 30,
        charset: str = "utf8mb4",
        driver: Any = None,
    ):
        self.host = host
        self.host_env = host_env
        self.port = port
        self.database = database
        self.user = user
        self.password_env = password_env
        self.connect_timeout = connect_timeout
        self.read_timeout = read_timeout
        self.charset = charset
        self._driver = driver
        self._table_comments: dict[str, str] | None = None

    def _effective_host(self) -> str:
        if self.host_env:
            override = os.environ.get(self.host_env, "").strip()
            if override:
                return override
        if self.password_env.endswith("_PASSWORD"):
            sibling_env = self.password_env[: -len("_PASSWORD")] + "_HOST"
            override = os.environ.get(sibling_env, "").strip()
            if override:
                return override
        return self.host

    def _connect(self) -> Any:
        password = os.environ.get(self.password_env)
        if not password:
            raise ConnectorError(f"mysql_password_env_missing:{self.password_env}")
        driver = self._driver
        if driver is None:
            try:
                import pymysql as driver  # type: ignore[no-redef]
            except ImportError as exc:
                raise ConnectorError(
                    "mysql_driver_missing: install optional extra with `pip install -e \".[mysql]\"`"
                ) from exc
        try:
            return driver.connect(
                host=self._effective_host(),
                port=self.port,
                user=self.user,
                password=password,
                database=self.database,
                connect_timeout=self.connect_timeout,
                read_timeout=self.read_timeout,
                charset=self.charset,
                autocommit=True,
            )
        except Exception as exc:
            raise ConnectorError(f"mysql_connect_failed: {exc}") from exc

    def execute(self, sql: str, params: list[Any] | tuple[Any, ...] = ()) -> tuple[list[str], list[tuple]]:
        statement = _check_single_statement(sql, _MYSQL_ALLOWED)
        bound = tuple(params)
        con = self._connect()
        try:
            with con.cursor() as cursor:
                cursor.execute("SET SESSION TRANSACTION READ ONLY")
                # Close the server-side SELECT before a client socket timeout
                # can leave it consuming resources on a disconnected session.
                version = str(getattr(con, "server_version", ""))
                match = re.match(r"(\d+)\.(\d+)\.(\d+)", version)
                if match and "mariadb" not in version.lower() and tuple(map(int, match.groups())) >= (5, 7, 8):
                    budget_ms = max(1, int(self.read_timeout * 1000) - min(1000, int(self.read_timeout * 100)))
                    cursor.execute(
                        "SET SESSION max_execution_time = "
                        "CAST(LEAST(COALESCE(NULLIF(@@session.max_execution_time, 0), %s), %s) AS UNSIGNED)",
                        (budget_ms, budget_ms),
                    )
                if bound:
                    cursor.execute(_qmark_to_pyformat(statement), bound)
                else:
                    cursor.execute(statement)
                cols = [d[0] for d in cursor.description] if cursor.description else []
                rows = [tuple(row) for row in cursor.fetchall()]
        except Exception as exc:
            if isinstance(exc, ConnectorError):
                raise
            raise ConnectorError(str(exc)) from exc
        finally:
            con.close()
        return cols, rows

    def list_tables(self) -> list[str]:
        _, rows = self.execute(
            "SELECT TABLE_NAME, TABLE_COMMENT FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA = ? AND TABLE_TYPE = 'BASE TABLE' ORDER BY TABLE_NAME",
            [self.database],
        )
        comments: dict[str, str] = {}
        names: list[str] = []
        for row in rows:
            if not row or not row[0]:
                continue
            name = str(row[0])
            names.append(name)
            comments[name] = str(row[1] or "").strip() if len(row) > 1 else ""
        self._table_comments = comments
        return names

    def table_comments(self) -> dict[str, str]:
        if self._table_comments is None:
            self.list_tables()
        return dict(self._table_comments or {})

    def describe_table(self, table_name: str) -> list[dict[str, Any]]:
        if not is_safe_identifier(str(table_name or "")):
            raise ValueError(f"identifier not allowed: {table_name!r}")
        _, rows = self.execute(
            "SELECT COLUMN_NAME, DATA_TYPE, IS_NULLABLE, COLUMN_KEY, COLUMN_COMMENT "
            "FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA = ? AND TABLE_NAME = ? ORDER BY ORDINAL_POSITION",
            [self.database, table_name],
        )
        columns = [
            {
                "name": str(row[0]),
                "type": str(row[1] or ""),
                "nullable": str(row[2] or "").upper() != "NO",
                "primary_key": str(row[3] or "").upper() == "PRI",
                "description": str(row[4] or ""),
            }
            for row in rows
            if row and row[0]
        ]
        if not columns:
            raise ConnectorError(f"table {table_name!r} not found or has no columns")
        return columns

    def list_foreign_keys(self, table_name: str) -> list[dict[str, str]]:
        if not is_safe_identifier(str(table_name or "")):
            raise ValueError(f"identifier not allowed: {table_name!r}")
        _, rows = self.execute(
            "SELECT COLUMN_NAME, REFERENCED_TABLE_NAME, REFERENCED_COLUMN_NAME "
            "FROM information_schema.KEY_COLUMN_USAGE "
            "WHERE TABLE_SCHEMA = ? AND TABLE_NAME = ? AND REFERENCED_TABLE_NAME IS NOT NULL "
            "ORDER BY ORDINAL_POSITION",
            [self.database, table_name],
        )
        return [
            {
                "column": str(row[0]),
                "references_table": str(row[1]),
                "references_column": str(row[2]),
            }
            for row in rows
            if row and len(row) >= 3 and row[0] and row[1] and row[2]
        ]


def _validate_mysql_spec(spec: dict[str, Any]) -> dict[str, Any]:
    if "password" in spec and str(spec.get("password") or "").strip():
        raise ValueError("mysql configuration must use password_env, never plaintext password")
    out: dict[str, Any] = {}
    for key in ("host", "database", "user", "password_env"):
        val = spec.get(key)
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"mysql configuration requires non-empty string {key!r}")
        out[key] = val.strip()
    if not _ENV_NAME_RE.fullmatch(out["password_env"]):
        raise ValueError(f"mysql password_env must be an environment variable name: {out['password_env']!r}")
    host_env = str(spec.get("host_env") or "").strip()
    if host_env:
        if not _ENV_NAME_RE.fullmatch(host_env):
            raise ValueError(f"mysql host_env must be an environment variable name: {host_env!r}")
        out["host_env"] = host_env
    port = spec.get("port")
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        raise ValueError("mysql configuration requires integer port between 1 and 65535")
    out["port"] = port
    return out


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


def _mysql_settings(config: dict[str, Any]) -> dict[str, Any]:
    raw = (config or {}).get("mysql") or {}
    if not isinstance(raw, dict):
        raise ValueError("config.mysql must be an object")
    connect_timeout = raw.get("connect_timeout_seconds", 10)
    read_timeout = raw.get("read_timeout_seconds", 30)
    charset = str(raw.get("charset") or "utf8mb4").strip()
    for name, val in (("connect_timeout_seconds", connect_timeout), ("read_timeout_seconds", read_timeout)):
        if isinstance(val, bool) or not isinstance(val, int) or not (1 <= val <= _MYSQL_TIMEOUT_MAX):
            raise ValueError(f"config.mysql.{name} must be an integer between 1 and {_MYSQL_TIMEOUT_MAX}")
    if not charset:
        raise ValueError("config.mysql.charset must be non-empty")
    return {
        "connect_timeout_seconds": connect_timeout,
        "read_timeout_seconds": read_timeout,
        "charset": charset,
    }


def sample_distinct_values(
    connector_for: Callable[[Any], Any],
    table: Any,
    column: str,
    limit: int,
    *,
    where: str = "",
    params: list[Any] | tuple[Any, ...] = (),
    overfetch: int = 0,
) -> list[str] | None:
    """只读采样表上某列的 DISTINCT 非空字符串值；标识不合法、不在目录白名单内或读库异常返回 None。"""
    col_allowlist = {c.name for c in table.columns}
    if not is_safe_identifier(table.name) or column not in col_allowlist:
        return None
    cap = max(int(limit), 1) + max(int(overfetch), 0)
    try:
        qcol = quote_identifier(column, table.engine, allowlist=col_allowlist)
        qtbl = quote_identifier(table.name, table.engine, allowlist={table.name})
        sql = f"SELECT DISTINCT {qcol} FROM {qtbl}{where} LIMIT {cap}"
        _, rows = connector_for(table.target).execute(sql, list(params))
    except (ConnectorError, ValueError, OSError):
        return None
    return [str(row[0]) for row in rows if row and row[0] is not None]
