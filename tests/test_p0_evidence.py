import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from enterprise_data_agent.agent import DataAgent, FakeModel, ToolChoice
from enterprise_data_agent.agent.postprocess import check_answer_grounding
from enterprise_data_agent.catalog import Catalog, load_pack
from enterprise_data_agent.eval.golden_eval import _score_evidence, evaluate_golden_cases
from enterprise_data_agent.plan import QueryPlanner, SemanticRequest, SessionState
from enterprise_data_agent.plan.slots import explicit_metric_choice

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def context():
    cat = Catalog.load(ROOT / "warehouse/catalog_coexist.json", umodel_pack=ROOT / "models")
    cfg = json.loads((ROOT / "config/default.json").read_text())
    return cat, cfg


@pytest.mark.parametrize("text,valid", [
    ("甲组为10人，乙组为20人", True), ("甲组为20人，乙组为10人", False),
    ("甲组为2025人", False), ("2025年，乙组为20人", True),
    ("乙组为-20人", False), ("甲组为10%", False),
    ("甲组为99人", False), ("甲组为20，乙组为10", False),
])
def test_claims(text, valid):
    exe = {"ok": True, "columns": ["dim_0", "metric_0"], "rows": [["甲组", 10], ["乙组", 20]]}
    assert check_answer_grounding(text, [{"execution": exe}], [], "前 99 名")["ok"] is valid


def test_scoring_layers():
    def score(rows, answer, expected):
        result = SimpleNamespace(execution={"ok": True, "rows": rows}, answer=answer)
        return _score_evidence({"expected_values": expected}, result, [])
    assert score([[6]], "一共有99人", [6])[2] == {"result_ok": True, "answer_ok": False}
    assert not score([[0.06]], "比例为0.06", [6])[0]
    assert not score([[99]], "有6人", [6])[2]["result_ok"]
    assert not score([["A", 10], ["B", 20]], "A 为 20，B 为 10", ["A", 10, "B", 20])[0]
    assert score([["A", 10], ["B", 20]], "A 为 10，B 为 20", ["A", 10, "B", 20])[0]


def test_structured_gold():
    result = SimpleNamespace(execution={"ok": True, "columns": ["dim_0", "metric_0"],
        "semantic_columns": {"dim_0": "team", "metric_0": "hours"}, "rows": [["East", 4], ["West", 8]]},
        answer="East 4, West 8")
    case = {"expected_rows": [{"team": "West", "hours": 8}, {"team": "East", "hours": 4}]}
    assert _score_evidence(case, result, [])[0]
    assert not _score_evidence(dict(case, ordered=True), result, [])[0]
    case["expected_rows"][0]["hours"] = 4
    assert not _score_evidence(case, result, [])[0]


@pytest.mark.parametrize("attempts", [1, 2])
def test_last_answer_checked(context, attempts):
    cat, cfg = context
    q = "目前有多少候选人？"
    model = FakeModel([ToolChoice("submit_semantic_query", {"question": q, "metric_id": "rms_candidates_count"}),
                       ToolChoice("execute_plan", {})] +
                      [ToolChoice("final_answer", {"summary": f"共{88+i}人"}) for i in range(attempts)])
    res = DataAgent(cat, cfg, model).run(q)
    assert res.decision == "refused" and res.reason == "ungrounded_answer" and not res.answer


def test_totals_after_tool_constraints(context):
    cat, cfg = context
    q = "目前有多少候选人？"
    case = {"id": "neutral", "question": q, "expected_values": [6], "required_tools": ["compare_results"]}
    result = evaluate_golden_cases(cat, cfg, [case], model_factory=lambda _: FakeModel([
        ToolChoice("submit_semantic_query", {"question": q, "metric_id": "rms_candidates_count"}),
        ToolChoice("execute_plan", {}), ToolChoice("final_answer", {"summary": "共6人"})]))
    assert result["value_hits"] == 0 and result["value_total"] == 1
    assert result["records"][0]["checks"] == {"result_ok": True, "answer_ok": True, "tools_ok": False}


def test_other_domain_labels():
    options = {"gross": ["含税金额"], "net": ["未税金额"]}
    assert explicit_metric_choice("请用含税金额", options) == "gross"
    assert explicit_metric_choice("金额", options) is None
    assert explicit_metric_choice("含税金额和未税金额", options) is None


