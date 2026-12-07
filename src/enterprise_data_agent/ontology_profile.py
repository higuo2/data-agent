# 离线候选包：扫 SQLite 表结构（相当于 INFORMATION_SCHEMA）和少量样本，写出 status=candidate 的 YAML。
# 这里只生成候选文件，不向 Agent 注册查询工具。候选边不能进聚合，除非人审 promote 把 status 改成 known。
from __future__ import annotations
import re
import sqlite3
from pathlib import Path
from typing import Any
import yaml
from .catalog import Catalog, Table

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PACK_SCHEMA = {"url": "umodel.aliyun.com", "version": "v0.1.0"}


def profile_catalog(catalog: Catalog, config: dict[str, Any]) -> list[dict[str, Any]]:
    """每个非废弃表出一份候选实体；外键出候选边；低基数文本列出候选维。"""
    sample_rows, max_labels = _profile_settings(config)
    docs: list[dict[str, Any]] = []
    for table in catalog.tables:
        if table.deprecated:
            continue
        columns, foreign_keys = _schema(table)
        labels = _sampled_labels(table, columns, sample_rows, max_labels)
        pk = next((name for name, _typ, is_pk in columns if is_pk), "")
        if pk:
            docs.append(_entity(table, pk))
        for fk in foreign_keys:
            docs.append(_link(table, fk))
        for name, values in labels.items():
            docs.append(_dimension(table, name, values))
    return docs


def write_proposals(docs: list[dict[str, Any]], dest: Path) -> list[Path]:
    root = Path(dest)
    root.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for doc in docs:
        domain = str(doc["metadata"]["domain"])
        kind = str(doc["kind"])
        name = str(doc["metadata"]["name"])
        folder = {"entity_set": "entity_set", "entity_set_link": "link", "dimension": "dimension"}[kind]
        path = root / domain / folder / f"{name}.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump(doc, allow_unicode=True, sort_keys=False), encoding="utf-8")
        paths.append(path)
    return paths


