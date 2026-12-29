"""Read-only catalog ingestion from SQLite/MySQL sources, external CSV data dictionaries, and LLM table descriptions."""
from __future__ import annotations
import csv
import json
import re
from pathlib import Path
from typing import Any, Callable
from ..connector import is_safe_identifier, is_strict_identifier, open_connector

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


def _clean_doc_text(value: Any) -> str:
    return " ".join(str(value or "").split()).strip()


def _read_csv_rows(path: Path) -> list[dict[str, str]]:
    """读取外部数据字典 CSV：优先 utf-8-sig，兼容含 Windows-1252 / latin-1 字符的 BIRD 字典文件。"""
    last_err: Exception | None = None
    for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            text = path.read_text(encoding=encoding)
            reader = csv.DictReader(text.splitlines())
            rows: list[dict[str, str]] = []
            for raw in reader:
                if not raw:
                    continue
                cleaned = {
                    str(k).strip().casefold(): _clean_doc_text(v)
                    for k, v in raw.items()
                    if k is not None
                }
                if any(cleaned.values()):
                    rows.append(cleaned)
            return rows
        except UnicodeDecodeError as exc:
            last_err = exc
            continue
    if last_err is not None:
        raise ValueError(f"failed to decode descriptions CSV {path}: {last_err}") from last_err
    return []


def _format_dict_column_desc(row: dict[str, str], orig_col: str) -> str:
    """将 BIRD 格式或通用列注释格式的语义名、列描述与值说明拼为紧凑单行描述（自动去重）。"""
    parts: list[str] = []
    semantic_name = row.get("column_name") or row.get("display_name") or ""
    if semantic_name and semantic_name.casefold() != orig_col.casefold():
        parts.append(semantic_name)
    desc = row.get("column_description") or row.get("description") or row.get("comment") or ""
    if desc and desc.casefold() not in {p.casefold() for p in parts}:
        parts.append(desc)
    val_desc = row.get("value_description") or row.get("values") or ""
    if val_desc and val_desc.casefold() not in {p.casefold() for p in parts}:
        parts.append(f"Values: {val_desc}")
    return "; ".join(parts)


def load_column_descriptions(path: Path) -> dict[str, dict[str, Any]]:
    """加载外部数据字典 CSV（单个汇总 CSV 或目录，兼容 BIRD database_description/*.csv 与通用列注释表）。

    返回按表名（casefold）索引的字典：
      {table_key: {"description": str, "grain": str, "columns": {col_key: str}}}
    """
    src = Path(path)
    if not src.exists():
        raise ValueError(f"descriptions path not found: {path}")
    csv_files = [src] if src.is_file() else sorted(p for p in src.glob("*.csv") if p.is_file())
    if not csv_files:
        raise ValueError(f"no CSV files found under descriptions path: {path}")

    out: dict[str, dict[str, Any]] = {}

    def _bucket(tname: str) -> dict[str, Any]:
        key = tname.strip().casefold()
        return out.setdefault(key, {"description": "", "grain": "", "columns": {}})

    for csv_path in csv_files:
        rows = _read_csv_rows(csv_path)
        if not rows:
            continue
        headers = set(rows[0].keys())
        has_table_col = bool(headers & {"table_name", "table"})
        is_tables_meta = csv_path.stem.casefold() in {"tables", "_tables", "table_descriptions"}
        if has_table_col and (is_tables_meta or not (headers & {"original_column_name", "column_name", "column"})):
            for row in rows:
                tname = row.get("table_name") or row.get("table") or ""
                if not tname:
                    continue
                bucket = _bucket(tname)
                tdesc = row.get("table_description") or row.get("description") or row.get("comment") or ""
                if tdesc:
                    bucket["description"] = tdesc
                grain = row.get("grain") or ""
                if grain:
                    bucket["grain"] = grain
            continue
        for row in rows:
            tname = (row.get("table_name") or row.get("table") or "") if has_table_col else csv_path.stem
            if not tname:
                continue
            bucket = _bucket(tname)
            tdesc = row.get("table_description") or ""
            if tdesc and not bucket["description"]:
                bucket["description"] = tdesc
            grain = row.get("grain") or ""
            if grain and not bucket["grain"]:
                bucket["grain"] = grain
            orig_col = row.get("original_column_name") or row.get("column") or row.get("column_name") or ""
            if not orig_col:
                continue
            col_desc = _format_dict_column_desc(row, orig_col)
            if col_desc:
                bucket["columns"][orig_col.casefold()] = col_desc
    return out


