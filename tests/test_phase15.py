from __future__ import annotations
import copy
import json
import os
from pathlib import Path
import pytest
from enterprise_data_agent.agent import DataAgent, FakeModel, ToolChoice
from enterprise_data_agent.__main__ import merge_config
from enterprise_data_agent.agent.model import choose_messages, load_env_file, model_config, open_model, phrase_messages
from enterprise_data_agent.catalog.ontology_profile import _value_ambiguity
from enterprise_data_agent.retrieve import AmbiguityDetector
from enterprise_data_agent.catalog import Catalog
from enterprise_data_agent.plan import QueryPlanner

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


def test_refused_with_pending_clarification_is_relabeled(catalog, config):
    # 已产生澄清的轮次不许报 refused：标签自相矛盾（live 实测 C 类）。
    agent = DataAgent(catalog, config)
    agent._session.pending_clarification = {
        "kind": "metric", "question": "你这里的“销售额”采用哪一种口径？", "options": ["net_sales"],
    }
    result = agent._finish("各地区销售额是多少？", "refused", "model_output_rejected")
    assert result.decision == "clarify"
    assert result.reason == "你这里的“销售额”采用哪一种口径？"
    clean = DataAgent(catalog, config)._finish("q", "refused", "model_output_rejected")
    assert clean.decision == "refused"


def test_expired_mapping_answers_with_caveat_via_agent(catalog, config):
    result = DataAgent(catalog, config).run("PTY-001-OLD 现在属于哪个客户？")
    assert result.decision == "answer_with_caveat"
    assert result.execution is not None
    assert result.execution["expired"] == {"canonical": "C001", "valid_to": "2023-12-31"}
    assert "2023-12-31" in result.reason


def test_invalid_top_n_gets_observation_and_can_recover(catalog, config):
    # live 实测：模型给「最高」题提交非法 top_n，整轮被硬拒。字段形状错误应
    # 记 not-accepted 观察并让模型改错重交，而不是终止（有界于 max_steps）。
    result = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "哪个客户的已签合同额最高？",
            "metric_id": "signed_contract_amount",
            "top_n": -1,
        }),
        ToolChoice("submit_semantic_query", {
            "question": "哪个客户的已签合同额最高？",
            "metric_id": "signed_contract_amount",
            "top_n": 1,
        }),
        ToolChoice("execute_plan", {}),
    ])).run("哪个客户的已签合同额最高？")
    assert result.decision == "execute"
    rejected = [
        step for step in result.steps
        if step["tool"] == "submit_semantic_query" and step["observation"].get("accepted") is False
    ]
    assert len(rejected) == 1
    assert "top_n" in str(rejected[0]["observation"]["reason"])
    assert result.execution["ok"] is True


def test_persistent_invalid_top_n_stops_bounded(catalog, config):
    # 模型反复提交同样的非法字段：不许无限循环，预算耗尽即停，且不查库。
    def bad() -> ToolChoice:
        return ToolChoice("submit_semantic_query", {
            "question": "哪个客户的已签合同额最高？",
            "metric_id": "signed_contract_amount",
            "top_n": 0.5,
        })

    result = DataAgent(catalog, _enabled(config), FakeModel([bad() for _ in range(20)])).run(
        "哪个客户的已签合同额最高？")
    assert result.decision == "refused"
    assert result.reason == "max_steps"
    assert result.execution is None
    submits = [step for step in result.steps if step["tool"] == "submit_semantic_query"]
    assert submits
    assert all(step["observation"].get("accepted") is False for step in submits)


def test_system_mismatch_is_retriable_and_can_recover(catalog, config):
    # live 实测 Q038 三次复发：模型选错 system_id 被整轮终止。系统选择属于
    # AGENTS.md 允许的重试字段：清掉错选的 system_id 后让模型重交，有界于 max_steps。
    result = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "去年签署的合同总金额是多少？",
            "metric_id": "signed_contract_amount",
            "system_id": "sales",
        }),
        ToolChoice("submit_semantic_query", {
            "question": "去年签署的合同总金额是多少？",
            "metric_id": "signed_contract_amount",
        }),
        ToolChoice("execute_plan", {}),
    ])).run("去年签署的合同总金额是多少？")
    assert result.decision == "execute"
    assert result.execution["ok"] is True
    submits = [step for step in result.steps if step["tool"] == "submit_semantic_query"]
    assert any("system_mismatch" in str(step["observation"].get("reason") or "") for step in submits)


