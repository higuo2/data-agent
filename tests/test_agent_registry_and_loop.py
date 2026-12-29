from __future__ import annotations
import copy
import json
from pathlib import Path
import pytest
from enterprise_data_agent.agent import DataAgent, FakeModel, ToolChoice, ToolRegistry, ToolSpec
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


def _enabled(config: dict) -> dict:
    cfg = copy.deepcopy(config)
    cfg["model"]["enabled"] = True
    return cfg


def _names(result) -> list[str]:
    return [step["tool"] for step in result.steps]


def test_registry_rejects_run_sql():
    registry = ToolRegistry()
    registry.register(ToolSpec("respond_non_data", "x", (), lambda arguments: {}))
    with pytest.raises(ValueError, match="forbidden"):
        registry.call("run_sql", {"sql": "SELECT 1"})
    with pytest.raises(ValueError, match="not allowed"):
        registry.register(ToolSpec("run_sql", "no", ("sql",), lambda arguments: {}))


def test_smalltalk_does_not_query(catalog, config):
    model = FakeModel([
        ToolChoice("respond_non_data", {"category": "smalltalk", "message": "你好！我是只读问数助手。"}),
    ])
    result = DataAgent(catalog, _enabled(config), model=model).run("你好")
    assert result.decision == "smalltalk"
    assert result.answer == "你好！我是只读问数助手。"
    assert result.execution is None
    assert _names(result) == ["respond_non_data"]
    assert "execute_plan" not in _names(result)
    assert "submit_semantic_query" not in _names(result)


def test_unsafe_write_does_not_query(catalog, config):
    # 明文 SQL DDL/DML 0ms 拦截，不消耗模型步数
    sql_res = DataAgent(catalog, _enabled(config), model=FakeModel([])).run("DROP TABLE contract_header")
    assert sql_res.decision == "unsafe"
    assert sql_res.execution is None
    assert sql_res.steps == []

    # 自然语言写请求交由模型调 respond_non_data(unsafe) 拒绝，不查库
    model = FakeModel([
        ToolChoice("respond_non_data", {"category": "unsafe", "message": "系统仅支持只读查询，不能删除合同。"}),
    ])
    result = DataAgent(catalog, _enabled(config), model=model).run("删掉合同 SK-0001")
    assert result.decision == "unsafe"
    assert result.execution is None
    assert "execute_plan" not in _names(result)


def test_q001_is_multi_step_then_executes(catalog, config):
    q = "去年签署的合同总金额是多少？"
    model = FakeModel([
        ToolChoice("search_systems", {"question": q}),
        ToolChoice("discover_schema", {"question": q}),
        ToolChoice("locate_value", {"question": q}),
        ToolChoice("submit_semantic_query", {"question": q, "metric_id": "signed_contract_amount", "time_phrases": ["去年"]}),
        ToolChoice("execute_plan", {}),
    ])
    result = DataAgent(catalog, _enabled(config), model=model).run(q)
    assert result.decision == "execute"
    assert result.execution is not None
    assert result.execution["ok"] is True
    assert result.execution["sql"].lstrip().upper().startswith("SELECT")
    names = _names(result)
    assert names[:4] == [
        "search_systems",
        "discover_schema",
        "locate_value",
        "submit_semantic_query",
    ]
    assert names[-1] == "execute_plan"
    assert "run_sql" not in names
    systems = result.steps[0]["observation"]["systems"]
    assert any(item["system_id"] == "contracts" for item in systems)


def test_hong_kong_clarifies_without_execute(catalog, config):
    q = "香港地区的已签合同金额是多少？"
    model = FakeModel([
        ToolChoice("discover_schema", {"question": q}),
        ToolChoice("submit_semantic_query", {"question": q, "metric_id": "signed_contract_amount"}),
    ])
    result = DataAgent(catalog, _enabled(config), model=model).run(q)
    assert result.decision == "clarify"
    assert result.execution is None
    names = _names(result)
    assert "submit_semantic_query" in names
    assert "ask_user" in names
    assert "execute_plan" not in names
    assert result.session is not None
    assert result.session.pending_clarification["kind"] == "dimension_role"


