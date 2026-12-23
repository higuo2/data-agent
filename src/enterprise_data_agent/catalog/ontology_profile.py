# 离线候选包：扫 SQLite 表结构（相当于 INFORMATION_SCHEMA）和少量样本，写出 status=candidate 的 YAML。
# 这里只生成候选文件，不向 Agent 注册查询工具。候选边不能进聚合，除非人审 promote 把 status 改成 known。
from __future__ import annotations
import json
import re
from pathlib import Path
from typing import Any, Callable
import yaml
from .catalog import Catalog, Table
from ..connector import ConnectorError, open_connector, open_sqlite, quote_identifier

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PACK_SCHEMA = {"url": "umodel.aliyun.com", "version": "v0.1.0"}


def _compile_regex_list(raw_list: Any, field_name: str) -> tuple[re.Pattern[str], ...]:
    if raw_list is None:
        return ()
    if not isinstance(raw_list, list):
        raise ValueError(f"{field_name} must be a list of regex strings")
    compiled: list[re.Pattern[str]] = []
    for item in raw_list:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{field_name} must contain non-empty regex strings")
        try:
            compiled.append(re.compile(item, re.I))
        except re.error as exc:
            raise ValueError(f"invalid regex in {field_name}: {item!r}") from exc
    return tuple(compiled)


