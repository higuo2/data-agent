# 规划器：槽位、澄清、选哪种计划仍在这里；JOIN 交给对象图计划生成器。
#
# 问句 → 预检/槽位 → SemanticRequest（认证名）→ _build 填 QueryPlan。
# 维不在事实表上时走 generator.joins_to，不在本文件里硬编码边。
from __future__ import annotations
import re
from dataclasses import dataclass, replace
from datetime import date
from typing import Any
from ..catalog import Catalog, Table
from ..retrieve.ambiguity import term_in_question
from ..retrieve.preflight import Preflight
from .executor import QueryExecutor
from .plan_gen import PlanGenerator
from .queryplan import QueryPlan, QueryPlanValidation, QueryPlanValidator, parse_declared_filter
from .semantic import SemanticRequest
from .slots import (
    SessionState,
    SlotProposal,
    _in_values,
    _is_candidate,
    _best_alias_hit,
    _partition_hits,
    _ranked_ids,
    _slot_config,
    _time_bucket_grain,
    matched_time_phrases,
    clarification_kind_key,
    extract_slots,
    is_abandon,
    merge_clarification_answer,
)

# 组合指标在本体里用 composition.op；左右侧字段名不同。
_COMPOSITION_SIDES = {
    "subtract": ("minuend", "subtrahend"),
    "divide": ("numerator", "denominator"),
}


def _composition_sides(op: str) -> tuple[str, str] | None:
    return _COMPOSITION_SIDES.get(str(op or "").casefold())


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
    slots: SlotProposal | None = None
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
    text = (question or "").casefold()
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


