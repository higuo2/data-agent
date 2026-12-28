from __future__ import annotations
import copy
import json
from pathlib import Path
import pytest
from enterprise_data_agent.agent import DataAgent, FakeModel, ToolChoice
from enterprise_data_agent.agent.discovery import compute_derived_comparison
from enterprise_data_agent.catalog import Catalog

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


def _make_exec(
    rows: list[list],
    columns: list[str],
    *,
    metric_id: str = "test_metric",
    dim_id: str | None = None,
    currency_policy: dict | None = None,
    truncated: bool = False,
    ok: bool = True,
) -> dict:
    sem = {"metric_0": metric_id}
    if dim_id and "dim_0" in columns:
        sem["dim_0"] = dim_id
    if "currency" in columns:
        sem["currency"] = "currency"
    return {
        "plan": {"currency_policy": currency_policy or {"mode": "none"}},
        "execution": {
            "ok": ok,
            "columns": columns,
            "rows": rows,
            "row_count": len(rows),
            "truncated": truncated,
            "semantic_columns": sem,
        },
    }


def test_compute_derived_scalar_diff_growth_and_ratio():
    execs = [
        _make_exec([[150.0]], ["metric_0"], metric_id="loan_amount"),
        _make_exec([[100.0]], ["metric_0"], metric_id="loan_amount"),
    ]
    diff = compute_derived_comparison(execs, {"operation": "diff", "left_index": 0, "right_index": 1})
    assert diff["ok"] is True and diff["queried"] is False
    assert diff["rows"][0]["diff"] == 50.0

    growth = compute_derived_comparison(execs, {"operation": "growth_rate", "left_index": 0, "right_index": 1})
    assert growth["ok"] is True
    assert growth["rows"][0]["diff"] == 50.0
    assert growth["rows"][0]["growth_rate"] == 0.5
    assert growth["rows"][0]["growth_pct"] == 50.0

    ratio = compute_derived_comparison(execs, {"operation": "ratio", "left_index": 0, "right_index": 1})
    assert ratio["ok"] is True
    assert ratio["rows"][0]["ratio"] == 1.5
    assert ratio["rows"][0]["ratio_pct"] == 150.0

    # 单期查询各自带有唯一不同 time_bucket（例如 1997 vs 1996）时自动作为时期轴而非行对齐键
    bucketed = [
        _make_exec([[30731364.0, "1997"]], ["metric_0", "time_bucket"], metric_id="loan_amount"),
        _make_exec([[18317676.0, "1996"]], ["metric_0", "time_bucket"], metric_id="loan_amount"),
    ]
    b_gr = compute_derived_comparison(bucketed, {"operation": "growth_rate", "left_index": 0, "right_index": 1})
    assert b_gr["ok"] is True
    assert b_gr["left_period"] == "1997" and b_gr["right_period"] == "1996"
    assert b_gr["key_columns"] == []
    assert b_gr["rows"][0]["diff"] == 12413688.0
    assert b_gr["rows"][0]["growth_pct"] == 67.77


def test_compute_derived_multi_currency_aligns_per_currency_and_scopes_share():
    execs = [
        _make_exec(
            [[120.0, "CNY"], [200.0, "USD"]],
            ["metric_0", "currency"],
            currency_policy={"mode": "group_by_currency"},
        ),
        _make_exec(
            [[100.0, "CNY"], [250.0, "USD"]],
            ["metric_0", "currency"],
            currency_policy={"mode": "group_by_currency"},
        ),
    ]
    growth = compute_derived_comparison(execs, {"operation": "growth_rate", "left_index": 0, "right_index": 1})
    assert growth["ok"] is True
    by_ccy = {row["key"]["currency"]: row for row in growth["rows"]}
    assert by_ccy["CNY"]["diff"] == 20.0
    assert by_ccy["CNY"]["growth_pct"] == 20.0
    assert by_ccy["USD"]["diff"] == -50.0
    assert by_ccy["USD"]["growth_pct"] == -20.0

    grouped_ccy = [
        _make_exec(
            [[60.0, "上海", "CNY"], [40.0, "北京", "CNY"], [30.0, "上海", "USD"], [70.0, "北京", "USD"]],
            ["metric_0", "dim_0", "currency"],
            dim_id="buyer_city",
            currency_policy={"mode": "group_by_currency"},
        ),
    ]
    share = compute_derived_comparison(grouped_ccy, {"operation": "share", "index": 0})
    assert share["ok"] is True
    assert share["currency_scoped"] is True
    cny_rows = [r for r in share["rows"] if r["key"]["currency"] == "CNY"]
    usd_rows = [r for r in share["rows"] if r["key"]["currency"] == "USD"]
    # 严禁跨币种求和：每个币种内部各自占比合计为 1.0
    assert sum(r["share"] for r in cny_rows) == pytest.approx(1.0)
    assert sum(r["share"] for r in usd_rows) == pytest.approx(1.0)
    assert cny_rows[0]["total"] == 100.0 and cny_rows[0]["share_pct"] == 60.0
    assert usd_rows[0]["total"] == 100.0 and usd_rows[0]["share_pct"] == 30.0


