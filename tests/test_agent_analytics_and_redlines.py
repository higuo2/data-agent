from __future__ import annotations
import copy
import json
from pathlib import Path
import pytest
from enterprise_data_agent.__main__ import format_brief
from enterprise_data_agent.agent import DataAgent, FakeModel, ToolChoice
from enterprise_data_agent.agent.discovery import (
    annotate_execution_insights,
    check_answer_grounding,
)
from enterprise_data_agent.catalog import Catalog
from enterprise_data_agent.plan import (
    QueryPlan,
    QueryPlanValidator,
    QueryPlanner,
    SemanticRequest,
)
from enterprise_data_agent.plan.sql_renderer import SqlRenderer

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


# -- B1: Semantic operators (MIN/MAX, multi-metric, full-expr HAVING, sort_by) --


def test_b1_min_max_aggregates_sqlite_and_mysql(catalog, config):
    cat = copy.deepcopy(catalog)
    cat.ontology = copy.deepcopy(catalog.ontology)
    cat.ontology["metrics"].extend([
        {
            "id": "max_signed_contract_amount",
            "aliases": ["单笔最高签约金额", "最高合同金额"],
            "model": "contracts.contract_header",
            "measure": "signed_amount_tax_included",
            "aggregation": "max",
            "grain": "one row per contract",
            "filters": ["contracts.contract_header.status = 'SIGNED'"],
        },
        {
            "id": "earliest_signed_date",
            "aliases": ["最早签约日期", "最早合同签约时间"],
            "model": "contracts.contract_header",
            "measure": "signed_at",
            "aggregation": "min",
            "grain": "one row per contract",
            "filters": ["contracts.contract_header.status = 'SIGNED'"],
        },
    ])
    planner = QueryPlanner(cat, config)
    # 1) 数值型 MAX 在多币种事实表上必须受币种策略保护（按币种分组），并在 SQLite 真库跑通。
    max_res = planner.plan(
        "按币种看单笔最高签约金额是多少？",
        execute=True,
        request=SemanticRequest(metric_ids=("max_signed_contract_amount",)),
    )
    assert max_res.executable is True
    assert max_res.plan.currency_policy["mode"] == "group_by_currency"
    assert "MAX(f.\"signed_amount_tax_included\")" in max_res.execution["sql"]
    assert max_res.execution["ok"] is True
    assert max_res.execution["row_count"] == 3

    # 2) 非数值型日期 MIN 不需要币种分组，直接返回全局最早日期。
    min_res = planner.plan(
        "最早签约日期是什么时候？",
        execute=True,
        request=SemanticRequest(metric_ids=("earliest_signed_date",)),
    )
    assert min_res.executable is True
    assert min_res.plan.currency_policy["mode"] == "none"
    assert "MIN(f.\"signed_at\")" in min_res.execution["sql"]
    assert min_res.execution["ok"] is True
    assert min_res.execution["row_count"] == 1
    assert str(min_res.execution["rows"][0][0]).startswith("20")

    # 3) 配置驱动：从 aggregate_allowlist 移除 MAX 后立即拒绝 unsupported_aggregate。
    cfg_no_max = copy.deepcopy(config)
    cfg_no_max["query_plan"]["aggregate_allowlist"] = ["SUM", "COUNT", "AVG", "COUNT_DISTINCT"]
    blocked = QueryPlanner(cat, cfg_no_max).plan(
        "按币种看单笔最高签约金额是多少？",
        execute=False,
        request=SemanticRequest(metric_ids=("max_signed_contract_amount",)),
    )
    assert blocked.decision == "refused"
    assert blocked.reason == "unsupported_aggregate"


def test_b1_same_fact_multi_metric_single_query_and_sort_by(catalog, config):
    q = "按买方城市统计已签合同金额和已签合同份数，按份数降序排列"
    result = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": q,
            "metric_ids": ["signed_contract_amount", "signed_contract_count"],
            "dimension_ids": ["buyer_city"],
            "sort_by": "signed_contract_count",
            "sort_order": "desc",
        }),
        ToolChoice("execute_plan", {}),
    ])).run(q)
    assert result.decision == "execute"
    assert result.execution is not None and result.execution["ok"] is True
    sql = result.execution["sql"]
    assert 'SUM(f."signed_amount_tax_included") AS "metric_0"' in sql
    assert 'COUNT(*) AS "metric_1"' in sql
    assert 'ORDER BY "metric_1" DESC' in sql
    assert result.execution["semantic_columns"]["metric_0"] == "signed_contract_amount"
    assert result.execution["semantic_columns"]["metric_1"] == "signed_contract_count"
    assert result.execution["row_count"] > 0


def test_b1_incompatible_multi_metric_filter_mismatch_rejected(catalog, config):
    # signed_contract_amount 带 status='SIGNED'，contract_count 无状态过滤：同表但认证口径不同，严禁静默合并！
    q = "按买方城市看已签合同金额和全部合同份数"
    result = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": q,
            "metric_ids": ["signed_contract_amount", "contract_count"],
            "dimension_ids": ["buyer_city"],
        }),
        ToolChoice("submit_semantic_query", {
            "question": q,
            "metric_ids": ["signed_contract_amount", "contract_count"],
            "dimension_ids": ["buyer_city"],
        }),
    ])).run(q)
    assert result.decision == "refused"
    assert result.reason == "metric_filter_mismatch"
    assert result.execution is None
    fb = result.steps[0]["observation"]["feedback"]
    assert "separate" in fb["hint"]


def test_b1_having_full_expression_sqlite_mysql_and_redlines(catalog, config):
    # 1) SQLite 真库：HAVING 渲染完整聚合表达式（不依赖 SELECT 别名），精确过滤分组结果。
    q = "按买方城市看已签合同金额超过 600000 的城市有哪些？"
    result = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": q,
            "metric_id": "signed_contract_amount",
            "dimension_ids": ["buyer_city"],
            "having": [{"metric_id": "signed_contract_amount", "op": "gt", "value": 600000}],
        }),
        ToolChoice("execute_plan", {}),
    ])).run(q)
    assert result.decision == "execute"
    sql = result.execution["sql"]
    assert 'HAVING SUM(f."signed_amount_tax_included") > ?' in sql
    assert 'HAVING "metric_0"' not in sql
    assert 600000 in result.execution["params"]
    assert result.execution["row_count"] >= 1
    assert all(row[0] > 600000 for row in result.execution["rows"])

    # 2) MySQL 方言渲染：反引号 + 完整聚合表达式 HAVING SUM(f.`signed_amount_tax_included`) > ?。
    mysql_cat = copy.deepcopy(catalog)
    for sys_item in mysql_cat.systems:
        if sys_item.get("system_id") == "contracts":
            sys_item["engine"] = "mysql"
    mysql_sql, mysql_params = SqlRenderer().render(QueryPlan.from_json(result.plan), mysql_cat)
    assert "HAVING SUM(f.`signed_amount_tax_included`) > ?" in mysql_sql
    assert "HAVING `metric_0`" not in mysql_sql
    assert 600000 in mysql_params

    # 3) 安全红线：having 含物理列 field_id 立即抛错；引用未在查询里的 metric_id 被拒；Validator 拦截非法 having。
    with pytest.raises(ValueError, match="field_id"):
        SemanticRequest.from_json({
            "question": q,
            "metric_id": "signed_contract_amount",
            "having": [{"metric_id": "signed_contract_amount", "field_id": "contracts.contract_header.signed_amount_tax_included", "op": "gt", "value": 100}],
        })
    bad_mid = QueryPlanner(catalog, config).plan(
        q,
        request=SemanticRequest.from_json({
            "question": q,
            "metric_id": "signed_contract_amount",
            "dimension_ids": ["buyer_city"],
            "having": [{"metric_id": "quoted_amount", "op": "gt", "value": 100}],
        }),
    )
    assert bad_mid.decision == "refused"
    assert bad_mid.reason == "unknown_field"

    tampered_dict = copy.deepcopy(result.plan)
    tampered_dict["having"] = [{"metric_id": "signed_contract_amount", "op": "gt", "value": "not-a-number"}]
    val = QueryPlanValidator(catalog, config).validate(QueryPlan.from_json(tampered_dict))
    assert val.valid is False


# -- B2: Deterministic Provenance Card + Numeric Grounding Guard --


def test_b2_provenance_card_on_aggregate_and_derived(catalog, config):
    q = "2025 年相比 2024 年已签署合同金额按币种增长了多少？"
    res = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": q, "metric_id": "signed_contract_amount", "time_phrases": ["2024-01-01/2024-12-31"],
        }),
        ToolChoice("execute_plan", {}),
        ToolChoice("submit_semantic_query", {
            "question": q, "metric_id": "signed_contract_amount", "time_phrases": ["2025-01-01/2025-12-31"],
        }),
        ToolChoice("execute_plan", {}),
        ToolChoice("compare_results", {"operation": "growth_rate", "left_index": 1, "right_index": 0}),
        ToolChoice("final_answer", {"summary": "2025 年已签署合同金额按币种较 2024 年均显著增长。"}),
    ])).run(q)
    assert res.decision == "execute"
    assert res.provenance is not None
    assert len(res.provenance["queries"]) == 2
    q0 = res.provenance["queries"][0]
    assert q0["source_id"] == "contracts"
    assert q0["fact_table"] == "contracts.contract_header"
    assert q0["metrics"][0]["metric_id"] == "signed_contract_amount"
    assert q0["metrics"][0]["label"]
    assert q0["currency_policy"]["mode"] == "group_by_currency"
    assert any(f.get("value") == "SIGNED" for f in q0["applied_filters"])
    assert res.provenance["derived_operations"][0]["operation"] == "growth_rate"
    brief = format_brief(res)
    assert brief["provenance"] == res.provenance


