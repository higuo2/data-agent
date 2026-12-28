# 语义请求：Agent / 规划器交给计划生成器的统一输入。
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


def forbidden_keys(raw: dict[str, Any]) -> frozenset:
    """请求里命中的禁止键。命中即越权（在选物理路径），不是字段格式错误。"""
    return _FORBIDDEN.intersection(raw)


@dataclass(frozen=True)
class SemanticRequest:
    """统一语义请求（取代旧 SlotProposal 与 SemanticRequest 双轨模型）。frozen：构造后不能再塞 JOIN。"""

    question: str = ""
    metric_ids: tuple[str, ...] = ()
    dimension_ids: tuple[str, ...] = ()
    time_bucket_grain: str | None = None
    # 比较对象是指标值（多少、大于），不是物理列。op/value 不含 field_id。
    comparisons: tuple[dict[str, Any], ...] = ()
    # 聚合后过滤（HAVING）：[{"metric_id": "...", "op": "gt"|"gte"|"lt"|"lte"|"eq"|"ne", "value": number}]；禁止物理列。
    having: tuple[dict[str, Any], ...] = ()
    # 结构化维度过滤：[{"dimension_id": "...", "op": "eq"|"in"|"ne", "values": [...]}]；禁止物理列。
    dimension_filters: tuple[dict[str, Any], ...] = ()
    in_values: tuple[str, ...] = ()
    top_n: int | None = None
    # 可选排序方向（"asc" | "desc"）与排序指标 ID，缺省由编译器按 metric_0 降序处理。
    sort_order: str | None = None
    sort_by: str | None = None
    # 已解析的实体字面量（如 SK-0001），供规划器做成等值过滤。
    entity_values: tuple[str, ...] = ()
    # 模型或词法提交的时间短语和币种代码。
    time_phrases: tuple[str, ...] = ()
    currency_codes: tuple[str, ...] = ()
    # 可选。只能是目录里的系统 id，并且要和指标事实表同一个系统。
    system_id: str | None = None
    # 查询规范主实体在各源系统的有效映射明细（替代模型路径依赖问句短语表）。
    include_mapping: bool = False
    # 查询主实体已认证从表明细行（master_detail，替代从问句别名猜从表）。
    include_details: bool = False
    extracted_constraints: tuple[str, ...] = ()
    unmatched_constraints: tuple[str, ...] = ()
    source: str = "model"

    @property
    def metric_id(self) -> str | None:
        return self.metric_ids[0] if len(self.metric_ids) == 1 else None

    @classmethod
    def from_json(cls, raw: dict[str, Any], *, default_source: str = "model") -> "SemanticRequest":
        """外部/测试入口：先拦禁止键，再规范化指标、列表与数值字段。"""
        extra = _FORBIDDEN.intersection(raw)
        if extra:
            raise ValueError(f"semantic request cannot include {sorted(extra)}")
        top_n = _top_n(raw.get("top_n"))
        grain = raw.get("time_bucket_grain")
        metric_ids = _metric_ids(raw.get("metric_id"), raw.get("metric_ids"))
        system_id = raw.get("system_id")
        currency = raw.get("currency_codes")
        if not currency and raw.get("currency") not in (None, ""):
            currency = raw.get("currency")
        return cls(
            question=str(raw.get("question") or ""),
            metric_ids=metric_ids,
            dimension_ids=_optional_strings(raw.get("dimension_ids")),
            time_bucket_grain=str(grain) if grain else None,
            comparisons=_comparison_tuple(raw.get("comparisons")),
            having=_having_tuple(raw.get("having")),
            dimension_filters=_dimension_filter_tuple(raw.get("dimension_filters")),
            in_values=_optional_strings(raw.get("in_values")),
            top_n=top_n,
            sort_order=_optional_sort_order(raw.get("sort_order")),
            sort_by=_optional_sort_by(raw.get("sort_by")),
            entity_values=_optional_strings(raw.get("entity_values")),
            time_phrases=_optional_strings(raw.get("time_phrases")),
            currency_codes=_optional_strings(currency),
            system_id=str(system_id) if system_id else None,
            include_mapping=_optional_bool(raw.get("include_mapping")),
            include_details=_optional_bool(raw.get("include_details"), field="include_details"),
            extracted_constraints=_optional_strings(raw.get("extracted_constraints")),
            unmatched_constraints=_optional_strings(raw.get("unmatched_constraints")),
            source=str(raw.get("source") or default_source),
        )

    def overlay(self, newer: "SemanticRequest") -> "SemanticRequest":
        """新请求里空着的字段保留旧值，不能用空值把已提交的指标或时间清掉。"""
        def pick(new: Any, old: Any) -> Any:
            if new is None or new == () or new == "":
                return old
            return new
        return SemanticRequest(
            question=newer.question or self.question,
            metric_ids=pick(newer.metric_ids, self.metric_ids),
            dimension_ids=pick(newer.dimension_ids, self.dimension_ids),
            time_bucket_grain=pick(newer.time_bucket_grain, self.time_bucket_grain),
            comparisons=pick(newer.comparisons, self.comparisons),
            having=pick(newer.having, self.having),
            dimension_filters=pick(newer.dimension_filters, self.dimension_filters),
            in_values=pick(newer.in_values, self.in_values),
            top_n=pick(newer.top_n, self.top_n),
            sort_order=pick(newer.sort_order, self.sort_order),
            sort_by=pick(newer.sort_by, self.sort_by),
            entity_values=pick(newer.entity_values, self.entity_values),
            time_phrases=pick(newer.time_phrases, self.time_phrases),
            currency_codes=pick(newer.currency_codes, self.currency_codes),
            system_id=pick(newer.system_id, self.system_id),
            include_mapping=bool(newer.include_mapping or self.include_mapping),
            include_details=bool(newer.include_details or self.include_details),
            extracted_constraints=pick(newer.extracted_constraints, self.extracted_constraints),
            unmatched_constraints=pick(newer.unmatched_constraints, self.unmatched_constraints),
            source=newer.source or self.source,
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "question": self.question,
            "metric_id": self.metric_id,
            "metric_ids": list(self.metric_ids),
            "dimension_ids": list(self.dimension_ids),
            "time_bucket_grain": self.time_bucket_grain,
            "comparisons": [dict(item) for item in self.comparisons],
            "having": [dict(item) for item in self.having],
            "dimension_filters": [
                {"dimension_id": item["dimension_id"], "op": item["op"], "values": list(item["values"])}
                for item in self.dimension_filters
            ],
            "in_values": list(self.in_values),
            "top_n": self.top_n,
            "sort_order": self.sort_order,
            "sort_by": self.sort_by,
            "entity_values": list(self.entity_values),
            "time_phrases": list(self.time_phrases),
            "currency_codes": list(self.currency_codes),
            "system_id": self.system_id,
            "include_mapping": self.include_mapping,
            "include_details": self.include_details,
            "extracted_constraints": list(self.extracted_constraints),
            "unmatched_constraints": list(self.unmatched_constraints),
            "source": self.source,
        }


