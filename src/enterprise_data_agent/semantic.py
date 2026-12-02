# 语义请求：Agent / 规划器交给计划生成器的输入。
#
# 只含认证对象、指标、维的名字，以及过滤、分组、排序、limit。
# 不能带 SQL、JOIN、物理列（field_id）。JOIN 由计划生成器沿对象图走出来。
from __future__ import annotations
from dataclasses import dataclass
from typing import Any

# 这些键一旦出现，说明调用方在选物理路径或写查询，直接拒绝。
# metrics/filters 也不收：过滤和指标由规划器按认证定义填进 QueryPlan，不由请求自带。
_FORBIDDEN = frozenset({
    "joins", "sql", "field_id", "field_ids", "query_mode", "metrics", "filters",
    "relationship_id", "model_id",
})


@dataclass(frozen=True)
class SemanticRequest:
    """认证名 + 约束。frozen：构造后不能再塞 JOIN。"""

    question: str = ""
    metric_id: str | None = None
    dimension_ids: tuple[str, ...] = ()
    time_bucket_grain: str | None = None
    # 比较对象是指标值（多少、大于），不是物理列。op/value 不含 field_id。
    comparisons: tuple[dict[str, Any], ...] = ()
    in_values: tuple[str, ...] = ()
    top_n: int | None = None
    # 已解析的实体字面量（如 SK-0001），供规划器做成等值过滤。
    entity_values: tuple[str, ...] = ()

    @classmethod
    def from_json(cls, raw: dict[str, Any]) -> "SemanticRequest":
        """外部/测试入口：先拦禁止键，再规范化列表字段。"""
        extra = _FORBIDDEN.intersection(raw)
        if extra:
            raise ValueError(f"semantic request cannot include {sorted(extra)}")
        top_n = raw.get("top_n")
        if top_n is not None:
            top_n = int(top_n)
            if top_n < 1:
                raise ValueError("top_n must be a positive integer")
        grain = raw.get("time_bucket_grain")
        metric_id = raw.get("metric_id")
        return cls(
            question=str(raw.get("question") or ""),
            metric_id=str(metric_id) if metric_id else None,
            dimension_ids=_string_tuple(raw.get("dimension_ids")),
            time_bucket_grain=str(grain) if grain else None,
            comparisons=_comparison_tuple(raw.get("comparisons")),
            in_values=_string_tuple(raw.get("in_values")),
            top_n=top_n,
            entity_values=_string_tuple(raw.get("entity_values")),
        )

    @classmethod
    def from_proposal(
        cls,
        question: str,
        slots: Any,
        inspected: dict[str, Any],
    ) -> "SemanticRequest":
        """规划器入口：从槽位和预检结果抽出认证名。多指标时 metric_id 留空（由 _build 拒绝）。"""
        metric_ids = tuple(getattr(slots, "metric_ids", ()) or ())
        metric_id = metric_ids[0] if len(metric_ids) == 1 else None
        entities = tuple(
            str(item.get("value") or "")
            for item in inspected.get("resolved_entities") or []
            if item.get("value")
        )
        return cls(
            question=question,
            metric_id=metric_id,
            dimension_ids=tuple(getattr(slots, "dimension_ids", ()) or ()),
            time_bucket_grain=getattr(slots, "time_bucket_grain", None),
            comparisons=tuple(getattr(slots, "comparisons", ()) or ()),
            in_values=tuple(getattr(slots, "in_values", ()) or ()),
            top_n=getattr(slots, "top_n", None),
            entity_values=entities,
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "question": self.question,
            "metric_id": self.metric_id,
            "dimension_ids": list(self.dimension_ids),
            "time_bucket_grain": self.time_bucket_grain,
            "comparisons": [dict(item) for item in self.comparisons],
            "in_values": list(self.in_values),
            "top_n": self.top_n,
            "entity_values": list(self.entity_values),
        }


def _string_tuple(value: Any) -> tuple[str, ...]:
    if not value:
        return ()
    if not isinstance(value, list):
        raise ValueError("semantic request list fields must be arrays of strings")
    items = [str(item).strip() for item in value]
    if any(not item for item in items):
        raise ValueError("semantic request list fields cannot contain empty strings")
    return tuple(items)


def _comparison_tuple(value: Any) -> tuple[dict[str, Any], ...]:
    # 只保留 op/value。field_id 会让模型指定物理列，这里单独再拦一次。
    if not value:
        return ()
    if not isinstance(value, list):
        raise ValueError("comparisons must be an array")
    items = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("each comparison must be an object")
        if "field_id" in item:
            raise ValueError("semantic request cannot include field_id")
        op = str(item.get("op") or "").casefold()
        if not op:
            raise ValueError("comparison requires op")
        items.append({"op": op, "value": item.get("value")})
    return tuple(items)