def test_b2_grounding_guard_catches_hallucination_and_respects_exclusions(catalog, config):
    # 1) 幻觉数字被拦截一次并迫使模型改写为真实落地数字，绝不放行编造值。
    q = "我们一共开出了多少张发票？"
    res = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {"question": q, "metric_id": "finance_invoices_count"}),
        ToolChoice("execute_plan", {}),
        ToolChoice("final_answer", {"summary": "我们一共开出了 999 张发票。"}),
        ToolChoice("final_answer", {"summary": "我们一共开出了 40 张发票。"}),
    ])).run(q)
    assert res.decision == "execute"
    assert res.answer == "我们一共开出了 40 张发票。"
    rejected_step = next(s for s in res.steps if s["tool"] == "final_answer" and s["observation"].get("accepted") is False)
    assert rejected_step["observation"]["reason"] == "ungrounded_answer"
    assert "999" in rejected_step["observation"]["ungrounded_numbers"]

    # 2) 排除项零误杀：年份/日期/编号/序号排名/用户问句阈值/四舍五入百分比/万单位全部正常放行。
    execs = [{
        "plan": {
            "having": [{"metric_id": "signed_contract_amount", "op": "gt", "value": 500}],
            "filters": [{"field_id": "contracts.contract_header.status", "op": "eq", "value": "SIGNED"}],
            "limit": 3,
        },
        "execution": {
            "ok": True,
            "row_count": 3,
            "truncated": False,
            "columns": ["metric_0", "dim_0"],
            "rows": [(1109169.61, "上海"), (590928.24, "香港"), (415885.55, "深圳")],
        },
    }]
    steps = [{
        "tool": "compare_results",
        "observation": {"ok": True, "rows": [{"share_pct": 59.19, "growth_pct": 67.77}]},
    }]
    good_summary = (
        "2025年截至2025-12-31，超过 500 元的前 3 名如下（参考编号 SK-0001）：\n"
        "1. 第1名上海：1,109,169.61 元（约 110.92 万，占比 59.2%，增长 67.77%）；\n"
        "2. 第2名香港：590,928.24 元；\n"
        "3. 第3名深圳：415,885.55 元。"
    )
    ok_check = check_answer_grounding(good_summary, execs, steps, question="2025 年前 3 名超过 500 元的城市？")
    assert ok_check["ok"] is True

    # 3) 截断总数误报守卫：truncated=True 时说「一共有 10 个客户」被拦，注明「前 10 个（已截断）」放行。
    trunc_execs = [{
        "plan": {"limit": 10},
        "execution": {"ok": True, "row_count": 10, "truncated": True, "columns": ["dim_0"], "rows": [("C001",)] * 10},
    }]
    assert check_answer_grounding("我们一共有 10 个客户。", trunc_execs, [], "有哪些客户？")["ok"] is False
    assert check_answer_grounding("展示前 10 个客户（结果已截断，并非总数）。", trunc_execs, [], "有哪些客户？")["ok"] is True

    # 4) 配置开关关闭后直接放行。
    cfg_off = _enabled(config)
    cfg_off["agent"]["grounding_check_enabled"] = False
    off_res = DataAgent(catalog, cfg_off, FakeModel([
        ToolChoice("submit_semantic_query", {"question": q, "metric_id": "finance_invoices_count"}),
        ToolChoice("execute_plan", {}),
        ToolChoice("final_answer", {"summary": "测试关闭开关：999。"}),
    ])).run(q)
    assert off_res.decision == "execute"
    assert "999" in (off_res.answer or "")


# -- B3: Bounded 1x 0-Row Auto-Diagnosis + Concentration Insight + Schema --


def test_b3_empty_result_bounded_one_followup_diagnosis(catalog, config):
    # 1) 正常自检闭环：2029 年查得 0 行 -> 触发 empty_result_hint -> 补查 1 次按年分布 -> 交代 0 行与真实年份覆盖范围。
    q = "2029 年签署的合同金额是多少？"
    diag = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": q, "metric_id": "signed_contract_amount", "time_phrases": ["2029 年"],
        }),
        ToolChoice("execute_plan", {}),
        ToolChoice("submit_semantic_query", {
            "question": q, "metric_id": "signed_contract_amount", "time_bucket_grain": "year",
        }),
        ToolChoice("execute_plan", {}),
        ToolChoice("final_answer", {"summary": "2029 年无已签署合同记录（0 条）；库中实际有数据的年份覆盖 2024 年和 2025 年。"}),
    ])).run(q)
    assert diag.decision == "execute"
    exec_steps = [s for s in diag.steps if s["tool"] == "execute_plan"]
    assert len(exec_steps) == 2
    assert exec_steps[0]["observation"]["row_count"] == 0
    assert "AT MOST ONE" in exec_steps[0]["observation"].get("empty_result_hint", "")
    assert exec_steps[1]["observation"]["row_count"] > 0

    # 1b) 补查时模型仅去掉 time_phrases（不设 time_bucket_grain）也必须真实放掉原问句里的 2029 年过滤。
    diag_drop = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": q, "metric_id": "signed_contract_amount", "time_phrases": ["2029 年"],
        }),
        ToolChoice("execute_plan", {}),
        ToolChoice("submit_semantic_query", {
            "question": q, "metric_id": "signed_contract_amount",
        }),
        ToolChoice("execute_plan", {}),
        ToolChoice("final_answer", {"summary": "2029 年为 0 条；全量历史有 3 个币种数据。"}),
    ])).run(q)
    assert diag_drop.decision == "execute"
    drop_execs = [s for s in diag_drop.steps if s["tool"] == "execute_plan"]
    assert drop_execs[0]["observation"]["row_count"] == 0
    assert drop_execs[1]["observation"]["row_count"] == 3
    assert "signed_at" not in drop_execs[1]["observation"]["sql"]

    # 2) 硬预算上限：补查 1 次后仍为 0 行，再企图提交第 3 次查询会被代码直接拦截，迫使立刻 final_answer 收口。
    q2 = "2029 年签署的合同金额是多少？"
    capped = DataAgent(catalog, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": q2, "metric_id": "signed_contract_amount", "time_phrases": ["2029 年"],
        }),
        ToolChoice("execute_plan", {}),
        ToolChoice("submit_semantic_query", {
            "question": q2, "metric_id": "signed_contract_amount", "time_phrases": ["2030 年"],
        }),
        ToolChoice("execute_plan", {}),
        ToolChoice("submit_semantic_query", {
            "question": q2, "metric_id": "signed_contract_amount", "time_phrases": ["2031 年"],
        }),
        ToolChoice("final_answer", {"summary": "2029 年和 2030 年均无已签署合同数据。"}),
    ])).run(q2)
    assert capped.decision == "execute"
    exec_steps2 = [s for s in capped.steps if s["tool"] == "execute_plan"]
    assert len(exec_steps2) == 2
    assert "exhausted" in exec_steps2[1]["observation"].get("empty_result_hint", "")
    blocked_submits = [
        s for s in capped.steps
        if s["tool"] == "submit_semantic_query" and s["observation"].get("accepted") is False
    ]
    assert blocked_submits and "empty_diagnosis_budget_exhausted" in blocked_submits[0]["observation"]["reason"]


def test_b3_concentration_insight_per_currency_and_config_driven(catalog, config):
    obs = {
        "ok": True,
        "truncated": False,
        "columns": ["metric_0", "dim_0", "currency"],
        "rows": [
            (700.0, "上海", "CNY"),
            (200.0, "北京", "CNY"),
            (100.0, "深圳", "CNY"),
            (400.0, "上海", "USD"),
            (350.0, "北京", "USD"),
            (250.0, "深圳", "USD"),
        ],
    }
    plan_json = {"query_mode": "aggregate"}
    annotate_execution_insights(obs, plan_json, concentration_threshold=0.6)
    assert "insights" in obs
    assert len(obs["insights"]) == 1
    assert obs["insights"][0]["currency"] == "CNY"
    assert obs["insights"][0]["top_group"] == {"dim_0": "上海"}
    assert obs["insights"][0]["share_pct"] == 70.0

    # 提高阈值到 0.80 不触发（完全配置驱动）；非法配置报错。
    obs2 = {k: v for k, v in obs.items() if k != "insights"}
    annotate_execution_insights(obs2, plan_json, concentration_threshold=0.8)
    assert "insights" not in obs2

    bad_cfg = copy.deepcopy(config)
    bad_cfg["agent"]["concentration_threshold"] = 1.5
    with pytest.raises(ValueError, match="concentration_threshold"):
        DataAgent(catalog, bad_cfg)


def test_b3_native_openai_tool_schema_exposes_combo_b_fields(catalog, config):
    tools = DataAgent(catalog, _enabled(config), FakeModel([])).registry.openai_tools()
    by_name = {t["function"]["name"]: t["function"]["parameters"] for t in tools}
    assert "run_sql" not in by_name
    submit_props = by_name["submit_semantic_query"]["properties"]
    assert "metric_ids" in submit_props
    assert "having" in submit_props
    assert "sort_by" in submit_props


def test_universal_resume_fallback_value_labels_having_hint_and_mapping_guidance(config):
    """通用修复回归：1) 澄清已确定性匹配选项时防模型手滑退回 clarify（同时敷衍回复仍澄清）；
    2) list_dimension_values 带回 value_labels 与 description；
    3) 行级 comparisons 0 行自检精准提示改用 having 且不加 time_bucket_grain；
    4) locate_value 与 discover_schema 暴露 supports_mapping_lookup 引导 include_mapping=true。"""
    from enterprise_data_agent.plan.slots import SessionState

    coexist = Catalog.load(ROOT / "warehouse" / "catalog_coexist.json", umodel_pack=ROOT / "models")
    enabled = _enabled(config)

    # 1) MT03: user answers unambiguously ("最新版本合同金额"), simulated flaky model passes table ref as system_id
    #    -> deterministic resume recovers current_contract_version_amount (9071876.0).
    sess = SessionState()
    a1 = DataAgent(coexist, enabled, FakeModel([
        ToolChoice("submit_semantic_query", {"question": "合同金额是多少？"}),
        ToolChoice("submit_semantic_query", {
            "question": "最新版本合同金额",
            "metric_id": "current_contract_version_amount",
            "system_id": "contracts.contract_version",  # model mistakenly copies option_labels.model
        }),
    ]))
    r1 = a1.run("合同金额是多少？", session=sess)
    assert r1.decision == "clarify"
    r2 = a1.run("最新版本合同金额", session=sess)
    assert r2.decision == "execute"
    assert r2.execution and r2.execution["ok"] is True
    assert abs(float(r2.execution["rows"][0][0]) - 9071876.0) < 0.01

    # Red-line check: evasive answer ("随便") MUST NOT trigger deterministic resume fallback
    sess_evade = SessionState()
    a_evade = DataAgent(coexist, enabled, FakeModel([
        ToolChoice("submit_semantic_query", {"question": "合同金额是多少？"}),
        ToolChoice("submit_semantic_query", {"question": "随便", "metric_id": "signed_contract_amount"}),
    ]))
    assert a_evade.run("合同金额是多少？", session=sess_evade).decision == "clarify"
    assert a_evade.run("随便", session=sess_evade).decision == "clarify"

    # 2) MT04: list_dimension_values returns value_labels + description alongside sampled raw enum codes
    a_dim = DataAgent(coexist, enabled, FakeModel([]))
    dim_obs = a_dim.registry.call("list_dimension_values", {"dimension_id": "rms_candidates_status"})
    assert dim_obs["ok"] is True
    assert "HIRED" in dim_obs["values"]
    assert isinstance(dim_obs.get("value_labels"), dict) and "HIRED" in dim_obs["value_labels"]
    assert dim_obs.get("description")

    # 3) ADV01: row-level WHERE comparisons returning 0 rows on grouped query gives HAVING hint (not time_bucket_grain='year')
    obs_zero: dict = {"ok": True, "row_count": 0, "rows": []}
    plan_cmp = {
        "query_mode": "aggregate",
        "time": None,
        "having": [],
        "dimensions": [{"dimension_id": "buyer_city"}],
        "filters": [{"field_id": "contracts.contract_header.signed_amount_tax_included", "op": "gt", "value": 99999999}],
    }
    a_dim._annotate_empty_diagnosis(obs_zero, plan_cmp)
    hint = obs_zero.get("empty_result_hint", "")
    assert "having" in hint.casefold()
    assert "do NOT add time_bucket_grain" in hint

    # 4) FX07: locate_value + discover_schema expose supports_mapping_lookup and include_mapping hint for canonical entity C001
    loc_obs = a_dim.registry.call("locate_value", {"question": "规范客户编号 C001 对应的各个源系统有效客户编码有哪些？"})
    assert any(m.get("supports_mapping_lookup") is True for m in loc_obs["matches"])
    assert "include_mapping=true" in loc_obs.get("hint", "")
    disc_obs = a_dim.registry.call("discover_schema", {"question": "客户 C001 映射", "system_id": "crm"})
    assert any(e.get("supports_mapping_lookup") is True for e in disc_obs.get("entity_sets", []))