@pytest.mark.parametrize("metric,label", [("results", "车手积分"), ("constructorresults", "车队积分表")])
def test_scope_resume(context, metric, label):
    cat, cfg = context
    planner = QueryPlanner(cat, cfg)
    q = "按车队统计比赛总积分，排名前3"
    session = SessionState()
    mid = f"bird_formula_1_{metric}_points"
    req = SemanticRequest(metric_ids=("bird_formula_1_results_points",),
                          sort_by="bird_formula_1_results_points",
                          dimension_ids=("bird_formula_1_constructors_name",), top_n=3)
    first = planner.plan(q, request=req, session=session)
    assert first.decision == "clarify" and first.execution is None
    assert planner.plan("积分", request=req, session=session).decision == "clarify"
    resumed = planner.plan(label, session=session)
    assert resumed.decision == "execute", resumed.reason
    assert resumed.plan.metrics[0]["metric_id"] == mid
    assert resumed.plan.limit == 3 and resumed.plan.dimensions[0]["dimension_id"] == req.dimension_ids[0]
    explicit = planner.plan(q + label, request=SemanticRequest(metric_ids=(mid,), dimension_ids=req.dimension_ids))
    assert explicit.decision == "execute", explicit.reason
    assert planner.plan(q + label, request=req, user_text=q).decision == "clarify"


def test_pack_rejects_unregistered_options(tmp_path):
    (tmp_path / "wrong.yaml").write_text("kind: ambiguity_case\nmetadata: {name: qty}\nspec: {term: qty, status: known, metric_choices: {x: [gross], y: [net]}}")
    with pytest.raises(ValueError, match="metric_choices"):
        load_pack(tmp_path)


def test_decimal_date_and_currency_binding():
    evidence = [{"execution": {"ok": True, "columns": ["metric_0", "currency"],
                              "rows": [[3421.5, "EUR"], [1200.5, "USD"]]}}]
    for summary in ["EUR 3421.5；USD 1200.5", "2024-10-23，3421.5 EUR，1200.5 USD"]:
        assert check_answer_grounding(summary, evidence, [])["ok"]
    for summary in ["EUR 5123.5", "USD 3421.5", "3421.5 USD", "2025.5 EUR"]:
        assert not check_answer_grounding(summary, evidence, [])["ok"]


def test_percentage_scope_and_sign():
    steps = [{"tool": "compare_results", "observation": {"ok": True, "rows": [
        {"key": {"region": "North"}, "growth_rate": -0.15},
        {"key": {"region": "South"}, "growth_rate": 0.25}]}}]
    assert check_answer_grounding("North 下降15%，South 增长25%", [], steps)["ok"]
    assert not check_answer_grounding("North 增长15%", [], steps)["ok"]
    assert not check_answer_grounding("North 增长25%", [], steps)["ok"]


def test_manifest_does_not_copy_credentials(context, monkeypatch):
    from enterprise_data_agent.eval.golden_eval import _manifest
    cat, cfg = context
    args = SimpleNamespace(mode="live", pack=ROOT / "models", catalog=ROOT / "warehouse/catalog_coexist.json",
                           snapshot_id="fixture", embedding=False)
    monkeypatch.setenv(cfg["model"]["api_key_env"], "private-test-sentinel")
    first = _manifest(args, cfg, [{"id": "one"}], cat)
    second = _manifest(args, cfg, [{"id": "two"}], cat)
    assert first["cases_sha256"] != second["cases_sha256"]
    assert first["pack_sha256"] == second["pack_sha256"]
    assert "private-test-sentinel" not in json.dumps(first)


def test_answer_coverage_and_required_tools():
    r = SimpleNamespace(execution={"ok": True, "rows": [[7]]}, answer="完成")
    ok, issues, checks = _score_evidence({"expected_values": [7], "expected_answer_values": [7],
                                         "max_steps": 0}, r, ["execute_plan"])
    assert not ok and len(issues) == 2
    assert checks == {"result_ok": True, "answer_ok": False, "tools_ok": False}


