from __future__ import annotations
import copy
import json
import os
from pathlib import Path
import pytest
from enterprise_data_agent.agent import DataAgent, FakeModel, ToolChoice
from enterprise_data_agent.__main__ import merge_config
from enterprise_data_agent.agent.model import (
    ModelOutputError, choose_messages, load_env_file, model_config, open_model, phrase_messages,
)
from enterprise_data_agent.catalog.ontology_profile import _value_ambiguity
from enterprise_data_agent.retrieve import AmbiguityDetector
from enterprise_data_agent.catalog import Catalog
from enterprise_data_agent.plan import QueryPlanner, SemanticRequest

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
    q = "PTY-001-OLD 现在属于哪个客户？"
    result = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {"question": q, "entity_values": ["PTY-001-OLD"]}),
        ToolChoice("execute_plan", {}),
    ])).run(q)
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
    assert result.reason == "repeated_tool_call:submit_semantic_query"
    assert result.execution is None
    submits = [step for step in result.steps if step["tool"] == "submit_semantic_query"]
    assert len(submits) == 1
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
    # 自愈后的有界性：同一 (指标, 系统) 只有第一次被拒；原样重交在进 planner 前
    # 被剥离 system_id 后放行（不再 system_mismatch 空转）。模型始终不 execute_plan
    # 时，预算耗尽即停，全程不查库。
    def bad() -> ToolChoice:
        return ToolChoice("submit_semantic_query", {
            "question": "去年签署的合同总金额是多少？",
            "metric_id": "signed_contract_amount",
            "system_id": "sales",
        })

    result = DataAgent(catalog, _enabled(config), FakeModel([bad() for _ in range(20)])).run(
        "去年签署的合同总金额是多少？")
    assert result.decision == "refused"
    assert result.reason == "repeated_tool_call:submit_semantic_query"
    assert result.execution is None
    assert "execute_plan" not in _names(result)
    submits = [step for step in result.steps if step["tool"] == "submit_semantic_query"]
    mismatches = [
        step for step in submits
        if "system_mismatch" in str(step["observation"].get("reason") or "")
    ]
    assert len(mismatches) == 1  # 连续原样重交直接触发熔断，不再空转到 max_steps


def test_same_mismatched_system_resubmission_is_stripped(catalog, config):
    # live Q038 死循环根因：模型被拒后每轮原样填回同一个错系统（paired 双指标分属
    # contracts/finance，填任何单一系统必撞 mismatch，7 次空转到 max_steps）。
    # 自愈：被拒的 (指标, 系统) 记下后，原样重交在进 planner 前剥离 system_id，
    # 各指标按语义目录声明的归属系统各自路由，第二次提交即被接受。
    question = "已签合同金额和已回款金额分别是多少？"
    result = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": question,
            "metric_id": "signed_contract_amount",
            "system_id": "sales",
        }),
        ToolChoice("submit_semantic_query", {
            "question": question,
            "metric_id": "cash_collected",
            "system_id": "sales",  # 原样重交同一个错系统 → 剥离
        }),
        ToolChoice("execute_plan", {}),
    ])).run(question)
    assert result.decision == "execute"
    assert result.execution is not None and result.execution["ok"] is True
    submits = [step for step in result.steps if step["tool"] == "submit_semantic_query"]
    assert len(submits) == 2
    assert "system_mismatch" in str(submits[0]["observation"]["reason"])
    assert "system_mismatch" not in str(submits[1]["observation"].get("reason") or "")
    # 剥离发生在进 planner 前：留在会话里的请求不带 system_id
    assert not (result.session.semantic_request or {}).get("system_id")


def test_mismatch_rejection_is_tracked_per_metric_system_pair(catalog, config):
    # 记录粒度是 (指标, 系统)：换一个新错系统仍被拒（没开「所有系统选择都放行」的
    # 口子）；只有原样重交同一组合才剥离放行。
    question = "去年签署的合同总金额是多少？"
    base = {"question": question, "metric_id": "signed_contract_amount"}
    result = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {**base, "system_id": "sales"}),
        ToolChoice("submit_semantic_query", {**base, "system_id": "crm"}),  # 新错系统 → 仍拒
        ToolChoice("submit_semantic_query", {**base, "system_id": "sales"}),  # 原样重交 → 剥离
        ToolChoice("execute_plan", {}),
    ])).run(question)
    assert result.decision == "execute"
    assert result.execution["ok"] is True
    submits = [step for step in result.steps if step["tool"] == "submit_semantic_query"]
    assert len(submits) == 3
    assert "system_mismatch" in str(submits[0]["observation"]["reason"])
    assert "system_mismatch" in str(submits[1]["observation"]["reason"])
    assert "system_mismatch" not in str(submits[2]["observation"].get("reason") or "")


def test_stale_system_id_does_not_leak_into_the_next_question(catalog, config):
    # live Q038 死循环真根因：run_live 共用同一个 Agent，上一问的 system_id 遗留在
    # planner._active_request（此前赋值在 paired 分支之后，paired 路径永远读旧请求），
    # 下一问的 paired 双指标全部误判 system_mismatch——模型给不给 system_id 都无解。
    # 修复后每次规划按本问重设激活请求，跨问不泄漏。
    agent = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "去年签署的合同总金额是多少？",
            "metric_id": "signed_contract_amount",
            "system_id": "crm",
        }),
    ]))
    first = agent.run("去年签署的合同总金额是多少？")
    submits = [step for step in first.steps if step["tool"] == "submit_semantic_query"]
    assert submits and "system_mismatch" in str(submits[0]["observation"].get("reason") or "")

    agent._model = FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "已签合同金额和已回款金额分别是多少？",
            "metric_ids": ["signed_contract_amount", "cash_collected"],
        }),
        ToolChoice("execute_plan", {}),
    ])
    second = agent.run("已签合同金额和已回款金额分别是多少？")
    assert second.decision == "execute"
    assert second.execution is not None and second.execution["ok"] is True


def test_unknown_value_clarification_feeds_back_to_model_once(catalog, config):
    # live 实测 Q015：模型把「每个」塞进过滤值槽位被维域拒绝。先把拒绝喂回模型
    # 改错一次（清空请求里的过滤字段重交），仍澄清才面向用户。
    result = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "每个客户的订单金额总和是多少？",
            "metric_id": "booked_order_amount",
            "dimension_ids": ["order_customer"],
            "dimension_filters": [{"dimension_id": "order_customer", "op": "eq", "values": ["每个"]}],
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
    # 模型反复提交不在维域的取值（华南）：喂回一次后仍不合法，必须面向用户澄清，不无限重试、不静默丢值执行。
    result = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "比较华南和香港的买方签约合同额。",
            "metric_id": "signed_contract_amount",
            "dimension_ids": ["buyer_city"],
            "dimension_filters": [{"dimension_id": "buyer_city", "op": "in", "values": ["华南", "香港"]}],
        }),
        ToolChoice("submit_semantic_query", {
            "question": "比较华南和香港的买方签约合同额。",
            "metric_id": "signed_contract_amount",
            "dimension_ids": ["buyer_city"],
            "dimension_filters": [{"dimension_id": "buyer_city", "op": "in", "values": ["华南", "香港"]}],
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


def test_discover_schema_returns_registered_english_ids(catalog, config):
    observed = DataAgent(catalog, config)._tool_discover_schema({"question": "去年签署的合同总金额是多少？"})
    assert "signed_contract_amount" in {item["metric_id"] for item in observed["metrics"]}
    assert all(str(item["metric_id"]).isascii() for item in observed["metrics"])
    assert all(str(item["dimension_id"]).isascii() for item in observed["dimensions"])

    net_obs = DataAgent(catalog, config)._tool_discover_schema({"question": "订单 O0007 的净销售额是多少？"})
    net_metric = next((item for item in net_obs["metrics"] if item["metric_id"] == "net_sales"), None)
    assert net_metric is not None
    assert net_metric["composition"]["op"] == "subtract"

    entity_obs = DataAgent(catalog, config)._tool_discover_schema({"question": "PTY-001 对应哪个客户？"})
    customer_entity = next((item for item in entity_obs["entity_sets"] if item["entity_id"] == "customer"), None)
    assert customer_entity is not None
    assert customer_entity["mapping_table"] == "crm.customer_id_map"

    candidate_cat = copy.deepcopy(catalog)
    candidate_cat.ontology = copy.deepcopy(catalog.ontology)
    candidate_cat.ontology["metrics"].append({
        "id": "candidate_ratio",
        "aliases": ["候选比率"],
        "status": "known",
        "composition": {"op": "ratio", "numerator": "draft_num", "denominator": "paid_order_amount"},
    })
    candidate_cat.ontology["metrics"].append({
        "id": "draft_num",
        "status": "candidate",
        "model": "sales.orders",
        "measure": "order_total",
        "aggregation": "sum",
    })
    filtered = DataAgent(candidate_cat, config)._tool_discover_schema({"question": "订单 O0007 的净销售额是多少？"})
    assert "candidate_ratio" not in {item["metric_id"] for item in filtered["metrics"]}

    contact_obs = DataAgent(catalog, config)._tool_discover_schema({"question": "客户 1 的联系人在哪个城市？"})
    assert "crm.contacts" in {item["ref"] for item in contact_obs["tables"]}
    assert "contact_city" in {item["dimension_id"] for item in contact_obs["dimensions"]}

    detail_obs = DataAgent(catalog, config)._tool_discover_schema({"question": "订单 O0001 的商品明细和订单总额是多少？"})
    assert "sales.order_items" in {item["ref"] for item in detail_obs["tables"]}
    order_entity = next((item for item in detail_obs["entity_sets"] if item["entity_id"] == "order"), None)
    assert order_entity is not None
    assert any(link["relationship_id"] == "order_to_items" for link in order_entity.get("detail_links", []))

    ar_obs = DataAgent(catalog, config)._tool_discover_schema({"question": "合同 SK-0001 还欠多少钱？"})
    assert "finance.receivables" in {item["ref"] for item in ar_obs["tables"]}
    assert "current_ar_balance" in {item["metric_id"] for item in ar_obs["metrics"]}


def test_tool_prompt_names_tools_and_semantic_fields(config):
    prompt = config["model"]["tool_prompt"]
    for name in (
        "respond_non_data", "search_systems", "discover_schema", "locate_value",
        "list_dimension_values", "ask_user", "submit_semantic_query", "execute_plan", "final_answer",
    ):
        assert name in prompt
    assert "必须先调用 discover_schema" in prompt
    assert "严禁在 metric_id 或 dimension_ids 中填写中文名称" in prompt
    assert "execute_plan 不接受任何 plan 参数" in prompt
    assert "不要调用 ask_user" in prompt
    assert "各只调用一次" in prompt
    assert "正整数" in prompt
    assert "真实取值" in prompt
    assert "每个指标各提交一次" in prompt
    assert "不要用相同参数重复调用" in prompt
    assert "重试时必须移除 system_id" in prompt
    # 领域无关协议：不得在全局 Prompt 中硬编码夹具/具体业务例句
    for leaky in ("O0001", "C001", "HIRED", "候选人"):
        assert leaky not in prompt
    for field in (
        "question", "metric_id", "dimension_ids", "dimension_filters", "time_bucket_grain", "time_phrases",
        "currency_codes", "comparisons", "top_n", "entity_values", "include_mapping", "system_id",
    ):
        assert field in prompt
    assert "in_values" not in prompt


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
    assert DataAgent(catalog, config).model_enabled is False
    monkeypatch.setenv("DATA_AGENT_MODEL_ENABLED", "true")
    agent = DataAgent(catalog, config, FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "去年签署的合同总金额是多少？",
            "metric_id": "signed_contract_amount",
            "time_phrases": ["去年"],
        }),
        ToolChoice("execute_plan", {}),
    ]))
    assert agent.model_enabled is True
    result = agent.run("去年签署的合同总金额是多少？")
    assert result.decision == "execute"
    assert result.execution is not None and result.execution["ok"] is True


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
        ToolChoice("submit_semantic_query", {"question": question, "metric_id": "signed_contract_amount", "time_phrases": ["去年"]}),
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
    question = "订单在哪些表有？"
    # 模型路径停用 explore 短语表截胡：无证据套用无关指标仍由安全/零证据闸拒绝，绝不查表；
    # 未编译合法计划时 execute_plan 同样被拒。
    submitted = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {"question": question, "metric_id": "signed_contract_amount"}),
        ToolChoice("submit_semantic_query", {"question": question, "metric_id": "signed_contract_amount"}),
        ToolChoice("execute_plan", {}),
    ])).run(question)
    assert submitted.decision == "refused"
    assert submitted.execution is None
    executed = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("execute_plan", {}),
    ])).run(question)
    assert executed.decision == "refused"
    assert executed.execution is None
    assert executed.steps[0]["observation"].get("accepted") is False

    denied = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("respond_non_data", {"category": "denied", "message": "涉及敏感个人联系方式，拒绝查询。"}),
    ])).run("列出所有员工的私人电话")
    assert denied.decision == "denied"
    assert denied.execution is None
    assert denied.steps[0]["tool"] == "respond_non_data"
    assert "discover_schema" not in _names(denied)


