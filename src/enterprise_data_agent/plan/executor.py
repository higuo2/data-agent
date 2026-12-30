"""Read-only SQL rendering and execution over configured SQLite and MySQL sources.

The renderer is bounded to the contract: only SELECT over one fact source,
catalog-approved dimension joins on role-filtered dims, typed WHERE/GROUP BY,
aggregates SUM/COUNT/AVG/COUNT_DISTINCT/MIN/MAX, bound values, and an allowlist
for SQL identifiers. Identifiers are resolved exclusively from catalog
model/field ids; every literal is parameterized. It never renders mutation SQL,
never introduces subqueries/CTEs/window functions, and refuses plan shapes the
validator rejects.
"""
from __future__ import annotations
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Callable
from ..catalog import Catalog, Table
from ..connector import ConnectorError, ReadOnlyConnector, cast_text_expr, is_safe_identifier, open_connector, sample_distinct_values
from .plan_types import QueryPlan, composition_sides
from .queryplan import QueryPlanValidator
from .sql_renderer import SqlRenderer, _quote


def _combine_metric_rows(left: dict[str, Any], right: dict[str, Any], op: str) -> list[tuple]:
    left_cols = list(left.get("columns") or [])
    right_cols = list(right.get("columns") or [])
    if "metric_0" not in left_cols:
        return [tuple(row) for row in left.get("rows") or []]
    left_m = left_cols.index("metric_0")
    right_m = right_cols.index("metric_0") if "metric_0" in right_cols else None

    def key_of(cols: list[str], row: tuple, metric_idx: int) -> tuple:
        return tuple(row[i] for i in range(len(cols)) if i != metric_idx)

    right_map = {}
    if right_m is not None:
        for row in right.get("rows") or []:
            right_map[key_of(right_cols, row, right_m)] = row[right_m] or 0
    out = []
    seen = set()
    for row in left.get("rows") or []:
        row = list(row)
        key = key_of(left_cols, tuple(row), left_m)
        seen.add(key)
        if op == "divide":
            denom = right_map.get(key)
            num = row[left_m]
            if denom in (None, 0) or num is None:
                row[left_m] = None
            else:
                row[left_m] = num / denom
        else:
            row[left_m] = (row[left_m] or 0) - right_map.get(key, 0)
        out.append(tuple(row))
    if op == "divide":
        return out
    for key, value in right_map.items():
        if key in seen:
            continue
        new_row = []
        right_row = next(
            (r for r in (right.get("rows") or []) if key_of(right_cols, r, right_m or 0) == key),
            None,
        )
        for col in left_cols:
            if col == "metric_0":
                new_row.append(-(value or 0))
            elif right_row is not None and col in right_cols:
                new_row.append(right_row[right_cols.index(col)])
            else:
                new_row.append(None)
        out.append(tuple(new_row))
    return out


def _float_round_digits(qcfg: dict[str, Any]) -> int:
    raw = qcfg.get("float_round_digits", 6)
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0 or raw > 12:
        raise ValueError("config.query_plan.float_round_digits must be an integer between 0 and 12")
    return raw


def _normalize_rows(rows: list[tuple], digits: int) -> list[tuple]:
    def _norm_cell(cell: Any) -> Any:
        if isinstance(cell, Decimal):
            val = float(cell)
            return int(cell) if cell == int(cell) else round(val, digits)
        if isinstance(cell, (datetime, date)):
            return cell.isoformat()
        if isinstance(cell, float) and not isinstance(cell, bool):
            return round(cell, digits)
        return cell

    return [tuple(_norm_cell(cell) for cell in row) for row in rows]


