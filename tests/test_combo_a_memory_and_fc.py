from __future__ import annotations
import copy
import io
import json
import urllib.error
from pathlib import Path
import pytest
from enterprise_data_agent.agent import DataAgent, FakeModel, ToolChoice
from enterprise_data_agent.agent.model import HttpModel, model_config
from enterprise_data_agent.catalog import Catalog
from enterprise_data_agent.plan import SessionState

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "testdata" / "fixture"


@pytest.fixture(scope="module")
def catalog() -> Catalog:
    return Catalog.load(FIXTURE / "catalog.json", umodel_pack=ROOT / "models")


@pytest.fixture(scope="module")
def config() -> dict:
    return json.loads((ROOT / "config/default.json").read_text(encoding="utf-8"))


def _model_cfg(config: dict) -> dict:
    cfg = copy.deepcopy(config)
    cfg["model"]["enabled"] = True
    return cfg


class _RecordingModel(FakeModel):
    """记录每次 choose() 收到的话术轨迹与 tools JSON Schema，用于断言多轮记忆与原生 Function Calling。"""

    def __init__(self, choices: list[ToolChoice]):
        super().__init__(choices)
        self.seen_steps: list[list[dict]] = []
        self.seen_tools: list[list[dict] | None] = []

    def choose(self, question: str, steps: list[dict], tools: list[dict] | None = None) -> ToolChoice:
        self.seen_steps.append(copy.deepcopy(steps))
        self.seen_tools.append(copy.deepcopy(tools))
        return super().choose(question, steps, tools=tools)


def test_multi_turn_conversational_memory_and_followup_drilldown(catalog, config):
    session = SessionState()
    cfg = _model_cfg(config)

    # Turn 1: 完整问句
    q1 = "2025 年按币种看，已签署的合同金额分别是多少？"
    m1 = _RecordingModel([
        ToolChoice("discover_schema", {"question": q1}),
        ToolChoice("submit_semantic_query", {
            "question": q1,
            "metric_id": "signed_contract_amount",
            "time_phrases": ["2025年"],
            "system_id": "contracts",
        }),
        ToolChoice("execute_plan", {}),
        ToolChoice("final_answer", {"summary": "2025 年已签署合同金额按币种已统计完毕。"}),
    ])
    r1 = DataAgent(catalog, cfg, model=m1).run(q1, session=session)
    assert r1.decision == "execute"
    assert len(session.history) == 1
    assert session.history[0]["question"] == q1
    assert session.history[0]["queries"][0]["metric_ids"] == ["signed_contract_amount"]
    assert "signed_contract_amount" in session.recent_metric_ids()
    # Turn 1 尚无前序历史，模型步骤里不应注入 conversation_history
    assert not any(s.get("tool") == "conversation_history" for s in m1.seen_steps[0])

    # Turn 2: 简短口语追问（问句中完全不含「合同/签约」等指标词，靠会话连续性合法放行）
    q2 = "只看其中美元的呢？"
    m2 = _RecordingModel([
        ToolChoice("submit_semantic_query", {
            "question": q2,
            "metric_id": "signed_contract_amount",
            "time_phrases": ["2025年"],
            "currency_codes": ["USD"],
            "system_id": "contracts",
        }),
        ToolChoice("execute_plan", {}),
        ToolChoice("final_answer", {"summary": "2025 年美元已签署合同金额已统计。"}),
    ])
    r2 = DataAgent(catalog, cfg, model=m2).run(q2, session=session)
    assert r2.decision == "execute"
    assert r2.execution is not None and r2.execution["ok"] is True
    assert r2.plan is not None and r2.plan["currency_policy"]["currency_value"] == "USD"
    # 模型可见轨迹前置了 conversation_history，但对外 AgentResult.steps 不受污染
    assert m2.seen_steps[0][0]["tool"] == "conversation_history"
    assert m2.seen_steps[0][0]["observation"]["recent_turns"][0]["question"] == q1
    assert all(s["tool"] != "conversation_history" for s in r2.steps)
    assert len(session.history) == 2

    # Turn 3: 继续下钻按买方城市拆分
    q3 = "那按买方城市再拆一下呢？"
    m3 = _RecordingModel([
        ToolChoice("submit_semantic_query", {
            "question": q3,
            "metric_id": "signed_contract_amount",
            "dimension_ids": ["buyer_city"],
            "time_phrases": ["2025年"],
            "currency_codes": ["USD"],
            "system_id": "contracts",
        }),
        ToolChoice("execute_plan", {}),
        ToolChoice("final_answer", {"summary": "已按买方城市拆分 2025 年美元已签合同金额。"}),
    ])
    r3 = DataAgent(catalog, cfg, model=m3).run(q3, session=session)
    assert r3.decision == "execute"
    assert r3.execution is not None and r3.execution["ok"] is True
    assert r3.execution["semantic_columns"]["dim_0"] == "buyer_city"
    assert len(session.history) == 3

    # 历史窗口受 config.agent.max_history_turns 有界裁剪，不无限增长
    session.record_turn({"question": "q4", "decision": "execute", "answer": None, "queries": []}, max_turns=2)
    assert len(session.history) == 2
    assert session.history[-1]["question"] == "q4"

    # 红线不放松：新会话（无 history）或切换到未在历史出现过的无关指标仍被零证据闸拦截
    fresh_m = FakeModel([
        ToolChoice("discover_schema", {"question": "我们目前的 headcount 是多少？"}),
        ToolChoice("submit_semantic_query", {
            "question": "我们目前的 headcount 是多少？",
            "metric_id": "crm_customers_count",
        }),
    ])
    fresh_res = DataAgent(catalog, cfg, model=fresh_m).run("我们目前的 headcount 是多少？", session=SessionState())
    assert fresh_res.decision == "refused"
    assert fresh_res.reason == "insufficient_evidence"