def _metric_ids(single: Any, multi: Any = None) -> tuple[str, ...]:
    """`metric_id` 只允许单指标（多值数组报歧义）；`metric_ids` 保留多选供后续判歧义。"""
    if single is not None and single != "":
        if isinstance(single, (list, tuple)):
            items = [str(item).strip() for item in single if str(item).strip()]
            if len(items) > 1:
                raise ValueError("unresolved_ambiguity")
            return (items[0],) if items else ()
        text = str(single).strip()
        return (text,) if text else ()
    return _optional_strings(multi)


def _top_n(value: Any) -> int | None:
    """空字符串、0 和 "0" 表示没填。负数和其他非法值仍拒绝。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip()
        if value == "" or value == "0":
            return None
    elif value == 0:
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ValueError("top_n must be a positive integer")
    if number < 1:
        raise ValueError("top_n must be a positive integer")
    return number


def _optional_sort_order(value: Any) -> str | None:
    if value is None or value == "":
        return None
    norm = str(value).strip().casefold()
    if norm not in {"asc", "desc"}:
        raise ValueError("sort_order must be 'asc' or 'desc'")
    return norm


def _optional_sort_by(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError("sort_by must be a certified metric_id string")
    text = value.strip()
    return text or None


def _having_tuple(value: Any) -> tuple[dict[str, Any], ...]:
    """结构化 HAVING 校验：仅允许认证 metric_id + 数值比较运算符 + 数值，严禁物理列键。"""
    if not value:
        return ()
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list):
        raise ValueError("having must be an array of objects")
    items: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("having entries must be objects")
        extra = _FORBIDDEN.intersection(item)
        if extra:
            raise ValueError(f"semantic request cannot include {sorted(extra)}")
        mid = str(item.get("metric_id") or "").strip()
        if not mid:
            raise ValueError("having entry requires metric_id")
        op = str(item.get("op") or "").strip().casefold()
        if op not in {"eq", "ne", "gt", "gte", "lt", "lte"}:
            raise ValueError(f"unsupported having op {op!r}")
        raw_val = item.get("value")
        if raw_val is None or isinstance(raw_val, bool):
            raise ValueError("having entry requires numeric value")
        if isinstance(raw_val, (int, float)):
            num_val: int | float = raw_val
        else:
            try:
                num_val = float(str(raw_val).strip())
            except (TypeError, ValueError):
                raise ValueError("having entry requires numeric value")
        items.append({"metric_id": mid, "op": op, "value": num_val})
    return tuple(items)


def _optional_bool(value: Any, *, field: str = "include_mapping") -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    raise ValueError(f"{field} must be a boolean")


def _optional_strings(value: Any) -> tuple[str, ...]:
    """时间短语和币种：模型可能给数组，也可能给单个字符串。空则丢弃。"""
    if value is None or value == "":
        return ()
    if isinstance(value, str):
        value = [value]
    return _string_tuple(value)


def _string_tuple(value: Any) -> tuple[str, ...]:
    if not value:
        return ()
    if not isinstance(value, list):
        raise ValueError("semantic request list fields must be arrays of strings")
    return tuple(str(item).strip() for item in value if str(item).strip())


def _comparison_tuple(value: Any) -> tuple[dict[str, Any], ...]:
    # 只保留 op/value。field_id 会让模型指定物理列，这里单独再拦一次。
    # 字符串或缺 op 的项丢掉，不因此拒绝整张请求。问句里的「大于」由规划器词法补回。
    if not value:
        return ()
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list):
        return ()
    items = []
    for item in value:
        if not isinstance(item, dict):
            continue
        if "field_id" in item:
            raise ValueError("semantic request cannot include field_id")
        op = str(item.get("op") or "").casefold()
        if not op:
            continue
        items.append({"op": op, "value": item.get("value")})
    return tuple(items)


def _dimension_filter_tuple(value: Any) -> tuple[dict[str, Any], ...]:
    """结构化维度过滤校验：仅允许认证 dimension_id + op(eq/in/ne) + values，严禁物理列键。"""
    if not value:
        return ()
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list):
        raise ValueError("dimension_filters must be an array of objects")
    items: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("dimension_filters entries must be objects")
        extra = _FORBIDDEN.intersection(item)
        if extra:
            raise ValueError(f"semantic request cannot include {sorted(extra)}")
        did = str(item.get("dimension_id") or "").strip()
        if not did:
            raise ValueError("dimension_filters entry requires dimension_id")
        raw_vals = item.get("values")
        if raw_vals is None and item.get("value") not in (None, ""):
            raw_vals = [item.get("value")]
        vals = list(_optional_strings(raw_vals))
        if not vals:
            raise ValueError(f"dimension_filters entry for {did!r} requires non-empty values")
        op = str(item.get("op") or ("eq" if len(vals) == 1 else "in")).strip().casefold()
        if op not in {"eq", "in", "ne"}:
            raise ValueError(f"unsupported dimension_filters op {op!r}")
        if op == "eq" and len(vals) > 1:
            op = "in"
        items.append({"dimension_id": did, "op": op, "values": vals})
    return tuple(items)
