# 纯 Python Agent 循环：把检索、编号、澄清、规划、执行封成工具，按步调用。
# 单轨模型路径：未启模型且未注入模型时明确拒答 model_required；启用后由模型选下一步工具并提交语义请求。
# JOIN 由对象图计划生成器沿认证边产生。禁止 run_sql。
from __future__ import annotations
import inspect
import json
import urllib.error
from dataclasses import dataclass, field, replace
from typing import Any
from ..catalog import Catalog, resolve_identifier_table
from ..plan.planner import (
    PlanningResult,
    QueryPlanner,
    format_expired_caveat,
)
from ..plan.queryplan import QueryPlan
from ..plan.semantic import SemanticRequest, forbidden_keys
from ..plan.slots import (
    SessionState,
    clarification_kind_key,
    merge_clarification_answer,
)
from ..retrieve.ambiguity import lexical_form, term_in_question
from ..retrieve.linking import EntityMatch
from ..retrieve.preflight import sql_mutation_guard
from ..retrieve.retrieval import Candidate

_NON_DATA_CATEGORIES = frozenset({"smalltalk", "unsupported", "unsafe", "denied"})
from .derived import compute_derived_comparison
from .discovery import (
    AgentResult,
    _agent_config,
    _all_reasons,
    build_actionable_feedback,
    build_schema_payload,
    compact_steps_for_model,
    should_reuse_discovery,
    summarize_turn_for_history,
    with_resume_context,
)
from .model import FakeModel, HttpModel, ModelOutputError, ToolChoice, model_config, open_model
from .postprocess import (
    annotate_execution_insights,
    annotate_execution_semantics,
    build_provenance,
    check_answer_grounding,
)
from .tools import ToolRegistry, build_default_tool_specs


@dataclass
class _TurnState:
    """单轮对话的瞬时执行上下文。每轮 run() 重建，不跨请求污染 DataAgent 实例。"""

    session: SessionState = field(default_factory=SessionState)
    user_input: str = ""
    compiled: QueryPlan | None = None
    compiled_many: list[tuple[str, QueryPlan]] = field(default_factory=list)
    pair_question: str = ""
    table_refs: set[str] = field(default_factory=set)
    discovered_question: str = ""
    discovered_systems: list[dict[str, Any]] | None = None
    discovered_candidates: list[Candidate] | None = None
    located_question: str = ""
    located_matches: list[EntityMatch] | None = None
    steps: list[dict[str, Any]] = field(default_factory=list)
    retries: int = 0
    unknown_value_retried: bool = False
    refusal_feedback_used: bool = False
    required_groups: list[set[str]] = field(default_factory=list)
    output_retried: bool = False
    mismatch_rejected: set[tuple[str, str]] = field(default_factory=set)
    executions: list[dict[str, Any]] = field(default_factory=list)
    last_plan: dict[str, Any] | None = None
    caveat_reason: str | None = None
    answer: str | None = None
    last_call_sig: tuple[str, str] | None = None
    consecutive_repeats: int = 0
    grounding_retried: bool = False
    empty_diagnoses: int = 0


