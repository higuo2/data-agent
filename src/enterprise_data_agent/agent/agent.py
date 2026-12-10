# 纯 Python Agent 循环：把检索、编号、澄清、规划、执行封成工具，按步调用。
# model.enabled 为 false 时工具顺序是固定的。为 true 时由模型选下一步工具，并提交语义请求。
# JOIN 由对象图计划生成器沿认证边产生。禁止 run_sql。
from __future__ import annotations
from dataclasses import dataclass, replace
from typing import Any
from ..catalog import Catalog
from ..plan.planner import PlanningResult, QueryPlanner, build_comparison, question_has_phrase
from ..plan.queryplan import QueryPlan
from ..plan.semantic import SemanticRequest, forbidden_keys
from ..plan.slots import SessionState
from ..retrieve.linking import ExactEntityLinker
from ..retrieve.retrieval import SemanticRetriever
from ..retrieve.routing import IntentRouter, Route, merged_data_signals
from .model import FakeModel, HttpModel, ModelOutputError, ToolChoice, model_config, open_model
from .tools import ToolRegistry, ToolSpec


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


class DataAgent:
    """无框架 harness。run() 调一串工具，看观察再决定停、澄清还是执行。"""

    def __init__(self, catalog: Catalog, config: dict[str, Any] | None = None, model: FakeModel | HttpModel | None = None):
        self.catalog = catalog
        self.config = config or {}
        self.acfg = _agent_config(self.config)
        self.mcfg = model_config(self.config)
        self.model_enabled = bool(self.mcfg["enabled"])
        self._model = model
        self._model_block_reason = None
        if self.model_enabled and model is None:
            self._model, self._model_block_reason = open_model(self.config)
        routing = self.config.get("routing", {})
        retrieval = self.config.get("retrieval", {})
        sqlite_cfg = self.config.get("sqlite", {})
        # 下面四个是 Phase 1 零件，Agent 不重新实现，只封装成工具。
        self.router = IntentRouter(
            routing.get("supported_external_tools", []),
            routing.get("mutation_verbs", []),
            routing.get("greetings", []),
            routing.get("external_tool_signals", {}),
            merged_data_signals(self.config, catalog.ontology),
            routing.get("confidence", {}),
            identifier_patterns=catalog.ontology.get("identifier_patterns", []),
            deny_phrases=routing.get("deny_phrases", []),
        )
        self.retriever = SemanticRetriever(catalog, retrieval)
        self.linker = ExactEntityLinker(
            catalog, int(sqlite_cfg["max_identifier_matches"]), config=self.config,
        )
        self.planner = QueryPlanner(catalog, self.config)
        self.registry = ToolRegistry()
        self._bind_tools()
        self._session = SessionState()
        self._compiled: QueryPlan | None = None  # 最近一次可执行计划；execute_plan 只跑这个
        self._compiled_many: list[tuple[str, QueryPlan]] = []  # 两个认证指标时各一份
        self._pair_question = ""
        self._table_refs: set[str] = set()  # discover_schema 命中的表，给 locate_value 缩小范围
        self.steps: list[dict[str, Any]] = []  # 本轮轨迹：tool / arguments / observation
        self.retries = 0
        self._unknown_value_retried = False  # unknown_value 澄清已喂回模型改错过一次
        self._refusal_feedback_used = False  # 可恢复拒绝已喂回模型改错过一次
        self._mismatch_rejected: set[tuple[str, str]] = set()  # 本轮被 system_mismatch 拒过的 (指标, 系统)

    def _bind_tools(self) -> None:
        # 七个工具对应主管五个问题 + 编译 + 执行。没有 run_sql。
        specs = (
            ToolSpec("route", "Classify whether the user is asking for data.", ("question",), self._tool_route),
            ToolSpec("search_systems", "Rank business systems from UModel/catalog summaries.", ("question",), self._tool_search_systems),
            ToolSpec("discover_schema", "Find 1–3 relevant tables inside the selected systems.", ("question",), self._tool_discover_schema),
            ToolSpec("locate_value", "Exact identifier lookup on declared columns.", ("question",), self._tool_locate_value),
            ToolSpec("ask_user", "Emit or record a typed clarification; does not query.", ("answer",), self._tool_ask_user),
            ToolSpec("submit_semantic_query", "Compile a semantic request into a QueryPlan; no SQL string from the caller.", ("question",), self._tool_submit),
            ToolSpec("execute_plan", "Run the last compiled plan through the read-only executor.", (), self._tool_execute),
        )
        for spec in specs:
            self.registry.register(spec)

    def run(self, question: str, session: SessionState | None = None) -> AgentResult:
        """入口。有未回答的澄清走 _run_resume（例如用户回「买方」）；否则走 _run_new。"""
        self._session = session if session is not None else SessionState()
        self._compiled = None
        self._compiled_many = []
        self._pair_question = ""
        self._table_refs = set()
        self.steps = []
        self.retries = 0
        self._unknown_value_retried = False
        self._refusal_feedback_used = False
        self._mismatch_rejected = set()
        if self._session.closed:
            return self._finish(question, "closed", "session closed")
        if self._model_block_reason:
            return self._finish(question, "refused", self._model_block_reason)
        if self._session.pending_clarification:
            return self._run_resume(question)
        if self.model_enabled:
            return self._run_model(question)
        return self._run_new(question)

    def _run_new(self, question: str) -> AgentResult:
        # 新问句：先判断意图。不是问数（闲聊/写操作/天气）就停，后面工具都不调。
        routed = self._step("route", {"question": question})
        if routed is None:
            return self._budget(question)
        intent = str(routed.get("intent") or "")
        if intent not in self.acfg["data_intents"]:
            return self._finish(question, intent, str(routed.get("reason") or intent))
        # 问数：选系统 → 选表 → 核编号 → 编译计划。_step 返回 None 表示步数用尽。
        if self._step("search_systems", {"question": question}) is None:
            return self._budget(question)
        if self._step("discover_schema", {"question": question}) is None:
            return self._budget(question)
        if question_has_phrase(question, self.config, "explore_phrases"):
            return self._finish(question, "refused", "catalog_only")
        if self._step("locate_value", {"question": question}) is None:
            return self._budget(question)
        planned = self._step("submit_semantic_query", {"question": question})
        if planned is None:
            return self._budget(question)
        return self._after_plan(question, planned)

    def _run_model(self, question: str) -> AgentResult:
        """模型每步选一个已注册工具。澄清当轮结束，不能接着执行。"""
        last_refusal: tuple[str, str] | None = None  # 已喂回模型改错的拒绝；模型仍停步则回吐它
        while len(self.steps) < int(self.acfg["max_steps"]):
            try:
                choice = self._model.choose(question, self.steps) if self._model else None
            except ModelOutputError:
                if last_refusal is not None:
                    return self._finish(question, last_refusal[0], last_refusal[1])
                return self._finish(question, "refused", "model_output_rejected")
            if choice is None:
                if last_refusal is not None:
                    return self._finish(question, last_refusal[0], last_refusal[1])
                return self._finish(question, "refused", "model_output_rejected")
            refused = self._reject_tool(question, choice)
            if refused is not None:
                return refused
            if choice.name in {"discover_schema", "search_systems", "locate_value"} and any(
                step["tool"] == choice.name for step in self.steps
            ):
                self.steps.append({
                    "tool": choice.name,
                    "arguments": {},
                    "observation": {"accepted": False, "reason": "already called; submit_semantic_query"},
                })
                continue
            if choice.name == "ask_user":
                # 澄清由 submit 的结果产生。模型自己调用时不查库，也不因缺 answer 结束本轮。
                self.steps.append({
                    "tool": "ask_user",
                    "arguments": {},
                    "observation": {
                        "accepted": False,
                        "reason": "clarification is produced by submit_semantic_query",
                    },
                })
                continue
            arguments = dict(choice.arguments)
            # 模型经常只回工具名。question 本轮已经有，缺了就补上，避免 route 直接抛错。
            if choice.name != "execute_plan" and not str(arguments.get("question") or "").strip():
                arguments["question"] = question
            retained_plan = None
            if choice.name == "submit_semantic_query":
                retained_plan = (
                    self._compiled,
                    list(self._compiled_many),
                    self._pair_question,
                    dict(self._session.semantic_request) if self._session.semantic_request else None,
                )
                forbidden = forbidden_keys(arguments)
                if forbidden:
                    # 禁止键是越权（在写物理路径），终止；不是能改错重交的格式问题。
                    return self._finish(
                        str(arguments.get("question") or question),
                        "refused", f"semantic request cannot include {sorted(forbidden)}",
                    )
                try:
                    prepared = self._prepare_submit(arguments)
                except ValueError as exc:
                    # 字段形状不合法（如 top_n 不是正整数）：这次提交不成立，但记下原因
                    # 让模型改错重交，不终止整轮。循环有界于 max_steps，不查库。
                    self.steps.append({
                        "tool": "submit_semantic_query",
                        "arguments": arguments,
                        "observation": {"accepted": False, "reason": str(exc)},
                    })
                    continue
                if isinstance(prepared, AgentResult):
                    return prepared
                arguments = prepared
            if choice.name == "execute_plan":
                arguments = {}
                if self._compiled is None and not self._compiled_many:
                    # 没有编译过的计划：不查库，让模型先提交语义请求。
                    self.steps.append({
                        "tool": "execute_plan",
                        "arguments": {},
                        "observation": {
                            "accepted": False,
                            "reason": "no compiled plan; call submit_semantic_query first",
                        },
                    })
                    continue
            try:
                observed = self._step(choice.name, arguments)
            except ValueError as exc:
                return self._finish(question, "refused", str(exc))
            if observed is None:
                return self._budget(question)
            if choice.name == "route":
                intent = str(observed.get("intent") or "")
                if intent not in self.acfg["data_intents"]:
                    return self._finish(question, intent, str(observed.get("reason") or intent))
            if choice.name == "execute_plan":
                return self._after_execute(question, observed, {"plan": observed})
            if choice.name == "submit_semantic_query":
                decision = str(observed.get("decision") or "refused")
                reason = str(observed.get("reason") or decision)
                if decision == "clarify":
                    if self._retry_model_clarification():
                        # 模型自造的取值被维域拒绝：澄清先喂回模型改错一次，再面向用户。
                        continue
                    if self._step("ask_user", {"answer": ""}) is None:
                        return self._budget(question)
                    return self._finish(question, "clarify", reason)
                if decision != "execute" or not observed.get("executable"):
                    if _all_reasons(reason, "system_mismatch"):
                        # 重试只改语义请求里的系统选择（AGENTS.md 明文允许）。
                        # 清掉错选的 system_id 让模型重交；记下被拒的 (指标, 系统)，
                        # 模型原样重交同一组合时由 _prepare_submit 剥离后放行。
                        self._record_mismatch(reason)
                        self._clear_request_fields("system_id")
                        continue
                    kept_plan, kept_many, kept_pair, kept_request = retained_plan or (None, [], "", None)
                    if (kept_plan is not None or kept_many) and any(
                        _all_reasons(reason, item) for item in self.acfg["retain_plan_reasons"]
                    ):
                        # 后一次提交不成立（如自造指标 id）时，留下已经编译好的计划。
                        # fanout_risk 不在 retain_plan_reasons 里，不会被带回再执行。
                        self._compiled = kept_plan
                        self._compiled_many = kept_many
                        self._pair_question = kept_pair
                        if kept_request is not None:
                            self._session.semantic_request = kept_request
                        continue
                    if self._refusal_feedback_once(reason):
                        # 可恢复拒绝（配置逐个列举）喂回模型改错一次：拒绝观察已在
                        # steps 里，模型可补取值/换字段重交；第二次同拒绝即终止。
                        last_refusal = (decision, reason)
                        continue
                    return self._finish(question, decision, reason)
        return self._budget(question)

    def _reject_tool(self, question: str, choice: ToolChoice) -> AgentResult | None:
        if choice.name == "run_sql" or choice.name not in self.registry.names():
            return self._finish(question, "refused", f"tool_not_allowed:{choice.name}")
        # explore 问句的 submit 放行进 planner 的 explore 分支：挂口径歧义 case 的
        # 透出澄清（与固定路径一致），否则 catalog_only 拒绝；两种结果都不会执行。
        # execute_plan 仍固定拒绝，双保险。
        if choice.name == "execute_plan" and question_has_phrase(
            self._session.original_question or question, self.config, "explore_phrases",
        ):
            return self._finish(question, "refused", "catalog_only")
        if choice.name == "execute_plan":
            route = self.router.classify(self._session.original_question or question)
            if route.intent not in self.acfg["data_intents"]:
                return self._finish(question, route.intent, route.reason)
            if self._session.pending_clarification:
                return self._finish(question, "clarify", "clarification required")
        return None

    def _clear_request_fields(self, *fields: str) -> None:
        """清掉会话里已存请求的指定字段。overlay 语义下模型省略字段会保留旧值，
        错选的 system_id / 被维域拒绝的取值必须由 Agent 显式清掉，重交才有意义。"""
        stored = self._session.semantic_request
        if not stored:
            return
        raw = dict(stored)
        for field in fields:
            raw[field] = [] if field.endswith("values") else None
        self._session.semantic_request = raw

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
            self._mismatch_rejected.add((metric_id, system_id))

    def _refusal_feedback_once(self, reason: str) -> bool:
        """可恢复拒绝喂回模型一次（有界：每轮一次，观察已在 steps 里）。
        集合来自 config.agent.refusal_feedback_reasons，逐个显式列举；
        fanout_risk 由配置校验挡在门外，越权键/角色歧义走别的分支，永不可恢复。"""
        if self._refusal_feedback_used:
            return False
        if not any(_all_reasons(reason, item) for item in self.acfg["refusal_feedback_reasons"]):
            return False
        self._refusal_feedback_used = True
        return True

    def _retry_model_clarification(self) -> bool:
        """unknown_value 澄清且取值是模型自己提交的：清掉取值字段，给一次改错重交。
        问句里词法抽出的取值（如华南）模型改不掉，第二次澄清即面向用户。"""
        if self._unknown_value_retried:
            return False
        pending = self._session.pending_clarification or {}
        if str(pending.get("kind") or "") != "unknown_value":
            return False
        stored = self._session.semantic_request
        if not stored or not (stored.get("in_values") or stored.get("entity_values")):
            return False
        self._clear_request_fields("in_values", "entity_values")
        # 这次澄清是给模型看的，不挂起；否则模型重交会被当成用户在回答澄清。
        self._session.pending_clarification = None
        self._unknown_value_retried = True
        return True

    def _prepare_submit(self, arguments: dict[str, Any]) -> dict[str, Any] | AgentResult:
        # 字段形状错误（ValueError）抛给调用方记 not-accepted 观察；系统 id 未知仍终止。
        incoming = SemanticRequest.from_json(arguments)
        if incoming.system_id and incoming.system_id not in {str(item.get("system_id")) for item in self.catalog.systems}:
            return self._finish(incoming.question, "refused", "unknown_system")
        stored = self._session.semantic_request
        if stored:
            incoming = SemanticRequest.from_json(stored).overlay(incoming)
        pair = (str(incoming.metric_id or ""), str(incoming.system_id or ""))
        if pair[1] and pair in self._mismatch_rejected:
            # 同一 (指标, 系统) 已被 system_mismatch 拒过还原样重交：进 planner 前
            # 剥离冗余 system_id，各指标按语义目录声明的归属系统各自路由，
            # planner 与 validator 的校验链不变（错配仍会拒，安全语义不松）。
            incoming = replace(incoming, system_id=None)
        self._session.semantic_request = incoming.to_json()
        return {"question": incoming.question or arguments.get("question") or "", "request": incoming.to_json()}

    def _run_resume(self, answer: str) -> AgentResult:
        # 用户在回答上一轮的澄清。模型可以再提交一次；没提交的字段保留上一轮。
        if self.model_enabled and self._model is not None and self._model.pending():
            return self._run_model(answer)
        asked = self._step("ask_user", {"answer": answer})
        if asked is None:
            return self._budget(answer)
        planned = self._step("submit_semantic_query", {"question": answer})
        if planned is None:
            return self._budget(answer)
        return self._after_plan(answer, planned)

    def _after_plan(self, question: str, planned: dict[str, Any]) -> AgentResult:
        """看编译结果：澄清就挂起；扇出/非法计划不查库；只有 executable 才 execute_plan。"""
        decision = str(planned.get("decision") or "refused")
        reason = str(planned.get("reason") or decision)
        if decision == "clarify":
            if self._step("ask_user", {"answer": ""}) is None:
                return self._budget(question)
            return self._finish(question, "clarify", reason)
        if decision == "closed":
            return self._finish(question, "closed", reason)
        if "fanout_risk" in reason.split(","):
            # 一对多会乘开金额：停，不换一条未认证边再试。
            return self._finish(question, "refused", reason)
        if decision != "execute" or not planned.get("executable"):
            return self._finish(question, decision, reason)
        executed = self._step("execute_plan", {})
        if executed is None:
            return self._budget(question)
        return self._after_execute(question, executed, planned)

    def _after_execute(self, question: str, executed: dict[str, Any], planned: dict[str, Any]) -> AgentResult:
        issues = [str(item) for item in executed.get("issues") or []]
        if "fanout_risk" in issues:
            return self._finish(question, "refused", "fanout_risk")
        if "mapping_expired" in issues:
            # 与 planner 直跑同一口径：映射过期带告诫答出历史归属，不裸拒绝。
            template = str((self.config.get("planner") or {}).get("expired_mapping_caveat") or "").strip()
            expired = executed.get("expired") or {}
            reason = template.format(
                canonical=str(expired.get("canonical") or ""),
                valid_to=str(expired.get("valid_to") or ""),
            ) if template else "mapping_expired"
            return self._finish(question, "answer_with_caveat", reason)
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
            posted["truncated"] = False
        posted["row_count"] = int(posted.get("row_count") or len(rows))
        return posted

    def _budget(self, question: str) -> AgentResult:
        return self._finish(question, "refused", "max_steps")

    def _finish(self, question: str, decision: str, reason: str) -> AgentResult:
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
        plan = self._compiled.to_json() if self._compiled is not None else None
        return AgentResult(
            question, decision, reason, list(self.steps),
            self._session, plan, execution, self.retries,
        )

    # --- 工具实现：每项对应 registry 里的一个名字 ---

    def _tool_route(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """是问数、闲聊、写操作，还是未配置的外部工具。"""
        route: Route = self.router.classify(str(arguments["question"]))
        return {"intent": route.intent, "confidence": route.confidence, "reason": route.reason, "tool": route.tool}

    def _tool_search_systems(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """按系统简介+表名+指标别名打分。Agent 目前还没根据分数改后续路径，只写入观察。"""
        ranked = self.retriever.rank_systems(str(arguments["question"]), int(self.config["retrieval"]["top_systems"]))
        by_id = {str(item.get("system_id")): item for item in self.catalog.systems}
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
        """在打分靠前的系统里找表，并把命中的表引用留给 locate_value。"""
        question = str(arguments["question"])
        top_systems = int(self.config["retrieval"]["top_systems"])
        ranked = self.retriever.rank_systems(question, top_systems)
        allowed = {str(item["system_id"]) for item in ranked}
        tables = self.retriever.search(question, int(self.config["retrieval"]["top_tables"]), allowed)
        self._table_refs = {item.ref for item in tables}
        refs = self._table_refs
        metrics = []
        for metric in self.catalog.ontology.get("metrics", []):
            if str(metric.get("status") or "").casefold() == "candidate":
                continue
            if str(metric.get("model") or "") not in refs or not metric.get("id"):
                continue
            metrics.append({
                "metric_id": str(metric["id"]),
                "aliases": [str(alias) for alias in metric.get("aliases") or [] if alias],
            })
        dimensions = []
        for dim in self.catalog.ontology.get("dimensions", []):
            table = str(dim.get("field") or "").rpartition(".")[0]
            if table not in refs or not dim.get("id"):
                continue
            dimensions.append({
                "dimension_id": str(dim["id"]),
                "aliases": [str(alias) for alias in dim.get("aliases") or [] if alias],
            })
        return {
            "tables": [
                {"ref": item.ref, "score": item.score, "system_id": item.system_id, "table_name": item.table_name}
                for item in tables
            ],
            "metrics": metrics,
            "dimensions": dimensions,
        }

    def _tool_locate_value(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """SK-0001 这类编号：只在声明过的表/列上参数绑定精确查找。"""
        refs = self._table_refs or {table.ref for table in self.catalog.tables}
        matches = self.linker.link(str(arguments["question"]), refs)
        return {
            "matches": [
                {"value": m.value, "table": m.table, "column": m.column, "rows": m.rows, "entity_type": m.entity_type}
                for m in matches
            ]
        }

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
        result: PlanningResult = self.planner.plan(
            str(arguments["question"]),
            execute=False,
            session=self._session,
            request=request,
        )
        self._session = result.session or self._session
        if request is not None and self._session.semantic_request is None:
            self._session.semantic_request = request.to_json()
        self._polish_guidance()
        self._compiled = None
        self._compiled_many = []
        self._pair_question = ""
        if result.decision == "execute" and result.parts:
            self._compiled_many = [
                (str(part.get("metric_id") or ""), part["plan"])
                for part in result.parts
                if part.get("plan") is not None
            ]
            self._pair_question = str(arguments.get("question") or "")
        elif result.decision == "execute" and result.plan is not None:
            self._compiled = result.plan
        validation = None
        if result.validation is not None:
            validation = {
                "valid": result.validation.valid,
                "issues": list(result.validation.reasons),
            }
        return {
            "decision": result.decision,
            "reason": result.reason,
            "executable": result.executable,
            "validation": validation,
            "plan": result.plan.to_json() if result.plan else None,
        }

    def _polish_guidance(self) -> None:
        pending = self._session.pending_clarification
        if not self.model_enabled or self._model is None or not pending:
            return
        if str(pending.get("kind") or "") != "metric":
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
        """只执行 _compiled。没有计划就失败，不会自己拼 SQL。"""
        if self._compiled_many:
            ran = []
            ok = True
            issues: list[str] = []
            for metric_id, plan in self._compiled_many:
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
            return {
                "ok": ok,
                "parts": ran,
                "comparison": build_comparison(self._pair_question, self.config, ran) if ok else None,
                "rows": [],
                "columns": [],
                "row_count": sum(int(item["row_count"]) for item in ran),
                "issues": issues,
            }
        if self._compiled is None:
            return {"ok": False, "issues": ["no_compiled_plan"], "rows": [], "row_count": 0}
        raw = self.planner.executor.execute(self._compiled)
        if "row_count" not in raw:
            raw = dict(raw)
            raw["row_count"] = len(raw.get("rows") or [])
        return raw