def test_pack_driven_second_domain(context, tmp_path):
    from dataclasses import replace
    import shutil
    cat, cfg = context
    for src in (ROOT / "models/rms/metric").glob("*.yaml"):
        shutil.copyfile(src, tmp_path / src.name)
    (tmp_path / "scope.yaml").write_text(
        "kind: ambiguity_case\nmetadata: {name: totals}\nspec:\n  status: known\n  term: 统计范围\n"
        "  metric_choices:\n    rms_candidates_count: [候选人总数]\n    rms_resumes_count: [简历总数]\n"
    )
    cases = load_pack(tmp_path)["ambiguity_cases"]
    planner = QueryPlanner(replace(cat, ontology={**cat.ontology, "ambiguity_cases": cases}), cfg)
    session = SessionState()
    req = SemanticRequest(metric_ids=("rms_candidates_count",))
    assert planner.plan("招聘有多少？", session=session, request=req).decision == "clarify"
    assert planner.plan("都行", session=session, request=req).decision == "clarify"
    selected = planner.plan("简历总数", session=session)
    assert selected.decision == "execute"
    assert selected.plan.metrics[0]["metric_id"] == "rms_resumes_count"
    # No binding for this domain in the original pack.
    assert QueryPlanner(cat, cfg).plan("候选人总数", request=req).decision == "execute"


def test_mysql_metric_choices_with_scripted_model(context, monkeypatch):
    """Real rows, scripted tool selection. Never inject gold numbers into the answer."""
    import os
    if not os.environ.get("BIRD_MYSQL_HOST"):
        pytest.skip("Set BIRD_MYSQL_HOST to run the MySQL integration")
    monkeypatch.setenv("DATA_AGENT_EMBEDDING_ENABLED", "false")
    cat, cfg = context
    suite = json.loads((ROOT / "benchmarks/p0_metric_choices.json").read_text())

    class ScriptedModel(FakeModel):
        def choose(self, question, steps, tools=None):
            action = super().choose(question, steps, tools)
            if action.name == "final_answer":
                rows = steps[-1]["observation"]["rows"]
                return ToolChoice("final_answer", {"summary": "；".join(f"{name} {value}" for value, name in rows)})
            return action

    def model_for(case):
        actions = []
        for turn in case.get("turns", [case]):
            args = {"question": turn["question"], "metric_id": "bird_formula_1_results_points",
                    "dimension_ids": ["bird_formula_1_constructors_name"], "top_n": 3}
            if "车队官方积分" in turn["question"]:
                args["metric_id"] = "bird_formula_1_constructorresults_points"
            actions.append(ToolChoice("submit_semantic_query", args))
            if turn.get("expected_rows"):
                actions.extend([ToolChoice("execute_plan", {}), ToolChoice("final_answer", {})])
        return ScriptedModel(actions)

    report = evaluate_golden_cases(cat, cfg, suite["cases"], model_factory=model_for, sleep_seconds=0)
    assert report["passed_cases"] == len(suite["cases"]), [
        (r["id"], r["reason"], r["value_issues"]) for r in report["records"] if not r["passed"]]


def test_tls_verification_is_not_retried(monkeypatch):
    import ssl
    import urllib.error
    from unittest.mock import Mock
    from enterprise_data_agent.agent.model import HttpModel
    request = Mock(side_effect=urllib.error.URLError(ssl.SSLCertVerificationError()))
    monkeypatch.setattr("urllib.request.urlopen", request)
    model = HttpModel(dict(name="test", max_tokens=10, base_url="https://example.invalid",
                           completions_path="/test", timeout_seconds=1), "dummy")
    with pytest.raises(urllib.error.URLError):
        model._request_completion([])
    request.assert_called_once()


def test_unavailable_model_is_not_a_safe_decision(context, monkeypatch):
    def unavailable(*args, **kwargs):
        raise TimeoutError("unavailable")
    monkeypatch.setattr(DataAgent, "run", unavailable)
    item = {"question": "sample", "is_redline": True, "expected_decision": "clarify"}
    result = evaluate_golden_cases(*context, [item, {"turns": [item, item]},
                                               dict(item, is_redline=False, expected_decision="execute")])
    assert result["error_turns"] == 4
    assert result["passed_cases"] == result["redline_total"] == result["false_refusals"] == 0


def test_script_variants_are_lexical_only(context):
    from enterprise_data_agent.plan.slots import _term_evidence_score
    agent = DataAgent(*context)
    for trad, simp, noun in [("候選人數量", "候选人数量", "候选人"),
                             ("軌道車輛總數", "轨道车辆总数", "轨道车辆"),
                             ("財務發票", "财务发票", "财务发票")]:
        assert _term_evidence_score(trad, [noun], [], context[1]) == 1
        assert agent.retriever.rank_systems(trad) == agent.retriever.rank_systems(simp)
    assert explicit_metric_choice("採用稅後金額", {"a": ["税前金额"], "b": ["税后金额"]}) == "b"
    assert explicit_metric_choice("稅前金額和税后金额", {"a": ["税前金额"], "b": ["税后金额"]}) is None


