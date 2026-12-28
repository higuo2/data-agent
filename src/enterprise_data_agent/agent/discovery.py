"""Stateless schema-discovery projection, agent config validation, and AgentResult DTO.

Pure leaf helper module inside agent/ with zero dependency on agent.py.
"""
from __future__ import annotations
from dataclasses import dataclass, field
import re
from typing import Any
from ..catalog import Catalog
from ..plan.plan_gen import PlanGenerator
from ..plan.slots import SessionState
from ..retrieve.retrieval import Candidate

_COMPOSITION_KEYS = ("numerator", "denominator", "minuend", "subtrahend")


def _metric_models(
    metric: dict[str, Any],
    by_id: dict[str, dict[str, Any]],
    seen: set[str] | None = None,
) -> set[str]:
    """解析认证指标依赖的物理表；组合指标递归解析组成指标且拒绝未转正分支。"""
    if str(metric.get("status") or "").casefold() == "candidate":
        return set()
    model = str(metric.get("model") or "").strip()
    if model:
        return {model}
    comp = metric.get("composition")
    metric_id = str(metric.get("id") or "").strip()
    if not isinstance(comp, dict) or not metric_id:
        return set()
    visited = set(seen or set())
    if metric_id in visited:
        return set()
    visited.add(metric_id)
    tables: set[str] = set()
    for key in _COMPOSITION_KEYS:
        if key not in comp:
            continue
        child = by_id.get(str(comp.get(key) or "").strip())
        if not child:
            return set()
        child_models = _metric_models(child, by_id, visited)
        if not child_models:
            return set()
        tables.update(child_models)
    return tables


def _entity_tables(entity: dict[str, Any]) -> set[str]:
    """抽取主实体声明的规范主表、映射表与业务编号表（用于 discover_schema 暴露）。"""
    tables: set[str] = set()
    mapping_table = str(entity.get("mapping_table") or "").strip()
    if mapping_table:
        tables.add(mapping_table)
    for key in ("canonical_key", "business_identifier"):
        table = str(entity.get(key) or "").rpartition(".")[0].strip()
        if table:
            tables.add(table)
    return tables


def _allowed_dimensions_for_metric(
    metric: dict[str, Any],
    metrics_by_id: dict[str, dict[str, Any]],
    catalog: Catalog,
    generator: PlanGenerator | None,
    refs: set[str] | None = None,
) -> list[str]:
    """用内存对象图静态计算该认证指标可达的合法 dimension_id（零 SQL I/O）。"""
    models = _metric_models(metric, metrics_by_id)
    if not models:
        return []
    allowed: list[str] = []
    for dim in catalog.ontology.get("dimensions", []):
        dim_id = str(dim.get("id") or "").strip()
        field_ref = str(dim.get("field") or "").strip()
        if not dim_id or not field_ref or str(dim.get("status") or "").casefold() == "candidate":
            continue
        dim_table = field_ref.rpartition(".")[0]
        if refs is not None and dim_table not in refs:
            continue
        if dim.get("time_role") or dim.get("snapshot_role"):
            if dim_table in models:
                allowed.append(dim_id)
            continue
        if all(dim_table == fact_ref for fact_ref in models):
            allowed.append(dim_id)
            continue
        if generator is None:
            continue
        reachable = True
        for fact_ref in models:
            if dim_table == fact_ref:
                continue
            _hops, err = generator.joins_to(fact_ref, dim_table, dim)
            if err:
                reachable = False
                break
        if reachable:
            allowed.append(dim_id)
    return allowed


def build_schema_payload(
    catalog: Catalog,
    tables: list[Candidate],
    generator: PlanGenerator | None = None,
) -> dict[str, Any]:
    """将命中的候选表集合投影为 discover_schema 工具返回的指标/维度/主实体视图。"""
    refs = {item.ref for item in tables}
    all_metrics = catalog.ontology.get("metrics", [])
    metrics_by_id = {str(item.get("id") or ""): item for item in all_metrics if item.get("id")}
    metrics = []
    for metric in all_metrics:
        if not metric.get("id"):
            continue
        models = _metric_models(metric, metrics_by_id)
        if not models or not models.issubset(refs):
            continue
        systems = sorted({m.split(".", 1)[0] for m in models if "." in m})
        entry: dict[str, Any] = {
            "metric_id": str(metric["id"]),
            "aliases": [str(alias) for alias in metric.get("aliases") or [] if alias],
        }
        if len(systems) == 1:
            entry["system_id"] = systems[0]
        if metric.get("aggregation"):
            entry["aggregation"] = str(metric["aggregation"])
        if metric.get("grain"):
            entry["grain"] = str(metric["grain"])
        if metric.get("description"):
            entry["description"] = str(metric["description"])
        if metric.get("default_dimensions"):
            entry["default_dimensions"] = list(metric["default_dimensions"])
        if isinstance(metric.get("composition"), dict):
            entry["composition"] = dict(metric["composition"])
        if generator is not None:
            entry["allowed_dimensions"] = _allowed_dimensions_for_metric(
                metric, metrics_by_id, catalog, generator, refs,
            )
        metrics.append(entry)
    dimensions = []
    for dim in catalog.ontology.get("dimensions", []):
        table = str(dim.get("field") or "").rpartition(".")[0]
        if table not in refs or not dim.get("id"):
            continue
        dim_entry: dict[str, Any] = {
            "dimension_id": str(dim["id"]),
            "aliases": [str(alias) for alias in dim.get("aliases") or [] if alias],
        }
        if dim.get("description"):
            dim_entry["description"] = str(dim["description"])
        if isinstance(dim.get("value_labels"), dict) and dim["value_labels"]:
            dim_entry["value_labels"] = dict(dim["value_labels"])
        if dim.get("concept"):
            dim_entry["concept"] = str(dim["concept"])
        if dim.get("time_role"):
            dim_entry["time_role"] = True
        if dim.get("snapshot_role"):
            dim_entry["snapshot_role"] = True
        dimensions.append(dim_entry)
    entity_sets = []
    for entity in catalog.ontology.get("canonical_entities", []):
        tables_for_entity = _entity_tables(entity)
        if not entity.get("id") or not (tables_for_entity & refs):
            continue
        detail_links = []
        for rel in catalog.ontology.get("relationships", []):
            if str(rel.get("status") or "").casefold() != "known":
                continue
            if str(rel.get("cardinality") or "").casefold() not in {"one_to_many", "one_to_one"}:
                continue
            from_table = str(rel.get("from") or "").rpartition(".")[0]
            if from_table not in tables_for_entity:
                continue
            detail_links.append({
                "relationship_id": str(rel.get("id") or ""),
                "target_table": str(rel.get("to") or "").rpartition(".")[0],
                "aliases": [str(a) for a in rel.get("aliases") or [] if a],
            })
        item: dict[str, Any] = {
            "entity_id": str(entity["id"]),
            "display_name": str(entity.get("display_name") or ""),
            "canonical_key": str(entity.get("canonical_key") or ""),
        }
        if entity.get("mapping_table"):
            item["mapping_table"] = str(entity["mapping_table"])
            item["supports_mapping_lookup"] = True
        if entity.get("source_keys"):
            item["source_keys"] = list(entity["source_keys"])
        if entity.get("attributes"):
            item["attributes"] = list(entity["attributes"])
        if detail_links:
            item["detail_links"] = detail_links
            if any(link.get("aliases") for link in detail_links):
                item["supports_detail_lookup"] = True
        entity_sets.append(item)
    return {
        "tables": [
            {"ref": item.ref, "score": item.score, "system_id": item.system_id, "table_name": item.table_name}
            for item in tables
        ],
        "metrics": metrics,
        "dimensions": dimensions,
        "entity_sets": entity_sets,
    }