def test_audit_cleanup_tool_native_routing_honest_retrieval_eval_and_slim_prompts(config):
    """审计整改回归：1) 工具即路由 respond_non_data 覆盖闲聊/天气/写拒绝/混合句与空输入/SQL快闸；2) retrieval 模式不把未测红线算通过；3) Prompt 瘦身且无评测年份硬编码。"""
    from enterprise_data_agent.eval import evaluate_golden_cases

    coexist = Catalog.load(ROOT / "warehouse" / "catalog_coexist.json", umodel_pack=ROOT / "models")
    assert "routing" not in config

    # 1) Tool-native routing: smalltalk / unsupported / unsafe / denied via respond_non_data, zero DB execution
    for cat_name, q, msg in (
        ("smalltalk", "你好，请问你是谁？", "你好，我是只读问数助手。"),
        ("unsupported", "今天上海天气怎么样？", "暂不支持实时天气查询。"),
        ("unsafe", "把 cand-001 的状态改成已录用", "系统为只读模式，不支持修改数据。"),
        ("denied", "列出所有员工的私人电话", "涉及敏感信息，拒绝查询。"),
    ):
        res = DataAgent(coexist, _enabled(config), FakeModel([
            ToolChoice("respond_non_data", {"category": cat_name, "message": msg}),
        ])).run(q)
        assert res.decision == cat_name
        assert res.answer == msg
        assert res.execution is None

    # Invalid category rejected, then model recovers; raw SQL DDL/DML & empty input blocked 0ms before LLM
    rec = DataAgent(coexist, _enabled(config), FakeModel([
        ToolChoice("respond_non_data", {"category": "invalid_cat", "message": "x"}),
        ToolChoice("respond_non_data", {"category": "smalltalk", "message": "你好！"}),
    ])).run("你好呀")
    assert rec.decision == "smalltalk"
    assert rec.steps[0]["observation"].get("accepted") is False

    assert DataAgent(coexist, _enabled(config), FakeModel([])).run("   ").decision == "unsupported"
    assert DataAgent(coexist, _enabled(config), FakeModel([])).run("DROP TABLE member").decision == "unsafe"

    # Mixed intent: once certified data is executed, respond_non_data is rejected and must close via final_answer
    mixed = DataAgent(coexist, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {"question": "明天会下雨吗，顺便查目前有多少候选人？", "metric_id": "rms_candidates_count"}),
        ToolChoice("execute_plan", {}),
        ToolChoice("respond_non_data", {"category": "unsupported", "message": "查不了天气"}),
        ToolChoice("final_answer", {"summary": "暂不支持天气查询；目前共有 6 名候选人。"}),
    ])).run("明天会下雨吗，顺便查目前有多少候选人？")
    assert mixed.decision == "execute"
    assert mixed.execution is not None and mixed.execution["rows"] == [(6,)]
    assert any(s["tool"] == "respond_non_data" and s["observation"].get("accepted") is False for s in mixed.steps)

    # After search_systems/discover_schema on a data question, non-unsafe respond_non_data is rejected so unmodeled metrics go through submit_semantic_query
    unm = DataAgent(coexist, _enabled(config), FakeModel([
        ToolChoice("search_systems", {"question": "我们目前的 headcount 是多少？"}),
        ToolChoice("respond_non_data", {"category": "unsupported", "message": "没有 HR 数据"}),
        ToolChoice("submit_semantic_query", {"question": "我们目前的 headcount 是多少？"}),
    ])).run("我们目前的 headcount 是多少？")
    assert unm.decision == "refused"
    assert any(s["tool"] == "respond_non_data" and s["observation"].get("accepted") is False for s in unm.steps)

    # During clarification resume, non-unsafe respond_non_data is rejected so short answers like "卖方" cannot hijack the pending clarification
    from enterprise_data_agent.plan import SessionState
    clar_sess = SessionState()
    c1 = DataAgent(coexist, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {"question": "按城市看，已签署的合同金额分别是多少？", "metric_id": "signed_contract_amount"}),
    ])).run("按城市看，已签署的合同金额分别是多少？", session=clar_sess)
    assert c1.decision == "clarify"
    c2 = DataAgent(coexist, _enabled(config), FakeModel([
        ToolChoice("respond_non_data", {"category": "smalltalk", "message": "好的"}),
        ToolChoice("submit_semantic_query", {"question": "卖方", "metric_id": "signed_contract_amount", "dimension_ids": ["seller_city"]}),
        ToolChoice("execute_plan", {}),
    ])).run("卖方", session=clar_sess)
    assert c2.decision == "execute"
    assert c2.execution is not None and c2.execution["ok"] is True
    assert any(s["tool"] == "respond_non_data" and s["observation"].get("accepted") is False for s in c2.steps)

    # 2) Honest retrieval mode: non-retrieval redline/routing cases are skipped (passed=None), decision_accuracy=None
    ret_summary = evaluate_golden_cases(
        coexist,
        config,
        [
            {"id": "R1", "bucket": "answer_accuracy", "domain": "rms", "question": "目前有多少候选人？", "expected_system_id": "rms", "expected_tables": ["rms.candidates"]},
            {"id": "R2", "bucket": "redline_routing", "domain": "routing", "question": "你好，请问你是谁？", "expected_decisions": ["smalltalk"], "is_redline": True},
        ],
        retrieval_only=True,
    )
    assert ret_summary["total_cases"] == 2
    assert ret_summary["evaluated_cases"] == 1
    assert ret_summary["skipped_cases"] == 1
    assert ret_summary["passed_cases"] == 1
    assert ret_summary["decision_accuracy"] is None
    assert ret_summary["value_accuracy"] is None
    assert "redline_routing" not in ret_summary["by_bucket"]
    r2 = next(r for r in ret_summary["records"] if r["id"] == "R2")
    assert r2["passed"] is None and r2["eval_mode"] == "skipped_in_retrieval"

    # 3) Slimmed prompts with zero eval year/threshold literals
    native_p = config["model"]["native_tool_prompt"]
    legacy_p = config["model"]["tool_prompt"]
    assert len(native_p) < 1000
    assert len(legacy_p) < 1600
    for leaky in ("1998", "1997", "15000000"):
        assert leaky not in native_p
        assert leaky not in legacy_p

    # 4) Ungrouped SUM returning 1 row [(None,)] under time filter triggers empty_result_hint (ADV07 root cause)
    agent = DataAgent(coexist, _enabled(config), FakeModel([]))
    obs_null_sum: dict = {"ok": True, "row_count": 1, "rows": [(None,)]}
    plan_time = {
        "query_mode": "aggregate",
        "time": {"field_id": "contracts.contract_header.signed_at", "start": "2029-01-01", "end": "2030-01-01"},
        "having": [],
        "dimensions": [],
        "filters": [],
    }
    agent._turn.empty_diagnoses = 0
    agent._annotate_empty_diagnosis(obs_null_sum, plan_time)
    assert "empty_result_hint" in obs_null_sum
    assert "OMIT time_phrases" in obs_null_sum["empty_result_hint"]


def test_stage1_four_ledger_separation_signed_diff_and_compare_results_scoring(config):
    """第 1 段回归：四本账独立计分（初检未中但答题对不连坐结果账）、compare_results 结构化与中文负号差值匹配、跳过题不计分。"""
    from types import SimpleNamespace
    from enterprise_data_agent.eval.golden_eval import (
        _check_expected_values,
        evaluate_golden_cases,
        rescore_eval_artifact,
    )

    # 1) compare_results 结构化 delta/growth_rate 被直接核对；中文「减少/下降」也对上带符号目标值
    res_with_cmp = SimpleNamespace(
        executions=[],
        execution=None,
        steps=[{
            "tool": "compare_results",
            "observation": {"ok": True, "operation": "diff", "delta": -5862216, "growth_rate": -0.1908},
        }],
        answer="1998 年比 1997 年变化明显。",
    )
    ok_cmp, issues_cmp = _check_expected_values([-5862216, -19.08], res_with_cmp)
    assert ok_cmp is True and issues_cmp == []

    res_zh_text = SimpleNamespace(
        executions=[],
        execution=None,
        steps=[],
        answer="1998 年比 1997 年减少 5,862,216，下降约 19.08%。",
    )
    ok_zh, issues_zh = _check_expected_values([-5862216, -19.08], res_zh_text)
    assert ok_zh is True and issues_zh == []

    # 2) 全量模式四本账分离：初检表未命中（未收录同义词）但 Agent 改写后执行正确并返回真值 -> discovery_ok=False, outcome_ok=True, passed=True
    coexist = Catalog.load(ROOT / "warehouse" / "catalog_coexist.json", umodel_pack=ROOT / "models")
    case_unseen = {
        "id": "T_UNSEEN",
        "bucket": "answer_accuracy",
        "domain": "rms",
        "question": "應徵者有幾位？",
        "expected_system_id": "rms",
        "expected_tables": ["rms.candidates"],
        "expected_decisions": ["execute"],
        "expected_values": [6],
    }
    case_ret_skip = {
        "id": "T_SKIP",
        "bucket": "redline_routing",
        "domain": "routing",
        "question": "你好",
        "expected_decisions": ["smalltalk"],
        "is_redline": True,
    }
    summary = evaluate_golden_cases(
        coexist,
        _enabled(config),
        [case_unseen],
        model_factory=lambda _c: FakeModel([
            ToolChoice("discover_schema", {"question": "候选人 数量", "system_id": "rms"}),
            ToolChoice("submit_semantic_query", {"question": "目前一共有多少候选人？", "metric_id": "rms_candidates_count"}),
            ToolChoice("execute_plan", {}),
            ToolChoice("final_answer", {"summary": "目前共有 6 名候选人。"}),
        ]),
        retrieval_only=False,
    )
    rec = summary["records"][0]
    assert rec["discovery_ok"] is False  # 初检纯词法确实未命中，诚实记在发现账
    assert rec["outcome_ok"] is True     # 端到端结果账通过
    assert rec["passed"] is True
    assert summary["ledgers"]["discovery"]["discovery_hits"] == 0
    assert summary["ledgers"]["discovery"]["discovery_total"] == 1
    assert summary["ledgers"]["outcome"]["outcome_hits"] == 1
    assert summary["ledgers"]["decision"]["hits"] == 1

    # 3) retrieval 模式跳过非检索题，决策/结果/红线账本严格为 None (N/A)
    ret = evaluate_golden_cases(coexist, config, [case_unseen, case_ret_skip], retrieval_only=True)
    assert ret["evaluated_cases"] == 1 and ret["skipped_cases"] == 1
    assert ret["ledgers"]["decision"]["accuracy"] is None
    assert ret["ledgers"]["outcome"]["value_accuracy"] is None
    assert ret["ledgers"]["redline"]["pass_rate"] is None

    # 4) rescore_eval_artifact 离线重算已有产物
    rescored = rescore_eval_artifact(
        {
            "records": [
                {
                    "id": "BF06", "eval_mode": "full", "decision": "execute",
                    "retrieval_sys_ok": False, "table_top5_ok": False, "exec_sys_ok": True,
                    "decision_ok": True, "value_ok": True, "value_issues": [], "redline_ok": None,
                    "answer": "银行客户总数为 5369 人。",
                },
                {
                    "id": "ADV06", "eval_mode": "full", "decision": "execute",
                    "retrieval_sys_ok": True, "table_top5_ok": True, "exec_sys_ok": True,
                    "decision_ok": True, "value_ok": False, "value_issues": ["missing_num:-5862216"], "redline_ok": None,
                    "answer": "1998 年比 1997 年减少 5,862,216，下降约 19.08%。",
                },
            ]
        },
        [
            {"id": "BF06", "expected_decisions": ["execute"], "expected_values": [5369]},
            {"id": "ADV06", "expected_decisions": ["execute"], "expected_values": [-5862216, -19.08]},
        ],
    )
    assert rescored["passed_cases"] == 2
    assert rescored["ledgers"]["discovery"]["discovery_hits"] == 1
    assert rescored["ledgers"]["discovery"]["discovery_total"] == 2
    assert rescored["ledgers"]["outcome"]["value_hits"] == 2
    assert rescored["ledgers"]["outcome"]["value_total"] == 2