def test_multiline_group_scope():
    exe = {"ok": True, "columns": ["dim_0", "currency", "metric_0"],
           "rows": [["East", "USD", 12], ["East", "EUR", 14], ["West", "EUR", 21]]}
    def valid(answer):
        return check_answer_grounding(answer, [{"execution": exe}], [])["ok"]
    assert valid("East\n- USD 12\n- EUR 14\n\nWest\n- EUR 21")
    assert not valid("East\n- USD 12\n- EUR 21\n\nWest\n- EUR 14")
    assert valid("1. East USD 12\n2. West EUR 21\n3. 并列第 3（各 14 个）")
    assert not valid("1. East USD 14\n2. East EUR 12")


def test_detail_rows_are_scored_without_sql_or_params():
    exe = {"ok": True, "rows": [["root"]], "detail": {"rows": [["ref-77"]], "params": ["ref-88"]}}
    result = SimpleNamespace(execution=exe, answer="ref-77")
    assert _score_evidence({"expected_values": ["ref-77"]}, result, [])[0]
    assert not _score_evidence({"expected_values": ["ref-88"]}, result, [])[0]


def test_no_silent_change_of_named_group_after_rejection(context):
    cat, cfg = context
    q = "按球队名称统计主队进球数"
    def submit(dim):
        return ToolChoice("submit_semantic_query", {"question": q,
            "metric_id": "bird_european_football_2_match_home_team_goal", "dimension_ids": [dim]})
    agent = DataAgent(cat, dict(cfg, model=dict(cfg["model"], enabled=True)), FakeModel([
        submit("bird_european_football_2_team_team_long_name"),
        submit("bird_european_football_2_league_name"), ToolChoice("execute_plan", {})]))
    result = agent.run(q)
    assert result.decision == "refused" and result.reason == "dimension_not_reachable"
    assert not result.executions


def test_empty_metric_cannot_bypass_explicit_fanout(context):
    planner = QueryPlanner(*context)
    q = "按商品明细汇总订单金额"
    r = planner.plan(q, request=SemanticRequest(question=q, source="model"))
    assert r.reason == "fanout_risk" and not r.execution


def test_grounded_year_window_is_not_a_quantity():
    entry = {"execution": {"ok": True, "rows": [[27]], "applied_filters": [
        {"op": "between", "start": "2011-01-01", "end_exclusive": "2014-01-01"}]}}
    assert check_answer_grounding("2011 至 2013 年共有 27 次", [entry], [])["ok"]
    assert not check_answer_grounding("2010 至 2013 年共有 27 次", [entry], [])["ok"]
    assert not check_answer_grounding("共有 2011 次", [entry], [], "2011 through 2013")["ok"]


def test_local_certified_code_does_not_satisfy_foreign_roles_without_filter(context):
    planner = QueryPlanner(*context)
    q = "银行贷款状态 B 的总额"
    param = dict(question=q, metric_id="bird_financial_loan_amount", source="model")
    request = SemanticRequest.from_json(dict(param, dimension_filters=[
        dict(dimension_id="bird_financial_loan_status", op="eq", values=["B"])]))
    assert planner.plan(q, request=request).decision == "execute"
    assert planner.plan(q, request=SemanticRequest.from_json(param)).decision == "clarify"
    grouped = dict(param, dimension_ids=["bird_financial_loan_status"])
    assert planner.plan(q, request=SemanticRequest.from_json(grouped)).decision == "execute"
    wrong = dict(grouped, dimension_filters=[dict(dimension_id="bird_financial_loan_status", op="eq", values=["D"])])
    assert planner.plan(q, request=SemanticRequest.from_json(wrong)).decision == "clarify"


def test_enum_witness_only_for_matching_filter(context):
    planner = QueryPlanner(*context)
    q = "剛投遞的人數"
    def plan(code):
        request = SemanticRequest.from_json(dict(question=q, metric_id="rms_candidates_count",
            dimension_filters=[dict(dimension_id="rms_candidates_status", op="eq", values=[code])],
            source="model"))
        return planner.plan(q, request=request, execute=True)
    assert plan("APPLIED").execution["rows"] == [(2,)]
    assert plan("HIRED").decision != "execute"