def catalog_from_sources(
    sources: list[dict[str, Any]],
    catalog_out: Path,
    config: dict[str, Any],
    *,
    connector_for: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    """引擎无关只读扫库生成目录：支持 SQLite 与 MySQL，经 ReadOnlyConnector 统一自省并 Fail-Closed 校验列覆盖。"""
    if not sources:
        raise ValueError("at least one source is required")
    exclude_tables = _compile_regex_list(
        (config.get("ontology_profile") or {}).get("exclude_table_patterns"),
        "config.ontology_profile.exclude_table_patterns",
    )
    root = Path(catalog_out).resolve().parent
    open_fn = connector_for or (lambda target: open_connector(target, config))
    systems = []
    for src in sources:
        system_id = str(src.get("system_id") or "").strip()
        if not _IDENT.fullmatch(system_id):
            raise ValueError(f"system id is not an identifier: {system_id!r}")
        engine = str(src.get("engine") or "sqlite").casefold()
        entry: dict[str, Any] = {
            "system_id": system_id,
            "description": str(src.get("description") or ""),
        }
        if engine == "sqlite":
            database = src.get("database_file")
            db = Path(database).resolve()
            if not db.is_file():
                raise ValueError(f"database file not found: {database}")
            if not db.is_relative_to(root):
                raise ValueError(f"database file escapes catalog root: {database}")
            connector = open_fn(db)
            entry["database_file"] = db.relative_to(root).as_posix()
        elif engine == "mysql":
            if "password" in src and str(src.get("password") or "").strip():
                raise ValueError("mysql source must use password_env, never plaintext password")
            target = {
                "engine": "mysql",
                "system_id": system_id,
                "host": src.get("host"),
                "port": src.get("port"),
                "database": src.get("database"),
                "user": src.get("user"),
                "password_env": src.get("password_env"),
            }
            connector = open_fn(target)
            entry.update({
                "engine": "mysql",
                "host": target["host"],
                "port": target["port"],
                "database": target["database"],
                "user": target["user"],
                "password_env": target["password_env"],
            })
        else:
            raise ValueError(f"unsupported engine: {engine!r}")
        names = connector.list_tables()
        tables = []
        for name in names:
            if not _IDENT.fullmatch(name) or any(pat.search(name) for pat in exclude_tables):
                continue
            tables.append(_table_dict(connector, name))
        entry["tables"] = tables
        systems.append(entry)
    return {"dataset": "catalog-from-sources", "systems": systems}


def catalog_from_sqlite(
    databases: list[tuple[str, Path]],
    catalog_out: Path,
    config: dict[str, Any],
) -> dict[str, Any]:
    """从 sqlite_master 和 PRAGMA 写出目录。支持按配置排除技术/备份表，不写指标。"""
    if not databases:
        raise ValueError("at least one database is required")
    sources = [{"system_id": sid, "engine": "sqlite", "database_file": db} for sid, db in databases]
    result = catalog_from_sources(sources, catalog_out, config)
    result["dataset"] = "catalog-from-sqlite"
    return result


def _table_dict(connector: Any, name: str) -> dict[str, Any]:
    columns = connector.describe_table(name)
    if not columns or any(not str(c.get("name") or "").strip() for c in columns):
        raise ValueError(f"table {name} has no valid columns")
    foreign_keys = connector.list_foreign_keys(name)
    return {"name": name, "description": "", "grain": "", "columns": columns, "foreign_keys": foreign_keys}


_TIME_TYPES = {"date", "datetime", "timestamp"}
_TIME_SUFFIXES = ("_at", "_date", "_time")
_SNAPSHOT_COLS = {"as_of_date", "snapshot_date"}


def _is_time_column(name: str, typ: str) -> bool:
    folded = name.casefold()
    if typ.casefold() in _TIME_TYPES or folded in _SNAPSHOT_COLS:
        return True
    return any(folded.endswith(suffix) for suffix in _TIME_SUFFIXES)


def profile_catalog(
    catalog: Catalog,
    config: dict[str, Any],
    *,
    connector_for: Callable[[Any], Any] | None = None,
) -> list[dict[str, Any]]:
    """候选实体、边、维（含时间/快照维）、主键计数与按取值拆开的指标、同值歧义和编号形状。全部 status=candidate。"""
    settings = _profile_settings(config)
    sample_rows = settings["sample_rows"]
    max_labels = settings["max_labels"]
    open_fn = connector_for or (lambda target: open_connector(target, config))
    docs: list[dict[str, Any]] = []
    value_roles: dict[str, list[str]] = {}
    pending: list[tuple[Any, list[tuple[str, str, bool]], dict[str, list[str]]]] = []
    schemas: list[tuple[Any, list[tuple[str, str, bool]], list[dict[str, str]]]] = []
    pk_by_table: dict[str, str] = {}
    for table in catalog.tables:
        if table.deprecated:
            continue
        columns, foreign_keys = _schema(table, config, open_fn)
        pk = next((name for name, _typ, is_pk in columns if is_pk), "")
        if pk:
            pk_by_table[table.ref] = pk
        schemas.append((table, columns, foreign_keys))
    for table, columns, foreign_keys in schemas:
        labels, identifiers = _sampled_labels(
            table, columns, sample_rows, max_labels, config, settings["non_dim_patterns"], open_fn,
        )
        pk = pk_by_table.get(table.ref, "")
        if pk:
            docs.append(_entity(table, pk, columns))
            docs.append(_count_metric(table, pk))
        all_fks = list(foreign_keys) + _infer_implicit_fks(
            table, columns, foreign_keys, schemas, pk_by_table, sample_rows, config, open_fn,
        )
        for fk in all_fks:
            docs.append(_link(table, fk, pk_by_table))
            rev = _reverse_link(table, fk, pk_by_table)
            if rev is not None:
                docs.append(rev)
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
        fk_cols = {str(fk.get("column") or "") for fk in all_fks}
        for name, values in identifiers.items():
            if name in fk_cols:
                continue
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


_KIND_FOLDERS = {
    "entity_set": "entity_set",
    "entity_set_link": "link",
    "dimension": "dimension",
    "metric_set": "metric",
    "ambiguity_case": "constraint",
    "identifier_pattern": "identifier",
}


def write_proposals(docs: list[dict[str, Any]], dest: Path) -> list[Path]:
    root = Path(dest)
    root.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for doc in docs:
        domain = str(doc["metadata"]["domain"])
        kind = str(doc["kind"])
        name = str(doc["metadata"]["name"])
        folder = _KIND_FOLDERS[kind]
        path = root / domain / folder / f"{name}.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump(doc, allow_unicode=True, sort_keys=False), encoding="utf-8")
        paths.append(path)
    return paths


def promote_candidate(
    path: Path,
    reviewer: str,
    *,
    cardinality: str | None = None,
    accept_suggested: bool = False,
    dest: Path | None = None,
) -> dict[str, Any]:
    """人审：只有带 reviewer 才能把 candidate 升成 known。基数仅在显式指定或 accept_suggested 时采用。"""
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
    elif accept_suggested and obj["spec"].get("suggested_cardinality"):
        obj["spec"]["cardinality"] = str(obj["spec"]["suggested_cardinality"])
    metadata = obj.setdefault("metadata", {})
    if not isinstance(metadata, dict):
        raise ValueError(f"{path}: metadata must be a mapping")
    metadata["reviewed_by"] = who
    dumped = yaml.safe_dump(obj, allow_unicode=True, sort_keys=False)
    Path(path).write_text(dumped, encoding="utf-8")
    if dest is not None:
        domain = str(metadata.get("domain") or "shared")
        kind = str(obj.get("kind") or "")
        name = str(metadata.get("name") or Path(path).stem)
        folder = _KIND_FOLDERS.get(kind, "misc")
        target = Path(dest) / domain / folder / f"{name}.yaml"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(dumped, encoding="utf-8")
    return obj


def promote_directory(
    directory: Path,
    reviewer: str,
    *,
    cardinality: str | None = None,
    accept_suggested: bool = False,
    dest: Path | None = None,
) -> list[Path]:
    """批量升格目录下全部 status=candidate 的 YAML（跳过已是 known 的文件），可选同步归位到 dest。"""
    who = str(reviewer or "").strip()
    if not who:
        raise ValueError("reviewer is required to promote a candidate")
    promoted: list[Path] = []
    for file_path in sorted(Path(directory).rglob("*.yaml")):
        obj = yaml.safe_load(file_path.read_text(encoding="utf-8"))
        if not isinstance(obj, dict) or str((obj.get("spec") or {}).get("status") or "") != "candidate":
            continue
        promote_candidate(
            file_path, who, cardinality=cardinality, accept_suggested=accept_suggested, dest=dest,
        )
        promoted.append(file_path)
    if not promoted:
        raise ValueError(f"{directory}: no status=candidate YAML files found")
    return promoted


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
    non_dim_patterns = _compile_regex_list(
        raw.get("non_dimension_column_patterns"),
        "config.ontology_profile.non_dimension_column_patterns",
    )
    return {
        "sample_rows": sample_rows,
        "max_labels": max_labels,
        "metric_question": metric_question,
        "value_question": value_question,
        "non_dim_patterns": non_dim_patterns,
    }


def _schema(
    table: Table,
    config: dict[str, Any],
    connector_for: Callable[[Any], Any] | None = None,
) -> tuple[list[tuple[str, str, bool]], list[dict[str, str]]]:
    foreign_keys = _catalog_foreign_keys(table)
    scanned = _schema_from_connector(table, config, connector_for)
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


def _can_probe(table: Table) -> bool:
    if not _IDENT.fullmatch(table.name):
        return False
    if str(table.engine or "sqlite").casefold() == "sqlite":
        return _readable(table.database_file)
    return table.connection is not None


def _schema_from_connector(
    table: Table,
    config: dict[str, Any],
    connector_for: Callable[[Any], Any] | None = None,
) -> tuple[list[tuple[str, str, bool]], list[dict[str, str]]] | None:
    if not _can_probe(table):
        return None
    open_fn = connector_for or (lambda target: open_connector(target, config))
    try:
        connector = open_fn(table.target)
        info = connector.describe_table(table.name)
        if not info:
            return None
        columns = [(str(col["name"]), str(col.get("type") or ""), bool(col.get("primary_key"))) for col in info]
        foreign_keys = connector.list_foreign_keys(table.name)
        return columns, foreign_keys
    except (ConnectorError, ValueError, OSError):
        return None


def _readable(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0


_NUMERIC = frozenset({"integer", "int", "real", "numeric", "decimal", "float", "double"})
_ID_VALUE = re.compile(r"([A-Za-z]{1,8}[-_])\d{2,}")


def _looks_like_email(text: str) -> bool:
    local, sep, domain = text.partition("@")
    return bool(sep and local and "." in domain and " " not in text)


def _sampled_labels(
    table: Table,
    columns: list[tuple[str, str, bool]],
    sample_rows: int,
    max_labels: int,
    config: dict[str, Any],
    non_dim_patterns: tuple[re.Pattern[str], ...] = (),
    connector_for: Callable[[Any], Any] | None = None,
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """低基数非 PII 文本做维度；主/非主键带数字的稳定前缀做编号。一次抽样两用。"""
    if not _can_probe(table):
        return {}, {}
    open_fn = connector_for or (lambda target: open_connector(target, config))
    labels: dict[str, list[str]] = {}
    identifiers: dict[str, list[str]] = {}
    qtbl = quote_identifier(table.name, table.engine)
    try:
        connector = open_fn(table.target)
        for name, typ, is_pk in columns:
            if not _IDENT.fullmatch(name):
                continue
            if typ and typ.casefold() not in {"text", "varchar", "char", ""}:
                continue
            qcol = quote_identifier(name, table.engine)
            _, rows = connector.execute(
                f"SELECT DISTINCT {qcol} FROM {qtbl} WHERE {qcol} IS NOT NULL LIMIT ?",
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
            if _identifier_regex(coded):
                identifiers[name] = coded
            if is_pk:
                continue
            if any(pat.search(name) for pat in non_dim_patterns):
                continue
            if plain and any(_looks_like_email(val) for val in plain):
                continue
            if 1 < len(plain) <= max_labels:
                labels[name] = plain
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
    if fk.get("inferred"):
        spec["inferred_fk"] = True
    if pk_by_table and pk_by_table.get(dest_table) == fk["references_column"]:
        spec["suggested_cardinality"] = "one_to_one" if pk_by_table.get(table.ref) == fk["column"] else "many_to_one"
    return _doc("entity_set_link", name, table.system_id, spec)


def _reverse_link(
    table: Table, fk: dict[str, str], pk_by_table: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    """为指向父表主键的外键补一条父→子候选边（供 master_detail 使用），仍保持 status=candidate。"""
    dest_table = fk["references_table"]
    if "." not in dest_table:
        dest_table = f"{table.system_id}.{dest_table}"
    if not pk_by_table or pk_by_table.get(dest_table) != fk["references_column"]:
        return None
    parent_short = dest_table.rsplit(".", 1)[-1]
    name = _stem(f"{table.system_id}_{parent_short}_to_{table.name}")
    spec: dict[str, Any] = {
        "from": f"{dest_table}.{fk['references_column']}",
        "to": f"{table.ref}.{fk['column']}",
        "cardinality": "one_to_many",
        "status": "candidate",
        "source": "ontology_profile",
    }
    if fk.get("inferred"):
        spec["inferred_fk"] = True
    if pk_by_table.get(table.ref) == fk["column"]:
        spec["suggested_cardinality"] = "one_to_one"
    return _doc("entity_set_link", name, table.system_id, spec)


def _infer_implicit_fks(
    table: Table,
    columns: list[tuple[str, str, bool]],
    existing_fks: list[dict[str, str]],
    schemas: list[tuple[Any, list[tuple[str, str, bool]], list[dict[str, str]]]],
    pk_by_table: dict[str, str],
    sample_rows: int,
    config: dict[str, Any],
    connector_for: Callable[[Any], Any] | None = None,
) -> list[dict[str, str]]:
    """无物理 FOREIGN KEY 时，按 `<parent>_id` 命名 + 抽样值 100% 落入目标主键推断候选外键。"""
    if not _can_probe(table):
        return []
    open_fn = connector_for or (lambda target: open_connector(target, config))
    known_cols = {fk["column"] for fk in existing_fks}
    peers = [t for t, _cols, _fks in schemas if t.system_id == table.system_id and t.ref != table.ref]
    inferred: list[dict[str, str]] = []
    qtbl = quote_identifier(table.name, table.engine)
    try:
        connector = open_fn(table.target)
        for col_name, _typ, _is_pk in columns:
            if col_name in known_cols or not col_name.casefold().endswith("_id") or not _IDENT.fullmatch(col_name):
                continue
            stem = col_name[:-3].casefold()
            name_hits = [
                peer for peer in peers
                if pk_by_table.get(peer.ref) and peer.name.casefold() in {stem, f"{stem}s", f"{stem}es"}
            ]
            candidates = name_hits or [
                peer for peer in peers
                if pk_by_table.get(peer.ref) and col_name.casefold() == pk_by_table[peer.ref].casefold()
            ]
            if len(candidates) != 1:
                continue
            target = candidates[0]
            target_pk = pk_by_table[target.ref]
            if not _IDENT.fullmatch(target_pk) or not _can_probe(target):
                continue
            qcol = quote_identifier(col_name, table.engine)
            _, src_rows = connector.execute(
                f"SELECT DISTINCT {qcol} FROM {qtbl} WHERE {qcol} IS NOT NULL LIMIT ?",
                [sample_rows],
            )
            src_vals = [row[0] for row in src_rows if row and row[0] not in (None, "")]
            if not src_vals:
                continue
            target_conn = open_fn(target.target)
            placeholders = ", ".join("?" for _ in src_vals)
            qpk = quote_identifier(target_pk, target.engine)
            qtgt = quote_identifier(target.name, target.engine)
            _, matched = target_conn.execute(
                f"SELECT DISTINCT {qpk} FROM {qtgt} WHERE {qpk} IN ({placeholders})",
                src_vals,
            )
            if len(matched) == len(src_vals):
                inferred.append({
                    "column": col_name,
                    "references_table": target.name,
                    "references_column": target_pk,
                    "inferred": True,
                })
    except (ConnectorError, ValueError, OSError):
        return []
    return inferred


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


def _schema_context(catalog: Catalog | None) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    if catalog is None:
        return {}, {}, {}
    sys_desc = {str(s.get("system_id") or ""): str(s.get("description") or "") for s in catalog.systems}
    tbl_desc = {t.ref: str(t.description or "") for t in catalog.tables}
    col_desc = {f"{t.ref}.{c.name}": str(c.description or "") for t in catalog.tables for c in t.columns}
    return sys_desc, tbl_desc, col_desc


def enrich_proposals(
    docs: list[dict[str, Any]],
    complete_fn: Any,
    *,
    batch_size: int = 12,
    catalog: Catalog | None = None,
) -> list[dict[str, Any]]:
    """离线分批调用 LLM 为 candidate 指标/维度/实体/关联起草中文业务名词 aliases、display_name 与 description。
    绝不修改 status（保持 candidate）、物理列或过滤口径；单批解析失败不影响其余批次。"""
    targets = [
        doc for doc in docs
        if doc.get("kind") in {"metric_set", "dimension", "entity_set", "entity_set_link"}
        and str((doc.get("spec") or {}).get("status") or "").casefold() == "candidate"
    ]
    if not targets:
        return docs
    sys_desc, tbl_desc, col_desc = _schema_context(catalog)
    step = max(1, int(batch_size))
    system_prompt = (
        "Return ONLY a valid JSON object mapping each candidate 'name' to "
        '{"aliases": ["3-5 concise Simplified Chinese business noun aliases"], '
        '"display_name": "short Chinese entity noun (for entity_set only)", '
        '"value_labels": {"RAW_ENUM_CODE": ["Chinese label synonyms"] (for dimension with English/code values only)}, '
        '"description": "concise Simplified Chinese meaning"}. '
        "Use the provided table_description/column_description context. "
        "For entity_set_link, aliases MUST be short Chinese nouns naming the target table/detail "
        "(e.g. target entity/document noun), NEVER technical suffixes like '链接', '关系', '关联', or 'ID'. "
        "Output short noun-level aliases only; never invent SQL, markdown prose, or question sentences."
    )
    for start in range(0, len(targets), step):
        batch = targets[start : start + step]
        summary = []
        for doc in batch:
            spec = doc.get("spec") or {}
            domain = str(doc["metadata"]["domain"])
            ref = str(spec.get("model") or spec.get("field") or spec.get("canonical_key") or "")
            tbl_ref = ref if ref in tbl_desc else ref.rpartition(".")[0]
            item: dict[str, Any] = {
                "name": doc["metadata"]["name"],
                "kind": doc["kind"],
                "system_description": sys_desc.get(domain, ""),
                "table_description": tbl_desc.get(tbl_ref, ""),
                "column_description": col_desc.get(ref, ""),
                "model": ref or spec.get("from"),
                "aliases": spec.get("aliases") or [],
            }
            if doc["kind"] == "metric_set":
                item["aggregation"] = spec.get("aggregation")
                item["measure"] = spec.get("measure")
                item["filters"] = spec.get("filters")
            elif doc["kind"] == "entity_set_link":
                to_ref = str(spec.get("to") or "")
                item["from"] = spec.get("from")
                item["to"] = to_ref
                item["target_table_description"] = tbl_desc.get(to_ref.rpartition(".")[0], "")
            summary.append(item)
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
            if doc["kind"] == "entity_set":
                display = str(suggestion.get("display_name") or "").strip()
                if display and not spec.get("display_name"):
                    spec["display_name"] = display
                    doc["metadata"]["display_name"] = display
            else:
                existing = [str(a) for a in spec.get("aliases") or [] if str(a).strip()]
                extra = [str(a).strip() for a in suggestion.get("aliases") or [] if str(a).strip()]
                if extra:
                    spec["aliases"] = list(dict.fromkeys([*existing, *extra]))
                if doc["kind"] == "dimension" and isinstance(suggestion.get("value_labels"), dict):
                    cleaned_vl = {
                        str(k).strip(): [str(v).strip() for v in vals if str(v).strip()]
                        for k, vals in suggestion["value_labels"].items()
                        if str(k).strip() and isinstance(vals, list) and any(str(v).strip() for v in vals)
                    }
                    if cleaned_vl:
                        spec["value_labels"] = cleaned_vl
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
