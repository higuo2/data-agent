"""QueryPlan data contract, issue vocabulary, filter parser, and grain helpers.

Pure stdlib leaf module with zero internal package dependencies, imported by
queryplan, sql_renderer, plan_gen, aggregate_compiler, and lookup_compiler.
"""
from __future__ import annotations
import re
from dataclasses import dataclass
from typing import Any

COMPOSITION_SIDES: dict[str, tuple[str, str]] = {
    "subtract": ("minuend", "subtrahend"),
    "divide": ("numerator", "denominator"),
}


def composition_sides(op: str) -> tuple[str, str] | None:
    return COMPOSITION_SIDES.get(str(op or "").casefold())


_PATH = r"(?:[A-Za-z_][A-Za-z0-9_]*\.)*[A-Za-z_][A-Za-z0-9_]*"
_EQ_FILTER = re.compile(rf"^({_PATH})\s*=\s*(?:'([^']*)'|(\d+))\s*$")
_IN_FILTER = re.compile(rf"^({_PATH})\s+IN\s*\((.*)\)\s*$", re.I)


def _filter_names(path: str, op: str, value: Any) -> dict[str, Any]:
    """column 是最后一段，给 role/current 用。field 保留 system.table.column。"""
    return {"column": path.rsplit(".", 1)[-1], "field": path, "op": op, "value": value}


def parse_declared_filter(raw: str) -> dict[str, Any] | None:
    text = str(raw or "").strip()
    matched = _EQ_FILTER.fullmatch(text)
    if matched:
        value: Any = matched.group(2) if matched.group(2) is not None else int(matched.group(3))
        return _filter_names(matched.group(1), "eq", value)
    matched = _IN_FILTER.fullmatch(text)
    if matched:
        values = re.findall(r"'([^']*)'", matched.group(2))
        if not values:
            return None
        return _filter_names(matched.group(1), "in", values)
    return None


# Issue vocabulary (protocol invariants from the Phase 2 contract).
ISSUE_UNKNOWN_MODEL = "unknown_model"
ISSUE_UNKNOWN_FIELD = "unknown_field"
ISSUE_METRIC_NOT_CERTIFIED = "metric_not_certified"
ISSUE_UNRESOLVED_AMBIGUITY = "unresolved_ambiguity"
ISSUE_GRAIN_MISMATCH = "grain_mismatch"
ISSUE_UNSUPPORTED_AGGREGATE = "unsupported_aggregate"
ISSUE_CROSS_SOURCE_PLAN = "cross_source_plan"
ISSUE_RELATIONSHIP_NOT_APPROVED = "relationship_not_approved"
ISSUE_FANOUT_RISK = "fanout_risk"
ISSUE_CURRENCY_POLICY_REQUIRED = "currency_policy_required"
ISSUE_TIME_POLICY_REQUIRED = "time_policy_required"
ISSUE_QUERY_BUDGET_EXCEEDED = "query_budget_exceeded"
# First-slice additions (not in the original contract outcome list): a plan
# with no metrics has nothing to execute (aggregate mode), and a point lookup
# without an exact entity pin has nothing exact to return.
ISSUE_EMPTY_METRIC_SET = "empty_metric_set"
ISSUE_UNSUPPORTED_QUERY_MODE = "unsupported_query_mode"
ISSUE_POINT_LOOKUP_REQUIRES_EXACT_FILTER = "point_lookup_requires_exact_filter"


@dataclass(frozen=True)
class PlanIssue:
    issue_type: str
    path: str
    detail: str


@dataclass(frozen=True)
class QueryPlanValidation:
    valid: bool
    issues: tuple[PlanIssue, ...]
    cross_source: bool = False
    fanout_risk: bool = False

    @property
    def reasons(self) -> list[str]:
        return [i.issue_type for i in self.issues]


