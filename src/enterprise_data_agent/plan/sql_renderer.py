"""Stateless SQL dialect renderer for validated QueryPlans (SQLite & MySQL).

Renders bounded SELECT queries over one fact source, catalog-approved dimension
joins, typed WHERE/GROUP BY, aggregates SUM/COUNT/AVG/COUNT_DISTINCT, bound
values, and an identifier allowlist. Never renders mutation SQL, subqueries,
CTEs, or window functions.
"""
from __future__ import annotations
from typing import Any
from ..catalog import Catalog
from ..connector import is_strict_identifier, quote_identifier
from .plan_types import QueryPlan

_OP_SQL = {
    "eq": "=",
    "ne": "<>",
    "gt": ">",
    "gte": ">=",
    "lt": "<",
    "lte": "<=",
}

_DEFAULT_TIME_BUCKET_BY_ENGINE = {
    "sqlite": {
        "day": "strftime('%Y-%m-%d', {col})",
        "month": "strftime('%Y-%m', {col})",
        "year": "strftime('%Y', {col})",
        "quarter": "strftime('%Y', {col}) || 'Q' || ((CAST(strftime('%m', {col}) AS INTEGER) - 1) / 3 + 1)",
    },
    "mysql": {
        "day": "DATE_FORMAT({col}, '%Y-%m-%d')",
        "month": "DATE_FORMAT({col}, '%Y-%m')",
        "year": "DATE_FORMAT({col}, '%Y')",
        "quarter": "CONCAT(YEAR({col}), 'Q', QUARTER({col}))",
    },
}


def _quote(ident: str, engine: str = "sqlite", *, allowlist: set[str] | frozenset[str] | None = None) -> str:
    return quote_identifier(ident, engine, allowlist=allowlist)


def _catalog_table_cols(table_ref: str, catalog: Catalog) -> tuple[str, set[str]]:
    table = next((t for t in catalog.tables if t.ref == table_ref), None)
    if table is None:
        raise ValueError(f"unknown catalog table {table_ref!r}")
    return table.name, {c.name for c in table.columns}


def _split_field(field_ref: str) -> tuple[str, str, str]:
    """`system.table.column` -> (system, table, column)."""
    parts = str(field_ref).split(".")
    if len(parts) != 3 or not all(parts):
        raise ValueError(f"field reference must be system.table.column: {field_ref!r}")
    return parts[0], parts[1], parts[2]


def _agg_alias(idx: int) -> str:
    return f"metric_{idx}"


def _dim_alias(idx: int) -> str:
    return f"dim_{idx}"