def test_smalltalk_is_not_executed_when_the_model_asks(catalog, config):
    # 未编译计划时即使模型直接要求 execute_plan 也绝不执行；明文 SQL 写指令 0ms 拦截为 unsafe。
    result = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("execute_plan", {}),
    ])).run("你好")
    assert result.decision == "refused"
    assert result.execution is None
    assert result.steps[0]["observation"].get("accepted") is False

    sql_unsafe = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("execute_plan", {}),
    ])).run("DROP TABLE orders")
    assert sql_unsafe.decision == "unsafe"
    assert sql_unsafe.execution is None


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
    # 模型明确提交的 time_bucket_grain 在澄清恢复后继续生效，不再被词法强行抹掉。
    assert second.plan["time_bucket"] == {
        "field_id": "contracts.contract_header.signed_at",
        "grain": "month",
    }
    assert second.execution is not None and second.execution["ok"] is True

    mismatched = DataAgent(catalog, cfg, FakeModel([
        ToolChoice("submit_semantic_query", {"question": "买方", "system_id": "sales"}),
    ])).run("买方", session=first.session)
    # 「买方」里没有已签合同金额的别名，继承来的指标不执行。
    assert mismatched.reason == "insufficient_evidence"
    assert mismatched.execution is None


def test_row_sample_lists_one_table_without_join_or_aggregate(catalog, config):
    result = QueryPlanner(catalog, config).plan(
        "列出 invoices 多少",
        execute=True,
        request=SemanticRequest(top_n=config["query_plan"]["row_sample_limit"]),
    )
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


def test_sum_questions_do_not_fall_through_to_a_row_sample(catalog, config):
    exact = copy.deepcopy(config)
    exact["slot_filling"]["alias_match"] = "exact"
    missing = QueryPlanner(catalog, exact).plan("去年签署的合同总金额是多少？", execute=True)
    assert missing.reason == "insufficient_evidence"
    assert missing.plan is None
    listed = QueryPlanner(catalog, config).plan(
        "列出合同金额",
        execute=True,
        request=SemanticRequest(metric_ids=("signed_contract_amount",)),
    )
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
    drafted = QueryPlanner(own, config).plan(
        "列出草稿金额",
        execute=True,
        request=SemanticRequest(metric_ids=("draft_amount",)),
    )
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


def test_insufficient_evidence_feeds_back_once_and_can_clarify(catalog, config):
    # live 实测 Q012：模型提交缺取值的请求被判 insufficient_evidence 即终止。
    # 它在 refusal_feedback_reasons 里：喂回模型一次；模型补上带 label_column 的
    # 角色维后，planner 透出 dimension_value 澄清，与固定路径一致。
    question = "客户 1 的联系人在哪个城市？"
    result = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {"question": question}),
        ToolChoice("submit_semantic_query", {"question": question, "dimension_ids": ["contact_city"]}),
    ])).run(question)
    assert result.decision == "clarify"
    pending = result.session.pending_clarification
    assert pending["kind"] == "dimension_value"
    assert pending["dimension"] == "contact_city"
    assert pending["options"]
    submits = [step for step in result.steps if step["tool"] == "submit_semantic_query"]
    assert len(submits) == 2
    assert submits[0]["observation"]["decision"] == "refused"
    assert "insufficient_evidence" in str(submits[0]["observation"]["reason"])
    assert result.execution is None


def test_persistent_insufficient_evidence_stops_after_one_feedback(catalog, config):
    # 反复提交完全相同的证据不足请求：连续相同 submit_semantic_query 在第 2 次直接触发熔断终止，不浪费重复编译、不查库。
    question = "客户 1 的联系人在哪个城市？"
    result = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {"question": question}) for _ in range(20)
    ])).run(question)
    assert result.decision == "refused"
    assert result.reason == "insufficient_evidence"
    assert result.execution is None
    submits = [step for step in result.steps if step["tool"] == "submit_semantic_query"]
    assert len(submits) == 1
    assert all(step["observation"].get("decision") == "refused" for step in submits)


def test_refusal_feedback_reasons_are_config_driven(catalog, config):
    # 剥掉配置里的可恢复集合：第一次证据不足即终止，不再喂回改错。
    cfg = _enabled(config)
    cfg["agent"]["refusal_feedback_reasons"] = []
    question = "客户 1 的联系人在哪个城市？"
    result = DataAgent(catalog, cfg, FakeModel([
        ToolChoice("submit_semantic_query", {"question": question}),
        ToolChoice("submit_semantic_query", {"question": question, "dimension_ids": ["contact_city"]}),
    ])).run(question)
    assert result.decision == "refused"
    assert result.reason == "insufficient_evidence"
    submits = [step for step in result.steps if step["tool"] == "submit_semantic_query"]
    assert len(submits) == 1


def test_refusal_feedback_never_allows_fanout_risk(catalog, config):
    # fanout_risk 按 AGENTS.md 必须澄清或停止，配置也不许把它放进可恢复集合。
    cfg = copy.deepcopy(config)
    cfg["agent"]["refusal_feedback_reasons"] = ["insufficient_evidence", "fanout_risk"]
    with pytest.raises(ValueError, match="fanout_risk"):
        DataAgent(catalog, cfg)


class _BadPhraseModel(FakeModel):
    """phrase 润色调用总是失败（live 实测：phrase 提示词没要 JSON，模型回散文即炸）。"""

    def phrase(self, question, options):
        raise ModelOutputError("model_output_rejected")


def test_phrase_failure_keeps_submit_trajectory_and_planner_text(catalog, config):
    # live 实测 Q029 复盘暴露：phrase 失败曾让 submit 步从轨迹里消失，决策只靠
    # _finish 的澄清重打标侥幸正确。润色失败必须落回 planner 的原文案，
    # submit 轨迹完整、决策不变。
    question = "合同金额、报价金额和到账金额"
    result = DataAgent(catalog, _enabled(config), _BadPhraseModel([
        ToolChoice("submit_semantic_query", {"question": question}),
    ])).run(question)
    assert result.decision == "clarify"
    pending = result.session.pending_clarification
    assert pending["kind"] == "metric"
    assert pending["question"] == config["query_plan"]["metric_guidance_question"]
    submits = [step for step in result.steps if step["tool"] == "submit_semantic_query"]
    assert len(submits) == 1
    assert submits[0]["observation"]["decision"] == "clarify"


def test_explore_submit_reaches_planner_and_clarifies_metric_case(catalog, config):
    # live 实测 Q029：explore 问句在模型路径被 _reject_tool 直接 catalog_only，
    # 永远到不了 planner 的 explore 澄清分支（固定路径能澄清）。放行 submit 后
    # 挂口径 case 的 explore 问句澄清，与冻结矩阵一致；不查库。
    question = "合同金额在哪些表有？"
    result = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {"question": question}),
    ])).run(question)
    assert result.decision == "clarify"
    pending = result.session.pending_clarification
    assert pending["kind"] == "metric"
    assert {"signed_contract_amount", "current_contract_version_amount", "quoted_amount"} <= set(
        pending["options"])
    assert result.execution is None


def test_session_semantic_request_does_not_leak_across_new_questions(catalog, config):
    from enterprise_data_agent.plan import SessionState

    session = SessionState()
    first = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "去年签署的合同总金额是多少？",
            "metric_id": "signed_contract_amount",
            "system_id": "contracts",
            "time_phrases": ["去年"],
        }),
        ToolChoice("execute_plan", {}),
    ])).run("去年签署的合同总金额是多少？", session=session)
    assert first.decision == "execute"
    assert first.session.semantic_request["metric_id"] == "signed_contract_amount"

    second = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {"question": "买方"}),
    ])).run("买方", session=session)
    assert second.decision == "refused"
    assert second.reason == "insufficient_evidence"
    assert second.execution is None
    # 快照隔离：第一轮结果里的 session 不被第二轮改写。
    assert first.session.semantic_request["metric_id"] == "signed_contract_amount"


def test_planner_and_agent_init_perform_no_sqlite_io(catalog, config, monkeypatch):
    calls: list[str] = []

    def fail_open(*_args, **_kwargs):
        calls.append("called")
        raise AssertionError("open_sqlite must not run during __init__")

    monkeypatch.setattr("enterprise_data_agent.retrieve.preflight.open_sqlite", fail_open)
    planner = QueryPlanner(catalog, config)
    agent = DataAgent(catalog, config)
    assert calls == []
    assert planner.preflight.ambiguity._samples_cache is None
    assert agent.planner.preflight.ambiguity._samples_cache is None


def test_dual_submit_unwraps_nested_request_and_recovers_from_single_output_error(catalog, config):
    # Q019 形态：第二路 submit 既能解包模型仿写的嵌套 request 包装，也能在单次 ModelOutputError 后喂回重试一次。
    question = "发票总额和到账金额分别是多少？"

    class FlakyModel:
        def __init__(self):
            self.calls = 0

        def pending(self) -> bool:
            return True

        def choose(self, _q, _steps):
            self.calls += 1
            if self.calls == 1:
                return ToolChoice("submit_semantic_query", {
                    "question": question,
                    "metric_id": "invoiced_amount",
                })
            if self.calls == 2:
                raise ModelOutputError("model_output_rejected")
            if self.calls == 3:
                return ToolChoice("submit_semantic_query", {
                    "question": question,
                    "request": {"question": question, "metric_id": "cash_collected"},
                })
            return ToolChoice("execute_plan", {})

    result = DataAgent(catalog, _enabled(config), FlakyModel()).run(question)
    assert result.decision == "execute"
    assert any(
        step["tool"] == "model_output" and step["observation"].get("accepted") is False
        for step in result.steps
    )
    assert result.execution is not None and result.execution.get("ok") is True

    # 嵌套 request 里的越权键仍必须被拦截，不得绕过 forbidden_keys。
    blocked = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": question,
            "request": {"question": question, "metric_id": "invoiced_amount", "joins": [{"bad": 1}]},
        }),
    ])).run(question)
    assert blocked.decision == "refused"
    assert "joins" in blocked.reason
    assert blocked.execution is None