def promote_candidate(path: Path, reviewer: str, *, cardinality: str | None = None) -> dict[str, Any]:
    """人审：只有带 reviewer 才能把 candidate 升成 known。基数不自动改。"""
    who = str(reviewer or "").strip()
    if not who:
        raise ValueError("reviewer is required to promote a candidate")
    obj = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(obj, dict) or not isinstance(obj.get("spec"), dict):
        raise ValueError(f"{path}: pack object must be a mapping")
    status = str(obj["spec"].get("status") or "")
    if status != "candidate":
        raise ValueError(f"{path}: only status=candidate can be promoted")
    obj["spec"]["status"] = "known"
    if cardinality:
        obj["spec"]["cardinality"] = str(cardinality)
    metadata = obj.setdefault("metadata", {})
    if not isinstance(metadata, dict):
        raise ValueError(f"{path}: metadata must be a mapping")
    metadata["reviewed_by"] = who
    Path(path).write_text(yaml.safe_dump(obj, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return obj


def _profile_settings(config: dict[str, Any]) -> tuple[int, int]:
    raw = config.get("ontology_profile")
    if not isinstance(raw, dict):
        raise ValueError("config.ontology_profile is required")
    for key in ("sample_rows", "max_distinct_labels"):
        if key not in raw:
            raise ValueError(f"config.ontology_profile.{key} is required")
    sample_rows = int(raw["sample_rows"])
    max_labels = int(raw["max_distinct_labels"])
    if not 1 <= sample_rows <= 100:
        raise ValueError("ontology_profile.sample_rows must be between 1 and 100")
    if not 1 <= max_labels <= 50:
        raise ValueError("ontology_profile.max_distinct_labels must be between 1 and 50")
    return sample_rows, max_labels


def _schema(table: Table) -> tuple[list[tuple[str, str, bool]], list[dict[str, str]]]:
    foreign_keys = _catalog_foreign_keys(table)
    scanned = _schema_from_sqlite(table)
    if scanned is None:
        return [(c.name, c.data_type, c.primary_key) for c in table.columns], foreign_keys
    columns, scanned_keys = scanned
    return columns, scanned_keys or foreign_keys


def _catalog_foreign_keys(table: Table) -> list[dict[str, str]]:
    return [
        {
            "column": str(fk.get("column") or ""),
            "references_table": str(fk.get("references_table") or ""),
            "references_column": str(fk.get("references_column") or ""),
        }
        for fk in table.foreign_keys
        if fk.get("column") and fk.get("references_table") and fk.get("references_column")
    ]


def _schema_from_sqlite(table: Table) -> tuple[list[tuple[str, str, bool]], list[dict[str, str]]] | None:
    if not _IDENT.fullmatch(table.name):
        return None
    con = _connect(table.database_file)
    if con is None:
        return None
    try:
        info = con.execute(f'PRAGMA table_info("{table.name}")').fetchall()
        if not info:
            return None
        columns = [(str(row[1]), str(row[2] or ""), bool(row[5])) for row in info]
        fks = con.execute(f'PRAGMA foreign_key_list("{table.name}")').fetchall()
        foreign_keys = [
            {"column": str(row[3]), "references_table": str(row[2]), "references_column": str(row[4])}
            for row in fks
            if row[3] and row[2] and row[4]
        ]
        return columns, foreign_keys
    except sqlite3.Error:
        return None
    finally:
        con.close()


def _connect(path: Path) -> sqlite3.Connection | None:
    if not path.is_file() or path.stat().st_size == 0:
        return None
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=3)
        con.execute("PRAGMA query_only=ON")
        con.execute("SELECT 1 FROM sqlite_master LIMIT 1")
        return con
    except sqlite3.Error:
        return None


def _sampled_labels(
    table: Table,
    columns: list[tuple[str, str, bool]],
    sample_rows: int,
    max_labels: int,
) -> dict[str, list[str]]:
    con = _connect(table.database_file)
    if con is None or not _IDENT.fullmatch(table.name):
        return {}
    found: dict[str, list[str]] = {}
    try:
        for name, typ, is_pk in columns:
            if is_pk or not _IDENT.fullmatch(name):
                continue
            if typ and typ.casefold() not in {"text", "varchar", "char", ""}:
                continue
            rows = con.execute(
                f'SELECT DISTINCT "{name}" FROM "{table.name}" WHERE "{name}" IS NOT NULL LIMIT ?',
                (sample_rows,),
            ).fetchall()
            values = []
            for row in rows:
                text = str(row[0] if row else "").strip()
                if not text or len(text) > 32 or any(ch.isdigit() for ch in text):
                    continue
                values.append(text)
            values = list(dict.fromkeys(values))
            if 1 < len(values) <= max_labels:
                found[name] = values
    except sqlite3.Error:
        return {}
    finally:
        con.close()
    return found


def _entity(table: Table, pk: str) -> dict[str, Any]:
    name = _stem(f"{table.system_id}_{table.name}")
    return _doc(
        "entity_set",
        name,
        table.system_id,
        {
            "description": table.description or table.ref,
            "canonical_key": f"{table.ref}.{pk}",
            "status": "candidate",
            "source": "ontology_profile",
        },
    )


def _link(table: Table, fk: dict[str, str]) -> dict[str, Any]:
    dest_table = fk["references_table"]
    if "." not in dest_table:
        dest_table = f"{table.system_id}.{dest_table}"
    name = _stem(f"{table.system_id}_{table.name}_{fk['column']}")
    return _doc(
        "entity_set_link",
        name,
        table.system_id,
        {
            "from": f"{table.ref}.{fk['column']}",
            "to": f"{dest_table}.{fk['references_column']}",
            "cardinality": "one_to_many",
            "status": "candidate",
            "source": "ontology_profile",
        },
    )


def _dimension(table: Table, column: str, values: list[str]) -> dict[str, Any]:
    name = _stem(f"{table.system_id}_{table.name}_{column}")
    return _doc(
        "dimension",
        name,
        table.system_id,
        {
            "aliases": values,
            "field": f"{table.ref}.{column}",
            "status": "candidate",
            "source": "ontology_profile",
        },
    )


def _doc(kind: str, name: str, domain: str, spec: dict[str, Any]) -> dict[str, Any]:
    return {
        "kind": kind,
        "schema": dict(_PACK_SCHEMA),
        "metadata": {"name": name, "domain": domain},
        "spec": spec,
    }


def _stem(name: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in name)
    return cleaned.strip("_")[:80] or "candidate"
