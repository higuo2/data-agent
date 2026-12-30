# 规划器：会话状态机、槽位准入、澄清调度与双指标编排；
# 聚合/组合与点查/抽样/主从编译已分别下沉至 aggregate_compiler 与 lookup_compiler。
from __future__ import annotations
from dataclasses import replace
from typing import Any, Callable
from ..catalog import Catalog
from ..retrieve.ambiguity import lexical_form, metric_option_labels, term_in_question
from ..retrieve.linking import EntityMatch
from ..retrieve.preflight import Preflight
from ..retrieve.retrieval import Candidate
from .aggregate_compiler import AggregatePlanCompiler
from .executor import QueryExecutor
from .lookup_compiler import (
    LookupPlanCompiler, PlanningResult, _row_sample_config,
    _without_nested_aliases, question_has_phrase,
)
from .plan_gen import PlanGenerator
from .plan_types import QueryPlan, format_expired_caveat
from .queryplan import QueryPlanValidator
from .semantic import SemanticRequest
from .slots import (
    SessionState, _best_alias_hit, _is_candidate, _partition_hits,
    _slot_config, _term_evidence_score, apply_session_slots,
    clarification_kind_key, explicit_metric_choice,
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
        self.config = config or {}
        self.pcfg = self.config.get("planner", {})
        self.preflight = preflight or Preflight(catalog, self.config, connector_for=connector_for)
        self.validator = QueryPlanValidator(catalog, self.config)
        self.executor = QueryExecutor(catalog, self.config, connector_for=connector_for)
        self._value_lookup = value_lookup or self.executor.lookup_values
        self.tables = {t.ref: t for t in catalog.tables}
        self.metrics_by_id = {str(m.get("id") or ""): m for m in catalog.ontology.get("metrics", []) if m.get("id")}
        self.dimensions_by_id = {str(d.get("id") or ""): d for d in catalog.ontology.get("dimensions", []) if d.get("id")}
        # JOIN 只从这里要，不要在 _aggregate_plan 里手写边。
        self.metric_choices = {
            mid: case for case in catalog.ontology.get("ambiguity_cases", [])
            for mid in case.get("metric_choices", {})
        }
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
        user_text: str | None = None,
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
            resume_answer = user_text if (user_text is not None and user_text.strip()) else question
            result = self._resume(resume_answer, session, request=request)
            if result is not None:
                return result
            question = session.working_question()
            if request is None and slots is None and session.semantic_request:
                request = SemanticRequest.from_json(session.semantic_request)
            request = replace(request, question=question) if request is not None else None
        else:
            session.reset_for_new_question(user_text if (user_text is not None and user_text.strip()) else question)

        return self._plan_question(
            question, session, execute, slots, request, user_text=user_text,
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
        if chosen is None and not pending.get("metric_choices") and (answer or "").strip() and request is not None:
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
        user_text: str | None = None,
        cached_systems: list[dict[str, Any]] | None = None,
        cached_candidates: list[Candidate] | None = None,
        cached_matches: list[EntityMatch] | None = None,
    ) -> PlanningResult:
        # 路由 → 语义请求准入 → 澄清/红线 → 组计划 → 校验（可选执行）。单轨模型路径，无词法猜槽。
        if request is not None:
            active_request = request if request.question else replace(request, question=question)
        elif slots is not None:
            raw_req = slots if isinstance(slots, SemanticRequest) else SemanticRequest.from_json(slots, default_source="injected")
            active_request = raw_req if raw_req.question else replace(raw_req, question=question)
        else:
            active_request = SemanticRequest(question=question, source="model")
        auth_text = user_text if (user_text is not None and user_text.strip()) else question
        inspected = self.preflight.inspect(
            question,
            cached_systems=cached_systems,
            cached_candidates=cached_candidates,
            cached_matches=cached_matches,
        )
        # Monotonic safety floor: a rewritten submit_semantic_query(question=...)
        # must never erase a dimension_role collision or FX policy trigger present
        # in the authentic user utterance.
        if auth_text != question and not inspected.get("clarification"):
            user_clar = self.preflight.ambiguity.detect(auth_text)
            if user_clar and clarification_kind_key(user_clar) == "dimension_role":
                inspected = dict(inspected, clarification=user_clar, decision="clarify")
        preflight_decision = str(inspected.get("decision") or "")
        if preflight_decision in {"unsafe", "unsupported"}:
            return PlanningResult(
                question, inspected, preflight_decision,
                str(inspected.get("reason") or preflight_decision), session=session,
            )
        if active_request.in_values:
            return PlanningResult(
                question, inspected, "refused", "dimension_filter_required",
                session=session, request=active_request,
            )
        # 财务汇率安全红线闸（非业务路由）：要求折算/兑换币种且无汇率口径时强制反问，绝不静默换算。
        if question_has_phrase(question, self.config, "fx_phrases") or question_has_phrase(auth_text, self.config, "fx_phrases"):
            text = str(self.pcfg.get("fx_question") or "").strip()
            if not text:
                return PlanningResult(question, inspected, "refused", "fx_policy_required", session=session)
            session.pending_clarification = {"kind": "fx_policy", "question": text, "options": []}
            return PlanningResult(question, inspected, "clarify", text, session=session)
        # Scope the conflict to the requested metrics, never to a global word.
        # A rewritten tool query is not user confirmation.
        for mid in active_request.metric_ids:
            case = self.metric_choices.get(mid)
            if not case:
                continue
            choices = case["metric_choices"]
            resolved = session.resolved_choices.get("metric")
            if resolved in choices:
                continue
            selected = explicit_metric_choice(user_text if user_text is not None else question, choices)
            if selected == mid:
                continue
            if len(active_request.metric_ids) > 1:
                return PlanningResult(question, inspected, "refused", "ambiguous_multi_metric", session=session)
            labels = [{"id": key, "label": names[0]} for key, names in choices.items()]
            prompt = str(self.config["clarification"]["metric_question"]).format(term=case["term"])
            prompt += " " + " / ".join(item["label"] for item in labels)
            pending = {"kind": "metric", "options": list(choices), "option_labels": labels,
                       "metric_choices": choices, "question": prompt, "term": case["term"]}
            session.pending_clarification = pending
            session.semantic_request = active_request.to_json()
            inspected = dict(inspected, clarification=pending, decision="clarify")
            return PlanningResult(question, inspected, "clarify", prompt, session=session, request=active_request)
        if active_request.entity_values:
            allowed = set(active_request.entity_values)
            inspected = dict(inspected)
            inspected["resolved_entities"] = [
                item for item in inspected.get("resolved_entities") or []
                if str(item.get("value") or "") in allowed
            ]
            verified = {str(e["value"]) for e in inspected["resolved_entities"] if int(e.get("rows") or 0) > 0}
            if allowed - verified:
                # Unresolved identifiers must never degrade to a broader read.
                return PlanningResult(question, inspected, "refused", "unresolved_entity",
                                      session=session, request=active_request)
        else:
            inspected, missing_declared = self._preserve_declared_identifiers(auth_text, inspected)
            if missing_declared:
                return PlanningResult(question, inspected, "refused", "unresolved_entity",
                                      session=session, request=active_request)
        paired = self._paired_metrics(question, inspected, session, execute, active_request=active_request)
        if paired is not None:
            return paired
        proposal, missing_witness, model_metric_dropped = self._normalize_plan_inputs(
            question, inspected, session, active_request,
        )
        clarify_result = self._prebuild_clarify(question, inspected, proposal, session, missing_witness, auth_text=auth_text)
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
            active_request=active_request, model_metric_dropped=model_metric_dropped, auth_text=auth_text,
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
        request: SemanticRequest,
    ) -> tuple[SemanticRequest, tuple[str, ...], str | None]:
        proposal, witness_values, model_metric_dropped = self._prepare_model_request(request, inspected, session=session)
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
        *,
        auth_text: str = "",
    ) -> PlanningResult | None:
        clarification = inspected.get("clarification")
        if clarification and not self._clarification_satisfied(clarification, session, proposal, auth_text or question):
            plan = self._lookup._unresolved_plan(question, inspected, proposal)
            session.pending_clarification = clarification
            session.partial_plan = plan.to_json() if plan else None
            if session.semantic_request is None:
                session.semantic_request = proposal.to_json()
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
                and (
                    self._agg._named_parent_fanout(question, str(metric.get("model") or ""))
                    or (auth_text and auth_text != question and self._agg._named_parent_fanout(auth_text, str(metric.get("model") or "")))
                )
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
            if session.semantic_request is None:
                session.semantic_request = proposal.to_json()
            return PlanningResult(
                question, inspected, "clarify", str(valued["question"]),
                session=session, slots=proposal,
            )
        return self._metric_guidance(
            question, session, inspected=inspected, proposal=proposal, has_discovered=has_discovered,
        )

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

    def _apply_session_slots(self, slots: SemanticRequest, session: SessionState) -> SemanticRequest:
        """把澄清选定的指标/维角色与对应被澄清值写回请求。"""
        resolved = apply_session_slots(slots, session)
        chosen = session.resolved_choices.get("metric")
        group = self.metric_choices.get(chosen, {}).get("metric_choices", {})
        if not group:
            return resolved
        # Rebind only references to the confirmed alternatives. Unrelated
        # sort/filter ids must still fail normal validation.
        return replace(
            resolved,
            sort_by=chosen if resolved.sort_by in group else resolved.sort_by,
            having=tuple(dict(h, metric_id=chosen) if h.get("metric_id") in group else h
                         for h in resolved.having),
        )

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
            if chosen and chosen in options:
                return True
            # A literal in a certified local column must not activate unrelated
            # role pairs in other systems. Require a real user-supplied code.
            value = str(clarification.get("value") or "").casefold()
            roles = [self.dimensions_by_id.get(opt, {}) for opt in options]
            systems = {str(dim.get("field") or "").partition(".")[0] for dim in roles}
            if not value or not systems or "" in systems or not slots.metric_ids:
                return False
            facts = {self.metrics_by_id.get(mid, {}).get("model") for mid in slots.metric_ids}
            # Grouped results expose all codes, so a separate filter is optional.
            if not term_in_question((session.original_question or question).casefold(), value, group_marks=()):
                return False
            local = set()
            for did, dim in self.dimensions_by_id.items():
                fact = str(dim.get("field") or "").rpartition(".")[0]
                if (fact and facts == {fact} and fact.partition(".")[0] not in systems
                        and not _is_candidate(dim)
                        and value in {str(k).casefold() for k in dim.get("value_labels") or {}}):
                    local.add(did)
            if len(local) != 1:
                return False
            selected = local.pop()
            filters = [f for f in slots.dimension_filters if f.get("dimension_id") == selected]
            if filters:
                return all(value in {str(v).casefold() for v in f.get("values") or []} for f in filters)
            return selected in slots.dimension_ids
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

    def _can_merge_multi_metric(self, metrics: list[dict[str, Any]]) -> bool:
        """同事实表、同认证过滤且非组合/非候选的 2-4 个指标可合并为单条 SQL 聚合。"""
        if not (2 <= len(metrics) <= 4):
            return False
        models = {str(m.get("model") or "") for m in metrics}
        if len(models) != 1 or "" in models:
            return False
        if any(_is_candidate(m) or m.get("composition") for m in metrics):
            return False
        filter_sigs = {
            tuple(sorted(str(x).strip() for x in (m.get("filters") or []) if str(x).strip()))
            for m in metrics
        }
        if len(filter_sigs) != 1:
            return False
        unique_keys = {str(m.get("unique_key") or "") for m in metrics}
        req_dims = {str(m.get("required_dimension") or "") for m in metrics}
        return len(unique_keys) == 1 and len(req_dims) == 1

    def _build(
        self,
        question: str,
        inspected: dict[str, Any],
        slots: SemanticRequest,
        session: SessionState | None = None,
        *,
        active_request: SemanticRequest | None = None,
        model_metric_dropped: str | None = None,
        auth_text: str = "",
    ) -> tuple[QueryPlan | None, str]:
        # 单个认证指标：组合则 _composite_plan，否则 _aggregate_plan。
        # 同表同过滤多指标：合并单条 _aggregate_plan；异表或异过滤则拒绝，绝不静默丢口径。
        # 无指标：抽样 / 点查 / 维度列举。
        metrics, metric_reason = self._resolve_build_metrics(question, inspected, slots)
        if metric_reason:
            return None, metric_reason
        if metrics:
            primary = metrics[0]
            mismatch = self._lookup._system_mismatch(str(primary.get("model") or ""), active_request)
            if mismatch:
                return None, mismatch
            if len(metrics) == 1:
                if primary.get("composition"):
                    return self._agg._composite_plan(question, inspected, primary, slots)
                if self._lookup._should_route_metric_to_master_detail(question, inspected, primary, slots):
                    return self._lookup._point_lookup_plan(question, inspected, active_request=active_request)
                return self._agg._aggregate_plan(question, inspected, primary, slots)
            return self._agg._aggregate_plan(question, inspected, primary, slots, extra_metrics=metrics[1:])
        has_verified_entity = bool(slots.entity_values) or any(
            int(e.get("rows") or 0) >= 1 for e in (inspected.get("resolved_entities") or [])
        )
        if has_verified_entity and not model_metric_dropped:
            # A point lookup must succeed as such. A row sample or a dimension
            # listing cannot preserve the requested entity constraint.
            return self._lookup._point_lookup_plan(question, inspected, active_request=active_request)
        if self._lookup._wants_row_sample(question, slots):
            return self._lookup._row_sample_plan(
                question, inspected, slots, active_request=active_request, auth_text=auth_text,
            )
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
            return self._lookup._dimension_listing_plan(
                question, slots, active_request=active_request, inspected=inspected, auth_text=auth_text,
            )
        return built, reason

    def _preserve_declared_identifiers(
        self,
        auth_text: str,
        inspected: dict[str, Any],
    ) -> tuple[dict[str, Any], list[str]]:
        """用户原话命中目录已绑定 identifier_patterns 时：库中存在则保留到 resolved_entities（防改写丢编号），查无此记录则阻断扩大查询。"""
        import re
        from ..catalog import resolve_identifier_table

        existing = list(inspected.get("resolved_entities") or [])
        verified = {
            str(e.get("value") or "").casefold()
            for e in existing
            if int(e.get("rows") or 0) > 0 and e.get("value")
        }
        added: list[dict[str, Any]] = []
        missing: list[str] = []
        for item in self.catalog.ontology.get("identifier_patterns") or []:
            bound = resolve_identifier_table(item) if item.get("table") and item.get("column") else ""
            if not bound or bound not in self.tables:
                continue
            try:
                pat = re.compile(str(item["regex"]), re.I)
            except (KeyError, re.error):
                continue
            for m in pat.finditer(auth_text or ""):
                val = m.group(0)
                if val.casefold() in verified:
                    continue
                extra = self.preflight.linker.link(val, {bound})
                hit = [e for e in extra if int(e.rows or 0) > 0 and e.value.casefold() == val.casefold()]
                if hit:
                    verified.add(val.casefold())
                    for h in hit:
                        added.append({
                            "entity_type": h.entity_type, "table": h.table,
                            "column": h.column, "value": h.value,
                            "match_type": "exact", "rows": h.rows,
                        })
                    continue
                if val not in missing:
                    missing.append(val)
        if added:
            inspected = dict(inspected)
            inspected["resolved_entities"] = existing + added
        return inspected, missing

    def _resolve_build_metrics(
        self,
        question: str,
        inspected: dict[str, Any],
        slots: SemanticRequest,
    ) -> tuple[list[dict[str, Any]], str | None]:
        if not slots.metric_ids:
            return [], None
        resolved: list[dict[str, Any]] = []
        for mid in slots.metric_ids:
            m = self.metrics_by_id.get(mid)
            if m is None or str(m.get("status") or "").casefold() == "candidate":
                return [], "metric_not_certified"
            resolved.append(m)
        if len(resolved) == 1:
            return resolved, None
        if self._can_merge_multi_metric(resolved):
            return resolved, None
        models = {str(m.get("model") or "") for m in resolved}
        if len(models) == 1 and "" not in models and not any(m.get("composition") for m in resolved):
            return [], "metric_filter_mismatch"
        return [], "unresolved_ambiguity"

    def _metric_alias_in_question(self, question: str, metric: dict[str, Any]) -> bool:
        aliases = [str(alias) for alias in metric.get("aliases") or [] if alias]
        return _best_alias_hit((question or "").casefold(), aliases, _slot_config(self.config)) is not None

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
        if score <= 0.0:
            score = self.preflight.retriever.metric_semantic_evidence(question, metric)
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
        margin = float(self.pcfg.get("shadow_table_margin", 0.05))
        for tref, tscore in cand_scores.items():
            if not tref.startswith(f"{sys_id}.") or tref == model_ref or tref in modeled_tables:
                continue
            if tscore > chosen_score + margin:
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
        cfg = _slot_config(self.config)
        has_entity = any(int(e.get("rows") or 0) >= 1 for e in inspected.get("resolved_entities") or [])

        metric_ids = request.metric_ids
        dropped: str | None = None
        if metric_ids:
            min_score = cfg["min_metric_ngram_overlap"] if has_entity else 0.0
            recent = session.recent_metric_ids() if (session is not None and not has_entity) else set()
            for mid in metric_ids:
                metric = self.metrics_by_id.get(mid)
                if metric is None or _is_candidate(metric):
                    continue
                score = self._metric_evidence_score(question, metric)
                # A certified categorical label can witness a row count on its
                # own fact, never a different measure or arbitrary filter text.
                if score <= 0 and metric.get("aggregation") in {"count", "count_distinct"}:
                    for flt in request.dimension_filters:
                        dim = self.dimensions_by_id.get(flt.get("dimension_id"), {})
                        if _is_candidate(dim) or str(dim.get("field") or "").rpartition(".")[0] != metric.get("model"):
                            continue
                        labels = dim.get("value_labels") or {}
                        if any(term_in_question(lexical_form(question).casefold(), lexical_form(label), group_marks=())
                               for v in flt.get("values") or [] for label in labels.get(v, [])
                               if len(label) >= 2):
                            score = 0.8
                            break
                shadowed = (score < 1.0) and self._is_shadowed_by_unmodeled_table(metric, inspected, request=request)
                inherited = mid in recent
                blocked = (score < min_score) if has_entity else ((score <= 0.0 and not inherited) or shadowed)
                if blocked:
                    metric_ids = ()
                    dropped = mid
                    break

        dimension_ids = request.dimension_ids
        # 仅保留请求显式携带的 unmatched_constraints，不再扫原问句硬编码业务词。
        unmatched = [
            item for item in request.unmatched_constraints
            if not (item == "time_bucket" and request.time_bucket_grain)
            and not (item == "top_n" and request.top_n is not None)
        ]
        normalized = replace(
            request,
            metric_ids=metric_ids,
            dimension_ids=dimension_ids,
            unmatched_constraints=tuple(dict.fromkeys(unmatched)),
            source=request.source or "model",
        )
        return normalized, (), dropped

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
        exact, fuzzy = _partition_hits((question or "").casefold(), usable, cfg)
        # An empty proposal cannot turn an explicit blocked grouping into metric guidance.
        facts = {str(self.metrics_by_id[mid].get("model") or "") for mid in exact}
        if len(facts) == 1 and self._agg._named_parent_fanout(question, next(iter(facts))):
            return PlanningResult(question, inspected or {}, "refused", "fanout_risk", session=session)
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
        # 模型已显式提交过滤条件、分组维或 HAVING 时绝不劫持进双指标合单，防止静默丢弃 WHERE/GROUP BY/HAVING。
        if active_request is not None and (active_request.dimension_filters or active_request.dimension_ids or active_request.having):
            return None
        if active_request is not None and len(active_request.metric_ids) >= 2:
            resolved_req = [self.metrics_by_id[m] for m in active_request.metric_ids if m in self.metrics_by_id]
            # 同事实表同认证过滤的多指标直接交给 _build 合并为单条 SQL。
            if len(resolved_req) == len(active_request.metric_ids) and self._can_merge_multi_metric(resolved_req):
                return None
            if len(active_request.metric_ids) != 2:
                return None
            ids = tuple(
                mid for mid in active_request.metric_ids
                if mid in self.metrics_by_id and not _is_candidate(self.metrics_by_id[mid])
            )
            if len(ids) != 2:
                return None
        else:
            # 命中口径歧义 case 且未显式指定双指标时，交回 _prebuild_clarify 澄清，不绕过歧义直接并排执行。
            if (inspected.get("clarification") or {}).get("kind") == "metric":
                return None
            cfg = _slot_config(self.config)
            usable = [item for item in self.catalog.ontology.get("metrics", []) if not _is_candidate(item)]
            metric_alias_set = {
                str(a).strip().casefold()
                for item in usable
                for a in (item.get("aliases") or [])
                if str(a or "").strip()
            }
            masked_q = (question or "").casefold()
            value_labels = sorted(
                {
                    str(lbl).strip().casefold()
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
        if any(mid in self.metric_choices for mid in ids):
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
        execution_out = None
        if execute and all_ok and ran:
            execution_out = {
                "ok": True, "parts": ran, "comparison": None, "rows": [], "columns": [],
                "row_count": sum(int(item.get("row_count") or 0) for item in ran), "issues": [],
            }
        return PlanningResult(
            question, inspected, "execute" if all_ok else "refused", "ready" if all_ok else ",".join(reasons),
            None, None, all_ok, execution_out, session, replace(base, metric_ids=ids), None, tuple(parts),
        )

    def _paired_base_slots(self, question: str, active_request: SemanticRequest | None) -> SemanticRequest:
        base = active_request if active_request is not None else SemanticRequest(question=question, source="model")
        kept = tuple(
            ident for ident in base.dimension_ids
            if (self.dimensions_by_id.get(ident) or {}).get("time_role")
            or (self.dimensions_by_id.get(ident) or {}).get("snapshot_role")
        )
        return replace(base, question=question, dimension_ids=kept, in_values=(), source="model")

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