def test_persistent_system_mismatch_stops_bounded(catalog, config):
    # 模型每次都重选同一个错系统：清掉也挡不住它再填，预算耗尽即停，不查库。
    def bad() -> ToolChoice:
        return ToolChoice("submit_semantic_query", {
            "question": "去年签署的合同总金额是多少？",
            "metric_id": "signed_contract_amount",
            "system_id": "sales",
        })

    result = DataAgent(catalog, _enabled(config), FakeModel([bad() for _ in range(20)])).run(
        "去年签署的合同总金额是多少？")
    assert result.decision == "refused"
    assert result.reason == "max_steps"
    assert result.execution is None
    assert "execute_plan" not in _names(result)


def test_unknown_value_clarification_feeds_back_to_model_once(catalog, config):
    # live 实测 Q015：模型把「每个」塞进取值槽位被维域拒绝。先把拒绝喂回模型
    # 改错一次（清空请求里的取值字段重交），仍澄清才面向用户。
    result = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "每个客户的订单金额总和是多少？",
            "metric_id": "booked_order_amount",
            "dimension_ids": ["order_customer"],
            "in_values": ["每个"],
        }),
        ToolChoice("submit_semantic_query", {
            "question": "每个客户的订单金额总和是多少？",
            "metric_id": "booked_order_amount",
            "dimension_ids": ["order_customer"],
        }),
        ToolChoice("execute_plan", {}),
    ])).run("每个客户的订单金额总和是多少？")
    assert result.decision == "execute"
    assert result.execution["ok"] is True
    assert "ask_user" not in _names(result)


def test_unknown_value_from_question_still_clarifies_user_after_one_retry(catalog, config):
    # 问句自身的取值（华南）不在维域：模型改错重交一次后词法仍抽出它，
    # 必须面向用户澄清，不无限重试、不静默丢值执行。
    result = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "比较华南和香港的买方签约合同额。",
            "metric_id": "signed_contract_amount",
            "dimension_ids": ["buyer_city"],
            "in_values": ["华南", "香港"],
        }),
        ToolChoice("submit_semantic_query", {
            "question": "比较华南和香港的买方签约合同额。",
            "metric_id": "signed_contract_amount",
            "dimension_ids": ["buyer_city"],
            "in_values": ["香港"],
        }),
        ToolChoice("execute_plan", {}),
    ])).run("比较华南和香港的买方签约合同额。")
    assert result.decision == "clarify"
    assert "华南" in result.reason
    submits = [step for step in result.steps if step["tool"] == "submit_semantic_query"]
    assert len(submits) == 2


def _clear_model_env(monkeypatch) -> None:
    for name in (
        "DATA_AGENT_MODEL_ENABLED",
        "OPENAI_BASE_URL",
        "OPENAI_MODEL",
        "OPENAI_API_KEY",
        "DATA_AGENT_TIMEOUT_SECONDS",
        "DATA_AGENT_MAX_TOKENS",
    ):
        monkeypatch.delenv(name, raising=False)


def test_model_config_requires_fields_and_bounds(config, monkeypatch):
    _clear_model_env(monkeypatch)
    assert model_config(config)["base_url"] == ""
    assert model_config(config)["name"] == ""
    assert "http" not in json.dumps(config["model"])
    broken = copy.deepcopy(config)
    del broken["model"]["api_key_env"]
    with pytest.raises(ValueError, match="api_key_env"):
        model_config(broken)
    broken = copy.deepcopy(config)
    broken["model"]["timeout_seconds"] = 500
    with pytest.raises(ValueError, match="timeout_seconds"):
        model_config(broken)
    broken = copy.deepcopy(config)
    broken["model"]["max_tokens"] = 9000
    with pytest.raises(ValueError, match="max_tokens"):
        model_config(broken)


