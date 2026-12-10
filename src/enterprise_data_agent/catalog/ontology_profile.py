# 离线候选包：扫 SQLite 表结构（相当于 INFORMATION_SCHEMA）和少量样本，写出 status=candidate 的 YAML。
# 这里只生成候选文件，不向 Agent 注册查询工具。候选边不能进聚合，除非人审 promote 把 status 改成 known。
from __future__ import annotations
import json
import re
from pathlib import Path
from typing import Any
import yaml
from .catalog import Catalog, Table
from ..connector import ConnectorError, open_sqlite

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PACK_SCHEMA = {"url": "umodel.aliyun.com", "version": "v0.1.0"}


def catalog_from_sqlite(
    databases: list[tuple[str, Path]],
    catalog_out: Path,
    config: dict[str, Any],
) -> dict[str, Any]:
    """从 sqlite_master 和 PRAGMA 写出目录。不写表说明，也不写指标。"""
    if not databases:
        raise ValueError("at least one database is required")
    root = Path(catalog_out).resolve().parent
    systems = []
    for system_id, database in databases:
        if not _IDENT.fullmatch(system_id):
            raise ValueError(f"system id is not an identifier: {system_id!r}")
        db = Path(database).resolve()
        if not db.is_file():
            raise ValueError(f"database file not found: {database}")
        if not db.is_relative_to(root):
            raise ValueError(f"database file escapes catalog root: {database}")
        connector = open_sqlite(db, config)
        _, names = connector.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
        tables = []
        for row in names:
            name = str(row[0] if row else "")
            if not _IDENT.fullmatch(name):
                continue
            tables.append(_table_dict(connector, name))
        systems.append({
            "system_id": system_id,
            "description": "",
            "database_file": db.relative_to(root).as_posix(),
            "tables": tables,
        })
    return {"dataset": "catalog-from-sqlite", "systems": systems}


def _table_dict(connector: Any, name: str) -> dict[str, Any]:
    _, info = connector.execute(f'PRAGMA table_info("{name}")')
    columns = [
        {
            "name": str(row[1]),
            "type": str(row[2] or ""),
            "nullable": not bool(row[3]),
            "primary_key": bool(row[5]),
            "description": "",
        }
        for row in info
        if row[1]
    ]
    if not columns:
        raise ValueError(f"table {name} has no columns")
    _, fks = connector.execute(f'PRAGMA foreign_key_list("{name}")')
    foreign_keys = [
        {"column": str(row[3]), "references_table": str(row[2]), "references_column": str(row[4])}
        for row in fks
        if row[3] and row[2] and row[4]
    ]
    return {"name": name, "description": "", "grain": "", "columns": columns, "foreign_keys": foreign_keys}


_TIME_TYPES = {"date", "datetime", "timestamp"}
_TIME_SUFFIXES = ("_at", "_date", "_time")
_SNAPSHOT_COLS = {"as_of_date", "snapshot_date"}


def _is_time_column(name: str, typ: str) -> bool:
    folded = name.casefold()
    if typ.casefold() in _TIME_TYPES or folded in _SNAPSHOT_COLS:
        return True
    return any(folded.endswith(suffix) for suffix in _TIME_SUFFIXES)


def profile_catalog(catalog: Catalog, config: dict[str, Any]) -> list[dict[str, Any]]:
    """候选实体、边、维（含时间/快照维）、主键计数与按取值拆开的指标、同值歧义和编号形状。全部 status=candidate。"""
    settings = _profile_settings(config)
    sample_rows = settings["sample_rows"]
    max_labels = settings["max_labels"]
    docs: list[dict[str, Any]] = []
    value_roles: dict[str, list[str]] = {}
    pending: list[tuple[Any, list[tuple[str, str, bool]], dict[str, list[str]]]] = []
    schemas: list[tuple[Any, list[tuple[str, str, bool]], list[dict[str, str]]]] = []
    pk_by_table: dict[str, str] = {}
    for table in catalog.tables:
        if table.deprecated:
            continue
        columns, foreign_keys = _schema(table, config)
        pk = next((name for name, _typ, is_pk in columns if is_pk), "")
        if pk:
            pk_by_table[table.ref] = pk
        schemas.append((table, columns, foreign_keys))
    for table, columns, foreign_keys in schemas:
        labels, identifiers = _sampled_labels(table, columns, sample_rows, max_labels, config)
        pk = pk_by_table.get(table.ref, "")
        if pk:
            docs.append(_entity(table, pk, columns))
            docs.append(_count_metric(table, pk))
        for fk in foreign_keys:
            docs.append(_link(table, fk, pk_by_table))
        emitted_dims: set[str] = set()
        for name, values in labels.items():
            doc = _dimension(table, name, values)
            docs.append(doc)
            emitted_dims.add(name)
            for value in values:
                value_roles.setdefault(value, []).append(str(doc["metadata"]["name"]))
        for col_name, col_type, is_pk in columns:
            if is_pk or col_name in emitted_dims or not _is_time_column(col_name, col_type):
                continue
            docs.append(_time_dimension(table, col_name))
        pending.append((table, columns, labels))
        for name, values in identifiers.items():
            pattern = _identifier_regex(values)
            if pattern:
                docs.append(_identifier(table, name, pattern))
    shared = {
        value for value, roles in value_roles.items()
        if len(dict.fromkeys(roles)) > 1
    }
    for table, columns, labels in pending:
        # 同一个值出现在两列里是角色歧义，不当成指标口径。
        private = {
            name: values for name, values in labels.items()
            if not any(value in shared for value in values)
        }
        docs.extend(_metric_drafts(table, columns, private, settings["metric_question"]))
    for value, roles in value_roles.items():
        unique = list(dict.fromkeys(roles))
        if len(unique) > 1:
            docs.append(_value_ambiguity(value, unique, settings["value_question"]))
    return docs