class QueryPlanner:
    """预检结果 → 一份有界 QueryPlan，或拒绝/澄清。不写 SQL。"""

    def __init__(self, catalog: Catalog, config: dict[str, Any] | None = None):
        self.catalog = catalog
        self.config = config or {}
        self.pcfg = self.config.get("planner", {})
        self.preflight = Preflight(catalog, self.config)
        self.validator = QueryPlanValidator(catalog, self.config)
        self.executor = QueryExecutor(catalog, self.config)
        self.tables = {t.ref: t for t in catalog.tables}
        self.metrics_by_id = {str(m.get("id") or ""): m for m in catalog.ontology.get("metrics", []) if m.get("id")}
        self.dimensions_by_id = {str(d.get("id") or ""): d for d in catalog.ontology.get("dimensions", []) if d.get("id")}
        # JOIN 只从这里要，不要在 _aggregate_plan 里手写边。
        self.generator = PlanGenerator(catalog, self.config)
        self._row_sample = _row_sample_config(self.config)
        self._active_request: SemanticRequest | None = None
        self._model_metric_dropped: str | None = None

    def plan(
        self,
        question: str,
        execute: bool = False,
        session: SessionState | None = None,
        slots: SlotProposal | dict[str, Any] | None = None,
        request: SemanticRequest | None = None,
    ) -> PlanningResult:
        # 有未完成澄清则先吃用户回答；否则当新问题，清掉会话选择。
        if session is None:
            session = SessionState()
        if session.closed:
            return PlanningResult(question, {}, "closed", "session closed", session=session)

        if session.pending_clarification:
            result = self._resume(question, session)
            if result is not None:
                return result
            question = session.working_question()
        else:
            session.original_question = question
            session.answers = []
            session.resolved_choices = {}
            session.partial_plan = None

        return self._plan_question(question, session, execute, slots, request)

    def _resume(self, answer: str, session: SessionState) -> PlanningResult | None:
        """澄清回答：放弃则关会话；无法匹配选项则继续问；匹配则返回 None 让 _plan_question 重跑。"""
        if is_abandon(answer, self.config):
            session.closed = True
            session.pending_clarification = None
            return PlanningResult(answer, {}, "closed", "clarification abandoned", session=session)
        chosen = merge_clarification_answer(answer, session.pending_clarification or {}, self.catalog.ontology)
        if chosen is None:
            inspected = self.preflight.inspect(session.working_question() or session.original_question)
            plan = self._unresolved_plan(session.original_question, inspected)
            validation = self.validator.validate(plan) if plan else None
            return PlanningResult(
                answer, inspected, "clarify",
                str((session.pending_clarification or {}).get("question") or "clarification required"),
                plan, validation, False, None, session,
            )
        session.resolved_choices[clarification_kind_key(session.pending_clarification or {})] = chosen
        session.answers.append(answer)
        session.pending_clarification = None
        return None

    def _plan_question(
        self,
        question: str,
        session: SessionState,
        execute: bool,
        slots: SlotProposal | dict[str, Any] | None,
        request: SemanticRequest | None = None,
    ) -> PlanningResult:
        # 路由 → 槽位/澄清 → 语义请求 → 组计划 → 校验（可选执行）。
        self._model_metric_dropped = None
        # 每次规划都按本问重设激活请求：上一问遗留的 system_id 不得参与本问的系统匹配
        #（live Q038 根因：共用 Agent 时前问 system_id 毒化本问 paired 路径，全部误判
        # system_mismatch）。paired 分支也要读本问请求，必须设在它之前。
        self._active_request = request
        inspected = self.preflight.inspect(question)
        route_intent = str((inspected.get("route") or {}).get("intent") or inspected.get("decision") or "")
        if route_intent not in {"data_query", "data_exploration"}:
            return PlanningResult(
                question, inspected, route_intent or "refused", route_intent or "refused",
                session=session,
            )
        if question_has_phrase(question, self.config, "fx_phrases"):
            text = str(self.pcfg.get("fx_question") or "").strip()
            if not text:
                return PlanningResult(question, inspected, "refused", "fx_policy_required", session=session)
            session.pending_clarification = {"kind": "fx_policy", "question": text, "options": []}
            return PlanningResult(question, inspected, "clarify", text, session=session)
        if question_has_phrase(question, self.config, "explore_phrases"):
            # 探索类问句若挂着指标口径澄清，先澄清；澄清完仍是 catalog_only，不代查表。
            clarification = inspected.get("clarification")
            if clarification and clarification_kind_key(clarification) == "metric":
                session.pending_clarification = clarification
                return PlanningResult(
                    question, inspected, "clarify",
                    str(clarification.get("question") or "clarification required"),
                    session=session,
                )
            return PlanningResult(question, inspected, "refused", "catalog_only", session=session)
        if question_has_phrase(question, self.config, "definition_phrases"):
            guided = self._metric_guidance(question, session)
            if guided is not None:
                return guided
            # 定义类问句撞上 pack 的口径歧义 case：挂澄清，别直接当无法解析拒绝。
            clarification = inspected.get("clarification")
            if clarification and clarification_kind_key(clarification) == "metric":
                session.pending_clarification = clarification
                return PlanningResult(
                    question, inspected, "clarify",
                    str(clarification.get("question") or "clarification required"),
                    session=session,
                )
            # 「是不是」也可能是在问两个来源编号是否同一规范实体，而不是在问指标口径。
            identity = self._identity_lookup_plan(question, inspected)
            if identity is not None:
                return self._emit(question, inspected, identity, session, execute)
            return PlanningResult(question, inspected, "refused", "unresolved_definition", session=session)
        paired = self._paired_metrics(question, inspected, session, execute)
        if paired is not None:
            return paired
        if request is not None and request.entity_values:
            allowed = set(request.entity_values)
            inspected = dict(inspected)
            inspected["resolved_entities"] = [
                item for item in inspected.get("resolved_entities") or []
                if str(item.get("value") or "") in allowed
            ]
        if request is not None:
            proposal = self._slots_from_request(request)
        else:
            proposal = self._proposal(question, slots)
        proposal = self._apply_session_slots(proposal, session)
        proposal = self._without_foreign_identifiers(proposal)
        clarification = inspected.get("clarification")
        if clarification and not self._clarification_satisfied(clarification, session, proposal, question):
            plan = self._unresolved_plan(question, inspected, proposal)
            session.pending_clarification = clarification
            session.partial_plan = plan.to_json() if plan else None
            validation = self.validator.validate(plan) if plan else None
            return PlanningResult(
                question, inspected, "clarify",
                str(clarification.get("question") or "clarification required"),
                plan, validation, False, None, session, proposal,
            )
        unknown = self._unknown_value_clarification(proposal)
        if unknown is not None:
            session.pending_clarification = unknown
            return PlanningResult(
                question, inspected, "clarify", str(unknown["question"]),
                session=session, slots=proposal,
            )
        # 语义请求只作证据；真正组计划仍用槽位。禁止键在 from_proposal 路径不会出现。
        request = SemanticRequest.from_proposal(question, proposal, inspected)
        if proposal.unmatched_constraints:
            return PlanningResult(
                question, inspected, "refused",
                "unmatched_constraint:" + ",".join(proposal.unmatched_constraints),
                session=session, slots=proposal, request=request,
            )
        built, reason = self._build(question, inspected, proposal, session)
        if built is None and reason == "insufficient_evidence":
            valued = self._dimension_value_clarification(proposal, inspected)
            if valued is not None:
                session.pending_clarification = valued
                return PlanningResult(
                    question, inspected, "clarify", str(valued["question"]),
                    session=session, slots=proposal,
                )
            guided = self._metric_guidance(question, session)
            if guided is not None:
                return guided
        if built is None:
            return PlanningResult(
                question, inspected, "refused", reason,
                session=session, slots=proposal, request=request,
            )
        return self._emit(question, inspected, built, session, execute, proposal, request)

    def _emit(
        self,
        question: str,
        inspected: dict[str, Any],
        built: QueryPlan,
        session: SessionState,
        execute: bool,
        slots: SlotProposal | None = None,
        request: SemanticRequest | None = None,
    ) -> PlanningResult:
        validation = self.validator.validate(built)
        execution = None
        if validation.valid and execute:
            execution = self.executor.execute(built)
        if execution and "mapping_expired" in (execution.get("issues") or []):
            noted = dict(inspected)
            noted["expired_mapping"] = execution.get("expired")
            template = str(self.pcfg.get("expired_mapping_caveat") or "").strip()
            if not template:
                return PlanningResult(
                    question, noted, "refused", "mapping_expired",
                    built, validation, False, None, session, slots, request,
                )
            # 映射过期不是没数据：历史归属和过期日就在映射表里，带告诫答出，不做现属判断。
            expired = execution.get("expired") or {}
            reason = template.format(
                canonical=str(expired.get("canonical") or ""),
                valid_to=str(expired.get("valid_to") or ""),
            )
            return PlanningResult(
                question, noted, "answer_with_caveat", reason,
                built, validation, False, execution, session, slots, request,
            )
        return PlanningResult(
            question, inspected,
            "execute" if validation.valid else "refused",
            "ready" if validation.valid else ",".join(validation.reasons),
            built, validation, validation.valid, execution, session, slots, request,
        )

    # -- plan construction -------------------------------------------------

    def _proposal(self, question: str, slots: SlotProposal | dict[str, Any] | None) -> SlotProposal:
        """外部槽位优先；时间/比较/IN/top_n 空则回退词法抽取。"""
        lexical = extract_slots(question, self.catalog.ontology, self.config)
        if slots is None:
            return lexical
        proposal = slots if isinstance(slots, SlotProposal) else SlotProposal.from_json(slots)
        unmatched = tuple(dict.fromkeys([*lexical.unmatched_constraints, *proposal.unmatched_constraints]))
        extracted = tuple(dict.fromkeys([*lexical.extracted_constraints, *proposal.extracted_constraints]))
        return SlotProposal(
            metric_ids=proposal.metric_ids,
            dimension_ids=proposal.dimension_ids,
            time_phrases=proposal.time_phrases or lexical.time_phrases,
            currency_codes=proposal.currency_codes or lexical.currency_codes,
            extracted_constraints=extracted,
            unmatched_constraints=unmatched,
            source=proposal.source,
            time_bucket_grain=proposal.time_bucket_grain or lexical.time_bucket_grain,
            comparisons=proposal.comparisons or lexical.comparisons,
            in_values=proposal.in_values or lexical.in_values,
            top_n=proposal.top_n if proposal.top_n is not None else lexical.top_n,
        )

    def _apply_session_slots(self, slots: SlotProposal, session: SessionState) -> SlotProposal:
        """把澄清选定的指标/维角色写回槽位。"""
        metric_ids = list(slots.metric_ids)
        dimension_ids = list(slots.dimension_ids)
        chosen_metric = session.resolved_choices.get("metric")
        if chosen_metric:
            metric_ids = [chosen_metric]
        chosen_dim = session.resolved_choices.get("dimension_role")
        if chosen_dim and chosen_dim not in dimension_ids:
            dimension_ids.append(chosen_dim)
        return SlotProposal(
            metric_ids=tuple(metric_ids),
            dimension_ids=tuple(dimension_ids),
            time_phrases=slots.time_phrases,
            currency_codes=slots.currency_codes,
            extracted_constraints=slots.extracted_constraints,
            unmatched_constraints=slots.unmatched_constraints,
            source=slots.source,
            time_bucket_grain=slots.time_bucket_grain,
            comparisons=slots.comparisons,
            in_values=slots.in_values,
            top_n=slots.top_n,
        )

    def _clarification_satisfied(
        self,
        clarification: dict[str, Any],
        session: SessionState,
        slots: SlotProposal,
        question: str = "",
    ) -> bool:
        # 会话已选定，或当前槽位已经唯一命中澄清选项。
        kind = clarification_kind_key(clarification)
        options = {str(item) for item in clarification.get("options") or []}
        if kind == "dimension_role":
            # 只认用户回答。模型自己填一个维度不算已经澄清。
            chosen = session.resolved_choices.get(kind)
            return bool(chosen and chosen in options)
        if kind == "metric":
            chosen = session.resolved_choices.get(kind)
            if chosen and chosen in options:
                return True
            if len(slots.metric_ids) != 1 or str(slots.metric_ids[0]) not in options:
                return False
            # ngram 撞名不算证据：口径澄清只认问句里精确出现的别名。
            # 歧义词本身（如「合同金额」）不算用户已经选定某一个候选指标。
            metric = self.metrics_by_id.get(str(slots.metric_ids[0])) or {}
            if not self._metric_alias_in_question(question, metric):
                return False
            return self._disambiguating_term_present(question, clarification, str(slots.metric_ids[0]))
        if kind == "dimension_value":
            chosen = session.resolved_choices.get(kind)
            return bool(chosen and chosen in options)
        return False

    def _disambiguating_term_present(
        self,
        question: str,
        clarification: dict[str, Any],
        metric_id: str,
    ) -> bool:
        """口径 case 要求问句里出现消歧词，模型点名某一个候选也不算选定。"""
        term = str(clarification.get("term") or "").strip().casefold()
        if not term:
            return True
        for case in self.catalog.ontology.get("ambiguity_cases") or []:
            pieces = [str(case.get("term") or "").strip().casefold()]
            pieces.extend(str(item).strip().casefold() for item in (case.get("terms") or []))
            pieces.extend(
                part.strip().casefold()
                for part in str(case.get("term") or "").split("/")
                if part.strip()
            )
            if term not in pieces:
                continue
            options = {str(item) for item in case.get("candidate_metrics") or []}
            if metric_id not in options:
                continue
            explicit = [str(item) for item in case.get("disambiguating_terms") or [] if str(item).strip()]
            if not explicit:
                return True
            return any(term_in_question(question, item) for item in explicit)
        return True

    def _build(
        self,
        question: str,
        inspected: dict[str, Any],
        slots: SlotProposal,
        session: SessionState | None = None,
    ) -> tuple[QueryPlan | None, str]:
        # 一个认证指标：组合则 _composite_plan，否则 _aggregate_plan。
        # 无指标：点查（已解析实体）。多指标：歧义，拒绝。
        if question_has_phrase(question, self.config, "list_phrases"):
            return self._row_sample_plan(question, inspected, slots)
        metric = None
        from_slots = False
        if len(slots.metric_ids) == 1:
            from_slots = True
            metric = self.metrics_by_id.get(slots.metric_ids[0])
            if metric is None:
                return None, "metric_not_certified"
        elif len(slots.metric_ids) > 1:
            return None, "unresolved_ambiguity"
        if metric is None:
            metric = self._metric_from_candidates(inspected, slots)
        if metric is not None and str(metric.get("status") or "").casefold() == "candidate":
            return None, "metric_not_certified"
        count_substituted = False
        if question_has_phrase(question, self.config, "count_phrases"):
            agg = str((metric or {}).get("aggregation") or "").casefold()
            if agg not in {"count", "count_distinct"}:
                metric = self._count_substitute(question, metric)
                if metric is None:
                    return None, "count_metric_required"
                count_substituted = True
        if (
            from_slots
            and slots.source == "lexical"
            and metric is not None
            and not count_substituted
            and not self._metric_alias_in_question(question, metric)
            and any(int(e.get("rows") or 0) >= 1 for e in inspected.get("resolved_entities") or [])
        ):
            # 点到具体单号的问句只有 ngram 模糊证据：pack 没认证这个口径，不能拿相近指标汇总冒充。
            # 计数顶替本身已是证据（计数问法 + 同模型同粒度 + 认证计数指标），不在此列。
            return None, "insufficient_evidence"
        if metric is not None:
            mismatch = self._system_mismatch(str(metric.get("model") or ""))
            if mismatch:
                return None, mismatch
            if metric.get("composition"):
                return self._composite_plan(question, inspected, metric, slots)
            return self._aggregate_plan(question, inspected, metric, slots)
        if self._wants_row_sample(question, slots):
            return self._row_sample_plan(question, inspected, slots)
        if self._model_metric_dropped:
            # 模型提交的指标对不上问句，词法也对不上：不许退化成点查，拿整行冒充答案。
            return None, "insufficient_evidence"
        chosen_value = str(session.resolved_choices.get("dimension_value") or "") if session else ""
        if chosen_value:
            valued = self._dimension_value_plan(question, chosen_value, slots)
            if valued is not None:
                # 取值澄清是一次性的：用完即清，别带进同会话的下一个问题。
                session.resolved_choices.pop("dimension_value", None)
                return valued, "ready"
        return self._point_lookup_plan(question, inspected)

    def _metric_alias_in_question(self, question: str, metric: dict[str, Any]) -> bool:
        aliases = [str(alias) for alias in metric.get("aliases") or [] if alias]
        return _best_alias_hit((question or "").casefold(), aliases, _slot_config(self.config)) is not None

    def _count_substitute(self, question: str, metric: dict[str, Any] | None) -> dict[str, Any] | None:
        """计数问句撞上非计数指标：同模型、同粒度、已认证的计数指标才可顶替。
        内嵌过滤的计数（如签约数）需要别名级证据；不过滤的计数不需要。"""
        if metric is None:
            return None
        model = str(metric.get("model") or "")
        grain = str(metric.get("grain") or "")
        if not model:
            return None
        substitutes = []
        for item in self.catalog.ontology.get("metrics", []):
            if _is_candidate(item):
                continue
            if str(item.get("model") or "") != model or str(item.get("grain") or "") != grain:
                continue
            if str(item.get("aggregation") or "").casefold() not in {"count", "count_distinct"}:
                continue
            substitutes.append(item)
        evidenced = [item for item in substitutes if self._metric_alias_in_question(question, item)]
        if len(evidenced) == 1:
            return evidenced[0]
        unfiltered = [item for item in substitutes if not item.get("filters")]
        if len(unfiltered) == 1:
            return unfiltered[0]
        return None

    def _slots_from_request(self, request: SemanticRequest) -> SlotProposal:
        """模型提交的字段直接成为槽位，不再用词法补指标或时间。币种和时间短语一并带上。
        比较条件为空时，用问句里已经配置的「大于」等短语补上。
        配置的不支持约束信号（如未建模状态）是安全闸，模型路径同样生效。"""
        lexical = extract_slots(request.question, self.catalog.ontology, self.config)
        comparisons = request.comparisons
        if not comparisons:
            comparisons = lexical.comparisons
        grain, conflict = _time_bucket_grain((request.question or "").casefold(), self.config)
        metric_ids, dropped = self._model_metric_ids(request.question, request.metric_id)
        self._model_metric_dropped = dropped
        return SlotProposal(
            metric_ids=metric_ids,
            dimension_ids=self._grounded_dimension_ids(request.question, request.dimension_ids),
            time_phrases=request.time_phrases,
            currency_codes=request.currency_codes,
            extracted_constraints=lexical.extracted_constraints,
            unmatched_constraints=lexical.unmatched_constraints,
            time_bucket_grain=None if conflict else grain,
            comparisons=comparisons,
            in_values=self._merged_model_in_values(request, metric_ids),
            top_n=request.top_n,
            source="model",
        )

    def _merged_model_in_values(self, request: SemanticRequest, metric_ids: tuple[str, ...]) -> tuple[str, ...]:
        """模型给的值之外，并上词法从问句抽出的值；模型漏掉的（如并列比较里的一项）不能静默丢。"""
        kept = self._model_in_values(request.question, request.in_values)
        lexical = _in_values(
            request.question or "", self.catalog.ontology, self.config,
            metric_ids, request.dimension_ids,
        )
        return tuple(dict.fromkeys([*kept, *lexical]))

    def _grounded_dimension_ids(self, question: str, dimension_ids: tuple[str, ...]) -> tuple[str, ...]:
        """模型填的维，别名必须出现在问句里。目录里没有的 id 留下来，交给 _build 报 unknown_field。"""
        text = (question or "").casefold()
        cfg = _slot_config(self.config)
        kept: list[str] = []
        for ident in dimension_ids:
            dim = self.dimensions_by_id.get(ident)
            if dim is None:
                kept.append(ident)
                continue
            aliases = [str(alias) for alias in dim.get("aliases") or [] if alias]
            if aliases and _best_alias_hit(text, aliases, cfg) is None:
                continue
            kept.append(ident)
        return tuple(kept)

    def _model_metric_ids(self, question: str, metric_id: str | None) -> tuple[tuple[str, ...], str | None]:
        """模型给的指标，别名必须出现在问句里。否则改用问句唯一对上的认证指标。对不上就不执行。
        返回 (指标 ids, 被丢下且问句也对不上的提交指标)；后者在 _build 里挡住点查冒充。"""
        cfg = _slot_config(self.config)
        text = (question or "").casefold()
        if metric_id:
            metric = self.metrics_by_id.get(metric_id)
            # 目录里没有的 id 原样留下，交给 _build 报 metric_not_certified，不能改写成问句里的别的指标。
            if metric is None or _is_candidate(metric):
                return (metric_id,), None
            aliases = [str(alias) for alias in metric.get("aliases") or [] if alias]
            if _best_alias_hit(text, aliases, cfg):
                return (metric_id,), None
            # 计数问句 + 计数指标：问法（多少份/几个）本身就是口径证据，
            # 别名没撞上问句不丢下——词法侧的 count_substituted 豁免在模型侧的对应。
            if (
                str(metric.get("aggregation") or "").casefold() in {"count", "count_distinct"}
                and question_has_phrase(question, self.config, "count_phrases")
            ):
                return (metric_id,), None
        usable = [item for item in self.catalog.ontology.get("metrics", []) if not _is_candidate(item)]
        ranked = _ranked_ids(text, usable, cfg)
        dropped = str(metric_id) if metric_id and not ranked else None
        return ranked, dropped

    def _model_in_values(self, question: str, values: tuple[str, ...]) -> tuple[str, ...]:
        """问句里没有的过滤值丢掉。模型常把「香港」写成 Hong Kong，或给编号加前缀。
        全部丢掉时，用问句里已经写明的歧义取值，例如「香港」。"""
        folded = (question or "").casefold()
        kept = []
        for value in values:
            text = str(value).strip()
            if len(text) >= 2 and text.casefold() in folded:
                kept.append(text)
        if kept:
            return tuple(dict.fromkeys(kept))
        found = []
        for case in self.catalog.ontology.get("ambiguity_cases") or []:
            text = str(case.get("value") or "").strip()
            if text and text.casefold() in folded:
                found.append(text)
        for values in self.preflight.ambiguity.samples.values():
            for value in values:
                text = str(value).strip()
                if len(text) >= 2 and text.casefold() in folded:
                    found.append(text)
        return tuple(dict.fromkeys(found))

    def _system_mismatch(self, fact_ref: str) -> str | None:
        request = self._active_request
        if request is None or not request.system_id or not fact_ref:
            return None
        system = fact_ref.split(".", 1)[0]
        if request.system_id != system:
            return "system_mismatch"
        return None

    def _wants_row_sample(self, question: str, slots: SlotProposal) -> bool:
        if slots.metric_ids or slots.comparisons:
            return False
        text = (question or "").casefold()
        return any(phrase.casefold() in text for phrase in self._row_sample["phrases"] if phrase)

    def _row_sample_plan(
        self,
        question: str,
        inspected: dict[str, Any],
        slots: SlotProposal | None = None,
    ) -> tuple[QueryPlan | None, str]:
        tables = inspected.get("candidate_tables") or []
        metric = None
        if slots and len(slots.metric_ids) == 1:
            found = self.metrics_by_id.get(slots.metric_ids[0])
            if found and not _is_candidate(found):
                metric = found
        if metric is None and slots is not None and slots.comparisons:
            metric = self._sum_metric_on_candidates(inspected)
        fact_ref = str(metric.get("model") or "") if metric else ""
        if not fact_ref:
            fact_ref = self._single_sample_table(question, tables)
        if not fact_ref:
            return None, "insufficient_evidence"
        fact = self.tables.get(fact_ref)
        if fact is None:
            return None, "insufficient_evidence"
        mismatch = self._system_mismatch(fact_ref)
        if mismatch:
            return None, mismatch
        order_by: list[dict[str, Any]] = []
        text = (question or "").casefold()
        if any(phrase.casefold() in text for phrase in self._row_sample["recent"] if phrase):
            fields = self._time_role_fields(fact_ref)
            if len(fields) == 1:
                order_by.append({"target": fields[0].rsplit(".", 1)[-1], "descending": True})
        currency, _filter = self._currency(question, fact)
        if currency is None and any(c.name.casefold() == "currency" for c in fact.columns):
            currency = {"mode": "none"}
        filters: list[dict[str, Any]] = []
        if metric and str(metric.get("model") or "") == fact_ref and slots is not None:
            declared, filter_reason = self._metric_filters(metric, fact)
            if filter_reason:
                return None, filter_reason
            filters.extend(declared)
            measure = str(metric.get("measure") or "")
            for item in slots.comparisons:
                filters.append({
                    "field_id": f"{fact.ref}.{measure}",
                    "op": item["op"],
                    "value": item["value"],
                })
        plan = QueryPlan.from_json({
            "version": int(self.config.get("query_plan", {}).get("schema_version", 1)),
            "source_id": fact.system_id,
            "query_mode": "row_sample",
            "fact": {"model_id": fact.ref, "grain": fact.grain},
            "joins": [],
            "metrics": [],
            "dimensions": [],
            "filters": filters,
            "time": None,
            "currency_policy": currency,
            "resolved_slots": {},
            "ambiguity_status": "not_applicable",
            "limit": self._row_sample["limit"],
            "order_by": order_by,
        })
        return plan, "ready"

    def _single_sample_table(self, question: str, tables: list[dict[str, Any]]) -> str:
        """候选表恰好一张，或问句点名了其中恰好一张。多张又点不准就空。"""
        refs = [str(item.get("table") or "") for item in tables if item.get("table")]
        if len(refs) == 1:
            return refs[0]
        text = (question or "").casefold()
        named = []
        for ref in refs:
            table = self.tables.get(ref)
            labels = [ref.casefold()]
            if table is not None:
                labels.append(table.name.casefold())
            if any(label and label in text for label in labels):
                named.append(ref)
        unique = list(dict.fromkeys(named))
        return unique[0] if len(unique) == 1 else ""

    def _time_role_fields(self, fact_ref: str) -> list[str]:
        fields: list[str] = []
        for dim in self.catalog.ontology.get("dimensions", []):
            if not dim.get("time_role"):
                continue
            field = str(dim.get("field") or "")
            if field.rpartition(".")[0] == fact_ref and field not in fields:
                fields.append(field)
        return fields

    def _metric_guidance(self, question: str, session: SessionState) -> PlanningResult | None:
        """问句同时沾上多个认证指标、又没有选定一个时，给出这些 id，不执行。"""
        cfg = _slot_config(self.config)
        usable = [item for item in self.catalog.ontology.get("metrics", []) if not _is_candidate(item)]
        exact, fuzzy = _partition_hits((question or "").casefold(), usable, cfg)
        ids = list(dict.fromkeys([*exact, *fuzzy]))
        if len(ids) < 2:
            return None
        labels = []
        for metric_id in ids:
            metric = self.metrics_by_id.get(metric_id) or {}
            label = str(metric.get("display_name") or "")
            if not label:
                aliases = [str(a) for a in metric.get("aliases") or [] if a]
                label = aliases[0] if aliases else metric_id
            entry = {"id": metric_id, "label": label, "model": str(metric.get("model") or "")}
            description = str(metric.get("description") or "").strip()
            if description:
                entry["description"] = description
            labels.append(entry)
        clarification = {
            "kind": "metric",
            "options": ids,
            "option_labels": labels,
            "question": self._row_sample["guidance"],
        }
        session.pending_clarification = clarification
        return PlanningResult(
            question, {}, "clarify", clarification["question"],
            None, None, False, None, session,
        )

    def _aggregate_plan(
        self,
        question: str,
        inspected: dict[str, Any],
        metric: dict[str, Any],
        slots: SlotProposal,
    ) -> tuple[QueryPlan | None, str]:
        # 认证指标 → 事实表；维/实体不在事实表上则 generator 补 JOIN。
        fact_ref = str(metric.get("model") or "")
        fact = self.tables.get(fact_ref)
        if fact is None:
            return None, "unknown_model"
        if self._named_parent_fanout(question, fact_ref):
            # 问句点名了会把事实行乘开的从表，不能改按别的维汇总来冒充。
            return None, "fanout_risk"
        if metric.get("required_dimension") and not self.dimensions_by_id.get(str(metric.get("required_dimension"))):
            return None, "unsupported_metric_shape"
        measure = str(metric.get("measure") or "")
        if not any(c.name == measure for c in fact.columns):
            return None, "unsupported_metric_shape"
        aggregation = str(metric.get("aggregation") or "").casefold()
        allowed_aggs = {
            str(item).casefold()
            for item in self.config.get("query_plan", {}).get(
                "aggregate_allowlist", ["sum", "count", "avg", "count_distinct"]
            )
        }
        if aggregation and allowed_aggs and aggregation not in allowed_aggs:
            return None, "unsupported_aggregate"
        filters, filter_reason = self._metric_filters(metric, fact)
        if filter_reason:
            return None, filter_reason
        snapshot, snapshot_reason = self._snapshot_filter(question, metric, fact)
        if snapshot_reason:
            return None, snapshot_reason
        if snapshot:
            filters.append(snapshot)
        regular_ids, dim_grain = self._regular_dimension_ids(slots.dimension_ids)
        dimensions, joins, dim_reason = self._dimensions_for_ids(regular_ids, fact_ref)
        if dim_reason:
            return None, dim_reason
        currency_field = str(metric.get("currency_field") or "")
        if currency_field:
            currency_table = currency_field.rpartition(".")[0]
            if currency_table and currency_table != fact_ref:
                extra_reason = self._append_path(joins, fact_ref, currency_table, {})
                if extra_reason:
                    return None, extra_reason
        for item in filters:
            filter_table = str(item.get("field_id") or "").rpartition(".")[0]
            if filter_table and filter_table != fact_ref:
                extra_reason = self._append_path(joins, fact_ref, filter_table, {})
                if extra_reason:
                    return None, extra_reason
        # 中间跳的 from_model_id 也算已到达，实体过滤才能挂在第二跳表上。
        extra_tables = {str(j.get("dimension_model_id") or "") for j in joins}
        extra_tables.update(str(j.get("from_model_id") or "") for j in joins if j.get("from_model_id"))
        entity_filters, entity_joins, entity_reason, canonical_filter = self._entity_filters(
            inspected, fact_ref, extra_tables, dimensions,
        )
        if entity_reason:
            return None, entity_reason
        path_reason = self._merge_joins(joins, entity_joins)
        if path_reason:
            return None, path_reason
        filters.extend(entity_filters)
        for item in slots.comparisons:
            filters.append({"field_id": f"{fact.ref}.{measure}", "op": item["op"], "value": item["value"]})
        # IN 挂在第一个已解析维上；没有维就无法判定过滤哪一列。
        if slots.in_values:
            if not dimensions:
                return None, "unresolved_ambiguity"
            values = list(slots.in_values)
            if len(values) == 1:
                filters.append({"field_id": dimensions[0]["field_id"], "op": "eq", "value": values[0]})
            else:
                filters.append({"field_id": dimensions[0]["field_id"], "op": "in", "value": values})
        window, time_reason = self._time_window(question, fact_ref, slots.time_phrases)
        if time_reason:
            return None, time_reason
        grain = slots.time_bucket_grain or dim_grain
        bucket = None
        if grain:
            bucket, bucket_reason = self._time_bucket(fact_ref, grain)
            if bucket_reason:
                return None, bucket_reason
        # COUNT / COUNT DISTINCT 不是金额，不要求币种策略（否则 orders 有 currency 列会被拒）。
        agg_name = str(metric.get("aggregation") or "").casefold()
        if agg_name in {"count", "count_distinct"}:
            currency, currency_filter = {"mode": "none"}, None
        else:
            currency, currency_filter = self._currency(
                question, fact, currency_field or None, slots.currency_codes,
            )
            if currency_filter:
                filters.append(currency_filter)
            if currency is None and (
                any(c.name.casefold() == "currency" for c in fact.columns) or currency_field
            ):
                return None, "currency_policy_required"
        mapping, mapping_reason = self._entity_mapping(dimensions)
        if mapping_reason:
            return None, mapping_reason
        if canonical_filter:
            # 规范实体（C001）只能挂在声明了 maps_to_entity 的维上；挂不上就不许静默丢过滤。
            if mapping is None:
                # 问题没点名角色维（「C001 有多少份合同」）：事实表上恰好一条
                # 映射到该实体的列才允许自动选；多于一条就是角色歧义，照拒绝。
                candidates = [
                    (rid, rec) for rid, rec in self.dimensions_by_id.items()
                    if str(rec.get("maps_to_entity") or "") == canonical_filter[0]
                    and str(rec.get("field") or "").rpartition(".")[0] == fact_ref
                ]
                if len(candidates) != 1:
                    return None, "dimension_not_reachable"
                rid, rec = candidates[0]
                mapping, mapping_reason = self._entity_mapping(
                    [{"dimension_id": rid, "field_id": str(rec.get("field") or "")}],
                )
                if mapping_reason or mapping is None:
                    return None, mapping_reason or "dimension_not_reachable"
                # 没分组维的计数（COUNT(*)）也要带上源 id 列：executor 映射合并后
                # 才能按 canonical 过滤，同名 canonical 的多源 id 计数会被求并。
                if not any(str(d.get("dimension_id") or "") == rid for d in dimensions):
                    dimensions.append({"dimension_id": rid, "field_id": str(rec.get("field") or "")})
            if canonical_filter[0] != str(mapping.get("entity_id") or ""):
                return None, "dimension_not_reachable"
            mapping["canonical_filter"] = canonical_filter[1]
        resolved = {
            "metric": {
                "value": str(metric.get("id") or ""),
                "resolution": "explicit_question",
                "evidence_id": f"metric:{metric.get('id')}",
            }
        }
        for dim in dimensions:
            resolved[dim["dimension_id"]] = {
                "value": dim["dimension_id"],
                "resolution": "explicit_question",
                "evidence_id": f"dimension:{dim['dimension_id']}",
            }
        limit = int(self.pcfg["default_limit"])
        order_by: list[dict[str, Any]] = []
        if slots.top_n and mapping is None:
            limit = int(slots.top_n)
            order_by = [{"target": "metric_0", "descending": True}]
        if mapping is not None and slots.top_n:
            mapping["top_n"] = int(slots.top_n)
        plan = QueryPlan.from_json({
            "version": int(self.config.get("query_plan", {}).get("schema_version", 1)),
            "source_id": fact.system_id,
            "query_mode": "aggregate",
            "fact": {"model_id": fact.ref, "grain": fact.grain},
            "joins": joins,
            "metrics": [{
                "metric_id": str(metric.get("id") or ""),
                "aggregate": str(metric.get("aggregation") or ""),
                "field_id": f"{fact.ref}.{measure}",
            }],
            "dimensions": dimensions,
            "filters": filters,
            "time": window,
            "currency_policy": currency,
            "resolved_slots": resolved,
            "ambiguity_status": "resolved",
            "limit": limit,
            "time_bucket": bucket,
            "order_by": order_by,
            "entity_mapping": mapping,
            "unique_key": str(metric["unique_key"]) if metric.get("unique_key") else None,
        })
        return plan, "ready"

    def _composite_plan(
        self,
        question: str,
        inspected: dict[str, Any],
        metric: dict[str, Any],
        slots: SlotProposal,
    ) -> tuple[QueryPlan | None, str]:
        # 认证组合：左右各出一份聚合计划，执行器在内存里减/除。divide 要求同 grain。
        spec = dict(metric.get("composition") or {})
        op = str(spec.get("op") or "").casefold()
        sides = _composition_sides(op)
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

    def _value_dimensions(self, slots: SlotProposal) -> list[dict[str, Any]]:
        found = []
        for ident in slots.dimension_ids:
            dim = self.dimensions_by_id.get(ident)
            if dim and not dim.get("time_role") and not dim.get("snapshot_role"):
                found.append(dim)
        return found

    def _label_value_dimensions(self, slots: SlotProposal) -> list[dict[str, Any]]:
        """声明了 label_column 的角色维：同一主体可能有多条记录，取值要用户指明。"""
        return [
            dim for dim in self._value_dimensions(slots)
            if str(dim.get("label_column") or "").strip()
        ]

    def _dimension_value_clarification(
        self,
        slots: SlotProposal,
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
        found = self.executor.lookup_values(label_field, (), self._row_sample["limit"])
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
        return {
            "kind": "dimension_value",
            "dimension": str(dim.get("id") or ""),
            "label_field": label_field,
            "options": list(sample),
            "question": template.format(label=label),
        }

    def _dimension_value_plan(
        self,
        question: str,
        value: str,
        slots: SlotProposal,
    ) -> QueryPlan | None:
        """取值澄清之后：按 label 列等值过滤 row_sample 出该条记录。不汇总、不 JOIN。"""
        dims = self._label_value_dimensions(slots)
        if len(dims) != 1:
            return None
        dim = dims[0]
        table_ref, _, _column = str(dim.get("field") or "").rpartition(".")
        fact = self.tables.get(table_ref)
        if fact is None or self._system_mismatch(table_ref):
            return None
        label_column = str(dim.get("label_column") or "").strip()
        currency, _filter = self._currency(question, fact)
        if currency is None and any(c.name.casefold() == "currency" for c in fact.columns):
            currency = {"mode": "none"}
        return QueryPlan.from_json({
            "version": int(self.config.get("query_plan", {}).get("schema_version", 1)),
            "source_id": fact.system_id,
            "query_mode": "row_sample",
            "fact": {"model_id": fact.ref, "grain": fact.grain},
            "joins": [],
            "metrics": [],
            "dimensions": [],
            "filters": [{"field_id": f"{fact.ref}.{label_column}", "op": "eq", "value": value}],
            "time": None,
            "currency_policy": currency,
            "resolved_slots": {},
            "ambiguity_status": "not_applicable",
            "limit": self._row_sample["limit"],
            "order_by": [],
        })

    def _identifier_column(self, value: str) -> str | None:
        """编号若完整命中带表列的标识模式，返回那一列。否则不是已绑定的编号。"""
        for item in self.catalog.ontology.get("identifier_patterns") or []:
            if not item.get("table") or not item.get("column"):
                continue
            try:
                matched = re.fullmatch(str(item["regex"]), value, re.I) is not None
            except re.error:
                continue
            if matched:
                return str(item["column"])
        return None

    def _without_foreign_identifiers(self, slots: SlotProposal) -> SlotProposal:
        """已经绑到别的列上的编号，不能再当这个维的过滤值。"""
        columns = {
            str(dim.get("field") or "").rsplit(".", 1)[-1]
            for dim in self._value_dimensions(slots)
        }
        kept = []
        for value in slots.in_values:
            bound = self._identifier_column(str(value))
            if bound and bound not in columns:
                continue
            kept.append(str(value))
        unique = tuple(dict.fromkeys(kept))
        if unique == slots.in_values:
            return slots
        return replace(slots, in_values=unique)

    def _unknown_value_clarification(self, slots: SlotProposal) -> dict[str, Any] | None:
        """过滤值不在这一列的取值里就问，不把对不上的值写进 WHERE。"""
        template = str(self.pcfg.get("unknown_value_question") or "").strip()
        dims = self._value_dimensions(slots)
        if not template or not slots.in_values or len(dims) != 1:
            return None
        dim = dims[0]
        limit = int((self.config.get("ontology_profile") or {}).get("max_distinct_labels") or 6)
        found = self.executor.lookup_values(str(dim.get("field") or ""), slots.in_values, limit)
        if found is None:
            return None
        missing, sample = found
        if not missing:
            return None
        alias = next((str(item) for item in dim.get("aliases") or [] if item), str(dim.get("id") or ""))
        value = "、".join(missing)
        return {
            "kind": "unknown_value",
            "value": value,
            "options": sample,
            "question": template.format(value=value, dimension=alias),
        }

    def _canonical_entity(self, table_ref: str) -> dict[str, Any] | None:
        entities = self.catalog.ontology.get("canonical_entities") or []
        for item in entities:
            if str(item.get("mapping_table") or "") == table_ref:
                return item
        for item in entities:
            if str(item.get("canonical_key") or "").rpartition(".")[0] == table_ref:
                return item
        return None

    def _attribute_columns(self, question: str, entity: dict[str, Any]) -> list[str]:
        found = []
        for attr in entity.get("attributes") or []:
            aliases = [str(alias) for alias in attr.get("aliases") or [] if alias]
            if not any(term_in_question(question, alias) for alias in aliases):
                continue
            column = str(attr.get("column") or "")
            if column and column not in found:
                found.append(column)
        return found

    def _identity_lookup_plan(self, question: str, inspected: dict[str, Any]) -> QueryPlan | None:
        """两个及以上来源编号落在同一规范实体的映射键上：一次 IN 点查。"""
        grouped = self._mapping_source_group(inspected)
        if grouped is None:
            return None
        canonical, table_ref, column, values = grouped
        fact = self.tables.get(table_ref)
        if fact is None or not self._is_exact_column(fact, column):
            return None
        columns = canonical.get("mapping_columns") or {}
        canonical_column = str(columns.get("canonical_key") or "")
        valid_from = str(columns.get("valid_from") or "")
        valid_to = str(columns.get("valid_to") or "")
        if not (canonical_column and valid_from and valid_to):
            return None
        asked = self._attribute_columns(question, canonical)
        fact_columns = {item.name for item in fact.columns}
        projection = [name for name in asked if name in fact_columns]
        if column not in projection:
            projection.insert(0, column)
        if canonical_column not in projection:
            projection.append(canonical_column)
        label = None
        label_field = str(canonical.get("label_field") or "")
        label_table, _, label_column = label_field.rpartition(".")
        key = str(canonical.get("canonical_key") or "").rpartition(".")[2]
        if label_column and label_table and label_table != fact.ref and key:
            label = {
                "table": label_table,
                "key": key,
                "column": label_column,
                "from_column": canonical_column,
            }
        cap = int(self.pcfg.get("identity_lookup_limit") or self.pcfg["point_lookup_limit"])
        if cap < 1:
            return None
        currency, _ = self._currency("", fact)
        return QueryPlan.from_json({
            "version": int(self.config.get("query_plan", {}).get("schema_version", 1)),
            "source_id": fact.system_id,
            "query_mode": "point_lookup",
            "fact": {"model_id": fact.ref, "grain": fact.grain},
            "joins": [],
            "metrics": [],
            "dimensions": [],
            "filters": [{
                "field_id": f"{fact.ref}.{column}",
                "op": "in",
                "value": values,
            }],
            "time": None,
            "currency_policy": currency,
            "resolved_slots": {},
            "ambiguity_status": "not_applicable",
            "limit": min(cap, len(values)),
            "projection": projection,
            "validity": {
                "valid_from": valid_from,
                "valid_to": valid_to,
                "as_of": self._as_of_date(),
                "canonical": canonical_column,
            },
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
            canonical = self._canonical_entity(table)
            if canonical is None or str(canonical.get("mapping_table") or "") != table:
                continue
            source_key = str((canonical.get("mapping_columns") or {}).get("source_key") or "")
            if column != source_key:
                continue
            if found is not None:
                return None
            found = (canonical, table, column, values)
        return found

    def _point_lookup_plan(self, question: str, inspected: dict[str, Any]) -> tuple[QueryPlan | None, str]:
        """恰好一个已解析实体、且列是认证键 → 点查。无 JOIN。

        问句点到实体上声明的属性时只投影那些列。映射表按 valid_from/valid_to 和 as_of 取当前行。
        """
        entities = [e for e in inspected.get("resolved_entities") or [] if int(e.get("rows") or 0) >= 1]
        if len(entities) != 1:
            return None, "insufficient_evidence"
        entity = entities[0]
        fact = self.tables.get(str(entity.get("table") or ""))
        if fact is None or not self._is_exact_column(fact, str(entity.get("column") or "")):
            return None, "insufficient_evidence"
        canonical = self._canonical_entity(fact.ref)
        asked = self._attribute_columns(question, canonical) if canonical else []
        fact_columns = {column.name for column in fact.columns}
        projection = [name for name in asked if name in fact_columns]
        validity = None
        label = None
        if canonical is not None and fact.ref == str(canonical.get("mapping_table") or ""):
            columns = canonical.get("mapping_columns") or {}
            canonical_column = str(columns.get("canonical_key") or "")
            valid_from = str(columns.get("valid_from") or "")
            valid_to = str(columns.get("valid_to") or "")
            if canonical_column and valid_from and valid_to:
                validity = {
                    "valid_from": valid_from,
                    "valid_to": valid_to,
                    "as_of": self._as_of_date(),
                    "canonical": canonical_column,
                }
                if canonical_column not in projection:
                    projection.append(canonical_column)
            label_field = str(canonical.get("label_field") or "")
            label_table, _, label_column = label_field.rpartition(".")
            key = str(canonical.get("canonical_key") or "").rpartition(".")[2]
            if label_column and label_table and label_table != fact.ref and key:
                label = {
                    "table": label_table,
                    "key": key,
                    "column": label_column,
                    "from_column": canonical_column,
                }
        currency, _ = self._currency("", fact)
        plan = QueryPlan.from_json({
            "version": int(self.config.get("query_plan", {}).get("schema_version", 1)),
            "source_id": fact.system_id,
            "query_mode": "point_lookup",
            "fact": {"model_id": fact.ref, "grain": fact.grain},
            "joins": [],
            "metrics": [],
            "dimensions": [],
            "filters": [{
                "field_id": f"{fact.ref}.{entity['column']}",
                "op": "eq",
                "value": entity["value"],
            }],
            "time": None,
            "currency_policy": currency,
            "resolved_slots": {},
            "ambiguity_status": "not_applicable",
            "limit": int(self.pcfg["point_lookup_limit"]),
            "projection": projection,
            "validity": validity,
            "label": label,
        })
        detail, detail_reason = self._detail_sub_plan(question, fact, entity)
        if detail_reason:
            return None, detail_reason
        if detail is not None:
            plan = QueryPlan.from_json({
                **plan.to_json(),
                "query_mode": "master_detail",
                "detail": detail.to_json(),
            })
        return plan, "ready"

    def _named_parent_fanout(self, question: str, fact_ref: str) -> bool:
        """问句里的名词对上一条带 fanout_warning、且 from 就是这张事实表的边。"""
        text = (question or "").casefold()
        approved = {
            str(item).casefold()
            for item in (self.config.get("planner", {}) or {}).get("approved_relationship_statuses", ["known"])
        }
        for rel in self.catalog.ontology.get("relationships", []):
            if str(rel.get("status") or "").casefold() not in approved:
                continue
            if not str(rel.get("fanout_warning") or "").strip():
                continue
            if str(rel.get("from") or "").rpartition(".")[0] != fact_ref:
                continue
            aliases = [str(alias) for alias in rel.get("aliases") or [] if str(alias).strip()]
            if any(term_in_question(text, alias.casefold()) for alias in aliases):
                return True
        return False

    def _detail_sub_plan(
        self,
        question: str,
        fact: Table,
        entity: dict[str, Any],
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
            return None, None
        if len(matches) > 1:
            return None, "unresolved_ambiguity"
        rel = matches[0]
        to_field = str(rel.get("to") or "")
        detail_ref = to_field.rpartition(".")[0]
        detail_fact = self.tables.get(detail_ref)
        if not detail_ref or detail_fact is None:
            return None, "insufficient_evidence"
        mismatch = self._system_mismatch(detail_ref)
        if mismatch:
            return None, mismatch
        currency, _filter = self._currency("", detail_fact)
        if currency is None and any(c.name.casefold() == "currency" for c in detail_fact.columns):
            currency = {"mode": "none"}
        plan = QueryPlan.from_json({
            "version": int(self.config.get("query_plan", {}).get("schema_version", 1)),
            "source_id": detail_fact.system_id,
            "query_mode": "row_sample",
            "fact": {"model_id": detail_fact.ref, "grain": detail_fact.grain},
            "joins": [],
            "metrics": [],
            "dimensions": [],
            "filters": [{
                "field_id": to_field,
                "op": "eq",
                "value": entity["value"],
            }],
            "time": None,
            "currency_policy": currency,
            "resolved_slots": {},
            "ambiguity_status": "not_applicable",
            "limit": self._row_sample["limit"],
            "order_by": [],
        })
        return plan, None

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
        currency, _ = self._currency("", fact)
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

    # -- ontology lookups --------------------------------------------------

    def _regular_dimension_ids(self, dimension_ids: tuple[str, ...]) -> tuple[tuple[str, ...], str | None]:
        """时间维变成 bucket grain，快照维留给 _snapshot_filter，其余才去走图。"""
        regular: list[str] = []
        grain = None
        for ident in dimension_ids:
            dim = self.dimensions_by_id.get(ident)
            if dim and dim.get("time_role"):
                declared = str(dim.get("bucket_grain") or "").casefold()
                if declared:
                    grain = declared
                continue
            if dim and dim.get("snapshot_role"):
                continue
            regular.append(ident)
        return tuple(regular), grain

    def _time_bucket(self, fact_ref: str, grain: str) -> tuple[dict[str, Any] | None, str | None]:
        """事实表上必须恰好一列 time_role 维，grain 须在配置允许列表里。"""
        allowed = {str(g).casefold() for g in self.config.get("query_plan", {}).get("time_bucket_grains", [])}
        if allowed and grain.casefold() not in allowed:
            return None, "time_policy_required"
        fields: list[str] = []
        for dim in self.catalog.ontology.get("dimensions", []):
            if not dim.get("time_role"):
                continue
            field = str(dim.get("field") or "")
            if field.rpartition(".")[0] == fact_ref and field not in fields:
                fields.append(field)
        if len(fields) != 1:
            return None, "time_policy_required"
        return {"field_id": fields[0], "grain": grain.casefold()}, None

    def _metric_from_candidates(self, inspected: dict[str, Any], slots: SlotProposal) -> dict[str, Any] | None:
        """无 metric_id 但有比较（大于/多少）时：候选表上恰好一个认证指标才用。"""
        if not slots.comparisons:
            return None
        tables = inspected.get("candidate_tables") or []
        if not tables:
            return None
        fact_ref = str(tables[0].get("table") or "")
        matches = []
        fact = self.tables.get(fact_ref)
        if fact is None:
            return None
        for metric in self.catalog.ontology.get("metrics", []):
            if str(metric.get("status") or "").casefold() == "candidate":
                continue
            if str(metric.get("model") or "") != fact_ref:
                continue
            measure = str(metric.get("measure") or "")
            if any(c.name == measure for c in fact.columns):
                matches.append(metric)
        return matches[0] if len(matches) == 1 else None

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

    def _unique_metric(self, question: str) -> dict[str, Any] | None:
        slots = extract_slots(question, self.catalog.ontology, self.config)
        if len(slots.metric_ids) != 1:
            return None
        return self.metrics_by_id.get(slots.metric_ids[0])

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
        question: str,
        metric: dict[str, Any],
        fact: Table,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """头寸类指标：问句里必须恰好一个快照日，写成等值过滤。"""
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
        dates = list(dict.fromkeys(re.findall(pattern, question or "")))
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
                    canonical = self._canonical_entity_for_table(table)
                    if canonical is not None and canonical_filter is None:
                        canonical_filter = (str(canonical.get("id") or ""), str(entity["value"]))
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

    def _canonical_entity_for_table(self, table_ref: str) -> dict[str, Any] | None:
        """该表是不是某个规范实体的主表（canonical_key 所在表）。"""
        for entity in self.catalog.ontology.get("canonical_entities", []):
            key = str(entity.get("canonical_key") or "")
            if key and key.rpartition(".")[0] == table_ref:
                return entity
        return None

    def _dimensions_for_ids(
        self,
        dimension_ids: tuple[str, ...],
        fact_ref: str,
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
                if ident.casefold() in currency_columns:
                    continue
                return [], [], "unknown_field"
            if ident in seen:
                continue
            seen.add(ident)
            matched.append(dim)
        if any(dim.get("time_role") for dim in matched):
            return [], [], "unsupported_time_bucket"
        if not matched:
            return [], [], None
        dimensions: list[dict[str, Any]] = []
        joins: list[dict[str, Any]] = []
        failed: str | None = None
        for dim in matched:
            field = str(dim.get("field") or "")
            table_ref = field.rpartition(".")[0]
            if table_ref == fact_ref:
                dimensions.append({"dimension_id": str(dim.get("id") or ""), "field_id": field})
                continue
            reason = self._append_path(joins, fact_ref, table_ref, dim)
            if reason:
                # 同一个别名可能命中多张表。这张事实表走不到的维丢掉，留走得到的。
                failed = failed or reason
                continue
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
        question: str,
        fact_ref: str,
        phrases: tuple[str, ...] = (),
    ) -> tuple[dict[str, Any] | None, str | None]:
        """配置里的时间短语（如「去年」）→ 闭开区间。多个短语或找不到唯一时间列则拒绝。

        phrases 来自模型提交的槽位。有值时不再回问句里找，避免提交过的时间被丢掉。
        """
        source = " ".join(str(item) for item in phrases) if phrases else (question or "")
        hits = matched_time_phrases(source, self.config)
        if phrases and len(hits) != 1:
            return None, "time_policy_required"
        if not hits:
            return None, None
        if len(hits) != 1:
            return None, "time_policy_required"
        year = self._phrase_year(hits[0])
        if year is None:
            return None, "time_policy_required"
        tz = str(self.pcfg.get("default_timezone") or "")
        allowed = {str(item) for item in self.config.get("query_plan", {}).get("timezones_allowed", [])}
        if not tz or (allowed and tz not in allowed):
            return None, "time_policy_required"
        fields = []
        for dim in self.catalog.ontology.get("dimensions", []):
            if not dim.get("time_role"):
                continue
            field = str(dim.get("field") or "")
            if field.rpartition(".")[0] == fact_ref and field not in fields:
                fields.append(field)
        if len(fields) != 1:
            return None, "time_policy_required"
        return {
            "field_id": fields[0],
            "start": f"{year:04d}-01-01",
            "end_exclusive": f"{year + 1:04d}-01-01",
            "timezone": tz,
        }, None

    def _paired_metrics(
        self,
        question: str,
        inspected: dict[str, Any],
        session: SessionState,
        execute: bool,
    ) -> PlanningResult | None:
        """问句里恰好两个认证指标的别名，且没有「加起来」这类定义短语：各做一份计划。"""
        cfg = _slot_config(self.config)
        usable = [item for item in self.catalog.ontology.get("metrics", []) if not _is_candidate(item)]
        exact, _fuzzy = _partition_hits((question or "").casefold(), usable, cfg)
        ids = _without_nested_aliases(question, usable, tuple(dict.fromkeys(exact)))
        if len(ids) != 2:
            return None
        base = extract_slots(question, self.catalog.ontology, self.config)
        # 两份独立合计：名词维（非时间/快照）不往里塞，塞进对侧模型就是扇出。
        # 「X 和 Y 分别是多少」里的取值段是指标名词，不是分组依据。
        kept = tuple(
            ident for ident in base.dimension_ids
            if (self.dimensions_by_id.get(ident) or {}).get("time_role")
            or (self.dimensions_by_id.get(ident) or {}).get("snapshot_role")
        )
        if len(kept) != len(base.dimension_ids):
            base = replace(base, dimension_ids=kept, in_values=())
        parts: list[dict[str, Any]] = []
        reasons: list[str] = []
        ran: list[dict[str, Any]] = []
        all_ok = True
        for metric_id in ids:
            built, reason = self._build(question, inspected, replace(base, metric_ids=(metric_id,)))
            validation = self.validator.validate(built) if built is not None else None
            valid = built is not None and validation is not None and validation.valid
            failure = reason if built is None else ",".join(validation.reasons)
            execution = self.executor.execute(built) if valid and execute else None
            if not valid or (execution is not None and not execution.get("ok")):
                all_ok = False
                if execution is not None and not execution.get("ok"):
                    failure = ",".join(str(item) for item in execution.get("issues") or ["execution_failed"])
                reasons.append(f"{metric_id}:{failure}")
            if execution is not None:
                ran.append({
                    "metric_id": metric_id,
                    "ok": bool(execution.get("ok")),
                    "columns": list(execution.get("columns") or []),
                    "rows": [list(row) for row in execution.get("rows") or []],
                    "row_count": int(execution.get("row_count") or 0),
                    "sql": execution.get("sql"),
                    "issues": list(execution.get("issues") or []),
                })
            parts.append({"metric_id": metric_id, "reason": "ready" if valid else failure, "plan": built})
        comparison = build_comparison(question, self.config, ran) if all_ok and ran else None
        execution_out = None
        if execute and all_ok and ran:
            execution_out = {
                "ok": all_ok,
                "parts": ran,
                "comparison": comparison,
                "rows": [],
                "columns": [],
                "row_count": sum(int(item.get("row_count") or 0) for item in ran),
                "issues": [] if all_ok else reasons,
            }
        return PlanningResult(
            question, inspected,
            "execute" if all_ok else "refused",
            "ready" if all_ok else ",".join(reasons),
            None, None, all_ok, execution_out, session,
            replace(base, metric_ids=ids),
            None,
            tuple(parts),
        )

    def _phrase_year(self, text: str) -> int | None:
        raw = str(text or "").strip()
        for item in self.pcfg.get("time_phrases") or []:
            regex = str(item.get("regex") or "").strip()
            if regex:
                try:
                    found = re.fullmatch(regex, raw)
                except re.error:
                    continue
                if found and item.get("absolute"):
                    try:
                        return int(found.group(1))
                    except (IndexError, TypeError, ValueError):
                        return None
                continue
            phrase = str(item.get("phrase") or "")
            if phrase and phrase.casefold() == raw.casefold():
                try:
                    return date.fromisoformat(self._as_of_date()).year + int(item.get("year_offset"))
                except (TypeError, ValueError):
                    return None
        return None

    def _as_of_date(self) -> str:
        """配置写 today 时用运行当天，写 YYYY-MM-DD 时用那一天。"""
        raw = str(self.pcfg.get("as_of_date") or "").strip()
        if raw.casefold() == "today":
            return date.today().isoformat()
        return raw

    def _currency(
        self,
        question: str,
        fact: Table,
        currency_field: str | None = None,
        codes: tuple[str, ...] = (),
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """问句点了币种则单币种过滤；否则按币种分组。无 currency 列则不做。

        codes 来自模型提交的槽位。恰好一个代码时直接过滤，不再依赖问句里的「港币」。
        """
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
        q = (question or "").casefold()
        hits = [m for m in self.pcfg.get("currency_mentions", []) if str(m.get("phrase") or "").casefold() in q]
        if not hits:
            return {"mode": "group_by_currency", "currency_field_id": field_id}, None
        hits.sort(key=lambda item: len(str(item.get("phrase") or "")), reverse=True)
        codes = {str(item.get("code") or "") for item in hits if str(item.get("phrase") or "").casefold() in q and len(str(item.get("phrase") or "")) == len(str(hits[0].get("phrase") or ""))}
        code = str(hits[0].get("code") or "")
        if not code or len(codes) != 1:
            return None, None
        return (
            {"mode": "single_currency", "currency_field_id": field_id, "currency_value": code},
            {"field_id": field_id, "op": "eq", "value": code},
        )

    def _is_exact_column(self, fact: Table, column: str) -> bool:
        """点查只允许主键、*_id，或 identifier_patterns 声明的列。"""
        if any(c.name == column and (c.primary_key or c.name.casefold().endswith("_id")) for c in fact.columns):
            return True
        for item in self.catalog.ontology.get("identifier_patterns", []):
            table = str(item.get("table") or "")
            if "." not in table:
                table = f"{item.get('system_id', '')}.{table}".strip(".")
            if table == fact.ref and str(item.get("column") or "") == column:
                return True
        return False