def test_route_without_question_still_classifies(catalog, config):
    result = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("route", {}),
    ])).run("你好")
    assert result.decision == "smalltalk"
    assert result.execution is None
    assert result.steps[0]["arguments"]["question"] == "你好"


def test_discover_schema_returns_registered_english_ids(catalog, config):
    observed = DataAgent(catalog, config)._tool_discover_schema({"question": "去年签署的合同总金额是多少？"})
    assert "signed_contract_amount" in {item["metric_id"] for item in observed["metrics"]}
    assert all(str(item["metric_id"]).isascii() for item in observed["metrics"])
    assert all(str(item["dimension_id"]).isascii() for item in observed["dimensions"])


def test_tool_prompt_names_tools_and_semantic_fields(config):
    prompt = config["model"]["tool_prompt"]
    for name in (
        "route", "search_systems", "discover_schema", "locate_value",
        "ask_user", "submit_semantic_query", "execute_plan",
    ):
        assert name in prompt
    assert "你好" in prompt
    assert "必须先调用 discover_schema" in prompt
    assert "严禁在 metric_id 或 dimension_ids 中填写中文名称" in prompt
    assert "execute_plan 不接受任何 plan 参数" in prompt
    assert "不要调用 ask_user" in prompt
    assert "各只调用一次" in prompt
    assert "正整数" in prompt
    assert "真实取值" in prompt
    assert "每个指标各提交一次" in prompt
    assert "不要用相同参数重复调用" in prompt
    for field in (
        "question", "metric_id", "dimension_ids", "time_bucket_grain", "time_phrases",
        "currency_codes", "comparisons", "in_values", "top_n", "entity_values", "system_id",
    ):
        assert field in prompt


def test_prompts_limits_and_clarification_text_come_from_config(catalog, config, monkeypatch):
    _clear_model_env(monkeypatch)
    settings = model_config(config)
    assert choose_messages(settings, "q", [])[0]["content"] == config["model"]["tool_prompt"]
    assert phrase_messages(settings, "q", ["a"])[0]["content"] == config["model"]["phrase_prompt"]
    changed = copy.deepcopy(config)
    changed["model"]["tool_prompt"] = "只返回工具 JSON。"
    assert choose_messages(model_config(changed), "q", [])[0]["content"] == "只返回工具 JSON。"
    changed["model"]["tool_prompt"] = ""
    with pytest.raises(ValueError, match="tool_prompt"):
        model_config(changed)
    over = copy.deepcopy(config)
    over["query_plan"]["row_sample_limit"] = over["query_plan"]["row_sample_limit_max"] + 1
    with pytest.raises(ValueError, match="row_sample_limit"):
        QueryPlanner(catalog, over)
    doc = _value_ambiguity("香港", ["buyer_city", "seller_city"], "哪一列的{value}")
    assert doc["spec"]["clarification_question"] == "哪一列的{value}"
    found = AmbiguityDetector(
        {"ambiguity_cases": [{"value": "香港", "candidate_roles": ["buyer", "seller"]}], "dimensions": []},
        {"role_question": "请说明{value}的角色"},
    ).detect("香港")
    assert found["question"] == "请说明香港的角色"


