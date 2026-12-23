"""Stateless lookup, row-sample, master-detail, and clarification compiler.

Also houses PlanningResult, paired-metric comparison, caveat formatting, and
phrase/row-sample config helpers. Depends unidirectionally on AggregatePlanCompiler.
"""
from __future__ import annotations
import re
from dataclasses import dataclass, replace
from typing import Any, Callable
from ..catalog import Catalog, Table, resolve_identifier_table
from ..retrieve.ambiguity import term_in_question
from .aggregate_compiler import AggregatePlanCompiler
from .plan_types import QueryPlan, QueryPlanValidation, build_comparison, format_expired_caveat
from .semantic import SemanticRequest
from .slots import (
    SessionState, _is_candidate, bind_in_values_dimension,
    build_dimension_filter_clause, check_unknown_value_filters,
    dimension_evidence_score, extract_slots, fold_text,
)


@dataclass
class PlanningResult:
    """一次规划的完整结果。request 是认证名快照（不含 JOIN）；plan 才含生成器走出的 JOIN。"""

    question: str
    preflight: dict[str, Any]
    decision: str
    reason: str
    plan: QueryPlan | None = None
    validation: QueryPlanValidation | None = None
    executable: bool = False
    execution: dict[str, Any] | None = None
    session: SessionState | None = None
    slots: SemanticRequest | None = None
    request: SemanticRequest | None = None
    parts: tuple[dict[str, Any], ...] = ()

    def to_json(self) -> dict[str, Any]:
        validation = None
        if self.validation is not None:
            validation = {
                "valid": self.validation.valid,
                "issues": [
                    {"issue_type": i.issue_type, "path": i.path, "detail": i.detail}
                    for i in self.validation.issues
                ],
            }
        execution = None
        if self.execution is not None:
            execution = {
                "ok": self.execution.get("ok"),
                "issues": self.execution.get("issues", []),
                "columns": self.execution.get("columns", []),
                "rows": [list(row) for row in self.execution.get("rows", [])],
                "row_count": self.execution.get("row_count", 0),
                "sql": self.execution.get("sql"),
            }
        return {
            "question": self.question,
            "decision": self.decision,
            "reason": self.reason,
            "executable": self.executable,
            "preflight": self.preflight,
            "plan": self.plan.to_json() if self.plan else None,
            "validation": validation,
            "execution": execution,
            "slots": self.slots.to_json() if self.slots else None,
            "session": self.session.to_json() if self.session else None,
            "request": self.request.to_json() if self.request else None,
            "parts": [
                {
                    "metric_id": str(part.get("metric_id") or ""),
                    "reason": part.get("reason"),
                    "plan": part["plan"].to_json() if part.get("plan") is not None else None,
                }
                for part in self.parts
            ],
        }

def _without_nested_aliases(question: str, metrics: list[dict[str, Any]], ids: tuple[str, ...]) -> tuple[str, ...]:
    """更长的别名已经命中时，丢掉被它包含的短别名。订单金额不再从已付款订单金额里再算一次。"""
    text = (question or "").casefold()
    by_id = {str(item.get("id") or ""): item for item in metrics}
    matched: list[tuple[str, str]] = []
    for metric_id in ids:
        for alias in (by_id.get(metric_id) or {}).get("aliases") or []:
            folded = str(alias).casefold()
            if folded and term_in_question(text, folded):
                matched.append((metric_id, folded))
    kept = []
    for metric_id, alias in matched:
        if any(alias != other and alias in other for _mid, other in matched):
            continue
        if metric_id not in kept:
            kept.append(metric_id)
    return tuple(kept)


def question_has_phrase(question: str, config: dict[str, Any], key: str) -> bool:
    """配置里的短语是否出现在问句中。短语表空着就等于这条规则关掉。"""
    phrases = (config.get("planner") or {}).get(key) or []
    text = fold_text(question or "", config).casefold()
    return any(str(item).strip() and str(item).casefold() in text for item in phrases)

def _row_sample_config(config: dict[str, Any]) -> dict[str, Any]:
    raw = config.get("query_plan")
    if not isinstance(raw, dict):
        raise ValueError("config.query_plan is required")
    for key in ("row_sample_limit", "row_sample_limit_max", "row_sample_phrases", "row_sample_recent_phrases", "metric_guidance_question"):
        if key not in raw:
            raise ValueError(f"config.query_plan.{key} is required")
    limit_max = int(raw["row_sample_limit_max"])
    limit = int(raw["row_sample_limit"])
    if limit_max < 1 or not 1 <= limit <= limit_max:
        raise ValueError("query_plan.row_sample_limit must be between 1 and row_sample_limit_max")
    phrases = [str(item) for item in raw["row_sample_phrases"] if str(item).strip()]
    recent = [str(item) for item in raw["row_sample_recent_phrases"] if str(item).strip()]
    guidance = str(raw["metric_guidance_question"] or "").strip()
    if not phrases or not guidance:
        raise ValueError("query_plan row sample phrases and guidance question are required")
    return {"limit": limit, "phrases": phrases, "recent": recent, "guidance": guidance}