@dataclass(frozen=True)
class QueryPlan:
    version: int
    source_id: str
    query_mode: str
    fact: dict[str, Any]
    joins: tuple[dict[str, Any], ...]
    metrics: tuple[dict[str, Any], ...]
    dimensions: tuple[dict[str, Any], ...]
    filters: tuple[dict[str, Any], ...]
    time: dict[str, Any] | None
    currency_policy: dict[str, Any] | None
    resolved_slots: dict[str, Any]
    ambiguity_status: str
    limit: int
    having: tuple[dict[str, Any], ...] = ()
    time_bucket: dict[str, Any] | None = None
    order_by: tuple[dict[str, Any], ...] = ()
    composition: dict[str, Any] | None = None
    entity_mapping: dict[str, Any] | None = None
    unique_key: str | None = None
    projection: tuple[str, ...] = ()
    validity: dict[str, Any] | None = None
    label: dict[str, Any] | None = None
    detail: dict[str, Any] | None = None

    @classmethod
    def from_json(cls, raw: dict[str, Any]) -> "QueryPlan":
        return cls(
            version=int(raw.get("version") or 0),
            source_id=str(raw.get("source_id") or ""),
            query_mode=str(raw.get("query_mode") or "aggregate").casefold(),
            fact=dict(raw.get("fact") or {}),
            joins=tuple(raw.get("joins") or []),
            metrics=tuple(raw.get("metrics") or []),
            dimensions=tuple(raw.get("dimensions") or []),
            filters=tuple(raw.get("filters") or []),
            time=dict(raw["time"]) if raw.get("time") else None,
            currency_policy=dict(raw["currency_policy"]) if raw.get("currency_policy") else None,
            resolved_slots=dict(raw.get("resolved_slots") or {}),
            ambiguity_status=str(raw.get("ambiguity_status") or "not_checked"),
            limit=int(raw["limit"]),
            having=tuple(raw.get("having") or []),
            time_bucket=dict(raw["time_bucket"]) if raw.get("time_bucket") else None,
            order_by=tuple(raw.get("order_by") or []),
            composition=dict(raw["composition"]) if raw.get("composition") else None,
            entity_mapping=dict(raw["entity_mapping"]) if raw.get("entity_mapping") else None,
            unique_key=str(raw["unique_key"]) if raw.get("unique_key") else None,
            projection=tuple(str(name) for name in (raw.get("projection") or []) if name),
            validity=dict(raw["validity"]) if raw.get("validity") else None,
            label=dict(raw["label"]) if raw.get("label") else None,
            detail=dict(raw["detail"]) if raw.get("detail") else None,
        )

    def to_json(self) -> dict[str, Any]:
        payload = {
            "version": self.version,
            "source_id": self.source_id,
            "query_mode": self.query_mode,
            "fact": self.fact,
            "joins": [dict(j) for j in self.joins],
            "metrics": [dict(m) for m in self.metrics],
            "dimensions": [dict(d) for d in self.dimensions],
            "filters": [dict(f) for f in self.filters],
            "time": dict(self.time) if self.time else None,
            "currency_policy": dict(self.currency_policy) if self.currency_policy else None,
            "resolved_slots": self.resolved_slots,
            "ambiguity_status": self.ambiguity_status,
            "limit": self.limit,
            "time_bucket": dict(self.time_bucket) if self.time_bucket else None,
            "order_by": [dict(item) for item in self.order_by],
            "composition": dict(self.composition) if self.composition else None,
            "entity_mapping": dict(self.entity_mapping) if self.entity_mapping else None,
            "unique_key": self.unique_key,
        }
        if self.having:
            payload["having"] = [dict(h) for h in self.having]
        if self.projection:
            payload["projection"] = list(self.projection)
        if self.validity:
            payload["validity"] = dict(self.validity)
        if self.label:
            payload["label"] = dict(self.label)
        if self.detail:
            payload["detail"] = dict(self.detail)
        return payload


def _system_of(model_id: str) -> str:
    return model_id.split(".")[0] if "." in model_id else ""