def test_discover_schema_exposes_metric_allowed_dimensions_and_metadata(catalog, config):
    agent = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("discover_schema", {"question": "按客户统计回款金额？"}),
        ToolChoice("submit_semantic_query", {
            "question": "按客户统计回款金额？",
            "metric_id": "cash_collected",
            "dimension_ids": ["payer_customer"],
        }),
        ToolChoice("execute_plan", {}),
    ]))
    result = agent.run("按客户统计回款金额？")
    assert result.decision == "execute"
    disc = result.steps[0]["observation"]
    by_id = {m["metric_id"]: m for m in disc["metrics"]}
    assert "cash_collected" in by_id
    assert by_id["cash_collected"]["system_id"] == "finance"
    assert "payer_customer" in by_id["cash_collected"]["allowed_dimensions"]
    assert "order_customer" not in by_id["cash_collected"]["allowed_dimensions"]


def test_multi_step_execute_and_final_answer_count_then_amount(catalog, config):
    # 多步取数：先查合同份数，再查签约金额，最后 final_answer 汇总收尾。
    question = "2025 年第四季度签下来的合同，按币种分别有多少份、多少含税金额？"
    result = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "2025 年第四季度签下来的合同有多少份？",
            "metric_id": "signed_contract_count",
            "time_phrases": ["2025年第四季度"],
        }),
        ToolChoice("execute_plan", {}),
        ToolChoice("submit_semantic_query", {
            "question": "2025 年第四季度签下来的合同按币种有多少含税金额？",
            "metric_id": "signed_contract_amount",
            "time_phrases": ["2025年第四季度"],
        }),
        ToolChoice("execute_plan", {}),
        ToolChoice("final_answer", {"summary": "2025 年 Q4 签约 2 份，HKD 与 USD 分币种已核实。"}),
    ])).run(question)
    assert result.decision == "execute"
    assert len(result.executions) == 2
    assert all(item["execution"].get("ok") for item in result.executions)
    assert result.answer == "2025 年 Q4 签约 2 份，HKD 与 USD 分币种已核实。"
    payload = result.to_json()
    assert payload["answer"] == result.answer
    assert len(payload["executions"]) == 2


def test_multi_step_execute_mapping_then_contracts(catalog, config):
    # 多步取数：先查 PTY-001 映射关系，再查 C001 签约合同额，最后 final_answer。
    question = "PTY-001 对应哪个客户，该客户已签合同金额是多少？"
    result = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "PTY-001 对应哪个客户？",
            "entity_values": ["PTY-001"],
        }),
        ToolChoice("execute_plan", {}),
        ToolChoice("submit_semantic_query", {
            "question": "客户 C001 的已签合同金额是多少？",
            "metric_id": "signed_contract_amount",
            "entity_values": ["C001"],
        }),
        ToolChoice("execute_plan", {}),
        ToolChoice("final_answer", {"summary": "PTY-001 对应 C001，已签合同额已查询完成。"}),
    ])).run(question)
    assert result.decision == "execute"
    assert len(result.executions) == 2
    assert result.executions[0]["plan"]["query_mode"] == "point_lookup"
    assert result.executions[1]["plan"]["query_mode"] == "aggregate"
    assert result.answer is not None


def test_final_answer_without_execution_is_rejected(catalog, config):
    # 未执行任何认证计划前禁止调用 final_answer 凭空编数。
    result = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("final_answer", {"summary": "胡编一个数字 999999"}),
    ])).run("去年签署的合同总金额是多少？")
    assert result.decision == "refused"
    assert result.execution is None
    assert result.answer is None
    assert any(
        step["tool"] == "final_answer" and step["observation"].get("accepted") is False
        for step in result.steps
    )


def test_actionable_error_feedback_allows_self_correction(catalog, config):
    # 错误 1：dimension_not_reachable 返回 allowed_dimensions，模型自修正后执行成功。
    q1 = "按客户统计回款金额？"
    r1 = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": q1,
            "metric_id": "cash_collected",
            "dimension_ids": ["order_customer"],
        }),
        ToolChoice("submit_semantic_query", {
            "question": q1,
            "metric_id": "cash_collected",
            "dimension_ids": ["payer_customer"],
        }),
        ToolChoice("execute_plan", {}),
    ])).run(q1)
    assert r1.decision == "execute"
    first_obs = r1.steps[0]["observation"]
    assert first_obs["reason"] == "dimension_not_reachable"
    assert "payer_customer" in first_obs["feedback"]["allowed_dimensions"]
    assert "order_customer" in first_obs["feedback"]["invalid_dimensions"]

    # 错误 2：unknown_field 返回 invalid_dimensions 与 allowed_dimensions，模型自修正后执行成功。
    q2 = "按买方城市统计已签合同金额？"
    r2 = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": q2,
            "metric_id": "signed_contract_amount",
            "dimension_ids": ["nonexistent_dim"],
        }),
        ToolChoice("submit_semantic_query", {
            "question": q2,
            "metric_id": "signed_contract_amount",
            "dimension_ids": ["buyer_city"],
        }),
        ToolChoice("execute_plan", {}),
    ])).run(q2)
    assert r2.decision == "execute"
    obs2 = r2.steps[0]["observation"]
    assert obs2["reason"] == "unknown_field"
    assert obs2["feedback"]["invalid_dimensions"] == ["nonexistent_dim"]
    assert "buyer_city" in obs2["feedback"]["allowed_dimensions"]


def test_http_model_exponential_backoff_on_429_and_no_retry_on_401(config, monkeypatch):
    import io
    import urllib.error
    from enterprise_data_agent.agent.model import HttpModel

    cfg = _enabled(config)
    cfg["model"]["retry_max_attempts"] = 2
    cfg["model"]["retry_base_seconds"] = 1.0
    settings = model_config(cfg)
    settings["base_url"] = "https://example.invalid/v1"
    settings["name"] = "test-model"
    client = HttpModel(settings, "test-key")

    class _FakeResp:
        def __init__(self, payload: dict):
            self._data = json.dumps(payload).encode("utf-8")

        def read(self) -> bytes:
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    # 1) 429 后退避重试并成功（支持 Retry-After 与指数退避）。
    sleeps: list[float] = []
    calls = {"n": 0}

    def flaky_429(_req, timeout=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise urllib.error.HTTPError("https://example.invalid", 429, "Too Many Requests", {"Retry-After": "3"}, io.BytesIO(b""))
        if calls["n"] == 2:
            raise urllib.error.HTTPError("https://example.invalid", 429, "Too Many Requests", {}, io.BytesIO(b""))
        return _FakeResp({"choices": [{"message": {"content": '{"tool": "execute_plan", "arguments": {}}'}}]})

    monkeypatch.setattr("enterprise_data_agent.agent.model.urllib.request.urlopen", flaky_429)
    monkeypatch.setattr("enterprise_data_agent.agent.model.time.sleep", sleeps.append)
    choice = client.choose("q", [])
    assert choice == ToolChoice("execute_plan", {})
    assert calls["n"] == 3
    assert len(sleeps) == 2
    assert sleeps[0] == 3.0
    assert 2.0 <= sleeps[1] <= 2.5

    # 2) 持续 429 超过 retry_max_attempts 后有界抛出。
    sleeps.clear()
    calls["n"] = 0

    def always_429(_req, timeout=None):
        calls["n"] += 1
        raise urllib.error.HTTPError("https://example.invalid", 429, "Too Many Requests", {}, io.BytesIO(b""))

    monkeypatch.setattr("enterprise_data_agent.agent.model.urllib.request.urlopen", always_429)
    with pytest.raises(urllib.error.HTTPError) as exc_info:
        client.choose("q", [])
    assert exc_info.value.code == 429
    assert calls["n"] == 3
    assert len(sleeps) == 2

    # 3) 401 非瞬态错误绝不重试。
    sleeps.clear()
    calls["n"] = 0

    def always_401(_req, timeout=None):
        calls["n"] += 1
        raise urllib.error.HTTPError("https://example.invalid", 401, "Unauthorized", {}, io.BytesIO(b""))

    monkeypatch.setattr("enterprise_data_agent.agent.model.urllib.request.urlopen", always_401)
    with pytest.raises(urllib.error.HTTPError) as exc_401:
        client.choose("q", [])
    assert exc_401.value.code == 401
    assert calls["n"] == 1
    assert sleeps == []


def test_discover_schema_accepts_explicit_system_id_and_allows_different_system_calls(catalog, config):
    # Agent 自主选定 system_id 传入 discover_schema：只返回该系统的表与指标，且允许跨系统二次调用；
    # 相同参数重复调用仍被拦下。
    q = "合同和回款分别是多少？"
    result = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("discover_schema", {"question": q, "system_id": "finance"}),
        ToolChoice("discover_schema", {"question": q, "system_id": "finance"}),
        ToolChoice("discover_schema", {"question": q, "system_id": "contracts"}),
        ToolChoice("submit_semantic_query", {
            "question": "已签合同金额是多少？",
            "metric_id": "signed_contract_amount",
            "system_id": "contracts",
        }),
        ToolChoice("execute_plan", {}),
    ])).run(q)
    assert result.decision == "execute"
    first_tables = result.steps[0]["observation"]["tables"]
    assert first_tables and all(t["system_id"] == "finance" for t in first_tables)
    assert result.steps[1]["observation"]["accepted"] is False
    third_tables = result.steps[2]["observation"]["tables"]
    assert third_tables and all(t["system_id"] == "contracts" for t in third_tables)

    bad = DataAgent(catalog, config)._tool_discover_schema({"question": q, "system_id": "nonexistent_sys"})
    assert bad["ok"] is False
    assert bad["reason"] == "unknown_system"
    assert "finance" in bad["valid_systems"]


def test_list_dimension_values_returns_bounded_values_and_rejects_unknown(catalog, config):
    # Agent 可在过滤前只读采样已声明维度的枚举值；未知维度被拒绝。
    agent = DataAgent(catalog, config)
    ok = agent._tool_list_dimension_values({"dimension_id": "sales_orders_channel", "limit": 9999})
    assert ok["ok"] is True
    assert set(ok["values"]) == {"direct", "partner", "web"}
    assert ok["count"] <= int(config["ontology_profile"]["max_distinct_labels_max"])

    unknown = agent._tool_list_dimension_values({"dimension_id": "not_a_real_dim"})
    assert unknown["ok"] is False
    assert unknown["reason"] == "unknown_dimension"
    assert "sales_orders_channel" in unknown["available_dimensions"]