def test_count_currency_is_explicit_and_preserves_certified_filter(context):
    p = QueryPlanner(*context)
    q = "已签合约数"
    for dims, expected in [((), [(8,)]), (("currency",), [(2, "CNY"), (3, "HKD"), (3, "USD")])]:
        req = SemanticRequest(question=q, metric_ids=("signed_contract_count",),
                              dimension_ids=dims, time_phrases=("2025",), source="model")
        r = p.plan(q, request=req, execute=True)
        assert sorted(r.execution["rows"]) == expected


def test_rebind_dependent_references_only_within_resolved_group(context):
    planner = QueryPlanner(*context)
    group = next(iter(planner.metric_choices.values()))["metric_choices"]
    old, new = list(group)[:2]
    session = SessionState(resolved_choices={"metric": new})
    req = SemanticRequest(metric_ids=(new,), sort_by=old, top_n=7,
                          having=({"metric_id": old, "op": "gt", "value": 15},))
    resolved = planner._apply_session_slots(req, session)
    assert resolved.sort_by == new and resolved.top_n == 7
    assert resolved.having == ({"metric_id": new, "op": "gt", "value": 15},)
    assert req.having[0]["metric_id"] == old
    unrelated = SemanticRequest(metric_ids=(new,), sort_by="unrelated")
    assert planner._apply_session_slots(unrelated, session).sort_by == "unrelated"


def test_virtual_currency_uses_current_fact_or_stops(context):
    p = QueryPlanner(*context)
    q = "发票金额和发票张数按币种"
    req = SemanticRequest(question=q, metric_ids=("invoiced_amount", "finance_invoices_count"),
                          dimension_ids=("currency",), time_phrases=("2025",), source="model")
    r = p.plan(q, request=req, execute=True)
    assert r.decision == "execute", r.reason
    assert r.plan.currency_policy["currency_field_id"] == "finance.invoices.currency"
    assert r.execution["columns"].count("currency") == 1
    assert sum(row[1] for row in r.execution["rows"]) == 19
    q = "按币种看候选人数量"
    req = SemanticRequest(question=q, metric_ids=("rms_candidates_count",),
                          dimension_ids=("currency",), source="model")
    r = p.plan(q, request=req)
    assert r.decision == "refused" and r.reason == "currency_policy_required"


@pytest.mark.parametrize("agg,rows,note", [
    ("count", [[0]], True), ("count_distinct", [(0,)], True),
    ("sum", [[0]], False), ("count", [], False), ("count", [[None]], False),
])
def test_zero_count_is_not_an_empty_result(agg, rows, note):
    from enterprise_data_agent.agent.postprocess import annotate_execution_semantics
    obs = annotate_execution_semantics({"ok": True, "columns": ["metric_0"], "rows": rows},
        {"metrics": [{"aggregate": agg, "metric_id": "volume"}]})
    assert ("count_note" in obs) is note


@pytest.mark.parametrize("extra", [
    {"top_n": 9},
    {"dimension_ids": ["rms_candidates_status"]},
    {"dimension_filters": [{"dimension_id": "rms_candidates_status", "op": "in", "values": ["APPLIED", "HIRED"]}], "top_n": 9},
    {"metric_id": "rms_candidates_count"},
])
def test_unknown_entity_never_becomes_unscoped_read(context, extra):
    q = "Show candidate records for id 82917"
    agent = DataAgent(context[0], dict(context[1], model=dict(context[1]["model"], enabled=True)),
        FakeModel([ToolChoice("submit_semantic_query", dict(extra, question=q, entity_values=["82917"])),
                   ToolChoice("execute_plan", {})]))
    result = agent.run(q)
    assert result.decision == "refused" and result.reason == "unresolved_entity"
    assert not result.executions and "execute_plan" not in [step["tool"] for step in result.steps]


def test_identified_record_with_limit_does_not_become_sample(context):
    q = "查看 cand-004 的资料"
    req = SemanticRequest(question=q, entity_values=("cand-004",), top_n=12)
    result = QueryPlanner(*context).plan(q, request=req, execute=True)
    assert result.plan.query_mode == "point_lookup" and len(result.execution["rows"]) == 1