def _all_reasons(reason: str, expected: str) -> bool:
    """逗号拼接的原因（paired 路径是 指标:原因 形式）每一段都是 expected 才算数。
    混入 fanout_risk 这类不可重试原因时不放行。"""
    parts = [part.strip() for part in str(reason or "").split(",") if part.strip()]
    return bool(parts) and all(part.rpartition(":")[2] == expected for part in parts)


def _agent_config(config: dict[str, Any]) -> dict[str, Any]:
    """读取 config.agent：步数上限、空结果重试次数、回传行数上限、哪些意图算问数。"""
    raw = config.get("agent")
    if not isinstance(raw, dict):
        raise ValueError("config.agent is required")
    for key in ("max_steps", "max_retries", "max_result_rows", "data_intents"):
        if key not in raw:
            raise ValueError(f"config.agent.{key} is required")
    max_steps = int(raw["max_steps"])
    max_retries = int(raw["max_retries"])
    max_rows = int(raw["max_result_rows"])
    if max_steps < 1 or max_retries < 0 or max_rows < 1:
        raise ValueError("agent max_steps, max_result_rows must be >= 1 and max_retries >= 0")
    intents = tuple(str(item) for item in raw["data_intents"])
    if not intents:
        raise ValueError("config.agent.data_intents must be non-empty")
    retain = raw.get("retain_plan_reasons", ["metric_not_certified"])
    if not isinstance(retain, list) or any(not str(item).strip() for item in retain):
        raise ValueError("config.agent.retain_plan_reasons must be a list of reasons")
    feedback = raw.get("refusal_feedback_reasons", ["insufficient_evidence"])
    if not isinstance(feedback, list) or any(not str(item).strip() for item in feedback):
        raise ValueError("config.agent.refusal_feedback_reasons must be a list of reasons")
    if any(str(item).strip() == "fanout_risk" for item in feedback):
        # fanout_risk 按 AGENTS.md 必须澄清或停止，永远不可喂回重试。
        raise ValueError("config.agent.refusal_feedback_reasons must not include fanout_risk")
    max_history = int(raw.get("max_history_turns", 5))
    if not 0 <= max_history <= 20:
        raise ValueError("config.agent.max_history_turns must be between 0 and 20")
    max_empty = int(raw.get("max_empty_diagnoses", 1))
    if not 0 <= max_empty <= 3:
        raise ValueError("config.agent.max_empty_diagnoses must be between 0 and 3")
    grounding_enabled = bool(raw.get("grounding_check_enabled", True))
    conc_threshold = float(raw.get("concentration_threshold", 0.6))
    if not 0.0 <= conc_threshold <= 1.0:
        raise ValueError("config.agent.concentration_threshold must be between 0.0 and 1.0")
    return {
        "max_steps": max_steps,
        "max_retries": max_retries,
        "max_result_rows": max_rows,
        "max_history_turns": max_history,
        "max_empty_diagnoses": max_empty,
        "grounding_check_enabled": grounding_enabled,
        "concentration_threshold": conc_threshold,
        "data_intents": intents,
        "retain_plan_reasons": tuple(str(item) for item in retain),
        "refusal_feedback_reasons": tuple(str(item) for item in feedback),
    }