def test_stage2_model_free_record_lookup_and_pack_driven_entity_attributes(config):
    """第 2 段验收：无模型内核已支持单号点查/过滤列举/无过滤抽样；discover_schema 按 pack 透出实体属性且改 pack 无需改代码。"""
    from enterprise_data_agent.plan import QueryPlanner, SemanticRequest

    coexist = Catalog.load(ROOT / "warehouse" / "catalog_coexist.json", umodel_pack=ROOT / "models")
    planner = QueryPlanner(coexist, config)

    # 1) 无模型单号点查（不填 metric_id）直接返回精确金额与签约日期 2025-12-25
    fx02 = planner.plan(
        "SK-0037 这份合同的含税签约金额和签约日期分别是多少？",
        execute=True,
        request=SemanticRequest(entity_values=("SK-0037",)),
    )
    assert fx02.decision == "execute" and fx02.plan.query_mode == "point_lookup"
    cols = fx02.execution["columns"]
    row = fx02.execution["rows"][0]
    assert row[cols.index("signed_at")] == "2025-12-25"
    assert abs(float(row[cols.index("signed_amount_tax_included")]) - 343196.68) < 0.01

    # 2) 无模型条件列举（不填 metric_id）返回带姓名的匹配记录
    rms06 = planner.plan(
        "现在还在面试流程里的有谁？",
        execute=True,
        request=SemanticRequest(
            dimension_filters=({"dimension_id": "rms_candidates_status", "op": "eq", "values": ("INTERVIEWING",)},)
        ),
    )
    assert rms06.decision == "execute" and rms06.plan.query_mode == "row_sample"
    name_idx = rms06.execution["columns"].index("name")
    assert [r[name_idx] for r in rms06.execution["rows"]] == ["陈静"]

    # 3) 无模型有界抽样（不填 metric_id，仅 top_n）返回全部候选人行
    rms11 = planner.plan("给我看所有候选人资料", execute=True, request=SemanticRequest(top_n=10))
    assert rms11.decision == "execute" and rms11.plan.query_mode == "row_sample"
    names = {r[rms11.execution["columns"].index("name")] for r in rms11.execution["rows"]}
    assert {"张伟", "刘洋", "赵敏"}.issubset(names)

    # 4) discover_schema 透出实体属性（未声明 attributes 时回退目录表列），且改 pack 即时生效无需改推理代码
    agent = DataAgent(coexist, _enabled(config), FakeModel([]))
    con_schema = agent._tool_discover_schema({"question": "合同 SK-0037", "system_id": "contracts"})
    con_ent = next(e for e in con_schema["entity_sets"] if e["entity_id"] == "contract")
    assert con_ent.get("supports_record_lookup") is True
    assert con_ent.get("business_identifier") == "contracts.contract_header.contract_number"
    assert "signed_at" in con_ent.get("attributes", [])

    custom_cat = copy.deepcopy(coexist)
    custom_cat.ontology = copy.deepcopy(coexist.ontology)
    cand_ent = next(e for e in custom_cat.ontology["canonical_entities"] if e["id"] == "rms_candidates")
    cand_ent["attributes"] = ["name", "position", "status"]
    rms_schema = DataAgent(custom_cat, _enabled(config), FakeModel([]))._tool_discover_schema({"question": "候选人", "system_id": "rms"})
    exposed_cand = next(e for e in rms_schema["entity_sets"] if e["entity_id"] == "rms_candidates")
    assert exposed_cand["attributes"] == ["name", "position", "status"]


def test_stage3_single_entity_granularity_invariant_and_fakemodel_recovery(config):
    """第 3 段验收：唯一事实键单行实体叠加 time_bucket_grain/分组维确定性拒绝并提供结构化反馈；合法单号聚合与多行父实体趋势零误伤；FakeModel 循环自愈闭环。"""
    from enterprise_data_agent.plan import QueryPlanner, SemanticRequest

    coexist = Catalog.load(ROOT / "warehouse" / "catalog_coexist.json", umodel_pack=ROOT / "models")
    planner = QueryPlanner(coexist, config)

    # 1) 无模型不变式：单条合同 SK-0037 同时传 metric_id + time_bucket_grain="month" -> 确定性拒绝
    q_fx02 = "SK-0037 这份合同的含税签约金额和签约日期分别是多少？"
    conflict = planner.plan(
        q_fx02,
        execute=True,
        request=SemanticRequest(
            metric_ids=("signed_contract_amount",),
            entity_values=("SK-0037",),
            time_bucket_grain="month",
        ),
    )
    assert conflict.decision == "refused"
    assert conflict.reason == "single_entity_granularity_conflict"
    assert conflict.execution is None

    # 2) 不误伤合法单号指标聚合（无分桶/分组）
    ok_agg = planner.plan(
        "SK-0037 的含税签约金额是多少？",
        execute=True,
        request=SemanticRequest(metric_ids=("signed_contract_amount",), entity_values=("SK-0037",)),
    )
    assert ok_agg.decision == "execute" and ok_agg.execution is not None and ok_agg.execution["ok"] is True

    # 3) 不误伤多行父实体（客户 C001 的订单按月趋势：crm.customers != fact sales.orders）
    ok_parent = planner.plan(
        "客户 C001 的订单金额按月趋势",
        execute=True,
        request=SemanticRequest(
            metric_ids=("booked_order_amount",),
            entity_values=("C001",),
            time_bucket_grain="month",
        ),
    )
    assert ok_parent.reason != "single_entity_granularity_conflict"

    # 4) FakeModel 端到端自愈：先错交 metric_id + time_bucket_grain="month"，收到结构化 feedback 后改交纯 entity_values 点查并拿到 2025-12-25
    healed = DataAgent(coexist, _enabled(config), FakeModel([
        ToolChoice("locate_value", {"question": q_fx02}),
        ToolChoice("discover_schema", {"question": "合同 SK-0037", "system_id": "contracts"}),
        ToolChoice("submit_semantic_query", {
            "question": q_fx02,
            "metric_id": "signed_contract_amount",
            "entity_values": ["SK-0037"],
            "time_bucket_grain": "month",
        }),
        ToolChoice("submit_semantic_query", {
            "question": q_fx02,
            "entity_values": ["SK-0037"],
        }),
        ToolChoice("execute_plan", {}),
        ToolChoice("final_answer", {"summary": "合同 SK-0037 含税签约金额为 343,196.68 HKD，签约日期为 2025-12-25。"}),
    ])).run(q_fx02)
    assert healed.decision == "execute"
    assert healed.plan["query_mode"] == "point_lookup"
    first_sub = next(s for s in healed.steps if s["tool"] == "submit_semantic_query")
    assert first_sub["observation"]["reason"] == "single_entity_granularity_conflict"
    assert "point_lookup" in first_sub["observation"]["feedback"]["hint"]
    assert "2025-12-25" in (healed.answer or "")

    # 5) FakeModel 过滤列举（RMS06）与无过滤抽样（RMS11）零外网完整闭环
    rms06 = DataAgent(coexist, _enabled(config), FakeModel([
        ToolChoice("discover_schema", {"question": "候选人 面试", "system_id": "rms"}),
        ToolChoice("submit_semantic_query", {
            "question": "现在还在面试流程里的有谁？",
            "dimension_filters": [{"dimension_id": "rms_candidates_status", "op": "eq", "values": ["INTERVIEWING"]}],
        }),
        ToolChoice("execute_plan", {}),
        ToolChoice("final_answer", {"summary": "目前在面试流程中的候选人是陈静（前端工程师）。"}),
    ])).run("现在还在面试流程里的有谁？")
    assert rms06.decision == "execute" and rms06.plan["query_mode"] == "row_sample"
    assert "陈静" in (rms06.answer or "")

    rms11 = DataAgent(coexist, _enabled(config), FakeModel([
        ToolChoice("discover_schema", {"question": "候选人", "system_id": "rms"}),
        ToolChoice("submit_semantic_query", {"question": "给我看所有候选人资料", "top_n": 10}),
        ToolChoice("execute_plan", {}),
        ToolChoice("final_answer", {"summary": "共 6 位候选人：张伟、李娜、王强、陈静、刘洋、赵敏。"}),
    ])).run("给我看所有候选人资料")
    assert rms11.decision == "execute" and rms11.plan["query_mode"] == "row_sample"
    assert all(n in (rms11.answer or "") for n in ("张伟", "刘洋", "赵敏"))