class DataAgent:
    """无框架 harness。run() 调一串工具，看观察再决定停、澄清还是执行。"""

    def __init__(
        self,
        catalog: Catalog,
        config: dict[str, Any] | None = None,
        model: FakeModel | HttpModel | None = None,
        *,
        connector_for: Any = None,
    ):
        self.catalog = catalog
        self.config = config or {}
        self.acfg = _agent_config(self.config)
        self.mcfg = model_config(self.config)
        self.model_enabled = bool(self.mcfg["enabled"])
        self._model = model
        self._model_block_reason = None
        if self.model_enabled and model is None:
            self._model, self._model_block_reason = open_model(self.config)
        self._model_accepts_tools = self._supports_tools_arg(self._model)
        # 复用 QueryPlanner.preflight 里的检索/链接组件，避免重复实例化与重复采样。
        self.planner = QueryPlanner(catalog, self.config, connector_for=connector_for)
        self.retriever = self.planner.preflight.retriever
        self.linker = self.planner.preflight.linker
        self.registry = ToolRegistry()
        self._bind_tools()
        self._turn = _TurnState()

    @property
    def _session(self) -> SessionState:
        return self._turn.session

    @_session.setter
    def _session(self, value: SessionState) -> None:
        self._turn.session = value

    @property
    def steps(self) -> list[dict[str, Any]]:
        return self._turn.steps

    @property
    def retries(self) -> int:
        return self._turn.retries

    @retries.setter
    def retries(self, value: int) -> None:
        self._turn.retries = value

    def _bind_tools(self) -> None:
        # 注册全套只读/语义工具及其 JSON Schema（用于原生 Function Calling）；硬禁 run_sql。
        handlers = {
            "respond_non_data": self._tool_respond_non_data,
            "search_systems": self._tool_search_systems,
            "discover_schema": self._tool_discover_schema,
            "locate_value": self._tool_locate_value,
            "list_dimension_values": self._tool_list_dimension_values,
            "ask_user": self._tool_ask_user,
            "submit_semantic_query": self._tool_submit,
            "execute_plan": self._tool_execute,
            "compare_results": self._tool_compare_results,
            "final_answer": self._tool_final_answer,
        }
        for spec in build_default_tool_specs(handlers):
            self.registry.register(spec)

    def run(self, question: str, session: SessionState | None = None) -> AgentResult:
        """入口。单轨模型路径：有未回答澄清走 _run_resume，否则走 _run_model；未启模型明确拒答。"""
        active_session = session if session is not None else SessionState()
        self._turn = _TurnState(session=active_session, user_input=question)
        if active_session.closed:
            return self._finish(question, "closed", "session closed")
        if self._model_block_reason:
            return self._finish(question, "refused", self._model_block_reason)
        if not self.model_enabled and self._model is None:
            return self._finish(question, "refused", "model_required")
        if active_session.pending_clarification:
            return self._run_resume(question)
        active_session.reset_for_new_question(question)
        return self._run_model(question)

    def _run_model(self, question: str) -> AgentResult:
        """模型每步选一个已注册工具。澄清当轮结束，不能接着执行。"""
        # 零词表前置快闸：空输入或明文 SQL DDL/DML 写指令 0ms 拦截；其余意图全部交给模型工具路由。
        if not self.steps and not self._session.resolved_choices and not self._session.answers:
            guard = sql_mutation_guard(question)
            if guard is not None:
                return self._finish(question, guard[0], guard[1])
        last_refusal: tuple[str, str] | None = None
        while len(self.steps) < int(self.acfg["max_steps"]):
            choice, aborted = self._choose_step(question, last_refusal)
            if aborted is not None:
                return aborted
            if choice is None:
                continue
            prepared = self._prepare_model_step(question, choice, last_refusal)
            if isinstance(prepared, AgentResult):
                return prepared
            if prepared is None:
                continue
            arguments, retained_plan = prepared
            try:
                observed = self._step(choice.name, arguments)
            except ValueError as exc:
                return self._finish(question, "refused", str(exc))
            if observed is None:
                return self._budget(question)
            if choice.name == "respond_non_data":
                category = str(observed.get("category") or "unsupported")
                message = str(observed.get("message") or category)
                self._turn.answer = message
                return self._finish(question, category, message)
            elif choice.name == "list_dimension_values" and observed.get("ok"):
                self._turn.executions.append({"plan": None, "execution": observed})
            elif choice.name == "execute_plan":
                issues = [str(item) for item in observed.get("issues") or []]
                if "mapping_expired" in issues:
                    caveat_dec, caveat_rsn = format_expired_caveat(self.config, observed.get("expired"))
                    if caveat_dec == "answer_with_caveat" and self._model is not None and self._model.pending():
                        plan_snap = self._turn.compiled.to_json() if self._turn.compiled is not None else None
                        observed["execution_index"] = len(self._turn.executions)
                        self._turn.executions.append({"plan": plan_snap, "execution": observed})
                        if plan_snap is not None:
                            self._turn.last_plan = plan_snap
                        self._turn.caveat_reason = caveat_rsn
                        self._reset_subquery_state()
                        last_refusal = None
                        continue
                    return self._after_execute(question, observed, {"plan": observed})
                if not observed.get("ok"):
                    return self._after_execute(question, observed, {"plan": observed})
                plan_snap = self._turn.compiled.to_json() if self._turn.compiled is not None else None
                observed["execution_index"] = len(self._turn.executions)
                annotate_execution_insights(observed, plan_snap, float(self.acfg["concentration_threshold"]))
                self._annotate_empty_diagnosis(observed, plan_snap)
                self._turn.executions.append({"plan": plan_snap, "execution": observed})
                if plan_snap is not None:
                    self._turn.last_plan = plan_snap
                if self._model is not None and self._model.pending():
                    self._reset_subquery_state()
                    last_refusal = None
                    continue
                return self._after_execute(question, observed, {"plan": observed})
            elif choice.name == "final_answer":
                summary = str(observed.get("summary") or "").strip()
                if summary and self.acfg["grounding_check_enabled"]:
                    check = check_answer_grounding(
                        summary, self._turn.executions, self.steps,
                        self._session.working_question() or question,
                    )
                    if not check.get("ok"):
                        self.steps[-1]["observation"] = {
                            "accepted": False,
                            "reason": "ungrounded_answer",
                            **check,
                        }
                        if self._turn.grounding_retried or not self._model or not self._model.pending():
                            return self._finish(question, "refused", "ungrounded_answer")
                        self._turn.grounding_retried = True
                        continue
                self._turn.answer = summary or None
                if self._turn.caveat_reason:
                    return self._finish(question, "answer_with_caveat", self._turn.caveat_reason)
                return self._finish(question, "execute", "ready")
            elif choice.name == "submit_semantic_query":
                outcome = self._handle_submit_outcome(question, observed, retained_plan)
                if isinstance(outcome, AgentResult):
                    return outcome
                if outcome is not None:
                    last_refusal = outcome
        if last_refusal is not None:
            return self._finish(question, last_refusal[0], last_refusal[1])
        if self._turn.executions:
            if self._turn.caveat_reason:
                return self._finish(question, "answer_with_caveat", self._turn.caveat_reason)
            return self._finish(question, "execute", "ready")
        return self._budget(question)

    @staticmethod
    def _is_empty_execution(observed: dict[str, Any]) -> bool:
        """判断查询是否无匹配数据：0 行，或无 GROUP BY 聚合（SUM/AVG/MIN/MAX）返回的 1 行全 NULL。"""
        count = int(observed.get("row_count") or 0)
        if count == 0:
            return True
        rows = observed.get("rows") or []
        if count == 1 and len(rows) == 1 and isinstance(rows[0], (list, tuple)) and rows[0]:
            return all(cell is None for cell in rows[0])
        return False

    def _annotate_empty_diagnosis(self, observed: dict[str, Any], plan_snap: dict[str, Any] | None) -> None:
        """B3 0 行自检：有时间/过滤条件查得无匹配数据时（含 0 行或无分组聚合单行全 NULL），最多允许 1 次只读补查确认数据覆盖范围，超限即收口。"""
        if not observed.get("ok") or not self._is_empty_execution(observed) or not isinstance(plan_snap, dict):
            return
        has_constraint = bool(plan_snap.get("time") or plan_snap.get("having") or plan_snap.get("filters"))
        if not has_constraint:
            return
        budget = int(self.acfg["max_empty_diagnoses"])
        if budget <= 0:
            return
        if self._turn.empty_diagnoses < budget:
            self._turn.empty_diagnoses += 1
            filters = plan_snap.get("filters") or []
            has_row_cmp = any(
                isinstance(f, dict) and str(f.get("op") or "").casefold() in {"gt", "gte", "lt", "lte"}
                for f in filters
            )
            if plan_snap.get("time"):
                observed["empty_result_hint"] = (
                    "Query returned 0 rows under the active time constraint. "
                    "You may run AT MOST ONE follow-up read-only diagnostic query: OMIT time_phrases completely (do not repeat the empty year/range) "
                    "and optionally set time_bucket_grain='year' to see which years actually have data, "
                    "then call final_answer stating both the 0-row result and verified coverage."
                )
            elif has_row_cmp and plan_snap.get("dimensions") and not plan_snap.get("having"):
                observed["empty_result_hint"] = (
                    "Query returned 0 rows under a row-level WHERE numeric comparison (comparisons). "
                    "If the user asked to filter grouped sums/totals/counts above/below a threshold, run AT MOST ONE follow-up query "
                    "replacing comparisons with post-aggregation having (keep the same dimensions, do NOT add time_bucket_grain)."
                )
            else:
                observed["empty_result_hint"] = (
                    "Query returned 0 rows under the active filter/having constraints. "
                    "You may run AT MOST ONE follow-up check (e.g. list_dimension_values to verify enum values) without adding unrelated time_bucket_grain, "
                    "then call final_answer reporting 0 matching rows."
                )
        else:
            observed["empty_result_hint"] = (
                "Empty-result diagnostic budget exhausted (max 1 follow-up already used). "
                "Do NOT run another query; call final_answer now reporting 0 matching rows and the verified coverage."
            )

    def _reset_subquery_state(self) -> None:
        """一次 execute_plan 落袋后清空子查询暂存，让同轮下一跳独立提交新语义请求。"""
        self._turn.compiled = None
        self._turn.compiled_many = []
        self._turn.pair_question = ""
        self._session.semantic_request = None
        self._turn.refusal_feedback_used = False
        self._turn.unknown_value_retried = False

    @staticmethod
    def _supports_tools_arg(model: Any) -> bool:
        if model is None or not hasattr(model, "choose"):
            return False
        try:
            params = inspect.signature(model.choose).parameters
        except (TypeError, ValueError):
            return False
        return "tools" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())

    def _choose_step(
        self,
        question: str,
        last_refusal: tuple[str, str] | None,
    ) -> tuple[ToolChoice | None, AgentResult | None]:
        try:
            matched_opt = None
            if self._session.pending_clarification:
                matched_opt = merge_clarification_answer(
                    self._turn.user_input or question,
                    self._session.pending_clarification,
                    self.catalog.ontology,
                    self.config,
                )
            model_steps = with_resume_context(
                compact_steps_for_model(self.steps),
                self._session,
                question,
                matched_option=matched_opt,
            )
            if self._model is None:
                choice = None
            elif self._model_accepts_tools:
                choice = self._model.choose(question, model_steps, tools=self.registry.openai_tools())
            else:
                choice = self._model.choose(question, model_steps)
        except ModelOutputError:
            choice = None
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, KeyError) as exc:
            return None, self._finish(question, "refused", f"model_request_failed:{type(exc).__name__}")
        if choice is None:
            if (
                self._model is not None
                and self._model.pending()
                and not self._turn.output_retried
            ):
                self._turn.output_retried = True
                self._record_not_accepted(
                    "model_output",
                    {},
                    'model_output_rejected; reply with a single JSON object {"tool", "arguments"}',
                )
                return None, None
            if last_refusal is not None:
                return None, self._finish(question, last_refusal[0], last_refusal[1])
            if self._turn.executions:
                return None, self._finish(question, "execute", "ready")
            return None, self._finish(question, "refused", "model_output_rejected")
        return choice, None

    def _record_not_accepted(self, tool: str, arguments: dict[str, Any], reason: str) -> None:
        self.steps.append({
            "tool": tool,
            "arguments": arguments,
            "observation": {"accepted": False, "reason": reason},
        })

    def _prepare_model_step(
        self,
        question: str,
        choice: ToolChoice,
        last_refusal: tuple[str, str] | None = None,
    ) -> tuple[dict[str, Any], tuple[Any, ...] | None] | AgentResult | None:
        refused = self._reject_tool(question, choice)
        if refused is not None:
            return refused
        call_sig = (choice.name, json.dumps(choice.arguments, sort_keys=True, ensure_ascii=False))
        self._turn.consecutive_repeats = (self._turn.consecutive_repeats + 1) if call_sig == self._turn.last_call_sig else 0
        self._turn.last_call_sig = call_sig
        is_repeated_submit = (
            choice.name == "submit_semantic_query"
            and self._turn.consecutive_repeats >= 1
            and not (self._turn.unknown_value_retried and last_refusal is None)
        )
        if is_repeated_submit or (self._turn.consecutive_repeats >= 2):
            if last_refusal is not None:
                return self._finish(question, last_refusal[0], last_refusal[1])
            if self._turn.executions:
                return self._finish(question, "answer_with_caveat", self._turn.caveat_reason) if self._turn.caveat_reason else self._finish(question, "execute", "ready")
            return self._finish(question, "refused", f"repeated_tool_call:{choice.name}")
        if choice.name in {"discover_schema", "search_systems", "locate_value", "list_dimension_values"}:
            probe_args = dict(choice.arguments)
            if choice.name != "list_dimension_values" and not str(probe_args.get("question") or "").strip():
                probe_args["question"] = question
            if any(step["tool"] == choice.name and step.get("arguments") == probe_args for step in self.steps):
                self._record_not_accepted(choice.name, {}, "already called with same arguments; adjust parameters or submit_semantic_query")
                return None
        if choice.name == "ask_user":
            self._record_not_accepted("ask_user", {}, "clarification is produced by submit_semantic_query")
            return None
        arguments = dict(choice.arguments)
        if choice.name == "respond_non_data":
            if any(e.get("plan") is not None for e in self._turn.executions):
                self._record_not_accepted(
                    "respond_non_data", {},
                    "data already executed; call final_answer to report results and note any unsupported part",
                )
                return None
            category = str(arguments.get("category") or "").strip()
            message = str(arguments.get("message") or "").strip()
            if category not in _NON_DATA_CATEGORIES or not message:
                self._record_not_accepted(
                    "respond_non_data", arguments,
                    "category must be one of smalltalk/unsupported/unsafe/denied and message must be non-empty",
                )
                return None
            if category != "unsafe" and self._session.pending_clarification:
                self._record_not_accepted(
                    "respond_non_data", arguments,
                    "pending clarification is active; call submit_semantic_query(question=...) with the user's answer instead of respond_non_data.",
                )
                return None
            if category != "unsafe" and any(
                step["tool"] in {"search_systems", "discover_schema", "submit_semantic_query"} for step in self.steps
            ):
                self._record_not_accepted(
                    "respond_non_data", arguments,
                    "respond_non_data is only for pure non-data requests; for unmodeled or missing business metrics/tables, call submit_semantic_query(question=...) so the compiler returns a structured refusal or clarification.",
                )
                return None
            return {"category": category, "message": message}, None
        if choice.name not in {"execute_plan", "final_answer", "list_dimension_values", "compare_results"} and not str(arguments.get("question") or "").strip():
            arguments["question"] = question
        if choice.name == "submit_semantic_query":
            if self._turn.caveat_reason:
                self._record_not_accepted(
                    "submit_semantic_query", {},
                    "mapping_expired caveat already active; do NOT run follow-up queries. Call final_answer now to report the expired mapping.",
                )
                return None
            max_diag = int(self.acfg["max_empty_diagnoses"])
            if (
                max_diag > 0
                and self._turn.empty_diagnoses >= max_diag
                and len(self._turn.executions) >= max_diag + 1
                and all(self._is_empty_execution(e.get("execution") or {}) for e in self._turn.executions)
            ):
                self._record_not_accepted(
                    "submit_semantic_query", {},
                    "empty_diagnosis_budget_exhausted: max 1 follow-up diagnostic query already completed; call final_answer now.",
                )
                return None
            if isinstance(arguments.get("request"), dict):
                nested = dict(arguments["request"])
                nested.setdefault("question", arguments.get("question") or question)
                arguments = nested
            retained_plan = (
                self._turn.compiled,
                list(self._turn.compiled_many),
                self._turn.pair_question,
                dict(self._session.semantic_request) if self._session.semantic_request else None,
            )
            forbidden = forbidden_keys(arguments)
            if forbidden:
                return self._finish(
                    str(arguments.get("question") or question),
                    "refused", f"semantic request cannot include {sorted(forbidden)}",
                )
            try:
                prepared = self._prepare_submit(arguments)
            except ValueError as exc:
                self._record_not_accepted("submit_semantic_query", arguments, str(exc))
                return None
            if isinstance(prepared, AgentResult):
                return prepared
            return prepared, retained_plan
        if choice.name == "execute_plan":
            if self._turn.caveat_reason:
                return self._finish(question, "answer_with_caveat", self._turn.caveat_reason)
            if self._turn.compiled is None and not self._turn.compiled_many:
                if last_refusal is not None:
                    return self._finish(question, last_refusal[0], last_refusal[1])
                self._record_not_accepted("execute_plan", {}, "no compiled plan; call submit_semantic_query first")
                return None
            return {}, None
        if choice.name == "compare_results":
            if not self._turn.executions:
                self._record_not_accepted(
                    "compare_results", {},
                    "no executed certified results; run execute_plan first",
                )
                return None
            return arguments, None
        if choice.name == "final_answer":
            if last_refusal is not None:
                return self._finish(question, last_refusal[0], last_refusal[1])
            if not self._turn.executions:
                self._record_not_accepted(
                    "final_answer", {},
                    "cannot call final_answer before executing a certified plan",
                )
                return None
            summary = str(arguments.get("summary") or arguments.get("answer") or "").strip()
            return {"summary": summary}, None
        return arguments, None

    def _handle_submit_outcome(
        self,
        question: str,
        observed: dict[str, Any],
        retained_plan: tuple[Any, ...] | None,
    ) -> AgentResult | tuple[str, str] | None:
        decision = str(observed.get("decision") or "refused")
        reason = str(observed.get("reason") or decision)
        if decision == "clarify":
            if self._retry_model_clarification():
                return None
            if self._step("ask_user", {"answer": ""}) is None:
                return self._budget(question)
            return self._finish(question, "clarify", reason)
        if decision == "execute" and observed.get("executable"):
            return None
        if _all_reasons(reason, "system_mismatch"):
            self._record_mismatch(reason)
            return None
        kept_plan, kept_many, kept_pair, kept_request = retained_plan or (None, [], "", None)
        if (kept_plan is not None or kept_many) and any(
            _all_reasons(reason, item) for item in self.acfg["retain_plan_reasons"]
        ):
            self._turn.compiled = kept_plan
            self._turn.compiled_many = kept_many
            self._turn.pair_question = kept_pair
            if kept_request is not None:
                self._session.semantic_request = kept_request
            return None
        if reason == "dimension_not_reachable":
            # Keep the user's named grouping when correcting an unreachable join.
            text = lexical_form(self._turn.user_input).casefold()
            for did in (self._session.semantic_request or {}).get("dimension_ids") or []:
                dim = self.planner.dimensions_by_id.get(did, {})
                names = {lexical_form(a).casefold() for a in dim.get("aliases", []) if a}
                matched = {a for a in names if term_in_question(text, a, group_marks=())}
                if matched:
                    self._turn.required_groups.append(matched)
        if self._refusal_feedback_once(reason):
            # 被拒请求不得继续污染下一轮 overlay 重试；仅保留此前已编译成功的 kept_request。
            self._session.semantic_request = kept_request
            return (decision, reason)
        return self._finish(question, decision, reason)

    def _reject_tool(self, question: str, choice: ToolChoice) -> AgentResult | None:
        if choice.name == "run_sql" or choice.name not in self.registry.names():
            return self._finish(question, "refused", f"tool_not_allowed:{choice.name}")
        if choice.name == "execute_plan":
            if self._turn.caveat_reason:
                return self._finish(question, "answer_with_caveat", self._turn.caveat_reason)
            guard = sql_mutation_guard(self._session.original_question or question)
            if guard is not None:
                return self._finish(question, guard[0], guard[1])
            if self._session.pending_clarification:
                return self._finish(question, "clarify", "clarification required")
        return None

    def _record_mismatch(self, reason: str) -> None:
        """记下本轮被 system_mismatch 拒绝的 (指标, 系统)。paired 形态的原因串自带
        指标 id（指标:原因 逐段），单指标形态取会话请求里的 metric_id。"""
        stored = self._session.semantic_request or {}
        system_id = str(stored.get("system_id") or "").strip()
        if not system_id:
            return
        metrics = [part.rpartition(":")[0].strip() for part in str(reason or "").split(",")]
        metrics = [item for item in metrics if item]
        if not metrics:
            metrics = [str(stored.get("metric_id") or "")]
        for metric_id in metrics:
            self._turn.mismatch_rejected.add((metric_id, system_id))

    def _refusal_feedback_once(self, reason: str) -> bool:
        """可恢复拒绝喂回模型一次（有界：每轮一次，观察已在 steps 里）。
        集合来自 config.agent.refusal_feedback_reasons，逐个显式列举；
        fanout_risk 由配置校验挡在门外，越权键/角色歧义走别的分支，永不可恢复。"""
        if self._turn.refusal_feedback_used:
            return False
        if not any(_all_reasons(reason, item) for item in self.acfg["refusal_feedback_reasons"]):
            return False
        self._turn.refusal_feedback_used = True
        return True

    def _retry_model_clarification(self) -> bool:
        """unknown_value 澄清且取值是模型自己提交的：清掉取值字段，给一次改错重交。
        问句里词法抽出的取值（如华南）模型改不掉，第二次澄清即面向用户。"""
        if self._turn.unknown_value_retried:
            return False
        pending = self._session.pending_clarification or {}
        if str(pending.get("kind") or "") != "unknown_value":
            return False
        stored = self._session.semantic_request
        if not stored or not (stored.get("in_values") or stored.get("dimension_filters") or stored.get("entity_values")):
            return False
        # 这次澄清是给模型看的，不挂起；下一次重交不 overlay，直接提交干净的新 SemanticRequest。
        self._session.pending_clarification = None
        self._turn.unknown_value_retried = True
        return True

    def _prepare_submit(self, arguments: dict[str, Any]) -> dict[str, Any] | AgentResult:
        # 字段形状错误（ValueError）抛给调用方记 not-accepted 观察；系统 id 未知仍终止。
        incoming = SemanticRequest.from_json(arguments)
        if incoming.system_id and incoming.system_id not in {str(item.get("system_id")) for item in self.catalog.systems}:
            return self._finish(incoming.question, "refused", "unknown_system")
        stored = self._session.semantic_request
        # 仅在澄清恢复轮次（pending_clarification 挂起）保留上轮槽位 overlay；普通重试直接用模型新提交的完整请求，避免脏字段残留。
        if stored and self._session.pending_clarification:
            incoming = SemanticRequest.from_json(stored).overlay(incoming)
        if self._turn.required_groups:
            aliases = {lexical_form(a).casefold() for did in incoming.dimension_ids
                       for a in self.planner.dimensions_by_id.get(did, {}).get("aliases", []) if a}
            if any(not (aliases & group) for group in self._turn.required_groups):
                return self._finish(self._turn.user_input, "refused", "dimension_not_reachable")
        pair = (str(incoming.metric_id or ""), str(incoming.system_id or ""))
        if pair[1] and pair in self._turn.mismatch_rejected:
            # 同一 (指标, 系统) 已被 system_mismatch 拒过还原样重交：进 planner 前
            # 剥离冗余 system_id，各指标按语义目录声明的归属系统各自路由，
            # planner 与 validator 的校验链不变（错配仍会拒，安全语义不松）。
            incoming = replace(incoming, system_id=None)
        self._session.semantic_request = incoming.to_json()
        return {"question": incoming.question or arguments.get("question") or "", "request": incoming.to_json()}

    def _run_resume(self, answer: str) -> AgentResult:
        # 用户在回答上一轮的澄清。优先交由模型提交；若模型因参数错误/输出异常退回同一条未决澄清，
        # 且用户原话已由 merge_clarification_answer 确定性命中唯一合法选项，则确定性补齐提交与执行（敷衍回复 matched=None 绝不代选）。
        pending_before = dict(self._session.pending_clarification) if self._session.pending_clarification else None
        matched = (
            merge_clarification_answer(answer, pending_before, self.catalog.ontology, self.config)
            if pending_before
            else None
        )
        if self._model is not None and self._model.pending():
            res = self._run_model(answer)
            if (
                res.decision == "clarify"
                and matched is not None
                and pending_before is not None
                and self._session.pending_clarification == pending_before
                and not self._turn.executions
            ):
                return self._deterministic_resume(answer, pending_before, matched)
            return res
        if self._session.semantic_request:
            return self._deterministic_resume(answer, pending_before, matched)
        return self._finish(answer, "refused", "model_required")

    def _deterministic_resume(
        self,
        answer: str,
        pending: dict[str, Any] | None,
        matched: str | None,
    ) -> AgentResult:
        """用户回答已确定性匹配选项或无在线模型时的有界恢复：走标准 submit_semantic_query + execute_plan，不猜槽。"""
        asked = self._step("ask_user", {"answer": answer})
        if asked is None:
            return self._budget(answer)
        submit_args: dict[str, Any] = {"question": answer}
        if matched and pending:
            kind = clarification_kind_key(pending)
            if kind == "metric":
                submit_args["metric_id"] = matched
            elif kind == "dimension_role":
                submit_args["dimension_ids"] = [matched]
        prepared = self._prepare_submit(submit_args)
        if isinstance(prepared, AgentResult):
            return prepared
        planned = self._step("submit_semantic_query", prepared)
        if planned is None:
            return self._budget(answer)
        decision = str(planned.get("decision") or "refused")
        reason = str(planned.get("reason") or decision)
        if decision == "clarify":
            if self._step("ask_user", {"answer": ""}) is None:
                return self._budget(answer)
            return self._finish(answer, "clarify", reason)
        if decision != "execute" or not planned.get("executable"):
            return self._finish(answer, decision, reason)
        executed = self._step("execute_plan", {})
        if executed is None:
            return self._budget(answer)
        if executed.get("ok"):
            plan_snap = self._turn.compiled.to_json() if self._turn.compiled is not None else None
            executed["execution_index"] = len(self._turn.executions)
            self._turn.executions.append({"plan": plan_snap, "execution": executed})
            if plan_snap is not None:
                self._turn.last_plan = plan_snap
        return self._after_execute(answer, executed, planned)

    def _after_execute(self, question: str, executed: dict[str, Any], planned: dict[str, Any]) -> AgentResult:
        issues = [str(item) for item in executed.get("issues") or []]
        if "fanout_risk" in issues:
            return self._finish(question, "refused", "fanout_risk")
        if "mapping_expired" in issues:
            decision, reason = format_expired_caveat(self.config, executed.get("expired"))
            return self._finish(question, decision, reason)
        # 查到 0 行：按 max_retries 再用同一问句编译+执行一次，不改 JOIN。
        empty = bool(executed.get("ok")) and int(executed.get("row_count") or 0) == 0
        if empty and self.retries < int(self.acfg["max_retries"]):
            self.retries += 1
            retry_q = self._session.working_question() or question
            planned = self._step("submit_semantic_query", {"question": retry_q})
            if planned is None:
                return self._budget(question)
            executed = self._step("execute_plan", {})
            if executed is None:
                return self._budget(question)
            if "fanout_risk" in [str(item) for item in executed.get("issues") or []]:
                return self._finish(question, "refused", "fanout_risk")
        decision = "execute" if executed.get("ok") else "refused"
        reason = "ready" if executed.get("ok") else ",".join(issues) or "execution_failed"
        if executed.get("ok") and int(executed.get("row_count") or 0) == 0:
            reason = "empty_result"
        return self._finish(question, decision, reason)

    def _step(self, name: str, arguments: dict[str, Any]) -> dict[str, Any] | None:
        """走注册表调一次工具，写入 steps。达到 max_steps 则返回 None，由调用方结束本轮。"""
        if len(self.steps) >= int(self.acfg["max_steps"]):
            return None
        raw = self.registry.call(name, arguments)
        posted = self._postprocess(name, raw)
        self.steps.append({"tool": name, "arguments": arguments, "observation": posted})
        return posted

    def _postprocess(self, name: str, observation: dict[str, Any]) -> dict[str, Any]:
        # 后处理只截断大结果，不在这里发明同比/口径。row_count 仍是截断前的总数。
        posted = dict(observation)
        if name != "execute_plan":
            return posted
        rows = list(posted.get("rows") or [])
        cap = int(self.acfg["max_result_rows"])
        if len(rows) > cap:
            posted["rows"] = rows[:cap]
            posted["truncated"] = True
            posted["truncated_to"] = cap
        else:
            posted["truncated"] = bool(posted.get("truncated"))
        posted["row_count"] = int(posted.get("row_count") or len(rows))
        return posted

    def _budget(self, question: str) -> AgentResult:
        return self._finish(question, "refused", "max_steps")

    def _finish(self, question: str, decision: str, reason: str) -> AgentResult:
        if self._turn.grounding_retried and not self._turn.answer and decision in {"execute", "answer_with_caveat"}:
            decision, reason = "refused", "ungrounded_answer"
        pending = self._session.pending_clarification if self._session else None
        if decision == "refused" and pending:
            # 已经知道要向用户问什么：报 refused 是自相矛盾的标签。
            decision = "clarify"
            reason = str(pending.get("question") or reason)
        execution = None
        for step in reversed(self.steps):
            # 只收真正跑过的执行（带 ok）；not-accepted 的 execute_plan 没查库，不算。
            if step["tool"] == "execute_plan" and "ok" in step["observation"]:
                execution = step["observation"]
                break
        plan = self._turn.compiled.to_json() if self._turn.compiled is not None else self._turn.last_plan
        if decision in {"execute", "answer_with_caveat"} and self._turn.executions and self._turn.session is not None:
            hist_question = self._turn.session.working_question() or question
            entry = summarize_turn_for_history(hist_question, decision, self._turn.answer, self._turn.executions)
            if entry.get("queries"):
                self._turn.session.record_turn(entry, max_turns=int(self.acfg["max_history_turns"]))
        provenance = (
            build_provenance(self._turn.executions, self.steps, self.catalog)
            if decision in {"execute", "answer_with_caveat"} and self._turn.executions
            else None
        )
        return AgentResult(
            question, decision, reason, list(self.steps),
            self._turn.session.snapshot(), plan, execution, self.retries,
            answer=self._turn.answer,
            executions=list(self._turn.executions),
            provenance=provenance,
        )

    # --- 工具实现：每项对应 registry 里的一个名字 ---

    def _tool_respond_non_data(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """纯非问数收口（闲聊/不支持的外部任务/写操作拒绝/策略拒绝），不查询任何数据库。"""
        return {
            "category": str(arguments["category"]).strip(),
            "message": str(arguments["message"]).strip(),
        }

    def _tool_search_systems(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """按系统简介+表名+指标别名打分；全 0 分时不按字母序强推假 Top-1，而是透出全部系统简介供 Agent 自主选择。"""
        ranked = self.retriever.rank_systems(str(arguments["question"]), int(self.config["retrieval"]["top_systems"]))
        by_id = {str(item.get("system_id")): item for item in self.catalog.systems}
        if not ranked:
            all_systems = [
                {
                    "system_id": str(item.get("system_id") or ""),
                    "score": 0.0,
                    "description": str(item.get("description") or ""),
                }
                for item in self.catalog.systems
                if item.get("system_id")
            ]
            return {
                "systems": all_systems,
                "no_lexical_match": True,
                "hint": (
                    "No lexical overlap matched any system (e.g. different script/phrasing). "
                    "Read the system descriptions above and call discover_schema(system_id=..., question=...) "
                    "with the matching system_id and normalized terms."
                ),
            }
        systems = []
        for item in ranked:
            meta = by_id.get(str(item["system_id"])) or {}
            systems.append({
                "system_id": item["system_id"],
                "score": item["score"],
                "description": str(meta.get("description") or ""),
            })
        return {"systems": systems}

    def _tool_discover_schema(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """在选定系统（支持 Agent 显式指定 system_id / system_ids）或打分靠前的系统里找表。"""
        question = str(arguments["question"])
        valid_systems = {str(item.get("system_id") or "") for item in self.catalog.systems if item.get("system_id")}
        raw_sys = arguments.get("system_ids")
        if raw_sys is None and arguments.get("system_id"):
            raw_sys = [arguments.get("system_id")]
        elif isinstance(raw_sys, str):
            raw_sys = [raw_sys]
        chosen_systems = [str(s).strip() for s in (raw_sys or []) if str(s).strip()]
        if chosen_systems:
            invalid = [s for s in chosen_systems if s not in valid_systems]
            if invalid:
                return {"ok": False, "reason": "unknown_system", "invalid_systems": invalid, "valid_systems": sorted(valid_systems)}
            ranked = [{"system_id": sid, "score": 1.0} for sid in dict.fromkeys(chosen_systems)]
            allowed = set(chosen_systems)
        else:
            top_systems = int(self.config["retrieval"]["top_systems"])
            ranked = self.retriever.rank_systems(question, top_systems)
            if not ranked:
                self._turn.discovered_question = question
                self._turn.discovered_systems = []
                self._turn.discovered_candidates = []
                self._turn.table_refs = set()
                return {
                    "tables": [],
                    "metrics": [],
                    "dimensions": [],
                    "entity_sets": [],
                    "no_lexical_match": True,
                    "available_systems": [
                        {
                            "system_id": str(item.get("system_id") or ""),
                            "description": str(item.get("description") or ""),
                        }
                        for item in self.catalog.systems
                        if item.get("system_id")
                    ],
                    "hint": (
                        "No lexical overlap matched any system (all scores 0). "
                        "Inspect available_systems descriptions and call discover_schema(system_id=..., question=...) "
                        "using normalized simplified Chinese or English terms."
                    ),
                }
            allowed = {str(item["system_id"]) for item in ranked}
        tables = self.retriever.search(question, int(self.config["retrieval"]["top_tables"]), allowed)
        self._turn.discovered_question = question
        self._turn.discovered_systems = ranked
        self._turn.discovered_candidates = tables
        self._turn.table_refs = {item.ref for item in tables}
        return build_schema_payload(self.catalog, tables, self.planner.generator)

    def _tool_list_dimension_values(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """只读采样已声明维度的去重取值（有界），供 Agent 在过滤前核对真实枚举值，禁止任意物理列。"""
        dim_id = str(arguments.get("dimension_id") or "").strip()
        dim = self.planner.dimensions_by_id.get(dim_id)
        if dim is None:
            return {
                "ok": False,
                "reason": "unknown_dimension",
                "available_dimensions": sorted(self.planner.dimensions_by_id),
            }
        pcfg = self.config.get("ontology_profile") or {}
        default_limit = int(pcfg.get("max_distinct_labels") or 6)
        max_limit = int(pcfg.get("max_distinct_labels_max") or 50)
        req_limit = arguments.get("limit")
        try:
            limit = int(req_limit) if req_limit is not None else default_limit
        except (TypeError, ValueError):
            limit = default_limit
        limit = max(1, min(limit, max_limit))
        field_ref = str(dim.get("field") or "")
        found = self.planner._value_lookup(field_ref, (), limit)
        if found is None:
            return {"ok": False, "reason": "dimension_lookup_unavailable", "dimension_id": dim_id}
        _missing, sample = found
        payload: dict[str, Any] = {"ok": True, "dimension_id": dim_id, "values": list(sample), "count": len(sample)}
        if isinstance(dim.get("value_labels"), dict) and dim["value_labels"]:
            payload["value_labels"] = dict(dim["value_labels"])
        if dim.get("description"):
            payload["description"] = str(dim["description"])
        return payload

    def _tool_locate_value(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """SK-0001 这类编号：只在声明过的表/列上参数绑定精确查找。"""
        question = str(arguments["question"])
        refs = self._turn.table_refs or {table.ref for table in self.catalog.tables}
        matches = self.linker.link(question, refs)
        if not matches and self._turn.table_refs:
            bound_refs = {
                resolve_identifier_table(item)
                for item in self.catalog.ontology.get("identifier_patterns", [])
                if item.get("table") and item.get("column")
            } - {""}
            extra_refs = bound_refs - refs
            if extra_refs:
                matches = self.linker.link(question, extra_refs)
        if self._turn.discovered_question == question and self._turn.table_refs:
            self._turn.located_question = question
            self._turn.located_matches = matches
        mapping_tables = {
            str(e.get("canonical_key") or "").rpartition(".")[0]: str(e.get("mapping_table") or "")
            for e in self.catalog.ontology.get("canonical_entities", [])
            if e.get("mapping_table") and e.get("canonical_key")
        }
        detail_tables = {
            str(r.get("from") or "").rpartition(".")[0]
            for r in self.catalog.ontology.get("relationships", [])
            if str(r.get("status") or "").casefold() == "known"
            and [str(a) for a in (r.get("aliases") or []) if str(a).strip()]
        }
        items = []
        has_mapping_entity = False
        has_detail_entity = False
        for m in matches:
            entry: dict[str, Any] = {
                "value": m.value, "table": m.table, "column": m.column,
                "rows": m.rows, "entity_type": m.entity_type,
            }
            if m.table in mapping_tables:
                entry["supports_mapping_lookup"] = True
                entry["mapping_table"] = mapping_tables[m.table]
                has_mapping_entity = True
            if m.table in detail_tables:
                entry["supports_detail_lookup"] = True
                has_detail_entity = True
            items.append(entry)
        result: dict[str, Any] = {"matches": items}
        hints: list[str] = []
        if has_mapping_entity:
            hints.append(
                "Matched a canonical entity with cross-system mappings (supports_mapping_lookup=true). "
                "If the user asks for source-system IDs/codes/mappings, call submit_semantic_query with "
                "entity_values=[matched_value], include_mapping=true, and NO metric_id."
            )
        if has_detail_entity:
            hints.append(
                "Matched a parent entity with child details (supports_detail_lookup=true). "
                "If the user asks for child line items/details of this entity, call submit_semantic_query with "
                "entity_values=[matched_value], include_details=true, and NO metric_id."
            )
        if hints:
            result["hint"] = " ".join(hints)
        return result

    def _tool_ask_user(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """把澄清问题暴露给用户。queried=False：这一步绝不查库。"""
        pending = self._session.pending_clarification
        return {
            "pending": pending is not None,
            "clarification": dict(pending) if pending else None,
            "answer": str(arguments.get("answer") or ""),
            "queried": False,
        }

    def _tool_submit(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """语义请求 → 对象图计划生成器 → QueryPlan。execute=False，SQL 仍由 execute_plan 渲染。
        若 session 里还有 pending_clarification，planner 会按用户回答合并槽位。"""
        request = None
        raw_request = arguments.get("request")
        if isinstance(raw_request, dict):
            request = SemanticRequest.from_json(raw_request)
        elif self._session.semantic_request:
            request = SemanticRequest.from_json(self._session.semantic_request)
        question = str(arguments["question"])
        auth_question = self._turn.user_input or question
        if self._session.pending_clarification and self._turn.user_input:
            # 澄清恢复轮次始终把用户本轮原话交给 planner._resume，防止模型改写回原问句吞掉用户回复。
            question = self._turn.user_input
        use_discovered = should_reuse_discovery(
            question, self._turn.discovered_question, self._turn.discovered_candidates,
            request, bool(self._turn.executions), self.planner.metrics_by_id, self.planner.dimensions_by_id,
        )
        use_located = self._turn.discovered_question == question and self._turn.located_question == question
        if use_discovered and self._discovered_misses_bound_identifier(auth_question):
            use_discovered = False
            use_located = False
        result: PlanningResult = self.planner.plan(
            question,
            execute=False,
            session=self._session,
            request=request,
            user_text=self._turn.user_input,
            cached_systems=self._turn.discovered_systems if use_discovered else None,
            cached_candidates=self._turn.discovered_candidates if use_discovered else None,
            cached_matches=self._turn.located_matches if use_located else None,
        )
        self._session = result.session or self._session
        if request is not None and self._session.semantic_request is None:
            self._session.semantic_request = request.to_json()
        self._polish_guidance()
        self._turn.compiled = None
        self._turn.compiled_many = []
        self._turn.pair_question = ""
        if result.decision == "execute" and result.parts:
            self._turn.compiled_many = [
                (str(part.get("metric_id") or ""), part["plan"])
                for part in result.parts
                if part.get("plan") is not None
            ]
            self._turn.pair_question = str(arguments.get("question") or "")
        elif result.decision == "execute" and result.plan is not None:
            self._turn.compiled = result.plan
        validation = None
        if result.validation is not None:
            validation = {
                "valid": result.validation.valid,
                "issues": list(result.validation.reasons),
            }
        payload = {
            "decision": result.decision,
            "reason": result.reason,
            "executable": result.executable,
            "validation": validation,
            "plan": result.plan.to_json() if result.plan else None,
        }
        if result.decision == "clarify" and self._session.pending_clarification:
            pending = self._session.pending_clarification
            if pending.get("kind") == "unknown_value":
                payload["feedback"] = {
                    k: pending[k] for k in ("kind", "dimension", "value", "options", "suggested_dimensions", "hint")
                    if k in pending
                }
        if result.decision == "refused":
            payload["feedback"] = build_actionable_feedback(
                result.reason,
                self._session.semantic_request or (request.to_json() if request else {}),
                self.catalog,
                self.planner.generator,
                self.config,
                inspected=result.preflight,
            )
        return payload

    def _discovered_misses_bound_identifier(self, text: str) -> bool:
        """若用户原话命中目录声明的绑定 identifier_patterns 而当前 discover_schema 缓存未覆盖目标表，禁止复用缓存以免遗漏实体链接。"""
        import re

        cand_refs = {str(getattr(c, "ref", "") or "") for c in (self._turn.discovered_candidates or [])}
        for item in self.catalog.ontology.get("identifier_patterns") or []:
            bound = resolve_identifier_table(item) if item.get("table") and item.get("column") else ""
            if not bound or bound in cand_refs:
                continue
            try:
                if re.search(str(item["regex"]), text or "", re.I):
                    return True
            except (KeyError, re.error):
                continue
        return False

    def _tool_compare_results(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """受控派生分析：对已执行认证结果按 execution_index 做确定性差值、增长率、比值或占比计算。不访问数据库。"""
        digits = int((self.config.get("query_plan") or {}).get("float_round_digits", 6))
        return compute_derived_comparison(self._turn.executions, arguments, digits=digits)

    def _tool_final_answer(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """汇总已执行认证结果并结束本轮。不访问数据库。"""
        return {"summary": str(arguments.get("summary") or "").strip(), "queried": False}

    def _polish_guidance(self) -> None:
        pending = self._session.pending_clarification
        if not self.model_enabled or self._model is None or not pending:
            return
        if pending.get("metric_choices") or str(pending.get("kind") or "") != "metric":
            return
        options = [str(item) for item in pending.get("options") or []]
        try:
            text = self._model.phrase(str(pending.get("question") or ""), options)
        except (ModelOutputError, OSError):
            # 润色是锦上添花：phrase 调用失败（输出非 JSON、网关抖动）必须落回
            # planner 自己的澄清文案，不许让这次 submit 的轨迹和决策跟着崩。
            return
        if text.strip():
            pending["question"] = text.strip()
        pending["options"] = options

    def _tool_execute(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """只执行 _turn.compiled。没有计划就失败，不会自己拼 SQL。"""
        if self._turn.compiled_many:
            ran = []
            ok = True
            issues: list[str] = []
            for metric_id, plan in self._turn.compiled_many:
                raw = self.planner.executor.execute(plan)
                part_ok = bool(raw.get("ok"))
                ok = ok and part_ok
                if not part_ok:
                    issues.extend(str(item) for item in raw.get("issues") or ["execution_failed"])
                ran.append({
                    "metric_id": metric_id,
                    "ok": part_ok,
                    "columns": list(raw.get("columns") or []),
                    "rows": [list(row) for row in raw.get("rows") or []],
                    "row_count": int(raw.get("row_count") or len(raw.get("rows") or [])),
                    "sql": raw.get("sql"),
                    "issues": list(raw.get("issues") or []),
                })
            return annotate_execution_semantics({
                "ok": ok,
                "parts": ran,
                "comparison": None,
                "rows": [],
                "columns": [],
                "row_count": sum(int(item["row_count"]) for item in ran),
                "issues": issues,
            }, None)
        if self._turn.compiled is None:
            return {"ok": False, "issues": ["no_compiled_plan"], "rows": [], "row_count": 0}
        raw = self.planner.executor.execute(self._turn.compiled)
        if "row_count" not in raw:
            raw = dict(raw)
            raw["row_count"] = len(raw.get("rows") or [])
        plan_json = self._turn.compiled.to_json()
        annotated = annotate_execution_semantics(raw, plan_json)
        if (
            annotated.get("ok")
            and str(plan_json.get("query_mode") or "").casefold() == "point_lookup"
            and not annotated.get("detail")
        ):
            fact_ref = str((plan_json.get("fact") or {}).get("model_id") or "")
            mapping_tbl = next(
                (
                    str(e.get("mapping_table") or "")
                    for e in self.catalog.ontology.get("canonical_entities", [])
                    if e.get("mapping_table")
                    and str(e.get("canonical_key") or "").rpartition(".")[0] == fact_ref
                ),
                "",
            )
            if mapping_tbl:
                annotated["mapping_lookup_hint"] = (
                    f"This canonical entity has cross-system source-ID mappings in {mapping_tbl}. "
                    "If the user asked for source-system IDs/codes/mappings, call submit_semantic_query "
                    "with entity_values=[matched_id], include_mapping=true, and NO metric_id."
                )
        return annotated