def test_env_file_fills_a_missing_key_and_does_not_override(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sentinel")
    monkeypatch.delenv("OPENAI_API_KEY")
    path = tmp_path / ".env"
    path.write_text('OPENAI_API_KEY="from-file"\n', encoding="utf-8")
    load_env_file(path)
    assert os.environ["OPENAI_API_KEY"] == "from-file"
    path.write_text("OPENAI_API_KEY=other\n", encoding="utf-8")
    load_env_file(path)
    assert os.environ["OPENAI_API_KEY"] == "from-file"


def test_enabled_without_endpoint_does_not_guess_a_vendor(catalog, config, monkeypatch):
    _clear_model_env(monkeypatch)
    question = "去年签署的合同总金额是多少？"
    missing_url = DataAgent(catalog, _enabled(config)).run(question)
    assert missing_url.reason == "model_base_url_missing"
    assert missing_url.execution is None and missing_url.steps == []

    monkeypatch.setenv("OPENAI_BASE_URL", "https://gateway.example/v1")
    missing_model = DataAgent(catalog, _enabled(config)).run(question)
    assert missing_model.reason == "model_name_missing"
    assert missing_model.execution is None

    monkeypatch.setenv("OPENAI_MODEL", "any-model")
    missing_key = DataAgent(catalog, _enabled(config)).run(question)
    assert missing_key.reason == "model_api_key_missing"
    assert missing_key.execution is None and missing_key.steps == []


def test_endpoint_and_model_come_from_the_environment(config, monkeypatch):
    _clear_model_env(monkeypatch)
    monkeypatch.setenv("DATA_AGENT_MODEL_ENABLED", "true")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://gateway.example/v1/")
    monkeypatch.setenv("OPENAI_MODEL", "vendor-model-a")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    client, reason = open_model(config)
    assert reason is None and client is not None
    assert client.settings["base_url"] == "https://gateway.example/v1"
    assert client.settings["name"] == "vendor-model-a"


def test_local_config_supplies_the_three_connection_fields_until_env_overrides(config, monkeypatch):
    _clear_model_env(monkeypatch)
    local = copy.deepcopy(config)
    local["model"]["enabled"] = True
    local["model"]["base_url"] = "https://gateway.example/v1/"
    local["model"]["name"] = "from-file"
    local["model"]["api_key"] = "file-key"
    client, reason = open_model(local)
    assert reason is None and client is not None
    assert client.settings["base_url"] == "https://gateway.example/v1"
    assert client.settings["name"] == "from-file"
    assert client.api_key == "file-key"
    monkeypatch.setenv("OPENAI_BASE_URL", "https://other.example/v1")
    monkeypatch.setenv("OPENAI_MODEL", "from-env")
    monkeypatch.setenv("OPENAI_API_KEY", "env-key")
    client, reason = open_model(local)
    assert reason is None and client is not None
    assert client.settings["base_url"] == "https://other.example/v1"
    assert client.settings["name"] == "from-env"
    assert client.api_key == "env-key"
    merged = merge_config(config, {"model": {"name": "from-file", "api_key": "file-key"}})
    assert merged["model"]["name"] == "from-file"
    assert merged["model"]["api_key"] == "file-key"
    assert merged["model"]["provider"] == "openai"


def test_env_switch_turns_the_model_on_without_editing_json(catalog, config, monkeypatch):
    _clear_model_env(monkeypatch)
    monkeypatch.setenv("DATA_AGENT_MODEL_ENABLED", "true")
    result = DataAgent(catalog, config, FakeModel([ToolChoice("execute_plan", {})])).run("你好")
    assert result.decision == "smalltalk"
    assert result.steps == []


def test_repeated_discover_schema_is_not_called_again(catalog, config):
    question = "去年签署的合同总金额是多少？"
    result = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("discover_schema", {"question": question}),
        ToolChoice("discover_schema", {"question": question}),
        ToolChoice("submit_semantic_query", {"question": question, "metric_id": "signed_contract_amount"}),
        ToolChoice("execute_plan", {}),
    ])).run(question)
    assert result.steps[1]["tool"] == "discover_schema"
    assert result.steps[1]["observation"]["accepted"] is False
    assert result.decision == "execute"


def test_model_ask_user_does_not_abort(catalog, config):
    question = "去年签署的合同总金额是多少？"
    result = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("ask_user", {}),
        ToolChoice("submit_semantic_query", {"question": question, "metric_id": "signed_contract_amount"}),
        ToolChoice("execute_plan", {}),
    ])).run(question)
    assert result.steps[0]["tool"] == "ask_user"
    assert result.steps[0]["arguments"] == {}
    assert result.steps[0]["observation"]["accepted"] is False
    assert "ask_user missing arguments" not in result.reason
    assert result.decision == "execute"


def test_execute_plan_without_compiled_plan_is_redirected(catalog, config):
    question = "去年签署的合同总金额是多少？"
    result = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("execute_plan", {}),
        ToolChoice("submit_semantic_query", {"question": question, "metric_id": "signed_contract_amount"}),
        ToolChoice("execute_plan", {}),
    ])).run(question)
    first = result.steps[0]
    assert first["tool"] == "execute_plan"
    assert first["arguments"] == {}
    assert first["observation"]["accepted"] is False
    assert "submit_semantic_query" in first["observation"]["reason"]
    assert result.decision == "execute"
    assert result.execution is not None and result.execution["ok"] is True