def test_openai_tools_schema_and_native_prompt_hygiene(catalog, config):
    agent = DataAgent(catalog, _model_cfg(config), model=FakeModel([]))
    tools = agent.registry.openai_tools()
    names = {item["function"]["name"] for item in tools}
    assert "run_sql" not in names
    assert "ask_user" not in names  # ask_user 由编译器内部触发，绝不暴露给模型直接调用
    assert {
        "route", "search_systems", "discover_schema", "locate_value",
        "list_dimension_values", "submit_semantic_query", "execute_plan",
        "compare_results", "final_answer",
    }.issubset(names)

    submit_schema = next(item["function"]["parameters"] for item in tools if item["function"]["name"] == "submit_semantic_query")
    assert submit_schema["additionalProperties"] is False
    props = submit_schema["properties"]
    for allowed_key in (
        "question", "metric_id", "dimension_ids", "dimension_filters", "time_bucket_grain",
        "time_phrases", "currency_codes", "comparisons", "top_n", "sort_order",
        "entity_values", "include_mapping", "system_id",
    ):
        assert allowed_key in props
    for forbidden_key in ("sql", "joins", "field_id", "in_values"):
        assert forbidden_key not in props

    # native_tool_prompt 比传统大段落 tool_prompt 明显更精简，且不含夹具硬编码
    native_p = config["model"]["native_tool_prompt"]
    legacy_p = config["model"]["tool_prompt"]
    assert len(native_p) < len(legacy_p)
    for leaky in ("O0001", "C001", "HIRED", "候选人"):
        assert leaky not in native_p

    # 配置校验：非法 tool_calling 或 max_history_turns 明确报错
    bad_tc = copy.deepcopy(config)
    bad_tc["model"]["tool_calling"] = "invalid_mode"
    with pytest.raises(ValueError, match="tool_calling"):
        model_config(bad_tc)

    bad_hist = copy.deepcopy(config)
    bad_hist["agent"]["max_history_turns"] = -1
    with pytest.raises(ValueError, match="max_history_turns"):
        DataAgent(catalog, bad_hist)


