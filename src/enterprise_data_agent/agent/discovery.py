"""Stateless schema-discovery projection, agent config validation, and AgentResult DTO.

Pure leaf helper module inside agent/ with zero dependency on agent.py.
"""
from __future__ import annotations
from dataclasses import dataclass
from typing import Any
from ..catalog import Catalog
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


def build_schema_payload(catalog: Catalog, tables: list[Candidate]) -> dict[str, Any]:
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
        entry: dict[str, Any] = {
            "metric_id": str(metric["id"]),
            "aliases": [str(alias) for alias in metric.get("aliases") or [] if alias],
        }
        if isinstance(metric.get("composition"), dict):
            entry["composition"] = dict(metric["composition"])
        metrics.append(entry)
    dimensions = []
    for dim in catalog.ontology.get("dimensions", []):
        table = str(dim.get("field") or "").rpartition(".")[0]
        if table not in refs or not dim.get("id"):
            continue
        dimensions.append({
            "dimension_id": str(dim["id"]),
            "aliases": [str(alias) for alias in dim.get("aliases") or [] if alias],
        })
    entity_sets = []
    for entity in catalog.ontology.get("canonical_entities", []):
        tables_for_entity = _entity_tables(entity)
        if not entity.get("id") or not (tables_for_entity & refs):
            continue
        detail_links = []
        for rel in catalog.ontology.get("relationships", []):
            if str(rel.get("status") or "").casefold() != "known":
                continue
            if str(rel.get("cardinality") or "").casefold() != "one_to_many":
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
        if entity.get("source_keys"):
            item["source_keys"] = list(entity["source_keys"])
        if entity.get("attributes"):
            item["attributes"] = list(entity["attributes"])
        if detail_links:
            item["detail_links"] = detail_links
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
    return {
        "max_steps": max_steps,
        "max_retries": max_retries,
        "max_result_rows": max_rows,
        "data_intents": intents,
        "retain_plan_reasons": tuple(str(item) for item in retain),
        "refusal_feedback_reasons": tuple(str(item) for item in feedback),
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

    def to_json(self) -> dict[str, Any]:
        return {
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