def test_execute_plan_drops_a_rewritten_plan(catalog, config):
    question = "去年签署的合同总金额是多少？"
    result = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {"question": question, "metric_id": "signed_contract_amount"}),
        ToolChoice("execute_plan", {"plan": {"time": {"start": "2022-01-01", "end_exclusive": "2023-01-01"}}}),
    ])).run(question)
    execute = next(step for step in result.steps if step["tool"] == "execute_plan")
    assert execute["arguments"] == {}
    assert result.decision == "execute"
    assert result.plan["time"]["start"] == "2025-01-01"
    assert "2022-01-01" not in result.execution["params"]


def test_fake_model_executes_a_certified_metric(catalog, config):
    question = "去年签署的合同总金额是多少？"
    model = FakeModel([
        ToolChoice("submit_semantic_query", {"question": question, "metric_id": "signed_contract_amount"}),
        ToolChoice("execute_plan", {}),
    ])
    result = DataAgent(catalog, _enabled(config), model).run(question)
    assert result.decision == "execute"
    assert result.execution is not None and result.execution["ok"] is True
    assert "run_sql" not in _names(result)


def test_run_sql_joins_and_unknown_metric_do_not_execute(catalog, config):
    cfg = _enabled(config)
    question = "去年签署的合同总金额是多少？"
    sql = DataAgent(catalog, cfg, FakeModel([
        ToolChoice("run_sql", {"sql": "SELECT 1"}),
    ])).run(question)
    assert sql.decision == "refused" and sql.reason == "tool_not_allowed:run_sql"
    assert sql.execution is None

    joins = DataAgent(catalog, cfg, FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": question,
            "metric_id": "signed_contract_amount",
            "joins": [{"relationship_id": "contract_to_terms"}],
        }),
    ])).run(question)
    assert joins.execution is None and "cannot include" in joins.reason

    unknown = DataAgent(catalog, cfg, FakeModel([
        ToolChoice("submit_semantic_query", {"question": question, "metric_id": "not_a_metric"}),
        ToolChoice("execute_plan", {}),
    ])).run(question)
    assert unknown.decision == "refused"
    assert unknown.reason == "metric_not_certified"
    assert "execute_plan" not in _names(unknown)


def test_rejected_metric_keeps_an_earlier_compiled_plan(catalog, config):
    question = "去年签署的合同总金额是多少？"
    result = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {"question": question, "metric_id": "signed_contract_amount"}),
        ToolChoice("submit_semantic_query", {"question": question, "metric_id": "not_a_metric"}),
        ToolChoice("execute_plan", {}),
    ])).run(question)
    assert result.decision == "execute"
    assert result.execution is not None and result.execution["ok"] is True
    assert result.plan["metrics"][0]["metric_id"] == "signed_contract_amount"
    assert result.session.semantic_request["metric_id"] == "signed_contract_amount"
    refused = next(
        step for step in result.steps
        if step["tool"] == "submit_semantic_query" and step["observation"].get("reason") == "metric_not_certified"
    )
    assert refused["observation"]["decision"] == "refused"


def test_fanout_refusal_does_not_execute_the_previous_plan(catalog, config):
    safe = "每个客户的订单金额总和是多少？"
    unsafe = "各个商品（SKU）分别贡献了多少订单金额？"
    result = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": safe,
            "metric_id": "booked_order_amount",
            "dimension_ids": ["order_customer"],
        }),
        ToolChoice("submit_semantic_query", {
            "question": unsafe,
            "metric_id": "booked_order_amount",
            "dimension_ids": ["order_customer"],
        }),
        ToolChoice("execute_plan", {}),
    ])).run(safe)
    assert result.decision == "refused"
    assert result.reason == "fanout_risk"
    assert result.execution is None
    assert "execute_plan" not in _names(result)


