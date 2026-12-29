from __future__ import annotations
import json
from pathlib import Path
import pytest
from enterprise_data_agent.catalog import Catalog
from enterprise_data_agent.plan import QueryPlanner
from enterprise_data_agent.plan import (
    QueryPlan,
    QueryPlanValidator,
    ISSUE_TIME_POLICY_REQUIRED,
    ISSUE_UNKNOWN_FIELD,
    ISSUE_QUERY_BUDGET_EXCEEDED,
)
from enterprise_data_agent.plan import SemanticRequest, SessionState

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


def _signed_plan(**over) -> QueryPlan:
    base = {
        "version": 1,
        "source_id": "contracts",
        "query_mode": "aggregate",
        "fact": {"model_id": "contracts.contract_header", "grain": "one row per contract"},
        "joins": [],
        "metrics": [{
            "metric_id": "signed_contract_amount",
            "aggregate": "sum",
            "field_id": "contracts.contract_header.signed_amount_tax_included",
        }],
        "dimensions": [],
        "filters": [{"field_id": "contracts.contract_header.status", "op": "eq", "value": "SIGNED"}],
        "time": None,
        "currency_policy": {
            "mode": "group_by_currency",
            "currency_field_id": "contracts.contract_header.currency",
        },
        "resolved_slots": {
            "metric": {
                "value": "signed_contract_amount",
                "resolution": "certified_definition",
                "evidence_id": "metric:signed_contract_amount:v1",
            }
        },
        "ambiguity_status": "resolved",
        "limit": 100,
    }
    base.update(over)
    return QueryPlan.from_json(base)


def test_q009_month_bucket_on_signed_at_and_currency(planner):
    result = planner.plan(
        _questions()["Q009"]["question"],
        execute=True,
        request=SemanticRequest(
            metric_ids=("signed_contract_amount",),
            time_phrases=("今年",),
            time_bucket_grain="month",
        ),
    )
    assert result.executable is True
    assert result.plan.time_bucket["grain"] == "month"
    assert result.plan.time_bucket["field_id"] == "contracts.contract_header.signed_at"
    assert result.plan.time["start"] == "2026-01-01"
    assert result.plan.currency_policy["mode"] == "group_by_currency"
    sql = result.execution["sql"]
    assert "strftime('%Y-%m'" in sql
    assert "signed_at" in sql
    assert "GROUP BY" in sql
    assert result.execution["ok"] is True


def test_q031_unknown_city_asks_instead_of_filtering(planner):
    result = planner.plan(
        _questions()["Q031"]["question"],
        execute=True,
        request=SemanticRequest(
            metric_ids=("signed_contract_amount",),
            dimension_ids=("buyer_city",),
            dimension_filters=({"dimension_id": "buyer_city", "op": "eq", "values": ["华南"]},),
        ),
    )
    assert result.decision == "clarify"
    assert result.executable is False
    assert result.execution is None
    assert "华南" in result.reason
    assert "华南" not in (result.session.pending_clarification or {}).get("options", [])
    assert "上海" in (result.session.pending_clarification or {}).get("options", [])


def test_in_values_without_role_still_clarify(planner):
    result = planner.plan(
        "比较华南和香港的签约合同额",
        execute=True,
        request=SemanticRequest(metric_ids=("signed_contract_amount",)),
    )
    assert result.decision == "clarify"
    assert result.executable is False
    assert result.execution is None


def test_q033_lookup_lists_rows_without_a_sum(planner):
    result = planner.plan(
        _questions()["Q033"]["question"],
        execute=True,
        request=SemanticRequest(
            comparisons=({"op": "gt", "value": 100000},),
            top_n=10,
        ),
    )
    assert result.executable is True
    assert result.plan.query_mode == "row_sample"
    assert result.plan.metrics == ()
    assert result.plan.joins == ()
    assert any(f["op"] == "gt" and f["value"] == 100000 for f in result.plan.filters)
    assert any(f["value"] == "SIGNED" for f in result.plan.filters)
    sql = result.execution["sql"].upper()
    assert ">" in result.execution["sql"]
    assert "SUM(" not in sql and "COUNT(" not in sql
    assert result.execution["ok"] is True
    assert "currency" in result.execution["columns"]


def test_q040_still_clarifies_before_top_n(planner):
    result = planner.plan(
        _questions()["Q040"]["question"],
        execute=True,
        request=SemanticRequest(metric_ids=("signed_contract_amount",), top_n=10),
    )
    assert result.decision == "clarify"
    assert result.executable is False
    assert result.execution is None
    assert result.slots.top_n == 10
    assert result.plan is None or not result.plan.order_by


def test_top_n_after_certified_metric(planner):
    result = planner.plan(
        "按买方城市统计已签合同金额前 3",
        execute=True,
        request=SemanticRequest(
            metric_ids=("signed_contract_amount",),
            dimension_ids=("buyer_city",),
            top_n=3,
        ),
    )
    assert result.executable is True
    assert result.plan.limit == 3
    assert result.plan.order_by == ({"target": "metric_0", "descending": True},)
    sql = result.execution["sql"]
    assert 'ORDER BY "metric_0" DESC' in sql
    assert sql.endswith("LIMIT 3")
    assert result.execution["row_count"] <= 3


def test_injected_comparison_cannot_name_a_field(planner):
    with pytest.raises(ValueError, match="field_id"):
        planner.plan(
            "已签合同金额是多少",
            slots={"metric_ids": ["signed_contract_amount"], "comparisons": [
                {"op": "gt", "value": 1, "field_id": "contracts.contract_header.signed_amount_tax_included"}
            ]},
        )


def test_over_budget_top_n_is_rejected(planner):
    result = planner.plan(
        "已签合同金额是多少",
        execute=True,
        slots={"metric_ids": ["signed_contract_amount"], "top_n": 5000},
    )
    assert result.decision == "refused"
    assert ISSUE_QUERY_BUDGET_EXCEEDED in result.reason
    assert result.execution is None


def test_validator_rejects_time_bucket_off_ontology_time_role(validator):
    plan = _signed_plan(time_bucket={
        "field_id": "contracts.contract_header.expiry_at",
        "grain": "month",
    })
    issues = validator.validate(plan)
    assert issues.valid is False
    assert ISSUE_TIME_POLICY_REQUIRED in issues.reasons


def test_validator_rejects_empty_in_filter(validator):
    plan = _signed_plan(filters=[
        {"field_id": "contracts.contract_header.status", "op": "eq", "value": "SIGNED"},
        {"field_id": "contracts.contract_header.currency", "op": "in", "value": []},
    ])
    issues = validator.validate(plan)
    assert issues.valid is False
    assert ISSUE_UNKNOWN_FIELD in issues.reasons


def test_validator_rejects_order_by_off_metric(validator):
    plan = _signed_plan(order_by=[{"target": "dim_0", "descending": True}])
    issues = validator.validate(plan)
    assert issues.valid is False
    assert ISSUE_UNKNOWN_FIELD in issues.reasons
