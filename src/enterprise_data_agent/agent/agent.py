# 纯 Python Agent 循环：把 Phase 1–7 的检索、编号、澄清、规划、执行封成工具，按步调用。
# 当前「大脑」是确定性顺序，不是在线大模型。submit_semantic_query 走 QueryPlanner，
# JOIN 由对象图计划生成器沿认证边产生。禁止 run_sql。
from __future__ import annotations
from dataclasses import dataclass
from typing import Any
from ..catalog import Catalog
from ..plan.planner import PlanningResult, QueryPlanner
from ..plan.queryplan import QueryPlan
from ..plan.slots import SessionState
from ..retrieve.linking import ExactEntityLinker
from ..retrieve.retrieval import SemanticRetriever
from ..retrieve.routing import IntentRouter, Route, merged_data_signals
from .tools import ToolRegistry, ToolSpec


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
    return {
        "max_steps": max_steps,
        "max_retries": max_retries,
        "max_result_rows": max_rows,
        "data_intents": intents,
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

    def __init__(self, catalog: Catalog, config: dict[str, Any] | None = None):
        self.catalog = catalog
        self.config = config or {}
        self.acfg = _agent_config(self.config)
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
        )
        self.retriever = SemanticRetriever(catalog, retrieval)
        self.linker = ExactEntityLinker(
            catalog, int(sqlite_cfg.get("max_identifier_matches", 10)), config=self.config,
        )
        self.planner = QueryPlanner(catalog, self.config)
        self.registry = ToolRegistry()
        self._bind_tools()
        self._session = SessionState()
        self._compiled: QueryPlan | None = None  # 最近一次可执行计划；execute_plan 只跑这个
        self._table_refs: set[str] = set()  # discover_schema 命中的表，给 locate_value 缩小范围
        self.steps: list[dict[str, Any]] = []  # 本轮轨迹：tool / arguments / observation
        self.retries = 0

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
        self._table_refs = set()
        self.steps = []
        self.retries = 0
        if self._session.closed:
            return self._finish(question, "closed", "session closed")
        if self._session.pending_clarification:
            return self._run_resume(question)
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
        if self._step("locate_value", {"question": question}) is None:
            return self._budget(question)
        planned = self._step("submit_semantic_query", {"question": question})
        if planned is None:
            return self._budget(question)
        return self._after_plan(question, planned)

    def _run_resume(self, answer: str) -> AgentResult:
        # 用户在回答上一轮的澄清。ask_user 只记轨迹，真正合并选项发生在 submit 里的 planner.plan。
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
        execution = None
        for step in reversed(self.steps):
            if step["tool"] == "execute_plan":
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
        ranked = self.retriever.rank_systems(str(arguments["question"]), int(self.config.get("retrieval", {}).get("top_systems") or 3))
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
        top_systems = int(self.config.get("retrieval", {}).get("top_systems") or 3)
        ranked = self.retriever.rank_systems(question, top_systems)
        allowed = {str(item["system_id"]) for item in ranked}
        tables = self.retriever.search(question, int(self.config.get("retrieval", {}).get("top_tables") or 8), allowed)
        self._table_refs = {item.ref for item in tables}
        return {
            "tables": [
                {"ref": item.ref, "score": item.score, "system_id": item.system_id, "table_name": item.table_name}
                for item in tables
            ]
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
        result: PlanningResult = self.planner.plan(
            str(arguments["question"]),
            execute=False,
            session=self._session,
        )
        self._session = result.session or self._session
        self._compiled = result.plan if result.executable else None
        if result.decision != "execute":
            self._compiled = None
        elif result.plan is not None:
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

    def _tool_execute(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """只执行 _compiled。没有计划就失败，不会自己拼 SQL。"""
        if self._compiled is None:
            return {"ok": False, "issues": ["no_compiled_plan"], "rows": [], "row_count": 0}
        raw = self.planner.executor.execute(self._compiled)
        if "row_count" not in raw:
            raw = dict(raw)
            raw["row_count"] = len(raw.get("rows") or [])
        return raw
