"""离线语义编译器（借鉴 NVIDIA Auto-Ontology）：
1) 确定性只读 SQL 探针：只算客观统计画像（基数、唯一率、范围、脱敏样本、外键唯一性），不含行业词表。
2) 按表 LLM 结构化语义分类：区分可累加度量、半可加快照度量、非度量数值、分类/实体维、时间维与个人 PII。
所有输出仍经代码层物理白名单与类型守卫，且强制保持 status: candidate。"""
from __future__ import annotations

import json
import re
from typing import Any, Callable

from ..catalog import Table
from ..connector import ConnectorError, is_safe_identifier, open_connector, quote_identifier

_ID_VALUE = re.compile(r"([A-Za-z]{1,8}[-_])\d{2,}")
_TEXT_TYPES = frozenset({
    "text", "varchar", "char", "tinytext", "mediumtext", "longtext", "nvarchar", "enum", "",
})
_NUMERIC_TYPES = frozenset({
    "integer", "int", "bigint", "smallint", "tinyint", "mediumint",
    "real", "numeric", "decimal", "float", "double",
})
_TIME_TYPES = frozenset({"date", "datetime", "timestamp"})
_VALID_TABLE_KINDS = frozenset({"event_fact", "snapshot_or_cumulative", "entity_dimension", "bridge"})
_VALID_COLUMN_ROLES = frozenset({
    "additive_measure",
    "averageable_measure",
    "semi_additive_measure",
    "non_measure_numeric",
    "dimension",
    "time_dimension",
    "pii_personal",
    "identifier",
    "ignore",
})


def _base_type(typ: str) -> str:
    raw = str(typ or "").strip()
    if not raw:
        return ""
    return raw.casefold().split("(", 1)[0].split()[0].strip()


def _camel_to_snake(name: str) -> str:
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(name or "")).casefold()


def _matches_any(name: str, patterns: tuple[re.Pattern[str], ...]) -> bool:
    if not patterns:
        return False
    snake = _camel_to_snake(name)
    return any(pat.search(name) or pat.search(snake) for pat in patterns)


def _looks_like_email(text: str) -> bool:
    local, sep, domain = text.partition("@")
    return bool(sep and local and "." in domain and " " not in text)


def _looks_like_url(text: str) -> bool:
    folded = text.casefold()
    return folded.startswith(("http://", "https://", "www."))


def _can_probe(table: Table) -> bool:
    if not is_safe_identifier(table.name):
        return False
    if str(table.engine or "sqlite").casefold() == "sqlite":
        return table.database_file.is_file() and table.database_file.stat().st_size > 0
    return table.connection is not None


def identifier_regex_from_values(values: list[str]) -> str | None:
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


def probe_column_unique(
    table: Table,
    column: str,
    config: dict[str, Any],
    connector_for: Callable[[Any], Any] | None = None,
) -> bool | None:
    """用只读 SQL 实测列值是否唯一（非空行数 > 0 且全部去重相等），用于外键基数验真。"""
    if not _can_probe(table) or not is_safe_identifier(column):
        return None
    open_fn = connector_for or (lambda target: open_connector(target, config))
    qtbl = quote_identifier(table.name, table.engine)
    qcol = quote_identifier(column, table.engine)
    try:
        connector = open_fn(table.target)
        _, rows = connector.execute(
            f"SELECT COUNT(*), COUNT(DISTINCT {qcol}) FROM {qtbl} WHERE {qcol} IS NOT NULL",
            [],
        )
        if not rows or len(rows[0]) < 2:
            return None
        total, distinct = int(rows[0][0] or 0), int(rows[0][1] or 0)
        if total <= 0:
            return None
        return total == distinct
    except (ConnectorError, ValueError, TypeError, OSError):
        return None


