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

    coexist = Catalog.load(ROOT / "testdata" / "catalog_coexist_bird_mysql.json", umodel_pack=ROOT / "models")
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
    from scripts.run_golden_eval import evaluate_golden_cases

    coexist = Catalog.load(ROOT / "testdata" / "catalog_coexist_bird_mysql.json", umodel_pack=ROOT / "models")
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
    from scripts.run_golden_eval import (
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

    # 2) 全量模式四本账分离：初检表未命中（繁体词法）但 Agent 改写后执行正确并返回真值 -> discovery_ok=False, outcome_ok=True, passed=True
    coexist = Catalog.load(ROOT / "testdata" / "catalog_coexist_bird_mysql.json", umodel_pack=ROOT / "models")
    case_trad = {
        "id": "T_TRAD",
        "bucket": "answer_accuracy",
        "domain": "rms",
        "question": "目前一共有多少候選人？",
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
        [case_trad],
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
    ret = evaluate_golden_cases(coexist, config, [case_trad, case_ret_skip], retrieval_only=True)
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

    coexist = Catalog.load(ROOT / "testdata" / "catalog_coexist_bird_mysql.json", umodel_pack=ROOT / "models")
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

    coexist = Catalog.load(ROOT / "testdata" / "catalog_coexist_bird_mysql.json", umodel_pack=ROOT / "models")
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
    from scripts.run_golden_eval import evaluate_golden_cases

    coexist = Catalog.load(ROOT / "testdata" / "catalog_coexist_bird_mysql.json", umodel_pack=ROOT / "models")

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
    case_trad = {
        "id": "T_DISC",
        "bucket": "answer_accuracy",
        "domain": "rms",
        "question": "目前一共有多少候選人？",
        "expected_system_id": "rms",
        "expected_tables": ["rms.candidates"],
        "expected_decisions": ["execute"],
        "expected_values": [6],
    }
    ev = evaluate_golden_cases(
        coexist,
        _enabled(config),
        [case_trad],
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
