# 离线候选包：扫 SQLite 表结构（相当于 INFORMATION_SCHEMA）和少量样本，写出 status=candidate 的 YAML。
# 这里只生成候选文件，不向 Agent 注册查询工具。候选边不能进聚合，除非人审 promote 把 status 改成 known。
from __future__ import annotations
import csv
import json
import re
from pathlib import Path
from typing import Any, Callable
import yaml
from .catalog import Catalog, Table
from .semantic_compiler import classify_table_semantics, probe_column_unique, probe_table_stats
from .umodel import _unsafe_known_link, load_pack
from ..connector import ConnectorError, open_connector, quote_identifier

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
        sys_dict = _resolve_system_descriptions(system_id, src.get("descriptions_dir"), descriptions_dir)
        names = connector.list_tables()
        comments_fn = getattr(connector, "table_comments", None)
        db_table_comments: dict[str, str] = comments_fn() if callable(comments_fn) else {}
        tables = []
        for name in names:
            if not _IDENT.fullmatch(name) or any(pat.search(name) for pat in exclude_tables):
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
    """离线按系统批量调用 LLM 为缺失原生注释的表起草简洁中英双语表级 description 与 grain（仅填缺失项，绝不改列名/主键/外键）。"""
    system_prompt = (
        "Return ONLY a valid JSON object mapping each table 'name' to "
        '{"description": "concise bilingual (English + Simplified Chinese) business noun description of the table", '
        '"grain": "short row grain like \'one row per <entity>\'"}. '
        "Ground strictly in the provided columns, column descriptions, and foreign keys. "
        "Include standard domain noun synonyms (e.g. client/customer, loan contract) when justified by columns. "
        "Never invent columns, SQL, or question sentences."
    )
    for system in document.get("systems") or []:
        tables = [t for t in (system.get("tables") or []) if isinstance(t, dict)]
        targets = [
            t for t in tables
            if not str(t.get("description") or "").strip()
            or str(t.get("description") or "").startswith(f"Table {t.get('name')} ")
        ]
        if not targets:
            continue
        payload_in = {
            "system_id": system.get("system_id"),
            "system_description": system.get("description") or "",
            "tables": [
                {
                    "name": t.get("name"),
                    "columns": [
                        {"name": c.get("name"), "type": c.get("type"), "pk": bool(c.get("primary_key")), "description": c.get("description") or ""}
                        for c in (t.get("columns") or [])
                    ],
                    "foreign_keys": t.get("foreign_keys") or [],
                }
                for t in targets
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


_TIME_TYPES = {"date", "datetime", "timestamp"}
_TIME_SUFFIXES = ("_at", "_date", "_time")
_SNAPSHOT_COLS = {"as_of_date", "snapshot_date"}


def _is_time_column(name: str, typ: str) -> bool:
    folded = name.casefold()
    if _base_type(typ) in _TIME_TYPES or folded in _SNAPSHOT_COLS:
        return True
    return any(folded.endswith(suffix) for suffix in _TIME_SUFFIXES)


def _camel_to_snake(name: str) -> str:
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(name or "")).casefold()


def _base_type(typ: str) -> str:
    raw = str(typ or "").strip()
    if not raw:
        return ""
    return raw.casefold().split("(", 1)[0].split()[0].strip()


def _matches_any(name: str, patterns: tuple[re.Pattern[str], ...]) -> bool:
    if not patterns:
        return False
    snake = _camel_to_snake(name)
    return any(pat.search(name) or pat.search(snake) for pat in patterns)


def _is_year_column(name: str, typ: str) -> bool:
    folded = _camel_to_snake(name)
    return _base_type(typ) in _NUMERIC and (folded == "year" or folded.endswith("_year"))


def _certified_table_refs(existing_pack: Path | None) -> set[str]:
    """收集已有 pack 中已人工认证（status=known）的表引用，供增量编译跳过已建模表（借鉴 NVIDIA 增量编译）。"""
    if existing_pack is None or not Path(existing_pack).exists():
        return set()
    pack = load_pack(Path(existing_pack))
    refs: set[str] = set()
    for ent in pack.get("canonical_entities") or []:
        if str(ent.get("status") or "known").casefold() != "known":
            continue
        ck = str(ent.get("canonical_key") or "")
        tbl = ck.rpartition(".")[0]
        if tbl:
            refs.add(tbl)
    for met in pack.get("metrics") or []:
        if str(met.get("status") or "known").casefold() != "known":
            continue
        model = str(met.get("model") or "")
        if model:
            refs.add(model)
    return refs


def _column_is_unique(
    table: Table,
    column: str,
    pk_by_table: dict[str, str],
    unique_cache: dict[tuple[str, str], bool],
    config: dict[str, Any],
    open_fn: Callable[[Any], Any],
) -> bool:
    if pk_by_table.get(table.ref) == column:
        return True
    key = (table.ref, column)
    if key not in unique_cache:
        probed = probe_column_unique(table, column, config, open_fn)
        unique_cache[key] = bool(probed)
    return unique_cache[key]


def _emit_llm_classified_table(
    table: Table,
    columns: list[tuple[str, str, bool]],
    pks: list[str],
    fk_cols: set[str],
    probe: dict[str, Any],
    classification: dict[str, Any],
    *,
    max_labels: int,
    max_dim_card: int,
    docs: list[dict[str, Any]],
    value_roles: dict[str, list[str]],
    value_domains: dict[str, list[str]],
) -> tuple[dict[str, list[str]], list[tuple[str, dict[str, Any]]]]:
    """按 LLM 语义分类结果 + 代码层物理白名单与类型/PII/快照守卫产出单表候选对象（全 status=candidate）。"""
    col_stats = probe.get("columns") or {}
    col_type_map = {name: typ for name, typ, _is_pk in columns}
    pk_set = set(pks)
    table_kind = str(classification.get("table_kind") or "event_fact")
    cols_cls = classification.get("columns") or {}

    if pks:
        ent = _entity(table, pks[0], columns)
        if classification.get("entity_display_name"):
            ent["spec"]["display_name"] = classification["entity_display_name"]
            ent["metadata"]["display_name"] = classification["entity_display_name"]
        if classification.get("description"):
            ent["spec"]["description"] = classification["description"]
        docs.append(ent)

        cnt = _count_metric(table, pks)
        extra_cnt = classification.get("count_metric_aliases") or []
        if extra_cnt:
            cnt["spec"]["aliases"] = list(dict.fromkeys([*cnt["spec"]["aliases"], *extra_cnt]))
        if classification.get("description"):
            cnt["spec"]["description"] = f"记录数量（{classification['description']}）"
        docs.append(cnt)

    labels: dict[str, list[str]] = {}
    additive_measures: list[tuple[str, dict[str, Any]]] = []
    emitted_dims: set[str] = set()

    for col_name, col_type, is_pk in columns:
        if is_pk or col_name in pk_set:
            continue
        st = col_stats.get(col_name) or {}
        cinfo = cols_cls.get(col_name) or {}
        role = str(cinfo.get("role") or "ignore")
        btype = _base_type(col_type)

        # 个人 PII / 硬 PII 守卫：绝不产出维度、绝不暴露样本值
        if role == "pii_personal" or st.get("is_hard_pii") or st.get("has_email") or st.get("has_url"):
            continue

        if role == "time_dimension":
            if _is_time_column(col_name, col_type):
                tdoc = _time_dimension(table, col_name)
                if cinfo.get("aliases"):
                    tdoc["spec"]["aliases"] = list(dict.fromkeys([*tdoc["spec"]["aliases"], *cinfo["aliases"]]))
                if cinfo.get("description"):
                    tdoc["spec"]["description"] = cinfo["description"]
                docs.append(tdoc)
                emitted_dims.add(col_name)
                continue
            # 模型把整数 year 误标成 time_dimension 时自动纠偏为普通分组维
            if _is_year_column(col_name, col_type):
                role = "dimension"
            else:
                continue

        if role == "dimension":
            if col_name in emitted_dims:
                continue
            if st.get("distinct_capped"):
                continue
            if int(st.get("max_len") or 0) > 80:
                continue
            plain = list(st.get("plain_values") or [])
            coded = list(st.get("coded_values") or [])
            dcount = st.get("distinct_count")
            # 文本列若绝大多数值含数字（如圈速 1:38.109、排名文本 positionText），拒绝作为分类维
            if btype in _TEXT_TYPES and dcount is not None and len(plain) < len(coded) and dcount > max_labels:
                continue
            is_low_enum = (
                btype in _TEXT_TYPES
                and 1 < len(plain) <= max_labels
                and len(coded) <= len(plain)
                and all(len(v) <= 32 for v in plain)
            )
            enum_vals = plain if is_low_enum else []
            ddoc = _dimension(table, col_name, enum_vals)
            if cinfo.get("aliases"):
                ddoc["spec"]["aliases"] = list(dict.fromkeys([*ddoc["spec"]["aliases"], *cinfo["aliases"]]))
            if cinfo.get("value_labels"):
                ddoc["spec"]["value_labels"] = cinfo["value_labels"]
            if cinfo.get("description"):
                ddoc["spec"]["description"] = cinfo["description"]
            docs.append(ddoc)
            emitted_dims.add(col_name)
            if is_low_enum:
                labels[col_name] = plain
                for value in plain:
                    value_roles.setdefault(value, []).append(str(ddoc["metadata"]["name"]))
                    value_domains.setdefault(value, []).append(table.system_id)
            continue

        if role == "additive_measure":
            # 快照/累计表守卫：绝不跨行起草 SUM，防积分榜/余额翻倍
            if table_kind == "snapshot_or_cumulative":
                continue
            if _is_id_column(col_name, fk_cols) or btype not in _NUMERIC:
                continue
            additive_measures.append((col_name, cinfo))

    # 兜底：若模型遗漏了显式日期列或整数 year 列且未标 ignore/pii，补上时间/年份维
    for col_name, col_type, is_pk in columns:
        if is_pk or col_name in emitted_dims or col_name in cols_cls:
            continue
        st = col_stats.get(col_name) or {}
        if st.get("is_hard_pii"):
            continue
        if _is_time_column(col_name, col_type):
            docs.append(_time_dimension(table, col_name))
            emitted_dims.add(col_name)
        elif _is_year_column(col_name, col_type):
            docs.append(_dimension(table, col_name, []))
            emitted_dims.add(col_name)

    return labels, additive_measures


def profile_catalog(
    catalog: Catalog,
    config: dict[str, Any],
    *,
    connector_for: Callable[[Any], Any] | None = None,
    complete_fn: Any | None = None,
    existing_pack: Path | None = None,
    classify_stats: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    """起草 status=candidate 候选本体。
    - complete_fn 为 None：离线确定性兜底模式（零外部调用，供 CI 与无模型环境使用）。
    - complete_fn 非 None：NVIDIA 风格「SQL 客观统计探针 + 按表 LLM 语义分类 + 代码层白名单/PII/快照守卫」。
    - existing_pack 非 None：增量编译，自动跳过已有 status=known 认证定义的表。"""
    settings = _profile_settings(config)
    sample_rows = settings["sample_rows"]
    profile_sample_rows = settings["profile_sample_rows"]
    max_labels = settings["max_labels"]
    max_dim_card = settings["max_dim_cardinality"]
    open_fn = connector_for or (lambda target: open_connector(target, config))
    certified_tables = _certified_table_refs(existing_pack)

    docs: list[dict[str, Any]] = []
    value_roles: dict[str, list[str]] = {}
    value_domains: dict[str, list[str]] = {}
    pending: list[tuple[Any, list[tuple[str, str, bool]], dict[str, list[str]], set[str], list[tuple[str, dict[str, Any]]] | None]] = []
    schemas: list[tuple[Any, list[tuple[str, str, bool]], list[dict[str, str]]]] = []
    table_by_ref: dict[str, Table] = {}
    pk_by_table: dict[str, str] = {}
    pks_by_table: dict[str, list[str]] = {}
    for table in catalog.tables:
        if table.deprecated:
            continue
        columns, foreign_keys = _schema(table, config, open_fn)
        pks = [name for name, _typ, is_pk in columns if is_pk]
        if pks:
            pks_by_table[table.ref] = pks
            if len(pks) == 1:
                pk_by_table[table.ref] = pks[0]
        table_by_ref[table.ref] = table
        schemas.append((table, columns, foreign_keys))

    active_schemas = [(t, cols, fks) for t, cols, fks in schemas if t.ref not in certified_tables]
    all_fks_by_ref: dict[str, list[dict[str, str]]] = {}
    for table, columns, foreign_keys in active_schemas:
        all_fks_by_ref[table.ref] = list(foreign_keys) + _infer_implicit_fks(
            table, columns, foreign_keys, schemas, pk_by_table, sample_rows, config, open_fn,
        )

    # NVIDIA 模式：先跑纯客观 SQL 探针，再按表调用 LLM 做语义分类
    probes_by_ref: dict[str, dict[str, Any]] = {}
    cls_by_ref: dict[str, dict[str, Any]] = {}
    if complete_fn is not None and active_schemas:
        sys_desc = {str(s.get("system_id") or ""): str(s.get("description") or "") for s in catalog.systems}
        entries = []
        for table, columns, _fks in active_schemas:
            fk_cols = {str(fk.get("column") or "") for fk in all_fks_by_ref[table.ref]}
            probe = probe_table_stats(
                table,
                columns,
                fk_cols,
                sample_rows=sample_rows,
                profile_sample_rows=profile_sample_rows,
                max_dim_cardinality=max_dim_card,
                hard_pii_patterns=settings["hard_pii_patterns"],
                config=config,
                connector_for=open_fn,
            )
            probes_by_ref[table.ref] = probe
            entries.append((table, columns, fk_cols, probe, sys_desc.get(table.system_id, "")))
        cls_by_ref = classify_table_semantics(entries, complete_fn, stats=classify_stats)

    unique_cache: dict[tuple[str, str], bool] = {}
    for table, columns, _foreign_keys in active_schemas:
        all_fks = all_fks_by_ref[table.ref]
        fk_cols = {str(fk.get("column") or "") for fk in all_fks}
        pks = pks_by_table.get(table.ref, [])

        for fk in all_fks:
            dest_ref = fk["references_table"]
            if "." not in dest_ref:
                dest_ref = f"{table.system_id}.{dest_ref}"
            dest_tbl = table_by_ref.get(dest_ref)
            dest_unique = (
                _column_is_unique(dest_tbl, fk["references_column"], pk_by_table, unique_cache, config, open_fn)
                if dest_tbl is not None
                else pk_by_table.get(dest_ref) == fk["references_column"]
            )
            src_unique = pk_by_table.get(table.ref) == fk["column"]
            docs.append(_link(table, fk, pk_by_table, dest_unique=dest_unique, src_unique=src_unique))
            rev = _reverse_link(table, fk, pk_by_table, dest_unique=dest_unique, src_unique=src_unique)
            if rev is not None:
                docs.append(rev)

        table_cls = cls_by_ref.get(table.ref)
        if table_cls is not None:
            probe = probes_by_ref[table.ref]
            labels, additive_measures = _emit_llm_classified_table(
                table,
                columns,
                pks,
                fk_cols,
                probe,
                table_cls,
                max_labels=max_labels,
                max_dim_card=max_dim_card,
                docs=docs,
                value_roles=value_roles,
                value_domains=value_domains,
            )
            pending.append((table, columns, labels, fk_cols, additive_measures))
            for col_name, st in (probe.get("columns") or {}).items():
                id_vals = st.get("identifier_values") or []
                if id_vals and col_name not in fk_cols:
                    pattern = _identifier_regex(id_vals)
                    if pattern:
                        docs.append(_identifier(table, col_name, pattern))
            continue

        # 离线兜底路径（或单表 LLM 分类失败时的平滑降级）
        labels, medium_dims, identifiers = _sampled_labels(
            table,
            columns,
            sample_rows,
            max_labels,
            config,
            settings["non_dim_patterns"],
            open_fn,
            max_dim_cardinality=max_dim_card,
        )
        if pks:
            docs.append(_entity(table, pks[0], columns))
            docs.append(_count_metric(table, pks))
        emitted_dims: set[str] = set()
        for name, values in labels.items():
            doc = _dimension(table, name, values)
            docs.append(doc)
            emitted_dims.add(name)
            for value in values:
                value_roles.setdefault(value, []).append(str(doc["metadata"]["name"]))
                value_domains.setdefault(value, []).append(table.system_id)
        for name in medium_dims:
            if name in emitted_dims:
                continue
            docs.append(_dimension(table, name, []))
            emitted_dims.add(name)
        for col_name, col_type, is_pk in columns:
            if is_pk or col_name in emitted_dims:
                continue
            if _is_time_column(col_name, col_type):
                docs.append(_time_dimension(table, col_name))
                emitted_dims.add(col_name)
            elif _is_year_column(col_name, col_type):
                docs.append(_dimension(table, col_name, []))
                emitted_dims.add(col_name)
        pending.append((table, columns, labels, fk_cols, None))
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
    for table, columns, labels, fk_cols, llm_measures in pending:
        # 同一个值出现在两列里是角色歧义，不当成指标口径。
        private = {
            name: values for name, values in labels.items()
            if not any(value in shared for value in values)
        }
        docs.extend(_metric_drafts(
            table,
            columns,
            private,
            settings["metric_question"],
            fk_cols=fk_cols,
            non_measure_patterns=settings["non_measure_patterns"],
            approved_measures=llm_measures,
        ))
    for value, roles in value_roles.items():
        unique = list(dict.fromkeys(roles))
        if len(unique) > 1:
            domains = list(dict.fromkeys(value_domains.get(value) or []))
            domain = domains[0] if len(domains) == 1 else "shared"
            docs.append(_value_ambiguity(value, unique, settings["value_question"], domain=domain))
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
    safe_only: bool = False,
    dest: Path | None = None,
) -> list[Path]:
    """批量升格目录下全部 status=candidate 的 YAML（跳过已是 known 的文件），可选仅升格通过安全校验的边并同步归位到 dest。"""
    who = str(reviewer or "").strip()
    if not who:
        raise ValueError("reviewer is required to promote a candidate")
    promoted: list[Path] = []
    for file_path in sorted(Path(directory).rglob("*.yaml")):
        obj = yaml.safe_load(file_path.read_text(encoding="utf-8"))
        if not isinstance(obj, dict) or str((obj.get("spec") or {}).get("status") or "") != "candidate":
            continue
        if safe_only and str(obj.get("kind") or "") == "entity_set_link":
            effective = dict(obj.get("spec") or {})
            effective["status"] = "known"
            if cardinality:
                effective["cardinality"] = str(cardinality)
            elif accept_suggested and effective.get("suggested_cardinality"):
                effective["cardinality"] = str(effective["suggested_cardinality"])
            if _unsafe_known_link(effective):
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
    profile_sample_rows = int(raw.get("profile_sample_rows", 1000))
    profile_sample_max = int(raw.get("profile_sample_rows_max", 10000))
    max_labels = int(raw["max_distinct_labels"])
    label_max = int(raw["max_distinct_labels_max"])
    max_dim_card = int(raw.get("max_dimension_cardinality", 500))
    max_dim_card_max = int(raw.get("max_dimension_cardinality_max", 5000))
    metric_question = str(raw["metric_question"] or "").strip()
    value_question = str(raw["value_question"] or "").strip()
    if sample_max < 1 or not 1 <= sample_rows <= sample_max:
        raise ValueError("ontology_profile.sample_rows must be between 1 and sample_rows_max")
    if profile_sample_max < 1 or not 1 <= profile_sample_rows <= profile_sample_max:
        raise ValueError("ontology_profile.profile_sample_rows must be between 1 and profile_sample_rows_max")
    if label_max < 1 or not 1 <= max_labels <= label_max:
        raise ValueError("ontology_profile.max_distinct_labels must be between 1 and max_distinct_labels_max")
    if max_dim_card_max < max_labels or not max_labels <= max_dim_card <= max_dim_card_max:
        raise ValueError(
            "ontology_profile.max_dimension_cardinality must be between max_distinct_labels and max_dimension_cardinality_max"
        )
    if "{term}" not in metric_question or "{value}" not in value_question:
        raise ValueError("ontology_profile questions must keep their {term} and {value} placeholders")
    non_dim_patterns = _compile_regex_list(
        raw.get("non_dimension_column_patterns"),
        "config.ontology_profile.non_dimension_column_patterns",
    )
    hard_pii_patterns = _compile_regex_list(
        raw.get("hard_pii_column_patterns"),
        "config.ontology_profile.hard_pii_column_patterns",
    )
    non_measure_patterns = _compile_regex_list(
        raw.get("non_measure_column_patterns"),
        "config.ontology_profile.non_measure_column_patterns",
    )
    return {
        "sample_rows": sample_rows,
        "profile_sample_rows": profile_sample_rows,
        "max_labels": max_labels,
        "max_dim_cardinality": max_dim_card,
        "metric_question": metric_question,
        "value_question": value_question,
        "non_dim_patterns": non_dim_patterns,
        "hard_pii_patterns": hard_pii_patterns,
        "non_measure_patterns": non_measure_patterns,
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


_TEXT_TYPES = frozenset({"text", "varchar", "char", "tinytext", "mediumtext", "longtext", "nvarchar", "enum", ""})
_NUMERIC = frozenset({
    "integer", "int", "bigint", "smallint", "tinyint", "mediumint",
    "real", "numeric", "decimal", "float", "double",
})
_ID_VALUE = re.compile(r"([A-Za-z]{1,8}[-_])\d{2,}")


def _looks_like_email(text: str) -> bool:
    local, sep, domain = text.partition("@")
    return bool(sep and local and "." in domain and " " not in text)


def _looks_like_url(text: str) -> bool:
    folded = text.casefold()
    return folded.startswith(("http://", "https://", "www."))


def _sampled_labels(
    table: Table,
    columns: list[tuple[str, str, bool]],
    sample_rows: int,
    max_labels: int,
    config: dict[str, Any],
    non_dim_patterns: tuple[re.Pattern[str], ...] = (),
    connector_for: Callable[[Any], Any] | None = None,
    *,
    max_dim_cardinality: int = 500,
) -> tuple[dict[str, list[str]], list[str], dict[str, list[str]]]:
    """低基数非 PII 文本做带枚举值的维度，中基数分类文本做分组维度（不灌枚举值）；带数字的稳定前缀做编号。一次抽样三用。"""
    if not _can_probe(table):
        return {}, [], {}
    open_fn = connector_for or (lambda target: open_connector(target, config))
    labels: dict[str, list[str]] = {}
    medium_dims: list[str] = []
    identifiers: dict[str, list[str]] = {}
    qtbl = quote_identifier(table.name, table.engine)
    fetch_limit = max(sample_rows, max_dim_cardinality + 1)
    try:
        connector = open_fn(table.target)
        for name, typ, is_pk in columns:
            if not _IDENT.fullmatch(name):
                continue
            if _base_type(typ) not in _TEXT_TYPES:
                continue
            qcol = quote_identifier(name, table.engine)
            _, rows = connector.execute(
                f"SELECT DISTINCT {qcol} FROM {qtbl} WHERE {qcol} IS NOT NULL LIMIT ?",
                [fetch_limit],
            )
            plain: list[str] = []
            coded: list[str] = []
            has_long_or_url = False
            for row in rows:
                text = str(row[0] if row else "").strip()
                if not text:
                    continue
                if len(text) > 48 or _looks_like_url(text):
                    has_long_or_url = True
                    continue
                if "'" in text:
                    continue
                if any(ch.isdigit() for ch in text):
                    coded.append(text)
                else:
                    plain.append(text)
            plain = list(dict.fromkeys(plain))
            coded = list(dict.fromkeys(coded))
            if _identifier_regex(coded[:sample_rows]):
                identifiers[name] = coded[:sample_rows]
            if is_pk:
                continue
            if _matches_any(name, non_dim_patterns):
                continue
            if plain and any(_looks_like_email(val) for val in plain):
                continue
            if len(rows) > max_dim_cardinality or has_long_or_url:
                continue
            if len(plain) < len(coded):
                continue
            if 1 < len(plain) <= max_labels and all(len(val) <= 32 for val in plain):
                labels[name] = plain
            elif max_labels < len(plain) <= max_dim_cardinality:
                medium_dims.append(name)
    except (ConnectorError, ValueError, OSError):
        return {}, [], {}
    return labels, medium_dims, identifiers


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


def _count_metric(table: Table, pks: list[str] | str) -> dict[str, Any]:
    """为带主键的业务表起草通用候选计数指标：单列主键用 count_distinct，复合主键用 count（COUNT(*)）避免漏算。"""
    pk_list = [pks] if isinstance(pks, str) else list(pks)
    name = _stem(f"{table.system_id}_{table.name}_count")
    aggregation = "count" if len(pk_list) > 1 else "count_distinct"
    return _doc(
        "metric_set",
        name,
        table.system_id,
        {
            "aliases": [f"{table.name}_count"],
            "model": table.ref,
            "measure": pk_list[0],
            "aggregation": aggregation,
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


def _link(
    table: Table,
    fk: dict[str, str],
    pk_by_table: dict[str, str] | None = None,
    *,
    dest_unique: bool | None = None,
    src_unique: bool | None = None,
) -> dict[str, Any]:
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
    is_dest_uniq = dest_unique if dest_unique is not None else bool(
        pk_by_table and pk_by_table.get(dest_table) == fk["references_column"]
    )
    is_src_uniq = src_unique if src_unique is not None else bool(
        pk_by_table and pk_by_table.get(table.ref) == fk["column"]
    )
    if is_dest_uniq:
        spec["suggested_cardinality"] = "one_to_one" if is_src_uniq else "many_to_one"
    return _doc("entity_set_link", name, table.system_id, spec)


def _reverse_link(
    table: Table,
    fk: dict[str, str],
    pk_by_table: dict[str, str] | None = None,
    *,
    dest_unique: bool | None = None,
    src_unique: bool | None = None,
) -> dict[str, Any] | None:
    """为指向父表唯一键的外键补一条父→子候选边（供 master_detail 使用），仍保持 status=candidate。"""
    dest_table = fk["references_table"]
    if "." not in dest_table:
        dest_table = f"{table.system_id}.{dest_table}"
    is_dest_uniq = dest_unique if dest_unique is not None else bool(
        pk_by_table and pk_by_table.get(dest_table) == fk["references_column"]
    )
    if not is_dest_uniq:
        return None
    is_src_uniq = src_unique if src_unique is not None else bool(
        pk_by_table and pk_by_table.get(table.ref) == fk["column"]
    )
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
    if is_src_uniq:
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


def _is_id_column(name: str, fk_cols: set[str]) -> bool:
    folded = name.casefold()
    if name in fk_cols or folded == "id" or folded.endswith("_id"):
        return True
    return len(name) > 2 and name.endswith("Id") and name[-3].islower()


def _metric_drafts(
    table: Table,
    columns: list[tuple[str, str, bool]],
    labels: dict[str, list[str]],
    metric_question: str,
    *,
    fk_cols: set[str] | None = None,
    non_measure_patterns: tuple[re.Pattern[str], ...] = (),
    approved_measures: list[tuple[str, dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    """为每个核准的可累加数值度量起草无过滤基础 SUM 候选，并按少取值文本列拆出按值候选。"""
    excluded = fk_cols or set()
    if approved_measures is not None:
        measure_entries: list[tuple[str, dict[str, Any]]] = list(approved_measures)
    else:
        measure_entries = [
            (name, {})
            for name, typ, is_pk in columns
            if not is_pk
            and not _is_id_column(name, excluded)
            and _base_type(typ) in _NUMERIC
            and not _matches_any(name, non_measure_patterns)
        ]
    drafts: list[dict[str, Any]] = []
    for measure, meta in measure_entries:
        base_name = _stem(f"{table.system_id}_{table.name}_{measure}")
        extra_aliases = list(meta.get("aliases") or [])
        base_spec: dict[str, Any] = {
            "aliases": list(dict.fromkeys([f"{table.name}_{measure}", measure, *extra_aliases])),
            "model": table.ref,
            "measure": measure,
            "aggregation": "sum",
            "grain": table.grain or f"one row per {table.name}",
            "status": "candidate",
            "source": "ontology_profile",
        }
        if meta.get("description"):
            base_spec["description"] = str(meta["description"])
        drafts.append(_doc("metric_set", base_name, table.system_id, base_spec))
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


def _value_ambiguity(
    value: str, roles: list[str], value_question: str, *, domain: str | None = None,
) -> dict[str, Any]:
    resolved_domain = str(domain or "").strip() or roles[0].split("_", 1)[0]
    return _doc(
        "ambiguity_case",
        _stem(f"value_{value}"),
        resolved_domain,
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


def _apply_enrichment(doc: dict[str, Any], suggestion: dict[str, Any]) -> bool:
    """将单条 LLM 建议写入 candidate 文档，返回是否实际写入了任何增强字段。"""
    spec = doc["spec"]
    changed = False
    if doc["kind"] == "entity_set":
        display = str(suggestion.get("display_name") or "").strip()
        if display and not spec.get("display_name"):
            spec["display_name"] = display
            doc["metadata"]["display_name"] = display
            changed = True
    else:
        existing = [str(a) for a in spec.get("aliases") or [] if str(a).strip()]
        extra = [str(a).strip() for a in suggestion.get("aliases") or [] if str(a).strip()]
        if extra:
            merged = list(dict.fromkeys([*existing, *extra]))
            if merged != existing:
                spec["aliases"] = merged
                changed = True
        if doc["kind"] == "dimension" and isinstance(suggestion.get("value_labels"), dict):
            cleaned_vl = {
                str(k).strip(): [str(v).strip() for v in vals if str(v).strip()]
                for k, vals in suggestion["value_labels"].items()
                if str(k).strip() and isinstance(vals, list) and any(str(v).strip() for v in vals)
            }
            if cleaned_vl:
                spec["value_labels"] = cleaned_vl
                changed = True
    desc = str(suggestion.get("description") or "").strip()
    if desc and not spec.get("description"):
        spec["description"] = desc
        changed = True
    spec["status"] = "candidate"
    return changed


def enrich_proposals(
    docs: list[dict[str, Any]],
    complete_fn: Any,
    *,
    batch_size: int = 6,
    catalog: Catalog | None = None,
    stats: dict[str, int] | None = None,
    skip_enriched: bool = False,
) -> list[dict[str, Any]]:
    """离线分批调用 LLM 为 candidate 指标/维度/实体/关联起草双语业务名词 aliases、display_name、value_labels 与 description。
    绝不修改 status（保持 candidate）、物理列或过滤口径；单批解析/截断失败时自动二分重试，避免静默丢批。"""
    def _needs_enrich(doc: dict[str, Any]) -> bool:
        if doc.get("kind") not in {"metric_set", "dimension", "entity_set", "entity_set_link"}:
            return False
        spec = doc.get("spec") or {}
        if str(spec.get("status") or "").casefold() != "candidate":
            return False
        if not skip_enriched:
            return True
        if doc["kind"] == "entity_set":
            return not (spec.get("display_name") and spec.get("description"))
        if doc["kind"] == "entity_set_link":
            return not (spec.get("aliases") and spec.get("description"))
        return not spec.get("description")

    targets = [doc for doc in docs if _needs_enrich(doc)]
    if stats is not None:
        stats.update({"targets": len(targets), "enriched": 0, "failed_batches": 0})
    if not targets:
        return docs
    sys_desc, tbl_desc, col_desc = _schema_context(catalog)
    step = max(1, int(batch_size))
    system_prompt = (
        "Return ONLY a valid JSON object mapping each candidate 'name' to "
        '{"aliases": ["3-6 concise bilingual business noun aliases: Simplified Chinese + standard English domain nouns from table/column descriptions"], '
        '"display_name": "short Chinese entity noun (for entity_set only)", '
        '"value_labels": {"RAW_ENUM_CODE": ["concise Chinese and English domain labels from column_description"] (for dimension with code/enum values only)}, '
        '"description": "concise bilingual meaning grounded in table_description/column_description"}. '
        "Use the provided table_description/column_description context. "
        "For entity_set_link, aliases MUST be short nouns naming the target table/detail "
        "(e.g. target entity/document noun), NEVER technical suffixes like '链接', '关系', '关联', or 'ID'. "
        "Output short noun-level aliases only; never invent SQL, markdown prose, or question sentences."
    )

    def _build_summary(batch: list[dict[str, Any]]) -> list[dict[str, Any]]:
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
                if not item["column_description"] and spec.get("measure"):
                    item["column_description"] = col_desc.get(f"{tbl_ref}.{spec['measure']}", "")
            elif doc["kind"] == "entity_set_link":
                to_ref = str(spec.get("to") or "")
                item["from"] = spec.get("from")
                item["to"] = to_ref
                item["target_table_description"] = tbl_desc.get(to_ref.rpartition(".")[0], "")
            summary.append(item)
        return summary

    def _run_batch(batch: list[dict[str, Any]]) -> None:
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": json.dumps(_build_summary(batch), ensure_ascii=False)},
        ]
        try:
            payload = complete_fn(messages)
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            if len(batch) > 1:
                mid = len(batch) // 2
                _run_batch(batch[:mid])
                _run_batch(batch[mid:])
                return
            if stats is not None:
                stats["failed_batches"] += 1
            return
        for doc in batch:
            name = str(doc["metadata"]["name"])
            suggestion = payload.get(name)
            if not isinstance(suggestion, dict):
                continue
            if _apply_enrichment(doc, suggestion) and stats is not None:
                stats["enriched"] += 1

    for start in range(0, len(targets), step):
        _run_batch(targets[start : start + step])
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