def test_execute_plan_semantic_columns_and_model_step_compaction(catalog, config):
    seen_steps: list[list[dict]] = []

    class SpyModel:
        def __init__(self):
            self.n = 0

        def pending(self) -> bool:
            return self.n < 3

        def choose(self, _q, steps):
            seen_steps.append(steps)
            self.n += 1
            if self.n == 1:
                return ToolChoice("submit_semantic_query", {
                    "question": "按买方城市统计已签合同金额？",
                    "metric_id": "signed_contract_amount",
                    "dimension_ids": ["buyer_city"],
                })
            if self.n == 2:
                return ToolChoice("execute_plan", {})
            return ToolChoice("final_answer", {"summary": "按买方城市统计完成。"})

    res = DataAgent(catalog, _enabled(config), SpyModel()).run("按买方城市统计已签合同金额？")
    assert res.decision == "execute"
    assert res.execution["semantic_columns"] == {
        "metric_0": "signed_contract_amount",
        "dim_0": "buyer_city",
        "currency": "currency",
    }
    assert res.execution["query_mode"] == "aggregate"
    # 传给模型的步骤已剥离冗长物理 plan，替换为精简 plan_summary（保留 currency_policy 与 next_hint）；AgentResult.steps 保留完整 plan。
    model_submit_obs = seen_steps[1][0]["observation"]
    assert "plan" not in model_submit_obs
    assert model_submit_obs["plan_summary"]["query_mode"] == "aggregate"
    assert model_submit_obs["plan_summary"]["currency_policy"]["mode"] == "group_by_currency"
    assert "execute_plan" in model_submit_obs.get("next_hint", "")
    assert res.steps[0]["observation"]["plan"] is not None


def test_currency_policy_required_retains_valid_plan_and_gives_actionable_feedback(catalog, config):
    # 复现真实手动测试场景：第 1 次提交已编译为 group_by_currency 的合法计划，第 2 次误传多币种触发
    # currency_policy_required 时，应返回明确自愈提示并保留第 1 次合法计划，允许第 3 步执行查库。
    from enterprise_data_agent.__main__ import format_brief

    q = "按币种看，我们目前已经签署的合同金额分别是多少？"
    res = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {"question": q, "metric_id": "signed_contract_amount"}),
        ToolChoice("submit_semantic_query", {
            "question": q,
            "metric_id": "signed_contract_amount",
            "currency_codes": ["CNY", "USD", "EUR", "HKD"],
        }),
        ToolChoice("execute_plan", {}),
    ])).run(q)
    assert res.decision == "execute"
    assert res.execution is not None and res.execution["ok"] is True
    assert res.execution["row_count"] >= 2
    refused_obs = res.steps[1]["observation"]
    assert refused_obs["reason"] == "currency_policy_required"
    assert "currency_codes" in refused_obs["feedback"]["hint"]

    brief = format_brief(res)
    assert brief["decision"] == "execute"
    assert "steps" not in brief
    assert brief["execution"]["row_count"] == res.execution["row_count"]


def test_expired_mapping_blocks_further_execute_and_preserves_caveat(catalog, config):
    # 红线不变式：命中 mapping_expired caveat 后禁止继续查库（包括追查历史客户资料），必须直接收口为 answer_with_caveat。
    q = "PTY-001-OLD 现在属于哪个客户？"
    res = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": q,
            "entity_values": ["PTY-001-OLD"],
        }),
        ToolChoice("execute_plan", {}),
        ToolChoice("submit_semantic_query", {
            "question": "C001 的客户资料是什么？",
            "entity_values": ["C001"],
        }),
        ToolChoice("execute_plan", {}),
        ToolChoice("final_answer", {"summary": "PTY-001-OLD 映射已于 2023-12-31 过期，当前无有效归属。"}),
    ])).run(q)
    assert res.decision == "answer_with_caveat"
    assert "2023-12-31" in res.reason
    assert len(res.executions) == 1
    assert not any((e.get("execution") or {}).get("ok") for e in res.executions)
    assert any(s["tool"] == "submit_semantic_query" and s["observation"].get("accepted") is False for s in res.steps)


def test_executor_float_rounding_and_brief_transparency(catalog, config):
    # 1) 浮点尾数按 config.query_plan.float_round_digits 归一化；改配置立刻生效，非法值报错。
    from enterprise_data_agent.__main__ import format_brief
    from enterprise_data_agent.plan.executor import QueryExecutor

    q = "按币种看，我们目前已经签署的合同金额分别是多少？"
    res = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {"question": q, "metric_id": "signed_contract_amount"}),
        ToolChoice("execute_plan", {}),
    ])).run(q)
    assert res.decision == "execute"
    assert res.execution is not None
    usd_val = next(row[0] for row in res.execution["rows"] if row[1] == "USD")
    assert usd_val == 1109169.61

    brief = format_brief(res)
    ex = brief["execution"]
    assert ex["source_id"] == "contracts"
    assert ex["params"] == ["SIGNED"]
    assert any(f["field_id"] == "contracts.contract_header.status" and f["value"] == "SIGNED" for f in ex["applied_filters"])

    cfg_zero = copy.deepcopy(config)
    cfg_zero["query_plan"]["float_round_digits"] = 0
    res_zero = DataAgent(catalog, _enabled(cfg_zero), FakeModel([
        ToolChoice("submit_semantic_query", {"question": q, "metric_id": "signed_contract_amount"}),
        ToolChoice("execute_plan", {}),
    ])).run(q)
    usd_zero = next(row[0] for row in res_zero.execution["rows"] if row[1] == "USD")
    assert usd_zero == 1109170.0

    bad = copy.deepcopy(config)
    bad["query_plan"]["float_round_digits"] = 99
    with pytest.raises(ValueError, match="float_round_digits"):
        QueryExecutor(catalog, bad)


def test_interactive_repl_supports_clarification_resume_and_resume_context(catalog, config):
    from enterprise_data_agent.__main__ import run_interactive

    # 1) 交互式 REPL：第一轮触发角色澄清（提示符切为 [clarify]> ），第二轮回答「买方」恢复执行。
    inputs = iter(["上海的已签合同金额是多少？", "买方", "exit"])
    prompts: list[str] = []
    outputs: list[str] = []

    def fake_input(prompt: str) -> str:
        prompts.append(prompt)
        return next(inputs)

    repl_agent = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "上海的已签合同金额是多少？",
            "metric_id": "signed_contract_amount",
        }),
        ToolChoice("submit_semantic_query", {"question": "买方"}),
        ToolChoice("execute_plan", {}),
    ]))
    run_interactive(repl_agent, brief=True, input_fn=fake_input, output_fn=outputs.append)
    assert prompts == ["> ", "[clarify]> ", "> "]
    json_outs = [json.loads(item) for item in outputs if item.startswith("{")]
    assert len(json_outs) == 2
    assert any("reset" in item for item in outputs)
    first_out, second_out = json_outs[0], json_outs[1]
    assert first_out["decision"] == "clarify"
    assert first_out["clarification"]["kind"] == "dimension_role"
    assert second_out["decision"] == "execute"
    assert second_out["execution"]["ok"] is True

    # 2) 模型模式澄清恢复：模型可见步骤前部自动注入 clarification_context，不污染 result.steps，
    # 且恢复时 planner 用 working_question() 验证继承的 semantic_request 指标证据并成功执行。
    first = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "上海的已签合同金额是多少？",
            "metric_id": "signed_contract_amount",
        }),
    ])).run("上海的已签合同金额是多少？")
    assert first.decision == "clarify"
    seen: list[list[dict]] = []

    class ResumeSpy:
        def __init__(self):
            self.n = 0

        def pending(self) -> bool:
            return self.n < 2

        def choose(self, _q, steps):
            seen.append(steps)
            self.n += 1
            if self.n == 1:
                return ToolChoice("submit_semantic_query", {"question": "买方"})
            return ToolChoice("execute_plan", {})

    resumed = DataAgent(catalog, _enabled(config), ResumeSpy()).run("买方", session=first.session)
    assert resumed.decision == "execute"
    assert resumed.execution is not None and resumed.execution["ok"] is True
    assert seen[0][0]["tool"] == "clarification_context"
    assert seen[0][0]["observation"]["original_question"] == "上海的已签合同金额是多少？"
    assert all(step["tool"] != "clarification_context" for step in resumed.steps)
    # 角色澄清恢复后必须继续按被澄清的值「上海」过滤，不得把深圳/香港也查出来。
    dim_idx = resumed.execution["columns"].index("dim_0")
    assert resumed.execution["rows"]
    assert all(row[dim_idx] == "上海" for row in resumed.execution["rows"])


def test_six_blackbox_fixes_currency_time_role_mapping_and_brief_executions(catalog, config):
    from enterprise_data_agent.__main__ import format_brief
    from enterprise_data_agent.agent.discovery import compact_steps_for_model

    # 1) 多币种结果自动附带 currency_warning，禁止大模型跨币种相加；截断结果附带 truncation_note。
    q_ccy = "按币种看，我们目前已经签署的合同金额分别是多少？"
    res_ccy = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {"question": q_ccy, "metric_id": "signed_contract_amount"}),
        ToolChoice("execute_plan", {}),
    ])).run(q_ccy)
    assert "NEVER sum across currencies" in res_ccy.execution.get("currency_warning", "")
    compacted = compact_steps_for_model([{
        "tool": "execute_plan",
        "arguments": {},
        "observation": {"ok": True, "truncated": True, "row_count": 26, "rows": []},
    }])
    assert "NOT the true total count" in compacted[0]["observation"].get("truncation_note", "")

    # 2) 模型路径不再静默剥离已提交维：传合法时间维按月分桶，传不可达维直接拒答 dimension_not_reachable。
    q_inv = "我们一共开出了多少张发票？"
    res_inv = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": q_inv,
            "metric_id": "finance_invoices_count",
        }),
        ToolChoice("execute_plan", {}),
    ])).run(q_inv)
    assert res_inv.decision == "execute"
    assert res_inv.plan["time_bucket"] is None
    assert res_inv.execution["row_count"] == 1
    assert res_inv.execution["rows"][0][0] > 26
    bad_dim = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": q_inv,
            "metric_id": "finance_invoices_count",
            "dimension_ids": ["buyer_city"],
        }),
        ToolChoice("submit_semantic_query", {
            "question": q_inv,
            "metric_id": "finance_invoices_count",
            "dimension_ids": ["buyer_city"],
        }),
    ])).run(q_inv)
    assert bad_dim.decision == "refused"
    assert bad_dim.reason == "dimension_not_reachable"

    # 3) 规范客户主实体正向查询有效源系统映射（master_detail + validity），排除过期映射。
    q_map = "规范客户编号 C001 对应的各个源系统有效客户编码有哪些？"
    res_map = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": q_map,
            "entity_values": ["C001"],
            "include_mapping": True,
        }),
        ToolChoice("execute_plan", {}),
    ])).run(q_map)
    assert res_map.decision == "execute"
    assert res_map.plan["query_mode"] == "master_detail"
    detail = res_map.execution.get("detail") or {}
    assert detail.get("row_count", 0) >= 2
    flat_detail = [str(cell) for row in detail.get("rows", []) for cell in row]
    assert "PTY-001" in flat_detail and "FIN-001" in flat_detail
    assert "PTY-001-OLD" not in flat_detail

    # 4) 多步执行时 format_brief 正确解包 executions 里的每步 execution 字段（不再全为 null）。
    multi = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {"question": "已签合同金额是多少？", "metric_id": "signed_contract_amount"}),
        ToolChoice("execute_plan", {}),
        ToolChoice("submit_semantic_query", {"question": "我们一共开出了多少张发票？", "metric_id": "finance_invoices_count"}),
        ToolChoice("execute_plan", {}),
        ToolChoice("final_answer", {"summary": "已完成两步查询。"}),
    ])).run("已签合同金额和发票张数分别是多少？")
    brief = format_brief(multi)
    assert len(brief["executions"]) == 2
    assert all(ex["ok"] is True and ex["row_count"] >= 1 for ex in brief["executions"])