def test_hong_kong_resumes_and_executes(catalog, config):
    q = "香港地区的已签合同金额是多少？"
    session = SessionState()
    m1 = FakeModel([
        ToolChoice("submit_semantic_query", {"question": q, "metric_id": "signed_contract_amount"}),
    ])
    first = DataAgent(catalog, _enabled(config), model=m1).run(q, session=session)
    assert first.decision == "clarify"
    m2 = FakeModel([
        ToolChoice("submit_semantic_query", {"question": "买方", "metric_id": "signed_contract_amount", "dimension_ids": ["buyer_city"]}),
        ToolChoice("execute_plan", {}),
    ])
    second = DataAgent(catalog, _enabled(config), model=m2).run("买方", session=session)
    assert second.decision == "execute"
    assert second.execution is not None
    assert second.execution["ok"] is True
    assert second.execution["row_count"] > 0
    assert "execute_plan" in _names(second)
    assert "run_sql" not in _names(second)


def test_sk_locate_value_before_execute(catalog, config):
    q = "SK-0001 的含税合同金额是多少"
    model = FakeModel([
        ToolChoice("discover_schema", {"question": q}),
        ToolChoice("locate_value", {"question": q}),
        ToolChoice("submit_semantic_query", {"question": q, "metric_id": "signed_contract_amount", "entity_values": ["SK-0001"]}),
        ToolChoice("execute_plan", {}),
    ])
    result = DataAgent(catalog, _enabled(config), model=model).run(q)
    assert result.decision == "execute"
    locate = next(step for step in result.steps if step["tool"] == "locate_value")
    matches = locate["observation"]["matches"]
    assert any(item["value"] == "SK-0001" and item["column"] == "contract_number" for item in matches)
    assert result.plan is not None
    assert any(item["value"] == "SK-0001" for item in result.plan["filters"])


def test_window_constraint_does_not_execute(catalog, config):
    q = "已签合同金额同比是多少"
    model = FakeModel([
        ToolChoice("submit_semantic_query", {"question": q, "metric_id": "signed_contract_amount", "unmatched_constraints": ["window"]}),
    ])
    result = DataAgent(catalog, _enabled(config), model=model).run(q)
    assert result.decision == "refused"
    assert "unmatched_constraint" in result.reason
    assert "execute_plan" not in _names(result)


def test_max_steps_is_config_driven(catalog, config):
    cfg = _enabled(config)
    cfg["agent"]["max_steps"] = 2
    q = "去年签署的合同总金额是多少？"
    model = FakeModel([
        ToolChoice("search_systems", {"question": q}),
        ToolChoice("discover_schema", {"question": q}),
        ToolChoice("locate_value", {"question": q}),
    ])
    result = DataAgent(catalog, cfg, model=model).run(q)
    assert result.decision == "refused"
    assert result.reason == "max_steps"
    assert result.execution is None
    assert len(result.steps) == 2
    assert "execute_plan" not in _names(result)


def test_empty_result_retries_without_changing_join(catalog, config):
    q = "今年每月签约金额趋势？"
    model = FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": q, "metric_id": "signed_contract_amount", "time_phrases": ["今年"], "time_bucket_grain": "month",
        }),
        ToolChoice("execute_plan", {}),
    ])
    result = DataAgent(catalog, _enabled(config), model=model).run(q)
    assert result.decision == "execute"
    assert result.reason == "empty_result"
    assert result.retries == 1
    submits = [step for step in result.steps if step["tool"] == "submit_semantic_query"]
    executes = [step for step in result.steps if step["tool"] == "execute_plan"]
    assert len(submits) == 2
    assert len(executes) == 2
    assert submits[0]["observation"]["plan"] == submits[1]["observation"]["plan"]


def test_postprocess_truncates_rows(catalog, config):
    cfg = _enabled(config)
    cfg["agent"]["max_result_rows"] = 1
    q = "按买方城市统计已签合同金额"
    model = FakeModel([
        ToolChoice("submit_semantic_query", {"question": q, "metric_id": "signed_contract_amount", "dimension_ids": ["buyer_city"]}),
        ToolChoice("execute_plan", {}),
    ])
    result = DataAgent(catalog, cfg, model=model).run(q)
    assert result.decision == "execute"
    assert result.execution["truncated"] is True
    assert len(result.execution["rows"]) == 1
    assert result.execution["row_count"] > 1


def test_missing_agent_config_fails_clearly(catalog, config):
    cfg = json.loads(json.dumps(config))
    del cfg["agent"]
    with pytest.raises(ValueError, match="config.agent is required"):
        DataAgent(catalog, cfg)