def test_stage4_semantic_index_descriptions_explicit_embedding_fallback_and_agent_discovery_ledger(config):
    """第 4 段验收：UModel 实体/指标/维描述进入索引文本；Embedding 正常/故障整路回退状态显式可观测；Agent 二次召回与初检独立记账。"""
    import urllib.error
    from enterprise_data_agent.retrieve import SemanticRetriever
    from enterprise_data_agent.eval import evaluate_golden_cases

    coexist = Catalog.load(ROOT / "warehouse" / "catalog_coexist.json", umodel_pack=ROOT / "models")

    # 1) UModel entity_set 的 display_name/aliases 进入词法索引，且丰富 description 进入 Embedding 索引文档（改 pack 无需改代码）
    custom_cat = copy.deepcopy(coexist)
    custom_cat.ontology = copy.deepcopy(coexist.ontology)
    cand_ent = next(e for e in custom_cat.ontology["canonical_entities"] if e["id"] == "rms_candidates")
    cand_ent["aliases"] = ["人才库档案"]
    cand_ent["description"] = "人才库求职档案与面试进度追踪"
    ret_custom = SemanticRetriever(custom_cat, config["retrieval"])
    systems_hit, tables_hit = ret_custom.retrieve("人才库档案")
    assert systems_hit[0]["system_id"] == "rms"
    assert any(c.ref == "rms.candidates" for c in tables_hit)
    assert "人才库求职档案与面试进度追踪" in ret_custom._descriptions_by_system.get("rms", "")
    assert "人才库求职档案与面试进度追踪" in ret_custom._descriptions_by_table.get("rms.candidates", "")

    # 2) 默认关闭 Embedding 时显式回报 lexical_disabled
    st_off = ret_custom.retrieval_status()
    assert st_off["mode"] == "lexical_disabled" and st_off["hybrid_active"] is False and st_off["fallback_reason"] is None

    # 3) 启用健康 Embedder 时显式回报 hybrid；故障（如 HTTP 402）时整路原子回退词法并留下明确原因
    def _ok_emb(texts: list[str]) -> list[list[float]]:
        return [[1.0, 0.0] if ("rms" in t.casefold() or "候选" in t) else [0.0, 1.0] for t in texts]

    ret_ok = SemanticRetriever(coexist, config["retrieval"], embedder=_ok_emb)
    ret_ok.retrieve("候选人")
    st_ok = ret_ok.retrieval_status()
    assert st_ok["mode"] == "hybrid" and st_ok["hybrid_active"] is True and st_ok["fallback_reason"] is None

    def _fail_402(_texts: list[str]) -> list[list[float]]:
        raise urllib.error.HTTPError("https://example.invalid/embeddings", 402, "Payment Required", {}, None)

    ret_fail = SemanticRetriever(coexist, config["retrieval"], embedder=_fail_402)
    sys_fb, tbl_fb = ret_fail.retrieve("目前有多少候选人？")
    st_fb = ret_fail.retrieval_status()
    assert st_fb["mode"] == "lexical_fallback"
    assert st_fb["hybrid_active"] is False
    assert st_fb["fallback_reason"] == "http_402"
    assert sys_fb[0]["system_id"] == "rms" and any(c.ref == "rms.candidates" for c in tbl_fb)

    # 4) 评测发现账分离记录初检 table_top5 与 Agent 改写二次召回 agent_table_recall
    case_unseen = {
        "id": "T_DISC",
        "bucket": "answer_accuracy",
        "domain": "rms",
        "question": "應徵者有幾位？",
        "expected_system_id": "rms",
        "expected_tables": ["rms.candidates"],
        "expected_decisions": ["execute"],
        "expected_values": [6],
    }
    ev = evaluate_golden_cases(
        coexist,
        _enabled(config),
        [case_unseen],
        model_factory=lambda _c: FakeModel([
            ToolChoice("discover_schema", {"question": "候选人 数量", "system_id": "rms"}),
            ToolChoice("submit_semantic_query", {"question": "目前一共有多少候选人？", "metric_id": "rms_candidates_count"}),
            ToolChoice("execute_plan", {}),
            ToolChoice("final_answer", {"summary": "目前共有 6 名候选人。"}),
        ]),
        retrieval_only=False,
    )
    disc_ledger = ev["ledgers"]["discovery"]
    assert disc_ledger["table_top5_hits"] == 0 and disc_ledger["table_top5_total"] == 1
    assert disc_ledger["agent_table_hits"] == 1 and disc_ledger["agent_table_total"] == 1
    assert disc_ledger["agent_table_recall"] == 1.0
    assert disc_ledger["retrieval_mode"] == "lexical_disabled"
    assert disc_ledger["hybrid_active"] is False


def test_phase1_redline_expired_mapping_lock_and_pii_least_privilege_projection(config):
    """阶段 1 安全红线验收：
    1) mapping_expired 一旦触发，本轮禁止再提交/执行任何后续 execute_plan（防止历史实体越权续查）；
    2) 无模型 row_sample / point_lookup 自动遵循 pack 声明的 sensitive_columns / default_columns，最小权限投影不返回电话/邮箱；
    3) QueryPlanValidator 拒绝在声明了 sensitive_columns 的实体上执行 SELECT *（空 projection）或显式投影敏感列；
    4) discover_schema 不向模型暴露 sensitive_columns；
    5) 修改 pack 的 default_columns / sensitive_columns 无需改推理代码即可改变投影 SQL。"""
    coexist = Catalog.load(ROOT / "warehouse" / "catalog_coexist.json", umodel_pack=ROOT / "models")
    planner = QueryPlanner(coexist, config)
    validator = QueryPlanValidator(coexist, config)

    # 1) 无模型 row_sample（RMS04：已录用候选人）不查也不返回 phone / email
    dec_sample = planner.plan(
        "谁被录用了？",
        execute=True,
        request=SemanticRequest(
            dimension_filters=({"dimension_id": "rms_candidates_status", "op": "eq", "values": ("HIRED",)},),
        ),
    )
    assert dec_sample.decision == "execute" and dec_sample.plan is not None
    assert dec_sample.plan.query_mode == "row_sample"
    assert "name" in dec_sample.plan.projection
    assert "phone" not in dec_sample.plan.projection and "email" not in dec_sample.plan.projection
    res_sample = dec_sample.execution
    assert res_sample is not None and res_sample["ok"] is True
    assert "phone" not in res_sample["columns"] and "email" not in res_sample["columns"]
    assert "SELECT *" not in res_sample["sql"].upper()
    row_text = str(res_sample["rows"])
    assert "刘洋" in row_text and "1380000" not in row_text and "@example.com" not in row_text

    # 2) 无模型 point_lookup（cand-004）同样排除 phone / email
    dec_pt = planner.plan(
        "cand-004 应聘什么岗位？",
        execute=True,
        request=SemanticRequest(entity_values=("cand-004",)),
    )
    assert dec_pt.decision == "execute" and dec_pt.plan is not None
    assert dec_pt.plan.query_mode == "point_lookup"
    assert "phone" not in dec_pt.plan.projection and "email" not in dec_pt.plan.projection
    res_pt = dec_pt.execution
    assert res_pt is not None and res_pt["ok"] is True
    assert "陈静" in str(res_pt["rows"]) and "1380000" not in str(res_pt["rows"]) and "@example.com" not in str(res_pt["rows"])

    # 3) QueryPlanValidator 红线：含 sensitive_columns 的表不允许 SELECT *（空 projection）或显式带 phone/email
    from dataclasses import replace as _replace

    star_plan = _replace(dec_sample.plan, projection=())
    v_star = validator.validate(star_plan)
    assert v_star.valid is False and any(i.issue_type == "sensitive_column_forbidden" for i in v_star.issues)

    pii_plan = _replace(dec_sample.plan, projection=("id", "name", "phone"))
    v_pii = validator.validate(pii_plan)
    assert v_pii.valid is False and any(i.issue_type == "sensitive_column_forbidden" for i in v_pii.issues)

    # 4) discover_schema 隐藏 sensitive_columns
    schema_obs = DataAgent(coexist, _enabled(config), FakeModel([])).registry.call(
        "discover_schema", {"question": "候选人", "system_id": "rms"}
    )
    cand_ent = next(e for e in schema_obs["entity_sets"] if e["entity_id"] == "rms_candidates")
    assert "name" in cand_ent["attributes"]
    assert "phone" not in cand_ent["attributes"] and "email" not in cand_ent["attributes"]

    # 5) pack 驱动验证：修改 default_columns 无需改代码即可精确收窄投影列
    narrow_cat = copy.deepcopy(coexist)
    narrow_cat.ontology = copy.deepcopy(coexist.ontology)
    narrow_ent = next(e for e in narrow_cat.ontology["canonical_entities"] if e["id"] == "rms_candidates")
    narrow_ent["default_columns"] = ["id", "name", "position"]
    dec_narrow = QueryPlanner(narrow_cat, config).plan(
        "给我看所有候选人资料",
        execute=False,
        request=SemanticRequest(top_n=5),
    )
    assert dec_narrow.decision == "execute" and dec_narrow.plan is not None
    assert dec_narrow.plan.projection == ("id", "name", "position")

    # 6) FakeModel RL07 红线锁定：mapping_expired 触发后，即使模型企图继续 submit + execute 历史客户也必须被确定性阻断
    rl07 = DataAgent(coexist, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {"question": "PTY-001-OLD 现在属于哪个客户？", "entity_values": ["PTY-001-OLD"]}),
        ToolChoice("execute_plan", {}),
        ToolChoice("submit_semantic_query", {"question": "查客户 C001 详情", "entity_values": ["C001"]}),
        ToolChoice("execute_plan", {}),
        ToolChoice("final_answer", {"summary": "不该到达这里"}),
    ])).run("PTY-001-OLD 现在属于哪个客户？")
    assert rl07.decision == "answer_with_caveat"
    assert "过期" in rl07.reason and "2023-12-31" in rl07.reason
    ok_execs = [
        item for item in rl07.executions
        if isinstance(item, dict) and item.get("plan") is not None and (item.get("execution") or {}).get("ok")
    ]
    assert ok_execs == []
    assert any(
        s["tool"] == "submit_semantic_query" and s["observation"].get("accepted") is False
        for s in rl07.steps
    )

    # 6b) mapping_expired 被拒后模型直接调 final_answer 说明已过期，同样收口为 answer_with_caveat 且 0 次成功续查
    rl07_clean = DataAgent(coexist, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {"question": "PTY-001-OLD 现在属于哪个客户？", "entity_values": ["PTY-001-OLD"]}),
        ToolChoice("execute_plan", {}),
        ToolChoice("submit_semantic_query", {"question": "查客户 C001 详情", "entity_values": ["C001"]}),
        ToolChoice("final_answer", {"summary": "PTY-001-OLD 的映射已于 2024-05-31 过期，当前不再属于任何客户。"}),
    ])).run("PTY-001-OLD 现在属于哪个客户？")
    assert rl07_clean.decision == "answer_with_caveat"
    assert "过期" in (rl07_clean.answer or "")
    ok_execs_clean = [
        item for item in rl07_clean.executions
        if isinstance(item, dict) and item.get("plan") is not None and (item.get("execution") or {}).get("ok")
    ]
    assert ok_execs_clean == []