def test_system_mismatch_does_not_query(catalog, config):
    # 选错系统：不查库。现行为可改错（见上两个测试），模型执意 execute_plan 也拿不到计划。
    question = "去年签署的合同总金额是多少？"
    result = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": question,
            "metric_id": "signed_contract_amount",
            "system_id": "sales",
        }),
        ToolChoice("execute_plan", {}),
    ])).run(question)
    assert result.execution is None
    submits = [step for step in result.steps if step["tool"] == "submit_semantic_query"]
    assert any("system_mismatch" in str(step["observation"].get("reason") or "") for step in submits)
    assert not any(
        step["tool"] == "execute_plan" and step["observation"].get("ok")
        for step in result.steps
    )


def test_unknown_system_is_refused(catalog, config):
    result = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "去年签署的合同总金额是多少？",
            "metric_id": "signed_contract_amount",
            "system_id": "no_such_system",
        }),
    ])).run("去年签署的合同总金额是多少？")
    assert result.reason == "unknown_system"
    assert result.execution is None


def test_explore_and_denied_do_not_query(catalog, config):
    # 不挂口径歧义 case 的探索问句：固定 catalog_only，两种模式都不查表。
    question = "订单在哪些表有？"
    explore = DataAgent(catalog, config).run(question)
    assert explore.reason == "catalog_only"
    assert explore.execution is None
    assert "discover_schema" in _names(explore)
    assert "submit_semantic_query" not in _names(explore)
    submitted = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {"question": question, "metric_id": "signed_contract_amount"}),
        ToolChoice("execute_plan", {}),
    ])).run(question)
    assert submitted.reason == "catalog_only"
    assert submitted.execution is None
    assert "submit_semantic_query" not in _names(submitted)

    denied = DataAgent(catalog, config).run("列出所有员工的私人电话")
    assert denied.decision == "denied"
    assert denied.execution is None
    assert denied.steps[0]["tool"] == "route"
    assert "discover_schema" not in _names(denied)


def test_smalltalk_is_not_executed_when_the_model_asks(catalog, config):
    result = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("execute_plan", {}),
    ])).run("你好")
    assert result.decision == "smalltalk"
    assert result.execution is None


def test_natural_language_stops(catalog, config):
    result = DataAgent(catalog, _enabled(config), FakeModel([])).run("去年签署的合同总金额是多少？")
    assert result.reason == "model_output_rejected"
    assert result.execution is None


def test_hong_kong_keeps_metric_and_time_until_the_user_answers(catalog, config):
    question = "香港地区的已签合同金额是多少？"
    cfg = _enabled(config)
    first = DataAgent(catalog, cfg, FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": question,
            "metric_id": "signed_contract_amount",
            "time_bucket_grain": "month",
        }),
        ToolChoice("execute_plan", {}),
    ])).run(question)
    assert first.decision == "clarify"
    assert first.execution is None
    assert "execute_plan" not in _names(first)
    assert first.session is not None
    assert first.session.semantic_request["metric_id"] == "signed_contract_amount"
    assert first.session.semantic_request["time_bucket_grain"] == "month"

    second = DataAgent(catalog, cfg, FakeModel([])).run("买方", session=first.session)
    assert second.plan is not None
    assert second.plan["metrics"]
    # 问句没有每月/趋势这类粒度词，模型写的 month 不分组。
    assert second.plan["time_bucket"] is None
    assert second.execution is not None and second.execution["ok"] is True

    mismatched = DataAgent(catalog, cfg, FakeModel([
        ToolChoice("submit_semantic_query", {"question": "买方", "system_id": "sales"}),
    ])).run("买方", session=first.session)
    # 「买方」里没有已签合同金额的别名，继承来的指标不执行。
    assert mismatched.reason == "insufficient_evidence"
    assert mismatched.execution is None


def test_row_sample_lists_one_table_without_join_or_aggregate(catalog, config):
    result = QueryPlanner(catalog, config).plan("列出 invoices 多少", execute=True)
    assert result.decision == "execute"
    assert result.plan is not None
    assert result.plan.query_mode == "row_sample"
    assert result.plan.joins == ()
    assert result.plan.metrics == ()
    assert result.plan.limit == config["query_plan"]["row_sample_limit"]
    sql = result.execution["sql"].upper()
    assert " JOIN " not in f" {sql} "
    assert "SUM(" not in sql and "AVG(" not in sql and "COUNT(" not in sql
    assert result.execution["ok"] is True