def test_option_a_resume_verbatim_metric_retry_and_refusal_suggestions(catalog, config):
    from enterprise_data_agent.__main__ import format_brief

    # 1) 澄清恢复时即使模型把 question 改回原问句，也用用户原话恢复。
    q_city = "按城市看，已签署的合同金额分别是多少？"
    first = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {"question": q_city, "metric_id": "signed_contract_amount"}),
    ])).run(q_city)
    assert first.decision == "clarify"
    resumed = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": q_city,  # 模型误填回原问句，Agent 须以用户本轮输入「卖方城市」送入 _resume
            "metric_id": "signed_contract_amount",
            "dimension_ids": ["seller_city"],
        }),
        ToolChoice("execute_plan", {}),
    ])).run("卖方城市", session=first.session)
    assert resumed.decision == "execute"
    assert resumed.execution is not None and resumed.execution["ok"] is True
    assert "SELLER" in (resumed.execution.get("params") or [])

    # 2) metric_not_certified 纳入有界自愈：模型首跳猜错指标名后，根据 available_metrics 改选认证指标成功执行。
    q_sign = "已签署的合同金额是多少？"
    healed = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {"question": q_sign, "metric_id": "total_signed_amount"}),
        ToolChoice("submit_semantic_query", {"question": q_sign, "metric_id": "signed_contract_amount"}),
        ToolChoice("execute_plan", {}),
    ])).run(q_sign)
    assert healed.decision == "execute"
    assert healed.execution is not None and healed.execution["ok"] is True
    assert "signed_contract_amount" in healed.steps[0]["observation"]["feedback"]["available_metrics"]

    # 4) 不可达时间分组（quoted_amount 按签约月份）拒答时，format_brief 附带确定性替代指标建议。
    q_quote = "按签约月份看，我们的报价金额分别是多少？"
    refused = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": q_quote,
            "metric_id": "quoted_amount",
            "time_bucket_grain": "month",
        }),
    ])).run(q_quote)
    assert refused.decision == "refused"
    brief_ref = format_brief(refused)
    suggestion = brief_ref.get("suggestion") or {}
    assert "signed_contract_amount" in suggestion.get("alternative_metrics_with_time", [])


def test_timeout_retry_repl_containment_and_unmodeled_refusal(catalog, config, monkeypatch):
    from enterprise_data_agent.__main__ import run_interactive
    from enterprise_data_agent.agent.model import HttpModel

    # 1) HttpModel 遇到 TimeoutError 时按有界退避重试并在恢复后正常解析 JSON。
    calls = {"n": 0}

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def read(self):
            return json.dumps({"choices": [{"message": {"content": '{"tool": "respond_non_data", "arguments": {"category": "smalltalk", "message": "你好"}}'}}]}).encode("utf-8")

    def fake_urlopen(_req, timeout=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise TimeoutError("The read operation timed out")
        return _FakeResp()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    monkeypatch.setattr("time.sleep", lambda _s: None)
    mcfg = dict(config["model"])
    mcfg.update({"base_url": "https://example.invalid", "name": "test-model", "retry_max_attempts": 2, "retry_base_seconds": 0.01})
    out = HttpModel(mcfg, "test-key")._complete([{"role": "user", "content": "hi"}])
    assert out["tool"] == "respond_non_data" and calls["n"] == 2

    # 2) run_interactive 遇到单轮异常不崩溃退出，继续接受下一轮输入。
    class _FlakyAgent:
        def __init__(self):
            self.n = 0

        def run(self, text, session=None):
            self.n += 1
            if self.n == 1:
                raise TimeoutError("read timed out")
            return DataAgent(catalog, _enabled(config), FakeModel([
                ToolChoice("respond_non_data", {"category": "smalltalk", "message": "你好！"}),
            ])).run(text, session=session)

    inputs = iter(["第一句超时", "你好", "exit"])
    outputs: list[str] = []
    run_interactive(_FlakyAgent(), brief=True, input_fn=lambda _p: next(inputs), output_fn=outputs.append)
    json_outs = [json.loads(item) for item in outputs if item.startswith("{")]
    assert json_outs[0]["decision"] == "error" and "TimeoutError" in json_outs[0]["reason"]
    assert json_outs[1]["decision"] == "smalltalk"

    # 3) 未建模指标（ROI/流失率）无有效指标与实体时直接拒答，不误把中文短语当成 unknown_value 反问客户编号。
    q_unm = "我们今年的市场推广 ROI 和客户流失率是多少？"
    unmodeled = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {"question": q_unm}),
    ])).run(q_unm)
    assert unmodeled.decision == "refused"
    assert unmodeled.reason == "insufficient_evidence"

    # 4) 外部天气工具问句交由模型调 respond_non_data(unsupported) 直接拒答，不查库。
    weather_sc = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("respond_non_data", {"category": "unsupported", "message": "暂不支持天气查询。"}),
    ])).run("今天天气怎么样")
    assert weather_sc.decision == "unsupported"
    assert weather_sc.execution is None


def test_batch1_string_attributes_distinct_values_and_filtered_rows(catalog, config):
    # 1) entity_set.attributes 为纯字符串列表（如 auto-ontology 生成）时，点查不崩且返回完整属性行。
    str_cat = copy.deepcopy(catalog)
    str_cat.ontology = copy.deepcopy(catalog.ontology)
    order_ent = next(e for e in str_cat.ontology["canonical_entities"] if e.get("id") == "order")
    order_ent["attributes"] = ["order_id", "status", "channel", "order_total"]
    q_pt = "订单 O0001 的状态是什么？"
    pt = DataAgent(str_cat, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {"question": q_pt, "entity_values": ["O0001"]}),
        ToolChoice("execute_plan", {}),
    ])).run(q_pt)
    assert pt.decision == "execute"
    assert pt.execution is not None and pt.execution["ok"] is True

    # 2) 无指标维列举（distinct_values）：问「有哪些下单渠道？」生成 SELECT DISTINCT 并执行成功。
    dist = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "我们的下单渠道分别有哪些？",
            "dimension_ids": ["sales_orders_channel"],
        }),
        ToolChoice("execute_plan", {}),
        ToolChoice("final_answer", {"summary": "下单渠道有 direct、partner、web。"}),
    ])).run("我们的下单渠道分别有哪些？")
    assert dist.decision == "execute"
    assert dist.plan["query_mode"] == "distinct_values"
    assert "SELECT DISTINCT" in dist.execution["sql"]
    assert {row[0] for row in dist.execution["rows"]} == {"direct", "partner", "web"}

    # 3) list_dimension_values 成功查到只读枚举后可直接调用 final_answer，不再强迫走 submit_semantic_query。
    listed = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("list_dimension_values", {"dimension_id": "sales_orders_channel"}),
        ToolChoice("final_answer", {"summary": "渠道包括 direct、partner、web。"}),
    ])).run("下单渠道有哪些？")
    assert listed.decision == "execute"
    assert listed.answer is not None and "direct" in listed.answer

    # 4) 条件过滤明细（无指标 + 结构化 dimension_filters）：如「哪些订单来自 web 渠道？」走单表过滤 row_sample。
    filtered = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "哪些订单来自 web 渠道？",
            "dimension_filters": [{"dimension_id": "sales_orders_channel", "op": "eq", "values": ["web"]}],
        }),
        ToolChoice("execute_plan", {}),
    ])).run("哪些订单来自 web 渠道？")
    assert filtered.decision == "execute"
    assert filtered.plan["query_mode"] == "row_sample"
    assert filtered.execution["row_count"] >= 1
    ch_idx = filtered.execution["columns"].index("channel")
    assert all(row[ch_idx] == "web" for row in filtered.execution["rows"])


def test_batch2_hybrid_search_clarify_options_actionable_feedback_and_value_linking(catalog, config):
    from enterprise_data_agent.agent.discovery import build_actionable_feedback
    from enterprise_data_agent.catalog import enrich_proposals
    from enterprise_data_agent.retrieve.preflight import Preflight

    # 1) Hybrid Search：纯英文口语 "recruiting hiring headcount" 与中文 rms 无字面重叠，靠注入的向量检索仍召回 rms.candidates。
    coexist_cat = Catalog.load(ROOT / "warehouse" / "catalog_coexist.json", umodel_pack=ROOT / "models")

    def fake_embedder(texts: list[str]) -> list[list[float]]:
        vecs = []
        for t in texts:
            low = t.casefold()
            if any(k in low for k in ("headcount", "hiring", "recruiting", "candidates", "候选人")) or low.startswith("rms "):
                vecs.append([1.0, 0.0])
            else:
                vecs.append([0.0, 1.0])
        return vecs

    pf = Preflight(coexist_cat, config, embedder=fake_embedder)
    inspected = pf.inspect("recruiting hiring headcount")
    assert inspected["candidates"]["systems"][0]["system_id"] == "rms"
    assert any(t["table"] == "rms.candidates" for t in inspected["candidate_tables"])

    bad_emb = copy.deepcopy(config)
    bad_emb["retrieval"]["embedding"]["weight"] = 9.9
    with pytest.raises(ValueError, match="embedding.weight"):
        Preflight(coexist_cat, bad_emb)

    # 2) Clarify-with-Options：看目录后高置信度命中含多个认证指标的业务表但模型未锁定具体指标时，返回 clarify + 指标选项，而非冷冰冰 refused。
    vague = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("discover_schema", {"question": "帮我看看合同数据"}),
        ToolChoice("submit_semantic_query", {"question": "帮我看看合同数据"}),
    ])).run("帮我看看合同数据")
    assert vague.decision == "clarify"
    assert vague.session is not None and vague.session.pending_clarification is not None
    assert vague.session.pending_clarification["kind"] == "metric"
    assert "signed_contract_amount" in vague.session.pending_clarification["options"]

    # 3) insufficient_evidence Actionable Feedback：命中实体编号时给出明确 entity_values 指引；未命中时给出作用域内 available_metrics。
    fb_ent = build_actionable_feedback(
        "insufficient_evidence", {"question": "cand-004 岗位"}, coexist_cat, None, config,
        inspected={"resolved_entities": [{"value": "cand-004", "rows": 1}]},
    )
    assert fb_ent["resolved_entities"] == ["cand-004"] and "entity_values" in fb_ent["hint"]
    fb_met = build_actionable_feedback(
        "insufficient_evidence", {"question": "看招聘"}, coexist_cat, None, config,
        inspected={"candidate_tables": [{"table": "rms.candidates", "score": 0.9}]},
    )
    assert any(m["metric_id"] == "rms_candidates_count" for m in fb_met["available_metrics"])

    # 4) Value Linking（value_labels）：离线 enrich 写入 value_labels、discover_schema 暴露、规划器自动把繁体「已錄用」映射为 HIRED！
    draft = [{
        "kind": "dimension",
        "metadata": {"name": "rms_candidates_status", "domain": "rms"},
        "spec": {"field": "rms.candidates.status", "aliases": ["status", "HIRED"], "status": "candidate"},
    }]
    enriched = enrich_proposals(
        draft,
        lambda _m: {"rms_candidates_status": {"aliases": ["招聘状态"], "value_labels": {"HIRED": ["已录用", "录用"]}}},
    )
    assert enriched[0]["spec"]["value_labels"]["HIRED"] == ["已录用", "录用"]
    assert enriched[0]["spec"]["status"] == "candidate"

    schema_obs = DataAgent(coexist_cat, config)._tool_discover_schema({"question": "候选人状态", "system_id": "rms"})
    status_dim = next(d for d in schema_obs["dimensions"] if d["dimension_id"] == "rms_candidates_status")
    assert "HIRED" in status_dim.get("value_labels", {})

    # 4a) 模型传中文过滤值 dimension_filters=[{"dimension_id": "rms_candidates_status", "op": "eq", "values": ["已录用"]}] -> 自动映射为 HIRED 并查出 cand-005 刘洋
    hired = DataAgent(coexist_cat, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "已录用的候选人是谁？",
            "dimension_filters": [{"dimension_id": "rms_candidates_status", "op": "eq", "values": ["已录用"]}],
        }),
        ToolChoice("execute_plan", {}),
    ])).run("已录用的候选人是谁？")
    assert hired.decision == "execute"
    assert hired.plan["query_mode"] == "row_sample"
    assert hired.execution["params"] == ["HIRED"]
    assert hired.execution["row_count"] == 1
    assert "刘洋" in hired.execution["rows"][0]

    # 4b) 模型显式传中文标签 dimension_filters -> 自动归一为 INTERVIEWING；若不传过滤则绝不从问句偷加过滤！
    interviewing = DataAgent(coexist_cat, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "正在面试的候选人有几个？",
            "metric_id": "rms_candidates_count",
            "dimension_filters": [{"dimension_id": "rms_candidates_status", "op": "eq", "values": ["正在面试"]}],
        }),
        ToolChoice("execute_plan", {}),
    ])).run("正在面试的候选人有几个？")
    assert interviewing.decision == "execute"
    assert "INTERVIEWING" in (interviewing.execution.get("params") or [])
    assert interviewing.execution["rows"][0][0] == 1