def write_proposals(docs: list[dict[str, Any]], dest: Path) -> list[Path]:
    root = Path(dest)
    root.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for doc in docs:
        domain = str(doc["metadata"]["domain"])
        kind = str(doc["kind"])
        name = str(doc["metadata"]["name"])
        folder = {
            "entity_set": "entity_set",
            "entity_set_link": "link",
            "dimension": "dimension",
            "metric_set": "metric",
            "ambiguity_case": "constraint",
            "identifier_pattern": "identifier",
        }[kind]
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


def _profile_settings(config: dict[str, Any]) -> dict[str, Any]:
    raw = config.get("ontology_profile")
    if not isinstance(raw, dict):
        raise ValueError("config.ontology_profile is required")
    for key in (
        "sample_rows", "sample_rows_max", "max_distinct_labels", "max_distinct_labels_max",
        "metric_question", "value_question",
    ):
        if key not in raw:
            raise ValueError(f"config.ontology_profile.{key} is required")
    sample_rows = int(raw["sample_rows"])
    sample_max = int(raw["sample_rows_max"])
    max_labels = int(raw["max_distinct_labels"])
    label_max = int(raw["max_distinct_labels_max"])
    metric_question = str(raw["metric_question"] or "").strip()
    value_question = str(raw["value_question"] or "").strip()
    if sample_max < 1 or not 1 <= sample_rows <= sample_max:
        raise ValueError("ontology_profile.sample_rows must be between 1 and sample_rows_max")
    if label_max < 1 or not 1 <= max_labels <= label_max:
        raise ValueError("ontology_profile.max_distinct_labels must be between 1 and max_distinct_labels_max")
    if "{term}" not in metric_question or "{value}" not in value_question:
        raise ValueError("ontology_profile questions must keep their {term} and {value} placeholders")
    return {
        "sample_rows": sample_rows,
        "max_labels": max_labels,
        "metric_question": metric_question,
        "value_question": value_question,
    }


def _schema(table: Table, config: dict[str, Any]) -> tuple[list[tuple[str, str, bool]], list[dict[str, str]]]:
    foreign_keys = _catalog_foreign_keys(table)
    scanned = _schema_from_sqlite(table, config)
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


def _schema_from_sqlite(
    table: Table, config: dict[str, Any],
) -> tuple[list[tuple[str, str, bool]], list[dict[str, str]]] | None:
    if not _IDENT.fullmatch(table.name) or not _readable(table.database_file):
        return None
    try:
        connector = open_sqlite(table.database_file, config)
        _, info = connector.execute(f'PRAGMA table_info("{table.name}")')
        if not info:
            return None
        columns = [(str(row[1]), str(row[2] or ""), bool(row[5])) for row in info]
        _, fks = connector.execute(f'PRAGMA foreign_key_list("{table.name}")')
        foreign_keys = [
            {"column": str(row[3]), "references_table": str(row[2]), "references_column": str(row[4])}
            for row in fks
            if row[3] and row[2] and row[4]
        ]
        return columns, foreign_keys
    except (ConnectorError, ValueError, OSError):
        return None