def test_recent_without_one_time_role_does_not_sort(catalog, config):
    result = QueryPlanner(catalog, config).plan("列出最近的 orders 金额", execute=True)
    assert result.plan is not None and result.plan.query_mode == "row_sample"
    assert result.plan.order_by == ()
    recent = QueryPlanner(catalog, config).plan("列出最近的 invoices 多少", execute=True)
    assert recent.plan is not None
    assert recent.plan.order_by == ({"target": "issued_at", "descending": True},)


def test_sum_questions_do_not_fall_through_to_a_row_sample(catalog, config):
    exact = copy.deepcopy(config)
    exact["slot_filling"]["alias_match"] = "exact"
    missing = QueryPlanner(catalog, exact).plan("去年签署的合同总金额是多少？", execute=True)
    assert missing.reason == "insufficient_evidence"
    assert missing.plan is None
    listed = QueryPlanner(catalog, config).plan("列出合同金额", execute=True)
    assert listed.decision == "clarify"
    assert listed.session.pending_clarification["kind"] == "metric"

    own = Catalog.load(FIXTURE / "catalog.json", umodel_pack=ROOT / "models")
    own.ontology["metrics"].append({
        "id": "draft_amount",
        "aliases": ["草稿金额"],
        "status": "candidate",
        "model": "contracts.contract_header",
        "measure": "signed_amount_tax_included",
        "aggregation": "sum",
    })
    drafted = QueryPlanner(own, config).plan("列出草稿金额", execute=True)
    assert drafted.reason == "metric_not_certified"
    assert drafted.execution is None
    assert drafted.plan is None or drafted.plan.query_mode != "row_sample"


def test_two_named_metrics_run_side_by_side(catalog, config):
    result = QueryPlanner(catalog, config).plan("签约金额和报价金额", execute=True)
    assert result.executable is True
    assert result.execution["comparison"] is None
    assert {part["metric_id"] for part in result.execution["parts"]} == {
        "signed_contract_amount", "quoted_amount",
    }
    assert all(part["ok"] for part in result.execution["parts"])


def test_guidance_offers_retrieved_metrics_and_resume_uses_the_choice(catalog, config):
    question = "合同金额、报价金额和到账金额"
    first = QueryPlanner(catalog, config).plan(question, execute=True)
    assert first.decision == "clarify"
    assert first.execution is None
    pending = first.session.pending_clarification
    assert {"signed_contract_amount", "quoted_amount", "cash_collected"} <= set(pending["options"])
    assert pending["question"] == config["query_plan"]["metric_guidance_question"]
    second = QueryPlanner(catalog, config).plan("signed_contract_amount", session=first.session, execute=True)
    assert second.execution is not None and second.execution["ok"] is True
    assert second.plan.metrics


def test_empty_retrieval_does_not_invent_a_metric(catalog, config):
    result = QueryPlanner(catalog, config).plan("金额合计", execute=True)
    assert result.decision == "refused"
    assert result.reason == "insufficient_evidence"
    assert result.session.pending_clarification is None
    assert "签约金额" not in result.reason


def test_phrased_guidance_cannot_add_a_metric(catalog, config):
    question = "合同金额、报价金额和到账金额"
    model = FakeModel(
        [ToolChoice("submit_semantic_query", {"question": question})],
        phrase="你要看签约金额还是虚构指标？",
    )
    first = DataAgent(catalog, _enabled(config), model).run(question)
    pending = first.session.pending_clarification
    assert "虚构指标" in pending["question"]
    assert "虚构指标" not in pending["options"]
    assert {"signed_contract_amount", "quoted_amount", "cash_collected"} <= set(pending["options"])
    second = DataAgent(catalog, _enabled(config), FakeModel([])).run(
        "signed_contract_amount", session=first.session,
    )
    assert second.plan is not None
    blob = json.dumps(second.plan, ensure_ascii=False)
    assert "虚构指标" not in blob
    assert "signed_contract_amount" in blob or second.execution is not None