def test_http_model_native_function_calling_and_400_fallback(config, monkeypatch):
    cfg = _model_cfg(config)
    cfg["model"]["base_url"] = "https://mock.local/v1"
    cfg["model"]["name"] = "mock-model"
    cfg["model"]["tool_calling"] = "auto"
    settings = model_config(cfg)

    sample_tools = [
        {
            "type": "function",
            "function": {
                "name": "discover_schema",
                "description": "Find tables",
                "parameters": {"type": "object", "properties": {"question": {"type": "string"}}, "required": ["question"]},
            },
        }
    ]

    # 1. 原生 tool_calls 正常路径：发 tools + native_tool_prompt，正确解析 tool_calls[0]
    sent_bodies: list[dict] = []

    class _FakeResp:
        def __init__(self, payload: dict):
            self._data = json.dumps(payload).encode("utf-8")

        def read(self) -> bytes:
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen_native(req, timeout=30):
        body = json.loads(req.data.decode("utf-8"))
        sent_bodies.append(body)
        return _FakeResp({
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "discover_schema",
                            "arguments": json.dumps({"question": "已签署合同金额"}, ensure_ascii=False),
                        },
                    }],
                }
            }]
        })

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen_native)
    client = HttpModel(settings, "dummy-key")
    choice = client.choose("合同金额是多少？", [], tools=sample_tools)
    assert choice.name == "discover_schema"
    assert choice.arguments == {"question": "已签署合同金额"}
    assert "tools" in sent_bodies[0] and sent_bodies[0]["tool_choice"] == "auto"
    assert sent_bodies[0]["messages"][0]["content"] == settings["native_tool_prompt"]

    # 2. HTTP 400 自动降级路径：首次带 tools 遇 400 → 记住并降级回 JSON 文本模式，后续不再发 tools
    fallback_bodies: list[dict] = []

    def fake_urlopen_fallback(req, timeout=30):
        body = json.loads(req.data.decode("utf-8"))
        fallback_bodies.append(body)
        if "tools" in body:
            raise urllib.error.HTTPError(
                req.full_url, 400, "tools unsupported", {}, io.BytesIO(b'{"error":"tools not supported"}'),
            )
        return _FakeResp({
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": json.dumps({"tool": "execute_plan", "arguments": {}}),
                }
            }]
        })

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen_fallback)
    client2 = HttpModel(settings, "dummy-key")
    c1 = client2.choose("q1", [], tools=sample_tools)
    c2 = client2.choose("q2", [], tools=sample_tools)
    assert c1.name == "execute_plan" and c2.name == "execute_plan"
    assert len(fallback_bodies) == 3  # 第 1 次试 native 遇 400 + 第 1 次降级 JSON + 第 2 次直接 JSON
    assert "tools" in fallback_bodies[0]
    assert "tools" not in fallback_bodies[1]
    assert "tools" not in fallback_bodies[2]
    assert fallback_bodies[1]["messages"][0]["content"] == settings["tool_prompt"]


def test_default_config_is_clean_and_merges_lexical_legacy_without_overwriting_overrides():
    from enterprise_data_agent.catalog import merge_lexical_legacy

    raw = json.loads((ROOT / "config" / "default.json").read_text(encoding="utf-8"))
    # default.json 本身不再夹杂 102 行手写 char_fold 与冻结词法短语表
    assert "char_fold" not in raw["slot_filling"]
    assert "row_sample_phrases" not in raw["query_plan"]
    assert raw["lexical_legacy_file"] == "lexical_legacy.json"

    merged = merge_lexical_legacy(raw)
    assert "買" in merged["slot_filling"]["char_fold"]
    assert "列出" in merged["query_plan"]["row_sample_phrases"]

    # 调用方显式清空 char_fold 时不得被 legacy 覆盖
    override = copy.deepcopy(raw)
    override["slot_filling"]["char_fold"] = {}
    assert merge_lexical_legacy(override)["slot_filling"]["char_fold"] == {}