def test_compute_derived_safety_guards_and_edge_cases():
    # 1. 禁止传入原始数字或 SQL
    raw_bad = compute_derived_comparison([], {"operation": "diff", "left_value": 100, "right_value": 50})
    assert raw_bad["ok"] is False and raw_bad["reason"] == "raw_numbers_forbidden"

    # 2. 跨币种对比拦截（USD vs CNY）
    usd = _make_exec([[100.0]], ["metric_0"], currency_policy={"mode": "single_currency", "currency_value": "USD"})
    cny = _make_exec([[100.0]], ["metric_0"], currency_policy={"mode": "single_currency", "currency_value": "CNY"})
    ccy_err = compute_derived_comparison([usd, cny], {"operation": "diff", "left_index": 0, "right_index": 1})
    assert ccy_err["ok"] is False and ccy_err["reason"] == "currency_mismatch"

    # 3. 语义维度不一致拦截（buyer_city vs seller_city）
    buyer = _make_exec([[100.0, "上海"]], ["metric_0", "dim_0"], dim_id="buyer_city")
    seller = _make_exec([[80.0, "上海"]], ["metric_0", "dim_0"], dim_id="seller_city")
    dim_err = compute_derived_comparison([buyer, seller], {"operation": "diff", "left_index": 0, "right_index": 1})
    assert dim_err["ok"] is False and dim_err["reason"] == "key_columns_mismatch"

    # 4. 截断结果禁止计算 share 或对比
    trunc = _make_exec([[50.0, "A"], [50.0, "B"]], ["metric_0", "dim_0"], dim_id="tier", truncated=True)
    trunc_err = compute_derived_comparison([trunc], {"operation": "share", "index": 0})
    assert trunc_err["ok"] is False and trunc_err["reason"] == "truncated_result"

    # 5. 零基期安全处理（不抛 ZeroDivisionError）
    zero = _make_exec([[0.0]], ["metric_0"])
    pos = _make_exec([[50.0]], ["metric_0"])
    zero_gr = compute_derived_comparison([pos, zero], {"operation": "growth_rate", "left_index": 0, "right_index": 1})
    assert zero_gr["ok"] is True
    assert zero_gr["rows"][0]["diff"] == 50.0
    assert zero_gr["rows"][0]["growth_rate"] is None
    assert zero_gr["rows"][0]["note"] == "zero_baseline"

    # 6. 负数禁止算 share
    neg = _make_exec([[-10.0, "A"], [30.0, "B"]], ["metric_0", "dim_0"], dim_id="tier")
    neg_err = compute_derived_comparison([neg], {"operation": "share", "index": 0})
    assert neg_err["ok"] is False and neg_err["reason"] == "negative_values_not_supported_for_share"

    # 7. NULL 操作数安全返回 None
    null_exec = _make_exec([[None]], ["metric_0"])
    null_gr = compute_derived_comparison([pos, null_exec], {"operation": "growth_rate", "left_index": 0, "right_index": 1})
    assert null_gr["ok"] is True and null_gr["rows"][0]["growth_rate"] is None
    assert null_gr["rows"][0]["note"] == "missing_or_null_operand"


def test_agent_multi_step_yoy_comparison_on_multi_currency_contracts(catalog, config):
    question = "2025 年相比 2024 年已签署合同金额按币种同比增长了多少？"
    model = FakeModel([
        ToolChoice("discover_schema", {"question": question}),
        ToolChoice("submit_semantic_query", {
            "question": question,
            "metric_id": "signed_contract_amount",
            "time_phrases": ["2025年"],
        }),
        ToolChoice("execute_plan", {}),
        ToolChoice("submit_semantic_query", {
            "question": question,
            "metric_id": "signed_contract_amount",
            "time_phrases": ["2024年"],
        }),
        ToolChoice("execute_plan", {}),
        ToolChoice("compare_results", {"operation": "growth_rate", "left_index": 0, "right_index": 1}),
        ToolChoice("final_answer", {"summary": "已完成 2025 vs 2024 分币种同比增长率计算。"}),
    ])
    agent = DataAgent(catalog, _model_cfg(config), model=model)
    assert "compare_results" in agent.registry.names()
    result = agent.run(question)
    assert result.decision == "execute"
    assert len(result.executions) == 2
    assert result.executions[0]["execution"]["execution_index"] == 0
    assert result.executions[1]["execution"]["execution_index"] == 1

    comp_step = next(s for s in result.steps if s["tool"] == "compare_results")
    obs = comp_step["observation"]
    assert obs["ok"] is True
    assert obs["operation"] == "growth_rate"
    assert obs["key_columns"] == ["currency"]
    # 验证确定性计算结果与实际两期执行行完全一致
    left_by_ccy = {row[1]: float(row[0]) for row in result.executions[0]["execution"]["rows"]}
    right_by_ccy = {row[1]: float(row[0]) for row in result.executions[1]["execution"]["rows"]}
    assert set(left_by_ccy) >= {"CNY", "HKD", "USD"}
    for row in obs["rows"]:
        ccy = row["key"]["currency"]
        lv, rv = left_by_ccy[ccy], right_by_ccy[ccy]
        assert row["diff"] == pytest.approx(round(lv - rv, 6))
        assert row["growth_rate"] == pytest.approx(round((lv - rv) / rv, 6))