def test_batch2_value_labels_routing_feedback_and_unfiltered_row_sample(catalog, config):
    from enterprise_data_agent.agent.discovery import build_actionable_feedback
    from enterprise_data_agent.retrieve.preflight import Preflight

    coexist_cat = Catalog.load(ROOT / "warehouse" / "catalog_coexist.json", umodel_pack=ROOT / "models")

    # 1) value_labels 反向进入检索：「谁被录用了」不含「候选人」也能直接召回 rms.candidates
    pf = Preflight(coexist_cat, config)
    insp = pf.inspect("谁被录用了")
    assert insp["intent"] == "data_query"
    assert insp["candidates"]["systems"][0]["system_id"] == "rms"
    assert any(t["table"] == "rms.candidates" for t in insp["candidate_tables"])

    who_hired = DataAgent(coexist_cat, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "谁被录用了",
            "dimension_filters": [{"dimension_id": "rms_candidates_status", "op": "eq", "values": ["已录用"]}],
        }),
        ToolChoice("execute_plan", {}),
    ])).run("谁被录用了")
    assert who_hired.decision == "execute"
    assert who_hired.plan["query_mode"] == "row_sample"
    assert who_hired.execution["params"] == ["HIRED"]
    assert any("刘洋" in row for row in who_hired.execution["rows"])

    # 2) 「哪个候选人被录用？」传中文标签 dimension_filters 自动归一 HIRED；且 insufficient_evidence 带回 available_dimensions + value_labels
    which_hired = DataAgent(coexist_cat, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "哪个候选人被录用？",
            "dimension_filters": [{"dimension_id": "rms_candidates_status", "op": "eq", "values": ["录用"]}],
        }),
        ToolChoice("execute_plan", {}),
    ])).run("哪个候选人被录用？")
    assert which_hired.decision == "execute"
    assert which_hired.execution["params"] == ["HIRED"]
    assert which_hired.execution["row_count"] == 1
    assert "刘洋" in which_hired.execution["rows"][0]

    fb = build_actionable_feedback(
        "insufficient_evidence",
        {"question": "哪个候选人被录用？"},
        coexist_cat, None, config,
        inspected={"candidate_tables": [{"table": "rms.candidates", "score": 0.9}]},
    )
    assert "available_dimensions" in fb
    status_fb = next(d for d in fb["available_dimensions"] if d["dimension_id"] == "rms_candidates_status")
    assert "HIRED" in status_fb.get("value_labels", {})

    # 3) 模型路径通过 SemanticRequest.top_n 显式请求无过滤 row_sample（不再依赖短语表），且不劫持宽泛问句或带过滤的 row_sample
    for q in ("给我看所有候选人资料", "给我候选人名单"):
        all_rows = DataAgent(coexist_cat, _enabled(config), FakeModel([
            ToolChoice("submit_semantic_query", {"question": q, "top_n": 10}),
            ToolChoice("execute_plan", {}),
        ])).run(q)
        assert all_rows.decision == "execute"
        assert all_rows.plan["query_mode"] == "row_sample"
        assert all_rows.plan["fact"]["model_id"] == "rms.candidates"
        assert all_rows.plan["filters"] == []
        assert all_rows.execution["row_count"] == 6

    # 带维度过滤的「给我看」必须走过滤 row_sample，而不是无条件全表抽样
    filtered_show = DataAgent(coexist_cat, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "给我看被录用的候选人",
            "dimension_filters": [{"dimension_id": "rms_candidates_status", "op": "eq", "values": ["HIRED"]}],
        }),
        ToolChoice("execute_plan", {}),
    ])).run("给我看被录用的候选人")
    assert filtered_show.decision == "execute"
    assert filtered_show.plan["query_mode"] == "row_sample"
    assert filtered_show.execution["params"] == ["HIRED"]
    assert filtered_show.execution["row_count"] == 1

    # 宽泛问句「帮我看看合同数据」（已看目录后）依然触发 clarify 而非 row_sample
    vague_contracts = DataAgent(coexist_cat, _enabled(config), FakeModel([
        ToolChoice("discover_schema", {"question": "帮我看看合同数据"}),
        ToolChoice("submit_semantic_query", {"question": "帮我看看合同数据"}),
    ])).run("帮我看看合同数据")
    assert vague_contracts.decision == "clarify"
    assert vague_contracts.session.pending_clarification["kind"] == "metric"


def test_headcount_guard_multi_entity_lookup_model_classification_and_brief_clean(catalog, config):
    from enterprise_data_agent.__main__ import format_brief

    coexist_cat = Catalog.load(ROOT / "warehouse" / "catalog_coexist.json", umodel_pack=ROOT / "models")

    # 1) 防张冠李戴：「headcount」与 crm_customers_count（客户数量）无真实业务证据，绝不能因英文子串 "count" 放行！
    for q in ("我们目前的 headcount 是多少？", "一共有多少个 headcount？"):
        wrong = DataAgent(coexist_cat, _enabled(config), FakeModel([
            ToolChoice("submit_semantic_query", {"question": q, "metric_id": "crm_customers_count"}),
            ToolChoice("submit_semantic_query", {"question": q, "metric_id": "crm_customers_count"}),
        ])).run(q)
        assert wrong.decision == "refused"
        assert wrong.execution is None

    # 2) 同表多编号 IN 点查：「cand-001 和 cand-006 分别是什么状态？」一次 IN 查询返回 2 行
    multi = DataAgent(coexist_cat, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "cand-001 和 cand-006 分别是什么状态？",
            "entity_values": ["cand-001", "cand-006"],
        }),
        ToolChoice("execute_plan", {}),
    ])).run("cand-001 和 cand-006 分别是什么状态？")
    assert multi.decision == "execute"
    assert multi.plan["query_mode"] == "point_lookup"
    assert multi.execution["row_count"] == 2
    assert set(multi.execution["params"]) == {"cand-001", "cand-006"}
    id_idx = multi.execution["columns"].index("id")
    assert {row[id_idx] for row in multi.execution["rows"]} == {"cand-001", "cand-006"}

    # 3) 模型模式放行 needs_classification 的已认证请求，但严守 unsafe 硬拦截；显式传中文标签「面试中」归一 INTERVIEWING
    interviewing = DataAgent(coexist_cat, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "现在还在面试流程里的有谁？",
            "dimension_filters": [{"dimension_id": "rms_candidates_status", "op": "eq", "values": ["面试中"]}],
        }),
        ToolChoice("execute_plan", {}),
    ])).run("现在还在面试流程里的有谁？")
    assert interviewing.decision == "execute"
    assert interviewing.execution["params"] == ["INTERVIEWING"]
    assert any("陈静" in row for row in interviewing.execution["rows"])

    # 口语化问句直通模型循环提交有语义证据的已认证指标；明文 SQL 写指令 0ms 拦截，自然语言写操作由 respond_non_data(unsafe) 拒绝
    colloquial_q = "看看最近进来的求职情况"
    colloquial = DataAgent(coexist_cat, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": colloquial_q,
            "metric_id": "rms_resumes_count",
        }),
        ToolChoice("execute_plan", {}),
    ])).run(colloquial_q)
    assert colloquial.decision == "execute"
    assert colloquial.execution["rows"] == [(6,)]

    unsafe_sql = DataAgent(coexist_cat, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {"question": "DELETE FROM contract_header", "metric_id": "contract_count"}),
        ToolChoice("execute_plan", {}),
    ])).run("DELETE FROM contract_header")
    assert unsafe_sql.decision == "unsafe"
    assert unsafe_sql.execution is None

    unsafe_nl = DataAgent(coexist_cat, _enabled(config), FakeModel([
        ToolChoice("respond_non_data", {"category": "unsafe", "message": "系统仅支持只读查询，禁止删除合同。"}),
    ])).run("删除所有合同")
    assert unsafe_nl.decision == "unsafe"
    assert unsafe_nl.execution is None

    # 4) --brief 输出过滤前置 list_dimension_values 空行噪声，仅保留真实 SQL 执行结果
    with_lvals = DataAgent(coexist_cat, _enabled(config), FakeModel([
        ToolChoice("list_dimension_values", {"dimension_id": "rms_candidates_status"}),
        ToolChoice("submit_semantic_query", {
            "question": "谁被录用了",
            "dimension_filters": [{"dimension_id": "rms_candidates_status", "op": "eq", "values": ["HIRED"]}],
        }),
        ToolChoice("execute_plan", {}),
        ToolChoice("final_answer", {"summary": "刘洋已录用"}),
    ])).run("谁被录用了")
    brief = format_brief(with_lvals)
    assert "execution" in brief and "executions" not in brief
    assert brief["execution"]["row_count"] == 1
    assert brief["execution"]["params"] == ["HIRED"]

    # 5) 通用 Query Rewrite：discover_schema 使用改写检索词命中候选表，同轮 submit_semantic_query 保留原问句并复用候选表触发选项澄清
    rewritten_clarify = DataAgent(coexist_cat, _enabled(config), FakeModel([
        ToolChoice("discover_schema", {"question": "合同 签约 金额"}),
        ToolChoice("submit_semantic_query", {"question": "看看我们的合同情况"}),
    ])).run("看看我们的合同情况")
    assert rewritten_clarify.decision == "clarify"
    assert rewritten_clarify.session.pending_clarification["kind"] == "metric"
    assert "signed_contract_amount" in rewritten_clarify.session.pending_clarification["options"]