def build_actionable_feedback(
    reason: str,
    request_dict: dict[str, Any] | None,
    catalog: Catalog,
    generator: PlanGenerator | None,
    config: dict[str, Any],
    *,
    inspected: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """将拒绝码转化为可自愈的结构化错误提示（合法维度/系统/指标/粒度清单），绝不放宽安全不变式。"""
    req = request_dict or {}
    if "fanout_risk" in reason:
        return {"hint": "fanout_risk: do not retry or bypass; stop or clarify with the user."}
    all_metrics = catalog.ontology.get("metrics", [])
    metrics_by_id = {str(m.get("id") or ""): m for m in all_metrics if m.get("id")}
    metric_id = str(req.get("metric_id") or "").strip()
    metric = metrics_by_id.get(metric_id)
    if reason in {"unknown_field", "dimension_not_reachable"}:
        allowed = (
            _allowed_dimensions_for_metric(metric, metrics_by_id, catalog, generator, refs=None)
            if metric is not None
            else [str(d.get("id") or "") for d in catalog.ontology.get("dimensions", []) if d.get("id")]
        )
        submitted = [str(d) for d in (req.get("dimension_ids") or []) if d]
        invalid = [d for d in submitted if d not in allowed]
        alternatives: list[str] = []
        if invalid:
            for item in all_metrics:
                mid = str(item.get("id") or "")
                if not mid or mid == metric_id or str(item.get("status") or "").casefold() == "candidate":
                    continue
                cand_allowed = set(_allowed_dimensions_for_metric(item, metrics_by_id, catalog, generator, refs=None))
                if all(d in cand_allowed for d in invalid):
                    alternatives.append(mid)
        out_fb: dict[str, Any] = {
            "invalid_dimensions": invalid,
            "allowed_dimensions": allowed,
            "hint": "Use only allowed_dimensions for this metric; currency grouping is automatic.",
        }
        if alternatives:
            out_fb["alternative_metrics"] = sorted(alternatives)
        return out_fb
    if "system_mismatch" in reason:
        models = _metric_models(metric, metrics_by_id) if metric is not None else set()
        expected = sorted({m.split(".", 1)[0] for m in models if "." in m})
        return {
            "expected_system_ids": expected,
            "hint": "Remove system_id or use one of expected_system_ids.",
        }
    if reason == "metric_filter_mismatch":
        return {
            "hint": (
                "Metrics belong to the same table but carry different certified filters (e.g. filtered vs unfiltered). "
                "Do not combine them in metric_ids; submit each metric as a separate submit_semantic_query + execute_plan call."
            ),
        }
    if reason in {"metric_not_certified", "count_metric_required"}:
        want_count = reason == "count_metric_required"
        available = [
            str(m["id"])
            for m in all_metrics
            if m.get("id")
            and str(m.get("status") or "").casefold() != "candidate"
            and (not want_count or str(m.get("aggregation") or "").casefold() in {"count", "count_distinct"})
        ]
        return {
            "available_metrics": available,
            "hint": "Pick a certified metric_id from available_metrics, or stop if none matches.",
        }
    if reason == "unknown_system":
        valid_systems = [
            {"system_id": str(s.get("system_id") or ""), "description": str(s.get("description") or "")}
            for s in catalog.systems
            if s.get("system_id")
        ]
        return {
            "valid_systems": valid_systems,
            "hint": "Use one of valid_systems for system_id, or omit system_id.",
        }
    if reason == "time_policy_required":
        grains = list((config.get("query_plan") or {}).get("time_bucket_grains") or [])
        time_dim_ids = {
            str(d.get("id") or "")
            for d in catalog.ontology.get("dimensions", [])
            if d.get("time_role") and d.get("id")
        }
        bad_time_filters = [
            str(df.get("dimension_id") or "")
            for df in (req.get("dimension_filters") or [])
            if isinstance(df, dict) and str(df.get("dimension_id") or "") in time_dim_ids
        ]
        if bad_time_filters:
            return {
                "invalid_time_filters": bad_time_filters,
                "allowed_time_bucket_grains": grains,
                "hint": (
                    f"Time dimension(s) {bad_time_filters} (time_role=true) cannot be placed in dimension_filters. "
                    'Remove them from dimension_filters and pass date ranges in time_phrases (e.g. ["2025-10-01/2025-12-31"] or ["2025年第四季度"]), '
                    "or grouping in time_bucket_grain."
                ),
            }
        time_models = {
            str(d.get("field") or "").rpartition(".")[0]
            for d in catalog.ontology.get("dimensions", [])
            if d.get("time_role") and "." in str(d.get("field") or "")
        }
        out_time: dict[str, Any] = {
            "allowed_time_bucket_grains": grains,
            "hint": (
                "If the question has no time filter or time grouping, omit BOTH time_phrases and time_bucket_grain. "
                "Otherwise use an allowed time_bucket_grain or valid relative/ISO time_phrases. "
                "Each submit_semantic_query accepts AT MOST ONE period in time_phrases; for multi-period comparison, "
                "run one submit_semantic_query + execute_plan per period, then call compare_results."
            ),
        }
        if metric is not None and not (_metric_models(metric, metrics_by_id) & time_models):
            alt_time = sorted({
                str(item.get("id") or "")
                for item in all_metrics
                if item.get("id")
                and str(item.get("status") or "").casefold() != "candidate"
                and (_metric_models(item, metrics_by_id) & time_models)
            })
            if alt_time:
                out_time["alternative_metrics_with_time"] = alt_time
                out_time["hint"] = (
                    f"Metric {metric_id} has no time dimension; omit time grouping to query overall {metric_id}, "
                    "or switch to one of alternative_metrics_with_time."
                )
        return out_time
    if reason == "currency_policy_required":
        return {
            "hint": (
                "Multi-currency metrics automatically group by currency when currency_codes is omitted. "
                "Leave currency_codes empty to group by all currencies, or pass exactly one code to filter a single currency."
            ),
        }
    if reason == "dimension_filter_required":
        pref = inspected or {}
        hit_refs = {str(t.get("table") or "") for t in (pref.get("candidate_tables") or [])[:4] if t.get("table")}
        req_sys = str(req.get("system_id") or "").strip()
        scoped_dims: list[dict[str, Any]] = []
        for d in catalog.ontology.get("dimensions") or []:
            if not isinstance(d, dict) or not d.get("id"):
                continue
            tref = str(d.get("field") or "").rpartition(".")[0]
            if (hit_refs and tref in hit_refs) or (not hit_refs and (not req_sys or tref.startswith(f"{req_sys}."))):
                entry: dict[str, Any] = {
                    "dimension_id": str(d["id"]),
                    "aliases": [str(a) for a in (d.get("aliases") or [])[:4]],
                }
                if isinstance(d.get("value_labels"), dict) and d["value_labels"]:
                    entry["value_labels"] = d["value_labels"]
                scoped_dims.append(entry)
        out_df: dict[str, Any] = {
            "hint": (
                "Flat in_values is retired on the model path. "
                'Use structured dimension_filters instead, e.g. [{"dimension_id": "...", "op": "eq"|"in", "values": ["..."]}].'
            ),
        }
        if scoped_dims[:6]:
            out_df["available_dimensions"] = scoped_dims[:6]
        return out_df
    if reason == "insufficient_evidence":
        pref = inspected or {}
        entities = [e for e in (pref.get("resolved_entities") or []) if int(e.get("rows") or 0) >= 1]
        if entities:
            vals = [str(e.get("value") or "") for e in entities if e.get("value")]
            return {
                "resolved_entities": vals,
                "hint": (
                    f"Exact entity ID(s) {vals} matched. For entity attribute or master-detail lookup, "
                    "remove metric_id and pass entity_values; or choose a matching certified metric_id."
                ),
            }
        hit_refs = {str(t.get("table") or "") for t in (pref.get("candidate_tables") or [])[:4] if t.get("table")}
        req_sys = str(req.get("system_id") or "").strip()
        scoped_metrics = [
            {
                "metric_id": str(m["id"]),
                "aliases": [str(a) for a in (m.get("aliases") or [])[:4]],
                "description": str(m.get("description") or ""),
            }
            for m in all_metrics
            if m.get("id")
            and str(m.get("status") or "").casefold() != "candidate"
            and (
                (hit_refs and bool(_metric_models(m, metrics_by_id) & hit_refs))
                or (not hit_refs and (not req_sys or any(ref.startswith(f"{req_sys}.") for ref in _metric_models(m, metrics_by_id))))
            )
        ][:6]
        scoped_dims: list[dict[str, Any]] = []
        for d in catalog.ontology.get("dimensions") or []:
            if not isinstance(d, dict) or not d.get("id"):
                continue
            tref = str(d.get("field") or "").rpartition(".")[0]
            if (hit_refs and tref in hit_refs) or (not hit_refs and (not req_sys or tref.startswith(f"{req_sys}."))):
                entry: dict[str, Any] = {
                    "dimension_id": str(d["id"]),
                    "aliases": [str(a) for a in (d.get("aliases") or [])[:4]],
                }
                if isinstance(d.get("value_labels"), dict) and d["value_labels"]:
                    entry["value_labels"] = d["value_labels"]
                scoped_dims.append(entry)
        scoped_dims = scoped_dims[:6]
        if req.get("in_values") and len(req.get("dimension_ids") or []) > 1:
            payload = {
                "hint": (
                    "Flat in_values is not allowed with multiple dimension_ids. "
                    'Use structured dimension_filters instead, e.g. [{"dimension_id": "...", "op": "eq", "values": ["..."]}].'
                ),
            }
            if scoped_dims:
                payload["available_dimensions"] = scoped_dims
            return payload
        if req.get("dimension_ids") and not metric_id:
            payload = {
                "available_metrics": scoped_metrics,
                "hint": (
                    "Dimension-only query could not compile (cross-table, role_filter, or label_column dimension). "
                    "Call list_dimension_values for enum listing, pass structured dimension_filters "
                    '([{"dimension_id": "...", "op": "eq"|"in", "values": ["..."]}]) using available_dimensions.value_labels '
                    "for filtered row lookup, or pair with a certified metric_id."
                ),
            }
            if scoped_dims:
                payload["available_dimensions"] = scoped_dims
            return payload
        payload = {
            "available_metrics": scoped_metrics,
            "hint": (
                "No certified metric matched the request. Pick a certified metric_id from available_metrics, "
                'OR submit structured dimension_filters ([{"dimension_id": "...", "op": "eq"|"in", "values": ["..."]}]) '
                "using available_dimensions.value_labels when filtering who/which rows match without metric_id, "
                "OR call list_dimension_values / locate_value."
            ),
        }
        if scoped_dims:
            payload["available_dimensions"] = scoped_dims
        return payload
    return {"hint": f"Request refused ({reason}); adjust SemanticRequest fields based on discover_schema."}


def _has_multiple_currencies(columns: list[str], rows: list[Any]) -> bool:
    if "currency" not in columns:
        return False
    idx = columns.index("currency")
    seen = {str(row[idx]).strip() for row in rows if len(row) > idx and str(row[idx] or "").strip()}
    return len(seen) > 1


def annotate_execution_semantics(
    observation: dict[str, Any],
    plan_json: dict[str, Any] | None,
) -> dict[str, Any]:
    """为 execute_plan 返回结果补充可读的语义列映射与多币种禁加警告，不改变原始 rows/columns 契约。"""
    if not observation.get("ok"):
        return observation
    out = dict(observation)
    multi_ccy = False
    if isinstance(observation.get("parts"), list):
        for part in observation["parts"]:
            if isinstance(part, dict) and _has_multiple_currencies(
                list(part.get("columns") or []), list(part.get("rows") or []),
            ):
                multi_ccy = True
                break
    elif _has_multiple_currencies(list(observation.get("columns") or []), list(observation.get("rows") or [])):
        multi_ccy = True
    if multi_ccy:
        out["currency_warning"] = (
            "Multiple currencies present; report each currency separately and NEVER sum across currencies without FX conversion."
        )
    if not isinstance(plan_json, dict):
        return out
    col_map: dict[str, str] = {}
    for i, metric in enumerate(plan_json.get("metrics") or []):
        mid = str(metric.get("metric_id") or "").strip()
        if mid:
            col_map[f"metric_{i}"] = mid
    if not col_map and plan_json.get("query_mode") == "composite":
        resolved_metric = str(((plan_json.get("resolved_slots") or {}).get("metric") or {}).get("value") or "").strip()
        if resolved_metric:
            col_map["metric_0"] = resolved_metric
    for i, dim in enumerate(plan_json.get("dimensions") or []):
        did = str(dim.get("dimension_id") or "").strip()
        if did:
            col_map[f"dim_{i}"] = did
    cols = list(observation.get("columns") or [])
    if "currency" in cols:
        col_map["currency"] = "currency"
    if "time_bucket" in cols:
        col_map["time_bucket"] = str((plan_json.get("time_bucket") or {}).get("grain") or "time_bucket")
    if col_map:
        out["semantic_columns"] = col_map
    if plan_json.get("query_mode"):
        out["query_mode"] = str(plan_json["query_mode"])
    if plan_json.get("source_id"):
        out["source_id"] = str(plan_json["source_id"])
    applied: list[dict[str, Any]] = []
    for flt in plan_json.get("filters") or []:
        if isinstance(flt, dict) and flt.get("field_id"):
            applied.append({
                "field_id": flt.get("field_id"),
                "op": flt.get("op"),
                "value": flt.get("value"),
            })
    time_win = plan_json.get("time")
    if isinstance(time_win, dict) and time_win.get("field_id"):
        applied.append({
            "field_id": time_win.get("field_id"),
            "op": "between",
            "start": time_win.get("start"),
            "end_exclusive": time_win.get("end_exclusive"),
        })
    if applied:
        out["applied_filters"] = applied
    if plan_json.get("having"):
        out["applied_having"] = [dict(h) for h in plan_json["having"] if isinstance(h, dict)]
    if out.get("ties_included"):
        note = (
            f"Top-{out.get('top_n')} had ties at rank {out.get('tied_at_rank')} (value={out.get('tie_value')}); "
            "all tied items at that boundary are included in rows — list every tied item explicitly in final_answer."
        )
        if out.get("ties_truncated"):
            note += " Additional tied items exist beyond the overfetch cap."
        out["ties_note"] = note
    return out


def compact_steps_for_model(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """构造传给 LLM 的紧凑步骤视图：剥离冗余内部 QueryPlan 物理 JSON，保留决策/反馈/结果行与语义列，
    降低多系统多步推理时的 token 膨胀与上下文干扰。原始 steps 在 AgentResult 中完整保留。"""
    compacted: list[dict[str, Any]] = []
    for step in steps:
        tool = str(step.get("tool") or "")
        obs = step.get("observation")
        if tool == "submit_semantic_query" and isinstance(obs, dict) and obs.get("plan") is not None:
            slim_obs = {k: v for k, v in obs.items() if k != "plan"}
            plan = obs.get("plan") if isinstance(obs.get("plan"), dict) else {}
            summary: dict[str, Any] = {
                "query_mode": plan.get("query_mode"),
                "source_id": plan.get("source_id"),
                "metrics": [m.get("metric_id") for m in (plan.get("metrics") or []) if isinstance(m, dict)],
                "dimensions": [d.get("dimension_id") for d in (plan.get("dimensions") or []) if isinstance(d, dict)],
            }
            if plan.get("currency_policy") is not None:
                summary["currency_policy"] = plan.get("currency_policy")
            if plan.get("time") is not None:
                summary["time"] = plan.get("time")
            if plan.get("time_bucket") is not None:
                summary["time_bucket"] = plan.get("time_bucket")
            if plan.get("filters"):
                summary["filters"] = plan.get("filters")
            if plan.get("having"):
                summary["having"] = plan.get("having")
            slim_obs["plan_summary"] = summary
            if slim_obs.get("executable"):
                slim_obs["next_hint"] = (
                    "Plan is ready; call execute_plan next unless another metric must be submitted first."
                )
            compacted.append({"tool": tool, "arguments": step.get("arguments"), "observation": slim_obs})
        elif tool == "execute_plan" and isinstance(obs, dict) and obs.get("truncated"):
            noted = dict(obs)
            noted["truncation_note"] = (
                "Rows are truncated by LIMIT/max_result_rows; row_count is ONLY the displayed sample size, NOT the true total count. "
                "NEVER report row_count as a total count; for counts/totals use a certified COUNT/COUNT_DISTINCT metric or explicitly state that results are truncated."
            )
            compacted.append({"tool": tool, "arguments": step.get("arguments"), "observation": noted})
        else:
            compacted.append(step)
    return compacted


def with_resume_context(
    steps: list[dict[str, Any]],
    session: SessionState | None,
    user_answer: str,
    *,
    matched_option: str | None = None,
) -> list[dict[str, Any]]:
    """把澄清恢复上下文或同会话最近几轮已完成查询摘要拼到模型可见轨迹前部，不污染 AgentResult.steps。"""
    if session is None:
        return steps
    prefix: list[dict[str, Any]] = []
    if session.history and not session.pending_clarification:
        prefix.append({
            "tool": "conversation_history",
            "arguments": {},
            "observation": {
                "recent_turns": list(session.history),
                "hint": (
                    "Prior completed turns in this session. If the user's current question is a follow-up "
                    "(e.g. drill-down by another dimension, filter to a specific currency/value, or compare with another period), "
                    "inherit the relevant system_id, metric_id, and prior constraints in submit_semantic_query "
                    "(call discover_schema or list_dimension_values first if you need dimension_ids or enum codes not listed in recent_turns). "
                    "If the user switches to an unrelated topic, ignore recent_turns."
                ),
            },
        })
    if session.pending_clarification:
        obs: dict[str, Any] = {
            "original_question": session.original_question,
            "pending_clarification": dict(session.pending_clarification),
            "user_answer": user_answer,
            "hint": (
                "User is answering pending_clarification for original_question. "
                "Call submit_semantic_query with question=user_answer AND explicitly set the chosen metric_id "
                "(for kind=metric) or dimension_ids (for kind=dimension_role) from pending_clarification.options, then execute_plan. "
                "NEVER copy option_labels.model into system_id or any argument; omit system_id unless it is a valid top-level system_id."
            ),
        }
        if matched_option:
            obs["matched_option"] = matched_option
            obs["hint"] = (
                f"User answer unambiguously matched option {matched_option!r}. "
                "Call submit_semantic_query with question=user_answer and set metric_id (for kind=metric) or dimension_ids (for kind=dimension_role) "
                f"to {matched_option!r} (do NOT pass option_labels.model as system_id), then execute_plan."
            )
        prefix.append({
            "tool": "clarification_context",
            "arguments": {},
            "observation": obs,
        })
    return prefix + list(steps) if prefix else steps


def summarize_turn_for_history(
    question: str,
    decision: str,
    answer: str | None,
    executions: list[dict[str, Any]],
) -> dict[str, Any]:
    """将一轮已执行查询提炼为紧凑的会话历史条目（只存语义元信息与简短结论，不塞大结果集）。"""
    queries: list[dict[str, Any]] = []
    for entry in executions:
        if not isinstance(entry, dict):
            continue
        exe = entry.get("execution") if isinstance(entry.get("execution"), dict) else {}
        plan = entry.get("plan") if isinstance(entry.get("plan"), dict) else None
        if not exe.get("ok") or plan is None:
            continue
        q_item: dict[str, Any] = {
            "source_id": str(plan.get("source_id") or exe.get("source_id") or ""),
            "query_mode": str(plan.get("query_mode") or exe.get("query_mode") or ""),
            "metric_ids": [
                str(m.get("metric_id"))
                for m in (plan.get("metrics") or [])
                if isinstance(m, dict) and m.get("metric_id")
            ],
            "dimension_ids": [
                str(d.get("dimension_id"))
                for d in (plan.get("dimensions") or [])
                if isinstance(d, dict) and d.get("dimension_id")
            ],
            "row_count": int(exe.get("row_count") or 0),
        }
        if plan.get("time"):
            t = plan["time"]
            if isinstance(t, dict) and t.get("start") and t.get("end_exclusive"):
                q_item["time_window"] = {"start": t["start"], "end_exclusive": t["end_exclusive"]}
        if isinstance(plan.get("time_bucket"), dict) and plan["time_bucket"].get("grain"):
            q_item["time_bucket_grain"] = str(plan["time_bucket"]["grain"])
        if isinstance(plan.get("currency_policy"), dict):
            q_item["currency_policy"] = dict(plan["currency_policy"])
        if plan.get("filters"):
            q_item["filters"] = [
                {"field_id": f.get("field_id"), "op": f.get("op"), "value": f.get("value")}
                for f in plan["filters"]
                if isinstance(f, dict) and f.get("field_id")
            ]
        queries.append(q_item)
    clipped_answer = (str(answer or "").strip()[:300]) or None
    return {
        "question": question,
        "decision": decision,
        "answer": clipped_answer,
        "queries": queries,
    }


def should_reuse_discovery(
    question: str,
    discovered_question: str,
    discovered_candidates: list[Any],
    request: Any,
    has_executions: bool,
    metrics_by_id: dict[str, dict[str, Any]],
    dimensions_by_id: dict[str, dict[str, Any]],
) -> bool:
    """支持 discover_schema 使用改写后的检索词并将命中候选表安全传递给同轮 submit_semantic_query。"""
    if discovered_question == question:
        return True
    if not discovered_candidates or request is None or has_executions:
        return False
    cand_refs = {str(getattr(c, "ref", "") or "") for c in discovered_candidates} - {""}
    req_models = {
        str((metrics_by_id.get(m) or {}).get("model") or "")
        for m in getattr(request, "metric_ids", ()) or ()
    } | {
        str((dimensions_by_id.get(d) or {}).get("field") or "").rpartition(".")[0]
        for d in getattr(request, "dimension_ids", ()) or ()
    } | {
        str((dimensions_by_id.get(str(df.get("dimension_id") or "")) or {}).get("field") or "").rpartition(".")[0]
        for df in getattr(request, "dimension_filters", ()) or ()
    }
    req_models.discard("")
    return not req_models or bool(req_models & cand_refs)


_DERIVED_OPERATIONS = frozenset({"diff", "growth_rate", "ratio", "share"})
_FORBIDDEN_DERIVED_KEYS = frozenset({"left_value", "right_value", "values", "numbers", "rows", "sql"})


def _to_float_or_none(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _currency_signature(execution: dict[str, Any], plan: dict[str, Any]) -> tuple[str, str | None]:
    cols = list(execution.get("columns") or [])
    if "currency" in cols:
        return ("by_currency", None)
    policy = plan.get("currency_policy") if isinstance(plan, dict) else None
    if isinstance(policy, dict):
        mode = str(policy.get("mode") or "none")
        val = policy.get("currency_value")
        if mode == "single_currency" and val:
            return ("single_currency", str(val))
        if mode == "group_by_currency":
            return ("by_currency", None)
    return ("none", None)


def _load_metric_execution(
    executions: list[dict[str, Any]],
    raw_index: Any,
    label: str,
) -> tuple[tuple[int, dict[str, Any], dict[str, Any]] | None, dict[str, Any] | None]:
    if not isinstance(raw_index, int) or isinstance(raw_index, bool) or raw_index < 0 or raw_index >= len(executions):
        return None, {
            "ok": False,
            "queried": False,
            "reason": "invalid_execution_index",
            "field": label,
            "available_indices": list(range(len(executions))),
            "hint": f"Pass a valid integer {label} from previous execute_plan observation.execution_index.",
        }
    entry = executions[raw_index]
    exe = entry.get("execution") if isinstance(entry, dict) else None
    plan = entry.get("plan") if isinstance(entry, dict) else None
    if not isinstance(exe, dict) or not exe.get("ok"):
        return None, {
            "ok": False,
            "queried": False,
            "reason": "execution_not_ok",
            "field": label,
            "index": raw_index,
            "hint": f"Execution {raw_index} did not succeed; only ok=true certified execute_plan results can be compared.",
        }
    if exe.get("truncated"):
        return None, {
            "ok": False,
            "queried": False,
            "reason": "truncated_result",
            "field": label,
            "index": raw_index,
            "hint": f"Execution {raw_index} is truncated by row limit; cannot compute exact comparison or share on partial rows.",
        }
    cols = list(exe.get("columns") or [])
    if "metric_0" not in cols:
        return None, {
            "ok": False,
            "queried": False,
            "reason": "no_metric_column",
            "field": label,
            "index": raw_index,
            "hint": f"Execution {raw_index} has no certified metric_0 column; run an aggregate metric query first.",
        }
    return (raw_index, exe, plan if isinstance(plan, dict) else {}), None


def compute_derived_comparison(
    executions: list[dict[str, Any]],
    arguments: dict[str, Any],
    digits: int = 6,
) -> dict[str, Any]:
    """受控派生计算：只对本轮已执行认证结果（按 execution_index 引用）做 diff / growth_rate / ratio / share。
    严禁接受模型手填数字、严禁跨币种求和、严禁对截断结果算占比或对比。"""
    bad_keys = sorted(_FORBIDDEN_DERIVED_KEYS & set(arguments.keys()))
    if bad_keys:
        return {
            "ok": False,
            "queried": False,
            "reason": "raw_numbers_forbidden",
            "forbidden_keys": bad_keys,
            "hint": "compare_results only accepts execution_index references (left_index/right_index/index), never raw numbers.",
        }
    operation = str(arguments.get("operation") or "").strip().lower()
    if operation not in _DERIVED_OPERATIONS:
        return {
            "ok": False,
            "queried": False,
            "reason": "unsupported_operation",
            "allowed_operations": sorted(_DERIVED_OPERATIONS),
            "hint": "Set operation to one of: diff, growth_rate, ratio, share.",
        }
    if operation == "share":
        raw_idx = arguments.get("index")
        if raw_idx is None:
            raw_idx = arguments.get("left_index")
        if raw_idx is None:
            metric_indices = [
                i for i, e in enumerate(executions)
                if isinstance(e, dict)
                and isinstance(e.get("execution"), dict)
                and e["execution"].get("ok")
                and "metric_0" in (e["execution"].get("columns") or [])
            ]
            if len(metric_indices) == 1:
                raw_idx = metric_indices[0]
        loaded, err = _load_metric_execution(executions, raw_idx, "index")
        if err is not None:
            return err
        idx, exe, _plan = loaded  # type: ignore[misc]
        cols = list(exe.get("columns") or [])
        col_idx = {c: i for i, c in enumerate(cols)}
        metric_pos = col_idx["metric_0"]
        key_cols = [c for c in cols if c != "metric_0"]
        has_ccy = "currency" in col_idx
        ccy_pos = col_idx.get("currency")
        raw_rows = list(exe.get("rows") or [])
        totals: dict[Any, float] = {}
        parsed: list[tuple[list[Any], Any, float | None]] = []
        for row in raw_rows:
            val = _to_float_or_none(row[metric_pos])
            if val is not None and val < 0:
                return {
                    "ok": False,
                    "queried": False,
                    "reason": "negative_values_not_supported_for_share",
                    "index": idx,
                    "hint": "Share-of-total is undefined when metric values contain negatives.",
                }
            scope = row[ccy_pos] if (has_ccy and ccy_pos is not None) else None
            if val is not None:
                totals[scope] = totals.get(scope, 0.0) + val
            parsed.append((row, scope, val))
        out_rows: list[dict[str, Any]] = []
        for row, scope, val in parsed:
            total = totals.get(scope, 0.0)
            key_obj = {c: row[col_idx[c]] for c in key_cols}
            if val is None or total == 0.0:
                share_val = None
                share_pct = None
            else:
                ratio = val / total
                share_val = round(ratio, digits)
                share_pct = round(ratio * 100.0, 2)
            out_rows.append({
                "key": key_obj,
                "value": round(val, digits) if val is not None else None,
                "total": round(total, digits),
                "share": share_val,
                "share_pct": share_pct,
            })
        sem = dict(exe.get("semantic_columns") or {})
        return {
            "ok": True,
            "queried": False,
            "operation": "share",
            "index": idx,
            "metric": sem.get("metric_0"),
            "currency_scoped": has_ccy,
            "key_columns": key_cols,
            "semantic_columns": sem,
            "rows": out_rows,
        }

    # Binary operations: diff, growth_rate, ratio
    left_loaded, err = _load_metric_execution(executions, arguments.get("left_index"), "left_index")
    if err is not None:
        return err
    right_loaded, err = _load_metric_execution(executions, arguments.get("right_index"), "right_index")
    if err is not None:
        return err
    left_idx, left_exe, left_plan = left_loaded  # type: ignore[misc]
    right_idx, right_exe, right_plan = right_loaded  # type: ignore[misc]

    left_ccy = _currency_signature(left_exe, left_plan)
    right_ccy = _currency_signature(right_exe, right_plan)
    if left_ccy != right_ccy:
        return {
            "ok": False,
            "queried": False,
            "reason": "currency_mismatch",
            "left_currency": left_ccy,
            "right_currency": right_ccy,
            "hint": "Cannot compare executions with mismatched currency policies or currencies; re-query both with matching currency policy.",
        }

    left_cols = list(left_exe.get("columns") or [])
    right_cols = list(right_exe.get("columns") or [])
    left_keys = [c for c in left_cols if c != "metric_0"]
    right_keys = [c for c in right_cols if c != "metric_0"]
    left_sem = dict(left_exe.get("semantic_columns") or {})
    right_sem = dict(right_exe.get("semantic_columns") or {})
    if left_keys != right_keys or any(left_sem.get(c) != right_sem.get(c) for c in left_keys):
        return {
            "ok": False,
            "queried": False,
            "reason": "key_columns_mismatch",
            "left_key_columns": left_keys,
            "right_key_columns": right_keys,
            "hint": "Both executions must share identical grouping columns and semantic dimensions.",
        }

    # 若两边都带 time_bucket 且各自仅含 1 个不同的时间桶（例如单期查询误带了 time_bucket_grain=year），
    # 将该时间桶视为对比的两个时期轴而非行对齐键，按剩余非时间维度（如 currency / dim_0 或标量）对齐。
    align_keys = list(left_keys)
    left_period: Any = None
    right_period: Any = None
    if "time_bucket" in align_keys:
        lt_pos = left_cols.index("time_bucket")
        rt_pos = right_cols.index("time_bucket")
        left_buckets = {row[lt_pos] for row in (left_exe.get("rows") or [])}
        right_buckets = {row[rt_pos] for row in (right_exe.get("rows") or [])}
        if len(left_buckets) == 1 and len(right_buckets) == 1 and left_buckets != right_buckets:
            left_period = next(iter(left_buckets))
            right_period = next(iter(right_buckets))
            align_keys = [c for c in align_keys if c != "time_bucket"]

    def _index_rows(exe: dict[str, Any], cols: list[str], key_cols: list[str]) -> tuple[dict[tuple[Any, ...], float | None] | None, bool]:
        cidx = {c: i for i, c in enumerate(cols)}
        mpos = cidx["metric_0"]
        mapping: dict[tuple[Any, ...], float | None] = {}
        for row in exe.get("rows") or []:
            ktuple = tuple(row[cidx[c]] for c in key_cols)
            if ktuple in mapping:
                return None, True
            mapping[ktuple] = _to_float_or_none(row[mpos])
        return mapping, False

    left_map, left_dup = _index_rows(left_exe, left_cols, align_keys)
    right_map, right_dup = _index_rows(right_exe, right_cols, align_keys)
    if left_dup or right_dup or left_map is None or right_map is None:
        return {
            "ok": False,
            "queried": False,
            "reason": "duplicate_group_keys",
            "hint": "Duplicate grouping keys found; cannot align rows deterministically.",
        }

    ordered_keys = list(left_map.keys()) + [k for k in right_map if k not in left_map]
    if not ordered_keys and not align_keys:
        ordered_keys = [()]

    out_rows = []
    for ktuple in ordered_keys:
        lv = left_map.get(ktuple)
        rv = right_map.get(ktuple)
        item: dict[str, Any] = {
            "key": {c: v for c, v in zip(align_keys, ktuple)},
            "left_value": round(lv, digits) if lv is not None else None,
            "right_value": round(rv, digits) if rv is not None else None,
        }
        if lv is None or rv is None:
            if operation in {"diff", "growth_rate"}:
                item["diff"] = None
            if operation == "growth_rate":
                item["growth_rate"] = None
                item["growth_pct"] = None
            elif operation == "ratio":
                item["ratio"] = None
                item["ratio_pct"] = None
            item["note"] = "missing_or_null_operand"
        else:
            diff_val = round(lv - rv, digits)
            if operation == "diff":
                item["diff"] = diff_val
            elif operation == "growth_rate":
                item["diff"] = diff_val
                if rv == 0.0:
                    item["growth_rate"] = None
                    item["growth_pct"] = None
                    item["note"] = "zero_baseline"
                else:
                    gr = (lv - rv) / rv
                    item["growth_rate"] = round(gr, digits)
                    item["growth_pct"] = round(gr * 100.0, 2)
            elif operation == "ratio":
                if rv == 0.0:
                    item["ratio"] = None
                    item["ratio_pct"] = None
                    item["note"] = "zero_denominator"
                else:
                    rt = lv / rv
                    item["ratio"] = round(rt, digits)
                    item["ratio_pct"] = round(rt * 100.0, 2)
        out_rows.append(item)

    result_payload: dict[str, Any] = {
        "ok": True,
        "queried": False,
        "operation": operation,
        "left_index": left_idx,
        "right_index": right_idx,
        "left_metric": left_sem.get("metric_0"),
        "right_metric": right_sem.get("metric_0"),
        "key_columns": align_keys,
        "semantic_columns": left_sem,
        "rows": out_rows,
    }
    if left_period is not None and right_period is not None:
        result_payload["left_period"] = left_period
        result_payload["right_period"] = right_period
    return result_payload


_CODE_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]*\d+[A-Za-z0-9_-]*")
_ISO_DATETIME_RE = re.compile(r"\d{4}[-/.]\d{1,2}(?:[-/.]\d{1,2})?(?:[T ]\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?Z?)?")
_CLOCK_TIME_RE = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b")
_ZH_DATE_UNIT_RE = re.compile(r"\d+(?:\.\d+)?\s*(?:年度?|月份?|季度|日|号|点钟?|小时|分钟|秒)")
_LIST_MARKER_RE = re.compile(r"(?:^|\n)\s*\d+\s*[\.、\)）]")
_PAREN_ORDINAL_RE = re.compile(r"[\(（]\s*\d+\s*[\)）]")
_RANK_EXPR_RE = re.compile(r"(?:第|前|后|排第|排名第|top\s*)\s*\d+(?:\s*(?:名|位|个|条|项|大|强|家|笔|单|份|张))?", re.IGNORECASE)
_NUMBER_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_])(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?(\s*%|\s*万|\s*亿)?")
_TOTAL_CLAIM_RE = re.compile(r"(?:一共|总共|共计|共有|总计)\D{0,6}(\d+)")
_TRUNCATION_CAVEAT_RE = re.compile(r"(?:截断|抽样|前\s*\d|最多|仅展示|仅显示|部分|至少|不止|示例|样本|非总数|并非总数)")


def build_provenance(
    executions: list[dict[str, Any]],
    steps: list[dict[str, Any]],
    catalog: Catalog,
) -> dict[str, Any] | None:
    """从本轮已执行的认证 QueryPlan 与派生步骤确定性组装答案溯源卡片（模型不可伪造）。"""
    metrics_by_id = {
        str(m.get("id") or ""): m
        for m in catalog.ontology.get("metrics", [])
        if m.get("id")
    }
    queries: list[dict[str, Any]] = []
    for idx, entry in enumerate(executions):
        if not isinstance(entry, dict):
            continue
        exe = entry.get("execution") if isinstance(entry.get("execution"), dict) else {}
        plan = entry.get("plan") if isinstance(entry.get("plan"), dict) else None
        if not exe.get("ok"):
            continue
        if plan is None:
            if exe.get("dimension_id"):
                queries.append({
                    "execution_index": idx,
                    "query_mode": "list_dimension_values",
                    "dimension_id": str(exe["dimension_id"]),
                    "row_count": int(exe.get("count") or len(exe.get("values") or [])),
                })
            continue
        metric_entries: list[dict[str, Any]] = []
        for m in plan.get("metrics") or []:
            if not isinstance(m, dict) or not m.get("metric_id"):
                continue
            mid = str(m["metric_id"])
            meta = metrics_by_id.get(mid) or {}
            aliases = [str(a) for a in (meta.get("aliases") or []) if a]
            m_info: dict[str, Any] = {
                "metric_id": mid,
                "aggregate": str(m.get("aggregate") or meta.get("aggregation") or ""),
            }
            if aliases:
                m_info["label"] = aliases[0]
            if meta.get("description"):
                m_info["description"] = str(meta["description"])
            metric_entries.append(m_info)
        q_item: dict[str, Any] = {
            "execution_index": idx,
            "source_id": str(plan.get("source_id") or exe.get("source_id") or ""),
            "fact_table": str((plan.get("fact") or {}).get("model_id") or ""),
            "query_mode": str(plan.get("query_mode") or exe.get("query_mode") or ""),
            "row_count": int(exe.get("row_count") or 0),
            "truncated": bool(exe.get("truncated")),
        }
        if metric_entries:
            q_item["metrics"] = metric_entries
        dims = [str(d.get("dimension_id")) for d in (plan.get("dimensions") or []) if isinstance(d, dict) and d.get("dimension_id")]
        if dims:
            q_item["dimensions"] = dims
        if exe.get("applied_filters"):
            q_item["applied_filters"] = list(exe["applied_filters"])
        elif plan.get("filters"):
            q_item["applied_filters"] = [dict(f) for f in plan["filters"] if isinstance(f, dict)]
        if plan.get("having"):
            q_item["having"] = [dict(h) for h in plan["having"] if isinstance(h, dict)]
        if isinstance(plan.get("time"), dict) and plan["time"].get("start"):
            q_item["time_window"] = {
                "start": plan["time"].get("start"),
                "end_exclusive": plan["time"].get("end_exclusive"),
            }
        if isinstance(plan.get("currency_policy"), dict):
            q_item["currency_policy"] = dict(plan["currency_policy"])
        queries.append(q_item)
    derived_ops: list[dict[str, Any]] = []
    for step in steps:
        if step.get("tool") != "compare_results":
            continue
        obs = step.get("observation")
        if not isinstance(obs, dict) or not obs.get("ok"):
            continue
        op_item: dict[str, Any] = {"operation": str(obs.get("operation") or "")}
        for key in ("left_index", "right_index", "index", "left_metric", "right_metric", "metric"):
            if obs.get(key) is not None:
                op_item[key] = obs[key]
        derived_ops.append(op_item)
    if not queries and not derived_ops:
        return None
    card: dict[str, Any] = {"queries": queries}
    if derived_ops:
        card["derived_operations"] = derived_ops
    return card


def annotate_execution_insights(
    observation: dict[str, Any],
    plan_json: dict[str, Any] | None,
    concentration_threshold: float = 0.6,
) -> None:
    """对非截断分组聚合结果附加确定性高集中度事实洞察（按币种分桶，绝不跨币种相加）。"""
    if concentration_threshold <= 0.0 or not isinstance(observation, dict) or not observation.get("ok"):
        return
    if observation.get("truncated") or not isinstance(plan_json, dict) or plan_json.get("query_mode") != "aggregate":
        return
    cols = list(observation.get("columns") or [])
    rows = list(observation.get("rows") or [])
    if "metric_0" not in cols or len(rows) < 3:
        return
    m_idx = cols.index("metric_0")
    c_idx = cols.index("currency") if "currency" in cols else None
    key_indices = [i for i, c in enumerate(cols) if not c.startswith("metric_") and c != "currency"]
    if not key_indices:
        return
    scopes: dict[Any, list[tuple[list[Any], float]]] = {}
    for row in rows:
        val = _to_float_or_none(row[m_idx])
        if val is None or val < 0:
            return
        scope = row[c_idx] if c_idx is not None else None
        scopes.setdefault(scope, []).append((list(row), val))
    insights: list[dict[str, Any]] = []
    for scope, bucket in scopes.items():
        if len(bucket) < 3:
            continue
        total = sum(v for _, v in bucket)
        if total <= 0:
            continue
        top_row, top_val = max(bucket, key=lambda item: item[1])
        ratio = top_val / total
        if ratio >= concentration_threshold:
            top_group = {cols[i]: top_row[i] for i in key_indices}
            item: dict[str, Any] = {
                "kind": "high_concentration",
                "top_group": top_group,
                "top_value": round(top_val, 6),
                "total": round(total, 6),
                "share_pct": round(ratio * 100.0, 2),
            }
            if scope is not None:
                item["currency"] = scope
            insights.append(item)
    if insights:
        observation["insights"] = insights


def _collect_numbers_from_rows(rows: list[Any], out: set[float]) -> None:
    for row in rows or []:
        if isinstance(row, dict):
            for v in row.values():
                fv = _to_float_or_none(v)
                if fv is not None:
                    out.add(fv)
        elif isinstance(row, (list, tuple)):
            for cell in row:
                fv = _to_float_or_none(cell)
                if fv is not None:
                    out.add(fv)


def _extract_raw_numbers(text: str) -> set[float]:
    nums: set[float] = set()
    for m in _NUMBER_TOKEN_RE.finditer(text or ""):
        int_part = m.group(1).replace(",", "")
        frac_part = m.group(2)
        val = float(f"{int_part}.{frac_part}" if frac_part else int_part)
        nums.add(val)
    return nums


def _matches_grounded(num: float, decimals: int, unit: str, pool: set[float]) -> bool:
    tol = max(0.01, (10.0 ** (-decimals)) * 0.6)
    unit_clean = (unit or "").strip()
    candidates: list[float] = [num]
    if unit_clean == "%":
        candidates.append(num / 100.0)
    elif unit_clean == "万":
        candidates.append(num * 10000.0)
        tol = max(tol * 10000.0, 50.0)
    elif unit_clean == "亿":
        candidates.append(num * 1e8)
        tol = max(tol * 1e8, 500000.0)
    for target in pool:
        at = abs(target)
        for cand in candidates:
            if abs(cand - at) <= tol:
                return True
            if unit_clean == "%" and abs(cand - at * 100.0) <= max(0.06, (10.0 ** (-decimals)) * 0.6):
                return True
            if unit_clean == "万" and abs(num - at / 10000.0) <= max(0.01, (10.0 ** (-decimals)) * 0.6):
                return True
            if unit_clean == "亿" and abs(num - at / 1e8) <= max(0.01, (10.0 ** (-decimals)) * 0.6):
                return True
    return False


def check_answer_grounding(
    summary: str,
    executions: list[dict[str, Any]],
    steps: list[dict[str, Any]],
    question: str = "",
) -> dict[str, Any]:
    """确定性数值落地校验：拦截 final_answer 中凭空编造的数字与截断总数误报；
    排除年份/日期/时间/编号/序号排名及用户问句/过滤条件自带阈值，避免误杀正常回答。"""
    text = str(summary or "").strip()
    if not text:
        return {"ok": True}
    grounded: set[float] = set()
    context_allowed: set[float] = _extract_raw_numbers(question)
    truncated_counts: set[int] = set()
    for entry in executions:
        if not isinstance(entry, dict):
            continue
        exe = entry.get("execution") if isinstance(entry.get("execution"), dict) else {}
        plan = entry.get("plan") if isinstance(entry.get("plan"), dict) else {}
        if not exe.get("ok"):
            continue
        _collect_numbers_from_rows(exe.get("rows") or [], grounded)
        if isinstance(exe.get("detail"), dict):
            _collect_numbers_from_rows(exe["detail"].get("rows") or [], grounded)
            if not exe["detail"].get("truncated"):
                grounded.add(float(int(exe["detail"].get("row_count") or 0)))
        for part in exe.get("parts") or []:
            if isinstance(part, dict):
                _collect_numbers_from_rows(part.get("rows") or [], grounded)
        if isinstance(exe.get("values"), list):
            grounded.add(float(len(exe["values"])))
        rc = exe.get("row_count")
        if rc is not None:
            if exe.get("truncated"):
                truncated_counts.add(int(rc))
            else:
                grounded.add(float(int(rc)))
        for ins in exe.get("insights") or []:
            if isinstance(ins, dict):
                for k in ("top_value", "total", "share_pct"):
                    fv = _to_float_or_none(ins.get(k))
                    if fv is not None:
                        grounded.add(fv)
        for flt in (exe.get("applied_filters") or []) + list(plan.get("filters") or []) + list(plan.get("having") or []):
            if isinstance(flt, dict):
                fv = _to_float_or_none(flt.get("value"))
                if fv is not None:
                    context_allowed.add(fv)
        if isinstance(plan.get("limit"), int):
            context_allowed.add(float(plan["limit"]))
    for step in steps:
        if step.get("tool") == "compare_results":
            obs = step.get("observation")
            if isinstance(obs, dict) and obs.get("ok"):
                _collect_numbers_from_rows(obs.get("rows") or [], grounded)
    # 掩码排除编号、日期/时间、中文时间单位、序号与排名短语
    masked = _ISO_DATETIME_RE.sub(" ", text)
    masked = _CLOCK_TIME_RE.sub(" ", masked)
    masked = _CODE_TOKEN_RE.sub(" ", masked)
    masked = _ZH_DATE_UNIT_RE.sub(" ", masked)
    masked = _LIST_MARKER_RE.sub(" ", masked)
    masked = _PAREN_ORDINAL_RE.sub(" ", masked)
    masked = _RANK_EXPR_RE.sub(" ", masked)

    ungrounded: list[str] = []
    for m in _NUMBER_TOKEN_RE.finditer(masked):
        raw_tok = m.group(0).strip()
        int_part = m.group(1).replace(",", "")
        frac_part = m.group(2) or ""
        unit = (m.group(3) or "").strip()
        val = float(f"{int_part}.{frac_part}" if frac_part else int_part)
        # 单独 4 位年份（1900-2100）若出现在时间语境中直接放行
        if not frac_part and not unit and 1900 <= val <= 2100:
            continue
        if any(abs(val - cv) <= 1e-6 for cv in context_allowed):
            continue
        if _matches_grounded(val, len(frac_part), unit, grounded):
            continue
        if raw_tok not in ungrounded:
            ungrounded.append(raw_tok)

    truncated_claim = False
    if truncated_counts and not _TRUNCATION_CAVEAT_RE.search(text):
        for tm in _TOTAL_CLAIM_RE.finditer(text):
            claimed = int(tm.group(1))
            if claimed in truncated_counts:
                truncated_claim = True
                break

    if not ungrounded and not truncated_claim:
        return {"ok": True}
    hints: list[str] = []
    if ungrounded:
        hints.append(
            f"Numbers {ungrounded} were not found in executed rows or compare_results outputs. "
            "Rewrite final_answer using ONLY exact grounded numbers (or call compare_results for derived percentages/diffs)."
        )
    if truncated_claim:
        hints.append(
            f"Result is truncated (displayed row_count={sorted(truncated_counts)}); "
            "NEVER report truncated row_count as a true total count."
        )
    return {
        "ok": False,
        "ungrounded_numbers": ungrounded,
        "truncated_total_claim": truncated_claim,
        "hint": " ".join(hints),
    }


@dataclass
class AgentResult:
    """一轮循环的对外结果。steps 是完整工具轨迹；execution 只在真正查库后才有。"""

    question: str
    decision: str
    reason: str
    steps: list[dict[str, Any]]
    session: SessionState | None = None
    plan: dict[str, Any] | None = None
    execution: dict[str, Any] | None = None
    retries: int = 0
    answer: str | None = None
    executions: list[dict[str, Any]] = field(default_factory=list)
    provenance: dict[str, Any] | None = None

    def to_json(self) -> dict[str, Any]:
        payload = {
            "question": self.question,
            "decision": self.decision,
            "reason": self.reason,
            "steps": list(self.steps),
            "retries": self.retries,
            "plan": self.plan,
            "execution": self.execution,
            "session": self.session.to_json() if self.session else None,
            "tool_names": [step["tool"] for step in self.steps],
        }
        if self.answer is not None:
            payload["answer"] = self.answer
        if self.executions:
            payload["executions"] = list(self.executions)
        if self.provenance is not None:
            payload["provenance"] = self.provenance
        return payload