def _resolve_system_descriptions(
    system_id: str,
    src_desc: Any,
    global_descriptions: Path | dict[str, Path] | None,
) -> dict[str, dict[str, Any]]:
    if src_desc:
        return load_column_descriptions(Path(src_desc))
    if isinstance(global_descriptions, dict):
        chosen = global_descriptions.get(system_id) or global_descriptions.get("*")
        if not chosen:
            return {}
        base = Path(chosen)
        if not base.exists():
            raise ValueError(f"descriptions path not found: {base}")
        sub = base / system_id
        return load_column_descriptions(sub if sub.is_dir() else base)
    if global_descriptions is not None:
        base = Path(global_descriptions)
        if not base.exists():
            raise ValueError(f"descriptions path not found: {base}")
        sub = base / system_id
        if sub.is_dir():
            return load_column_descriptions(sub)
        return load_column_descriptions(base)
    return {}


def catalog_from_sources(
    sources: list[dict[str, Any]],
    catalog_out: Path,
    config: dict[str, Any],
    *,
    connector_for: Callable[[Any], Any] | None = None,
    descriptions_dir: Path | dict[str, Path] | None = None,
) -> dict[str, Any]:
    """引擎无关只读扫库生成目录：支持 SQLite 与 MySQL，经 ReadOnlyConnector 统一自省并合并原生注释与外部数据字典 CSV。"""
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
        if not is_strict_identifier(system_id):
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
        sys_dict = _resolve_system_descriptions(system_id, src.get("descriptions_dir"), descriptions_dir)
        names = connector.list_tables()
        comments_fn = getattr(connector, "table_comments", None)
        db_table_comments: dict[str, str] = comments_fn() if callable(comments_fn) else {}
        tables = []
        for name in names:
            if not is_safe_identifier(name) or any(pat.search(name) for pat in exclude_tables):
                continue
            tmeta = sys_dict.get(name.casefold()) or {}
            tdesc = str(tmeta.get("description") or "").strip() or str(db_table_comments.get(name) or "").strip()
            tgrain = str(tmeta.get("grain") or "").strip()
            col_descs = tmeta.get("columns") if isinstance(tmeta.get("columns"), dict) else None
            tables.append(_table_dict(
                connector, name,
                table_description=tdesc,
                table_grain=tgrain,
                column_descriptions=col_descs,
            ))
        entry["tables"] = tables
        systems.append(entry)
    return {"dataset": "catalog-from-sources", "systems": systems}


def catalog_from_sqlite(
    databases: list[tuple[str, Path]],
    catalog_out: Path,
    config: dict[str, Any],
    *,
    descriptions_dir: Path | dict[str, Path] | None = None,
) -> dict[str, Any]:
    """从 sqlite_master 和 PRAGMA 写出目录。支持按配置排除技术/备份表与合并外部数据字典，不写指标。"""
    if not databases:
        raise ValueError("at least one database is required")
    sources = [{"system_id": sid, "engine": "sqlite", "database_file": db} for sid, db in databases]
    result = catalog_from_sources(sources, catalog_out, config, descriptions_dir=descriptions_dir)
    result["dataset"] = "catalog-from-sqlite"
    return result


def _synthesize_table_description(
    name: str,
    columns: list[dict[str, Any]],
    foreign_keys: list[dict[str, str]],
) -> str:
    """当源库无 TABLE_COMMENT 且外部字典无 tables.csv 时，从列描述与外键确定性归纳兜底表描述（零 LLM 依赖）。"""
    col_bits: list[str] = []
    for col in columns:
        raw = _clean_doc_text(col.get("description"))
        if not raw:
            continue
        # 只取列描述的主语义短语（去掉过长的 Values 枚举列表），避免表描述冗余。
        head = raw.split("; Values:", 1)[0].split("Values:", 1)[0].strip(" ;")
        if head and head.casefold() not in {b.casefold() for b in col_bits}:
            col_bits.append(head)
        if len(col_bits) >= 6:
            break
    if not col_bits:
        return ""
    pks = [str(c["name"]) for c in columns if c.get("primary_key")]
    fk_tables = list(dict.fromkeys(str(fk.get("references_table") or "") for fk in foreign_keys if fk.get("references_table")))
    meta: list[str] = []
    if pks:
        meta.append(f"key: {', '.join(pks)}")
    if fk_tables:
        meta.append(f"links: {', '.join(fk_tables)}")
    prefix = f"Table {name} ({'; '.join(meta)})" if meta else f"Table {name}"
    return f"{prefix}: {', '.join(col_bits)}"


