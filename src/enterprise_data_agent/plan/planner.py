# 规划器：槽位、澄清、选哪种计划仍在这里；JOIN 交给对象图计划生成器。
#
# 问句 → 预检/槽位 → SemanticRequest（认证名）→ _build 填 QueryPlan。
# 维不在事实表上时走 generator.joins_to，不在本文件里硬编码边。
from __future__ import annotations
import re
from dataclasses import dataclass, replace
from datetime import date
from typing import Any, Callable
from ..catalog import Catalog, Table, resolve_identifier_table
from ..retrieve.ambiguity import metric_option_labels, term_in_question
from ..retrieve.linking import EntityMatch
from ..retrieve.preflight import Preflight
from ..retrieve.retrieval import Candidate, _char_ngrams, tokens as _lexical_tokens
from .executor import QueryExecutor
from .plan_gen import PlanGenerator
from .queryplan import (
    QueryPlan,
    QueryPlanValidation,
    QueryPlanValidator,
    composition_sides,
    parse_declared_filter,
)
from .semantic import SemanticRequest
from .slots import (
    SessionState,
    _in_values,
    _is_candidate,
    _best_alias_hit,
    _partition_hits,
    _slot_config,
    _time_bucket_grain,
    matched_time_phrases,
    clarification_kind_key,
    extract_slots,
    is_abandon,
    merge_clarification_answer,
)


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

    def __init__(
        self,
        catalog: Catalog,
        config: dict[str, Any] | None = None,
        *,
        preflight: Preflight | None = None,
        value_lookup: Callable[[str, tuple[str, ...], int], tuple[list[str], list[str]] | None] | None = None,
    ):
        self.catalog = catalog
        self.config = config or {}
        self.pcfg = self.config.get("planner", {})
        self.preflight = preflight or Preflight(catalog, self.config)
        self.validator = QueryPlanValidator(catalog, self.config)
        self.executor = QueryExecutor(catalog, self.config)
        self._value_lookup = value_lookup or self.executor.lookup_values
        self.tables = {t.ref: t for t in catalog.tables}
        self.metrics_by_id = {str(m.get("id") or ""): m for m in catalog.ontology.get("metrics", []) if m.get("id")}
        self.dimensions_by_id = {str(d.get("id") or ""): d for d in catalog.ontology.get("dimensions", []) if d.get("id")}
        # JOIN 只从这里要，不要在 _aggregate_plan 里手写边。
        self.generator = PlanGenerator(catalog, self.config)
        self._row_sample = _row_sample_config(self.config)

    def plan(
        self,
        question: str,
        execute: bool = False,
        session: SessionState | None = None,
        slots: SemanticRequest | dict[str, Any] | None = None,
        request: SemanticRequest | None = None,
        *,
        cached_systems: list[dict[str, Any]] | None = None,
        cached_candidates: list[Candidate] | None = None,
        cached_matches: list[EntityMatch] | None = None,
    ) -> PlanningResult:
        # 有未完成澄清则先吃用户回答；否则当新问题，清掉会话选择与上一问的语义请求。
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
            session.reset_for_new_question(question)

        return self._plan_question(
            question, session, execute, slots, request,
            cached_systems=cached_systems,
            cached_candidates=cached_candidates,
            cached_matches=cached_matches,
        )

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
        session.partial_plan = None
        return None

    def _plan_question(
        self,
        question: str,
        session: SessionState,
        execute: bool,
        slots: SemanticRequest | dict[str, Any] | None,
        request: SemanticRequest | None = None,
        *,
        cached_systems: list[dict[str, Any]] | None = None,
        cached_candidates: list[Candidate] | None = None,
        cached_matches: list[EntityMatch] | None = None,
    ) -> PlanningResult:
        # 路由 → 槽位/澄清 → 语义请求 → 组计划 → 校验（可选执行）。
        active_request = request
        inspected = self.preflight.inspect(
            question,
            cached_systems=cached_systems,
            cached_candidates=cached_candidates,
            cached_matches=cached_matches,
        )
        route_intent = str((inspected.get("route") or {}).get("intent") or inspected.get("decision") or "")
        if route_intent not in {"data_query", "data_exploration"}:
            return PlanningResult(
                question, inspected, route_intent or "refused", route_intent or "refused",
                session=session,
            )
        early = self._early_phrase_decision(question, inspected, session, execute)
        if early is not None:
            return early
        paired = self._paired_metrics(question, inspected, session, execute, active_request=active_request)
        if paired is not None:
            return paired
        if request is not None and request.entity_values:
            allowed = set(request.entity_values)
            inspected = dict(inspected)
            inspected["resolved_entities"] = [
                item for item in inspected.get("resolved_entities") or []
                if str(item.get("value") or "") in allowed
            ]
        proposal, missing_witness, model_metric_dropped = self._normalize_plan_inputs(
            question, inspected, session, slots, request,
        )
        clarify_result = self._prebuild_clarify(question, inspected, proposal, session, missing_witness)
        if clarify_result is not None:
            return clarify_result
        entities = tuple(
            str(item.get("value") or "")
            for item in inspected.get("resolved_entities") or []
            if item.get("value")
        )
        effective_request = replace(
            proposal,
            question=question,
            entity_values=proposal.entity_values or entities,
            system_id=active_request.system_id if active_request is not None else proposal.system_id,
        )
        if proposal.unmatched_constraints:
            return PlanningResult(
                question, inspected, "refused",
                "unmatched_constraint:" + ",".join(proposal.unmatched_constraints),
                session=session, slots=proposal, request=effective_request,
            )
        if missing_witness:
            return PlanningResult(
                question, inspected, "refused", "insufficient_evidence",
                session=session, slots=proposal, request=effective_request,
            )
        built, reason = self._build(
            question, inspected, proposal, session,
            active_request=active_request, model_metric_dropped=model_metric_dropped,
        )
        if built is None and reason == "insufficient_evidence":
            guided = self._postbuild_clarify(question, inspected, proposal, session)
            if guided is not None:
                return guided
        if built is None:
            return PlanningResult(
                question, inspected, "refused", reason,
                session=session, slots=proposal, request=effective_request,
            )
        return self._emit(question, inspected, built, session, execute, proposal, effective_request)

    def _normalize_plan_inputs(
        self,
        question: str,
        inspected: dict[str, Any],
        session: SessionState,
        slots: SemanticRequest | dict[str, Any] | None,
        request: SemanticRequest | None,
    ) -> tuple[SemanticRequest, tuple[str, ...], str | None]:
        if request is not None:
            proposal, witness_values, model_metric_dropped = self._prepare_model_request(request, inspected)
        else:
            proposal, witness_values, model_metric_dropped = self._proposal(question, slots), (), None
        proposal = self._apply_session_slots(proposal, session)
        proposal = self._without_foreign_identifiers(proposal)
        witness_values = self._filter_foreign_identifiers(witness_values, proposal)
        missing_witness = tuple(v for v in witness_values if v not in proposal.in_values)
        return proposal, missing_witness, model_metric_dropped

    def _prebuild_clarify(
        self,
        question: str,
        inspected: dict[str, Any],
        proposal: SemanticRequest,
        session: SessionState,
        missing_witness: tuple[str, ...],
    ) -> PlanningResult | None:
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
        unknown = self._unknown_value_clarification(proposal, extra_values=missing_witness)
        if unknown is not None:
            session.pending_clarification = unknown
            return PlanningResult(
                question, inspected, "clarify", str(unknown["question"]),
                session=session, slots=proposal,
            )
        return None

    def _postbuild_clarify(
        self,
        question: str,
        inspected: dict[str, Any],
        proposal: SemanticRequest,
        session: SessionState,
    ) -> PlanningResult | None:
        valued = self._dimension_value_clarification(proposal, inspected)
        if valued is not None:
            session.pending_clarification = valued
            return PlanningResult(
                question, inspected, "clarify", str(valued["question"]),
                session=session, slots=proposal,
            )
        return self._metric_guidance(question, session)

    def _early_phrase_decision(
        self,
        question: str,
        inspected: dict[str, Any],
        session: SessionState,
        execute: bool,
    ) -> PlanningResult | None:
        if question_has_phrase(question, self.config, "fx_phrases"):
            text = str(self.pcfg.get("fx_question") or "").strip()
            if not text:
                return PlanningResult(question, inspected, "refused", "fx_policy_required", session=session)
            session.pending_clarification = {"kind": "fx_policy", "question": text, "options": []}
            return PlanningResult(question, inspected, "clarify", text, session=session)
        if question_has_phrase(question, self.config, "explore_phrases"):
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
            clarification = inspected.get("clarification")
            if clarification and clarification_kind_key(clarification) == "metric":
                session.pending_clarification = clarification
                return PlanningResult(
                    question, inspected, "clarify",
                    str(clarification.get("question") or "clarification required"),
                    session=session,
                )
            identity = self._identity_lookup_plan(question, inspected)
            if identity is not None:
                return self._emit(question, inspected, identity, session, execute)
            return PlanningResult(question, inspected, "refused", "unresolved_definition", session=session)
        return None

    def _emit(
        self,
        question: str,
        inspected: dict[str, Any],
        built: QueryPlan,
        session: SessionState,
        execute: bool,
        slots: SemanticRequest | None = None,
        request: SemanticRequest | None = None,
    ) -> PlanningResult:
        validation = self.validator.validate(built)
        execution = None
        if validation.valid and execute:
            execution = self.executor.execute(built)
        if execution and "mapping_expired" in (execution.get("issues") or []):
            noted = dict(inspected)
            noted["expired_mapping"] = execution.get("expired")
            decision, reason = format_expired_caveat(self.config, execution.get("expired"))
            return PlanningResult(
                question, noted, decision, reason,
                built, validation, False, execution if decision == "answer_with_caveat" else None,
                session, slots, request,
            )
        return PlanningResult(
            question, inspected,
            "execute" if validation.valid else "refused",
            "ready" if validation.valid else ",".join(validation.reasons),
            built, validation, validation.valid, execution, session, slots, request,
        )

    # -- plan construction -------------------------------------------------

    def _proposal(self, question: str, slots: SemanticRequest | dict[str, Any] | None) -> SemanticRequest:
        """外部槽位优先；时间/比较/IN/top_n 空则回退词法抽取。"""
        lexical = extract_slots(question, self.catalog.ontology, self.config)
        if slots is None:
            return lexical
        proposal = slots if isinstance(slots, SemanticRequest) else SemanticRequest.from_json(slots, default_source="injected")
        unmatched = tuple(dict.fromkeys([*lexical.unmatched_constraints, *proposal.unmatched_constraints]))
        extracted = tuple(dict.fromkeys([*lexical.extracted_constraints, *proposal.extracted_constraints]))
        return replace(
            proposal,
            time_phrases=proposal.time_phrases or lexical.time_phrases,
            currency_codes=proposal.currency_codes or lexical.currency_codes,
            extracted_constraints=extracted,
            unmatched_constraints=unmatched,
            time_bucket_grain=proposal.time_bucket_grain or lexical.time_bucket_grain,
            comparisons=proposal.comparisons or lexical.comparisons,
            in_values=proposal.in_values or lexical.in_values,
            top_n=proposal.top_n if proposal.top_n is not None else lexical.top_n,
        )

    def _apply_session_slots(self, slots: SemanticRequest, session: SessionState) -> SemanticRequest:
        """把澄清选定的指标/维角色写回请求。"""
        metric_ids = list(slots.metric_ids)
        dimension_ids = list(slots.dimension_ids)
        chosen_metric = session.resolved_choices.get("metric")
        if chosen_metric:
            metric_ids = [chosen_metric]
        chosen_dim = session.resolved_choices.get("dimension_role")
        if chosen_dim and chosen_dim not in dimension_ids:
            dimension_ids.append(chosen_dim)
        return replace(slots, metric_ids=tuple(metric_ids), dimension_ids=tuple(dimension_ids))

    def _clarification_satisfied(
        self,
        clarification: dict[str, Any],
        session: SessionState,
        slots: SemanticRequest,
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
        slots: SemanticRequest,
        session: SessionState | None = None,
        *,
        active_request: SemanticRequest | None = None,
        model_metric_dropped: str | None = None,
    ) -> tuple[QueryPlan | None, str]:
        # 一个认证指标：组合则 _composite_plan，否则 _aggregate_plan。
        # 无指标：点查（已解析实体）。多指标：歧义，拒绝。
        if question_has_phrase(question, self.config, "list_phrases") and (
            slots.source != "model" or not slots.metric_ids
        ):
            return self._row_sample_plan(question, inspected, slots, active_request=active_request)
        metric, metric_reason = self._resolve_build_metric(question, inspected, slots)
        if metric_reason:
            return None, metric_reason
        if metric is not None:
            mismatch = self._system_mismatch(str(metric.get("model") or ""), active_request)
            if mismatch:
                return None, mismatch
            if metric.get("composition"):
                return self._composite_plan(question, inspected, metric, slots)
            return self._aggregate_plan(question, inspected, metric, slots)
        if self._wants_row_sample(question, slots):
            return self._row_sample_plan(question, inspected, slots, active_request=active_request)
        if model_metric_dropped:
            return None, "insufficient_evidence"
        chosen_value = str(session.resolved_choices.get("dimension_value") or "") if session else ""
        if chosen_value:
            valued = self._dimension_value_plan(question, chosen_value, slots, active_request=active_request)
            if valued is not None:
                session.resolved_choices.pop("dimension_value", None)
                return valued, "ready"
        return self._point_lookup_plan(question, inspected, active_request=active_request)

    def _resolve_build_metric(
        self,
        question: str,
        inspected: dict[str, Any],
        slots: SemanticRequest,
    ) -> tuple[dict[str, Any] | None, str | None]:
        metric = None
        from_slots = len(slots.metric_ids) == 1
        if from_slots:
            metric = self.metrics_by_id.get(slots.metric_ids[0])
            if metric is None:
                return None, "metric_not_certified"
        elif len(slots.metric_ids) > 1:
            return None, "unresolved_ambiguity"
        if metric is None and slots.source != "model":
            metric = self._metric_from_candidates(inspected, slots)
        if metric is not None and str(metric.get("status") or "").casefold() == "candidate":
            return None, "metric_not_certified"
        count_substituted = False
        if question_has_phrase(question, self.config, "count_phrases"):
            agg = str((metric or {}).get("aggregation") or "").casefold()
            if agg not in {"count", "count_distinct"}:
                if slots.source == "model" and metric is not None and not self._metric_alias_in_question(question, metric):
                    return None, "count_metric_required"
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
            return None, "insufficient_evidence"
        return metric, None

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

    def _metric_evidence_score(self, question: str, metric: dict[str, Any]) -> float:
        """诊断分：评估模型提交的指标与问句之间的语义/词法证据（替代字面子串剪枝）。"""
        cfg = _slot_config(self.config)
        text = (question or "").casefold()
        aliases = [str(alias) for alias in metric.get("aliases") or [] if alias]
        hit = _best_alias_hit(text, aliases, cfg)
        if hit == "exact":
            return 1.0
        if hit == "subsequence":
            return 0.8
        if (
            str(metric.get("aggregation") or "").casefold() in {"count", "count_distinct"}
            and question_has_phrase(question, self.config, "count_phrases")
        ):
            return 0.7
        sizes = cfg["metric_ngram_sizes"]
        qgrams = _char_ngrams(text, sizes) if sizes else set()
        qtokens = _lexical_tokens(text)
        best = 0.0
        terms = [*aliases, str(metric.get("display_name") or ""), str(metric.get("id") or "")]
        for term in terms:
            if not term:
                continue
            if sizes and qgrams:
                grams = _char_ngrams(term, sizes)
                if grams:
                    best = max(best, len(grams & qgrams) / len(grams))
            ttokens = _lexical_tokens(term)
            if qtokens and ttokens:
                best = max(best, len(qtokens & ttokens) / len(ttokens))
        return best

    def _prepare_model_request(
        self,
        request: SemanticRequest,
        inspected: dict[str, Any],
    ) -> tuple[SemanticRequest, tuple[str, ...], str | None]:
        """模型路径不再用字面别名剪枝推翻模型选择的维度或同义指标；仅保留物理安全与零证据护栏。
        返回 (规范化请求, 词法取值见证, 被零证据闸挡下的指标id)。"""
        question = request.question or ""
        lexical = extract_slots(question, self.catalog.ontology, self.config)
        cfg = _slot_config(self.config)
        has_entity = any(int(e.get("rows") or 0) >= 1 for e in inspected.get("resolved_entities") or [])

        metric_ids = request.metric_ids
        dropped: str | None = None
        if len(metric_ids) == 1:
            metric = self.metrics_by_id.get(metric_ids[0])
            if metric is not None and not _is_candidate(metric):
                score = self._metric_evidence_score(question, metric)
                # B13 零证据闸：实体单号问句（如「还欠多少钱」）要求达到配置 ngram 阈值；
                # 一般语义改写仅阻断完全零证据（0.0）的胡乱套用。
                min_score = cfg["min_metric_ngram_overlap"] if has_entity else 0.0
                blocked = (score < min_score) if has_entity else (score <= 0.0)
                if blocked:
                    metric_ids = ()
                    dropped = request.metric_id

        # 约束信号（同比/审批等未建模概念）是安全闸；grain/top_n 冲突仅在模型未明确提供时生效。
        unmatched = [
            item for item in lexical.unmatched_constraints
            if not (item == "time_bucket" and request.time_bucket_grain)
            and not (item == "top_n" and request.top_n is not None)
        ]
        # 优先尊重模型明确给出的 time_bucket_grain；未提供时回退词法粒度。
        grain = request.time_bucket_grain
        if grain is None:
            lex_grain, conflict = _time_bucket_grain(question.casefold(), self.config)
            grain = None if conflict else lex_grain

        # 词法抽取的取值仅作「防静默窄化见证」校验用，不直接合并注入模型请求。
        witness = _in_values(
            question, self.catalog.ontology, self.config,
            metric_ids, request.dimension_ids,
        )
        normalized = replace(
            request,
            metric_ids=metric_ids,
            time_bucket_grain=grain,
            comparisons=request.comparisons or lexical.comparisons,
            extracted_constraints=lexical.extracted_constraints,
            unmatched_constraints=tuple(dict.fromkeys(unmatched)),
            source="model",
        )
        return normalized, witness, dropped

    def _system_mismatch(self, fact_ref: str, active_request: SemanticRequest | None = None) -> str | None:
        if active_request is None or not active_request.system_id or not fact_ref:
            return None
        system = fact_ref.split(".", 1)[0]
        if active_request.system_id != system:
            return "system_mismatch"
        return None

    def _wants_row_sample(self, question: str, slots: SlotProposal) -> bool:
        if slots.metric_ids or slots.comparisons:
            return False
        text = (question or "").casefold()
        return any(phrase.casefold() in text for phrase in self._row_sample["phrases"] if phrase)

    def _currency_or_none(self, question: str, fact: Table) -> dict[str, Any] | None:
        currency, _filter = self._currency(question, fact)
        if currency is None and any(c.name.casefold() == "currency" for c in fact.columns):
            return {"mode": "none"}
        return currency

    def _build_row_sample_plan(
        self,
        fact: Table,
        filters: list[dict[str, Any]],
        *,
        order_by: list[dict[str, Any]] | None = None,
        question: str = "",
    ) -> QueryPlan:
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
            "currency_policy": self._currency_or_none(question, fact),
            "resolved_slots": {},
            "ambiguity_status": "not_applicable",
            "limit": self._row_sample["limit"],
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
        if any(phrase.casefold() in (question or "").casefold() for phrase in self._row_sample["recent"] if phrase):
            fields = self._time_role_fields(fact_ref)
            if len(fields) == 1:
                order_by.append({"target": fields[0].rsplit(".", 1)[-1], "descending": True})
        filters: list[dict[str, Any]] = []
        if metric and str(metric.get("model") or "") == fact_ref and slots is not None:
            declared, filter_reason = self._metric_filters(metric, fact)
            if filter_reason:
                return None, filter_reason
            filters.extend(declared)
            measure = str(metric.get("measure") or "")
            filters.extend({"field_id": f"{fact.ref}.{measure}", "op": item["op"], "value": item["value"]} for item in slots.comparisons)
        return self._build_row_sample_plan(fact, filters, order_by=order_by, question=question), "ready"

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
        clarification = {
            "kind": "metric",
            "options": ids,
            "option_labels": metric_option_labels(ids, self.metrics_by_id),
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
        slots: SemanticRequest,
    ) -> tuple[QueryPlan | None, str]:
        # 认证指标 → 事实表；维/实体不在事实表上则 generator 补 JOIN。
        fact_ref = str(metric.get("model") or "")
        fact = self.tables.get(fact_ref)
        if fact is None:
            return None, "unknown_model"
        measure, filters, snapshot, prep_reason = self._prepare_aggregate_metric(question, metric, fact, slots)
        if prep_reason:
            return None, prep_reason
        currency_field = str(metric.get("currency_field") or "")
        dimensions, joins, dim_grain, canonical_filter, join_reason = self._resolve_aggregate_graph(
            inspected, fact, measure, slots, filters, currency_field,
        )
        if join_reason:
            return None, join_reason
        window, bucket, currency, policy_reason = self._resolve_time_and_currency(
            question, fact, metric, slots, dim_grain, snapshot, currency_field, filters,
        )
        if policy_reason:
            return None, policy_reason
        mapping, map_reason = self._resolve_canonical_mapping(fact_ref, dimensions, canonical_filter)
        if map_reason:
            return None, map_reason
        resolved = {
            "metric": {"value": str(metric.get("id") or ""), "resolution": "explicit_question", "evidence_id": f"metric:{metric.get('id')}"},
            **{d["dimension_id"]: {"value": d["dimension_id"], "resolution": "explicit_question", "evidence_id": f"dimension:{d['dimension_id']}"} for d in dimensions},
        }
        limit = int(self.pcfg["default_limit"])
        order_by: list[dict[str, Any]] = []
        if slots.top_n and mapping is None:
            limit = int(slots.top_n)
            order_by = [{"target": "metric_0", "descending": True}]
        if mapping is not None and slots.top_n:
            mapping["top_n"] = int(slots.top_n)
        return QueryPlan.from_json({
            "version": int(self.config.get("query_plan", {}).get("schema_version", 1)),
            "source_id": fact.system_id,
            "query_mode": "aggregate",
            "fact": {"model_id": fact.ref, "grain": fact.grain},
            "joins": joins,
            "metrics": [{"metric_id": str(metric.get("id") or ""), "aggregate": str(metric.get("aggregation") or ""), "field_id": f"{fact.ref}.{measure}"}],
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
        }), "ready"

    def _prepare_aggregate_metric(
        self,
        question: str,
        metric: dict[str, Any],
        fact: Table,
        slots: SemanticRequest,
    ) -> tuple[str, list[dict[str, Any]], dict[str, Any] | None, str | None]:
        if self._named_parent_fanout(question, fact.ref):
            return "", [], None, "fanout_risk"
        if metric.get("required_dimension") and not self.dimensions_by_id.get(str(metric.get("required_dimension"))):
            return "", [], None, "unsupported_metric_shape"
        measure = str(metric.get("measure") or "")
        if not any(c.name == measure for c in fact.columns):
            return "", [], None, "unsupported_metric_shape"
        aggregation = str(metric.get("aggregation") or "").casefold()
        allowed_aggs = {str(item).casefold() for item in self.config.get("query_plan", {}).get("aggregate_allowlist", ["sum", "count", "avg", "count_distinct"])}
        if aggregation and allowed_aggs and aggregation not in allowed_aggs:
            return "", [], None, "unsupported_aggregate"
        filters, filter_reason = self._metric_filters(metric, fact)
        if filter_reason:
            return "", [], None, filter_reason
        snapshot, snapshot_reason = self._snapshot_filter(question, metric, fact, slots.time_phrases)
        if snapshot_reason:
            return "", [], None, snapshot_reason
        if snapshot:
            filters.append(snapshot)
        return measure, filters, snapshot, None

    def _resolve_aggregate_graph(
        self,
        inspected: dict[str, Any],
        fact: Table,
        measure: str,
        slots: SemanticRequest,
        filters: list[dict[str, Any]],
        currency_field: str,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str | None, tuple[str, str] | None, str | None]:
        regular_ids, dim_grain = self._regular_dimension_ids(slots.dimension_ids)
        dimensions, joins, dim_reason = self._dimensions_for_ids(regular_ids, fact.ref)
        if dim_reason:
            return [], [], None, None, dim_reason
        for field_ref in [currency_field, *(str(item.get("field_id") or "") for item in filters)]:
            table_ref = field_ref.rpartition(".")[0] if field_ref else ""
            if table_ref and table_ref != fact.ref:
                extra_reason = self._append_path(joins, fact.ref, table_ref, {})
                if extra_reason:
                    return [], [], None, None, extra_reason
        extra_tables = {str(j.get("dimension_model_id") or "") for j in joins}
        extra_tables.update(str(j.get("from_model_id") or "") for j in joins if j.get("from_model_id"))
        entity_filters, entity_joins, entity_reason, canonical_filter = self._entity_filters(
            inspected, fact.ref, extra_tables, dimensions,
        )
        if entity_reason:
            return [], [], None, None, entity_reason
        path_reason = self._merge_joins(joins, entity_joins)
        if path_reason:
            return [], [], None, None, path_reason
        filters.extend(entity_filters)
        filters.extend({"field_id": f"{fact.ref}.{measure}", "op": item["op"], "value": item["value"]} for item in slots.comparisons)
        if slots.in_values:
            if not dimensions:
                return [], [], None, None, "unresolved_ambiguity"
            values = list(slots.in_values)
            filters.append({
                "field_id": dimensions[0]["field_id"],
                "op": "eq" if len(values) == 1 else "in",
                "value": values[0] if len(values) == 1 else values,
            })
        return dimensions, joins, dim_grain, canonical_filter, None

    def _resolve_time_and_currency(
        self,
        question: str,
        fact: Table,
        metric: dict[str, Any],
        slots: SemanticRequest,
        dim_grain: str | None,
        snapshot: dict[str, Any] | None,
        currency_field: str,
        filters: list[dict[str, Any]],
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None, str | None]:
        window, time_reason = self._time_window(
            question, fact.ref, slots.time_phrases,
            snapshot_date=str(snapshot.get("value") or "") if snapshot else None,
        )
        if time_reason:
            return None, None, None, time_reason
        grain = slots.time_bucket_grain or dim_grain
        bucket = None
        if grain:
            bucket, bucket_reason = self._time_bucket(fact.ref, grain)
            if bucket_reason:
                return None, None, None, bucket_reason
        agg_name = str(metric.get("aggregation") or "").casefold()
        if agg_name in {"count", "count_distinct"}:
            return window, bucket, {"mode": "none"}, None
        currency, currency_filter = self._currency(question, fact, currency_field or None, slots.currency_codes)
        if currency_filter:
            filters.append(currency_filter)
        if currency is None and (any(c.name.casefold() == "currency" for c in fact.columns) or currency_field):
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

    def _value_dimensions(self, slots: SemanticRequest) -> list[dict[str, Any]]:
        found = []
        for ident in slots.dimension_ids:
            dim = self.dimensions_by_id.get(ident)
            if dim and not dim.get("time_role") and not dim.get("snapshot_role"):
                found.append(dim)
        return found

    def _label_value_dimensions(self, slots: SemanticRequest) -> list[dict[str, Any]]:
        """声明了 label_column 的角色维：同一主体可能有多条记录，取值要用户指明。"""
        return [
            dim for dim in self._value_dimensions(slots)
            if str(dim.get("label_column") or "").strip()
        ]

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

    def _filter_foreign_identifiers(self, values: tuple[str, ...], slots: SemanticRequest) -> tuple[str, ...]:
        columns = {
            str(dim.get("field") or "").rsplit(".", 1)[-1]
            for dim in self._value_dimensions(slots)
        }
        kept = []
        for value in values:
            bound = self._identifier_column(str(value))
            if bound and bound not in columns:
                continue
            kept.append(str(value))
        return tuple(dict.fromkeys(kept))

    def _without_foreign_identifiers(self, slots: SemanticRequest) -> SemanticRequest:
        """已经绑到别的列上的编号，不能再当这个维的过滤值。"""
        unique = self._filter_foreign_identifiers(slots.in_values, slots)
        if unique == slots.in_values:
            return slots
        return replace(slots, in_values=unique)

    def _unknown_value_clarification(
        self,
        slots: SemanticRequest,
        *,
        extra_values: tuple[str, ...] = (),
    ) -> dict[str, Any] | None:
        """过滤值（或问句见证取值）不在这一列的取值里就问，不把对不上的值写进 WHERE。"""
        template = str(self.pcfg.get("unknown_value_question") or "").strip()
        dims = self._value_dimensions(slots)
        check_values = tuple(dict.fromkeys([*slots.in_values, *extra_values]))
        if not template or not check_values or len(dims) != 1:
            return None
        dim = dims[0]
        limit = int((self.config.get("ontology_profile") or {}).get("max_distinct_labels") or 6)
        found = self._value_lookup(str(dim.get("field") or ""), check_values, limit)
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
                "as_of": self._as_of_date(),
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
        fact_columns = {item.name for item in fact.columns}
        projection = [name for name in self._attribute_columns(question, canonical) if name in fact_columns]
        if column not in projection:
            projection.insert(0, column)
        validity, label = self._mapping_validity_and_label(canonical, fact, projection)
        cap = int(self.pcfg.get("identity_lookup_limit") or self.pcfg["point_lookup_limit"])
        if validity is None or cap < 1:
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
        validity, label = (None, None)
        if canonical is not None and fact.ref == str(canonical.get("mapping_table") or ""):
            validity, label = self._mapping_validity_and_label(canonical, fact, projection)
        currency, _ = self._currency("", fact)
        plan = QueryPlan.from_json({
            "version": int(self.config.get("query_plan", {}).get("schema_version", 1)),
            "source_id": fact.system_id,
            "query_mode": "point_lookup",
            "fact": {"model_id": fact.ref, "grain": fact.grain},
            "joins": [],
            "metrics": [],
            "dimensions": [],
            "filters": [{"field_id": f"{fact.ref}.{entity['column']}", "op": "eq", "value": entity["value"]}],
            "time": None,
            "currency_policy": currency,
            "resolved_slots": {},
            "ambiguity_status": "not_applicable",
            "limit": int(self.pcfg["point_lookup_limit"]),
            "projection": projection,
            "validity": validity,
            "label": label,
        })
        detail, detail_reason = self._detail_sub_plan(question, fact, entity, active_request=active_request)
        if detail_reason:
            return None, detail_reason
        if detail is not None:
            plan = QueryPlan.from_json({**plan.to_json(), "query_mode": "master_detail", "detail": detail.to_json()})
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
            return None, None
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
        fields = self._time_role_fields(fact_ref)
        if len(fields) != 1:
            return None, "time_policy_required"
        return {"field_id": fields[0], "grain": grain.casefold()}, None

    def _metric_from_candidates(self, inspected: dict[str, Any], slots: SemanticRequest) -> dict[str, Any] | None:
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
        time_phrases: tuple[str, ...] = (),
    ) -> tuple[dict[str, Any] | None, str | None]:
        """头寸类指标：问句（或模型 time_phrases）里必须恰好一个快照日，写成等值过滤。"""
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
        if not dates and time_phrases:
            dates = list(dict.fromkeys(re.findall(pattern, " ".join(time_phrases))))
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
                    if canonical is not None and str(canonical.get("canonical_key") or "").rpartition(".")[0] == table and canonical_filter is None:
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
        *,
        snapshot_date: str | None = None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """配置里的时间短语（如「去年」）→ 闭开区间。支持模型提交的年份或已消费的快照日。"""
        if snapshot_date and phrases and all(str(item).strip() == snapshot_date for item in phrases):
            return None, None
        source = " ".join(str(item) for item in phrases) if phrases else (question or "")
        hits = matched_time_phrases(source, self.config)
        if phrases and not hits and len(phrases) == 1:
            year = self._phrase_year(phrases[0])
            if year is not None:
                hits = (phrases[0],)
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
        fields = self._time_role_fields(fact_ref)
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
        *,
        active_request: SemanticRequest | None = None,
    ) -> PlanningResult | None:
        """问句里恰好两个认证指标的别名，且没有「加起来」这类定义短语：各做一份计划。"""
        cfg = _slot_config(self.config)
        usable = [item for item in self.catalog.ontology.get("metrics", []) if not _is_candidate(item)]
        exact, _fuzzy = _partition_hits((question or "").casefold(), usable, cfg)
        ids = _without_nested_aliases(question, usable, tuple(dict.fromkeys(exact)))
        if len(ids) != 2:
            return None
        if active_request is not None and active_request.metric_ids and active_request.metric_id not in ids:
            return None
        base = self._paired_base_slots(question, active_request)
        parts, ran, reasons, all_ok = [], [], [], True
        for metric_id in ids:
            part_entry, ran_entry, failure = self._run_paired_part(
                question, inspected, base, metric_id, execute, active_request,
            )
            parts.append(part_entry)
            if ran_entry is not None:
                ran.append(ran_entry)
            if failure is not None:
                all_ok = False
                reasons.append(f"{metric_id}:{failure}")
        comparison = build_comparison(question, self.config, ran) if all_ok and ran else None
        execution_out = None
        if execute and all_ok and ran:
            execution_out = {
                "ok": True, "parts": ran, "comparison": comparison, "rows": [], "columns": [],
                "row_count": sum(int(item.get("row_count") or 0) for item in ran), "issues": [],
            }
        return PlanningResult(
            question, inspected, "execute" if all_ok else "refused", "ready" if all_ok else ",".join(reasons),
            None, None, all_ok, execution_out, session, replace(base, metric_ids=ids), None, tuple(parts),
        )

    def _paired_base_slots(self, question: str, active_request: SemanticRequest | None) -> SemanticRequest:
        base = extract_slots(question, self.catalog.ontology, self.config)
        if active_request is not None:
            base = replace(
                base,
                time_phrases=active_request.time_phrases or base.time_phrases,
                currency_codes=active_request.currency_codes or base.currency_codes,
                comparisons=active_request.comparisons or base.comparisons,
                top_n=active_request.top_n if active_request.top_n is not None else base.top_n,
                time_bucket_grain=active_request.time_bucket_grain or base.time_bucket_grain,
            )
        kept = tuple(
            ident for ident in base.dimension_ids
            if (self.dimensions_by_id.get(ident) or {}).get("time_role")
            or (self.dimensions_by_id.get(ident) or {}).get("snapshot_role")
        )
        return replace(base, dimension_ids=kept, in_values=()) if len(kept) != len(base.dimension_ids) else base

    def _run_paired_part(
        self,
        question: str,
        inspected: dict[str, Any],
        base: SemanticRequest,
        metric_id: str,
        execute: bool,
        active_request: SemanticRequest | None,
    ) -> tuple[dict[str, Any], dict[str, Any] | None, str | None]:
        built, reason = self._build(
            question, inspected, replace(base, metric_ids=(metric_id,)),
            active_request=active_request,
        )
        validation = self.validator.validate(built) if built is not None else None
        valid = built is not None and validation is not None and validation.valid
        failure = reason if built is None else ",".join(validation.reasons)
        execution = self.executor.execute(built) if valid and execute else None
        if not valid or (execution is not None and not execution.get("ok")):
            if execution is not None and not execution.get("ok"):
                failure = ",".join(str(item) for item in execution.get("issues") or ["execution_failed"])
            part_failure: str | None = failure
        else:
            part_failure = None
        ran_entry = None
        if execution is not None:
            ran_entry = {
                "metric_id": metric_id,
                "ok": bool(execution.get("ok")),
                "columns": list(execution.get("columns") or []),
                "rows": [list(row) for row in execution.get("rows") or []],
                "row_count": int(execution.get("row_count") or 0),
                "sql": execution.get("sql"),
                "issues": list(execution.get("issues") or []),
            }
        part_entry = {"metric_id": metric_id, "reason": "ready" if valid else failure, "plan": built}
        return part_entry, ran_entry, part_failure

    def _phrase_year(self, text: str) -> int | None:
        raw = str(text or "").strip()
        if re.fullmatch(r"\d{4}", raw):
            return int(raw)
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
            if resolve_identifier_table(item) == fact.ref and str(item.get("column") or "") == column:
                return True
        return False