class SqlRenderer:
    """Render a validated QueryPlan into dialect-appropriate SQL text plus bound parameters."""

    def __init__(
        self,
        time_bucket_sql: dict[str, str] | None = None,
        time_bucket_sql_by_engine: dict[str, dict[str, str]] | None = None,
    ):
        self.time_bucket_sql = time_bucket_sql or dict(_DEFAULT_TIME_BUCKET_BY_ENGINE["sqlite"])
        merged: dict[str, dict[str, str]] = {
            "sqlite": dict(self.time_bucket_sql),
            "mysql": dict(_DEFAULT_TIME_BUCKET_BY_ENGINE["mysql"]),
        }
        if isinstance(time_bucket_sql_by_engine, dict):
            for eng, mapping in time_bucket_sql_by_engine.items():
                if isinstance(mapping, dict):
                    merged[str(eng).casefold()] = dict(mapping)
        self.time_bucket_sql_by_engine = merged

    def render(self, plan: QueryPlan, catalog: Catalog) -> tuple[str, list[Any]]:
        engine = catalog.engine_for_system(plan.source_id)
        mode = str(plan.query_mode or "").casefold()
        if mode == "point_lookup":
            return self._render_point_lookup(plan, catalog, engine)
        if mode == "row_sample":
            return self._render_row_sample(plan, catalog, engine)
        if mode == "distinct_values":
            return self._render_distinct_values(plan, catalog, engine)
        return self._render_aggregate(plan, catalog, engine)

    # -- helpers -----------------------------------------------------------

    def _rel(self, relationship_id: Any, catalog: Catalog) -> dict[str, Any]:
        rel_map = {str(r.get("id")): r for r in catalog.ontology.get("relationships", [])}
        rel = rel_map.get(str(relationship_id or ""))
        if rel is None:
            raise ValueError(f"unapproved or unknown relationship {relationship_id!r}")
        return rel

    def _rel_dim_table(self, join: dict[str, Any], rel: dict[str, Any]) -> str:
        dim_ref = str(join.get("dimension_model_id") or "")
        if dim_ref:
            return dim_ref
        return str(rel.get("to") or "").rpartition(".")[0]

    def _qualified(self, field_ref: str, plan: QueryPlan, catalog: Catalog, engine: str) -> tuple[str, str, str, str]:
        """Return (alias, table, column, fully-qualified SQL ref) for a catalog-allowlisted field."""
        sys_id, table, column = _split_field(field_ref)
        table_ref = f"{sys_id}.{table}"
        _, col_allowlist = _catalog_table_cols(table_ref, catalog)
        alias = self._table_alias(table_ref, plan, catalog)
        return alias, table, column, f"{alias}.{_quote(column, engine, allowlist=col_allowlist)}"

    # -- aggregate ---------------------------------------------------------

    def _agg_expr(self, m: dict[str, Any], plan: QueryPlan, catalog: Catalog, engine: str) -> str:
        _, _, _, qref = self._qualified(m["field_id"], plan, catalog, engine)
        agg = str(m.get("aggregate") or "").casefold()
        if agg == "count":
            return "COUNT(*)"
        if agg == "count_distinct":
            return f"COUNT(DISTINCT {qref})"
        if agg in {"sum", "avg", "min", "max"}:
            return f"{agg.upper()}({qref})"
        raise ValueError(f"unsupported aggregate: {m.get('aggregate')!r}")

    def _render_aggregate(self, plan: QueryPlan, catalog: Catalog, engine: str) -> tuple[str, list[Any]]:
        params: list[Any] = []
        selects: list[str] = []
        group_cols: list[str] = []
        for i, m in enumerate(plan.metrics):
            expr = self._agg_expr(m, plan, catalog, engine)
            selects.append(f"{expr} AS {_quote(_agg_alias(i), engine)}")
        for i, d in enumerate(plan.dimensions):
            _, _, _, qref = self._qualified(d["field_id"], plan, catalog, engine)
            selects.append(f"{qref} AS {_quote(_dim_alias(i), engine)}")
            group_cols.append(qref)
        if plan.currency_policy and str(plan.currency_policy.get("mode") or "").casefold() == "group_by_currency":
            _, _, _, qref = self._qualified(plan.currency_policy["currency_field_id"], plan, catalog, engine)
            selects.append(f"{qref} AS {_quote('currency', engine)}")
            group_cols.append(qref)
        if plan.time_bucket:
            expr = self._bucket_expr(plan, catalog, engine)
            selects.append(f"{expr} AS {_quote('time_bucket', engine)}")
            group_cols.append(expr)

        from_sql = self._from_where(plan, catalog, params, engine)
        sql = f"SELECT {', '.join(selects)} {from_sql}"
        if group_cols:
            sql += " GROUP BY " + ", ".join(group_cols)
        if plan.having:
            # 统一渲染完整聚合表达式（不依赖 SELECT 别名），保证 SQLite 与 MySQL 双引擎完全兼容。
            metrics_by_id = {str(m.get("metric_id") or ""): m for m in plan.metrics}
            having_clauses: list[str] = []
            for h in plan.having:
                mid = str(h.get("metric_id") or "")
                m = metrics_by_id.get(mid)
                if m is None:
                    raise ValueError(f"having metric_id not in plan.metrics: {mid!r}")
                op = str(h.get("op") or "").casefold()
                if op not in _OP_SQL:
                    raise ValueError(f"unsupported having op: {op!r}")
                val = h.get("value")
                if val is None or isinstance(val, bool) or not isinstance(val, (int, float)):
                    raise ValueError(f"having value must be numeric: {val!r}")
                expr = self._agg_expr(m, plan, catalog, engine)
                having_clauses.append(f"{expr} {_OP_SQL[op]} ?")
                params.append(val)
            if having_clauses:
                sql += " HAVING " + " AND ".join(having_clauses)
        if plan.order_by:
            orders = []
            for item in plan.order_by:
                target = str(item.get("target") or "")
                if not is_strict_identifier(target):
                    raise ValueError(f"identifier not allowed: {target!r}")
                direction = "DESC" if item.get("descending") else "ASC"
                orders.append(f"{_quote(target, engine)} {direction}")
            sql += " ORDER BY " + ", ".join(orders)
        sql += f" LIMIT {int(plan.limit)}"
        return sql, params

    def _bucket_expr(self, plan: QueryPlan, catalog: Catalog, engine: str) -> str:
        grain = str((plan.time_bucket or {}).get("grain") or "").casefold()
        templates = self.time_bucket_sql_by_engine.get(engine) or self.time_bucket_sql
        template = templates.get(grain)
        if not template or "{col}" not in template:
            raise ValueError(f"unsupported time bucket grain {grain!r} for engine {engine!r}")
        _, _, _, qref = self._qualified(str((plan.time_bucket or {}).get("field_id") or ""), plan, catalog, engine)
        return template.replace("{col}", qref)

    def _from_where(self, plan: QueryPlan, catalog: Catalog, params: list[Any], engine: str) -> str:
        fact_ref = str(plan.fact.get("model_id") or "")
        fact_table, _ = _catalog_table_cols(fact_ref, catalog)
        sql = f"FROM {_quote(fact_table, engine, allowlist={fact_table})} AS f"
        for i, join in enumerate(plan.joins):
            rel = self._rel(join.get("relationship_id"), catalog)
            left_ref = str(join.get("from_model_id") or fact_ref)
            left_alias = self._table_alias(left_ref, plan, catalog)
            _, left_cols = _catalog_table_cols(left_ref, catalog)
            _, _, f_col = _split_field(str(rel.get("from") or ""))
            d_sys, d_tbl, d_col = _split_field(str(rel.get("to") or ""))
            d_ref = f"{d_sys}.{d_tbl}"
            d_table_name, d_cols = _catalog_table_cols(d_ref, catalog)
            on = (
                f"{left_alias}.{_quote(f_col, engine, allowlist=left_cols)} = "
                f"d{i}.{_quote(d_col, engine, allowlist=d_cols)}"
            )
            for extra in (join.get("role_filter"), join.get("current_filter")):
                if not extra:
                    continue
                _, _, extra_col = _split_field(str(extra.get("field_id") or ""))
                params.append(extra.get("value"))
                on += f" AND d{i}.{_quote(extra_col, engine, allowlist=d_cols)} = ?"
            sql += f" INNER JOIN {_quote(d_table_name, engine, allowlist={d_table_name})} AS d{i} ON {on}"
        where = self._build_where(plan.filters, plan, catalog, params, engine)
        where.extend(self._time_clauses(plan, catalog, params, engine))
        if where:
            sql += " WHERE " + " AND ".join(where)
        return sql

    def uniqueness_sql(
        self,
        plan: QueryPlan,
        catalog: Catalog,
        unique_key: str | tuple[str, ...] | list[str],
    ) -> tuple[str, list[Any]]:
        engine = catalog.engine_for_system(plan.source_id)
        params: list[Any] = []
        keys = [unique_key] if isinstance(unique_key, str) else list(unique_key)
        qrefs = []
        for item in keys:
            field = item if "." in item else f"{plan.fact.get('model_id')}.{item}"
            _, _, _, qref = self._qualified(field, plan, catalog, engine)
            qrefs.append(qref)
        from_sql = self._from_where(plan, catalog, params, engine)
        sql = (
            f"SELECT 1 {from_sql} GROUP BY {', '.join(qrefs)} "
            f"HAVING COUNT(*) > 1 LIMIT 1"
        )
        return sql, params

    # -- point lookup / row sample / distinct ------------------------------

    def _render_row_sample(self, plan: QueryPlan, catalog: Catalog, engine: str) -> tuple[str, list[Any]]:
        fact_ref = str(plan.fact.get("model_id") or "")
        fact_name, col_allowlist = _catalog_table_cols(fact_ref, catalog)
        fact = next(table for table in catalog.tables if table.ref == fact_ref)
        proj_names = list(plan.projection) if plan.projection else [column.name for column in fact.columns]
        columns = ", ".join(f"f.{_quote(name, engine, allowlist=col_allowlist)}" for name in proj_names)
        params: list[Any] = []
        where = self._build_where(list(plan.filters), plan, catalog, params, engine)
        where.extend(self._validity_clauses(plan, params, engine, allowlist=col_allowlist))
        sql = f"SELECT {columns} FROM {_quote(fact_name, engine, allowlist={fact_name})} AS f"
        if where:
            sql += " WHERE " + " AND ".join(where)
        if plan.order_by:
            orders = []
            for item in plan.order_by:
                target = str(item.get("target") or "")
                direction = "DESC" if item.get("descending") else "ASC"
                orders.append(f"f.{_quote(target, engine, allowlist=col_allowlist)} {direction}")
            sql += " ORDER BY " + ", ".join(orders)
        sql += f" LIMIT {int(plan.limit)}"
        return sql, params

    def _render_distinct_values(self, plan: QueryPlan, catalog: Catalog, engine: str) -> tuple[str, list[Any]]:
        fact_ref = str(plan.fact.get("model_id") or "")
        fact_name, _ = _catalog_table_cols(fact_ref, catalog)
        params: list[Any] = []
        selects: list[str] = []
        where: list[str] = []
        for i, dim in enumerate(plan.dimensions):
            _, _, _, qref = self._qualified(str(dim.get("field_id") or ""), plan, catalog, engine)
            selects.append(f"{qref} AS {_quote(_dim_alias(i), engine)}")
            where.append(f"{qref} IS NOT NULL")
        where.extend(self._build_where(list(plan.filters), plan, catalog, params, engine))
        sql = f"SELECT DISTINCT {', '.join(selects)} FROM {_quote(fact_name, engine, allowlist={fact_name})} AS f"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += f" LIMIT {int(plan.limit)}"
        return sql, params

    def _render_point_lookup(self, plan: QueryPlan, catalog: Catalog, engine: str) -> tuple[str, list[Any]]:
        params: list[Any] = []
        fact_ref = str(plan.fact.get("model_id") or "")
        fact_name, col_allowlist = _catalog_table_cols(fact_ref, catalog)
        where = self._build_where(plan.filters, plan, catalog, params, engine)
        where.extend(self._time_clauses(plan, catalog, params, engine))
        where.extend(self._validity_clauses(plan, params, engine, allowlist=col_allowlist))
        if plan.projection:
            selected = ", ".join(f"f.{_quote(name, engine, allowlist=col_allowlist)}" for name in plan.projection)
        else:
            selected = "*"
        sql = f"SELECT {selected} FROM {_quote(fact_name, engine, allowlist={fact_name})} AS f"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += f" LIMIT {int(plan.limit)}"
        return sql, params

    @staticmethod
    def _validity_clauses(
        plan: QueryPlan,
        params: list[Any],
        engine: str = "sqlite",
        *,
        allowlist: set[str] | frozenset[str] | None = None,
    ) -> list[str]:
        validity = plan.validity or {}
        valid_from = str(validity.get("valid_from") or "")
        valid_to = str(validity.get("valid_to") or "")
        as_of = str(validity.get("as_of") or "")
        if not (valid_from and valid_to and as_of):
            return []
        params.append(as_of)
        params.append(as_of)
        return [
            f"f.{_quote(valid_from, engine, allowlist=allowlist)} <= ?",
            f"(f.{_quote(valid_to, engine, allowlist=allowlist)} IS NULL OR f.{_quote(valid_to, engine, allowlist=allowlist)} >= ?)",
        ]

    # -- filters -----------------------------------------------------------

    def _build_where(
        self,
        filters: list[dict[str, Any]] | tuple[dict[str, Any], ...],
        plan: QueryPlan,
        catalog: Catalog,
        params: list[Any],
        engine: str,
    ) -> list[str]:
        clauses: list[str] = []
        for f in filters:
            field_ref = str(f.get("field_id") or "")
            _, _, _, qref = self._qualified(field_ref, plan, catalog, engine)
            op = str(f.get("op") or "").casefold()
            if op == "in":
                value = f.get("value")
                if not isinstance(value, list) or not value:
                    raise ValueError("IN filter requires a non-empty list value")
                params.extend(value)
                marks = ", ".join("?" for _ in value)
                clauses.append(f"{qref} IN ({marks})")
            elif op in _OP_SQL:
                params.append(f.get("value"))
                clauses.append(f"{qref} {_OP_SQL[op]} ?")
            else:
                raise ValueError(f"unsupported filter op {op!r}")
        return clauses

    def _time_clauses(self, plan: QueryPlan, catalog: Catalog, params: list[Any], engine: str) -> list[str]:
        """Half-open [start, end_exclusive) bounds. The validator already required a timezone."""
        window = plan.time or {}
        field_ref = str(window.get("field_id") or "")
        if not field_ref or (window.get("start") is None and window.get("end_exclusive") is None):
            return []
        _, _, _, qref = self._qualified(field_ref, plan, catalog, engine)
        clauses: list[str] = []
        if window.get("start") is not None:
            params.append(window.get("start"))
            clauses.append(f"{qref} >= ?")
        if window.get("end_exclusive") is not None:
            params.append(window.get("end_exclusive"))
            clauses.append(f"{qref} < ?")
        return clauses

    # -- alias resolution --------------------------------------------------

    def _table_alias(self, table_ref: str, plan: QueryPlan, catalog: Catalog) -> str:
        model_id = str(plan.fact.get("model_id") or "")
        if table_ref == model_id or table_ref == model_id.rsplit(".", 1)[-1]:
            return "f"
        for i, join in enumerate(plan.joins):
            rel = self._rel(join.get("relationship_id"), catalog)
            dim_ref = self._rel_dim_table(join, rel)
            if table_ref == dim_ref or table_ref == dim_ref.rsplit(".", 1)[-1]:
                return f"d{i}"
        raise ValueError(f"field table {table_ref!r} not reachable in plan")