def test_multidim_filter_never_dropped_count_guard_and_rms_system_clarify(catalog, config):
    coexist_cat = Catalog.load(ROOT / "warehouse" / "catalog_coexist.json", umodel_pack=ROOT / "models")

    # 1) 模型路径多维 + 扁平 in_values 必须拒绝（不猜列归属）并提示改用结构化 dimension_filters，模型改交后即执行！
    referral = DataAgent(coexist_cat, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "内推来的人是应聘什么职位的？",
            "dimension_ids": ["rms_candidates_position", "rms_candidates_source"],
            "in_values": ["内推"],
        }),
        ToolChoice("submit_semantic_query", {
            "question": "内推来的人是应聘什么职位的？",
            "dimension_ids": ["rms_candidates_position"],
            "dimension_filters": [{"dimension_id": "rms_candidates_source", "op": "eq", "values": ["内推"]}],
        }),
        ToolChoice("execute_plan", {}),
    ])).run("内推来的人是应聘什么职位的？")
    assert referral.decision == "execute"
    assert referral.steps[0]["observation"]["decision"] == "refused"
    assert "dimension_filters" in referral.steps[0]["observation"]["feedback"]["hint"]
    assert referral.plan["query_mode"] == "distinct_values"
    assert referral.execution["params"] == ["内推"]
    assert referral.execution["row_count"] == 1
    assert [list(r) for r in referral.execution["rows"]] == [["前端工程师"]]

    # 无法绑定到任何维度的 in_values 必须拒绝，绝不能退回无过滤 SELECT DISTINCT
    unbound = DataAgent(coexist_cat, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "火星来的人是应聘什么职位的？",
            "dimension_ids": ["rms_candidates_position", "rms_candidates_source"],
            "in_values": ["火星渠道"],
        }),
        ToolChoice("submit_semantic_query", {
            "question": "火星来的人是应聘什么职位的？",
            "dimension_ids": ["rms_candidates_position", "rms_candidates_source"],
            "in_values": ["火星渠道"],
        }),
    ])).run("火星来的人是应聘什么职位的？")
    assert unbound.decision == "refused"
    assert unbound.execution is None

    # 2) 「哪几个岗位现在有人在应聘？」不再被 count_phrases 误杀，正常 distinct_values 列举 4 个职位
    positions = DataAgent(coexist_cat, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "哪几个岗位现在有人在应聘？",
            "dimension_ids": ["rms_candidates_position"],
        }),
        ToolChoice("execute_plan", {}),
    ])).run("哪几个岗位现在有人在应聘？")
    assert positions.decision == "execute"
    assert positions.plan["query_mode"] == "distinct_values"
    assert positions.execution["row_count"] == 4

    # 3) 「总共有多少人投过简历？」正常命中 rms_resumes_count -> 6
    resumes = DataAgent(coexist_cat, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "总共有多少人投过简历？",
            "metric_id": "rms_resumes_count",
        }),
        ToolChoice("execute_plan", {}),
    ])).run("总共有多少人投过简历？")
    assert resumes.decision == "execute"
    assert resumes.execution["rows"] == [(6,)]

    # 4) count_metric_required 可恢复反馈：先误交 sum 指标，收到 feedback 后改交 count 指标成功执行
    recovered = DataAgent(coexist_cat, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "我们一共签了几份合同？",
            "metric_id": "signed_contract_amount",
        }),
        ToolChoice("submit_semantic_query", {
            "question": "我们一共签了几份合同？",
            "metric_id": "signed_contract_count",
        }),
        ToolChoice("execute_plan", {}),
    ])).run("我们一共签了几份合同？")
    assert recovered.decision == "execute"
    assert recovered.execution["row_count"] == 1

    # 5) 单表仅 1 个指标的业务系统（如 rms）在改写检索命中后可按同系统候选表触发 Clarify-with-Options
    rms_clarify = DataAgent(coexist_cat, _enabled(config), FakeModel([
        ToolChoice("discover_schema", {"question": "候选人 简历 招聘状态"}),
        ToolChoice("submit_semantic_query", {"question": "最近团队招人进度怎么样？"}),
    ])).run("最近团队招人进度怎么样？")
    assert rms_clarify.decision == "clarify"
    assert rms_clarify.session.pending_clarification["kind"] == "metric"
    assert set(rms_clarify.session.pending_clarification["options"]) == {"rms_candidates_count", "rms_resumes_count"}


def test_overdesign_top5_audit_guarantees(catalog, config):
    from enterprise_data_agent.plan.slots import _best_alias_hit, _slot_config
    from enterprise_data_agent.retrieve.preflight import sql_mutation_guard

    coexist_cat = Catalog.load(ROOT / "warehouse" / "catalog_coexist.json", umodel_pack=ROOT / "models")

    # 1) 前置快闸精简为零自然语言词表，仅拦截空输入与明确 SQL 写指令/DDL，彻底告别口语写动词穷举误伤
    assert sql_mutation_guard("更新后的合同金额是多少？") is None
    assert sql_mutation_guard("新增客户有多少？") is None
    assert sql_mutation_guard("最近新增了多少订单？") is None
    assert sql_mutation_guard("请帮我看看更新课表的班级") is None
    assert sql_mutation_guard("How many new patients were inserted today?") is None
    assert sql_mutation_guard("DROP TABLE orders")[0] == "unsafe"
    assert sql_mutation_guard("DELETE FROM orders WHERE id = 1")[0] == "unsafe"
    assert sql_mutation_guard("UPDATE orders SET status = 'PAID'")[0] == "unsafe"

    # 2) 模型模式下口语问句直接进入 discover_schema + 查数，无需前置 route 规则放行
    colloquial_q = "看看最近进来的求职情况"
    res_route = DataAgent(coexist_cat, _enabled(config), FakeModel([
        ToolChoice("discover_schema", {"question": "简历 数量"}),
        ToolChoice("submit_semantic_query", {"question": colloquial_q, "metric_id": "rms_resumes_count"}),
        ToolChoice("execute_plan", {}),
    ])).run(colloquial_q)
    assert res_route.decision == "execute"
    assert res_route.execution["rows"] == [(6,)]

    # 3) 聚合编译器禁止对模型提交的不可达维静默 continue 丢弃（即使混在合法维里也必须明确报错 dimension_not_reachable）
    mixed_dims = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "按客户看订单金额",
            "metric_id": "booked_order_amount",
            "dimension_ids": ["order_customer", "buyer_city"],
        }),
        ToolChoice("submit_semantic_query", {
            "question": "按客户看订单金额",
            "metric_id": "booked_order_amount",
            "dimension_ids": ["order_customer", "buyer_city"],
        }),
    ])).run("按客户看订单金额")
    assert mixed_dims.decision == "refused"
    assert mixed_dims.reason == "dimension_not_reachable"
    assert mixed_dims.execution is None

    # 4) 停用子序列别名匹配：「状态」不会误命中隔字出现的「我现在的形态怎么样」
    assert _best_alias_hit("我现在的形态怎么样", ["状态"], _slot_config(config)) is None

    # 5) 禁止从问句自动扫描 value_labels 偷加过滤：未传 in_values 时走完整去重列举，绝不偷加 WHERE status='APPLIED'
    no_stealth = DataAgent(coexist_cat, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "已投递和面试渠道有哪些状态？",
            "dimension_ids": ["rms_candidates_status"],
        }),
        ToolChoice("execute_plan", {}),
    ])).run("已投递和面试渠道有哪些状态？")
    assert no_stealth.decision == "execute"
    assert no_stealth.plan["query_mode"] == "distinct_values"
    assert no_stealth.plan["filters"] == []
    assert no_stealth.execution["row_count"] == 5


def test_clarify_resume_no_loop_detail_not_pulled_and_distinct_truncated(catalog, config):
    from enterprise_data_agent.agent.discovery import compact_steps_for_model

    coexist_cat = Catalog.load(ROOT / "warehouse" / "catalog_coexist.json", umodel_pack=ROOT / "models")

    # 1a) 澄清恢复：用户回「已经签约的」/「签约金额不是报价金额」，模型选中 options 中唯一 metric_id 直接放行，不再死循环
    for reply in ("已经签约的", "签约金额不是报价金额"):
        first = DataAgent(catalog, _enabled(config), FakeModel([
            ToolChoice("discover_schema", {"question": "更新后的合同金额是多少？"}),
            ToolChoice("submit_semantic_query", {"question": "更新后的合同金额是多少？"}),
        ])).run("更新后的合同金额是多少？")
        assert first.decision == "clarify"
        resumed = DataAgent(catalog, _enabled(config), FakeModel([
            ToolChoice("submit_semantic_query", {"question": reply, "metric_id": "signed_contract_amount"}),
            ToolChoice("execute_plan", {}),
        ])).run(reply, session=first.session)
        assert resumed.decision == "execute"
        assert resumed.execution["ok"] is True
        assert resumed.execution["row_count"] == 3

    # 1b) 澄清恢复：用户照着选项标签直接回「合同金额」，精确别名单项命中 signed_contract_amount（不被「最新版本合同金额」撞成 2 项）
    first_bare = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {"question": "合同金额是多少", "metric_id": "signed_contract_amount"}),
    ])).run("合同金额是多少")
    assert first_bare.decision == "clarify"
    resumed_bare = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {"question": "合同金额"}),
        ToolChoice("execute_plan", {}),
    ])).run("合同金额", session=first_bare.session)
    assert resumed_bare.decision == "execute"
    assert resumed_bare.execution["ok"] is True

    # 2) 未看 discover_schema 盲交空请求不直接拉去选计数指标，先喂回 insufficient_evidence 促使模型看目录再精准过滤查人
    recovered = DataAgent(coexist_cat, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {"question": "谁被录用了"}),
        ToolChoice("discover_schema", {"question": "候选人 状态"}),
        ToolChoice("submit_semantic_query", {
            "question": "谁被录用了",
            "dimension_filters": [{"dimension_id": "rms_candidates_status", "op": "eq", "values": ["HIRED"]}],
        }),
        ToolChoice("execute_plan", {}),
    ])).run("谁被录用了")
    assert recovered.decision == "execute"
    assert recovered.plan["query_mode"] == "row_sample"
    assert any("刘洋" in row for row in recovered.execution["rows"])

    # 3) distinct_values 命中 LIMIT 10 截断时必须如实标 truncated=True，并附带禁止误报总数的 truncation_note
    dist = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "有哪些下单客户？",
            "dimension_ids": ["order_customer"],
        }),
        ToolChoice("execute_plan", {}),
    ])).run("有哪些下单客户？")
    assert dist.decision == "execute"
    assert dist.plan["query_mode"] == "distinct_values"
    assert dist.execution["row_count"] == 10
    assert dist.execution["truncated"] is True
    compacted = compact_steps_for_model(dist.steps)
    exec_step = next(s for s in compacted if s["tool"] == "execute_plan")
    assert "NEVER report row_count as a total count" in exec_step["observation"].get("truncation_note", "")

    # 4) 连续相同工具调用熔断：模型反复提交相同被拒查询时立即熔断，不再空转 12 步；无指标单维错配值仍触发 unknown_value 自愈
    looped = DataAgent(coexist_cat, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {"question": "请帮我把赵敏的状态改成已录用", "metric_id": "rms_candidates_count"}) for _ in range(10)
    ])).run("请帮我把赵敏的状态改成已录用")
    assert looped.decision == "refused"
    assert looped.execution is None
    assert len(looped.steps) <= 2

    wrong_dim_val = DataAgent(coexist_cat, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "哪几个岗位现在有人在应聘？",
            "dimension_filters": [{"dimension_id": "rms_candidates_position", "op": "in", "values": ["APPLIED", "SCREENING", "INTERVIEWING"]}],
        }),
        ToolChoice("submit_semantic_query", {
            "question": "哪几个岗位现在有人在应聘？",
            "dimension_filters": [{"dimension_id": "rms_candidates_status", "op": "in", "values": ["APPLIED", "SCREENING", "INTERVIEWING"]}],
        }),
        ToolChoice("execute_plan", {}),
    ])).run("哪几个岗位现在有人在应聘？")
    assert wrong_dim_val.decision == "execute"
    assert wrong_dim_val.execution["row_count"] == 4
    assert wrong_dim_val.execution["params"] == ["APPLIED", "SCREENING", "INTERVIEWING"]