class LookupPlanCompiler:
    """无状态点查/抽样/主从/未决计划与值域澄清编译器。"""

    def __init__(
        self,
        catalog: Catalog,
        config: dict[str, Any],
        pcfg: dict[str, Any],
        tables: dict[str, Table],
        metrics_by_id: dict[str, dict[str, Any]],
        dimensions_by_id: dict[str, dict[str, Any]],
        row_sample: dict[str, Any],
        value_lookup: Callable[[str, tuple[str, ...], int], tuple[list[str], list[str]] | None],
        aggregate: AggregatePlanCompiler,
    ):
        self.catalog = catalog
        self.config = config
        self.pcfg = pcfg
        self.tables = tables
        self.metrics_by_id = metrics_by_id
        self.dimensions_by_id = dimensions_by_id
        self._row_sample = row_sample
        self._value_lookup = value_lookup
        self._agg = aggregate

    def _wants_row_sample(self, question: str, slots: SlotProposal) -> bool:
        if slots.metric_ids or slots.comparisons or slots.dimension_ids or slots.dimension_filters:
            return False
        if slots.source == "model":
            return slots.top_n is not None
        text = fold_text(question or "", self.config).casefold()
        return any(
            fold_text(phrase, self.config).casefold() in text
            for phrase in self._row_sample["phrases"]
            if phrase
        )

    def _build_row_sample_plan(
        self,
        fact: Table,
        filters: list[dict[str, Any]],
        *,
        order_by: list[dict[str, Any]] | None = None,
        question: str = "",
        limit: int | None = None,
    ) -> QueryPlan:
        cap = int(self.config.get("query_plan", {}).get("row_sample_limit_max", 100))
        eff_limit = min(int(limit), cap) if limit else self._row_sample["limit"]
        return QueryPlan.from_json({
            "version": int(self.config.get("query_plan", {}).get("schema_version", 1)),
            "source_id": fact.system_id,
            "query_mode": "row_sample",
            "fact": {"model_id": fact.ref, "grain": fact.grain},
            "joins": [],
            "metrics": [],
            "dimensions": [],
            "filters": filters,
            "time": None,
            "currency_policy": self._agg._currency_or_none(question, fact),
            "resolved_slots": {},
            "ambiguity_status": "not_applicable",
            "limit": eff_limit,
            "order_by": order_by or [],
        })

    def _row_sample_plan(
        self,
        question: str,
        inspected: dict[str, Any],
        slots: SemanticRequest | None = None,
        *,
        active_request: SemanticRequest | None = None,
    ) -> tuple[QueryPlan | None, str]:
        tables = inspected.get("candidate_tables") or []
        metric = None
        if slots and len(slots.metric_ids) == 1:
            found = self.metrics_by_id.get(slots.metric_ids[0])
            if found and not _is_candidate(found):
                metric = found
        if metric is None and slots is not None and slots.comparisons:
            metric = self._sum_metric_on_candidates(inspected)
        fact_ref = str(metric.get("model") or "") if metric else self._single_sample_table(question, tables)
        fact = self.tables.get(fact_ref) if fact_ref else None
        if fact is None:
            return None, "insufficient_evidence"
        mismatch = self._system_mismatch(fact_ref, active_request)
        if mismatch:
            return None, mismatch
        order_by: list[dict[str, Any]] = []
        if (slots is None or slots.source != "model") and any(
            phrase.casefold() in (question or "").casefold() for phrase in self._row_sample["recent"] if phrase
        ):
            fields = self._agg._time_role_fields(fact_ref)
            if len(fields) == 1:
                order_by.append({"target": fields[0].rsplit(".", 1)[-1], "descending": True})
        filters: list[dict[str, Any]] = []
        if metric and str(metric.get("model") or "") == fact_ref and slots is not None:
            declared, filter_reason = self._agg._metric_filters(metric, fact)
            if filter_reason:
                return None, filter_reason
            filters.extend(declared)
            measure = str(metric.get("measure") or "")
            filters.extend({"field_id": f"{fact.ref}.{measure}", "op": item["op"], "value": item["value"]} for item in slots.comparisons)
        req_limit = slots.top_n if (slots is not None and slots.top_n) else None
        return self._build_row_sample_plan(fact, filters, order_by=order_by, question=question, limit=req_limit), "ready"

    def _single_sample_table(self, question: str, tables: list[dict[str, Any]]) -> str:
        """候选表恰好一张，或问句点名了其中恰好一张（表名或实体显示名）。多张又点不准就空。"""
        refs = [str(item.get("table") or "") for item in tables if item.get("table")]
        if len(refs) == 1:
            return refs[0]
        text = fold_text(question or "", self.config).casefold()
        entity_labels: dict[str, list[str]] = {}
        for ent in self.catalog.ontology.get("canonical_entities") or []:
            dn = fold_text(str(ent.get("display_name") or "").strip(), self.config).casefold()
            for key_name in ("canonical_key", "business_identifier"):
                tref = str(ent.get(key_name) or "").rpartition(".")[0]
                if dn and tref:
                    entity_labels.setdefault(tref, []).append(dn)
        named = [
            ref for ref in refs
            if any(
                label and label in text
                for label in [ref.casefold(), *entity_labels.get(ref, []), (self.tables[ref].name.casefold() if ref in self.tables else "")]
            )
        ]
        unique = list(dict.fromkeys(named))
        return unique[0] if len(unique) == 1 else ""

    def _sum_metric_on_candidates(self, inspected: dict[str, Any]) -> dict[str, Any] | None:
        """查找带比较时，表上若有多个指标，只用那一个求和指标来定过滤列。"""
        tables = inspected.get("candidate_tables") or []
        if not tables:
            return None
        fact_ref = str(tables[0].get("table") or "")
        fact = self.tables.get(fact_ref)
        if fact is None:
            return None
        sums = []
        for metric in self.catalog.ontology.get("metrics", []):
            if _is_candidate(metric) or str(metric.get("model") or "") != fact_ref:
                continue
            if str(metric.get("aggregation") or "").casefold() != "sum":
                continue
            measure = str(metric.get("measure") or "")
            if any(column.name == measure for column in fact.columns):
                sums.append(metric)
        return sums[0] if len(sums) == 1 else None

    def _dimension_value_plan(
        self,
        question: str,
        value: str,
        slots: SemanticRequest,
        *,
        active_request: SemanticRequest | None = None,
    ) -> QueryPlan | None:
        """取值澄清之后：按 label 列等值过滤 row_sample 出该条记录。不汇总、不 JOIN。"""
        dims = self._label_value_dimensions(slots)
        if len(dims) != 1:
            return None
        dim = dims[0]
        table_ref, _, _column = str(dim.get("field") or "").rpartition(".")
        fact = self.tables.get(table_ref)
        if fact is None or self._system_mismatch(table_ref, active_request):
            return None
        label_column = str(dim.get("label_column") or "").strip()
        return self._build_row_sample_plan(
            fact, [{"field_id": f"{fact.ref}.{label_column}", "op": "eq", "value": value}], question=question,
        )

    def _mapping_validity_and_label(
        self,
        canonical: dict[str, Any],
        fact: Table,
        projection: list[str],
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        columns = canonical.get("mapping_columns") or {}
        canonical_column = str(columns.get("canonical_key") or "")
        valid_from = str(columns.get("valid_from") or "")
        valid_to = str(columns.get("valid_to") or "")
        validity = None
        if canonical_column and valid_from and valid_to:
            validity = {
                "valid_from": valid_from,
                "valid_to": valid_to,
                "as_of": self._agg._as_of_date(),
                "canonical": canonical_column,
            }
            if canonical_column not in projection:
                projection.append(canonical_column)
        label = None
        label_table, _, label_column = str(canonical.get("label_field") or "").rpartition(".")
        key = str(canonical.get("canonical_key") or "").rpartition(".")[2]
        if label_column and label_table and label_table != fact.ref and key and canonical_column:
            label = {"table": label_table, "key": key, "column": label_column, "from_column": canonical_column}
        return validity, label

    def _attribute_columns(self, question: str, entity: dict[str, Any]) -> list[str]:
        found = []
        for attr in entity.get("attributes") or []:
            if isinstance(attr, str):
                column = attr.strip()
                if column and term_in_question(question, column) and column not in found:
                    found.append(column)
                continue
            if not isinstance(attr, dict):
                continue
            aliases = [str(alias) for alias in attr.get("aliases") or [] if alias]
            if not any(term_in_question(question, alias) for alias in aliases):
                continue
            column = str(attr.get("column") or "")
            if column and column not in found:
                found.append(column)
        return found

    def _dimension_listing_plan(
        self, question: str, slots: SemanticRequest, *, active_request: SemanticRequest | None = None,
    ) -> tuple[QueryPlan | None, str]:
        """无指标维查询：支持结构化 dimension_filters（单/多维过滤明细或过滤去重）与旧 in_values/去重列举。"""
        proj_dims = [
            self.dimensions_by_id[did] for did in slots.dimension_ids
            if did in self.dimensions_by_id and not _is_candidate(self.dimensions_by_id[did])
        ]
        filter_dims: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for df in slots.dimension_filters:
            d = self.dimensions_by_id.get(str(df.get("dimension_id") or ""))
            if d is None or _is_candidate(d):
                return None, "unknown_field" if d is None else "dimension_not_reachable"
            filter_dims.append((d, df))
        all_dims = [*proj_dims, *(d for d, _ in filter_dims)]
        if not all_dims or any(d.get("time_role") or d.get("snapshot_role") or d.get("role_filter") or d.get("label_column") for d in all_dims):
            return None, "insufficient_evidence"
        refs = {str(d.get("field") or "").rpartition(".")[0] for d in all_dims}
        if len(refs) != 1:
            return None, "insufficient_evidence"
        fact_ref = next(iter(refs))
        fact = self.tables.get(fact_ref)
        if fact is None:
            return None, "insufficient_evidence"
        mismatch = self._system_mismatch(fact_ref, active_request)
        if mismatch:
            return None, mismatch
        if filter_dims:
            built_filters = [
                build_dimension_filter_clause(d, df, value_lookup=self._value_lookup, limit=self._row_sample["limit"], config=self.config)
                for d, df in filter_dims
            ]
            filter_ids = {str(d.get("id") or "") for d, _ in filter_dims}
            if proj_dims and any(str(d.get("id") or "") not in filter_ids for d in proj_dims):
                return self._distinct_values_plan(fact, proj_dims, built_filters), "ready"
            return self._build_row_sample_plan(fact, built_filters, question=question, limit=slots.top_n), "ready"
        if slots.in_values:
            if slots.source == "model":
                return None, "dimension_filter_required"
            bound_dim, vals = bind_in_values_dimension(proj_dims, slots.in_values, self._value_lookup, self._row_sample["limit"], self.config)
            if bound_dim is None or not vals:
                return None, "insufficient_evidence"
            flt = {"field_id": str(bound_dim["field"]), "op": "eq" if len(vals) == 1 else "in", "value": vals[0] if len(vals) == 1 else vals}
            return self._build_row_sample_plan(fact, [flt], question=question), "ready"
        if slots.source == "model":
            if not any(
                dimension_evidence_score(question, d, self.catalog.ontology, self.metrics_by_id, (), self.config) > 0.0
                for d in proj_dims
            ):
                return None, "insufficient_evidence"
        return self._distinct_values_plan(fact, proj_dims, []), "ready"

    def _distinct_values_plan(self, fact: Table, dims: list[dict[str, Any]], filters: list[dict[str, Any]]) -> QueryPlan:
        return QueryPlan.from_json({
            "version": int(self.config.get("query_plan", {}).get("schema_version", 1)),
            "source_id": fact.system_id, "query_mode": "distinct_values",
            "fact": {"model_id": fact.ref, "grain": fact.grain},
            "joins": [], "metrics": [], "filters": filters, "time": None, "resolved_slots": {},
            "dimensions": [{"dimension_id": str(d["id"]), "field_id": str(d["field"])} for d in dims],
            "currency_policy": {"mode": "none"}, "ambiguity_status": "not_applicable",
            "limit": self._row_sample["limit"],
        })

    def _identity_lookup_plan(self, question: str, inspected: dict[str, Any]) -> QueryPlan | None:
        """两个及以上来源编号落在同一规范实体的映射键上：一次 IN 点查。"""
        grouped = self._mapping_source_group(inspected)
        if grouped is None:
            return None
        canonical, table_ref, column, values = grouped
        fact = self.tables.get(table_ref)
        if fact is None or not self._is_exact_column(fact, column):
            return None
        fact_columns = {item.name for item in fact.columns}
        projection = [name for name in self._attribute_columns(question, canonical) if name in fact_columns]
        if column not in projection:
            projection.insert(0, column)
        validity, label = self._mapping_validity_and_label(canonical, fact, projection)
        cap = int(self.pcfg.get("identity_lookup_limit") or self.pcfg["point_lookup_limit"])
        if validity is None or cap < 1:
            return None
        currency, _ = self._agg._currency("", fact)
        return QueryPlan.from_json({
            "version": int(self.config.get("query_plan", {}).get("schema_version", 1)),
            "source_id": fact.system_id,
            "query_mode": "point_lookup",
            "fact": {"model_id": fact.ref, "grain": fact.grain},
            "joins": [],
            "metrics": [],
            "dimensions": [],
            "filters": [{"field_id": f"{fact.ref}.{column}", "op": "in", "value": values}],
            "time": None,
            "currency_policy": currency,
            "resolved_slots": {},
            "ambiguity_status": "not_applicable",
            "limit": min(cap, len(values)),
            "projection": projection,
            "validity": validity,
            "label": label,
        })

    def _mapping_source_group(
        self,
        inspected: dict[str, Any],
    ) -> tuple[dict[str, Any], str, str, list[str]] | None:
        """同一张映射表、同一个来源键列上至少两个已解析编号。多于一组则不猜。"""
        buckets: dict[tuple[str, str], list[str]] = {}
        for entity in inspected.get("resolved_entities") or []:
            if int(entity.get("rows") or 0) < 1:
                continue
            table = str(entity.get("table") or "")
            column = str(entity.get("column") or "")
            value = str(entity.get("value") or "")
            if not table or not column or not value:
                continue
            bucket = buckets.setdefault((table, column), [])
            if value not in bucket:
                bucket.append(value)
        found: tuple[dict[str, Any], str, str, list[str]] | None = None
        for (table, column), values in buckets.items():
            if len(values) < 2:
                continue
            canonical = self._agg._canonical_entity(table)
            if canonical is None or str(canonical.get("mapping_table") or "") != table:
                continue
            source_key = str((canonical.get("mapping_columns") or {}).get("source_key") or "")
            if column != source_key:
                continue
            if found is not None:
                return None
            found = (canonical, table, column, values)
        return found

    def _point_lookup_plan(
        self,
        question: str,
        inspected: dict[str, Any],
        *,
        active_request: SemanticRequest | None = None,
    ) -> tuple[QueryPlan | None, str]:
        """恰好一个已解析实体、且列是认证键 → 点查。无 JOIN。

        问句点到实体上声明的属性时只投影那些列。映射表按 valid_from/valid_to 和 as_of 取当前行。
        """
        entities = [e for e in inspected.get("resolved_entities") or [] if int(e.get("rows") or 0) >= 1]
        if len(entities) == 2:
            mapped = [e for e in entities if self._agg._canonical_entity(str(e.get("table") or ""), mapping_only=True)]
            if len(mapped) == 1:
                canon_map = self._agg._canonical_entity(str(mapped[0].get("table") or ""), mapping_only=True)
                other = next(e for e in entities if e is not mapped[0])
                canon_other = self._agg._canonical_entity(str(other.get("table") or ""))
                if canon_map and canon_other and canon_map.get("id") == canon_other.get("id"):
                    entities = mapped
        if not entities:
            return None, "insufficient_evidence"
        if len(entities) > 1:
            keys = {(str(e.get("table") or ""), str(e.get("column") or "")) for e in entities}
            if len(keys) != 1:
                return None, "insufficient_evidence"
        entity = entities[0]
        fact = self.tables.get(str(entity.get("table") or ""))
        col = str(entity.get("column") or "")
        if fact is None or not self._is_exact_column(fact, col):
            return None, "insufficient_evidence"
        canonical = self._agg._canonical_entity(fact.ref)
        asked = self._attribute_columns(question, canonical) if canonical else []
        fact_columns = {column.name for column in fact.columns}
        projection = [name for name in asked if name in fact_columns]
        validity, label = (None, None)
        if canonical is not None and fact.ref == str(canonical.get("mapping_table") or ""):
            validity, label = self._mapping_validity_and_label(canonical, fact, projection)
        currency, _ = self._agg._currency("", fact)
        values = list(dict.fromkeys(str(e["value"]) for e in entities if e.get("value") not in (None, "")))
        cap = int(self.pcfg.get("identity_lookup_limit") or self.pcfg["point_lookup_limit"])
        flt = (
            {"field_id": f"{fact.ref}.{col}", "op": "in", "value": values}
            if len(values) > 1
            else {"field_id": f"{fact.ref}.{col}", "op": "eq", "value": entity["value"]}
        )
        plan = QueryPlan.from_json({
            "version": int(self.config.get("query_plan", {}).get("schema_version", 1)),
            "source_id": fact.system_id,
            "query_mode": "point_lookup",
            "fact": {"model_id": fact.ref, "grain": fact.grain},
            "joins": [],
            "metrics": [],
            "dimensions": [],
            "filters": [flt],
            "time": None,
            "currency_policy": currency,
            "resolved_slots": {},
            "ambiguity_status": "not_applicable",
            "limit": min(cap, len(values)) if len(values) > 1 else int(self.pcfg["point_lookup_limit"]),
            "projection": projection,
            "validity": validity,
            "label": label,
        })
        if len(values) > 1:
            return plan, "ready"
        detail, detail_reason = self._detail_sub_plan(question, fact, entity, active_request=active_request)
        if detail_reason:
            return None, detail_reason
        if detail is not None:
            plan = QueryPlan.from_json({**plan.to_json(), "query_mode": "master_detail", "detail": detail.to_json()})
        return plan, "ready"

    def _detail_sub_plan(
        self,
        question: str,
        fact: Table,
        entity: dict[str, Any],
        *,
        active_request: SemanticRequest | None = None,
    ) -> tuple[QueryPlan | None, str | None]:
        """问句点名了主实体一条已认证从表边（pack 里的名词别名），就补一份从表行样本子计划：
        不 JOIN、不聚合、按边的外键等值过滤、行数上限走 row_sample 配置。fanout_warning 边
        在这里是安全的——乘法只会在 JOIN/聚合里发生。命中多条边不猜，交给上层拒绝。"""
        text = (question or "").casefold()
        approved = {
            str(item).casefold()
            for item in (self.config.get("planner", {}) or {}).get("approved_relationship_statuses", ["known"])
        }
        from_field = f"{fact.ref}.{entity['column']}"
        matches = []
        for rel in self.catalog.ontology.get("relationships", []):
            if str(rel.get("status") or "").casefold() not in approved:
                continue
            if str(rel.get("from") or "") != from_field:
                continue
            aliases = [str(alias) for alias in rel.get("aliases") or [] if str(alias).strip()]
            if any(term_in_question(text, alias.casefold()) for alias in aliases):
                matches.append(rel)
        if not matches:
            return self._canonical_mapping_detail(question, fact, entity, active_request=active_request)
        if len(matches) > 1:
            return None, "unresolved_ambiguity"
        rel = matches[0]
        to_field = str(rel.get("to") or "")
        detail_ref = to_field.rpartition(".")[0]
        detail_fact = self.tables.get(detail_ref)
        if not detail_ref or detail_fact is None:
            return None, "insufficient_evidence"
        mismatch = self._system_mismatch(detail_ref, active_request)
        if mismatch:
            return None, mismatch
        return self._build_row_sample_plan(
            detail_fact, [{"field_id": to_field, "op": "eq", "value": entity["value"]}],
        ), None

    def _canonical_mapping_detail(
        self,
        question: str,
        fact: Table,
        entity: dict[str, Any],
        *,
        active_request: SemanticRequest | None = None,
    ) -> tuple[QueryPlan | None, str | None]:
        """当点查命中规范主实体主键时附加有效映射表子计划：模型路径由 include_mapping 显式触发，冻结词法路径沿用短语表。"""
        if active_request is not None and active_request.source == "model":
            if not active_request.include_mapping:
                return None, None
        elif not question_has_phrase(question, self.config, "mapping_lookup_phrases"):
            return None, None
        canonical = self._agg._canonical_entity(fact.ref)
        if canonical is None:
            return None, None
        from_field = f"{fact.ref}.{entity['column']}"
        if str(canonical.get("canonical_key") or "") != from_field:
            return None, None
        map_ref = str(canonical.get("mapping_table") or "")
        canon_col = str((canonical.get("mapping_columns") or {}).get("canonical_key") or "")
        detail_fact = self.tables.get(map_ref)
        if not map_ref or not canon_col or detail_fact is None:
            return None, None
        mismatch = self._system_mismatch(map_ref, active_request)
        if mismatch:
            return None, mismatch
        detail_plan = self._build_row_sample_plan(
            detail_fact, [{"field_id": f"{map_ref}.{canon_col}", "op": "eq", "value": entity["value"]}],
        )
        if canonical.get("validity_required"):
            validity, _ = self._mapping_validity_and_label(canonical, detail_fact, [])
            if validity is not None:
                detail_plan = replace(detail_plan, validity=validity)
        return detail_plan, None

    def _should_route_metric_to_master_detail(
        self,
        question: str,
        inspected: dict[str, Any],
        metric: dict[str, Any],
        slots: SemanticRequest,
    ) -> bool:
        """无过滤头表金额/明细混合问法（如单号+商品明细+订单总额）：不走会触发扇出的
        聚合，只在单实体命中头表且无额外聚合维/比较/时间槽时走安全的 master_detail 双查询。"""
        if metric.get("filters") or slots.dimension_ids or slots.dimension_filters or slots.comparisons or slots.in_values or slots.top_n is not None or slots.time_phrases:
            return False
        entities = [e for e in inspected.get("resolved_entities") or [] if int(e.get("rows") or 0) >= 1]
        if len(entities) != 1:
            return False
        entity = entities[0]
        fact_ref = str(metric.get("model") or "")
        if not fact_ref or str(entity.get("table") or "") != fact_ref:
            return False
        fact = self.tables.get(fact_ref)
        if fact is None:
            return False
        detail, detail_reason = self._detail_sub_plan(question, fact, entity)
        if detail is not None and not detail_reason:
            return True
        return False

    def _unresolved_plan(
        self,
        question: str,
        inspected: dict[str, Any],
        slots: SlotProposal | None = None,
    ) -> QueryPlan | None:
        """澄清挂起时的不完整计划：有事实表就填，JOIN 留空，ambiguity_status=unresolved。"""
        clarification = inspected.get("clarification") or {}
        metric = None
        if clarification.get("kind") != "metric":
            if slots and len(slots.metric_ids) == 1:
                metric = self.metrics_by_id.get(slots.metric_ids[0])
            else:
                metric = self._unique_metric(question)
        fact = self.tables.get(str(metric.get("model") or "")) if metric else None
        if fact is None:
            candidates = inspected.get("candidate_tables") or []
            fact = self.tables.get(str(candidates[0]["table"])) if candidates else None
        if fact is None:
            return None
        metrics = []
        slots: dict[str, Any] = {}
        if metric and any(c.name == str(metric.get("measure") or "") for c in fact.columns):
            metrics.append({
                "metric_id": str(metric.get("id") or ""),
                "aggregate": str(metric.get("aggregation") or ""),
                "field_id": f"{fact.ref}.{metric.get('measure')}",
            })
            slots["metric"] = {
                "value": str(metric.get("id") or ""),
                "resolution": "explicit_question",
                "evidence_id": f"metric:{metric.get('id')}",
            }
        currency, _ = self._agg._currency("", fact)
        return QueryPlan.from_json({
            "version": int(self.config.get("query_plan", {}).get("schema_version", 1)),
            "source_id": fact.system_id,
            "query_mode": "aggregate",
            "fact": {"model_id": fact.ref, "grain": fact.grain},
            "joins": [],
            "metrics": metrics,
            "dimensions": [],
            "filters": [],
            "time": None,
            "currency_policy": currency,
            "resolved_slots": slots,
            "ambiguity_status": "unresolved",
            "limit": int(self.pcfg["default_limit"]),
        })

    def _unique_metric(self, question: str) -> dict[str, Any] | None:
        slots = extract_slots(question, self.catalog.ontology, self.config)
        if len(slots.metric_ids) != 1:
            return None
        return self.metrics_by_id.get(slots.metric_ids[0])

    def _is_exact_column(self, fact: Table, column: str) -> bool:
        """点查只允许主键、*_id，或 identifier_patterns 声明的列。"""
        if any(c.name == column and (c.primary_key or c.name.casefold().endswith("_id")) for c in fact.columns):
            return True
        return any(
            resolve_identifier_table(item) == fact.ref and str(item.get("column") or "") == column
            for item in self.catalog.ontology.get("identifier_patterns", [])
        )

    def _system_mismatch(self, fact_ref: str, active_request: SemanticRequest | None = None) -> str | None:
        if active_request and active_request.system_id and fact_ref and active_request.system_id != fact_ref.split(".", 1)[0]:
            return "system_mismatch"
        return None

    def _value_dimensions(self, slots: SemanticRequest) -> list[dict[str, Any]]:
        return [
            dim for ident in slots.dimension_ids
            if (dim := self.dimensions_by_id.get(ident)) and not dim.get("time_role") and not dim.get("snapshot_role")
        ]

    def _label_value_dimensions(self, slots: SemanticRequest) -> list[dict[str, Any]]:
        """声明了 label_column 的角色维：同一主体可能有多条记录，取值要用户指明。"""
        return [dim for dim in self._value_dimensions(slots) if str(dim.get("label_column") or "").strip()]

    def _dimension_value_clarification(
        self,
        slots: SemanticRequest,
        inspected: dict[str, Any],
    ) -> dict[str, Any] | None:
        """无指标、无实体、只命中一个带 label_column 的维：列出取值样本请用户指明哪一条。"""
        if slots.metric_ids:
            return None
        if any(int(e.get("rows") or 0) >= 1 for e in inspected.get("resolved_entities") or []):
            return None
        dims = self._label_value_dimensions(slots)
        if len(dims) != 1:
            return None
        dim = dims[0]
        table_ref, _, _column = str(dim.get("field") or "").rpartition(".")
        label_field = f"{table_ref}.{str(dim.get('label_column')).strip()}"
        found = self._value_lookup(label_field, (), self._row_sample["limit"])
        if found is None:
            return None
        _missing, sample = found
        if len(sample) < 2:
            return None
        aliases = [str(a) for a in dim.get("aliases") or [] if a]
        label = min(aliases, key=len) if aliases else str(dim.get("id") or "")
        template = str((self.config.get("clarification") or {}).get("value_question") or "").strip()
        if not template:
            raise ValueError("config.clarification.value_question is required")
        return {"kind": "dimension_value", "dimension": str(dim.get("id") or ""), "label_field": label_field, "options": list(sample), "question": template.format(label=label)}

    def _identifier_column(self, value: str) -> str | None:
        """编号若完整命中带表列的标识模式，返回那一列。否则不是已绑定的编号。"""
        for item in self.catalog.ontology.get("identifier_patterns") or []:
            if not item.get("table") or not item.get("column"):
                continue
            try:
                if re.fullmatch(str(item["regex"]), value, re.I) is not None:
                    return str(item["column"])
            except re.error:
                continue
        return None

    def _filter_foreign_identifiers(self, values: tuple[str, ...], slots: SemanticRequest) -> tuple[str, ...]:
        columns = {str(dim.get("field") or "").rsplit(".", 1)[-1] for dim in self._value_dimensions(slots)}
        kept = [str(v) for v in values if not ((b := self._identifier_column(str(v))) and b not in columns)]
        return tuple(dict.fromkeys(kept))

    def _without_foreign_identifiers(self, slots: SemanticRequest) -> SemanticRequest:
        """已经绑到别的列上的编号，不能再当这个维的过滤值（同时覆盖 dimension_filters 与旧 in_values）。"""
        updated = slots
        if updated.in_values:
            unique = self._filter_foreign_identifiers(updated.in_values, updated)
            if unique != updated.in_values:
                updated = replace(updated, in_values=unique)
        if updated.dimension_filters:
            kept_filters: list[dict[str, Any]] = []
            changed = False
            for df in updated.dimension_filters:
                dim = self.dimensions_by_id.get(str(df.get("dimension_id") or ""))
                col = str(dim.get("field") or "").rsplit(".", 1)[-1] if dim else ""
                raw_vals = [str(v) for v in (df.get("values") or []) if str(v).strip()]
                if col:
                    kept_vals = [v for v in raw_vals if not ((b := self._identifier_column(v)) and b != col)]
                else:
                    kept_vals = raw_vals
                if kept_vals != raw_vals:
                    changed = True
                if kept_vals:
                    kept_filters.append({"dimension_id": df["dimension_id"], "op": df["op"], "values": kept_vals})
            if changed:
                updated = replace(updated, dimension_filters=tuple(kept_filters))
        return updated

    def _unknown_value_clarification(
        self, slots: SemanticRequest, *, extra_values: tuple[str, ...] = (),
    ) -> dict[str, Any] | None:
        """校验 dimension_filters 与单维 in_values 值域；未命中时反查同表兄弟维给出精确改维建议。"""
        template = str(self.pcfg.get("unknown_value_question") or "").strip()
        if not template:
            return None
        limit = int((self.config.get("ontology_profile") or {}).get("max_distinct_labels") or 6)
        checks = [
            (d, tuple(str(v) for v in df.get("values") or [] if str(v).strip()))
            for df in slots.dimension_filters
            if (d := self.dimensions_by_id.get(str(df.get("dimension_id") or ""))) is not None
            and not _is_candidate(d)
            and not d.get("time_role")
            and not d.get("snapshot_role")
        ]
        dims = self._value_dimensions(slots)
        legacy_vals = tuple(dict.fromkeys([*slots.in_values, *extra_values]))
        if legacy_vals and len(dims) == 1:
            checks.append((dims[0], legacy_vals))
        return check_unknown_value_filters(checks, self.dimensions_by_id, self._value_lookup, limit, self.config, template)
