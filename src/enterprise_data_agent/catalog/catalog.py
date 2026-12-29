# 目录加载：把目录和语义模型读成系统、表、列、外键；可选合并 UModel YAML pack。支持 SQLite 与 MySQL 只读源。
from __future__ import annotations
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from ..connector import ConnectorError, _validate_mysql_spec, is_safe_identifier, quote_identifier

_SUPPORTED_ENGINES = frozenset({"sqlite", "mysql"})


def load_config(path: Path) -> dict[str, Any]:
    """加载 JSON 配置并校验顶层为对象。"""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"config must be a JSON object: {path}")
    return raw


@dataclass(frozen=True)
class Column:
    name: str
    data_type: str
    description: str = ""
    primary_key: bool = False


@dataclass(frozen=True)
class Table:
    system_id: str
    database_file: Path
    name: str
    description: str
    grain: str
    columns: tuple[Column, ...]
    foreign_keys: tuple[dict[str, Any], ...]
    domain: str = ""
    deprecated: bool = False
    engine: str = "sqlite"
    connection: dict[str, Any] | None = None

    @property
    def ref(self) -> str:
        return f"{self.system_id}.{self.name}"

    @property
    def target(self) -> Any:
        """统一连接目标：SQLite 返回 database_file Path（兼容旧调用），MySQL 返回只读连接规格 dict。"""
        if str(self.engine or "sqlite").casefold() != "sqlite" and self.connection is not None:
            return self.connection
        return self.database_file


@dataclass
class Catalog:
    systems: list[dict[str, Any]]
    tables: list[Table]
    ontology: dict[str, Any]
    root: Path

    def engine_for_system(self, system_id: str) -> str:
        for system in self.systems:
            if str(system.get("system_id") or "") == str(system_id or ""):
                return str(system.get("engine") or "sqlite").casefold()
        for table in self.tables:
            if table.system_id == str(system_id or ""):
                return str(table.engine or "sqlite").casefold()
        return "sqlite"

    @classmethod
    def load(
        cls,
        catalog_path: Path,
        umodel_pack: Path | None = None,
        ontology_path: Path | None = None,
        *,
        require_ontology: bool = True,
    ) -> "Catalog":
        raw = json.loads(catalog_path.read_text(encoding="utf-8"))
        if require_ontology and umodel_pack is None and ontology_path is None:
            raise ValueError("umodel pack or ontology is required")
        if ontology_path is not None:
            ontology = json.loads(ontology_path.read_text(encoding="utf-8"))
        else:
            ontology = {key: [] for key in (
                "canonical_entities", "relationships", "metrics", "dimensions",
                "ambiguity_cases", "identifier_patterns",
            )}
        if umodel_pack is not None:
            from .umodel import load_pack, merge_ontology
            ontology = merge_ontology(ontology, load_pack(umodel_pack))
        root = catalog_path.resolve().parent
        systems = raw.get("systems")
        if not isinstance(systems, list) or not systems:
            raise ValueError("catalog must contain a non-empty systems array")
        tables: list[Table] = []
        for system in systems:
            sid = _required_string(system, "system_id")
            engine = str(system.get("engine") or "sqlite").casefold()
            if engine not in _SUPPORTED_ENGINES:
                raise ValueError(f"unsupported engine for system {sid}: {engine!r}")
            connection: dict[str, Any] | None = None
            if engine == "sqlite":
                rel_db = _required_string(system, "database_file")
                db_path = (root / rel_db).resolve()
                if not db_path.is_relative_to(root.resolve()):
                    raise ValueError(f"database file escapes fixture root: {rel_db}")
            else:
                conn_raw = system.get("connection") if isinstance(system.get("connection"), dict) else system
                validated = _validate_mysql_spec(conn_raw)
                connection = {"engine": "mysql", "system_id": sid, **validated}
                db_path = (root / f"{sid}.mysql").resolve()
            for item in system.get("tables", []):
                name = _required_string(item, "name")
                columns = tuple(
                    Column(
                        name=_required_string(c, "name"),
                        data_type=str(c.get("type") or ""),
                        description=str(c.get("description") or ""),
                        primary_key=bool(c.get("primary_key")),
                    ) for c in item.get("columns", [])
                )
                if not columns:
                    raise ValueError(f"table {sid}.{name} has no columns")
                tables.append(Table(
                    system_id=sid,
                    database_file=db_path,
                    name=name,
                    description=str(item.get("description") or ""),
                    grain=str(item.get("grain") or ""),
                    columns=columns,
                    foreign_keys=tuple(item.get("foreign_keys") or []),
                    domain=str(item.get("domain") or system.get("domain") or ""),
                    deprecated=bool(item.get("deprecated")),
                    engine=engine,
                    connection=connection,
                ))
        return cls(systems=systems, tables=tables, ontology=ontology, root=root.resolve())


def resolve_identifier_table(item: dict[str, Any]) -> str:
    """将 identifier_pattern 里的 table 规范化为 system.table。"""
    table = str(item.get("table") or "")
    if table and "." not in table:
        table = f"{item.get('system_id', '')}.{table}".strip(".")
    return table


def sample_distinct_values(
    connector_for: Callable[[Any], Any],
    table: Table,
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


def _required_string(obj: dict[str, Any], key: str) -> str:
    value = obj.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"missing required string: {key}")
    return value.strip()