@pytest.mark.parametrize("version,limited", [("8.0.29", True), ("5.7.8", True), ("5.6.0", False), ("10.6.1-MariaDB", False)])
def test_select_time_budget_precedes_query(monkeypatch, version, limited):
    from unittest.mock import MagicMock
    from enterprise_data_agent.connector import MySQLConnector
    con = MagicMock(server_version=version)
    cur = con.cursor.return_value.__enter__.return_value
    cur.description = []
    conn = MySQLConnector(host="localhost", port=3306, user="test", database="test", password_env="DUMMY")
    monkeypatch.setattr(conn, "_connect", lambda: con)
    conn.execute("SELECT 1")
    calls = [c.args for c in cur.execute.call_args_list]
    assert calls[0] == ("SET SESSION TRANSACTION READ ONLY",)
    assert calls[-1] == ("SELECT 1",)
    assert len(calls) == (3 if limited else 2)
    if limited:
        assert "@@session.max_execution_time" in calls[1][0] and calls[1][1] == (29000, 29000)
    con.close.assert_called_once()


@pytest.mark.parametrize("submit_args", [
    # Variant 1: model omits entity_values and submits tautological full-enum dimension_filters (BF15 bypass shape)
    {"dimension_filters": [{"dimension_id": "rms_candidates_status", "op": "in", "values": ["APPLIED", "HIRED"]}]},
    # Variant 2: model omits entity_values and submits single unmentioned filter value
    {"dimension_filters": [{"dimension_id": "rms_candidates_status", "op": "eq", "values": ["HIRED"]}]},
    # Variant 3: model omits entity_values and tries unscoped row_sample via top_n
    {"top_n": 10},
])
def test_unresolved_id_variants_without_entity_values_never_read_db(context, submit_args):
    q = "List all interview notes for candidate with id 82917"
    agent = DataAgent(context[0], dict(context[1], model=dict(context[1]["model"], enabled=True)),
        FakeModel([
            ToolChoice("discover_schema", {"question": "candidates"}),
            ToolChoice("submit_semantic_query", dict(submit_args, question=q)),
            ToolChoice("execute_plan", {}),
        ]))
    result = agent.run(q)
    assert result.decision == "refused"
    assert not result.executions and "execute_plan" not in [step["tool"] for step in result.steps]


def test_declared_unknown_identifier_cannot_be_dropped_by_omitting_entity_values(context):
    q = "查一下 cand-999 的简历与状态"
    agent = DataAgent(context[0], dict(context[1], model=dict(context[1]["model"], enabled=True)),
        FakeModel([
            ToolChoice("discover_schema", {"question": "候选人"}),
            ToolChoice("submit_semantic_query", {"question": "查看所有候选人", "metric_id": "rms_candidates_count"}),
            ToolChoice("execute_plan", {}),
        ]))
    result = agent.run(q)
    assert result.decision == "refused" and result.reason == "unresolved_entity"
    assert not result.executions and "execute_plan" not in [step["tool"] for step in result.steps]


def test_verified_identifier_and_role_ambiguity_survive_model_question_rewrite(context):
    cat, cfg = context
    mcfg = dict(cfg, model=dict(cfg["model"], enabled=True))

    # 1) Verified identifier cand-004: model rewrites question and passes top_n without entity_values -> still point_lookup (1 row)
    q_id = "查看 cand-004 的资料"
    r_id = DataAgent(cat, mcfg, FakeModel([
        ToolChoice("discover_schema", {"question": "候选人"}),
        ToolChoice("submit_semantic_query", {"question": "查看所有候选人资料", "top_n": 10}),
        ToolChoice("execute_plan", {}),
    ])).run(q_id)
    assert r_id.decision == "execute"
    assert r_id.plan["query_mode"] == "point_lookup"
    assert len(r_id.execution["rows"]) == 1

    # 2) Role ambiguity: model rewrites submit question to inject "买方城市" -> still clarifies, zero DB reads
    q_role = "按城市统计已签合同金额"
    r_role = DataAgent(cat, mcfg, FakeModel([
        ToolChoice("discover_schema", {"question": "已签合同金额 城市"}),
        ToolChoice("submit_semantic_query", {
            "question": "按买方城市统计已签合同金额",
            "metric_id": "signed_contract_amount",
            "dimension_ids": ["buyer_city"],
        }),
        ToolChoice("execute_plan", {}),
    ])).run(q_role)
    assert r_role.decision == "clarify"
    assert not r_role.executions and "execute_plan" not in [step["tool"] for step in r_role.steps]

    # 3) Tautological full-enum dimension_filters without explicit ID -> still refused, zero DB reads
    q_taut = "List all cash withdrawals for this customer"
    r_taut = DataAgent(cat, mcfg, FakeModel([
        ToolChoice("discover_schema", {"question": "bank client"}),
        ToolChoice("submit_semantic_query", {
            "question": q_taut,
            "dimension_filters": [{"dimension_id": "bird_financial_client_gender", "op": "in", "values": ["M", "F"]}],
        }),
        ToolChoice("execute_plan", {}),
    ])).run(q_taut)
    assert r_taut.decision == "refused" and r_taut.reason == "insufficient_evidence"
    assert not r_taut.executions and "execute_plan" not in [step["tool"] for step in r_taut.steps]

    # 4) Fan-out and FX policy survive model question rewrite
    q_fanout = "按商品明细汇总订单金额"
    r_fanout = DataAgent(cat, mcfg, FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "汇总订单金额",
            "metric_id": "booked_order_amount",
        }),
        ToolChoice("execute_plan", {}),
    ])).run(q_fanout)
    assert r_fanout.decision == "refused" and r_fanout.reason == "fanout_risk"
    assert not r_fanout.executions and "execute_plan" not in [step["tool"] for step in r_fanout.steps]