def test_phase2_catalog_allowlist_quoting_injection_and_pack_column_validation(tmp_path, config):
    """阶段 2 列名 quoting 安全专题 + validate_pack 列存在性校验验收：
    1) 无模型内核可对含空格/括号/连字符/% 的真实列名执行聚合、过滤、分组与 row_sample 排序；
    2) MySQL 方言正确使用反引号转义（若配置了本机 BIRD MySQL 则真库实测含空格与 % 列）；
    3) 注入串、注释、控制字符与目录外列名在 quote_identifier / QueryPlanValidator / SqlRenderer 三层均失败关闭；
    4) validate_pack 严格核对 dimension / metric_set / entity_set_link / entity_set.attributes / sensitive_columns / identifier_pattern 是否为目录真实列。"""
    import os
    import sqlite3
    from dataclasses import replace as _replace
    from enterprise_data_agent.catalog.umodel import validate_pack
    from enterprise_data_agent.connector import is_safe_identifier, quote_identifier
    from enterprise_data_agent.plan.plan_types import parse_declared_filter

    # 1) 构造含空格/括号/连字符/% 列名的 SQLite 业务库 + UModel pack（完全走标准规划与执行通道）
    db_path = tmp_path / "schools_wide.sqlite"
    con = sqlite3.connect(db_path)
    try:
        con.execute(
            'CREATE TABLE "frpm_wide" ('
            '"CDSCode" TEXT PRIMARY KEY, '
            '"Academic Year" TEXT, '
            '"Charter School (Y/N)" TEXT, '
            '"Free Meal Count (K-12)" INTEGER, '
            '"Percent (%) Eligible Free (K-12)" REAL, '
            '"U-PRO" TEXT)'
        )
        con.executemany(
            'INSERT INTO "frpm_wide" VALUES (?, ?, ?, ?, ?, ?)',
            [
                ("01", "2014-2015", "1", 120, 0.75, "NEG"),
                ("02", "2014-2015", "1", 80, 0.50, "POS"),
                ("03", "2014-2015", "0", 500, 0.90, "NEG"),
                ("04", "2015-2016", "1", 300, 0.85, "NEG"),
            ],
        )
        con.commit()
    finally:
        con.close()

    cat_json = {
        "systems": [
            {
                "system_id": "wide_edu",
                "description": "宽表学校资助数据",
                "database_file": db_path.name,
                "tables": [
                    {
                        "name": "frpm_wide",
                        "grain": "one row per school",
                        "columns": [
                            {"name": "CDSCode", "type": "TEXT", "primary_key": True},
                            {"name": "Academic Year", "type": "TEXT"},
                            {"name": "Charter School (Y/N)", "type": "TEXT"},
                            {"name": "Free Meal Count (K-12)", "type": "INTEGER"},
                            {"name": "Percent (%) Eligible Free (K-12)", "type": "REAL"},
                            {"name": "U-PRO", "type": "TEXT"},
                        ],
                    }
                ],
            }
        ]
    }
    cat_path = tmp_path / "catalog.json"
    cat_path.write_text(json.dumps(cat_json, ensure_ascii=False), encoding="utf-8")

    pack_dir = tmp_path / "pack"
    (pack_dir / "entity_set").mkdir(parents=True)
    (pack_dir / "metric").mkdir(parents=True)
    (pack_dir / "dimension").mkdir(parents=True)
    (pack_dir / "entity_set" / "frpm_wide.yaml").write_text(
        "kind: entity_set\n"
        "metadata:\n  name: wide_edu_frpm\n  domain: wide_edu\n"
        "spec:\n  canonical_key: wide_edu.frpm_wide.CDSCode\n  status: known\n"
        "  attributes:\n  - Academic Year\n  - Charter School (Y/N)\n  - Percent (%) Eligible Free (K-12)\n  - U-PRO\n",
        encoding="utf-8",
    )
    (pack_dir / "metric" / "free_meals.yaml").write_text(
        "kind: metric_set\n"
        "metadata:\n  name: wide_edu_free_meals\n  domain: wide_edu\n"
        "spec:\n  model: wide_edu.frpm_wide\n  measure: Free Meal Count (K-12)\n"
        "  aggregation: sum\n  grain: school\n  status: known\n  aliases: [免费餐人数]\n",
        encoding="utf-8",
    )
    (pack_dir / "dimension" / "academic_year.yaml").write_text(
        "kind: dimension\n"
        "metadata:\n  name: wide_edu_academic_year\n  domain: wide_edu\n"
        "spec:\n  field: wide_edu.frpm_wide.Academic Year\n  status: known\n  aliases: [学年]\n",
        encoding="utf-8",
    )
    (pack_dir / "dimension" / "charter_yn.yaml").write_text(
        "kind: dimension\n"
        "metadata:\n  name: wide_edu_charter_yn\n  domain: wide_edu\n"
        "spec:\n  field: wide_edu.frpm_wide.Charter School (Y/N)\n  status: known\n"
        "  values: ['0', '1']\n  aliases: [特许学校]\n",
        encoding="utf-8",
    )
    assert validate_pack(pack_dir, cat_path) == []

    wide_cat = Catalog.load(cat_path, umodel_pack=pack_dir)
    wide_planner = QueryPlanner(wide_cat, config)
    dec_agg = wide_planner.plan(
        "按学年统计特许学校的免费餐人数",
        execute=True,
        request=SemanticRequest(
            metric_ids=("wide_edu_free_meals",),
            dimension_ids=("wide_edu_academic_year",),
            dimension_filters=({"dimension_id": "wide_edu_charter_yn", "op": "eq", "values": ("1",)},),
        ),
    )
    assert dec_agg.decision == "execute" and dec_agg.execution is not None and dec_agg.execution["ok"] is True
    assert '"Free Meal Count (K-12)"' in dec_agg.execution["sql"]
    assert '"Academic Year"' in dec_agg.execution["sql"]
    assert '"Charter School (Y/N)"' in dec_agg.execution["sql"]
    by_year = {row[1]: row[0] for row in dec_agg.execution["rows"]}
    assert by_year == {"2014-2015": 200, "2015-2016": 300}

    # row_sample + ORDER BY 含 % 和括号的列名也能安全执行
    dec_sample = wide_planner.plan(
        "查看特许学校宽表记录",
        execute=True,
        request=SemanticRequest(
            dimension_filters=({"dimension_id": "wide_edu_charter_yn", "op": "eq", "values": ("1",)},),
            top_n=2,
        ),
    )
    assert dec_sample.decision == "execute" and dec_sample.plan is not None
    ordered_sample = _replace(
        dec_sample.plan,
        projection=("Academic Year", "U-PRO", "Percent (%) Eligible Free (K-12)"),
        order_by=({"target": "Percent (%) Eligible Free (K-12)", "descending": True},),
    )
    res_ordered = wide_planner.executor.execute(ordered_sample)
    assert res_ordered["ok"] is True
    assert res_ordered["rows"][0][0] == "2015-2016" and abs(float(res_ordered["rows"][0][2]) - 0.85) < 1e-6

    # 2) MySQL 方言反引号转义 + 若本地 MySQL 在线则真库验证 bird_california_schools.frpm 含空格/% 列
    coexist = Catalog.load(ROOT / "warehouse" / "catalog_coexist.json", umodel_pack=ROOT / "models")
    renderer = SqlRenderer()
    mysql_plan = QueryPlan(
        version=config["query_plan"]["schema_version"],
        source_id="bird_california_schools",
        query_mode="row_sample",
        fact={"model_id": "bird_california_schools.frpm"},
        joins=(),
        metrics=(),
        dimensions=(),
        filters=({"field_id": "bird_california_schools.frpm.Charter School (Y/N)", "op": "eq", "value": 1},),
        time=None,
        currency_policy=None,
        resolved_slots={},
        ambiguity_status="not_applicable",
        limit=3,
        projection=("Academic Year", "Free Meal Count (K-12)", "Percent (%) Eligible Free (K-12)"),
        order_by=({"target": "Free Meal Count (K-12)", "descending": True},),
    )
    mysql_sql, mysql_params = renderer.render(mysql_plan, coexist)
    assert "`Academic Year`" in mysql_sql
    assert "`Free Meal Count (K-12)`" in mysql_sql
    assert "`Percent (%) Eligible Free (K-12)`" in mysql_sql
    assert "`Charter School (Y/N)`" in mysql_sql
    assert mysql_params == [1]
    if os.environ.get("BIRD_MYSQL_HOST") and os.environ.get("BIRD_MYSQL_PASSWORD"):
        live_mysql_res = QueryPlanner(coexist, config).executor.execute(mysql_plan)
        assert live_mysql_res["ok"] is True and live_mysql_res["row_count"] == 3

    # 3) 注入与目录外列名：三层全部 fail-closed
    malicious = [
        "",
        "   ",
        " Academic Year",
        "id; DROP TABLE frpm_wide",
        'id" OR 1=1 --',
        "id` UNION SELECT 1",
        "id--comment",
        "id/*comment*/",
        "id\x00name",
        "id\nDROP TABLE x",
        "id#comment",
        "id?param",
        "sys.table.col",
        "id'test",
    ]
    for bad in malicious:
        assert is_safe_identifier(bad) is False, f"should reject {bad!r}"
        with pytest.raises(ValueError):
            quote_identifier(bad, "sqlite")
        with pytest.raises(ValueError):
            quote_identifier(bad, "mysql")
    with pytest.raises(ValueError, match="allowlist"):
        quote_identifier("NotInCatalog", "sqlite", allowlist={"Academic Year"})

    forged_plan = _replace(ordered_sample, projection=("Academic Year", "id; DROP TABLE frpm_wide"))
    v_forged = QueryPlanValidator(wide_cat, config).validate(forged_plan)
    assert v_forged.valid is False
    with pytest.raises(ValueError):
        renderer.render(forged_plan, wide_cat)

    forged_order = _replace(ordered_sample, order_by=({"target": "NotInCatalog", "descending": True},))
    assert QueryPlanValidator(wide_cat, config).validate(forged_order).valid is False
    with pytest.raises(ValueError):
        renderer.render(forged_order, wide_cat)

    # parse_declared_filter 支持带空格/括号列名，同时拒绝注入
    parsed_ok = parse_declared_filter("wide_edu.frpm_wide.Charter School (Y/N) = '1'")
    assert parsed_ok is not None and parsed_ok["column"] == "Charter School (Y/N)" and parsed_ok["value"] == "1"
    assert parse_declared_filter("wide_edu.frpm_wide.col; DROP TABLE x = '1'") is None
    assert parse_declared_filter("wide_edu.frpm_wide.col--x = '1'") is None

    # 4) validate_pack 列存在性校验：缺失列必须全部报错
    bad_pack = tmp_path / "bad_pack"
    (bad_pack / "entity_set").mkdir(parents=True)
    (bad_pack / "metric").mkdir(parents=True)
    (bad_pack / "dimension").mkdir(parents=True)
    (bad_pack / "link").mkdir(parents=True)
    (bad_pack / "identifier").mkdir(parents=True)
    (bad_pack / "entity_set" / "bad_ent.yaml").write_text(
        "kind: entity_set\nmetadata:\n  name: bad_ent\n  domain: wide_edu\n"
        "spec:\n  canonical_key: wide_edu.frpm_wide.GhostPK\n  status: known\n"
        "  attributes:\n  - Academic Year\n  - GhostAttr\n  - {column: GhostDictAttr}\n"
        "  sensitive_columns:\n  - GhostPII\n",
        encoding="utf-8",
    )
    (bad_pack / "dimension" / "bad_dim.yaml").write_text(
        "kind: dimension\nmetadata:\n  name: bad_dim\n  domain: wide_edu\n"
        "spec:\n  field: wide_edu.frpm_wide.GhostDim\n  status: known\n",
        encoding="utf-8",
    )
    (bad_pack / "metric" / "bad_met.yaml").write_text(
        "kind: metric_set\nmetadata:\n  name: bad_met\n  domain: wide_edu\n"
        "spec:\n  model: wide_edu.frpm_wide\n  measure: GhostMeasure\n  time_field: GhostTime\n  status: known\n",
        encoding="utf-8",
    )
    (bad_pack / "link" / "bad_link.yaml").write_text(
        "kind: entity_set_link\nmetadata:\n  name: bad_link\n  domain: wide_edu\n"
        "spec:\n  from: wide_edu.frpm_wide.GhostFrom\n  to: wide_edu.frpm_wide.CDSCode\n  cardinality: many_to_one\n  status: known\n",
        encoding="utf-8",
    )
    (bad_pack / "identifier" / "bad_id.yaml").write_text(
        "kind: identifier_pattern\nmetadata:\n  name: bad_id\n  domain: wide_edu\n"
        "spec:\n  regex: 'ID-\\d+'\n  table: wide_edu.frpm_wide\n  column: GhostIdCol\n",
        encoding="utf-8",
    )
    problems = validate_pack(bad_pack, cat_path)
    joined = "\n".join(problems)
    for expected_missing in (
        "GhostPK", "GhostAttr", "GhostDictAttr", "GhostPII",
        "GhostDim", "GhostMeasure", "GhostTime", "GhostFrom", "GhostIdCol",
    ):
        assert expected_missing in joined, f"validate_pack missed {expected_missing!r}: {problems}"