def _grain_phrases(declared: str, catalog_grain: str) -> tuple[list[str], list[str]]:
    """Split grain phrases into meaningful word sequences (stop words removed).

    `one row per contract` -> [contract]; `one row per contract item` -> [contract, item].
    """
    stop = {"one", "row", "per", "the", "a", "an", "of", "for"}

    def phrases(text: str) -> list[str]:
        norm = " ".join(str(text).casefold().split())
        if not norm:
            return []
        return [w for w in norm.replace(",", " ").split() if w and w not in stop]

    return phrases(declared), phrases(catalog_grain)


def _is_field_grain(declared) -> bool:
    """A fact grain given as grain-key fields (e.g. `contract_id` or a list of
    field names) carries keys, not a descriptive noun, so descriptive containment
    is skipped; row granularity is enforced elsewhere by the grain-key list."""
    if isinstance(declared, list):
        return True
    s = str(declared or "")
    return "_id" in s or s.endswith("_id") or "." in s


def _grain_compatible(declared, catalog_grain: str) -> bool:
    """Grain compatibility via word-boundary equivalence, never substring containment.

    `contract` must NOT match `one row per contract item` (they have different
    word sequences). Shorthand `contract` is accepted only when the catalog
    phrase reduces to exactly the same [contract] sequence. A declared
    grain-key list (field-name grain) is compatible.
    """
    if declared is None or str(declared or "") == "":
        return True  # nothing claimed
    if _is_field_grain(declared):
        return True  # key-list grain; checked against the fact grain keys, not the phrase
    a, b = _grain_phrases(str(declared), str(catalog_grain))
    if not a or not b:
        return True
    return a == b


def format_expired_caveat(config: dict[str, Any], expired: dict[str, Any] | None) -> tuple[str, str]:
    """统一格式化映射过期告诫文案；缺模板时退回 refused。"""
    template = str((config.get("planner") or {}).get("expired_mapping_caveat") or "").strip()
    if not template:
        return "refused", "mapping_expired"
    info = expired or {}
    return "answer_with_caveat", template.format(
        canonical=str(info.get("canonical") or ""),
        valid_to=str(info.get("valid_to") or ""),
    )


def build_comparison(question: str, config: dict[str, Any], parts: list[dict[str, Any]]) -> dict[str, Any] | None:
    """两份已执行结果按币种比大小。比不出单一币种时不合并成一个数。"""
    picks: list[str] = []
    text = (question or "").casefold()
    for item in (config.get("planner") or {}).get("compare_phrases") or []:
        phrase = str(item.get("phrase") or "")
        pick = str(item.get("pick") or "")
        if phrase and phrase.casefold() in text and pick in {"max", "min"}:
            picks.append(pick)
    picks = list(dict.fromkeys(picks))
    if len(picks) != 1 or len(parts) != 2 or any(not part.get("ok") for part in parts):
        return None
    pick = picks[0]
    totals: list[tuple[str, dict[str, float]]] = []
    for part in parts:
        columns = [str(name) for name in part.get("columns") or []]
        if "metric_0" not in columns:
            return None
        idx = columns.index("metric_0")
        cidx = columns.index("currency") if "currency" in columns else None
        bucket: dict[str, float] = {}
        for row in part.get("rows") or []:
            key = str(row[cidx]) if cidx is not None else ""
            try:
                amount = float(row[idx] or 0)
            except (TypeError, ValueError, IndexError):
                return None
            bucket[key] = bucket.get(key, 0.0) + amount
        totals.append((str(part.get("metric_id") or ""), bucket))
    rows = []
    for key in sorted(set(totals[0][1]) | set(totals[1][1])):
        left_id, left_map = totals[0]
        right_id, right_map = totals[1]
        left = left_map.get(key, 0.0)
        right = right_map.get(key, 0.0)
        if left == right:
            winner = None
        elif pick == "max":
            winner = left_id if left > right else right_id
        else:
            winner = left_id if left < right else right_id
        rows.append({"currency": key, "winner": winner, "values": {left_id: left, right_id: right}})
    return {"pick": pick, "by_currency": rows}