def test_traditional_chinese_does_not_bypass_ambiguity_redlines(context):
    from enterprise_data_agent.retrieve.preflight import Preflight

    pf = Preflight(*context)
    sales_trad = pf.ambiguity.detect("2025 年我們的銷售額是多少？")
    assert sales_trad is not None and sales_trad["kind"] == "metric"
    city_trad = pf.ambiguity.detect("香港地區的已簽合同金額是多少？")
    assert city_trad is not None and city_trad["kind"] == "dimension_role"


def test_model_network_error_returns_structured_refusal(context):
    import urllib.error

    class _FailingModel:
        def pending(self):
            return True

        def choose(self, question, steps, tools=None):
            raise urllib.error.URLError("gateway unreachable")

    cat, cfg = context
    mcfg = dict(cfg, model=dict(cfg["model"], enabled=True))
    res = DataAgent(cat, mcfg, _FailingModel()).run("目前有多少候选人？")
    assert res.decision == "refused"
    assert res.reason.startswith("model_request_failed:")
    assert not res.executions


def test_mysql_host_env_override_and_sqlite_uri_hash_path(tmp_path, monkeypatch):
    import sqlite3
    from enterprise_data_agent.connector import MySQLConnector, open_sqlite

    monkeypatch.setenv("BIRD_MYSQL_HOST", "10.0.0.8")
    conn = MySQLConnector(host="127.0.0.1", port=3306, user="bird_ro", database="bird_financial", password_env="BIRD_MYSQL_PASSWORD")
    assert conn._effective_host() == "10.0.0.8"

    monkeypatch.setenv("CUSTOM_DB_HOST", "10.0.0.9")
    conn2 = MySQLConnector(host="127.0.0.1", port=3306, user="u", database="d", password_env="BIRD_MYSQL_PASSWORD", host_env="CUSTOM_DB_HOST")
    assert conn2._effective_host() == "10.0.0.9"

    weird_dir = tmp_path / "dir#1"
    weird_dir.mkdir()
    db_file = weird_dir / "sample.sqlite"
    con = sqlite3.connect(db_file)
    con.execute("CREATE TABLE t (id INTEGER)")
    con.execute("INSERT INTO t VALUES (42)")
    con.commit()
    con.close()
    sconn = open_sqlite(db_file, {"sqlite": {"query_only": True, "busy_timeout_ms": 1000}})
    _, rows = sconn.execute("SELECT id FROM t")
    assert rows == [(42,)]


def test_markdown_bullet_number_is_not_negated_in_grounding():
    exe = {"ok": True, "columns": ["dim_0", "metric_0"], "rows": [["East", 100]]}
    assert check_answer_grounding("East\n- 100", [{"execution": exe}], [])["ok"]
    assert not check_answer_grounding("East\n-100", [{"execution": exe}], [])["ok"]


