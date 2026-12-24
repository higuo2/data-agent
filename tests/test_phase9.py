from __future__ import annotations
import json
from pathlib import Path
import pytest
from enterprise_data_agent.agent import DataAgent, FakeModel, ToolChoice
from enterprise_data_agent.catalog import Catalog
from enterprise_data_agent.plan import ObjectGraph, PlanGenerator
from enterprise_data_agent.plan import QueryPlanner
from enterprise_data_agent.plan import (
    ISSUE_FANOUT_RISK,
    ISSUE_GRAIN_MISMATCH,
    QueryPlan,
    QueryPlanValidator,
)
from enterprise_data_agent.plan import SemanticRequest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "testdata" / "fixture"
QUESTIONS = FIXTURE / "questions.jsonl"


@pytest.fixture(scope="module")
def catalog() -> Catalog:
    return Catalog.load(FIXTURE / "catalog.json", umodel_pack=ROOT / "models")


@pytest.fixture(scope="module")
def config() -> dict:
    return json.loads((ROOT / "config/default.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def planner(catalog, config) -> QueryPlanner:
    return QueryPlanner(catalog, config)


@pytest.fixture(scope="module")
def validator(catalog, config) -> QueryPlanValidator:
    return QueryPlanValidator(catalog, config)


def _questions() -> dict[str, dict]:
    rows = {}
    for line in QUESTIONS.read_text(encoding="utf-8").splitlines():
        if line.strip():
            item = json.loads(line)
            rows[item["id"]] = item
    return rows


def _q018() -> str:
    return _questions()["Q018"]["question"]


def test_semantic_request_rejects_joins_and_sql():
    with pytest.raises(ValueError, match="joins"):
        SemanticRequest.from_json({"metric_id": "signed_contract_amount", "joins": []})
    with pytest.raises(ValueError, match="sql"):
        SemanticRequest.from_json({"sql": "SELECT 1"})
    with pytest.raises(ValueError, match="field_id"):
        SemanticRequest.from_json({"comparisons": [{"op": "gt", "value": 1, "field_id": "x.y.z"}]})


def test_q001_request_has_certified_names_not_joins(planner):
    q = "去年签署的合同总金额是多少？"
    req = SemanticRequest(question=q, metric_ids=("signed_contract_amount",), time_phrases=("去年",), source="model")
    result = planner.plan(q, request=req)
    assert result.request is not None
    assert result.request.metric_id == "signed_contract_amount"
    payload = result.request.to_json()
    assert "joins" not in payload
    assert payload.get("sql") is None
    assert result.plan is not None
    assert result.plan.joins == ()


def test_graph_walks_certified_role_edge(catalog, config):
    hops, reason = ObjectGraph(catalog, config).walk(
        "contracts.contract_header",
        "contracts.contract_party",
        {"field": "contracts.contract_party.city", "role_filter": "party_role='BUYER'"},
    )
    assert reason is None
    assert hops[0]["relationship_id"] == "contract_to_party"
    assert hops[0]["role_filter"]["value"] == "BUYER"


def test_graph_rejects_order_item_fanout(catalog, config):
    hops, reason = ObjectGraph(catalog, config).walk("sales.orders", "sales.order_items")
    assert hops == []
    assert reason == "fanout_risk"


def test_graph_rejects_candidate_edge(catalog, config):
    hops, reason = ObjectGraph(catalog, config).walk(
        "crm.customers", "contracts.contract_header"
    )
    assert hops == []
    assert reason == "fanout_risk"


def test_graph_missing_path_is_not_reachable(catalog, config):
    hops, reason = ObjectGraph(catalog, config).walk(
        "contracts.contract_header", "crm.contacts"
    )
    assert hops == []
    assert reason == "dimension_not_reachable"


def test_graph_injects_current_filter_on_version(catalog, config):
    hops, reason = ObjectGraph(catalog, config).walk(
        "contracts.contract_header", "contracts.contract_version"
    )
    assert reason is None
    assert hops[0]["relationship_id"] == "contract_to_version"
    assert hops[0]["current_filter"]["value"] in (1, "1")


def test_max_join_hops_is_config_driven(catalog, config):
    question = "按买方城市统计已签合同金额"
    req = SemanticRequest(question=question, metric_ids=("signed_contract_amount",), dimension_ids=("buyer_city",), source="model")
    default = QueryPlanner(catalog, config).plan(question, request=req)
    assert default.executable is True
    cfg = json.loads(json.dumps(config))
    cfg["planner"]["max_join_hops"] = 0
    blocked = QueryPlanner(catalog, cfg).plan(question, request=req)
    assert blocked.decision == "refused"
    assert blocked.reason == "dimension_not_reachable"
    assert blocked.execution is None


def test_q018_count_distinct_executes_via_certified_rep_edge(planner):
    q = _q018()
    req = SemanticRequest(question=q, metric_ids=("order_count_by_rep",), dimension_ids=("sales_rep",), source="model")
    result = planner.plan(q, execute=True, request=req)
    assert result.decision == "execute"
    assert result.executable is True
    assert result.request.metric_id == "order_count_by_rep"
    assert result.plan.metrics[0]["aggregate"].casefold() == "count_distinct"
    assert result.plan.metrics[0]["field_id"] == "sales.orders.order_id"
    assert result.plan.dimensions[0]["dimension_id"] == "sales_rep"
    assert result.plan.joins[0]["relationship_id"] == "order_to_rep"
    assert all(item["relationship_id"] != "order_to_items" for item in result.plan.joins)
    sql = result.execution["sql"]
    assert "COUNT(DISTINCT" in sql.upper().replace(" ", "") or "COUNT(DISTINCT" in sql
    assert "order_items" not in sql
    assert result.execution["ok"] is True
    assert result.execution["row_count"] > 0


def test_count_distinct_on_order_items_join_is_fanout(validator):
    plan = QueryPlan.from_json({
        "version": 1, "source_id": "sales",
        "fact": {"model_id": "sales.orders", "grain": "one row per order"},
        "joins": [{"relationship_id": "order_to_items", "dimension_model_id": "sales.order_items",
                   "cardinality_from_fact": "one_to_many"}],
        "metrics": [{"metric_id": "order_count_by_rep", "aggregate": "count_distinct",
                     "field_id": "sales.orders.order_id"}],
        "dimensions": [{"dimension_id": "sales_rep", "field_id": "sales.sales_reps.full_name"}],
        "filters": [], "time": None, "currency_policy": None,
        "resolved_slots": {"metric": {"value": "order_count_by_rep",
                                      "resolution": "certified_definition", "evidence_id": "m:v1"}},
        "ambiguity_status": "resolved", "limit": 100,
    })
    issues = validator.validate(plan)
    assert issues.valid is False
    assert ISSUE_FANOUT_RISK in issues.reasons


def test_count_distinct_allowlist_is_config_driven(catalog, config):
    cfg = json.loads(json.dumps(config))
    cfg["query_plan"]["aggregate_allowlist"] = ["SUM", "COUNT", "AVG"]
    q = _q018()
    req = SemanticRequest(question=q, metric_ids=("order_count_by_rep",), dimension_ids=("sales_rep",), source="model")
    result = QueryPlanner(catalog, cfg).plan(q, execute=True, request=req)
    assert result.decision == "refused"
    assert "unsupported_aggregate" in result.reason
    assert result.execution is None


def test_filter_combo_in_comparison_time_and_metric_filter(planner):
    q = "今年每月比较上海和香港的买方签约合同额前 5，金额大于 100000"
    req = SemanticRequest(
        question=q,
        metric_ids=("signed_contract_amount",),
        dimension_ids=("buyer_city",),
        dimension_filters=({"dimension_id": "buyer_city", "op": "in", "values": ["上海", "香港"]},),
        comparisons=({"op": "gt", "value": 100000},),
        time_phrases=("今年",),
        time_bucket_grain="month",
        top_n=5,
        source="model",
    )
    result = planner.plan(q, execute=True, request=req)
    assert result.executable is True
    assert any(f["value"] == "SIGNED" for f in result.plan.filters)
    assert any(f["op"] == "in" and set(f["value"]) == {"上海", "香港"} for f in result.plan.filters)
    assert any(f["op"] == "gt" and f["value"] == 100000 for f in result.plan.filters)
    assert result.plan.time_bucket["grain"] == "month"
    assert result.plan.joins[0]["role_filter"]["value"] == "BUYER"
    assert result.plan.limit == 5
    assert result.execution["ok"] is True
    sql = result.execution["sql"]
    assert " IN (" in sql
    assert ">" in sql


def test_in_values_without_dimension_are_refused(planner):
    result = planner.plan(
        "已签合同金额是多少",
        execute=True,
        slots={"metric_ids": ["signed_contract_amount"], "in_values": ["华南", "香港"]},
    )
    assert result.decision == "refused"
    assert result.reason == "dimension_filter_required"
    assert result.execution is None


def test_same_grain_ratio_divides_two_certified_metrics(planner):
    q = "订单付款率是多少"
    result = planner.plan(q, execute=True, request=SemanticRequest(question=q, metric_ids=("order_payment_rate",), source="model"))
    assert result.executable is True
    assert result.plan.query_mode == "composite"
    assert result.plan.composition["op"] == "divide"
    assert "numerator" in result.plan.composition
    assert "denominator" in result.plan.composition
    sql = result.execution["sql"]
    assert ";" in sql
    assert result.execution["ok"] is True
    assert result.execution["row_count"] >= 1
    metric_idx = result.execution["columns"].index("metric_0")
    for row in result.execution["rows"]:
        value = row[metric_idx]
        assert value is None or 0 <= value <= 1.0000001


def test_ratio_different_grain_is_refused(planner):
    q = "按买方城市看订单付款率是多少"
    result = planner.plan(
        q,
        execute=True,
        request=SemanticRequest(question=q, metric_ids=("order_payment_rate",), dimension_ids=("buyer_city",), source="model"),
    )
    assert result.decision == "refused"
    assert result.reason == "dimension_not_reachable"
    assert result.execution is None


def test_ratio_child_fanout_join_is_rejected(validator):
    child = {
        "version": 1, "source_id": "sales",
        "query_mode": "aggregate",
        "fact": {"model_id": "sales.orders", "grain": "one row per order"},
        "joins": [{"relationship_id": "order_to_items", "dimension_model_id": "sales.order_items",
                   "cardinality_from_fact": "one_to_many"}],
        "metrics": [{"metric_id": "booked_order_amount", "aggregate": "sum",
                     "field_id": "sales.orders.order_total"}],
        "dimensions": [], "filters": [], "time": None,
        "currency_policy": {"mode": "group_by_currency", "currency_field_id": "sales.orders.currency"},
        "resolved_slots": {"metric": {"value": "booked_order_amount",
                                      "resolution": "certified_definition", "evidence_id": "m:v1"}},
        "ambiguity_status": "resolved", "limit": 100,
    }
    paid = dict(child)
    paid["metrics"] = [{"metric_id": "paid_order_amount", "aggregate": "sum",
                        "field_id": "sales.orders.order_total"}]
    paid["filters"] = [{"field_id": "sales.orders.status", "op": "in", "value": ["PAID", "SHIPPED"]}]
    plan = QueryPlan.from_json({
        "version": 1, "source_id": "sales", "query_mode": "composite",
        "fact": paid["fact"], "joins": [], "metrics": [], "dimensions": [], "filters": [],
        "time": None, "currency_policy": None,
        "resolved_slots": {"metric": {"value": "order_payment_rate",
                                      "resolution": "certified_definition", "evidence_id": "m:v1"}},
        "ambiguity_status": "resolved", "limit": 100,
        "composition": {"op": "divide", "numerator": paid, "denominator": child},
    })
    issues = validator.validate(plan)
    assert issues.valid is False
    assert ISSUE_FANOUT_RISK in issues.reasons


def test_ratio_mismatched_grouping_is_grain_mismatch(validator, catalog, config):
    left = QueryPlanner(catalog, config).plan(
        "已付款订单金额是多少",
        request=SemanticRequest(question="已付款订单金额是多少", metric_ids=("paid_order_amount",), source="model"),
    ).plan
    right = QueryPlanner(catalog, config).plan(
        "按买方城市统计已签合同金额",
        request=SemanticRequest(question="按买方城市统计已签合同金额", metric_ids=("signed_contract_amount",), dimension_ids=("buyer_city",), source="model"),
    ).plan
    plan = QueryPlan.from_json({
        "version": 1, "source_id": "sales", "query_mode": "composite",
        "fact": left.fact, "joins": [], "metrics": [], "dimensions": [], "filters": [],
        "time": None, "currency_policy": None,
        "resolved_slots": {"metric": {"value": "order_payment_rate",
                                      "resolution": "certified_definition", "evidence_id": "m:v1"}},
        "ambiguity_status": "resolved", "limit": 100,
        "composition": {
            "op": "divide",
            "numerator": left.to_json(),
            "denominator": right.to_json(),
        },
    })
    issues = validator.validate(plan)
    assert issues.valid is False
    assert ISSUE_GRAIN_MISMATCH in issues.reasons


def test_multi_hop_refund_to_rep_uses_from_model_id(planner):
    q = "每个销售代表的已批准退款是多少"
    req = SemanticRequest(question=q, metric_ids=("approved_refund_amount",), dimension_ids=("sales_rep",), source="model")
    result = planner.plan(q, execute=True, request=req)
    assert result.executable is True
    rels = [item["relationship_id"] for item in result.plan.joins]
    assert "refund_to_order" in rels
    assert "order_to_rep" in rels
    hop = next(item for item in result.plan.joins if item["relationship_id"] == "order_to_rep")
    assert hop["from_model_id"] == "sales.orders"
    sql = result.execution["sql"]
    assert "sales_reps" in sql
    assert "refunds" in sql
    assert result.execution["ok"] is True


def test_agent_q018_still_goes_through_submit(catalog, config):
    cfg = json.loads(json.dumps(config))
    cfg["model"]["enabled"] = True
    q = _q018()
    model = FakeModel([
        ToolChoice("submit_semantic_query", {"question": q, "metric_id": "order_count_by_rep", "dimension_ids": ["sales_rep"]}),
        ToolChoice("execute_plan", {}),
    ])
    result = DataAgent(catalog, cfg, model=model).run(q)
    assert result.decision == "execute"
    names = [step["tool"] for step in result.steps]
    assert "submit_semantic_query" in names
    assert "execute_plan" in names
    assert "run_sql" not in names
    assert "COUNT(DISTINCT" in result.execution["sql"]


def test_plan_generator_is_what_planner_uses_for_joins(catalog, config):
    hops, reason = PlanGenerator(catalog, config).joins_to(
        "sales.orders", "sales.sales_reps"
    )
    assert reason is None
    assert hops[0]["relationship_id"] == "order_to_rep"
    result = QueryPlanner(catalog, config).plan(
        _q018(),
        request=SemanticRequest(metric_ids=("order_count_by_rep",), dimension_ids=("sales_rep",)),
    )
    assert result.plan.joins[0]["relationship_id"] == hops[0]["relationship_id"]
