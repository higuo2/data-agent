# 工具注册表与声明式 Tool Schema：Agent 只能按名字调用已注册的只读/语义函数，不能临时发明 run_sql。
from __future__ import annotations
from dataclasses import dataclass
from typing import Any, Callable, Mapping

# 模型写物理 SQL 的入口永远不开放。名字在这里硬拒绝，避免以后误注册。
_FORBIDDEN = frozenset({"run_sql"})


@dataclass(frozen=True)
class ToolSpec:
    """一份工具说明书。handler 只收/返回 dict，方便写进 steps 轨迹。
    parameters 为可选的 JSON Schema（用于原生 Function Calling）；expose_to_model 控制是否暴露给 LLM。"""

    name: str
    description: str
    required: tuple[str, ...]  # call() 时这些键必须出现在 arguments 里
    handler: Callable[[dict[str, Any]], dict[str, Any]]
    parameters: dict[str, Any] | None = None
    expose_to_model: bool = True


class ToolRegistry:
    """名字 → ToolSpec。DataAgent 在启动时 register 已认证工具，之后只走 call()。"""

    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> None:
        if spec.name in _FORBIDDEN:
            raise ValueError(f"tool {spec.name!r} is not allowed")
        if spec.name in self._tools:
            raise ValueError(f"tool {spec.name!r} is already registered")
        self._tools[spec.name] = spec

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._tools))

    def openai_tools(self) -> list[dict[str, Any]]:
        """导出 OpenAI 兼容的原生 Function Calling tools 清单（仅含允许模型调用的已注册工具，永不含 run_sql）。"""
        schemas: list[dict[str, Any]] = []
        for spec in self._tools.values():
            if not spec.expose_to_model or spec.name in _FORBIDDEN:
                continue
            params = spec.parameters if isinstance(spec.parameters, dict) else {
                "type": "object",
                "properties": {k: {"type": "string"} for k in spec.required},
                "required": list(spec.required),
            }
            schemas.append({
                "type": "function",
                "function": {
                    "name": spec.name,
                    "description": spec.description,
                    "parameters": params,
                },
            })
        return schemas

    def call(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        # 未注册和 run_sql 都走同一条错误，避免「未知工具」被当成可以补注册。
        if name in _FORBIDDEN or name not in self._tools:
            raise ValueError(f"unknown or forbidden tool: {name}")
        spec = self._tools[name]
        args = dict(arguments or {})
        missing = [key for key in spec.required if key not in args]
        if missing:
            raise ValueError(f"{name} missing arguments: {missing}")
        return spec.handler(args)


def build_default_tool_specs(
    handlers: Mapping[str, Callable[[dict[str, Any]], dict[str, Any]]],
) -> tuple[ToolSpec, ...]:
    """构造 DataAgent 标准只读/语义工具集（含 OpenAI Function Calling JSON Schema）；永不包含 run_sql。"""
    return (
        ToolSpec(
            "respond_non_data",
            "End the turn immediately WITHOUT querying any database ONLY for pure non-data requests: smalltalk/greeting, unsupported external tasks (e.g. weather, translation), or requests to create/modify/delete data (system is strictly read-only). NEVER use for data questions whose metric or table is missing in the catalog — call submit_semantic_query(question=...) instead.",
            ("category", "message"),
            handlers["respond_non_data"],
            parameters={
                "type": "object",
                "properties": {
                    "category": {
                        "type": "string",
                        "enum": ["smalltalk", "unsupported", "unsafe", "denied"],
                        "description": "Classification: smalltalk (greeting/thanks/identity chat), unsupported (external non-DB tasks like weather), unsafe (any request to create/update/delete/modify data), denied (explicitly restricted non-data request).",
                    },
                    "message": {
                        "type": "string",
                        "description": "Concise, polite Chinese reply or refusal explanation shown to the user.",
                    },
                },
                "required": ["category", "message"],
                "additionalProperties": False,
            },
        ),
        ToolSpec(
            "search_systems",
            "Rank business systems from UModel/catalog summaries. You may rewrite colloquial wording into standard business nouns.",
            ("question",),
            handlers["search_systems"],
            parameters={
                "type": "object",
                "properties": {
                    "question": {"type": "string", "description": "Search query describing the business domain or nouns."},
                },
                "required": ["question"],
                "additionalProperties": False,
            },
        ),
        ToolSpec(
            "discover_schema",
            "Find relevant tables, certified English metric_ids, allowed_dimensions, dimension_ids (with value_labels), and entity_sets.",
            ("question",),
            handlers["discover_schema"],
            parameters={
                "type": "object",
                "properties": {
                    "question": {"type": "string", "description": "Search query (may rewrite colloquial wording to standard business nouns)."},
                    "system_id": {"type": "string", "description": "Optional exact system_id returned by search_systems or conversation_history. Never invent a system_id."},
                    "system_ids": {"type": "array", "items": {"type": "string"}, "description": "Optional list of exact system_ids returned by search_systems."},
                },
                "required": ["question"],
                "additionalProperties": False,
            },
        ),
        ToolSpec(
            "locate_value",
            "Exact read-only identifier lookup on catalog-declared entity columns.",
            ("question",),
            handlers["locate_value"],
            parameters={
                "type": "object",
                "properties": {
                    "question": {"type": "string", "description": "Original verbatim user question containing the identifier."},
                },
                "required": ["question"],
                "additionalProperties": False,
            },
        ),
        ToolSpec(
            "list_dimension_values",
            "Inspect bounded distinct real enum values of a declared dimension before filtering; read-only.",
            ("dimension_id",),
            handlers["list_dimension_values"],
            parameters={
                "type": "object",
                "properties": {
                    "dimension_id": {"type": "string", "description": "Exact English dimension_id from discover_schema."},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50, "description": "Maximum distinct values to sample."},
                },
                "required": ["dimension_id"],
                "additionalProperties": False,
            },
        ),
        ToolSpec(
            "ask_user",
            "Internal clarification recorder; never called directly by the model.",
            ("answer",),
            handlers["ask_user"],
            expose_to_model=False,
        ),
        ToolSpec(
            "submit_semantic_query",
            "Compile a structured SemanticRequest into a certified QueryPlan (no SQL, JOINs, or physical columns). Always call discover_schema first unless inheriting exact IDs from conversation_history.",
            ("question",),
            handlers["submit_semantic_query"],
            parameters={
                "type": "object",
                "properties": {
                    "question": {"type": "string", "description": "Original verbatim user question."},
                    "metric_id": {"type": "string", "description": "Exact certified English metric_id from discover_schema ONLY for totals/counts/averages/rankings. MUST OMIT metric_id when asking for a specific record's exact fields/dates (pass entity_values), listing matching records/names/profiles (pass dimension_filters and/or top_n), distinct_values, or vague multi-metric clarification."},
                    "metric_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 2,
                        "maxItems": 4,
                        "description": "Multiple certified English metric_ids from the SAME fact table with identical certified filters for a single combined query.",
                    },
                    "dimension_ids": {"type": "array", "items": {"type": "string"}, "description": "Group by or list DISTINCT values only. For unfiltered record/profile lists, OMIT dimension_ids and metric_id and set top_n for a bounded sample of approved fields. For explicit currency grouping, including counts, use the virtual dimension 'currency'."},
                    "dimension_filters": {
                        "type": "array",
                        "description": "Structured filters on non-time dimensions. Never put time_role dimensions here (use time_phrases instead). Passing dimension_filters WITHOUT metric_id returns matching entity rows (including names/attributes listed in entity_sets.attributes).",
                        "items": {
                            "type": "object",
                            "properties": {
                                "dimension_id": {"type": "string"},
                                "op": {"type": "string", "enum": ["eq", "in", "ne"]},
                                "values": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                            },
                            "required": ["dimension_id", "op", "values"],
                            "additionalProperties": False,
                        },
                    },
                    "time_bucket_grain": {"type": "string", "enum": ["day", "month", "quarter", "year"], "description": "ONLY set when the user explicitly asks to break down/trend by day/month/quarter/year (e.g. '按月', '按年', '趋势'). OMIT for whole-period totals (e.g. '全年总额') or cross-period comparison."},
                    "time_phrases": {"type": "array", "items": {"type": "string"}, "description": "At most ONE period per call: relative phrase, quarter, year (e.g. 'YYYY'), or ISO range like 'YYYY-MM-DD/YYYY-MM-DD'. For cross-period diff/growth_rate, run TWO separate single-period calls without time_bucket_grain."},
                    "currency_codes": {"type": "array", "items": {"type": "string"}, "description": "Monetary totals auto-group by currency. To filter, pass exactly one currency code."},
                    "comparisons": {
                        "type": "array",
                        "description": "Row-level WHERE threshold on individual records ONLY (e.g. single order > 1000). NEVER use comparisons to filter grouped sums/totals/counts — use 'having' instead.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "op": {"type": "string", "enum": ["gt", "gte", "lt", "lte"]},
                                "value": {"type": "number"},
                            },
                            "required": ["op", "value"],
                            "additionalProperties": False,
                        },
                    },
                    "having": {
                        "type": "array",
                        "description": "Post-aggregation HAVING filters on certified metric_ids included in this query. ALWAYS use 'having' (NOT 'comparisons') when filtering grouped totals, sums, or counts above/below a threshold.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "metric_id": {"type": "string"},
                                "op": {"type": "string", "enum": ["gt", "gte", "lt", "lte", "eq", "ne"]},
                                "value": {"type": "number"},
                            },
                            "required": ["metric_id", "op", "value"],
                            "additionalProperties": False,
                        },
                    },
                    "top_n": {"type": "integer", "minimum": 1, "description": "Positive integer limit for Top-N ranking (with metric_id) OR listing bounded entity rows/profiles (WITHOUT metric_id)."},
                    "sort_order": {"type": "string", "enum": ["asc", "desc"], "description": "Sort direction by metric when ranking with top_n or sort_by."},
                    "sort_by": {"type": "string", "description": "Optional certified metric_id to sort by when querying multiple metrics."},
                    "entity_values": {"type": "array", "items": {"type": "string"}, "description": "Exact real entity identifier values from the question (never modifiers). Pass entity_values WITHOUT metric_id (and without time_bucket_grain) to fetch exact record fields and dates via point_lookup."},
                    "include_mapping": {"type": "boolean", "description": "Set true (with entity_values and NO metric_id) when asking for a canonical entity's cross-system source IDs / mappings (entities marked supports_mapping_lookup=true)."},
                    "include_details": {"type": "boolean", "description": "Set true (with entity_values and NO metric_id) when asking for a parent entity's child line-item details (entities marked supports_detail_lookup=true)."},
                    "system_id": {"type": "string", "description": "Optional exact top-level system_id (never a table ref like 'sys.table'); omit for cross-system queries or after system_mismatch."},
                },
                "required": ["question"],
                "additionalProperties": False,
            },
        ),
        ToolSpec(
            "execute_plan",
            "Execute the last compiled certified QueryPlan through the read-only executor. Takes no arguments.",
            (),
            handlers["execute_plan"],
            parameters={
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        ),
        ToolSpec(
            "compare_results",
            "Compute deterministic diff, growth_rate, ratio, or share over already-executed certified results referenced by execution_index. Never pass raw numbers. For diff/growth_rate/ratio across two periods, first run TWO separate single-period execute_plan calls (execution_index 0 and 1) without time_bucket_grain.",
            (),
            handlers["compare_results"],
            parameters={
                "type": "object",
                "properties": {
                    "operation": {"type": "string", "enum": ["diff", "growth_rate", "ratio", "share"], "description": "Derived operation to compute deterministically."},
                    "left_index": {"type": "integer", "minimum": 0, "description": "execution_index of current period / numerator (for diff, growth_rate, ratio)."},
                    "right_index": {"type": "integer", "minimum": 0, "description": "execution_index of baseline period / denominator (for diff, growth_rate, ratio)."},
                    "index": {"type": "integer", "minimum": 0, "description": "execution_index of grouped result (for share)."},
                },
                "required": ["operation"],
                "additionalProperties": False,
            },
        ),
        ToolSpec(
            "final_answer",
            "Return the final concise Chinese summary grounded strictly in executed certified results. Cannot be called before executing a query.",
            ("summary",),
            handlers["final_answer"],
            parameters={
                "type": "object",
                "properties": {
                    "summary": {"type": "string", "description": "Concise final answer grounded strictly in executed and compared certified results."},
                },
                "required": ["summary"],
                "additionalProperties": False,
            },
        ),
    )