def _readable(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0


_NUMERIC = frozenset({"integer", "int", "real", "numeric", "decimal", "float", "double"})
_ID_VALUE = re.compile(r"([A-Za-z]{1,8}[-_])\d{2,}")


def _sampled_labels(
    table: Table,
    columns: list[tuple[str, str, bool]],
    sample_rows: int,
    max_labels: int,
    config: dict[str, Any],
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """低基数文本做维度；带数字的稳定前缀做编号。一次抽样两用。"""
    if not _IDENT.fullmatch(table.name) or not _readable(table.database_file):
        return {}, {}
    labels: dict[str, list[str]] = {}
    identifiers: dict[str, list[str]] = {}
    try:
        connector = open_sqlite(table.database_file, config)
        for name, typ, is_pk in columns:
            if is_pk or not _IDENT.fullmatch(name):
                continue
            if typ and typ.casefold() not in {"text", "varchar", "char", ""}:
                continue
            _, rows = connector.execute(
                f'SELECT DISTINCT "{name}" FROM "{table.name}" WHERE "{name}" IS NOT NULL LIMIT ?',
                [sample_rows],
            )
            plain: list[str] = []
            coded: list[str] = []
            for row in rows:
                text = str(row[0] if row else "").strip()
                if not text or len(text) > 32 or "'" in text:
                    continue
                if any(ch.isdigit() for ch in text):
                    coded.append(text)
                else:
                    plain.append(text)
            plain = list(dict.fromkeys(plain))
            coded = list(dict.fromkeys(coded))
            if 1 < len(plain) <= max_labels:
                labels[name] = plain
            if _identifier_regex(coded):
                identifiers[name] = coded
    except (ConnectorError, ValueError, OSError):
        return {}, {}
    return labels, identifiers


def _identifier_regex(values: list[str]) -> str | None:
    if len(values) < 2:
        return None
    prefixes = []
    for value in values:
        matched = _ID_VALUE.fullmatch(value)
        if matched is None:
            return None
        prefixes.append(matched.group(1))
    if len(set(prefixes)) != 1:
        return None
    prefix = re.escape(prefixes[0])
    return f"(?<![A-Za-z0-9_-]){prefix}\\d+(?![A-Za-z0-9_-])"


def _entity(table: Table, pk: str, columns: list[tuple[str, str, bool]] | None = None) -> dict[str, Any]:
    name = _stem(f"{table.system_id}_{table.name}")
    attrs = [col_name for col_name, _typ, is_pk in (columns or []) if not is_pk]
    spec: dict[str, Any] = {
        "description": table.description or table.ref,
        "canonical_key": f"{table.ref}.{pk}",
        "status": "candidate",
        "source": "ontology_profile",
    }
    if attrs:
        spec["attributes"] = attrs
    return _doc("entity_set", name, table.system_id, spec)


def _count_metric(table: Table, pk: str) -> dict[str, Any]:
    """为带主键的业务表起草通用 count_distinct 候选计数指标。"""
    name = _stem(f"{table.system_id}_{table.name}_count")
    return _doc(
        "metric_set",
        name,
        table.system_id,
        {
            "aliases": [f"{table.name}_count"],
            "model": table.ref,
            "measure": pk,
            "aggregation": "count_distinct",
            "grain": table.grain or f"one row per {table.name}",
            "status": "candidate",
            "source": "ontology_profile",
        },
    )


def _time_dimension(table: Table, column: str) -> dict[str, Any]:
    name = _stem(f"{table.system_id}_{table.name}_{column}")
    role_key = "snapshot_role" if column.casefold() in _SNAPSHOT_COLS else "time_role"
    return _doc(
        "dimension",
        name,
        table.system_id,
        {
            "aliases": [column],
            "field": f"{table.ref}.{column}",
            role_key: True,
            "status": "candidate",
            "source": "ontology_profile",
        },
    )


def _link(table: Table, fk: dict[str, str], pk_by_table: dict[str, str] | None = None) -> dict[str, Any]:
    dest_table = fk["references_table"]
    if "." not in dest_table:
        dest_table = f"{table.system_id}.{dest_table}"
    name = _stem(f"{table.system_id}_{table.name}_{fk['column']}")
    spec: dict[str, Any] = {
        "from": f"{table.ref}.{fk['column']}",
        "to": f"{dest_table}.{fk['references_column']}",
        "cardinality": "one_to_many",
        "status": "candidate",
        "source": "ontology_profile",
    }
    if pk_by_table and pk_by_table.get(dest_table) == fk["references_column"]:
        spec["suggested_cardinality"] = "many_to_one"
    return _doc("entity_set_link", name, table.system_id, spec)


def _metric_drafts(
    table: Table,
    columns: list[tuple[str, str, bool]],
    labels: dict[str, list[str]],
    metric_question: str,
) -> list[dict[str, Any]]:
    """每个数值列配每个少取值文本列的每个值，各写一份候选指标。不挑哪个值才算数。"""
    numeric = [name for name, typ, is_pk in columns if not is_pk and typ.casefold() in _NUMERIC]
    drafts: list[dict[str, Any]] = []
    for measure in numeric:
        grouped: list[tuple[str, str]] = []
        for filter_column, values in labels.items():
            if filter_column == measure:
                continue
            for value in values:
                name = _stem(f"{table.system_id}_{table.name}_{measure}_{filter_column}_{value}")
                drafts.append(_doc(
                    "metric_set",
                    name,
                    table.system_id,
                    {
                        "aliases": [value],
                        "model": table.ref,
                        "measure": measure,
                        "aggregation": "sum",
                        "grain": table.grain or f"one row per {table.name}",
                        "filters": [f"{filter_column}='{value}'"],
                        "status": "candidate",
                        "source": "ontology_profile",
                    },
                ))
                grouped.append((name, value))
        if len(grouped) > 1:
            drafts.append(_doc(
                "ambiguity_case",
                _stem(f"{table.system_id}_{table.name}_{measure}"),
                table.system_id,
                {
                    "term": measure,
                    "candidate_metrics": [name for name, _value in grouped],
                    "disambiguating_terms": [value for _name, value in grouped],
                    "clarification_question": metric_question,
                    "status": "candidate",
                    "source": "ontology_profile",
                },
            ))
    return drafts


def _value_ambiguity(value: str, roles: list[str], value_question: str) -> dict[str, Any]:
    return _doc(
        "ambiguity_case",
        _stem(f"value_{value}"),
        roles[0].split("_", 1)[0],
        {
            "value": value,
            "candidate_roles": roles,
            "clarification_question": value_question,
            "status": "candidate",
            "source": "ontology_profile",
        },
    )


def _identifier(table: Table, column: str, pattern: str) -> dict[str, Any]:
    return _doc(
        "identifier_pattern",
        _stem(f"{table.system_id}_{table.name}_{column}"),
        table.system_id,
        {
            "regex": pattern,
            "entity_type": table.name,
            "table": table.ref,
            "column": column,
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
            "aliases": list(dict.fromkeys([column, *values])),
            "field": f"{table.ref}.{column}",
            "status": "candidate",
            "source": "ontology_profile",
        },
    )


def enrich_proposals(
    docs: list[dict[str, Any]],
    complete_fn: Any,
    *,
    batch_size: int = 12,
) -> list[dict[str, Any]]:
    """离线分批调用 LLM 为 candidate 指标与维度起草中英文 aliases 和 description。
    绝不修改 status（保持 candidate）、物理列或过滤口径；单批解析失败不影响其余批次。"""
    targets = [
        doc for doc in docs
        if doc.get("kind") in {"metric_set", "dimension"}
        and str((doc.get("spec") or {}).get("status") or "").casefold() == "candidate"
    ]
    if not targets:
        return docs
    step = max(1, int(batch_size))
    system_prompt = (
        "Return ONLY a valid JSON object mapping each candidate 'name' to "
        '{"aliases": ["short noun aliases in Chinese/English"], "description": "concise meaning"}. '
        "Use noun-level aliases only; never invent SQL, markdown prose, or question sentences."
    )
    for start in range(0, len(targets), step):
        batch = targets[start : start + step]
        summary = [
            {
                "name": doc["metadata"]["name"],
                "kind": doc["kind"],
                "model": (doc.get("spec") or {}).get("model") or (doc.get("spec") or {}).get("field"),
                "aggregation": (doc.get("spec") or {}).get("aggregation"),
                "measure": (doc.get("spec") or {}).get("measure"),
                "filters": (doc.get("spec") or {}).get("filters"),
                "aliases": (doc.get("spec") or {}).get("aliases") or [],
            }
            for doc in batch
        ]
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": json.dumps(summary, ensure_ascii=False)},
        ]
        try:
            payload = complete_fn(messages)
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        for doc in batch:
            name = str(doc["metadata"]["name"])
            suggestion = payload.get(name)
            if not isinstance(suggestion, dict):
                continue
            spec = doc["spec"]
            existing = [str(a) for a in spec.get("aliases") or [] if str(a).strip()]
            extra = [str(a).strip() for a in suggestion.get("aliases") or [] if str(a).strip()]
            if extra:
                spec["aliases"] = list(dict.fromkeys([*existing, *extra]))
            desc = str(suggestion.get("description") or "").strip()
            if desc and not spec.get("description"):
                spec["description"] = desc
            spec["status"] = "candidate"
    return docs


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