class QueryExecutor:
    """Execute a validated plan against its read-only SQLite source; never mutates."""

    def __init__(
        self,
        catalog: Catalog,
        config: dict[str, Any] | None = None,
        connector_for: Callable[[Any], ReadOnlyConnector] | None = None,
    ):
        self.catalog = catalog
        self.config = config or {}
        self.validator = QueryPlanValidator(catalog, config)
        qcfg = self.config.get("query_plan", {})
        self._float_round_digits = _float_round_digits(qcfg)
        self.renderer = SqlRenderer(qcfg.get("time_bucket_sql"), qcfg.get("time_bucket_sql_by_engine"))
        self._connector_for = connector_for or (lambda target: open_connector(target, self.config))

    def execute(self, plan: QueryPlan) -> dict[str, Any]:
        validation = self.validator.validate(plan)
        if not validation.valid:
            return {
                "ok": False,
                "issues": [i.issue_type for i in validation.issues],
                "details": [f"{i.path}: {i.detail}" for i in validation.issues],
            }
        if str(plan.query_mode or "").casefold() == "composite":
            return self._execute_composite(plan)
        if str(plan.query_mode or "").casefold() == "master_detail":
            return self._execute_master_detail(plan)
        if plan.unique_key:
            probe = self._probe_unique_key(plan, plan.unique_key)
            if probe is not None:
                return probe
        elif self._needs_one_to_many_uniqueness_probe(plan):
            probe = self._probe_fact_primary_key_uniqueness(plan)
            if probe is not None:
                return probe
        sql, params = self.renderer.render(plan, self.catalog)
        table = self._fact_table(plan)
        mode = str(plan.query_mode or "").casefold()
        truncated = False
        ties_meta: dict[str, Any] = {}
        already_normalized = False
        if mode in {"distinct_values", "row_sample"} and int(plan.limit) > 0:
            probe_sql, probe_params = self.renderer.render(replace(plan, limit=int(plan.limit) + 1), self.catalog)
            cols, rows = self._query(table.target, probe_sql, probe_params)
            if len(rows) > int(plan.limit):
                truncated = True
                rows = rows[:int(plan.limit)]
        elif mode == "aggregate" and plan.order_by and plan.dimensions and int(plan.limit) > 0:
            qcfg = self.config.get("query_plan") or {}
            max_limit = int(qcfg.get("max_limit", 1000))
            tie_extra = min(max(int(qcfg.get("top_n_tie_overfetch", 20)), 0), 100)
            n = int(plan.limit)
            if tie_extra > 0 and n < max_limit:
                existing_targets = {str(item.get("target") or "") for item in plan.order_by}
                probe_orders = list(plan.order_by)
                for i in range(len(plan.dimensions)):
                    dim_alias = f"dim_{i}"
                    if dim_alias not in existing_targets:
                        probe_orders.append({"target": dim_alias, "descending": False})
                probe_limit = min(n + tie_extra, max_limit)
                probe_plan = replace(plan, limit=probe_limit, order_by=tuple(probe_orders))
                probe_sql, probe_params = self.renderer.render(probe_plan, self.catalog)
                cols, raw_rows = self._query(table.target, probe_sql, probe_params)
                rows = _normalize_rows(raw_rows, self._float_round_digits)
                already_normalized = True
                sort_target = str(plan.order_by[0].get("target") or "")
                sort_idx = cols.index(sort_target) if sort_target in cols else None
                if len(rows) > n and sort_idx is not None:
                    boundary = rows[n - 1][sort_idx]
                    if rows[n][sort_idx] == boundary:
                        kept = list(rows[:n])
                        for extra_row in rows[n:]:
                            if extra_row[sort_idx] == boundary:
                                kept.append(extra_row)
                            else:
                                break
                        ties_meta = {
                            "ties_included": True,
                            "top_n": n,
                            "tied_at_rank": n,
                            "tie_value": boundary,
                        }
                        if len(kept) == probe_limit:
                            truncated = True
                            ties_meta["ties_truncated"] = True
                        rows = kept
                    else:
                        rows = rows[:n]
            else:
                cols, rows = self._query(table.target, sql, params)
        else:
            cols, rows = self._query(table.target, sql, params)
        if mode == "point_lookup" and plan.validity and not rows:
            expired = self._expired_mapping(plan)
            if expired:
                return {
                    "ok": False,
                    "issues": ["mapping_expired"],
                    "expired": expired,
                    "sql": sql,
                    "params": params,
                    "columns": [],
                    "rows": [],
                    "row_count": 0,
                }
        if plan.label and rows:
            cols, rows = self._attach_label(plan, cols, rows)
        if plan.entity_mapping:
            return self._apply_mapping(plan, sql, params, cols, rows)
        if not already_normalized:
            rows = _normalize_rows(rows, self._float_round_digits)
        out: dict[str, Any] = {"ok": True, "sql": sql, "params": params, "columns": cols, "rows": rows, "row_count": len(rows)}
        if truncated:
            out["truncated"] = True
        if ties_meta:
            out.update(ties_meta)
        return out

    def lookup_values(
        self,
        field_id: str,
        wanted: tuple[str, ...],
        sample_limit: int,
    ) -> tuple[list[str], list[str]] | None:
        """(不在列里的值, 列上的取值样本)。列读不到时返回 None，调用方不要据此澄清。"""
        table_ref, _, column = str(field_id).rpartition(".")
        table = next((item for item in self.catalog.tables if item.ref == table_ref), None)
        if table is None:
            return None
        limit = max(int(sample_limit), 1)
        values = sample_distinct_values(self._connector_for, table, column, limit, overfetch=1)
        if values is None:
            return None
        truncated = len(values) > limit
        sample = values[:limit]
        missing: list[str] = []
        for value in wanted:
            text = str(value)
            if text in sample:
                continue
            if not truncated:
                missing.append(text)
                continue
            try:
                cast_expr = cast_text_expr(_quote(column, table.engine), table.engine)
                _, found = self._query(
                    table.target,
                    f"SELECT 1 FROM {_quote(table.name, table.engine)} WHERE {cast_expr} = ? LIMIT 1",
                    [text],
                )
            except (ConnectorError, ValueError, OSError):
                return None
            if not found:
                missing.append(text)
        return missing, sample

    def _query(self, target: Any, sql: str, params: list[Any]) -> tuple[list[str], list[tuple]]:
        return self._connector_for(target).execute(sql, params)

    def _needs_one_to_many_uniqueness_probe(self, plan: QueryPlan) -> bool:
        """Any aggregate plan joining a 1:N edge (even with role_filter/current_filter)
        must verify at runtime that the join restores at most one row per fact key."""
        if str(plan.query_mode or "").casefold() != "aggregate" or not plan.joins:
            return False
        rels = self.validator.relationships_by_id
        for join in plan.joins:
            rel = rels.get(str(join.get("relationship_id") or ""))
            if rel and str(rel.get("cardinality") or "").casefold() == "one_to_many":
                return True
        return False

    def _probe_fact_primary_key_uniqueness(self, plan: QueryPlan) -> dict[str, Any] | None:
        table = self._fact_table(plan)
        pk_cols = [col.name for col in table.columns if col.primary_key]
        if not pk_cols:
            return {
                "ok": False,
                "issues": ["fanout_risk"],
                "details": [f"cannot prove 1:N join uniqueness: fact {table.ref!r} declares no primary key"],
            }
        key: str | list[str] = pk_cols[0] if len(pk_cols) == 1 else pk_cols
        return self._probe_unique_key(plan, key)

    def _probe_unique_key(self, plan: QueryPlan, unique_key: str | list[str] | None = None) -> dict[str, Any] | None:
        key = unique_key if unique_key is not None else str(plan.unique_key)
        sql, params = self.renderer.uniqueness_sql(plan, self.catalog, key)
        table = self._fact_table(plan)
        _, rows = self._query(table.target, sql, params)
        if rows:
            return {
                "ok": False,
                "issues": ["fanout_risk"],
                "details": [f"unique_key {key!r} is not unique after filters/joins"],
            }
        return None

    def _execute_master_detail(self, plan: QueryPlan) -> dict[str, Any]:
        """两条独立只读查询：主表点查 + 从表按外键过滤的行样本。不 JOIN，从表永不聚合。
        从表多探一行（limit+1）来给出准确的 truncated 标志，返回时仍按配置的 limit 截断。"""
        master = replace(plan, query_mode="point_lookup", detail=None)
        master_result = self.execute(master)
        if not master_result.get("ok"):
            return master_result
        detail = QueryPlan.from_json(plan.detail or {})
        detail_result = self.execute(replace(detail, limit=int(detail.limit) + 1))
        if not detail_result.get("ok"):
            return detail_result
        limit = int(detail.limit)
        rows = list(detail_result.get("rows") or [])
        truncated = len(rows) > limit
        kept = rows[:limit]
        out = dict(master_result)
        out["sql"] = f"{master_result.get('sql')}; {detail_result.get('sql')}"
        out["params"] = list(master_result.get("params") or []) + list(detail_result.get("params") or [])
        out["detail"] = {
            "sql": detail_result.get("sql"),
            "params": detail_result.get("params"),
            "columns": detail_result.get("columns"),
            "rows": kept,
            "row_count": len(kept),
            "truncated": truncated,
        }
        return out

    def _execute_composite(self, plan: QueryPlan) -> dict[str, Any]:
        spec = plan.composition or {}
        op = str(spec.get("op") or "").casefold()
        sides = composition_sides(op)
        if not sides:
            return {"ok": False, "issues": ["unsupported_query_mode"], "details": [f"composition op {op!r}"]}
        left = self.execute(QueryPlan.from_json(spec.get(sides[0]) or {}))
        if not left.get("ok"):
            return left
        right = self.execute(QueryPlan.from_json(spec.get(sides[1]) or {}))
        if not right.get("ok"):
            return right
        rows = _normalize_rows(_combine_metric_rows(left, right, op), self._float_round_digits)
        return {
            "ok": True,
            "sql": f"{left.get('sql')}; {right.get('sql')}",
            "params": list(left.get("params") or []) + list(right.get("params") or []),
            "columns": list(left.get("columns") or []),
            "rows": rows,
            "row_count": len(rows),
        }

    def _apply_mapping(
        self,
        plan: QueryPlan,
        sql: str,
        params: list[Any],
        columns: list[str],
        rows: list[tuple],
    ) -> dict[str, Any]:
        mapping = plan.entity_mapping or {}
        entity = next(
            (item for item in self.catalog.ontology.get("canonical_entities", [])
             if str(item.get("id") or "") == str(mapping.get("entity_id") or "")),
            None,
        )
        if entity is None:
            return {"ok": False, "issues": ["unknown_model"], "details": ["canonical entity missing"]}
        source_field = str(mapping.get("source_field_id") or "")
        dim_index = next(
            (i for i, d in enumerate(plan.dimensions) if d.get("field_id") == source_field),
            None,
        )
        if dim_index is None:
            return {"ok": False, "issues": ["unknown_field"], "details": ["mapping dimension missing"]}
        dim_col = f"dim_{dim_index}"
        if dim_col not in columns:
            return {"ok": False, "issues": ["unknown_field"], "details": [f"missing {dim_col}"]}
        mapped, err = self._load_canonical_map(entity, source_field.split(".", 1)[0], str(mapping.get("as_of") or ""))
        if err is not None:
            return err
        metric_idx = columns.index("metric_0") if "metric_0" in columns else 0
        dim_idx = columns.index(dim_col)
        aligned = self._merge_canonical_rows(rows, mapped or {}, dim_idx, metric_idx)
        canonical_filter = str(mapping.get("canonical_filter") or "")
        if canonical_filter:
            # 规范实体过滤在映射合并之后做：源 id 分组已并到 canonical，直接等值比。
            aligned = [row for row in aligned if str(row[dim_idx]) == canonical_filter]
        aligned.sort(key=lambda item: item[metric_idx] or 0, reverse=bool(mapping.get("descending", True)))
        top_n = mapping.get("top_n")
        if top_n:
            aligned = self._top_n_per_currency(aligned, columns, int(top_n))
        if entity.get("label_field") and aligned:
            aligned = self._relabel(entity, dim_idx, aligned)
        out_rows = _normalize_rows([tuple(item) for item in aligned], self._float_round_digits)
        return {
            "ok": True,
            "sql": sql,
            "params": params,
            "columns": columns,
            "rows": out_rows,
            "row_count": len(out_rows),
        }

    def _load_canonical_map(
        self,
        entity: dict[str, Any],
        source_system: str,
        as_of: str,
    ) -> tuple[dict[str, str] | None, dict[str, Any] | None]:
        map_ref = str(entity.get("mapping_table") or "")
        map_table = next((t for t in self.catalog.tables if t.ref == map_ref), None)
        if map_table is None:
            return None, {"ok": False, "issues": ["unknown_model"], "details": [f"unknown mapping table {map_ref}"]}
        cols = dict(entity.get("mapping_columns") or {})
        source_col = str(cols.get("source_key") or "")
        canonical_col = str(cols.get("canonical_key") or "")
        system_col = str(cols.get("source_system") or "")
        from_col = str(cols.get("valid_from") or "")
        to_col = str(cols.get("valid_to") or "")
        required_cols = [source_col, canonical_col, system_col, from_col, to_col]
        map_cols = {c.name for c in map_table.columns}
        if not is_safe_identifier(map_table.name) or any(
            not is_safe_identifier(name) or name not in map_cols for name in required_cols
        ):
            return None, {"ok": False, "issues": ["unknown_field"], "details": ["mapping columns are not valid catalog identifiers"]}
        eng = map_table.engine
        map_sql = (
            f"SELECT {_quote(source_col, eng, allowlist=map_cols)}, {_quote(canonical_col, eng, allowlist=map_cols)} "
            f"FROM {_quote(map_table.name, eng, allowlist={map_table.name})} "
            f"WHERE {_quote(system_col, eng, allowlist=map_cols)} = ? AND {_quote(from_col, eng, allowlist=map_cols)} <= ? "
            f"AND ({_quote(to_col, eng, allowlist=map_cols)} IS NULL OR {_quote(to_col, eng, allowlist=map_cols)} >= ?)"
        )
        _, map_rows = self._query(map_table.target, map_sql, [source_system, as_of, as_of])
        mapped: dict[str, str] = {}
        for source_id, canonical_id in map_rows:
            if source_id in mapped and mapped[source_id] != canonical_id:
                return None, {
                    "ok": False,
                    "issues": ["fanout_risk"],
                    "details": [f"source id {source_id!r} maps to multiple canonical keys"],
                }
            mapped[str(source_id)] = str(canonical_id)
        return mapped, None

    @staticmethod
    def _merge_canonical_rows(
        rows: list[tuple],
        mapped: dict[str, str],
        dim_idx: int,
        metric_idx: int,
    ) -> list[list]:
        grouped: dict[tuple, list] = {}
        for row in rows:
            canonical = mapped.get(str(row[dim_idx]))
            if not canonical:
                continue
            new_row = list(row)
            new_row[dim_idx] = canonical
            key = tuple(new_row[i] if i != metric_idx else None for i in range(len(new_row)))
            current = grouped.get(key)
            if current is None:
                grouped[key] = new_row
            else:
                current[metric_idx] = (current[metric_idx] or 0) + (new_row[metric_idx] or 0)
        return list(grouped.values())

    @staticmethod
    def _top_n_per_currency(rows: list[list], columns: list[str], top_n: int) -> list[list]:
        """top_n 按币种分组取：跨币种按原始数值排名在方法学上不成立（汇率政策未建模），
        每个币种各出 top_n 名。行已按指标降序，分组过滤保序。"""
        if "currency" not in columns:
            return rows[:top_n]
        cidx = columns.index("currency")
        kept: dict[str, int] = {}
        out = []
        for row in rows:
            currency = str(row[cidx])
            if kept.get(currency, 0) >= top_n:
                continue
            kept[currency] = kept.get(currency, 0) + 1
            out.append(row)
        return out

    def _lookup_label_map(
        self,
        table_ref: str,
        key_col: str,
        label_col: str,
        ids: list[Any],
    ) -> dict[str, Any] | None:
        table = next((t for t in self.catalog.tables if t.ref == table_ref), None)
        if table is None or not ids:
            return None
        col_allowlist = {c.name for c in table.columns}
        if not is_safe_identifier(table.name) or not all(
            is_safe_identifier(name) and name in col_allowlist for name in (key_col, label_col)
        ):
            return None
        marks = ", ".join("?" for _ in ids)
        eng = table.engine
        label_sql = (
            f"SELECT {_quote(key_col, eng, allowlist=col_allowlist)}, {_quote(label_col, eng, allowlist=col_allowlist)} "
            f"FROM {_quote(table.name, eng, allowlist={table.name})} "
            f"WHERE {_quote(key_col, eng, allowlist=col_allowlist)} IN ({marks})"
        )
        _, labels = self._query(table.target, label_sql, ids)
        return {str(ident): label for ident, label in labels}

    def resolve_entity_key(
        self,
        table_ref: str,
        match_col: str,
        target_col: str,
        value: Any,
    ) -> tuple[Any | None, str | None]:
        """跨系统只读主键解析：由已声明的业务编号查回唯一的规范实体 ID。"""
        table = next((t for t in self.catalog.tables if t.ref == table_ref), None)
        if table is None:
            return None, "insufficient_evidence"
        cols = {c.name for c in table.columns}
        if match_col not in cols or target_col not in cols:
            return None, "insufficient_evidence"
        if not is_safe_identifier(table.name) or not all(is_safe_identifier(name) for name in (match_col, target_col)):
            return None, "insufficient_evidence"
        eng = table.engine
        sql = (
            f"SELECT DISTINCT {_quote(target_col, eng, allowlist=cols)} FROM {_quote(table.name, eng, allowlist={table.name})} "
            f"WHERE {_quote(match_col, eng, allowlist=cols)} = ? LIMIT 2"
        )
        _, rows = self._query(table.target, sql, [value])
        if len(rows) == 1:
            return rows[0][0], None
        if len(rows) > 1:
            return None, "unresolved_ambiguity"
        return None, None

    def _relabel(self, entity: dict[str, Any], dim_idx: int, rows: list[list]) -> list[list]:
        table_ref, _, column = str(entity.get("label_field") or "").rpartition(".")
        id_field = str(entity.get("canonical_key") or "").rpartition(".")[2]
        names = self._lookup_label_map(table_ref, id_field, column, [row[dim_idx] for row in rows])
        if names is None:
            return rows
        for row in rows:
            row[dim_idx] = names.get(str(row[dim_idx]), row[dim_idx])
        return rows

    def _expired_mapping(self, plan: QueryPlan) -> dict[str, Any] | None:
        validity = plan.validity or {}
        canonical = str(validity.get("canonical") or "")
        valid_to = str(validity.get("valid_to") or "")
        if not canonical or not valid_to:
            return None
        probe = replace(plan, validity=None, projection=(canonical, valid_to), label=None)
        sql, params = self.renderer.render(probe, self.catalog)
        table = self._fact_table(probe)
        _, rows = self._query(table.target, sql, params)
        if not rows:
            return None
        return {"canonical": rows[0][0], "valid_to": rows[0][1]}

    def _attach_label(
        self,
        plan: QueryPlan,
        columns: list[str],
        rows: list[tuple],
    ) -> tuple[list[str], list[tuple]]:
        spec = plan.label or {}
        source = str(spec.get("from_column") or "")
        if source not in columns:
            return columns, rows
        index = columns.index(source)
        column = str(spec.get("column") or "")
        names = self._lookup_label_map(
            str(spec.get("table") or ""),
            str(spec.get("key") or ""),
            column,
            [row[index] for row in rows],
        )
        if names is None:
            return columns, rows
        attached = [tuple(row) + (names.get(str(row[index])),) for row in rows]
        return [*columns, column], attached

    def _fact_table(self, plan: QueryPlan) -> Table:
        model_id = str(plan.fact.get("model_id") or "")
        return next(t for t in self.catalog.tables if t.ref == model_id)
