# 规划器：会话状态机、槽位准入、澄清调度与双指标编排；
# 聚合/组合与点查/抽样/主从编译已分别下沉至 aggregate_compiler 与 lookup_compiler。
from __future__ import annotations
from dataclasses import replace
from typing import Any, Callable
from ..catalog import Catalog, merge_lexical_legacy
from ..retrieve.ambiguity import metric_option_labels, term_in_question
from ..retrieve.linking import EntityMatch
from ..retrieve.preflight import Preflight
from ..retrieve.retrieval import Candidate
from .aggregate_compiler import AggregatePlanCompiler
from .executor import QueryExecutor
from .lookup_compiler import (
    LookupPlanCompiler, PlanningResult, _row_sample_config,
    _without_nested_aliases, build_comparison, format_expired_caveat, question_has_phrase,
)
from .plan_gen import PlanGenerator
from .plan_types import QueryPlan, QueryPlanValidation
from .queryplan import QueryPlanValidator
from .semantic import SemanticRequest
from .slots import (
    SessionState, _best_alias_hit, _is_candidate, _partition_hits,
    _slot_config, _term_evidence_score, apply_session_slots,
    clarification_kind_key, extract_slots, fold_text,
    is_abandon, merge_clarification_answer,
    normalize_dimension_values, record_clarification_choice,
)