def test_agent_derived_share_on_grouped_customers(catalog, config):
    question = "按客户等级看，各等级客户数分别占总客户数的百分比是多少？"
    model = FakeModel([
        ToolChoice("discover_schema", {"question": question}),
        ToolChoice("submit_semantic_query", {
            "question": question,
            "metric_id": "crm_customers_count",
            "dimension_ids": ["crm_customers_customer_tier"],
        }),
        ToolChoice("execute_plan", {}),
        ToolChoice("compare_results", {"operation": "share", "index": 0}),
        ToolChoice("final_answer", {"summary": "已计算各等级客户占比。"}),
    ])
    result = DataAgent(catalog, _model_cfg(config), model=model).run(question)
    assert result.decision == "execute"
    comp_step = next(s for s in result.steps if s["tool"] == "compare_results")
    obs = comp_step["observation"]
    assert obs["ok"] is True
    assert obs["currency_scoped"] is False
    assert len(obs["rows"]) >= 2
    assert sum(row["share"] for row in obs["rows"]) == pytest.approx(1.0, abs=1e-4)


def test_agent_compare_results_guards_and_single_shot_window_redline(catalog, config):
    # 1. 未执行查询就调 compare_results 必须被拒（accepted=False），不能崩溃
    early_model = FakeModel([
        ToolChoice("compare_results", {"operation": "diff", "left_index": 0, "right_index": 1}),
    ])
    early = DataAgent(catalog, _model_cfg(config), model=early_model).run("比较两次查询")
    assert early.steps[0]["tool"] == "compare_results"
    assert early.steps[0]["observation"]["accepted"] is False

    # 2. 模型提交显式 unmatched_constraints 时必须被拒绝（不依赖原问句词表扫「同比」）
    single_shot_model = FakeModel([
        ToolChoice("discover_schema", {"question": "已签合同金额同比是多少"}),
        ToolChoice("submit_semantic_query", {
            "question": "已签合同金额同比是多少",
            "metric_id": "signed_contract_amount",
            "unmatched_constraints": ["window"],
        }),
    ])
    refused = DataAgent(catalog, _model_cfg(config), model=single_shot_model).run("已签合同金额同比是多少")
    assert refused.decision == "refused"
    assert refused.reason == "unmatched_constraint:window"

    # 3. 不同单币种查询（USD vs HKD）必须被 compare_results 拦截 currency_mismatch
    mismatch_q = "2025年美元和港币的已签署合同金额差多少？"
    mismatch_model = FakeModel([
        ToolChoice("discover_schema", {"question": mismatch_q}),
        ToolChoice("submit_semantic_query", {
            "question": mismatch_q,
            "metric_id": "signed_contract_amount",
            "time_phrases": ["2025年"],
            "currency_codes": ["USD"],
        }),
        ToolChoice("execute_plan", {}),
        ToolChoice("submit_semantic_query", {
            "question": mismatch_q,
            "metric_id": "signed_contract_amount",
            "time_phrases": ["2025年"],
            "currency_codes": ["HKD"],
        }),
        ToolChoice("execute_plan", {}),
        ToolChoice("compare_results", {"operation": "diff", "left_index": 0, "right_index": 1}),
        ToolChoice("final_answer", {"summary": "不同币种不能直接相减。"}),
    ])
    mm = DataAgent(catalog, _model_cfg(config), model=mismatch_model).run(mismatch_q)
    comp_step = next(s for s in mm.steps if s["tool"] == "compare_results")
    assert comp_step["observation"]["ok"] is False
    assert comp_step["observation"]["reason"] == "currency_mismatch"

    # 4. Prompt 包含 compare_results 且无夹具硬编码
    prompt = config["model"]["tool_prompt"]
    assert "compare_results" in prompt
    assert "execution_index" in prompt