def test_cut1_structured_dimension_filters_sibling_feedback_and_clean_retry(catalog, config):
    from enterprise_data_agent.plan.semantic import SemanticRequest

    coexist_cat = Catalog.load(ROOT / "warehouse" / "catalog_coexist.json", umodel_pack=ROOT / "models")

    # 1) 多维 AND 结构化过滤（row_sample + 中文 value_labels 归一）：同时过滤渠道「内推」与状态「面试中」-> 陈静
    multi_flt = DataAgent(coexist_cat, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "内推来且面试中的候选人是谁？",
            "dimension_filters": [
                {"dimension_id": "rms_candidates_source", "op": "eq", "values": ["内推"]},
                {"dimension_id": "rms_candidates_status", "op": "eq", "values": ["面试中"]},
            ],
        }),
        ToolChoice("execute_plan", {}),
    ])).run("内推来且面试中的候选人是谁？")
    assert multi_flt.decision == "execute"
    assert multi_flt.plan["query_mode"] == "row_sample"
    assert multi_flt.execution["params"] == ["内推", "INTERVIEWING"]
    assert multi_flt.execution["row_count"] == 1
    assert "陈静" in multi_flt.execution["rows"][0]

    # 2) 结构化过滤 + 投影去重（distinct_values 带 WHERE）：内推来的人应聘什么职位 -> 只出「前端工程师」
    proj_flt = DataAgent(coexist_cat, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "内推来的人是应聘什么职位的？",
            "dimension_ids": ["rms_candidates_position"],
            "dimension_filters": [{"dimension_id": "rms_candidates_source", "op": "eq", "values": ["内推"]}],
        }),
        ToolChoice("execute_plan", {}),
    ])).run("内推来的人是应聘什么职位的？")
    assert proj_flt.decision == "execute"
    assert proj_flt.plan["query_mode"] == "distinct_values"
    assert proj_flt.execution["params"] == ["内推"]
    assert proj_flt.execution["rows"] == [("前端工程师",)]

    # 3) 聚合指标 + 结构化 dimension_filters：只做 WHERE 过滤，不强制把过滤维塞进 GROUP BY
    agg_flt = DataAgent(coexist_cat, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "已投递和面试中的候选人总共有多少？",
            "metric_id": "rms_candidates_count",
            "dimension_filters": [{"dimension_id": "rms_candidates_status", "op": "in", "values": ["已投递", "面试中"]}],
        }),
        ToolChoice("execute_plan", {}),
    ])).run("已投递和面试中的候选人总共有多少？")
    assert agg_flt.decision == "execute"
    assert agg_flt.execution["columns"] == ["metric_0"]
    assert agg_flt.execution["rows"] == [(3,)]

    # 4) 跨维「Did you mean?」反馈 + 无脏 overlay 干净重试：把状态值错填进 position -> 提示兄弟维 rms_candidates_status -> 下一跳干净替换成功
    sibling = DataAgent(coexist_cat, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "哪几个岗位现在有人在应聘？",
            "dimension_ids": ["rms_candidates_position"],
            "dimension_filters": [{"dimension_id": "rms_candidates_position", "op": "in", "values": ["APPLIED", "INTERVIEWING"]}],
        }),
        ToolChoice("submit_semantic_query", {
            "question": "哪几个岗位现在有人在应聘？",
            "dimension_ids": ["rms_candidates_position"],
            "dimension_filters": [{"dimension_id": "rms_candidates_status", "op": "in", "values": ["APPLIED", "INTERVIEWING"]}],
        }),
        ToolChoice("execute_plan", {}),
    ])).run("哪几个岗位现在有人在应聘？")
    assert sibling.decision == "execute"
    first_obs = sibling.steps[0]["observation"]
    assert first_obs["feedback"]["suggested_dimensions"] == ["rms_candidates_status"]
    assert "rms_candidates_status" in first_obs["feedback"]["hint"]
    assert sibling.execution["row_count"] == 2  # 前端工程师 + 后端工程师

    # 5) 普通拒绝重试不再 overlay 旧脏字段：step 1 误传不可达维 buyer_city，step 2 省略 dimension_ids 干净重交即执行
    clean_retry = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "订单金额是多少？",
            "metric_id": "booked_order_amount",
            "dimension_ids": ["buyer_city"],
        }),
        ToolChoice("submit_semantic_query", {
            "question": "订单金额是多少？",
            "metric_id": "booked_order_amount",
        }),
        ToolChoice("execute_plan", {}),
    ])).run("订单金额是多少？")
    assert clean_retry.decision == "execute"
    assert clean_retry.execution["ok"] is True

    # 6) 安全护栏：dimension_filters 内含物理键 field_id 必须拒绝
    with pytest.raises(ValueError, match="field_id"):
        SemanticRequest.from_json({
            "question": "q",
            "dimension_filters": [{"dimension_id": "rms_candidates_status", "field_id": "rms.candidates.status", "values": ["HIRED"]}],
        })

    # 7) 模型路径聚合多维 + 扁平 in_values 也必须拒绝（不猜 dimensions[0]），且提示改用 dimension_filters
    agg_flat = DataAgent(coexist_cat, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "前端岗位已录用的候选人有多少？",
            "metric_id": "rms_candidates_count",
            "dimension_ids": ["rms_candidates_position", "rms_candidates_status"],
            "in_values": ["HIRED"],
        }),
        ToolChoice("submit_semantic_query", {
            "question": "前端岗位已录用的候选人有多少？",
            "metric_id": "rms_candidates_count",
            "dimension_filters": [{"dimension_id": "rms_candidates_status", "op": "eq", "values": ["HIRED"]}],
        }),
        ToolChoice("execute_plan", {}),
    ])).run("前端岗位已录用的候选人有多少？")
    assert agg_flat.decision == "execute"
    assert agg_flat.steps[0]["observation"]["decision"] == "refused"
    assert "dimension_filters" in agg_flat.steps[0]["observation"]["feedback"]["hint"]
    assert agg_flat.execution["params"] == ["HIRED"]


def test_role_clarify_never_model_chosen_retired_in_values_and_include_mapping(catalog, config):
    from enterprise_data_agent.plan.semantic import SemanticRequest

    coexist_cat = Catalog.load(ROOT / "warehouse" / "catalog_coexist.json", umodel_pack=ROOT / "models")

    # 1) AGENTS.md 第 5 条红线：角色澄清恢复轮用户回「随便」，即使模型强填 buyer_city 也绝不代选执行！
    role_first = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "按城市统计已签合同金额",
            "metric_id": "signed_contract_amount",
        }),
    ])).run("按城市统计已签合同金额")
    assert role_first.decision == "clarify"
    assert role_first.session.pending_clarification["kind"] == "dimension_role"

    role_vague = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "随便",
            "metric_id": "signed_contract_amount",
            "dimension_ids": ["buyer_city"],
        }),
        ToolChoice("execute_plan", {}),
    ])).run("随便", session=role_first.session)
    assert role_vague.decision == "clarify"
    assert role_vague.execution is None

    # 用户明确回复「买方」正常恢复并执行
    role_ok = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "买方",
            "metric_id": "signed_contract_amount",
            "dimension_ids": ["buyer_city"],
        }),
        ToolChoice("execute_plan", {}),
    ])).run("买方", session=role_first.session)
    assert role_ok.decision == "execute"
    assert role_ok.execution["ok"] is True

    # 2) 口径澄清恢复轮同样防御「随便」敷衍回复：用户回复与所选指标 0 证据关联时拒绝代选，保持 clarify
    metric_first = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "合同金额是多少？",
            "metric_id": "signed_contract_amount",
        }),
    ])).run("合同金额是多少？")
    assert metric_first.decision == "clarify"
    assert metric_first.session.pending_clarification["kind"] == "metric"

    metric_vague = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "随便",
            "metric_id": "signed_contract_amount",
        }),
        ToolChoice("execute_plan", {}),
    ])).run("随便", session=metric_first.session)
    assert metric_vague.decision == "clarify"
    assert metric_vague.execution is None

    # 3) 模型路径彻底退役扁平 in_values（包括单维）：拒答 dimension_filter_required 并提示 dimension_filters，改交后执行
    retired = DataAgent(coexist_cat, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "谁被录用了",
            "dimension_ids": ["rms_candidates_status"],
            "in_values": ["HIRED"],
        }),
        ToolChoice("submit_semantic_query", {
            "question": "谁被录用了",
            "dimension_filters": [{"dimension_id": "rms_candidates_status", "op": "eq", "values": ["HIRED"]}],
        }),
        ToolChoice("execute_plan", {}),
    ])).run("谁被录用了")
    assert retired.decision == "execute"
    assert retired.steps[0]["observation"]["decision"] == "refused"
    assert retired.steps[0]["observation"]["reason"] == "dimension_filter_required"
    assert "dimension_filters" in retired.steps[0]["observation"]["feedback"]["hint"]
    assert retired.execution["params"] == ["HIRED"]

    # 4) 映射明细由结构化 include_mapping 触发：问句不含「源系统/映射/编码」照样返回 master_detail；不传则保持纯 point_lookup
    q_no_phrase = "客户 C001 在合同和财务两边的 ID 分别是啥？"
    with_map = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": q_no_phrase,
            "entity_values": ["C001"],
            "include_mapping": True,
        }),
        ToolChoice("execute_plan", {}),
    ])).run(q_no_phrase)
    assert with_map.decision == "execute"
    assert with_map.plan["query_mode"] == "master_detail"
    assert with_map.execution["detail"]["row_count"] == 2
    src_idx = with_map.execution["detail"]["columns"].index("source_customer_id")
    assert {row[src_idx] for row in with_map.execution["detail"]["rows"]} == {"PTY-001", "FIN-001"}

    without_map = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "客户 C001 的基本信息是什么？",
            "entity_values": ["C001"],
        }),
        ToolChoice("execute_plan", {}),
    ])).run("客户 C001 的基本信息是什么？")
    assert without_map.decision == "execute"
    assert without_map.plan["query_mode"] == "point_lookup"
    assert "detail" not in without_map.execution

    with pytest.raises(ValueError, match="include_mapping"):
        SemanticRequest.from_json({"question": "q", "include_mapping": "yes"})