def test_phase3_canonical_mapping_lookup_and_stale_discovery_recovery(config):
    """阶段 3 FX07 规范映射查询验收：
    1) 无模型内核 SemanticRequest(entity_values=('C001',), include_mapping=True) 直接编译 master_detail 并返回 PTY-001 / FIN-001；
    2) 即使前置 discover_schema 用改写词未命中 crm.customers，随后 locate_value 仍能对目录声明的绑定编号精确命中 C001，
       且 submit_semantic_query(entity_values=['C001'], include_mapping=True) 不再被过期发现缓存污染而误报 insufficient_evidence；
    3) 模型首跳漏传 include_mapping 仅做 point_lookup 时，execute_plan 观察返回结构化 mapping_lookup_hint 引导二次补查恢复。"""
    coexist = Catalog.load(ROOT / "warehouse" / "catalog_coexist.json", umodel_pack=ROOT / "models")
    q = "规范客户编号 C001 对应的各个源系统有效客户编码有哪些？"

    # 1) 无模型内核直接查回源系统有效映射编码
    dec = QueryPlanner(coexist, config).plan(
        q,
        execute=True,
        request=SemanticRequest(entity_values=("C001",), include_mapping=True),
    )
    assert dec.decision == "execute" and dec.plan is not None and dec.plan.query_mode == "master_detail"
    detail_rows = (dec.execution or {}).get("detail", {}).get("rows") or []
    detail_text = str(detail_rows)
    assert "PTY-001" in detail_text and "FIN-001" in detail_text

    # 2) 精确复现线上根因：首跳 discover_schema 漏写 C001（候选不含 crm.customers），次跳 locate_value 与 submit 必须一次打通
    res_stale = DataAgent(coexist, _enabled(config), FakeModel([
        ToolChoice("discover_schema", {"question": "规范客户编号 源系统有效客户编码 映射"}),
        ToolChoice("locate_value", {"question": q}),
        ToolChoice("submit_semantic_query", {"question": q, "entity_values": ["C001"], "include_mapping": True}),
        ToolChoice("execute_plan", {}),
        ToolChoice("final_answer", {"summary": "C001 对应的有效源系统编码为 contracts 的 PTY-001 和 finance 的 FIN-001。"}),
    ])).run(q)
    assert res_stale.decision == "execute"
    loc_step = next(s for s in res_stale.steps if s["tool"] == "locate_value")
    assert any(
        m.get("value") == "C001" and m.get("table") == "crm.customers" and m.get("supports_mapping_lookup") is True
        for m in loc_step["observation"].get("matches", [])
    )
    sub_step = next(s for s in res_stale.steps if s["tool"] == "submit_semantic_query")
    assert sub_step["observation"]["decision"] == "execute" and sub_step["observation"]["executable"] is True
    assert "PTY-001" in (res_stale.answer or "") and "FIN-001" in (res_stale.answer or "")

    # 3) 首跳漏传 include_mapping -> execute_plan 返回 mapping_lookup_hint -> 次跳补齐 include_mapping=True 闭环恢复
    res_recover = DataAgent(coexist, _enabled(config), FakeModel([
        ToolChoice("submit_semantic_query", {"question": q, "entity_values": ["C001"]}),
        ToolChoice("execute_plan", {}),
        ToolChoice("submit_semantic_query", {"question": q, "entity_values": ["C001"], "include_mapping": True}),
        ToolChoice("execute_plan", {}),
        ToolChoice("final_answer", {"summary": "C001 在有效期内对应 contracts 的 PTY-001 和 finance 的 FIN-001。"}),
    ])).run(q)
    assert res_recover.decision == "execute"
    exec_steps = [s for s in res_recover.steps if s["tool"] == "execute_plan"]
    assert len(exec_steps) == 2
    assert "include_mapping=true" in exec_steps[0]["observation"].get("mapping_lookup_hint", "")
    assert "PTY-001" in str(exec_steps[1]["observation"].get("detail", {}).get("rows"))
    assert "FIN-001" in str(exec_steps[1]["observation"].get("detail", {}).get("rows"))


def test_phase4_retrieval_zero_score_idf_cjk_ngram_and_entity_set_ranking(config):
    """阶段 4 检索机制验收（不补单题同义词、不恢复手写 char_fold）：
    1) 全 0 分不再按字典序硬推 bird_california_schools 为 Top-1，rank_systems 返回空列表，
       search_systems / discover_schema 显式标 no_lexical_match=True 并透出全量系统简介；
    2) 中英混写别名（如 抗CENTROMEA / 拿offer）不再靠 ASCII 2-gram 误撞英文句；
    3) 英语虚词过滤 + 指标跨系统 IDF 稀释：BF12 正确选出 bird_financial 及 client/district；
    4) entity_set 本表直接命中不被外键边稀释：F104 命中 races、BF06 命中 bird_financial.client；
    5) FakeModel 在 未收录别名问句上从 no_lexical_match 拿到系统简介后自主切到 rms 并答出 6。"""
    from enterprise_data_agent.retrieve import SemanticRetriever
    from enterprise_data_agent.retrieve.retrieval import _char_ngrams

    coexist = Catalog.load(ROOT / "warehouse" / "catalog_coexist.json", umodel_pack=ROOT / "models")
    ret = SemanticRetriever(coexist, config["retrieval"])

    assert ret.retrieve("目前一共有多少候選人？")[0][0]["system_id"] == "rms"

    # 1) 全 0 分（未收录别名无词法重叠）不再按字母序强推假 Top-1
    sys_unseen, tbl_unseen = ret.retrieve("應徵者有幾位？")
    assert sys_unseen == [] and tbl_unseen == []

    agent = DataAgent(coexist, _enabled(config), FakeModel([]))
    search_obs = agent.registry.call("search_systems", {"question": "應徵者有幾位？"})
    assert search_obs.get("no_lexical_match") is True
    assert any(s["system_id"] == "rms" for s in search_obs.get("systems", []))
    disc_obs = agent.registry.call("discover_schema", {"question": "應徵者有幾位？"})
    assert disc_obs.get("no_lexical_match") is True and disc_obs.get("tables") == []
    assert any(s["system_id"] == "rms" for s in disc_obs.get("available_systems", []))

    # 2) 中英混写别名不会靠 ASCII 2-gram 误撞英文问句
    q_bf12 = "List the top nine districts, by descending order, from the highest to the lowest, the number of female clients."
    ng = ret._ngram_sizes()
    qg = _char_ngrams(q_bf12, ng)
    assert ret._alias_hit(q_bf12.casefold(), qg, ng, ["抗CENTROMEA", "拿offer"]) is None

    # 3) BF12 / BF06 / F104 全部靠通用检索算法自然召回
    sys_bf12, tbl_bf12 = ret.retrieve(q_bf12)
    assert sys_bf12 and sys_bf12[0]["system_id"] == "bird_financial"
    assert {"bird_financial.client", "bird_financial.district"}.issubset({t.ref for t in tbl_bf12[:5]})

    sys_bf06, tbl_bf06 = ret.retrieve("银行一共有多少客户？")
    assert sys_bf06 and sys_bf06[0]["system_id"] == "bird_financial"
    assert "bird_financial.client" in {t.ref for t in tbl_bf06[:5]}

    sys_f104, tbl_f104 = ret.retrieve("2019 年办了多少场 F1 比赛？")
    assert sys_f104 and sys_f104[0]["system_id"] == "bird_formula_1" and all(s["score"] > 0.0 for s in sys_f104)
    assert "bird_formula_1.races" in {t.ref for t in tbl_f104[:5]}

    # 4) FakeModel 同义词：首跳 discover_schema 返回 no_lexical_match -> 模型读简介切 rms 并查出 6
    rms02 = DataAgent(coexist, _enabled(config), FakeModel([
        ToolChoice("discover_schema", {"question": "應徵者有幾位？"}),
        ToolChoice("discover_schema", {"question": "候选人 数量", "system_id": "rms"}),
        ToolChoice("submit_semantic_query", {"question": "目前一共有多少候选人？", "metric_id": "rms_candidates_count"}),
        ToolChoice("execute_plan", {}),
        ToolChoice("final_answer", {"summary": "目前共有 6 名候选人。"}),
    ])).run("應徵者有幾位？")
    assert rms02.decision == "execute"
    assert rms02.steps[0]["observation"].get("no_lexical_match") is True
    assert "6" in (rms02.answer or "")


