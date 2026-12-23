from __future__ import annotations
import json
from pathlib import Path
import pytest
from enterprise_data_agent.catalog import Catalog
from enterprise_data_agent.plan import QueryPlanner, SemanticRequest
from enterprise_data_agent.plan.slots import SessionState

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "testdata" / "fixture"


@pytest.fixture(scope="module")
def catalog() -> Catalog:
    return Catalog.load(FIXTURE / "catalog.json", umodel_pack=ROOT / "models")


@pytest.fixture(scope="module")
def config() -> dict:
    return json.loads((ROOT / "config/default.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def planner(catalog, config) -> QueryPlanner:
    return QueryPlanner(catalog, config)


def test_buyer_city_question_plans_and_executes(planner):
    result = planner.plan("按买方城市统计已签合同金额", execute=True)
    assert result.executable is True
    assert result.validation.valid is True
    plan = result.plan
    assert plan.query_mode == "aggregate"
    assert plan.fact["model_id"] == "contracts.contract_header"
    assert plan.metrics[0]["metric_id"] == "signed_contract_amount"
    assert plan.joins[0]["relationship_id"] == "contract_to_party"
    assert plan.joins[0]["role_filter"]["value"] == "BUYER"
    assert plan.dimensions[0]["dimension_id"] == "buyer_city"
    assert result.execution["ok"] is True
    assert result.execution["row_count"] > 0
    assert any(row[1] == "香港" and row[2] == "HKD" and row[0] > 0 for row in result.execution["rows"])


def test_identifier_amount_keeps_certified_filter(planner):
    result = planner.plan("SK-0001 的含税合同金额是多少", execute=True)
    assert result.executable is True

    assert any(f["value"] == "SK-0001" for f in result.plan.filters)
    assert any(f["value"] == "SIGNED" for f in result.plan.filters)
    assert result.execution["ok"] is True
    assert result.execution["row_count"] == 1


def test_entity_scoped_ngram_metric_does_not_aggregate(planner):
    # 未建模概念（「违约金」）遇只靠 bigram/零证据命中时，不能聚合冒充，也不能退化成点查。
    unmodeled = planner.plan("合同 SK-0001 违约金是多少？", execute=True)
    assert unmodeled.decision == "refused"
    assert unmodeled.reason == "insufficient_evidence"
    assert unmodeled.execution is None

    # Q022：已建模跨系统主键桥接 + 认证当前应收余额（snapshot_status='CURRENT'）→ 跨库解析后执行。
    result = planner.plan("合同 SK-0001 还欠多少钱？", execute=True)
    assert result.decision == "execute"
    assert result.execution["ok"] is True
    assert any(
        item["field_id"] == "finance.invoices.contract_id" and item["value"] == "CTR0001"
        for item in result.plan.filters
    )
    assert any(
        item["field_id"] == "finance.receivables.snapshot_status" and item["value"] == "CURRENT"
        for item in result.plan.filters
    )
    assert result.execution["rows"] == [(60000.0, "HKD")]


def test_model_metric_without_alias_evidence_does_not_fall_back_to_point_lookup(planner):
    # 模型提交的指标别名不在问句里，词法也对不上：不执行，而不是点查整行冒充答案。
    question = "合同 SK-0001 违约金是多少？"
    result = planner.plan(question, execute=True, request=SemanticRequest.from_json({
        "question": question,
        "metric_id": "current_contract_version_amount",
    }))
    assert result.decision == "refused"
    assert result.reason == "insufficient_evidence"
    assert result.execution is None


def test_order_identifier_binding_keeps_composite_off_the_fanout_edge(planner):
    # order_id 绑定到 sales.orders.order_id 后只命中一列，composite 两侧都按订单过滤。
    result = planner.plan("订单 O0007 的净销售额是多少？", execute=True)
    assert result.decision == "execute"
    assert result.execution["ok"] is True
    composition = result.plan.to_json()["composition"]
    assert composition["op"] == "subtract"
    for side in (composition["minuend"], composition["subtrahend"]):
        assert any(
            item["field_id"] == "sales.orders.order_id" and item["value"] == "O0007"
            for item in side["filters"]
        )
    row = result.execution["rows"][0]
    # 认证口径：已付款（PAID/SHIPPED）减已批退款。O0007 是 CANCELLED，被减项为空按 0 计。
    assert row[result.execution["columns"].index("metric_0")] == pytest.approx(0 - 2318.13)
    assert row[result.execution["columns"].index("currency")] == "CNY"


def test_master_detail_dual_query_for_order_items(planner):
    # 头表点查 + 从表按外键过滤的行样本：两条独立只读查询，不 JOIN，从表不聚合。
    result = planner.plan("订单 O0001 的商品明细和订单总额是多少？", execute=True)
    assert result.decision == "execute"
    assert result.validation.valid is True
    payload = result.plan.to_json()
    assert payload["query_mode"] == "master_detail"
    assert payload["joins"] == []
    detail = payload["detail"]
    assert detail["query_mode"] == "row_sample"
    assert detail["fact"]["model_id"] == "sales.order_items"
    assert detail["joins"] == [] and detail["metrics"] == []
    assert detail["filters"] == [
        {"field_id": "sales.order_items.order_id", "op": "eq", "value": "O0001"}
    ]
    execution = result.execution
    assert execution["row_count"] == 1
    assert "O0001" in execution["rows"][0]
    master_sql, detail_sql = execution["sql"].split("; ")
    assert "JOIN" not in master_sql.upper() and "JOIN" not in detail_sql.upper()

    # 模型提交无过滤头表指标 + 单实体主从明细时，同样走 master_detail 而不误入聚合扇出。
    model_result = planner.plan(
        "订单 O0001 的商品明细和订单总额是多少？",
        execute=True,
        request=SemanticRequest.from_json({
            "question": "订单 O0001 的商品明细和订单总额是多少？",
            "metric_id": "booked_order_amount",
            "entity_values": ["O0001"],
        }),
    )
    assert model_result.decision == "execute"
    assert model_result.plan.query_mode == "master_detail"
    assert len(model_result.execution["detail"]["rows"]) == 3
    block = execution["detail"]
    assert block["row_count"] == 3
    assert block["truncated"] is False
    assert block["params"] == ["O0001"]
    line_totals = sorted(row[block["columns"].index("line_total")] for row in block["rows"])
    assert line_totals == [pytest.approx(2795.85), pytest.approx(4143.6), pytest.approx(6605.0)]


def test_master_detail_is_pack_driven(planner, catalog, config):
    import copy
    question = "订单 O0001 的商品明细和订单总额是多少？"
    stripped = copy.deepcopy(catalog)
    for rel in stripped.ontology.get("relationships", []):
        rel["aliases"] = []
    plain = QueryPlanner(stripped, config).plan(question, execute=True)
    assert plain.decision == "execute"
    assert plain.plan.to_json()["query_mode"] == "point_lookup"
    assert "detail" not in plain.plan.to_json()

    ambiguous = copy.deepcopy(catalog)
    for rel in ambiguous.ontology.get("relationships", []):
        if rel.get("id") == "order_to_refunds":
            rel["aliases"] = ["商品明细"]
    refused = QueryPlanner(ambiguous, config).plan(question, execute=True)
    assert refused.decision == "refused"
    assert refused.reason == "unresolved_ambiguity"
    assert refused.execution is None


def test_master_detail_detail_limit_follows_config(catalog, config):
    import copy
    cfg = copy.deepcopy(config)
    cfg["query_plan"]["row_sample_limit"] = 1
    result = QueryPlanner(catalog, cfg).plan("订单 O0001 的商品明细和订单总额是多少？", execute=True)
    assert result.decision == "execute"
    block = result.execution["detail"]
    assert result.plan.to_json()["detail"]["limit"] == 1
    assert block["row_count"] == 1
    assert block["truncated"] is True


def test_master_detail_validator_rejects_an_unpinned_detail(planner):
    from enterprise_data_agent.plan.queryplan import QueryPlan
    result = planner.plan("订单 O0001 的商品明细和订单总额是多少？", execute=False)
    payload = result.plan.to_json()
    payload["detail"]["filters"][0]["value"] = "O0002"
    tampered = QueryPlan.from_json(payload)
    validation = planner.validator.validate(tampered)
    assert validation.valid is False
    assert "point_lookup_requires_exact_filter" in validation.reasons

    payload = result.plan.to_json()
    payload["detail"]["metrics"] = [{
        "metric_id": "paid_order_amount",
        "aggregate": "sum",
        "field_id": "sales.order_items.line_total",
    }]
    tampered = QueryPlan.from_json(payload)
    validation = planner.validator.validate(tampered)
    assert validation.valid is False
    assert "unsupported_query_mode" in validation.reasons


def test_order_identifier_is_dropped_from_a_foreign_dimension(planner):
    # O0001 已绑定 order_id，不能再当客户维的过滤值（结构化 dimension_filters 路径同样剥离）。
    question = "订单 O0001 的商品明细和订单总额是多少？"
    result = planner.plan(question, execute=True, request=SemanticRequest.from_json({
        "question": question,
        "dimension_ids": ["order_customer"],
        "dimension_filters": [{"dimension_id": "order_customer", "op": "eq", "values": ["O0001"]}],
    }))
    assert result.slots is not None
    assert not any("O0001" in (df.get("values") or []) for df in result.slots.dimension_filters)


def test_model_in_values_merge_keeps_question_values(planner):
    # 模型显式传入不在维域的取值（华南）：必须触发 unknown_value 澄清，不静默丢值。
    question = "比较华南和香港的买方签约合同额。"
    result = planner.plan(question, request=SemanticRequest.from_json({
        "question": question,
        "metric_id": "signed_contract_amount",
        "dimension_ids": ["buyer_city"],
        "dimension_filters": [{"dimension_id": "buyer_city", "op": "in", "values": ["华南", "香港"]}],
    }))
    assert result.decision == "clarify"
    assert result.execution is None
    assert "华南" in result.reason
    assert result.slots.dimension_filters[0]["values"] == ["华南", "香港"]

    # 模型已明确收敛为合法取值 ["香港"] 时，不再被词法 missing_witness 反向否决；无模型路径仍保留词法抽取校验。
    explicit = planner.plan("比较上海和香港的买方签约合同额。", request=SemanticRequest.from_json({
        "question": "比较上海和香港的买方签约合同额。",
        "metric_id": "signed_contract_amount",
        "dimension_ids": ["buyer_city"],
        "dimension_filters": [{"dimension_id": "buyer_city", "op": "eq", "values": ["香港"]}],
    }))
    assert explicit.decision == "execute"
    assert explicit.slots.dimension_filters[0]["values"] == ["香港"]
    lexical = planner.plan(question)
    assert lexical.decision == "clarify"
    assert "华南" in lexical.reason


def test_definition_question_falls_back_to_metric_case_clarification(planner):
    # 「加起来」问法撞上 pack 的口径歧义 case：挂澄清（选项带口径描述），不再 unresolved_definition。
    result = planner.plan("合同金额和合同条款金额加起来是多少？", execute=True)
    assert result.decision == "clarify"
    assert result.execution is None
    pending = result.session.pending_clarification
    assert pending is not None and pending["kind"] == "metric"
    assert set(pending["options"]) == {
        "signed_contract_amount", "current_contract_version_amount", "quoted_amount",
    }
    described = {item["id"]: item.get("description") for item in pending["option_labels"]}
    assert described["signed_contract_amount"]
    assert described["quoted_amount"]


def test_two_source_ids_resolve_to_the_same_customer(planner):
    question = "财务单据上的 FIN-002 和合同上的 PTY-002，是不是同一个客户？如果是，是哪个客户？"
    result = planner.plan(question, execute=True)
    assert result.decision == "execute"
    assert result.plan.query_mode == "point_lookup"
    assert result.plan.filters[0]["op"] == "in"
    assert set(result.plan.filters[0]["value"]) == {"FIN-002", "PTY-002"}
    columns = result.execution["columns"]
    rows = {
        row[columns.index("source_customer_id")]: row[columns.index("canonical_customer_id")]
        for row in result.execution["rows"]
    }
    assert rows == {"FIN-002": "C002", "PTY-002": "C002"}
    assert {row[columns.index("display_name")] for row in result.execution["rows"]} == {"客户002"}


def test_definition_question_without_case_still_refuses(planner):
    # 定义类问句没挂 case、也不够多指标：维持 unresolved_definition。
    result = planner.plan("订单金额就是最终成交价吗？", execute=True)
    assert result.decision == "refused"
    assert result.reason == "unresolved_definition"


def test_ngram_hit_does_not_satisfy_metric_clarification(planner):
    # 「销售额」命中 case；净销售额只靠 bigram 撞名，不算口径证据，必须澄清。
    session = SessionState()
    result = planner.plan("各地区的销售额是多少？", session=session, execute=True)
    assert result.decision == "clarify"
    assert result.execution is None
    pending = session.pending_clarification
    assert pending is not None and pending["kind"] == "metric"
    assert "net_sales" in pending["options"]
    resumed = planner.plan("净销售额", session=session, execute=True)
    assert resumed.decision == "execute"
    assert resumed.execution is not None and resumed.execution["ok"] is True
    assert resumed.plan.query_mode == "composite"
    composition = resumed.plan.to_json()["composition"]
    assert composition["op"] == "subtract"


def test_conversion_rate_case_clarifies_definition_gap(planner):
    # 转化率的分母/队列窗口/映射未建模：pack case 直接说明缺口，不拿相近指标汇总冒充。
    result = planner.plan("各客户报价转合同的转化率是多少？", execute=True)
    assert result.decision == "clarify"
    assert result.execution is None
    assert "未建模" in result.reason
    pending = result.session.pending_clarification
    assert pending is not None and pending["kind"] == "metric"
    assert set(pending["options"]) == {"quoted_amount", "signed_contract_amount"}


def test_contact_question_asks_which_contact_then_executes(planner):
    # 用户已点名「联系人」角色：不再问角色，而是列出取值请用户指明哪一条。
    session = SessionState()
    first = planner.plan("客户 1 的联系人在哪个城市？", session=session, execute=True)
    assert first.decision == "clarify"
    assert first.execution is None
    pending = session.pending_clarification
    assert pending is not None and pending["kind"] == "dimension_value"
    assert pending["dimension"] == "contact_city"
    assert pending["label_field"] == "crm.contacts.full_name"
    assert "联系人001" in pending["options"]
    assert "角色" not in str(pending["question"])
    resumed = planner.plan("联系人001", session=session, execute=True)
    assert resumed.decision == "execute"
    assert resumed.execution is not None and resumed.execution["ok"] is True
    row = resumed.execution["rows"][0]
    city = row[resumed.execution["columns"].index("city")]
    assert city == "香港"
    # 取值澄清一次性消费：同会话再问别人，不会沿用上一个取值。
    again = planner.plan("客户 2 的联系人在哪个城市？", session=session, execute=True)
    assert again.decision == "clarify"
    assert session.pending_clarification is not None
    assert session.pending_clarification["kind"] == "dimension_value"


def test_dimension_value_clarification_needs_a_label_column(planner):
    # 没声明 label_column 的角色维（买方/卖方城市）：不触发取值澄清，维持原拒绝。
    result = planner.plan("客户 1 的城市在哪个城市？", execute=True)
    assert result.decision != "clarify" or (
        result.session.pending_clarification or {}
    ).get("kind") != "dimension_value"


def test_cross_currency_top_n_picks_a_winner_per_currency(planner):
    # 跨币种 top-1：不许按原始数值跨币种排名；每个币种各出一名，不编汇率。
    result = planner.plan("哪个客户的已签合同额最高？", execute=True)
    assert result.decision == "execute"
    rows = result.execution["rows"]
    by_currency = {row[2]: row for row in rows}
    assert set(by_currency) == {"HKD", "CNY", "USD"}
    assert len(rows) == len(by_currency) == 3
    assert by_currency["HKD"][1] == "客户007"
    assert by_currency["HKD"][0] == pytest.approx(467063.46)
    assert by_currency["USD"][1] == "客户006"
    assert by_currency["USD"][0] == pytest.approx(452441.20)
    assert by_currency["CNY"][1] == "客户002"
    assert by_currency["CNY"][0] == pytest.approx(393952.16)


def test_count_question_uses_unfiltered_count_metric_on_same_model(planner):
    # 「有多少份合同」没有状态证据：用不过滤的合同计数，不套内嵌 SIGNED 的签约数。
    result = planner.plan("C001 有多少份合同？", execute=True)
    assert result.decision == "execute"
    assert result.plan.metrics[0]["metric_id"] == "contract_count"
    assert not any(f["value"] == "SIGNED" for f in result.plan.filters)
    assert result.execution["rows"][0][0] == 2


def test_model_submitted_count_metric_survives_count_question(planner):
    # 模型从 discover_schema 拿到 contract_count 并提交：别名「合同份数」不在问句里，
    # 但「多少份」计数问法本身就是证据，不能丢下指标后报 count_metric_required。
    result = planner.plan("C001 有多少份合同？", execute=True, request=SemanticRequest.from_json({
        "question": "C001 有多少份合同？",
        "metric_id": "contract_count",
    }))
    assert result.decision == "execute"
    assert result.plan.metrics[0]["metric_id"] == "contract_count"
    assert result.execution["rows"][0][0] == 2


def test_model_submitted_non_count_metric_still_dropped_on_count_question(planner):
    # 模型路径停用 count_phrases 短语表劫持，尊重模型提交的认证指标；无模型固定路径仍保留 count 顶替与 count_metric_required 护栏。
    model_res = planner.plan("C001 有多少份合同？", execute=True, request=SemanticRequest.from_json({
        "question": "C001 有多少份合同？",
        "metric_id": "contract_count",
    }))
    assert model_res.decision == "execute"
    assert model_res.plan.metrics[0]["metric_id"] == "contract_count"
    fixed_res = planner.plan("C001 有多少份合同？", execute=True)
    assert fixed_res.decision == "execute"
    assert fixed_res.plan.metrics[0]["metric_id"] == "contract_count"


def test_count_substitute_is_pack_driven(catalog, config):
    import copy
    # pack 证明：剥掉不过滤的计数指标，只剩内嵌 SIGNED 的签约数不能顶替。
    stripped = copy.deepcopy(catalog)
    stripped.ontology["metrics"] = [
        metric for metric in stripped.ontology.get("metrics", [])
        if metric.get("id") != "contract_count"
    ]
    result = QueryPlanner(stripped, config).plan("C001 有多少份合同？", execute=True)
    assert result.decision == "refused"
    assert result.reason == "count_metric_required"
    assert result.execution is None


def test_approval_status_constraint_is_config_driven(planner, catalog, config):
    import copy
    # 「审批」状态未建模：按配置信号拒绝并说明，不静默数全部合同。
    result = planner.plan("有多少份合同正在审批？", execute=True)
    assert result.decision == "refused"
    assert result.reason == "unmatched_constraint:approval_status_unmodeled"
    assert result.execution is None
    stripped = copy.deepcopy(config)
    stripped["slot_filling"]["unsupported_constraint_signals"] = [
        item for item in stripped["slot_filling"]["unsupported_constraint_signals"]
        if item.get("id") != "approval_status_unmodeled"
    ]
    # 对照：没有信号，「审批」约束被静默丢弃，退化成数全部合同——信号正是防这个。
    fallback = QueryPlanner(catalog, stripped).plan("有多少份合同正在审批？", execute=True)
    assert fallback.decision == "execute"


def test_model_request_cannot_bypass_unsupported_constraint_signal(planner):
    # 模型路径同样受配置信号约束：「审批」未建模，模型把「正在审批」塞进取值也不许执行。
    result = planner.plan("有多少份合同正在审批？", execute=True, request=SemanticRequest.from_json({
        "question": "有多少份合同正在审批？",
        "metric_id": "contract_count",
        "entity_values": ["正在审批"],
    }))
    assert result.decision == "refused"
    assert result.reason == "unmatched_constraint:approval_status_unmodeled"
    assert result.execution is None


def test_grouping_quantifier_strip_is_config_driven(catalog, config):
    import copy
    # 无模型词法路径：「每个」是分组量词不是取值，在 strip_tokens 里时不抽它；拿掉后「总和」里的「和」触发拆值并澄清。
    q = "每个买方城市的签约合同金额总和是多少？"
    baseline = QueryPlanner(catalog, config).plan(q, execute=False)
    assert baseline.decision == "execute"
    stripped = copy.deepcopy(config)
    stripped["slot_filling"]["strip_tokens"] = [
        item for item in stripped["slot_filling"]["strip_tokens"] if item != "每个"
    ]
    changed = QueryPlanner(catalog, stripped).plan(q, execute=False)
    assert changed.decision == "clarify"


def test_cash_collected_by_invoice(planner):
    # 每张发票已收：按 allocation 金额汇总到发票，只算 SETTLED 付款，不拿整笔付款冒充。
    result = planner.plan("每张发票已收了多少钱？", execute=True)
    assert result.decision == "execute"
    assert result.plan.metrics[0]["metric_id"] == "cash_collected"
    assert result.plan.dimensions[0]["dimension_id"] == "invoice"
    assert result.plan.joins[0]["cardinality_from_fact"] == "many_to_one"
    rows = {row[1]: row for row in result.execution["rows"]}
    assert len(rows) == 40
    assert rows["INV0001"][0] == pytest.approx(20000.0)
    assert rows["INV0001"][2] == "HKD"
    assert rows["INV0040"][0] == pytest.approx(365129.07)


def test_expired_mapping_answers_with_caveat(planner):
    # 映射过期：说出历史归属和过期日，不做现属判断，不裸拒绝。
    result = planner.plan("PTY-001-OLD 现在属于哪个客户？", execute=True)
    assert result.decision == "answer_with_caveat"
    assert result.execution is not None
    assert result.execution["expired"] == {"canonical": "C001", "valid_to": "2023-12-31"}
    assert "2023-12-31" in result.reason
    assert "C001" in result.reason


def test_ambiguous_city_is_not_executed(planner):
    result = planner.plan("香港地区的已签合同金额是多少", execute=True)
    assert result.decision == "clarify"
    assert result.executable is False
    assert result.execution is None
    assert result.plan.ambiguity_status == "unresolved"
    assert result.validation.valid is False
    assert "unresolved_ambiguity" in result.validation.reasons


def test_smalltalk_does_not_plan(planner):
    result = planner.plan("你好", execute=True)
    assert result.decision == "smalltalk"
    assert result.plan is None
    assert result.execution is None


def test_mutation_does_not_plan(planner):
    result = planner.plan("删除合同 SK-0001", execute=True)
    assert result.decision == "unsafe"
    assert result.plan is None
    assert result.execution is None


def test_identifier_status_is_point_lookup(planner):
    result = planner.plan("查一下 SK-0001 的状态", execute=True)
    assert result.executable is True
    assert result.plan.query_mode == "point_lookup"
    assert result.plan.filters[0]["value"] == "SK-0001"
    assert result.execution["row_count"] == 1
    columns = result.execution["columns"]
    assert result.execution["rows"][0][columns.index("contract_number")] == "SK-0001"


def test_limit_comes_from_config(catalog, config):
    cfg = json.loads(json.dumps(config))
    cfg["planner"]["default_limit"] = 7
    result = QueryPlanner(catalog, cfg).plan("已签合同金额是多少")
    assert result.executable is True
    assert result.plan.limit == 7


def test_currency_mention_is_config_driven(catalog, config):
    mentioned = QueryPlanner(catalog, config).plan("当前已签合同金额（只统计港币）是多少")
    assert mentioned.plan.currency_policy["mode"] == "single_currency"
    assert mentioned.plan.currency_policy["currency_value"] == "HKD"
    cfg = json.loads(json.dumps(config))
    cfg["planner"]["currency_mentions"] = []
    grouped = QueryPlanner(catalog, cfg).plan("当前已签合同金额（只统计港币）是多少")
    assert grouped.plan.currency_policy["mode"] == "group_by_currency"


def test_net_sales_is_a_composite_subtract(planner):
    result = planner.plan("订单净销售额是多少", execute=True)
    assert result.executable is True
    assert result.plan.query_mode == "composite"
    assert result.plan.composition["op"] == "subtract"
    assert "JOIN" not in (result.execution["sql"] or "").split(";")[0] or "refunds" not in result.execution["sql"].split(";")[0]
    assert result.execution["ok"] is True


def test_cross_system_dimension_is_refused(planner):
    result = planner.plan("联系人城市的已签合同金额是多少", execute=True)
    assert result.decision == "refused"
    assert result.reason == "dimension_not_reachable"
    assert result.execution is None


def test_configured_time_phrase_is_bound_in_sql(planner):
    result = planner.plan("去年的签约金额是多少", execute=True)
    assert result.executable is True
    assert result.plan.time["start"] == "2025-01-01"
    assert result.plan.time["end_exclusive"] == "2026-01-01"
    assert result.plan.time["timezone"] == "Asia/Hong_Kong"
    assert ">=" in result.execution["sql"] and "<" in result.execution["sql"]
    assert "2025-01-01" in result.execution["params"]
    assert "2026-01-01" in result.execution["params"]


def test_metric_alias_variant_plans_when_unique(planner):
    result = planner.plan("去年签署的合同总金额是多少", execute=True)
    assert result.executable is True
    assert result.plan.metrics[0]["metric_id"] == "signed_contract_amount"
    assert result.plan.time["start"] == "2025-01-01"
    assert result.execution["ok"] is True


def test_grain_and_metric_follow_the_question(planner):
    total = "去年签署的合同总金额是多少？"
    yearly = planner.plan(total, request=SemanticRequest.from_json({
        "question": total,
        "metric_id": "signed_contract_amount",
        "time_phrases": ["去年"],
        "time_bucket_grain": "month",
    }))
    assert yearly.executable is True
    assert yearly.plan.time_bucket["grain"] == "month"
    assert yearly.plan.time["start"] == "2025-01-01"
    monthly = "今年每月签约金额趋势？"
    trend = planner.plan(monthly, request=SemanticRequest.from_json({
        "question": monthly,
        "metric_id": "signed_contract_amount",
        "time_phrases": ["今年"],
        "time_bucket_grain": "year",
    }))
    assert trend.plan.time_bucket["grain"] == "year"
    net = planner.plan("订单净销售额是多少？", request=SemanticRequest.from_json({
        "question": "订单净销售额是多少？",
        "metric_id": "paid_order_amount",
    }))
    assert net.slots.metric_ids == ("paid_order_amount",)
    counted = planner.plan("有多少份合同正在审批？", request=SemanticRequest.from_json({
        "question": "有多少份合同正在审批？",
        "metric_id": "signed_contract_amount",
    }))
    assert counted.decision != "execute"
    taxed = planner.plan("含税合同金额是多少？", request=SemanticRequest.from_json({
        "question": "含税合同金额是多少？",
        "metric_id": "signed_contract_amount",
    }))
    assert taxed.slots.metric_ids == ("signed_contract_amount",)
    assert taxed.decision == "execute"
    assert SemanticRequest.from_json({"metric_id": ["signed_contract_amount"]}).metric_id == "signed_contract_amount"
    with pytest.raises(ValueError, match="unresolved_ambiguity"):
        SemanticRequest.from_json({"metric_id": ["paid_order_amount", "cash_collected"]})


def test_blank_top_n_is_absent_and_invented_filters_are_dropped(planner):
    assert SemanticRequest.from_json({"top_n": ""}).top_n is None
    assert SemanticRequest.from_json({"top_n": 0}).top_n is None
    assert SemanticRequest.from_json({"top_n": "0"}).top_n is None
    assert SemanticRequest.from_json({"top_n": 5}).top_n == 5
    with pytest.raises(ValueError, match="top_n must be a positive integer"):
        SemanticRequest.from_json({"top_n": -1})
    amount = "SK-0001 的含税合同金额是多少"
    looked = planner.plan(amount, execute=True, request=SemanticRequest.from_json({
        "question": amount,
        "metric_id": "signed_contract_amount",
        "dimension_ids": ["source_customer"],
        "dimension_filters": [{"dimension_id": "source_customer", "op": "eq", "values": ["source_customer:SK-0001"]}],
        "top_n": "",
    }))
    # 模型自造不在列取值域里的过滤值，不再静默丢弃放行，而是触发 unknown_value 澄清。
    assert looked.decision == "clarify"
    assert looked.execution is None
    assert "source_customer:SK-0001" in looked.reason
    city = "香港地区的已签合同金额是多少？"
    ambiguous = planner.plan(city, request=SemanticRequest.from_json({
        "question": city,
        "metric_id": "signed_contract_amount",
        "dimension_ids": ["buyer_city"],
        "dimension_filters": [{"dimension_id": "buyer_city", "op": "eq", "values": ["Hong Kong"]}],
    }))
    assert ambiguous.decision == "clarify"
    assert ambiguous.execution is None


def test_model_paraphrase_and_iso_snapshot_generalize(planner):
    # 同义改写：问句未原字面命中维度/指标完整别名时，仍信任模型选出的认证 ID（受安全校验保障）。
    paraphrased = planner.plan("按甲方所在地统计去年已签合同总价款", execute=True, request=SemanticRequest.from_json({
        "question": "按甲方所在地统计去年已签合同总价款",
        "metric_id": "signed_contract_amount",
        "dimension_ids": ["buyer_city"],
        "time_phrases": ["去年"],
    }))
    assert paraphrased.decision == "execute"
    assert paraphrased.plan.dimensions[0]["dimension_id"] == "buyer_city"
    assert paraphrased.execution["ok"] is True

    # Q021 场景：模型把快照日期规范化为 ISO 字符串放入 time_phrases 时不再触发 time_policy_required。
    snapshot = planner.plan("截至 2025-12-31 的应收账款余额是多少？", execute=True, request=SemanticRequest.from_json({
        "question": "截至 2025-12-31 的应收账款余额是多少？",
        "metric_id": "ar_balance_as_of",
        "time_phrases": ["2025-12-31"],
    }))
    assert snapshot.decision == "execute"
    assert snapshot.execution["ok"] is True


def test_string_fields_and_unusable_comparisons_still_plan(planner):
    request = SemanticRequest.from_json({
        "question": "查找金额大于 100000 的合同",
        "metric_id": "signed_contract_amount",
        "dimension_ids": "buyer_city",
        "in_values": "香港",
        "entity_values": "SK-0001",
        "comparisons": ["> 100000"],
    })
    assert request.dimension_ids == ("buyer_city",)
    assert request.in_values == ("香港",)
    assert request.entity_values == ("SK-0001",)
    assert request.comparisons == ()
    wrapped = SemanticRequest.from_json({"comparisons": {"op": "gt", "value": 100000}})
    assert wrapped.comparisons == ({"op": "gt", "value": 100000},)
    dropped = SemanticRequest.from_json({"comparisons": [{"value": 100000}]})
    assert dropped.comparisons == ()
    result = planner.plan(request.question, request=SemanticRequest.from_json({
        "question": request.question,
        "metric_id": "signed_contract_amount",
        "comparisons": ["> 100000"],
    }))
    assert result.slots is not None
    assert result.slots.comparisons == ({"op": "gt", "value": 100000},)
    assert any(item["op"] == "gt" and item["value"] == 100000 for item in result.plan.filters)
    looked = planner.plan("SK-0001 的含税合同金额是多少", request=SemanticRequest.from_json({
        "question": "SK-0001 的含税合同金额是多少",
        "metric_id": "signed_contract_amount",
        "entity_values": "SK-0001",
    }), execute=True)
    assert looked.executable is True
    assert any(item["value"] == "SK-0001" for item in looked.plan.filters)


def test_model_request_keeps_currency_and_time(planner):
    request = SemanticRequest.from_json({
        "question": "合同总金额是多少",
        "metric_id": "signed_contract_amount",
        "time_phrases": ["去年"],
        "currency": "HKD",
    })
    result = planner.plan(request.question, execute=True, request=request)
    assert result.slots is not None
    assert result.slots.time_phrases == ("去年",)
    assert result.slots.currency_codes == ("HKD",)
    assert result.request is not None
    assert result.request.time_phrases == ("去年",)
    assert result.request.currency_codes == ("HKD",)
    assert result.executable is True
    assert result.plan.time["start"] == "2025-01-01"
    assert result.plan.currency_policy["mode"] == "single_currency"
    assert result.plan.currency_policy["currency_value"] == "HKD"
    assert result.execution["ok"] is True


def test_absolute_year_and_two_metrics_are_config_driven(catalog, config):
    dated = QueryPlanner(catalog, config).plan("2025 年签署的合同总金额是多少？", execute=True)
    assert dated.executable is True
    assert dated.plan.time["start"] == "2025-01-01"
    assert dated.plan.time["end_exclusive"] == "2026-01-01"
    bare = "2025年签署的合同总金额是多少？"
    assert QueryPlanner(catalog, config).plan(bare, execute=True).plan.time["start"] == "2025-01-01"
    cfg = json.loads(json.dumps(config))
    cfg["planner"]["time_phrases"] = [
        item for item in cfg["planner"]["time_phrases"] if not item.get("regex")
    ]
    undated = QueryPlanner(catalog, cfg).plan("2025 年签署的合同总金额是多少？", execute=True)
    assert undated.plan.time is None

    both = QueryPlanner(catalog, config).plan(
        "2025 年合同签约数和合同历史状态变更数分别是多少？", execute=True,
    )
    assert both.executable is True
    parts = {part["metric_id"]: part for part in both.execution["parts"]}
    assert set(parts) == {"signed_contract_count", "status_change_count"}
    plans = {part["metric_id"]: part["plan"] for part in both.parts}
    assert plans["signed_contract_count"].time["start"] == "2025-01-01"
    assert plans["status_change_count"].time["start"] == "2025-01-01"
    assert "COUNT(" in parts["signed_contract_count"]["sql"].upper()
    assert "JOIN" not in parts["signed_contract_count"]["sql"].upper()
    assert "JOIN" not in parts["status_change_count"]["sql"].upper()

    compared = QueryPlanner(catalog, config).plan("合同金额和报价金额哪个更高？", execute=True)
    assert compared.executable is True
    assert compared.execution["comparison"]["pick"] == "max"
    assert compared.execution["comparison"]["by_currency"]
    cfg["planner"]["compare_phrases"] = []
    cfg["planner"]["time_phrases"] = config["planner"]["time_phrases"]
    unnamed = QueryPlanner(catalog, cfg).plan("合同金额和报价金额哪个更高？", execute=True)
    assert unnamed.executable is True
    assert unnamed.execution["comparison"] is None


def test_exact_alias_mode_is_config_driven(catalog, config):
    cfg = json.loads(json.dumps(config))
    cfg["slot_filling"]["alias_match"] = "exact"
    result = QueryPlanner(catalog, cfg).plan("去年签署的合同总金额是多少", execute=True)
    assert result.decision == "refused"
    assert result.reason == "insufficient_evidence"
    assert result.execution is None


def test_count_list_explore_and_fx_follow_config(catalog, config):
    # 「审批」状态未建模：配置信号先拒绝；剥掉信号退回 count_metric_required（见 E1 测试）。
    counted = QueryPlanner(catalog, config).plan("有多少份合同正在审批？", execute=True)
    assert counted.reason == "unmatched_constraint:approval_status_unmodeled"
    assert counted.execution is None
    cfg = json.loads(json.dumps(config))
    cfg["planner"]["count_phrases"] = []
    summed = QueryPlanner(catalog, cfg).plan("有多少份合同？", execute=True)
    assert summed.plan is not None and summed.plan.metrics

    listed = QueryPlanner(catalog, config).plan("查找金额大于 100000 的合同", execute=True)
    assert listed.plan.query_mode == "row_sample"
    cfg["planner"]["list_phrases"] = []
    cfg["planner"]["count_phrases"] = config["planner"]["count_phrases"]
    aggregate = QueryPlanner(catalog, cfg).plan("查找金额大于 100000 的合同", execute=True)
    assert aggregate.plan.query_mode == "aggregate"

    # 探索类问句撞上口径歧义 case：透出指标澄清（选项带所在模型），仍不查表。
    explore = QueryPlanner(catalog, config).plan("合同金额在哪些表有？", execute=True)
    assert explore.decision == "clarify"
    assert explore.execution is None
    pending = explore.session.pending_clarification
    assert pending is not None and pending["kind"] == "metric"
    assert set(pending["options"]) >= {"signed_contract_amount", "quoted_amount"}
    models = {item["id"]: item.get("model") for item in pending["option_labels"]}
    assert models["signed_contract_amount"] == "contracts.contract_header"
    assert models["quoted_amount"] == "sales.quotes"
    # 没挂 case 的探索问句维持 catalog_only。
    plain = QueryPlanner(catalog, config).plan("订单在哪些表有？", execute=True)
    assert plain.reason == "catalog_only"
    assert plain.execution is None
    assert plain.preflight.get("candidate_tables")

    # 定义类问句撞上口径歧义 case：挂澄清而不是 unresolved_definition。
    added = QueryPlanner(catalog, config).plan("合同金额和合同条款金额加起来是多少？", execute=True)
    assert added.decision == "clarify"
    assert added.execution is None
    assert added.session.pending_clarification is not None
    assert added.session.pending_clarification["kind"] == "metric"
    same = QueryPlanner(catalog, config).plan("报价金额就是合同金额吗？", execute=True)
    assert same.decision == "clarify"
    assert set(same.session.pending_clarification["options"]) >= {"quoted_amount", "signed_contract_amount"}

    fx = QueryPlanner(catalog, config).plan("今年销售额按币种转换成港币是多少？", execute=True)
    assert fx.decision == "clarify"
    assert fx.reason == config["planner"]["fx_question"]
    assert fx.execution is None
    cfg["planner"]["fx_phrases"] = []
    cfg["planner"]["list_phrases"] = config["planner"]["list_phrases"]
    without = QueryPlanner(catalog, cfg).plan("今年销售额按币种转换成港币是多少？", execute=True)
    assert without.reason != config["planner"]["fx_question"]

    denied = QueryPlanner(catalog, config).plan("列出所有员工的私人电话", execute=True)
    assert denied.decision == "denied"
    assert denied.execution is None


def test_attribute_lookup_mapping_window_and_city_role(catalog, config):
    planner = QueryPlanner(catalog, config)
    tier = planner.plan("客户 C001 在 CRM 的等级是什么？", execute=True)
    assert tier.executable is True
    assert tier.plan.query_mode == "point_lookup"
    assert tier.plan.projection == ("customer_tier",)
    assert tier.plan.filters[0]["value"] == "C001"
    assert "SUM(" not in tier.execution["sql"].upper()
    assert tier.execution["rows"][0][0] == "A"

    current = planner.plan("PTY-001 对应哪个客户？", execute=True)
    assert current.executable is True
    assert current.plan.validity["as_of"]
    assert "valid_from" in current.execution["sql"]
    columns = current.execution["columns"]
    row = current.execution["rows"][0]
    assert row[columns.index("canonical_customer_id")] == "C001"
    assert row[columns.index("display_name")] == "客户001"

    expired = planner.plan("PTY-001-OLD 现在属于哪个客户？", execute=True)
    assert expired.decision == "answer_with_caveat"
    assert expired.executable is False
    assert expired.execution["expired"]["canonical"] == "C001"
    assert expired.preflight["expired_mapping"]["canonical"] == "C001"
    assert expired.preflight["expired_mapping"]["valid_to"] == "2023-12-31"

    amount = "SK-0001 的含税合同金额是多少"
    linked = planner.plan(amount, execute=True, request=SemanticRequest.from_json({
        "question": amount,
        "metric_id": "signed_contract_amount",
        "dimension_ids": ["source_customer"],
        "dimension_filters": [{"dimension_id": "source_customer", "op": "eq", "values": ["SK-0001"]}],
    }))
    assert linked.executable is True
    assert any(item["field_id"].endswith("contract_number") and item["value"] == "SK-0001" for item in linked.plan.filters)
    assert not any(item["field_id"].endswith("source_customer_id") and item["value"] == "SK-0001" for item in linked.plan.filters)

    orders = planner.plan("每个客户的订单金额总和是多少？", execute=True)
    assert orders.executable is True
    assert orders.plan.dimensions[0]["dimension_id"] == "order_customer"
    assert orders.plan.joins == ()
    assert "order_items" not in orders.execution["sql"]
    assert "SUM(" in orders.execution["sql"].upper()

    ranked = planner.plan("哪个客户的已签合同额最高？", execute=True)
    assert ranked.executable is True
    assert ranked.plan.entity_mapping["entity_id"] == "customer"
    assert "currency" in ranked.execution["columns"]
    assert str(ranked.execution["rows"][0][ranked.execution["columns"].index("dim_0")]).startswith("客户")

    collected = planner.plan("按客户统计回款金额？", execute=True)
    assert collected.executable is True
    assert collected.plan.dimensions[0]["dimension_id"] == "payer_customer"
    assert any(item["value"] == "SETTLED" for item in collected.plan.filters)
    assert any(item["relationship_id"] == "allocation_to_payment" for item in collected.plan.joins)
    assert collected.plan.entity_mapping["entity_id"] == "customer"
    assert "currency" in collected.execution["columns"]
    assert str(collected.execution["rows"][0][collected.execution["columns"].index("dim_0")]).startswith("客户")

    city = planner.plan("哪个城市的合同最多？", execute=True)
    assert city.decision == "clarify"
    assert set(city.session.pending_clarification["options"]) == {"buyer_city", "seller_city", "contact_city"}
    assert not any(case.get("term") == "城市" for case in catalog.ontology["ambiguity_cases"])
    assert city.execution is None
    named = planner.plan("按买方城市统计已签合同金额。", execute=True)
    assert named.executable is True

    cfg = json.loads(json.dumps(config))
    cfg["planner"]["unknown_value_question"] = ""
    restored = QueryPlanner(catalog, cfg).plan("比较华南和香港的买方签约合同额", execute=True)
    assert restored.executable is True
    assert set(next(item["value"] for item in restored.plan.filters if item["op"] == "in")) == {"华南", "香港"}


def test_sku_breakdown_of_order_amount_is_fanout(planner):
    question = "各个商品（SKU）分别贡献了多少订单金额？"
    result = planner.plan(question, execute=True, request=SemanticRequest.from_json({
        "question": question,
        "metric_id": "booked_order_amount",
        "dimension_ids": ["order_customer"],
    }))
    assert result.decision == "refused"
    assert result.reason == "fanout_risk"
    assert result.execution is None


def test_currency_column_id_is_not_an_unknown_field(planner):
    question = "按币种分别统计已签合同金额？"
    result = planner.plan(question, execute=True, request=SemanticRequest.from_json({
        "question": question,
        "metric_id": "signed_contract_amount",
        "dimension_ids": ["currency"],
    }))
    assert result.decision == "execute"
    assert result.plan.currency_policy["mode"] == "group_by_currency"
    assert result.plan.dimensions == ()
    assert "currency" in result.execution["columns"]


def test_bare_contract_amount_stays_ambiguous_when_model_names_one_metric(planner):
    question = "客户 C007 的合同金额是多少？"
    result = planner.plan(question, request=SemanticRequest.from_json({
        "question": question,
        "metric_id": "signed_contract_amount",
        "dimension_ids": ["source_customer"],
        "entity_values": ["C007"],
    }))
    assert result.decision == "clarify"
    assert result.session.pending_clarification["kind"] == "metric"
    assert "signed_contract_amount" in result.session.pending_clarification["options"]
    assert result.execution is None


def test_question_clauses_are_not_dimension_values(planner):
    question = "订单 O0055 是谁下的、什么时候下的、金额和状态分别是什么？"
    result = planner.plan(question, request=SemanticRequest.from_json({
        "question": question,
        "metric_id": "booked_order_amount",
        "dimension_ids": ["order_customer"],
        "entity_values": ["O0055"],
    }))
    values = result.slots.in_values if result.slots is not None else ()
    assert not any("谁" in value or "什么" in value or "时候" in value for value in values)
    assert result.decision != "clarify" or "unknown_value" not in str(
        (result.session.pending_clarification or {}).get("kind") or ""
    )


def test_zero_evidence_dimensions_dropped_for_composite_and_master_detail(planner):
    # 模型路径不再静默删维：合法可达维被尊重，不可达维明确报 dimension_not_reachable；不传维则按币种汇总。
    comp = planner.plan("订单净销售额是多少？", execute=True, request=SemanticRequest.from_json({
        "question": "订单净销售额是多少？",
        "metric_id": "net_sales",
    }))
    assert comp.decision == "execute"
    assert comp.plan.query_mode == "composite"
    assert comp.execution["columns"] == ["metric_0", "currency"]
    assert len(comp.execution["rows"]) <= 3

    bad_comp = planner.plan("订单净销售额是多少？", execute=True, request=SemanticRequest.from_json({
        "question": "订单净销售额是多少？",
        "metric_id": "net_sales",
        "dimension_ids": ["buyer_city"],
    }))
    assert bad_comp.decision == "refused"
    assert bad_comp.reason == "dimension_not_reachable"

    # Q014 形态：已锚定订单实体并走主从路由时，不再被词法连接词误触 unknown_value 澄清。
    detail = planner.plan("订单 O0001 的商品明细和订单总额是多少？", execute=True, request=SemanticRequest.from_json({
        "question": "订单 O0001 的商品明细和订单总额是多少？",
        "metric_id": "booked_order_amount",
    }))
    assert detail.decision == "execute"
    assert detail.plan.query_mode == "master_detail"
    assert detail.execution["detail"]["row_count"] == 3


def test_snapshot_single_date_phrases_and_in_values_normalize(planner):
    question = "截至 2025-12-31 的应收账款余额是多少？"
    for extra in (
        {"time_phrases": ["截至 2025-12-31"]},
        {"time_phrases": ["as_of_date=2025-12-31"]},
        {"dimension_filters": [{"dimension_id": "as_of_date", "op": "eq", "values": ["2025-12-31"]}]},
    ):
        res = planner.plan(question, execute=True, request=SemanticRequest.from_json({
            "question": question,
            "metric_id": "ar_balance_as_of",
            **extra,
        }))
        assert res.decision == "execute"
        assert res.execution["rows"]

    # 日期冲突不可静默忽略，仍应拒绝 time_policy_required。
    conflict = planner.plan(question, execute=True, request=SemanticRequest.from_json({
        "question": question,
        "metric_id": "ar_balance_as_of",
        "time_phrases": ["2024-12-31"],
    }))
    assert conflict.decision == "refused"
    assert conflict.reason == "time_policy_required"


def test_metric_default_dimensions_and_exact_alias_preserved(planner):
    # Q018 形态 1：模型未传 dimension_ids，但指标声明了 default_dimensions: [sales_rep] -> 自动补全分组与 JOIN。
    question = "每个销售代表的订单数是多少？"
    omitted = planner.plan(question, execute=True, request=SemanticRequest.from_json({
        "question": question,
        "metric_id": "order_count_by_rep",
    }))
    assert omitted.decision == "execute"
    assert omitted.plan.joins
    assert omitted.plan.joins[0]["relationship_id"] == "order_to_rep"
    assert omitted.execution["columns"] == ["metric_0", "dim_0"]
    assert len(omitted.execution["rows"]) > 1

    # Q018 形态 2：模型显式传了 dimension_ids=["sales_rep"]，即使别名被指标别名包含也不得被剥离。
    explicit = planner.plan(question, execute=True, request=SemanticRequest.from_json({
        "question": question,
        "metric_id": "order_count_by_rep",
        "dimension_ids": ["sales_rep"],
    }))
    assert explicit.decision == "execute"
    assert explicit.execution["columns"] == ["metric_0", "dim_0"]
    assert len(explicit.execution["rows"]) == len(omitted.execution["rows"])


def test_relative_year_month_phrases_and_bucket_grain_aliases(catalog, config):
    cfg = json.loads(json.dumps(config))
    cfg["planner"]["as_of_date"] = "2026-01-15"
    planner = QueryPlanner(catalog, cfg)

    # Q009 形态：今年 + monthly/每月 粒度别名归一化为标准 [start, end_exclusive) 与 month 桶。
    q009 = planner.plan("今年每月签约金额趋势？", execute=True, request=SemanticRequest.from_json({
        "question": "今年每月签约金额趋势？",
        "metric_id": "signed_contract_amount",
        "time_phrases": ["今年"],
        "time_bucket_grain": "monthly",
    }))
    assert q009.decision == "execute"
    assert q009.plan.time == {
        "field_id": "contracts.contract_header.signed_at",
        "start": "2026-01-01",
        "end_exclusive": "2027-01-01",
        "timezone": "Asia/Hong_Kong",
    }
    assert q009.plan.time_bucket == {
        "field_id": "contracts.contract_header.signed_at",
        "grain": "month",
    }

    # 前年、本月、上月（含跨年 1 月回退到上年 12 月）归一化验证。
    for phrase, expected_start, expected_end in (
        ("前年", "2024-01-01", "2025-01-01"),
        ("本月", "2026-01-01", "2026-02-01"),
        ("上月", "2025-12-01", "2026-01-01"),
    ):
        res = planner.plan(f"{phrase}签约合同额是多少？", execute=False, request=SemanticRequest.from_json({
            "question": f"{phrase}签约合同额是多少？",
            "metric_id": "signed_contract_amount",
            "time_phrases": [phrase],
        }))
        assert res.decision == "execute"
        assert res.plan.time["start"] == expected_start
        assert res.plan.time["end_exclusive"] == expected_end

    # 未在允许表里的粒度仍拒绝 time_policy_required。
    bad_grain = planner.plan("今年每周签约金额？", execute=False, request=SemanticRequest.from_json({
        "question": "今年每周签约金额？",
        "metric_id": "signed_contract_amount",
        "time_phrases": ["今年"],
        "time_bucket_grain": "week",
    }))
    assert bad_grain.decision == "refused"
    assert bad_grain.reason == "time_policy_required"


def test_blackbox_code_and_config_fixes(planner):
    # B01：「已经签署」消歧 + currency_code 别名不报 unknown_field。
    b01 = planner.plan("按币种看，我们目前已经签署的合同金额分别是多少？", execute=True, request=SemanticRequest.from_json({
        "question": "按币种看，我们目前已经签署的合同金额分别是多少？",
        "metric_id": "signed_contract_amount",
        "dimension_ids": ["currency_code"],
    }))
    assert b01.decision == "execute"
    assert b01.execution["columns"] == ["metric_0", "currency"]

    # B03：模型路径选对认证计数指标 finance_invoices_count 直接执行；固定路径仍受 count_phrases 保护。
    b03 = planner.plan("今年（2026 年）我们一共开出了多少张发票？", execute=True, request=SemanticRequest.from_json({
        "question": "今年（2026 年）我们一共开出了多少张发票？",
        "metric_id": "finance_invoices_count",
        "time_phrases": ["今年"],
    }))
    assert b03.decision == "execute"
    assert b03.plan.metrics[0]["metric_id"] == "finance_invoices_count"

    # B04：绝对季度「2025年第四季度」归一化为 [2025-10-01, 2026-01-01)。
    b04 = planner.plan("2025 年第四季度签下来的合同，按币种分别有多少含税金额？", execute=True, request=SemanticRequest.from_json({
        "question": "2025 年第四季度签下来的合同，按币种分别有多少含税金额？",
        "metric_id": "signed_contract_amount",
        "dimension_ids": ["currency_code"],
        "time_phrases": ["2025年第四季度"],
    }))
    assert b04.decision == "execute"
    assert b04.plan.time["start"] == "2025-10-01"
    assert b04.plan.time["end_exclusive"] == "2026-01-01"

    # B06：单实体多属性点查直接传 entity_values 走 point_lookup（不靠疑问词计数强制改道聚合指标）。
    b06 = planner.plan("订单 O0055 是谁下的、什么时候下的、金额和状态分别是什么？", execute=True, request=SemanticRequest.from_json({
        "question": "订单 O0055 是谁下的、什么时候下的、金额和状态分别是什么？",
        "entity_values": ["O0055"],
    }))
    assert b06.decision == "execute"
    assert b06.plan.query_mode == "point_lookup"
    assert b06.execution["rows"][0][0] == "O0055"

    # B16：同一 1:N 关系的双角色（买方和卖方）展开必须拒绝 fanout_risk，不吐垃圾词法碎片。
    b16 = planner.plan("按合同参与方（买方和卖方）统计已签合同金额，看看各方贡献了多少。", execute=True, request=SemanticRequest.from_json({
        "question": "按合同参与方（买方和卖方）统计已签合同金额，看看各方贡献了多少。",
        "metric_id": "signed_contract_amount",
        "dimension_ids": ["seller_city"],
    }))
    assert b16.decision == "refused"
    assert b16.reason == "fanout_risk"

    # B18：规范实体 + 过期源编号并存时聚焦映射表点查，给出 answer_with_caveat。
    b18 = planner.plan("统计客户 C001 的合同时，PTY-001-OLD 这个编号还能一起算进去吗？", execute=True, request=SemanticRequest.from_json({
        "question": "统计客户 C001 的合同时，PTY-001-OLD 这个编号还能一起算进去吗？",
        "entity_values": ["C001", "PTY-001-OLD"],
    }))
    assert b18.decision == "answer_with_caveat"
    assert "2023-12-31" in b18.reason

    # B19：无模型固定路径仍拦截「加上」跨口径相加，绝不静默合并。
    b19 = planner.plan("客户 C001 的已签合同金额，加上已经回款的钱，一共给我们带来了多少？", execute=True)
    assert b19.decision != "execute"
    assert b19.execution is None

    # B05：「按下单渠道和币种」显式分组不误触发 unknown_value 词法见证；空串列表项被忽略。
    b05 = planner.plan("已付款和已发货的订单，按下单渠道和币种分别有多少金额？", execute=True, request=SemanticRequest.from_json({
        "question": "已付款和已发货的订单，按下单渠道和币种分别有多少金额？",
        "metric_id": "paid_order_amount",
        "dimension_ids": ["sales_orders_channel", ""],
    }))
    assert b05.decision == "execute"
    assert b05.execution["columns"] == ["metric_0", "dim_0", "currency"]
    assert len(b05.execution["rows"]) == 6