class QueryPlanner:
    """预检结果 → 一份有界 QueryPlan，或拒绝/澄清。不写 SQL。"""

    def __init__(
        self,
        catalog: Catalog,
        config: dict[str, Any] | None = None,
        *,
        preflight: Preflight | None = None,
        value_lookup: Callable[[str, tuple[str, ...], int], tuple[list[str], list[str]] | None] | None = None,
        connector_for: Callable[[Any], Any] | None = None,
    ):
        self.catalog = catalog
        self.config = merge_lexical_legacy(config)
        self.pcfg = self.config.get("planner", {})
        self.preflight = preflight or Preflight(catalog, self.config, connector_for=connector_for)
        self.validator = QueryPlanValidator(catalog, self.config)
        self.executor = QueryExecutor(catalog, self.config, connector_for=connector_for)
        self._value_lookup = value_lookup or self.executor.lookup_values
        self.tables = {t.ref: t for t in catalog.tables}
        self.metrics_by_id = {str(m.get("id") or ""): m for m in catalog.ontology.get("metrics", []) if m.get("id")}
        self.dimensions_by_id = {str(d.get("id") or ""): d for d in catalog.ontology.get("dimensions", []) if d.get("id")}
        # JOIN 只从这里要，不要在 _aggregate_plan 里手写边。
        self.generator = PlanGenerator(catalog, self.config)
        self._row_sample = _row_sample_config(self.config)
        self._agg = AggregatePlanCompiler(
            catalog=catalog,
            config=self.config,
            pcfg=self.pcfg,
            tables=self.tables,
            metrics_by_id=self.metrics_by_id,
            dimensions_by_id=self.dimensions_by_id,
            generator=self.generator,
            entity_resolver=lambda *a, **kw: self.executor.resolve_entity_key(*a, **kw),
        )
        self._lookup = LookupPlanCompiler(
            catalog=catalog,
            config=self.config,
            pcfg=self.pcfg,
            tables=self.tables,
            metrics_by_id=self.metrics_by_id,
            dimensions_by_id=self.dimensions_by_id,
            row_sample=self._row_sample,
            value_lookup=self._value_lookup,
            aggregate=self._agg,
        )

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
            result = self._resume(question, session, request=request)
            if result is not None:
                return result
            question = session.working_question()
            request = replace(request, question=question) if request is not None else None
        else:
            session.reset_for_new_question(question)

        return self._plan_question(
            question, session, execute, slots, request,
            cached_systems=cached_systems,
            cached_candidates=cached_candidates,
            cached_matches=cached_matches,
        )

    def _resume(
        self,
        answer: str,
        session: SessionState,
        *,
        request: SemanticRequest | None = None,
    ) -> PlanningResult | None:
        """澄清回答：放弃则关会话；无法匹配选项则继续问；匹配则返回 None 让 _plan_question 重跑。"""
        if is_abandon(answer, self.config):
            session.closed = True
            session.pending_clarification = None
            return PlanningResult(answer, {}, "closed", "clarification abandoned", session=session)
        pending = session.pending_clarification or {}
        chosen = merge_clarification_answer(answer, pending, self.catalog.ontology, self.config)
        if chosen is None and (answer or "").strip() and request is not None:
            kind = clarification_kind_key(pending)
            options = {str(item) for item in pending.get("options") or []}
            # 角色澄清（dimension_role）严禁模型代选，只认 merge_clarification_answer 匹配到的用户明示回答；
            # 口径澄清（metric）仅在用户回复本身与所选指标别名/描述有正相关证据时才采纳，防止「随便」等敷衍回复被代选。
            if kind == "metric" and request.metric_id and request.metric_id in options:
                metric = self.metrics_by_id.get(request.metric_id)
                if metric is not None and self._metric_evidence_score(answer, metric) > 0.0:
                    chosen = request.metric_id
        if chosen is None:
            inspected = self.preflight.inspect(session.working_question() or session.original_question)
            plan = self._lookup._unresolved_plan(session.original_question, inspected)
            validation = self.validator.validate(plan) if plan else None
            return PlanningResult(
                answer, inspected, "clarify",
                str(pending.get("question") or "clarification required"),
                plan, validation, False, None, session,
            )
        record_clarification_choice(session, chosen, answer)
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
        min_clarify = float((self.config.get("query_plan") or {}).get("clarify_min_table_score", 0.5))
        has_model_slots = active_request is not None and (
            bool(active_request.metric_ids or active_request.dimension_ids or active_request.dimension_filters or active_request.entity_values)
            or bool(cached_candidates and float(getattr(cached_candidates[0], "score", 0.0)) >= min_clarify)
        )
        inspected = self.preflight.inspect(
            question,
            cached_systems=cached_systems,
            cached_candidates=cached_candidates,
            cached_matches=cached_matches,
            allow_unclassified=has_model_slots,
        )
        route_intent = str((inspected.get("route") or {}).get("intent") or inspected.get("decision") or "")
        if route_intent not in {"data_query", "data_exploration"} and not (route_intent == "needs_classification" and has_model_slots):
            return PlanningResult(question, inspected, route_intent or "refused", route_intent or "refused", session=session)
        if active_request is not None and active_request.source == "model" and active_request.in_values:
            return PlanningResult(
                question, inspected, "refused", "dimension_filter_required",
                session=session, request=active_request,
            )
        if active_request is None:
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
            guided = self._postbuild_clarify(
                question, inspected, proposal, session,
                has_discovered=(cached_candidates is not None),
            )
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
            proposal, witness_values, model_metric_dropped = self._prepare_model_request(request, inspected, session=session)
        else:
            proposal, witness_values, model_metric_dropped = self._proposal(question, slots), (), None
        proposal = self._apply_session_slots(proposal, session)
        proposal = normalize_dimension_values(proposal, self.dimensions_by_id, self.config)
        proposal = self._lookup._without_foreign_identifiers(proposal)
        witness_values = self._lookup._filter_foreign_identifiers(witness_values, proposal)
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
            plan = self._lookup._unresolved_plan(question, inspected, proposal)
            session.pending_clarification = clarification
            session.partial_plan = plan.to_json() if plan else None
            validation = self.validator.validate(plan) if plan else None
            return PlanningResult(
                question, inspected, "clarify",
                str(clarification.get("question") or "clarification required"),
                plan, validation, False, None, session, proposal,
            )
        if len(proposal.metric_ids) == 1:
            metric = self.metrics_by_id.get(proposal.metric_ids[0])
            if (
                metric is not None
                and self._agg._named_parent_fanout(question, str(metric.get("model") or ""))
                and not self._lookup._should_route_metric_to_master_detail(question, inspected, metric, proposal)
            ):
                return PlanningResult(
                    question, inspected, "refused", "fanout_risk",
                    session=session, slots=proposal,
                )
        has_entity = any(int(e.get("rows") or 0) >= 1 for e in inspected.get("resolved_entities") or [])
        unknown = (
            self._lookup._unknown_value_clarification(proposal, extra_values=missing_witness)
            if (proposal.metric_ids or has_entity or proposal.dimension_filters or (len(proposal.dimension_ids) == 1 and proposal.in_values))
            else None
        )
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
        *,
        has_discovered: bool = True,
    ) -> PlanningResult | None:
        valued = self._lookup._dimension_value_clarification(proposal, inspected)
        if valued is not None:
            session.pending_clarification = valued
            return PlanningResult(
                question, inspected, "clarify", str(valued["question"]),
                session=session, slots=proposal,
            )
        return self._metric_guidance(
            question, session, inspected=inspected, proposal=proposal, has_discovered=has_discovered,
        )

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
            identity = self._lookup._identity_lookup_plan(question, inspected)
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
        """把澄清选定的指标/维角色与对应被澄清值写回请求。"""
        return apply_session_slots(slots, session)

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
            if len(slots.metric_ids) != 1:
                return False
            mid = str(slots.metric_ids[0])
            metric = self.metrics_by_id.get(mid) or {}
            if mid not in options:
                # 跨系统共存防串扰：其他系统的专有认证指标若在问句中有比歧义词更具体的精确别名（如「社团收入」vs「收入」），
                # 不被无关系统的通用词歧义 case 跨库误拦。
                term = str(clarification.get("term") or "").strip().casefold()
                qfold = (question or "").casefold()
                opt_systems = {
                    str((self.metrics_by_id.get(opt) or {}).get("model") or "").split(".", 1)[0]
                    for opt in options
                }
                metric_sys = str(metric.get("model") or "").split(".", 1)[0]
                if metric_sys and metric_sys not in opt_systems:
                    aliases = [str(a).casefold() for a in (metric.get("aliases") or []) if a]
                    if any(a in qfold and len(a) > len(term) for a in aliases):
                        return True
                return False
            # ngram 撞名不算证据：口径澄清只认问句里精确出现的别名。
            # 歧义词本身（如「合同金额」）不算用户已经选定某一个候选指标。
            if not self._metric_alias_in_question(question, metric):
                return False
            return self._disambiguating_term_present(question, clarification, mid)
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
        if slots.source != "model" and question_has_phrase(question, self.config, "list_phrases"):
            return self._lookup._row_sample_plan(question, inspected, slots, active_request=active_request)
        metric, metric_reason = self._resolve_build_metric(question, inspected, slots)
        if metric_reason:
            return None, metric_reason
        if metric is not None:
            mismatch = self._lookup._system_mismatch(str(metric.get("model") or ""), active_request)
            if mismatch:
                return None, mismatch
            if metric.get("composition"):
                return self._agg._composite_plan(question, inspected, metric, slots)
            if self._lookup._should_route_metric_to_master_detail(question, inspected, metric, slots):
                return self._lookup._point_lookup_plan(question, inspected, active_request=active_request)
            return self._agg._aggregate_plan(question, inspected, metric, slots)
        if self._lookup._wants_row_sample(question, slots):
            return self._lookup._row_sample_plan(question, inspected, slots, active_request=active_request)
        if model_metric_dropped:
            dropped_metric = self.metrics_by_id.get(model_metric_dropped)
            if dropped_metric and self._lookup._should_route_metric_to_master_detail(question, inspected, dropped_metric, slots):
                return self._lookup._point_lookup_plan(question, inspected, active_request=active_request)
            return None, "insufficient_evidence"
        chosen_value = str(session.resolved_choices.get("dimension_value") or "") if session else ""
        if chosen_value:
            valued = self._lookup._dimension_value_plan(question, chosen_value, slots, active_request=active_request)
            if valued is not None:
                session.resolved_choices.pop("dimension_value", None)
                return valued, "ready"
        built, reason = self._lookup._point_lookup_plan(question, inspected, active_request=active_request)
        if built is None and reason == "insufficient_evidence" and (slots.dimension_ids or slots.dimension_filters):
            return self._lookup._dimension_listing_plan(question, slots, active_request=active_request)
        return built, reason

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
        if slots.source != "model" and question_has_phrase(question, self.config, "count_phrases") and (metric is not None or not slots.dimension_ids):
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
        """诊断分：评估模型提交的指标与问句之间的业务主体证据（剥离通用聚合后缀，避免「银行交易总额」误撞「贷款总额」）。"""
        mid = str(metric.get("id") or "").strip()
        if mid and mid.casefold() in (question or "").casefold():
            return 1.0
        aliases = [str(alias) for alias in metric.get("aliases") or [] if alias]
        score = _term_evidence_score(
            question,
            aliases,
            [str(metric.get("display_name") or ""), str(metric.get("grain") or "")],
            self.config,
            strip_generic=True,
        )
        if 0.0 < score < 0.7 and str(metric.get("aggregation") or "").casefold() in {"count", "count_distinct"} and question_has_phrase(question, self.config, "count_phrases"):
            return 0.7
        return score

    def _is_shadowed_by_unmodeled_table(
        self,
        metric: dict[str, Any],
        inspected: dict[str, Any],
        request: SemanticRequest | None = None,
    ) -> bool:
        """同系统未建模表影子拦截：若同系统内某张无任何认证指标、且非本请求已选维度表的表在检索分上显著高于所选指标表，说明问句指向未建模业务对象。"""
        model_ref = str(metric.get("model") or "")
        if "." not in model_ref:
            return False
        sys_id = model_ref.split(".", 1)[0]
        modeled_tables = {
            str(m.get("model") or "")
            for m in self.catalog.ontology.get("metrics", [])
            if not _is_candidate(m) and m.get("model")
        }
        if request is not None:
            req_dim_ids = list(request.dimension_ids) + [
                str(df.get("dimension_id") or "")
                for df in request.dimension_filters
                if isinstance(df, dict)
            ]
            for did in req_dim_ids:
                dim = self.dimensions_by_id.get(did)
                if dim and dim.get("field"):
                    modeled_tables.add(str(dim["field"]).rpartition(".")[0])
        cand_scores = {
            str(item.get("table") or ""): float(item.get("score") or 0.0)
            for item in (inspected.get("candidate_tables") or [])
            if item.get("table")
        }
        chosen_score = cand_scores.get(model_ref, 0.0)
        for tref, tscore in cand_scores.items():
            if not tref.startswith(f"{sys_id}.") or tref == model_ref or tref in modeled_tables:
                continue
            if tscore > chosen_score + 0.05:
                return True
        return False

    def _prepare_model_request(
        self,
        request: SemanticRequest,
        inspected: dict[str, Any],
        *,
        session: SessionState | None = None,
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
                # B13 零证据闸 + 未建模表影子拦截：实体单号问句要求达到配置 ngram 阈值；
                # 一般语义改写阻断业务主体零证据（0.0）或同系统未建模表显著更匹配的偷换套用；
                # 若该指标已在本会话前序轮次执行过（多轮追问下钻/切维/加过滤），会话连续性本身构成合法证据。
                min_score = cfg["min_metric_ngram_overlap"] if has_entity else 0.0
                shadowed = (score < 1.0) and self._is_shadowed_by_unmodeled_table(metric, inspected, request=request)
                inherited = (
                    session is not None
                    and not has_entity
                    and bool(request.metric_id)
                    and request.metric_id in session.recent_metric_ids()
                )
                blocked = (score < min_score) if has_entity else ((score <= 0.0 and not inherited) or shadowed)
                if blocked:
                    metric_ids = ()
                    dropped = request.metric_id

        # 模型提交的维度不再用词法零证据闸静默删除；不可达维度由聚合编译器明确报错并喂回 allowed_dimensions。
        dimension_ids = request.dimension_ids

        # 约束信号（审批/纯窗口函数等未建模概念）是安全闸；grain/top_n 在模型显式提供时放行，
        # 同比/环比等跨期比较仅在模型拆解为显式单期 time_phrases 查询时放行（随后由 compare_results 确定性计算）。
        unmatched = [
            item for item in lexical.unmatched_constraints
            if not (item == "time_bucket" and request.time_bucket_grain)
            and not (item == "top_n" and request.top_n is not None)
            and not (item == "window" and bool(request.time_phrases))
        ]
        # 模型路径直接采用 SemanticRequest.time_bucket_grain，不再用词法「趋势=按月」强塞分桶。
        grain = request.time_bucket_grain

        # 模型路径不再用词法 _in_values 见证值否决模型请求。
        witness: tuple[str, ...] = ()
        normalized = replace(
            request,
            metric_ids=metric_ids,
            dimension_ids=dimension_ids,
            time_bucket_grain=grain,
            comparisons=request.comparisons or lexical.comparisons,
            extracted_constraints=lexical.extracted_constraints,
            unmatched_constraints=tuple(dict.fromkeys(unmatched)),
            source="model",
        )
        return normalized, witness, dropped

    def _metric_guidance(
        self,
        question: str,
        session: SessionState,
        *,
        inspected: dict[str, Any] | None = None,
        proposal: SemanticRequest | None = None,
        has_discovered: bool = True,
    ) -> PlanningResult | None:
        """问句沾上多个认证指标、或已看目录后仍宽泛命中多指标业务表时，给出选项反问。
        若模型已提交 dimension_ids/in_values/entity_values/top_n 或尚未调 discover_schema，绝不强拉去选指标。"""
        if proposal is not None and (
            proposal.dimension_ids or proposal.dimension_filters or proposal.in_values or proposal.entity_values or proposal.top_n is not None
        ):
            return None
        cfg = _slot_config(self.config)
        usable = [item for item in self.catalog.ontology.get("metrics", []) if not _is_candidate(item)]
        exact, fuzzy = _partition_hits(fold_text(question or "", self.config).casefold(), usable, cfg)
        ids = list(dict.fromkeys([*exact, *fuzzy]))
        allow_table_guidance = (proposal is None or proposal.source != "model" or has_discovered)
        if len(ids) < 2 and cfg["alias_match"] != "exact" and inspected and allow_table_guidance:
            has_entity = any(int(e.get("rows") or 0) >= 1 for e in inspected.get("resolved_entities") or [])
            if not has_entity:
                qcfg = self.config.get("query_plan") or {}
                min_score = float(qcfg.get("clarify_min_table_score", 0.5))
                cap = max(2, int(qcfg.get("clarify_max_options", 4)))
                top_tables = inspected.get("candidate_tables") or []
                if top_tables and float(top_tables[0].get("score") or 0.0) >= min_score:
                    top_ref = str(top_tables[0].get("table") or "")
                    ids = [str(m["id"]) for m in usable if str(m.get("model") or "") == top_ref and m.get("id")][:cap]
                    if len(ids) < 2 and "." in top_ref:
                        top_sys = top_ref.split(".", 1)[0]
                        sys_refs = {str(t.get("table") or "") for t in top_tables[:4] if str(t.get("table") or "").startswith(f"{top_sys}.")}
                        ids = [str(m["id"]) for m in usable if str(m.get("model") or "") in sys_refs and m.get("id")][:cap]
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
            question, inspected or {}, "clarify", clarification["question"],
            None, None, False, None, session,
        )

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
        if session.resolved_choices.get("metric"):
            return None
        # 模型已显式提交过滤条件或分组维时绝不劫持进双指标合单，防止静默丢弃 WHERE/GROUP BY。
        if active_request is not None and (active_request.dimension_filters or active_request.dimension_ids):
            return None
        cfg = _slot_config(self.config)
        usable = [item for item in self.catalog.ontology.get("metrics", []) if not _is_candidate(item)]
        metric_alias_set = {
            fold_text(str(a).strip(), self.config).casefold()
            for item in usable
            for a in (item.get("aliases") or [])
            if str(a or "").strip()
        }
        masked_q = fold_text(question or "", self.config).casefold()
        value_labels = sorted(
            {
                fold_text(str(lbl).strip(), self.config).casefold()
                for dim in self.catalog.ontology.get("dimensions", [])
                if isinstance(dim.get("value_labels"), dict)
                for lbls in dim["value_labels"].values()
                if isinstance(lbls, list)
                for lbl in lbls
                if len(str(lbl or "").strip()) >= 2
            },
            key=len,
            reverse=True,
        )
        for lbl in value_labels:
            if lbl not in metric_alias_set and lbl in masked_q:
                masked_q = masked_q.replace(lbl, " ")
        exact, _fuzzy = _partition_hits(masked_q, usable, cfg)
        ids = _without_nested_aliases(masked_q, usable, tuple(dict.fromkeys(exact)))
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
        self, question: str, inspected: dict[str, Any], base: SemanticRequest,
        metric_id: str, execute: bool, active_request: SemanticRequest | None,
    ) -> tuple[dict[str, Any], dict[str, Any] | None, str | None]:
        built, reason = self._build(question, inspected, replace(base, metric_ids=(metric_id,)), active_request=active_request)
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
                "metric_id": metric_id, "ok": bool(execution.get("ok")),
                "columns": list(execution.get("columns") or []), "rows": [list(row) for row in execution.get("rows") or []],
                "row_count": int(execution.get("row_count") or 0), "sql": execution.get("sql"),
                "issues": list(execution.get("issues") or []),
            }
        return {"metric_id": metric_id, "reason": "ready" if valid else failure, "plan": built}, ran_entry, part_failure