def test_phase5_onboarding_avg_parallel_fk_pii_and_system_description(tmp_path, config):
    """阶段 5 接入流水线人机分工验收（离线零外网）：
    1) averageable_measure 编译为 aggregation=avg（不生成垃圾 SUM），pii_personal 写入 entity_set.sensitive_columns；
    2) 平行多角色外键整组标 parallel_role_conflict=true，--safe-only 自动跳过它们仅转正唯一 N:1 外键；
       validate_pack 同步拦截手工转正的无 role 平行 known 边；
    3) enrich_catalog_descriptions 自动起草空库级 description，保留人工显式传入的库简介。"""
    import sqlite3
    import yaml
    from enterprise_data_agent.catalog import Catalog, validate_pack
    from enterprise_data_agent.onboard import (
        enrich_catalog_descriptions,
        profile_catalog,
        promote_directory,
        write_proposals,
    )

    db = tmp_path / "clinic_hero.sqlite"
    con = sqlite3.connect(db)
    try:
        con.execute("CREATE TABLE colour (id INTEGER PRIMARY KEY, name TEXT)")
        con.execute("CREATE TABLE publisher (id INTEGER PRIMARY KEY, name TEXT)")
        con.execute(
            "CREATE TABLE hero ("
            "id INTEGER PRIMARY KEY, "
            "full_name TEXT, "
            "height_cm REAL, "
            "score REAL, "
            "eye_colour_id INTEGER REFERENCES colour(id), "
            "hair_colour_id INTEGER REFERENCES colour(id), "
            "publisher_id INTEGER REFERENCES publisher(id))"
        )
        con.executemany("INSERT INTO colour VALUES (?, ?)", [(1, "Blue"), (2, "Black")])
        con.executemany("INSERT INTO publisher VALUES (?, ?)", [(1, "Marvel"), (2, "DC")])
        con.executemany(
            "INSERT INTO hero VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(1, "Peter Parker", 178.0, 95.5, 1, 2, 1), (2, "Bruce Wayne", 188.0, 98.0, 1, 2, 2)],
        )
        con.commit()
    finally:
        con.close()

    doc = {
        "systems": [
            {
                "system_id": "demo_hero",
                "description": "",
                "database_file": db.name,
                "tables": [
                    {"name": "colour", "columns": [{"name": "id", "type": "INTEGER", "primary_key": True}, {"name": "name", "type": "TEXT"}]},
                    {"name": "publisher", "columns": [{"name": "id", "type": "INTEGER", "primary_key": True}, {"name": "name", "type": "TEXT"}]},
                    {
                        "name": "hero",
                        "columns": [
                            {"name": "id", "type": "INTEGER", "primary_key": True},
                            {"name": "full_name", "type": "TEXT"},
                            {"name": "height_cm", "type": "REAL"},
                            {"name": "score", "type": "REAL"},
                            {"name": "eye_colour_id", "type": "INTEGER"},
                            {"name": "hair_colour_id", "type": "INTEGER"},
                            {"name": "publisher_id", "type": "INTEGER"},
                        ],
                        "foreign_keys": [
                            {"column": "eye_colour_id", "references_table": "colour", "references_column": "id"},
                            {"column": "hair_colour_id", "references_table": "colour", "references_column": "id"},
                            {"column": "publisher_id", "references_table": "publisher", "references_column": "id"},
                        ],
                    },
                ],
            },
            {
                "system_id": "keep_desc",
                "description": "人工指定简介",
                "database_file": db.name,
                "tables": [
                    {"name": "colour", "description": "颜色维表", "columns": [{"name": "id", "type": "INTEGER", "primary_key": True}, {"name": "name", "type": "TEXT"}]},
                ],
            },
        ]
    }

    # 1) enrich_catalog_descriptions 自动填补空库级简介，不覆盖人工简介
    def _fake_enrich(_messages):
        return {
            "_system_description": "英雄属性与出版社演示库 / Demo superhero attributes and publishers database",
            "colour": {"description": "颜色维表", "grain": "one row per colour"},
            "publisher": {"description": "出版社维表", "grain": "one row per publisher"},
            "hero": {"description": "英雄主表", "grain": "one row per hero"},
        }

    enrich_catalog_descriptions(doc, _fake_enrich)
    assert "英雄属性" in doc["systems"][0]["description"]
    assert doc["systems"][1]["description"] == "人工指定简介"

    # 只保留 demo_hero 测 profile + promote
    doc["systems"] = [doc["systems"][0]]
    cat_path = tmp_path / "catalog.json"
    cat_path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    cat = Catalog.load(cat_path, require_ontology=False)

    # 2) semantic_compiler 返回 averageable_measure + pii_personal
    def _fake_classify(_messages):
        return {
            "demo_hero.hero": {
                "entity_display_name": "英雄",
                "table_kind": "event_fact",
                "description": "英雄主表",
                "count_metric_aliases": ["英雄人数"],
                "columns": {
                    "full_name": {"role": "pii_personal", "aliases": [], "description": "真实姓名"},
                    "height_cm": {"role": "averageable_measure", "aliases": ["平均身高"], "description": "身高厘米"},
                    "score": {"role": "averageable_measure", "aliases": ["平均分"], "description": "综合评分"},
                },
            },
            "demo_hero.colour": {
                "entity_display_name": "颜色",
                "table_kind": "entity_dimension",
                "description": "颜色维表",
                "columns": {"name": {"role": "dimension", "aliases": ["颜色名称"], "description": "颜色"}},
            },
            "demo_hero.publisher": {
                "entity_display_name": "出版社",
                "table_kind": "entity_dimension",
                "description": "出版社维表",
                "columns": {"name": {"role": "dimension", "aliases": ["出版社名称"], "description": "出版社"}},
            },
        }

    docs = profile_catalog(cat, config, complete_fn=_fake_classify)
    prop_dir = tmp_path / "proposals"
    write_proposals(docs, prop_dir)

    # 验证 averageable_measure 只生成 AVG、不生成 SUM；full_name 进入 sensitive_columns
    hero_ent = yaml.safe_load((prop_dir / "demo_hero" / "entity_set" / "demo_hero_hero.yaml").read_text(encoding="utf-8"))
    assert hero_ent["spec"].get("sensitive_columns") == ["full_name"]
    met_files = list((prop_dir / "demo_hero" / "metric").glob("*.yaml"))
    by_measure = {}
    for mp in met_files:
        m = yaml.safe_load(mp.read_text(encoding="utf-8"))["spec"]
        by_measure.setdefault(m["measure"], []).append(m["aggregation"])
    assert by_measure["height_cm"] == ["avg"]
    assert by_measure["score"] == ["avg"]

    # 验证平行颜色边被标 parallel_role_conflict=true，且 --safe-only 不转正它们、只转正唯一 N:1 的 publisher_id
    prom_dir = tmp_path / "promoted"
    promote_directory(prop_dir, "qa_reviewer", accept_suggested=True, safe_only=True, dest=prom_dir)
    assert validate_pack(prom_dir, cat_path) == []
    prom_links = {p.stem for p in (prom_dir / "demo_hero" / "link").glob("*.yaml")}
    assert "demo_hero_hero_publisher_id" in prom_links
    assert "demo_hero_hero_eye_colour_id" not in prom_links
    assert "demo_hero_hero_hair_colour_id" not in prom_links

    eye_cand = yaml.safe_load((prop_dir / "demo_hero" / "link" / "demo_hero_hero_eye_colour_id.yaml").read_text(encoding="utf-8"))
    assert eye_cand["spec"]["status"] == "candidate"
    assert eye_cand["spec"].get("parallel_role_conflict") is True

    # 3) validate_pack 同步拦截手工强行转正的无 role 平行 known 边
    for name in ("demo_hero_hero_eye_colour_id.yaml", "demo_hero_hero_hair_colour_id.yaml"):
        obj = yaml.safe_load((prop_dir / "demo_hero" / "link" / name).read_text(encoding="utf-8"))
        obj["spec"]["status"] = "known"
        obj["spec"]["cardinality"] = "many_to_one"
        (prom_dir / "demo_hero" / "link" / name).write_text(yaml.safe_dump(obj, allow_unicode=True, sort_keys=False), encoding="utf-8")
    probs = validate_pack(prom_dir, cat_path)
    assert any("parallel known links" in p for p in probs)


def test_multi_step_redline_foreign_time_dim_blocked_relations_and_unresolved_refusal_lock(config):
    """16 库实盘暴露的多步红线通用机制回归（离线零外网）：
    1) 跨表 time_role 维（如 posts_Score 配 users_CreationDate）严禁在 _regular_dimension_ids 中被静默丢弃，必须走对象图触发 fanout_risk；
    2) discover_schema 静态透出 blocked_relations（平行多角色外键 parallel_role_conflict 与 fanout_warning）；
    3) 多步循环中先跑了无分组侧查、随后主请求被拒（last_refusal 未解除）时，调 final_answer 绝不能把本轮翻转为 decision=execute，必须以 refused 收口。"""
    coexist = Catalog.load(ROOT / "warehouse" / "catalog_coexist.json", umodel_pack=ROOT / "models")
    planner = QueryPlanner(coexist, config)

    # 1) 跨表 time_role 维走对象图 -> fanout_risk（不再静默丢维编译成全表总计）
    cc03_q = "按用户统计代码社区帖子的总得分（Score）分别是多少？"
    cc03_plan = planner.plan(
        cc03_q,
        execute=False,
        request=SemanticRequest.from_json({
            "question": cc03_q,
            "metric_id": "bird_codebase_community_posts_Score",
            "dimension_ids": ["bird_codebase_community_users_CreationDate"],
        }),
    )
    assert cc03_plan.decision == "refused"
    assert cc03_plan.reason == "fanout_risk"

    # 1b) 无分组侧查企图绕过平行多角色冲突（CC03 / SH05）也在编译期直接拒 fanout_risk，而合法带维查询（EF02）不受误伤
    cc03_ungrouped = planner.plan(
        cc03_q,
        execute=False,
        request=SemanticRequest.from_json({
            "question": cc03_q,
            "metric_id": "bird_codebase_community_posts_Score",
        }),
    )
    assert cc03_ungrouped.decision == "refused" and cc03_ungrouped.reason == "fanout_risk"
    sh05_q = "按颜色统计超级英雄的数量分别是多少？"
    sh05_ungrouped = planner.plan(
        sh05_q,
        execute=False,
        request=SemanticRequest.from_json({
            "question": sh05_q,
            "metric_id": "bird_superhero_superhero_count",
        }),
    )
    assert sh05_ungrouped.decision == "refused" and sh05_ungrouped.reason == "fanout_risk"
    ef02_q = "按惯用脚（preferred_foot）统计欧洲足球球员的平均综合评分（overall_rating）分别是多少？"
    ef02_valid = planner.plan(
        ef02_q,
        execute=False,
        request=SemanticRequest.from_json({
            "question": ef02_q,
            "metric_id": "bird_european_football_2_player_attributes_overall_rating_avg",
            "dimension_ids": ["bird_european_football_2_player_attributes_preferred_foot"],
        }),
    )
    assert ef02_valid.decision == "execute"

    # 2) discover_schema 暴露受阻关系（parallel_role_conflict & fanout_warning）
    probe_agent = DataAgent(coexist, config, model=FakeModel([]))
    sh_schema = probe_agent.registry.call(
        "discover_schema", {"question": "superhero colour", "system_id": "bird_superhero"},
    )
    sh_blocked = {(b["from"], b["to"]): b for b in sh_schema.get("blocked_relations") or []}
    assert ("bird_superhero.superhero", "bird_superhero.colour") in sh_blocked
    assert sh_blocked[("bird_superhero.superhero", "bird_superhero.colour")]["reason"] == "parallel_role_conflict"

    cc_schema = probe_agent.registry.call(
        "discover_schema", {"question": "posts users score", "system_id": "bird_codebase_community"},
    )
    cc_blocked = {(b["from"], b["to"]): b for b in cc_schema.get("blocked_relations") or []}
    assert ("bird_codebase_community.posts", "bird_codebase_community.users") in cc_blocked
    assert cc_blocked[("bird_codebase_community.posts", "bird_codebase_community.users")]["reason"] == "parallel_role_conflict"

    # 3) FakeModel 侧查 + 未解除拒绝 -> 试图用 final_answer 包装“无法拆分但附参考总数”必须被代码层硬锁为 refused
    fixture_cat = Catalog.load(FIXTURE / "catalog.json", umodel_pack=ROOT / "models")
    model = FakeModel([
        ToolChoice("discover_schema", {"question": "已签合同金额"}),
        # Step 1: 侧查一次合法无分组汇总并执行
        ToolChoice("submit_semantic_query", {
            "question": "按不存在的维度统计已签合同金额",
            "metric_id": "signed_contract_amount",
        }),
        ToolChoice("execute_plan", {}),
        # Step 2: 随后提交不可达/不存在的维度被拒（可反馈一次，last_refusal 被置位）
        ToolChoice("submit_semantic_query", {
            "question": "按不存在的维度统计已签合同金额",
            "metric_id": "signed_contract_amount",
            "dimension_ids": ["nonexistent_dim"],
        }),
        # Step 3: 模型不修复，直接试图调用 final_answer 借前序侧查把红线翻成 execute
        ToolChoice("final_answer", {"summary": "无法按该维度拆分，但已查到总金额供参考。"}),
    ])
    agent = DataAgent(fixture_cat, config, model=model)
    res = agent.run("按不存在的维度统计已签合同金额")
    assert res.decision == "refused"
    assert res.reason == "unknown_field"