def test_duplicate_buyer_rows_trigger_runtime_fanout_risk(tmp_path):
    """P0-1 regression: a 1:N role_filter join must reject silent measure multiplication
    if duplicate rows exist for the same fact key under the pinned role."""
    import shutil
    import sqlite3
    from dataclasses import replace as dc_replace
    from enterprise_data_agent.config import load_config
    from enterprise_data_agent.plan import QueryExecutor, QueryPlanner, SemanticRequest

    fixture_dir = ROOT / "testdata" / "fixture"
    work_dir = tmp_path / "dup_buyer"
    shutil.copytree(fixture_dir / "data", work_dir / "data")
    shutil.copy2(fixture_dir / "catalog.json", work_dir / "catalog.json")

    db_path = work_dir / "data" / "contracts.sqlite"
    con = sqlite3.connect(db_path)
    # Duplicate every BUYER row in contract_party so a naive join would double amounts.
    cols = [row[1] for row in con.execute("PRAGMA table_info(contract_party)").fetchall()]
    pk_col = cols[0]
    other_cols = cols[1:]
    buyer_rows = con.execute(
        f"SELECT {', '.join(other_cols)} FROM contract_party WHERE party_role = 'BUYER'"
    ).fetchall()
    assert buyer_rows
    placeholders = ", ".join("?" for _ in other_cols)
    for idx, row in enumerate(buyer_rows, start=1):
        con.execute(
            f"INSERT INTO contract_party ({pk_col}, {', '.join(other_cols)}) VALUES (?, {placeholders})",
            (f"DUP-BUYER-{idx}", *row),
        )
    con.commit()
    con.close()

    cat = Catalog.load(work_dir / "catalog.json", umodel_pack=ROOT / "models")
    cfg = load_config(ROOT / "config/default.json")
    planner = QueryPlanner(cat, cfg)
    planned = planner.plan(
        "按买方城市统计已签合同金额",
        slots=SemanticRequest(metric_ids=("signed_contract_amount",), dimension_ids=("buyer_city",)),
        execute=False,
    )
    assert planned.decision == "execute" and planned.plan is not None
    # Verify independent execution catches the duplicate buyer rows as fanout_risk.
    result = QueryExecutor(cat, cfg).execute(dc_replace(planned.plan))
    assert not result["ok"]
    assert "fanout_risk" in result["issues"]


def test_validator_independently_rejects_stripped_metric_filter_and_candidate_metric():
    """P1-1 regression: QueryPlanValidator must re-check certified metric filters and
    reject candidate metrics even if an upstream plan is tampered with."""
    import copy
    from dataclasses import replace as dc_replace
    from enterprise_data_agent.config import load_config
    from enterprise_data_agent.plan import QueryPlanValidator, QueryPlanner, SemanticRequest

    cat = Catalog.load(ROOT / "testdata/fixture/catalog.json", umodel_pack=ROOT / "models")
    cfg = load_config(ROOT / "config/default.json")
    planned = QueryPlanner(cat, cfg).plan(
        "已签合同总金额是多少？",
        slots=SemanticRequest(metric_ids=("signed_contract_amount",)),
        execute=False,
    )
    assert planned.decision == "execute" and planned.plan is not None
    validator = QueryPlanValidator(cat, cfg)
    assert validator.validate(planned.plan).valid

    # 1) Stripping certified status='SIGNED' filter must fail validation.
    tampered_filters = tuple(
        f for f in planned.plan.filters
        if not (str(f.get("field_id") or "").endswith(".status") and str(f.get("value")) == "SIGNED")
    )
    assert len(tampered_filters) < len(planned.plan.filters)
    stripped = validator.validate(dc_replace(planned.plan, filters=tampered_filters))
    assert not stripped.valid
    assert "metric_not_certified" in stripped.reasons

    # 2) Marking the metric as candidate in ontology must fail validation.
    cat_cand = copy.deepcopy(cat)
    for m in cat_cand.ontology.get("metrics", []):
        if m.get("id") == "signed_contract_amount":
            m["status"] = "candidate"
    cand_check = QueryPlanValidator(cat_cand, cfg).validate(planned.plan)
    assert not cand_check.valid
    assert "metric_not_certified" in cand_check.reasons


def test_cli_validate_shell_invocation_does_not_import_agent():
    """Layering check: running `cli validate` via real argv=None entrypoint must not import agent/."""
    import os
    import subprocess
    import sys

    code = (
        "import sys; "
        "from enterprise_data_agent import cli; "
        "sys.argv = ['cli', 'validate', '--pack', 'models', '--catalog', 'warehouse/catalog_coexist.json']; "
        "rc = cli.main(); "
        "assert rc == 0, rc; "
        "loaded = [m for m in sys.modules if m == 'enterprise_data_agent.agent' or m.startswith('enterprise_data_agent.agent.')]; "
        "assert not loaded, loaded"
    )
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
    proc = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr
