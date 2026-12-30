"""Stateless aggregate and composite QueryPlan compiler.

Handles metric filter/snapshot injection, object-graph join pathing, time
window/bucket resolution, currency policy, and canonical entity mapping.
"""
from __future__ import annotations
import re
from datetime import date, timedelta
from typing import Any, Callable
from ..catalog import Catalog, Table
from ..retrieve.ambiguity import term_in_question
from .plan_gen import PlanGenerator
from .plan_types import QueryPlan, composition_sides, parse_declared_filter
from .semantic import SemanticRequest
from .slots import _is_candidate, build_dimension_filter_clause, normalize_bucket_grain


class AggregatePlanCompiler:
    """无状态聚合/组合计划编译器：仅持有只读目录、配置与图生成器引用。"""

    def __init__(
        self,
        catalog: Catalog,
        config: dict[str, Any],
        pcfg: dict[str, Any],
        tables: dict[str, Table],
        metrics_by_id: dict[str, dict[str, Any]],
        dimensions_by_id: dict[str, dict[str, Any]],
        generator: PlanGenerator,
        entity_resolver: Callable[..., str | None],
    ):
        self.catalog = catalog
        self.config = config
        self.pcfg = pcfg
        self.tables = tables
        self.metrics_by_id = metrics_by_id
        self.dimensions_by_id = dimensions_by_id
        self.generator = generator
        self._entity_resolver = entity_resolver

    @staticmethod
    def _normalized_filter_sig(filters: list[dict[str, Any]]) -> tuple[tuple[str, str, str], ...]:
        return tuple(sorted(
            (str(f.get("field_id") or ""), str(f.get("op") or "").casefold(), repr(f.get("value")))
            for f in filters
        ))

    def _aggregate_plan(
        self,
        question: str,
        inspected: dict[str, Any],
        metric: dict[str, Any],
        slots: SemanticRequest,
        *,
        extra_metrics: list[dict[str, Any]] | None = None,
    ) -> tuple[QueryPlan | None, str]:
        # 认证指标 → 事实表；维/实体不在事实表上则 generator 补 JOIN。
        # 支持同事实表、同认证过滤条件的多指标单 SQL 合并查询，以及 HAVING 聚合过滤与 sort_by。
        fact_ref = str(metric.get("model") or "")
        fact = self.tables.get(fact_ref)
        if fact is None:
            return None, "unknown_model"
        measure, filters, snapshot, prep_reason = self._prepare_aggregate_metric(question, metric, fact, slots)
        if prep_reason:
            return None, prep_reason
        plan_metrics: list[dict[str, Any]] = [{
            "metric_id": str(metric.get("id") or ""),
            "aggregate": str(metric.get("aggregation") or ""),
            "field_id": f"{fact.ref}.{measure}",
        }]
        all_metrics: list[dict[str, Any]] = [metric]
        currency_field = str(metric.get("currency_field") or "")
        base_sig = self._normalized_filter_sig(filters)
        for extra in extra_metrics or []:
            if str(extra.get("model") or "") != fact_ref or extra.get("composition"):
                return None, "unresolved_ambiguity"
            ex_measure, ex_filters, _ex_snap, ex_reason = self._prepare_aggregate_metric(question, extra, fact, slots)
            if ex_reason:
                return None, ex_reason
            if self._normalized_filter_sig(ex_filters) != base_sig:
                return None, "metric_filter_mismatch"
            if str(extra.get("unique_key") or "") != str(metric.get("unique_key") or ""):
                return None, "unresolved_ambiguity"
            ex_ccy = str(extra.get("currency_field") or "")
            if ex_ccy and currency_field and ex_ccy != currency_field:
                return None, "currency_policy_required"
            currency_field = currency_field or ex_ccy
            plan_metrics.append({
                "metric_id": str(extra.get("id") or ""),
                "aggregate": str(extra.get("aggregation") or ""),
                "field_id": f"{fact.ref}.{ex_measure}",
            })
            all_metrics.append(extra)
        dimensions, joins, dim_grain, canonical_filter, join_reason = self._resolve_aggregate_graph(
            inspected, fact, metric, measure, slots, filters, currency_field, snapshot,
        )
        if join_reason:
            return None, join_reason
        if (slots.time_bucket_grain or dim_grain) and self._pins_single_fact_entity(inspected, fact):
            return None, "single_entity_granularity_conflict"
        window, bucket, currency, policy_reason = self._resolve_time_and_currency(
            fact, metric, slots, dim_grain, snapshot, currency_field, filters,
            all_metrics=all_metrics,
        )
        if policy_reason:
            return None, policy_reason
        mapping, map_reason = self._resolve_canonical_mapping(fact_ref, dimensions, canonical_filter)
        if map_reason:
            return None, map_reason
        plan_metric_ids = [str(m["metric_id"]) for m in plan_metrics]
        having_clauses: list[dict[str, Any]] = []
        for h in slots.having:
            h_mid = str(h.get("metric_id") or "")
            if h_mid not in plan_metric_ids:
                return None, "unknown_field"
            having_clauses.append({"metric_id": h_mid, "op": str(h["op"]), "value": h["value"]})
        if mapping is not None and (len(plan_metrics) > 1 or having_clauses):
            # 规范实体跨源合并在 SQL 之后进行，多指标或 HAVING 不能在合并前直接执行。
            return None, "unsupported_metric_shape"
        resolved = {
            "metric": {"value": str(metric.get("id") or ""), "resolution": "explicit_question", "evidence_id": f"metric:{metric.get('id')}"},
            **{
                f"metric_{idx}": {"value": str(m["metric_id"]), "resolution": "explicit_question", "evidence_id": f"metric:{m['metric_id']}"}
                for idx, m in enumerate(plan_metrics)
            },
            **{d["dimension_id"]: {"value": d["dimension_id"], "resolution": "explicit_question", "evidence_id": f"dimension:{d['dimension_id']}"} for d in dimensions},
        }
        sort_target = "metric_0"
        if slots.sort_by:
            if slots.sort_by not in plan_metric_ids:
                return None, "unknown_field"
            sort_target = f"metric_{plan_metric_ids.index(slots.sort_by)}"
        limit = int(self.pcfg["default_limit"])
        order_by: list[dict[str, Any]] = []
        descending = (slots.sort_order != "asc")
        if slots.top_n and mapping is None:
            limit = int(slots.top_n)
            order_by = [{"target": sort_target, "descending": descending}]
        elif (slots.sort_order or slots.sort_by) and mapping is None:
            order_by = [{"target": sort_target, "descending": descending}]
        if mapping is not None and (slots.top_n or slots.sort_order):
            if slots.top_n:
                mapping["top_n"] = int(slots.top_n)
            mapping["descending"] = descending
        return QueryPlan.from_json({
            "version": int(self.config.get("query_plan", {}).get("schema_version", 1)),
            "source_id": fact.system_id,
            "query_mode": "aggregate",
            "fact": {"model_id": fact.ref, "grain": fact.grain},
            "joins": joins,
            "metrics": plan_metrics,
            "dimensions": dimensions,
            "filters": filters,
            "having": having_clauses,
            "time": window,
            "currency_policy": currency,
            "resolved_slots": resolved,
            "ambiguity_status": "resolved",
            "limit": limit,
            "time_bucket": bucket,
            "order_by": order_by,
            "entity_mapping": mapping,
            "unique_key": str(metric["unique_key"]) if metric.get("unique_key") else None,
        }), "ready"

    def _prepare_aggregate_metric(
        self,
        question: str,
        metric: dict[str, Any],
        fact: Table,
        slots: SemanticRequest,
    ) -> tuple[str, list[dict[str, Any]], dict[str, Any] | None, str | None]:
        ungrouped = not (slots.dimension_ids or slots.dimension_filters or slots.entity_values)
        if self._named_parent_fanout(question, fact.ref, ungrouped=ungrouped):
            return "", [], None, "fanout_risk"
        if metric.get("required_dimension") and not self.dimensions_by_id.get(str(metric.get("required_dimension"))):
            return "", [], None, "unsupported_metric_shape"
        measure = str(metric.get("measure") or "")
        if not any(c.name == measure for c in fact.columns):
            return "", [], None, "unsupported_metric_shape"
        aggregation = str(metric.get("aggregation") or "").casefold()
        allowed_aggs = {str(item).casefold() for item in self.config.get("query_plan", {}).get("aggregate_allowlist", ["sum", "count", "avg", "count_distinct", "min", "max"])}
        if aggregation and allowed_aggs and aggregation not in allowed_aggs:
            return "", [], None, "unsupported_aggregate"
        filters, filter_reason = self._metric_filters(metric, fact)
        if filter_reason:
            return "", [], None, filter_reason
        required_dim = str(metric.get("required_dimension") or "")
        snap_phrases = list(slots.time_phrases)
        if required_dim:
            for df in slots.dimension_filters:
                if str(df.get("dimension_id") or "") == required_dim:
                    snap_phrases.extend(str(v) for v in (df.get("values") or []) if str(v).strip())
        snapshot, snapshot_reason = self._snapshot_filter(metric, fact, tuple(snap_phrases))
        if snapshot_reason:
            return "", [], None, snapshot_reason
        if snapshot:
            filters.append(snapshot)
        return measure, filters, snapshot, None

    def _virtual_currency(self, ident: str) -> bool:
        return ident not in self.dimensions_by_id and ident.casefold() in {"currency", "currency_code"}

    def _resolve_aggregate_graph(
        self,
        inspected: dict[str, Any],
        fact: Table,
        metric: dict[str, Any],
        measure: str,
        slots: SemanticRequest,
        filters: list[dict[str, Any]],
        currency_field: str,
        snapshot: dict[str, Any] | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str | None, tuple[str, str] | None, str | None]:
        # A virtual grouping is bound by the same catalog currency policy as
        # monetary totals. Never shadow a pack-defined dimension.
        ids = tuple(d for d in slots.dimension_ids if not self._virtual_currency(d))
        regular_ids, dim_grain = self._regular_dimension_ids(ids, fact.ref)
        if not regular_ids:
            raw_defaults = metric.get("default_dimensions")
            if isinstance(raw_defaults, str):
                raw_defaults = [raw_defaults]
            elif raw_defaults is None and metric.get("default_dimension"):
                raw_defaults = [metric.get("default_dimension")]
            default_ids = tuple(str(item).strip() for item in (raw_defaults or []) if str(item).strip())
            if default_ids:
                regular_ids, default_grain = self._regular_dimension_ids(default_ids, fact.ref)
                dim_grain = dim_grain or default_grain
        dimensions, joins, dim_reason = self._dimensions_for_ids(
            regular_ids, fact.ref, strict=(slots.source == "model"),
        )
        if dim_reason:
            return [], [], None, None, dim_reason
        for field_ref in [currency_field, *(str(item.get("field_id") or "") for item in filters)]:
            table_ref = field_ref.rpartition(".")[0] if field_ref else ""
            if table_ref and table_ref != fact.ref and (extra_reason := self._append_path(joins, fact.ref, table_ref, {})):
                return [], [], None, None, extra_reason
        extra_tables = {str(j.get("dimension_model_id") or "") for j in joins}
        extra_tables.update(str(j.get("from_model_id") or "") for j in joins if j.get("from_model_id"))
        entity_filters, entity_joins, entity_reason, canonical_filter = self._entity_filters(inspected, fact.ref, extra_tables, dimensions)
        if entity_reason or (entity_reason := self._merge_joins(joins, entity_joins)):
            return [], [], None, None, entity_reason
        filters.extend(entity_filters)
        filters.extend({"field_id": f"{fact.ref}.{measure}", "op": item["op"], "value": item["value"]} for item in slots.comparisons)
        for df in slots.dimension_filters:
            fdim = self.dimensions_by_id.get(str(df.get("dimension_id") or ""))
            if fdim is None or _is_candidate(fdim):
                return [], [], None, None, ("unknown_field" if fdim is None else "dimension_not_reachable")
            if fdim.get("time_role"):
                return [], [], None, None, "time_policy_required"
            if fdim.get("snapshot_role"):
                snap_val = str(snapshot.get("value") or "") if snapshot else ""
                snap_pat = str(self.pcfg.get("snapshot_date_regex") or "")
                vals = [str(v) for v in (df.get("values") or []) if str(v).strip()]
                if snap_val and snap_pat and vals and all(re.findall(snap_pat, v) == [snap_val] for v in vals):
                    continue
                return [], [], None, None, "time_policy_required"
            ftable = str(fdim.get("field") or "").rpartition(".")[0]
            if ftable and ftable != fact.ref and (fpath_reason := self._append_path(joins, fact.ref, ftable, fdim)):
                return [], [], None, None, fpath_reason
            filters.append(build_dimension_filter_clause(fdim, df))
        if slots.in_values:
            return [], [], None, None, "dimension_filter_required"
        return dimensions, joins, dim_grain, canonical_filter, None

    def _pins_single_fact_entity(self, inspected: dict[str, Any], fact: Table) -> bool:
        """判断当前已解析实体是否直接精确命中事实表自身的唯一单行键（主键或实体 canonical_key/business_identifier）。"""
        fact_matches = [
            e for e in (inspected.get("resolved_entities") or [])
            if str(e.get("table") or "") == fact.ref and int(e.get("rows") or 0) == 1 and str(e.get("column") or "")
        ]
        if len(fact_matches) != 1:
            return False
        match = fact_matches[0]
        col_name = str(match["column"])
        field_ref = f"{fact.ref}.{col_name}"
        if any(c.name == col_name and c.primary_key for c in fact.columns):
            return True
        for entity in self.catalog.ontology.get("canonical_entities", []):
            if str(entity.get("canonical_key") or "") == field_ref or str(entity.get("business_identifier") or "") == field_ref:
                return True
        return False

    @staticmethod
    def _metric_needs_currency(metric: dict[str, Any], fact: Table) -> bool:
        agg_name = str(metric.get("aggregation") or "").casefold()
        if agg_name in {"sum", "avg"}:
            return True
        if agg_name in {"min", "max"}:
            measure = str(metric.get("measure") or "")
            col = next((c for c in fact.columns if c.name == measure), None)
            if col is not None:
                dt = col.data_type.upper()
                return dt in {"INTEGER", "REAL", "NUMERIC", "DECIMAL", "FLOAT", "DOUBLE", "BIGINT", "SMALLINT"} or dt.startswith("INT")
        return False

    def _resolve_time_and_currency(
        self,
        fact: Table,
        metric: dict[str, Any],
        slots: SemanticRequest,
        dim_grain: str | None,
        snapshot: dict[str, Any] | None,
        currency_field: str,
        filters: list[dict[str, Any]],
        *,
        all_metrics: list[dict[str, Any]] | None = None,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None, str | None]:
        grain = slots.time_bucket_grain or dim_grain
        window, time_reason = self._time_window(
            fact.ref, slots.time_phrases,
            snapshot_date=str(snapshot.get("value") or "") if snapshot else None,
        )
        if time_reason:
            return None, None, None, time_reason
        bucket = None
        if grain:
            bucket, bucket_reason = self._time_bucket(fact.ref, grain)
            if bucket_reason:
                return None, None, None, bucket_reason
        checked = all_metrics or [metric]
        explicit = any(self._virtual_currency(d) for d in slots.dimension_ids)
        if not explicit and not slots.currency_codes and not any(self._metric_needs_currency(m, fact) for m in checked):
            return window, bucket, {"mode": "none"}, None
        currency, currency_filter = self._currency(fact, currency_field or None, slots.currency_codes)
        if currency_filter:
            filters.append(currency_filter)
        if currency is None and (explicit or slots.currency_codes or any(c.name.casefold() == "currency" for c in fact.columns) or currency_field):
            return None, None, None, "currency_policy_required"
        return window, bucket, currency, None

    def _resolve_canonical_mapping(
        self,
        fact_ref: str,
        dimensions: list[dict[str, Any]],
        canonical_filter: tuple[str, str] | None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        mapping, mapping_reason = self._entity_mapping(dimensions)
        if mapping_reason or not canonical_filter:
            return mapping, mapping_reason
        if mapping is None:
            candidates = [
                (rid, rec) for rid, rec in self.dimensions_by_id.items()
                if str(rec.get("maps_to_entity") or "") == canonical_filter[0]
                and str(rec.get("field") or "").rpartition(".")[0] == fact_ref
            ]
            if len(candidates) != 1:
                return None, "dimension_not_reachable"
            rid, rec = candidates[0]
            mapping, mapping_reason = self._entity_mapping([{"dimension_id": rid, "field_id": str(rec.get("field") or "")}])
            if mapping_reason or mapping is None:
                return None, mapping_reason or "dimension_not_reachable"
            if not any(str(d.get("dimension_id") or "") == rid for d in dimensions):
                dimensions.append({"dimension_id": rid, "field_id": str(rec.get("field") or "")})
        if canonical_filter[0] != str(mapping.get("entity_id") or ""):
            return None, "dimension_not_reachable"
        mapping["canonical_filter"] = canonical_filter[1]
        return mapping, None

    def _composite_plan(
        self,
        question: str,
        inspected: dict[str, Any],
        metric: dict[str, Any],
        slots: SemanticRequest,
    ) -> tuple[QueryPlan | None, str]:
        # 认证组合：左右各出一份聚合计划，执行器在内存里减/除。divide 要求同 grain。
        spec = dict(metric.get("composition") or {})
        op = str(spec.get("op") or "").casefold()
        sides = composition_sides(op)
        if sides is None:
            return None, "unsupported_metric_shape"
        left_def = self.metrics_by_id.get(str(spec.get(sides[0]) or ""))
        right_def = self.metrics_by_id.get(str(spec.get(sides[1]) or ""))
        if left_def is None or right_def is None:
            return None, "metric_not_certified"
        if op == "divide":
            left_grain = str(left_def.get("grain") or "").casefold()
            right_grain = str(right_def.get("grain") or "").casefold()
            if not left_grain or left_grain != right_grain:
                return None, "grain_mismatch"
        left, left_reason = self._aggregate_plan(question, inspected, left_def, slots)
        if left is None:
            return None, left_reason
        right, right_reason = self._aggregate_plan(question, inspected, right_def, slots)
        if right is None:
            return None, right_reason
        if op == "divide":
            left_dims = [str(d.get("field_id") or "") for d in left.dimensions]
            right_dims = [str(d.get("field_id") or "") for d in right.dimensions]
            if left_dims != right_dims:
                return None, "grain_mismatch"
        return QueryPlan.from_json({
            "version": int(self.config.get("query_plan", {}).get("schema_version", 1)),
            "source_id": left.source_id,
            "query_mode": "composite",
            "fact": left.fact,
            "joins": [],
            "metrics": [],
            "dimensions": [],
            "filters": [],
            "time": None,
            "currency_policy": None,
            "resolved_slots": {
                "metric": {
                    "value": str(metric.get("id") or ""),
                    "resolution": "explicit_question",
                    "evidence_id": f"metric:{metric.get('id')}",
                }
            },
            "ambiguity_status": "resolved",
            "limit": left.limit,
            "composition": {
                "op": op,
                sides[0]: left.to_json(),
                sides[1]: right.to_json(),
            },
        }), "ready"

    def _regular_dimension_ids(
        self,
        dimension_ids: tuple[str, ...],
        fact_ref: str = "",
    ) -> tuple[tuple[str, ...], str | None]:
        """仅本事实表上的时间维变成 bucket grain、快照维留给 _snapshot_filter；跨表时间/快照维必须保留走对象图校验，严禁静默丢弃绕过 fanout_risk。"""
        regular: list[str] = []
        grain = None
        for ident in dimension_ids:
            dim = self.dimensions_by_id.get(ident)
            dim_table = str(dim.get("field") or "").rpartition(".")[0] if dim else ""
            same_fact = (not fact_ref) or (dim_table == fact_ref)
            if dim and same_fact and dim.get("time_role"):
                declared = str(dim.get("bucket_grain") or "").casefold()
                if declared:
                    grain = declared
                continue
            if dim and same_fact and dim.get("snapshot_role"):
                continue
            regular.append(ident)
        return tuple(regular), grain

    def _time_bucket(self, fact_ref: str, grain: str) -> tuple[dict[str, Any] | None, str | None]:
        """事实表上必须恰好一列 time_role 维，grain 须在配置允许列表里。"""
        norm = normalize_bucket_grain(grain, self.pcfg)
        allowed = {str(g).casefold() for g in self.config.get("query_plan", {}).get("time_bucket_grains", [])}
        if allowed and norm not in allowed:
            return None, "time_policy_required"
        fields = self._time_role_fields(fact_ref)
        if len(fields) != 1:
            return None, "time_policy_required"
        return {"field_id": fields[0], "grain": norm}, None

    def _time_role_fields(self, fact_ref: str) -> list[str]:
        fields: list[str] = []
        for dim in self.catalog.ontology.get("dimensions", []):
            if not dim.get("time_role"):
                continue
            field = str(dim.get("field") or "")
            if field.rpartition(".")[0] == fact_ref and field not in fields:
                fields.append(field)
        return fields

    def _metric_filters(self, metric: dict[str, Any], fact: Table) -> tuple[list[dict[str, Any]], str | None]:
        """指标自带的认证过滤（如 status=paid），不是模型写的 WHERE。"""
        filters = []
        for raw in metric.get("filters") or []:
            parsed = parse_declared_filter(str(raw).strip())
            if parsed is None:
                return [], "unsupported_metric_filter"
            field = str(parsed.get("field") or parsed["column"])
            if field.count(".") == 2:
                table_ref, _, column = field.rpartition(".")
                table = self.tables.get(table_ref)
                if table is None or not any(c.name == column for c in table.columns):
                    return [], "unsupported_metric_filter"
                filters.append({"field_id": field, "op": parsed["op"], "value": parsed["value"]})
                continue
            column = str(parsed["column"])
            if not any(c.name == column for c in fact.columns):
                return [], "unsupported_metric_filter"
            filters.append({"field_id": f"{fact.ref}.{column}", "op": parsed["op"], "value": parsed["value"]})
        return filters, None

    def _snapshot_filter(
        self,
        metric: dict[str, Any],
        fact: Table,
        time_phrases: tuple[str, ...] = (),
    ) -> tuple[dict[str, Any] | None, str | None]:
        """头寸类指标：仅从显式提交的 time_phrases / 快照维过滤中读取唯一快照日，绝不回扫原问句。"""
        required = str(metric.get("required_dimension") or "")
        if not required:
            return None, None
        dim = self.dimensions_by_id.get(required)
        if dim is None or not dim.get("snapshot_role"):
            return None, "unsupported_metric_shape"
        field = str(dim.get("field") or "")
        if field.rpartition(".")[0] != fact.ref:
            return None, "time_policy_required"
        pattern = str(self.pcfg.get("snapshot_date_regex") or "")
        if not pattern:
            return None, "time_policy_required"
        dates = list(dict.fromkeys(re.findall(pattern, " ".join(str(p) for p in time_phrases))))
        if len(dates) != 1:
            return None, "time_policy_required"
        return {"field_id": field, "op": "eq", "value": dates[0]}, None

    def _entity_mapping(
        self,
        dimensions: list[dict[str, Any]],
    ) -> tuple[dict[str, Any] | None, str | None]:
        """维 maps_to_entity 时走映射表；多于一个实体会歧义。"""
        found: list[dict[str, Any]] = []
        for dim in dimensions:
            rec = self.dimensions_by_id.get(str(dim.get("dimension_id") or "")) or {}
            entity_id = rec.get("maps_to_entity")
            if not entity_id:
                continue
            entity = next(
                (item for item in self.catalog.ontology.get("canonical_entities", [])
                 if str(item.get("id") or "") == str(entity_id)),
                None,
            )
            if entity is None or not entity.get("mapping_table") or not entity.get("validity_required"):
                return None, "dimension_not_reachable"
            found.append({
                "entity_id": str(entity_id),
                "source_field_id": dim["field_id"],
                "as_of": self._as_of_date(),
            })
        if len(found) > 1:
            return None, "unresolved_ambiguity"
        return (found[0] if found else None), None

    def _entity_filters(
        self,
        inspected: dict[str, Any],
        fact_ref: str,
        extra_tables: set[str],
        dimensions: list[dict[str, Any]] | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str | None, tuple[str, str] | None]:
        # 实体不在事实表或已 JOIN 表上 → 再走一次图。走不通就是 entity_not_on_fact。
        entities = [e for e in inspected.get("resolved_entities") or [] if int(e.get("rows") or 0) >= 1]
        filters: list[dict[str, Any]] = []
        joins: list[dict[str, Any]] = []
        canonical_filter: tuple[str, str] | None = None
        allowed = {fact_ref, *extra_tables}
        for entity in entities:
            table = str(entity.get("table") or "")
            if table not in allowed:
                reason = self._append_path(joins, fact_ref, table, {})
                if reason:
                    # 图走不通时，规范实体（C001）还有映射合并这条路：交给上层
                    # 在 entity_mapping 上挂 canonical 过滤；挂不上由上层拒绝。
                    canonical = self._canonical_entity(table)
                    if (
                        canonical is not None
                        and canonical.get("mapping_table")
                        and str(canonical.get("canonical_key") or "").rpartition(".")[0] == table
                        and canonical_filter is None
                    ):
                        canonical_filter = (str(canonical.get("id") or ""), str(entity["value"]))
                        continue
                    # 否则尝试声明式跨系统主键桥接（由业务编号只读查规范主键后挂 source_keys）。
                    bridged, bridge_err = self._resolve_cross_system_entity_filter(entity, fact_ref, joins)
                    if bridge_err:
                        return [], [], bridge_err, None
                    if bridged is not None:
                        allowed.update(str(item.get("dimension_model_id") or "") for item in joins)
                        allowed.update(str(item.get("from_model_id") or "") for item in joins if item.get("from_model_id"))
                        filters.append(bridged)
                        continue
                    return [], [], reason, None
                allowed.update(str(item.get("dimension_model_id") or "") for item in joins)
                allowed.update(str(item.get("from_model_id") or "") for item in joins if item.get("from_model_id"))
                if table not in allowed:
                    return [], [], "entity_not_on_fact", None
            filters.append({
                "field_id": f"{table}.{entity['column']}",
                "op": "eq",
                "value": entity["value"],
            })
        return filters, joins, None, canonical_filter

    def _resolve_cross_system_entity_filter(
        self,
        entity: dict[str, Any],
        fact_ref: str,
        joins: list[dict[str, Any]],
    ) -> tuple[dict[str, Any] | None, str | None]:
        """当跨系统实体在主表有 business_identifier/canonical_key 且声明了 source_keys 时，
        通过只读主键查找 + 安全目标边把过滤落到事实系统（禁止跨库 SQL JOIN）。"""
        source_table = str(entity.get("table") or "")
        match_col = str(entity.get("column") or "")
        spec = self._canonical_entity(source_table)
        if spec is None or spec.get("mapping_table") or not spec.get("source_keys"):
            return None, None
        canonical_key = str(spec.get("canonical_key") or "")
        business_key = str(spec.get("business_identifier") or "")
        canonical_table, _, canonical_col = canonical_key.rpartition(".")
        business_table = business_key.rpartition(".")[0]
        if source_table not in {canonical_table, business_table} or not canonical_table or not canonical_col:
            return None, None
        reachable: list[tuple[str, str]] = []
        for raw_key in spec.get("source_keys") or []:
            target_table, _, target_col = str(raw_key or "").rpartition(".")
            if not target_table or not target_col:
                continue
            if target_table == fact_ref:
                reachable.append((target_table, target_col))
                continue
            _hops, join_err = self.generator.joins_to(fact_ref, target_table, {})
            if not join_err:
                reachable.append((target_table, target_col))
        if not reachable:
            return None, None
        if len(reachable) > 1:
            return None, "unresolved_ambiguity"
        target_table, target_col = reachable[0]
        if source_table == canonical_table and match_col == canonical_col:
            resolved_value = entity["value"]
        else:
            resolved_value, err = self._entity_resolver(source_table, match_col, canonical_col, entity["value"])
            if err:
                return None, err
            if resolved_value is None:
                return None, "insufficient_evidence"
        if target_table != fact_ref:
            join_err = self._append_path(joins, fact_ref, target_table, {})
            if join_err:
                return None, join_err
        return {"field_id": f"{target_table}.{target_col}", "op": "eq", "value": resolved_value}, None

    def _dimensions_for_ids(
        self,
        dimension_ids: tuple[str, ...],
        fact_ref: str,
        *,
        strict: bool = False,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str | None]:
        """维在事实表上直接挂 field_id；否则 _append_path 向生成器要 hops。"""
        matched = []
        seen: set[str] = set()
        fact = self.tables.get(fact_ref)
        currency_columns = {
            column.name.casefold()
            for column in (fact.columns if fact is not None else [])
            if column.name.casefold() == "currency"
        }
        for ident in dimension_ids:
            dim = self.dimensions_by_id.get(ident)
            if dim is None:
                # 币种列不是维。分组由 currency_policy 负责，不报 unknown_field。
                if currency_columns and self._virtual_currency(ident):
                    continue
                return [], [], "unknown_field"
            if ident in seen:
                continue
            seen.add(ident)
            matched.append(dim)
        if not matched:
            return [], [], None
        dimensions: list[dict[str, Any]] = []
        joins: list[dict[str, Any]] = []
        failed: str | None = None
        for dim in matched:
            field = str(dim.get("field") or "")
            table_ref = field.rpartition(".")[0]
            if table_ref == fact_ref:
                if dim.get("time_role"):
                    return [], [], "unsupported_time_bucket"
                dimensions.append({"dimension_id": str(dim.get("id") or ""), "field_id": field})
                continue
            reason = self._append_path(joins, fact_ref, table_ref, dim)
            if reason:
                if strict:
                    return [], [], reason
                # 同一个别名可能命中多张表。无模型词法路径丢掉走不到的维，留走得到的。
                failed = failed or reason
                continue
            if dim.get("time_role"):
                return [], [], "unsupported_time_bucket"
            dimensions.append({"dimension_id": str(dim.get("id") or ""), "field_id": field})
        if not dimensions:
            return [], [], failed or "dimension_not_reachable"
        return dimensions, joins, None

    def _append_path(
        self,
        joins: list[dict[str, Any]],
        fact_ref: str,
        target_ref: str,
        dim: dict[str, Any] | None,
    ) -> str | None:
        """规划器到生成器的唯一入口。dim 供给 1:N 的 role_filter。"""
        hops, reason = self.generator.joins_to(fact_ref, target_ref, dim)
        if reason:
            return reason
        return self._merge_joins(joins, hops)

    def _merge_joins(
        self,
        joins: list[dict[str, Any]],
        hops: list[dict[str, Any]],
    ) -> str | None:
        """按 relationship_id 去重。同一边两个不同 role_filter → 扇出，不静默选一个。"""
        seen = {str(item.get("relationship_id") or ""): item for item in joins}
        for hop in hops:
            rid = str(hop.get("relationship_id") or "")
            if rid in seen:
                if seen[rid].get("role_filter") != hop.get("role_filter"):
                    return "fanout_risk"
                continue
            joins.append(hop)
            seen[rid] = hop
        return None

    def _time_window(
        self,
        fact_ref: str,
        phrases: tuple[str, ...] = (),
        *,
        snapshot_date: str | None = None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """仅归一化模型显式提交的 time_phrases（ISO 日期/区间、年份、相对年/月短语），绝不回扫原问句。"""
        cleaned = tuple(str(item).strip() for item in phrases if str(item).strip())
        if not cleaned:
            return None, None
        snap_pat = str(self.pcfg.get("snapshot_date_regex") or "")
        if snapshot_date and (
            all(item == snapshot_date for item in cleaned)
            or (snap_pat and all(re.findall(snap_pat, item) == [snapshot_date] for item in cleaned))
        ):
            return None, None
        intervals: list[tuple[str, str]] = []
        for item in cleaned:
            interval = self._phrase_interval(item)
            if interval is None:
                return None, "time_policy_required"
            if interval not in intervals:
                intervals.append(interval)
        if len(intervals) != 1:
            return None, "time_policy_required"
        tz = str(self.pcfg.get("default_timezone") or "")
        allowed = {str(item) for item in self.config.get("query_plan", {}).get("timezones_allowed", [])}
        if not tz or (allowed and tz not in allowed):
            return None, "time_policy_required"
        fields = self._time_role_fields(fact_ref)
        if len(fields) != 1:
            return None, "time_policy_required"
        start, end_exclusive = intervals[0]
        return {
            "field_id": fields[0],
            "start": start,
            "end_exclusive": end_exclusive,
            "timezone": tz,
        }, None

    def _phrase_interval(self, text: str) -> tuple[str, str] | None:
        """将配置中的相对年/月短语、绝对年份或标准 ISO 日期/区间归一化为半开区间 [start, end_exclusive)。"""
        raw = str(text or "").strip()
        iso = self._iso_interval(raw)
        if iso is not None:
            return iso
        if re.fullmatch(r"\d{4}", raw):
            year = int(raw)
            return f"{year:04d}-01-01", f"{year + 1:04d}-01-01"
        for item in self.pcfg.get("time_phrases") or []:
            regex = str(item.get("regex") or "").strip()
            if regex:
                try:
                    found = re.fullmatch(regex, raw)
                except re.error:
                    continue
                if found and item.get("quarter"):
                    qmap = {"1": 1, "2": 2, "3": 3, "4": 4, "一": 1, "二": 2, "三": 3, "四": 4}
                    qtok = next((g for g in found.groups()[1:] if g), "")
                    qnum = qmap.get(qtok)
                    if qnum is None:
                        return None
                    year = int(found.group(1))
                    sm = (qnum - 1) * 3 + 1
                    ey, em = (year + 1, 1) if qnum == 4 else (year, sm + 3)
                    return f"{year:04d}-{sm:02d}-01", f"{ey:04d}-{em:02d}-01"
                if found and item.get("absolute"):
                    try:
                        year = int(found.group(1))
                        return f"{year:04d}-01-01", f"{year + 1:04d}-01-01"
                    except (IndexError, TypeError, ValueError):
                        return None
                continue
            phrase = str(item.get("phrase") or "")
            if phrase and phrase.casefold() == raw.casefold():
                try:
                    ref = date.fromisoformat(self._as_of_date())
                except (TypeError, ValueError):
                    return None
                if "year_offset" in item and item.get("year_offset") is not None:
                    try:
                        year = ref.year + int(item["year_offset"])
                        return f"{year:04d}-01-01", f"{year + 1:04d}-01-01"
                    except (TypeError, ValueError):
                        return None
                if "month_offset" in item and item.get("month_offset") is not None:
                    try:
                        total = ref.year * 12 + (ref.month - 1) + int(item["month_offset"])
                        start_y, start_m = divmod(total, 12)
                        end_y, end_m = divmod(total + 1, 12)
                        return f"{start_y:04d}-{start_m + 1:02d}-01", f"{end_y:04d}-{end_m + 1:02d}-01"
                    except (TypeError, ValueError):
                        return None
        return None

    @staticmethod
    def _iso_interval(raw: str) -> tuple[str, str] | None:
        """标准 ISO 日期/区间解析：YYYY-MM-DD/YYYY-MM-DD、YYYY-MM-DD..YYYY-MM-DD、YYYY-MM/YYYY-MM、YYYY-MM、YYYY-MM-DD。"""
        m_days = re.fullmatch(r"(\d{4}-\d{2}-\d{2})\s*(?:/|\.\.|~|\bto\b)\s*(\d{4}-\d{2}-\d{2})", raw, re.I)
        if m_days:
            try:
                start = date.fromisoformat(m_days.group(1))
                end = date.fromisoformat(m_days.group(2))
            except ValueError:
                return None
            if start > end:
                return None
            return start.isoformat(), (end + timedelta(days=1)).isoformat()
        m_months = re.fullmatch(r"(\d{4})-(\d{2})\s*(?:/|\.\.|~|\bto\b)\s*(\d{4})-(\d{2})", raw, re.I)
        if m_months:
            try:
                sy, sm, ey, em = (int(m_months.group(i)) for i in range(1, 5))
                start = date(sy, sm, 1)
                end_first = date(ey, em, 1)
            except ValueError:
                return None
            if start > end_first:
                return None
            ny, nm = (ey + 1, 1) if em == 12 else (ey, em + 1)
            return start.isoformat(), f"{ny:04d}-{nm:02d}-01"
        m_month = re.fullmatch(r"(\d{4})-(\d{2})", raw)
        if m_month:
            try:
                y, m = int(m_month.group(1)), int(m_month.group(2))
                start = date(y, m, 1)
            except ValueError:
                return None
            ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
            return start.isoformat(), f"{ny:04d}-{nm:02d}-01"
        m_day = re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw)
        if m_day:
            try:
                d = date.fromisoformat(raw)
            except ValueError:
                return None
            return d.isoformat(), (d + timedelta(days=1)).isoformat()
        return None

    def _as_of_date(self) -> str:
        """配置写 today 时用运行当天，写 YYYY-MM-DD 时用那一天。"""
        raw = str(self.pcfg.get("as_of_date") or "").strip()
        if raw.casefold() == "today":
            return date.today().isoformat()
        return raw

    def _currency(
        self,
        fact: Table,
        currency_field: str | None = None,
        codes: tuple[str, ...] = (),
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """仅依据模型显式提交的 currency_codes 决定单币种过滤；未指定则按币种分组（绝不回扫问句，守住多币种防混加红线）。"""
        field_id = currency_field if currency_field else (
            f"{fact.ref}.currency" if any(c.name.casefold() == "currency" for c in fact.columns) else ""
        )
        if not field_id:
            return None, None
        chosen = list(dict.fromkeys(str(code).strip() for code in codes if str(code).strip()))
        if chosen:
            if len(chosen) != 1:
                return None, None
            code = chosen[0]
            return (
                {"mode": "single_currency", "currency_field_id": field_id, "currency_value": code},
                {"field_id": field_id, "op": "eq", "value": code},
            )
        return {"mode": "group_by_currency", "currency_field_id": field_id}, None

    def _currency_or_none(self, fact: Table) -> dict[str, Any] | None:
        currency, _filter = self._currency(fact)
        if currency is None and any(c.name.casefold() == "currency" for c in fact.columns):
            return {"mode": "none"}
        return currency

    def _named_parent_fanout(self, question: str, fact_ref: str, *, ungrouped: bool = False) -> bool:
        """问句里的名词对上一条带 fanout_warning、双角色 1:N，或（无分组提交时）平行多角色冲突候选边。"""
        text = (question or "").casefold()
        approved = {
            str(item).casefold()
            for item in (self.config.get("planner", {}) or {}).get("approved_relationship_statuses", ["known"])
        }
        parallel_targets: set[str] = set()
        for rel in self.catalog.ontology.get("relationships", []):
            if str(rel.get("from") or "").rpartition(".")[0] != fact_ref:
                continue
            to_table = str(rel.get("to") or "").rpartition(".")[0]
            if ungrouped and rel.get("parallel_role_conflict") and to_table and to_table != fact_ref:
                parallel_targets.add(to_table)
            if str(rel.get("status") or "").casefold() not in approved:
                continue
            if str(rel.get("fanout_warning") or "").strip():
                aliases = [str(alias) for alias in rel.get("aliases") or [] if str(alias).strip()]
                if any(term_in_question(text, alias.casefold()) for alias in aliases):
                    return True
            if str(rel.get("cardinality") or "").casefold() == "one_to_many":
                hit_roles: set[str] = set()
                for dim in self.catalog.ontology.get("dimensions", []):
                    if str(dim.get("field") or "").rpartition(".")[0] != to_table:
                        continue
                    rf = str(dim.get("role_filter") or "").strip()
                    if not rf:
                        continue
                    aliases = [str(a) for a in dim.get("aliases") or [] if str(a).strip()]
                    if any(term_in_question(text, a.casefold()) for a in aliases):
                        hit_roles.add(rf)
                if len(hit_roles) >= 2:
                    return True
        if parallel_targets:
            for target_table in sorted(parallel_targets):
                if self.generator.graph._bfs_safe(fact_ref, target_table, None) is not None:
                    continue
                terms = self._table_semantic_terms(target_table)
                if any(term_in_question(text, term.casefold()) for term in terms):
                    return True
        return False

    def _table_semantic_terms(self, table_ref: str) -> list[str]:
        """收集目标表在本体中声明的实体显示名、别名与非时间维别名（长度 >= 2），用于识别平行外键目标点名。"""
        terms: list[str] = []
        for ent in self.catalog.ontology.get("canonical_entities", []):
            if str(ent.get("canonical_key") or "").rpartition(".")[0] != table_ref:
                continue
            for raw in (ent.get("display_name"), *(ent.get("aliases") or [])):
                s = str(raw or "").strip()
                if len(s) >= 2 and s not in terms:
                    terms.append(s)
        for dim in self.catalog.ontology.get("dimensions", []):
            if str(dim.get("field") or "").rpartition(".")[0] != table_ref:
                continue
            if dim.get("time_role") or dim.get("snapshot_role"):
                continue
            for raw in dim.get("aliases") or []:
                s = str(raw or "").strip()
                if len(s) >= 2 and s not in terms:
                    terms.append(s)
        return terms

    def _canonical_entity(self, table_ref: str, *, mapping_only: bool = False) -> dict[str, Any] | None:
        entities = self.catalog.ontology.get("canonical_entities") or []
        for item in entities:
            if str(item.get("mapping_table") or "") == table_ref:
                return item
        if mapping_only:
            return None
        for item in entities:
            if str(item.get("canonical_key") or "").rpartition(".")[0] == table_ref:
                return item
        return None