def probe_table_stats(
    table: Table,
    columns: list[tuple[str, str, bool]],
    fk_cols: set[str],
    *,
    sample_rows: int,
    profile_sample_rows: int,
    max_dim_cardinality: int,
    hard_pii_patterns: tuple[re.Pattern[str], ...],
    config: dict[str, Any],
    connector_for: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    """对单张表做纯客观 SQL 统计采样（不猜业务含义，且对硬 PII/邮箱/URL 列自动扣留样本值）。"""
    col_desc_map = {c.name: str(c.description or "") for c in table.columns}
    col_stats: dict[str, dict[str, Any]] = {}
    for name, typ, is_pk in columns:
        col_stats[name] = {
            "name": name,
            "type": typ,
            "base_type": _base_type(typ),
            "primary_key": is_pk,
            "is_fk": name in fk_cols,
            "description": col_desc_map.get(name, ""),
            "is_hard_pii": _matches_any(name, hard_pii_patterns),
            "distinct_count": None,
            "distinct_capped": False,
            "distinct_ratio": None,
            "min": None,
            "max": None,
            "max_len": 0,
            "has_email": False,
            "has_url": False,
            "plain_values": [],
            "coded_values": [],
            "identifier_values": [],
            "sample_values": [],
        }
    if not _can_probe(table):
        return {"table": table.ref, "columns": col_stats}

    open_fn = connector_for or (lambda target: open_connector(target, config))
    qtbl = quote_identifier(table.name, table.engine)
    text_limit = max(sample_rows, max_dim_cardinality + 1)
    try:
        connector = open_fn(table.target)
        for name, typ, is_pk in columns:
            if not is_safe_identifier(name):
                continue
            entry = col_stats[name]
            btype = entry["base_type"]
            qcol = quote_identifier(name, table.engine)
            if btype in _TEXT_TYPES:
                _, rows = connector.execute(
                    f"SELECT DISTINCT {qcol} FROM {qtbl} WHERE {qcol} IS NOT NULL LIMIT ?",
                    [text_limit],
                )
                plain: list[str] = []
                coded: list[str] = []
                clean_samples: list[str] = []
                max_len = 0
                has_email = False
                has_url = False
                for row in rows:
                    text = str(row[0] if row else "").strip()
                    if not text:
                        continue
                    max_len = max(max_len, len(text))
                    if _looks_like_email(text):
                        has_email = True
                    if _looks_like_url(text):
                        has_url = True
                        continue
                    if len(text) <= 80:
                        clean_samples.append(text)
                    if len(text) <= 48 and "'" not in text:
                        if any(ch.isdigit() for ch in text):
                            coded.append(text)
                        else:
                            plain.append(text)
                plain = list(dict.fromkeys(plain))
                coded = list(dict.fromkeys(coded))
                clean_samples = list(dict.fromkeys(clean_samples))
                entry["distinct_count"] = len(rows)
                entry["distinct_capped"] = len(rows) > max_dim_cardinality
                entry["max_len"] = max_len
                entry["has_email"] = has_email
                entry["has_url"] = has_url
                entry["plain_values"] = plain
                entry["coded_values"] = coded
                if identifier_regex_from_values(coded[:sample_rows]):
                    entry["identifier_values"] = coded[:sample_rows]
                # PII / 邮箱 / URL / 超长正文绝不把样本发给外部模型或写入 YAML
                if not entry["is_hard_pii"] and not has_email and not has_url and max_len <= 80:
                    entry["sample_values"] = clean_samples[:5]
            elif btype in _NUMERIC_TYPES and not is_pk and name not in fk_cols:
                _, rows = connector.execute(
                    f"SELECT {qcol} FROM {qtbl} WHERE {qcol} IS NOT NULL LIMIT ?",
                    [profile_sample_rows],
                )
                vals = [row[0] for row in rows if row and row[0] is not None]
                if vals:
                    uniq = list(dict.fromkeys(vals))
                    entry["distinct_count"] = len(uniq)
                    entry["distinct_ratio"] = round(len(uniq) / len(vals), 4)
                    try:
                        entry["min"] = min(vals)
                        entry["max"] = max(vals)
                    except TypeError:
                        pass
                    if not entry["is_hard_pii"]:
                        entry["sample_values"] = uniq[:5]
            elif btype in _TIME_TYPES and not entry["is_hard_pii"]:
                _, rows = connector.execute(
                    f"SELECT DISTINCT {qcol} FROM {qtbl} WHERE {qcol} IS NOT NULL LIMIT 3",
                    [],
                )
                entry["sample_values"] = [str(row[0]) for row in rows if row and row[0] is not None][:3]
    except (ConnectorError, ValueError, OSError):
        pass
    return {"table": table.ref, "columns": col_stats}


_CLASSIFY_SYSTEM_PROMPT = (
    "You are an ontology engineer classifying database tables and columns for a read-only semantic layer "
    "(models cannot write SQL; queries run through certified metrics and dimensions).\n"
    "Return ONLY a valid JSON object mapping each table 'table_ref' (exact input key) to:\n"
    "{\n"
    '  "entity_display_name": "short Simplified Chinese entity noun (e.g. 车队, 比赛结果, 候选人)",\n'
    '  "table_kind": "event_fact | snapshot_or_cumulative | entity_dimension | bridge",\n'
    '  "description": "concise bilingual (CN + EN) table meaning",\n'
    '  "count_metric_aliases": ["3-5 concise bilingual noun aliases for counting rows of this table"],\n'
    '  "columns": {\n'
    '    "<col_name>": {\n'
    '      "role": "additive_measure | semi_additive_measure | non_measure_numeric | dimension | time_dimension | pii_personal | identifier | ignore",\n'
    '      "aliases": ["3-6 concise bilingual (CN + EN) business noun aliases"],\n'
    '      "value_labels": {"RAW_CODE": ["CN label", "EN label"]},\n'
    '      "description": "concise bilingual column meaning"\n'
    "    }\n"
    "  }\n"
    "}\n"
    "Classification rules (apply universally across any domain):\n"
    "1. table_kind:\n"
    "   - event_fact: transactional/event/result/expense/order rows where per-event measures can be summed across rows.\n"
    "   - snapshot_or_cumulative: cumulative standings, account balances, point-in-time snapshots, or rankings where summing across rows/periods would double-count.\n"
    "   - entity_dimension: master/reference entities (teams, schools, circuits, customers, candidates, status codes).\n"
    "   - bridge: junction/mapping table linking entities.\n"
    "2. Column roles (classify ONLY listed non-PK/non-FK columns; omit PK/FK columns unless integer year):\n"
    "   - additive_measure: numeric measure genuinely additive across rows (e.g. amount, cost, revenue, single-event points, duration/milliseconds, quantity, enrollment/meal counts, laps completed). NEVER pick coordinates (lat/lng/alt), ranks, grid/positions, ordinals, sequence/lap/stop/round/bed numbers, zip/postal codes, years, flags, percentages/rates, lab values, test scores, or cumulative standings.\n"
    "   - averageable_measure: numeric clinical lab measurements/biomarkers, exam/test scores, percentages, rates, ratios, heights, weights, temperatures, or per-row averages that CAN be averaged (AVG) across rows but must NEVER be summed (SUM).\n"
    "   - semi_additive_measure: numeric cumulative totals, standings, or point-in-time balances that must NOT be blindly summed across rows/periods.\n"
    "   - non_measure_numeric: coordinates, ranks, positions, ordinals, IDs, codes, sequence numbers, ages, flags.\n"
    "   - dimension: categorical grouping/filtering column, integer calendar year, OR non-personal entity name/label (e.g. team name, circuit name, race name, school name, country, nationality, category, status). Do NOT include personal PII.\n"
    "   - time_dimension: actual date/datetime/timestamp column (NOT integer year; classify integer year as 'dimension').\n"
    "   - pii_personal: personal identifying info of an individual human (person full name, forename, surname, first/last name, email, phone, personal address, SSN, password).\n"
    "   - identifier: structured business code/reference number.\n"
    "   - ignore: URLs, long free-text notes, raw clock-time/lap-time strings, or redundant formatted text copies.\n"
    "3. Only provide value_labels when a dimension has coded/abbreviated values (e.g. A/B/C/D, M/F, HIRED); omit value_labels for plain names/countries.\n"
    "4. Ground strictly in provided schema, descriptions, and statistics. Output short noun aliases only; never invent columns, SQL, or question sentences."
)


def _table_column_items(
    table: Table,
    columns: list[tuple[str, str, bool]],
    fk_cols: set[str],
    probe: dict[str, Any],
) -> list[dict[str, Any]]:
    col_stats = probe.get("columns") or {}
    cols_out: list[dict[str, Any]] = []
    for name, typ, is_pk in columns:
        st = col_stats.get(name) or {}
        is_fk = name in fk_cols
        # 主键与普通外键跳过，但允许像 races.year 这类具业务分组语义的列参与分类
        if is_pk or (is_fk and _camel_to_snake(name) != "year" and not _camel_to_snake(name).endswith("_year")):
            continue
        item: dict[str, Any] = {
            "name": name,
            "type": typ,
            "description": st.get("description") or "",
        }
        if st.get("distinct_count") is not None:
            item["distinct_count"] = (
                f">{st['distinct_count'] - 1}" if st.get("distinct_capped") else st["distinct_count"]
            )
        if st.get("distinct_ratio") is not None:
            item["distinct_ratio"] = st["distinct_ratio"]
        if st.get("min") is not None or st.get("max") is not None:
            item["min"] = st.get("min")
            item["max"] = st.get("max")
        if st.get("sample_values"):
            item["samples"] = st["sample_values"]
        cols_out.append(item)
    return cols_out


def _build_classify_payload(
    batch: list[tuple[Table, list[tuple[str, str, bool]], set[str], dict[str, Any], str]],
    *,
    col_slice: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    payload: list[dict[str, Any]] = []
    for table, columns, fk_cols, probe, sys_desc in batch:
        pks = [name for name, _typ, is_pk in columns if is_pk]
        cols_out = col_slice if (col_slice is not None and len(batch) == 1) else _table_column_items(table, columns, fk_cols, probe)
        payload.append({
            "table_ref": table.ref,
            "system_description": sys_desc,
            "table_name": table.name,
            "table_description": table.description or "",
            "grain": table.grain or "",
            "primary_keys": pks,
            "foreign_keys": [f"{fk.get('column')}->{fk.get('references_table')}.{fk.get('references_column')}" for fk in table.foreign_keys],
            "columns": cols_out,
        })
    return payload


def _merge_classification(base: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    if not merged.get("entity_display_name") and extra.get("entity_display_name"):
        merged["entity_display_name"] = extra["entity_display_name"]
    if not merged.get("description") and extra.get("description"):
        merged["description"] = extra["description"]
    merged["count_metric_aliases"] = list(dict.fromkeys([
        *(merged.get("count_metric_aliases") or []),
        *(extra.get("count_metric_aliases") or []),
    ]))
    cols = dict(merged.get("columns") or {})
    cols.update(extra.get("columns") or {})
    merged["columns"] = cols
    return merged


def _sanitize_table_classification(
    raw: dict[str, Any],
    valid_cols: set[str],
) -> dict[str, Any]:
    kind = str(raw.get("table_kind") or "event_fact").strip().casefold()
    if kind not in _VALID_TABLE_KINDS:
        kind = "event_fact"
    cols_in = raw.get("columns") if isinstance(raw.get("columns"), dict) else {}
    cleaned_cols: dict[str, dict[str, Any]] = {}
    for col_name, info in cols_in.items():
        if col_name not in valid_cols or not isinstance(info, dict):
            continue
        role = str(info.get("role") or "ignore").strip().casefold()
        if role not in _VALID_COLUMN_ROLES:
            role = "ignore"
        aliases = [str(a).strip() for a in (info.get("aliases") or []) if str(a).strip()]
        vl_raw = info.get("value_labels")
        value_labels: dict[str, list[str]] = {}
        if isinstance(vl_raw, dict):
            for k, vals in vl_raw.items():
                if str(k).strip() and isinstance(vals, list):
                    cleaned_v = [str(v).strip() for v in vals if str(v).strip()]
                    if cleaned_v:
                        value_labels[str(k).strip()] = cleaned_v
        cleaned_cols[col_name] = {
            "role": role,
            "aliases": list(dict.fromkeys(aliases)),
            "value_labels": value_labels,
            "description": str(info.get("description") or "").strip(),
        }
    return {
        "entity_display_name": str(raw.get("entity_display_name") or "").strip(),
        "table_kind": kind,
        "description": str(raw.get("description") or "").strip(),
        "count_metric_aliases": list(dict.fromkeys(
            str(a).strip() for a in (raw.get("count_metric_aliases") or []) if str(a).strip()
        )),
        "columns": cleaned_cols,
    }


def classify_table_semantics(
    table_entries: list[tuple[Table, list[tuple[str, str, bool]], set[str], dict[str, Any], str]],
    complete_fn: Any,
    *,
    batch_size: int = 2,
    max_cols_per_call: int = 15,
    stats: dict[str, int] | None = None,
) -> dict[str, dict[str, Any]]:
    """按表分批调用 LLM 对客观统计画像做语义分类；宽表按列自动分片，单批失败自动二分重试。"""
    if stats is not None:
        stats.update({"tables": len(table_entries), "classified": 0, "failed_batches": 0})
    if not table_entries:
        return {}
    results: dict[str, dict[str, Any]] = {}
    step = max(1, int(batch_size))
    col_cap = max(4, int(max_cols_per_call))

    def _run_wide_table(entry: tuple[Table, list[tuple[str, str, bool]], set[str], dict[str, Any], str]) -> None:
        table, columns, fk_cols, probe, _sys_desc = entry
        col_items = _table_column_items(table, columns, fk_cols, probe)
        valid_cols = {name for name, _typ, _is_pk in columns}
        chunks = [col_items[i : i + col_cap] for i in range(0, len(col_items), col_cap)] or [[]]
        merged: dict[str, Any] | None = None
        for chunk in chunks:
            messages = [
                {"role": "system", "content": _CLASSIFY_SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps(_build_classify_payload([entry], col_slice=chunk), ensure_ascii=False)},
            ]
            try:
                payload = complete_fn(messages)
            except ValueError:
                payload = None
            raw = payload.get(table.ref) or payload.get(table.name) if isinstance(payload, dict) else None
            if not isinstance(raw, dict):
                if stats is not None:
                    stats["failed_batches"] += 1
                continue
            sanitized = _sanitize_table_classification(raw, valid_cols)
            merged = sanitized if merged is None else _merge_classification(merged, sanitized)
        if merged is not None:
            results[table.ref] = merged
            if stats is not None:
                stats["classified"] += 1

    def _run_batch(batch: list[tuple[Table, list[tuple[str, str, bool]], set[str], dict[str, Any], str]]) -> None:
        if len(batch) == 1:
            table, columns, fk_cols, probe, _sys_desc = batch[0]
            if len(_table_column_items(table, columns, fk_cols, probe)) > col_cap:
                _run_wide_table(batch[0])
                return
        messages = [
            {"role": "system", "content": _CLASSIFY_SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(_build_classify_payload(batch), ensure_ascii=False)},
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
            # 单表仍失败（可能列较多截断）时尝试按更小列分片重试一次
            table, columns, fk_cols, probe, _sys_desc = batch[0]
            if len(_table_column_items(table, columns, fk_cols, probe)) > 6:
                _run_wide_table(batch[0])
                return
            if stats is not None:
                stats["failed_batches"] += 1
            return
        for table, columns, _fk_cols, _probe, _sys_desc in batch:
            raw = payload.get(table.ref) or payload.get(table.name)
            if not isinstance(raw, dict):
                continue
            valid_cols = {name for name, _typ, _is_pk in columns}
            results[table.ref] = _sanitize_table_classification(raw, valid_cols)
            if stats is not None:
                stats["classified"] += 1

    normal: list[tuple[Table, list[tuple[str, str, bool]], set[str], dict[str, Any], str]] = []
    for entry in table_entries:
        table, columns, fk_cols, probe, _sys_desc = entry
        if len(_table_column_items(table, columns, fk_cols, probe)) > col_cap:
            _run_wide_table(entry)
        else:
            normal.append(entry)
    for start in range(0, len(normal), step):
        _run_batch(normal[start : start + step])
    return results