def enrich_catalog_descriptions(
    document: dict[str, Any],
    complete_fn: Any,
) -> dict[str, Any]:
    """离线按系统批量调用 LLM 为缺失原生注释的表与空库级简介起草简洁中英双语 description 与 grain（仅填缺失项，绝不改列名/主键/外键）。"""
    system_prompt = (
        "Return ONLY a valid JSON object mapping each table 'name' to "
        '{"description": "concise bilingual (English + Simplified Chinese) business noun description of the table", '
        '"grain": "short row grain like \'one row per <entity>\'"}'
        ', plus an optional top-level key "_system_description" (concise 1-sentence bilingual summary of the whole database system) '
        "when system_description is empty. "
        "Ground strictly in the provided columns, column descriptions, and foreign keys. "
        "Include standard domain noun synonyms (e.g. client/customer, loan contract) when justified by columns. "
        "Never invent columns, SQL, or question sentences."
    )
    for system in document.get("systems") or []:
        tables = [t for t in (system.get("tables") or []) if isinstance(t, dict)]
        needs_sys_desc = not str(system.get("description") or "").strip()
        targets = [
            t for t in tables
            if not str(t.get("description") or "").strip()
            or str(t.get("description") or "").startswith(f"Table {t.get('name')} ")
        ]
        if not targets and not needs_sys_desc:
            continue
        scope_tables = targets if targets else tables
        payload_in = {
            "system_id": system.get("system_id"),
            "system_description": system.get("description") or "",
            "tables": [
                {
                    "name": t.get("name"),
                    "description": t.get("description") or "",
                    "columns": [
                        {"name": c.get("name"), "type": c.get("type"), "pk": bool(c.get("primary_key")), "description": c.get("description") or ""}
                        for c in (t.get("columns") or [])
                    ],
                    "foreign_keys": t.get("foreign_keys") or [],
                }
                for t in scope_tables
            ],
        }
        try:
            resp = complete_fn([
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": json.dumps(payload_in, ensure_ascii=False)},
            ])
        except ValueError:
            continue
        if not isinstance(resp, dict):
            continue
        if needs_sys_desc:
            sys_draft = _clean_doc_text(resp.get("_system_description"))
            if sys_draft:
                system["description"] = sys_draft
        for t in targets:
            suggestion = resp.get(str(t.get("name") or ""))
            if not isinstance(suggestion, dict):
                continue
            desc = _clean_doc_text(suggestion.get("description"))
            if desc:
                t["description"] = desc
            grain = _clean_doc_text(suggestion.get("grain"))
            if grain and (not t.get("grain") or str(t.get("grain")).startswith("one row per ")):
                t["grain"] = grain
    return document


def _table_dict(
    connector: Any,
    name: str,
    *,
    table_description: str = "",
    table_grain: str = "",
    column_descriptions: dict[str, str] | None = None,
) -> dict[str, Any]:
    raw_columns = connector.describe_table(name)
    if not raw_columns or any(not str(c.get("name") or "").strip() for c in raw_columns):
        raise ValueError(f"table {name} has no valid columns")
    columns: list[dict[str, Any]] = []
    for col in raw_columns:
        entry = dict(col)
        existing = _clean_doc_text(entry.get("description"))
        ext = ""
        if column_descriptions:
            col_name = str(entry.get("name") or "")
            ext = _clean_doc_text(column_descriptions.get(col_name.casefold()) or column_descriptions.get(col_name))
        if ext and not existing:
            entry["description"] = ext
        elif ext and existing and ext.casefold() != existing.casefold():
            entry["description"] = f"{existing}; {ext}"
        else:
            entry["description"] = existing
        columns.append(entry)
    foreign_keys = connector.list_foreign_keys(name)
    desc = _clean_doc_text(table_description)
    if not desc:
        desc = _synthesize_table_description(name, columns, foreign_keys)
    grain = _clean_doc_text(table_grain)
    return {
        "name": name,
        "description": desc,
        "grain": grain,
        "columns": columns,
        "foreign_keys": foreign_keys,
    }
