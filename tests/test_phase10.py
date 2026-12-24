from __future__ import annotations
import copy
import json
from pathlib import Path
import pytest
from enterprise_data_agent.catalog import Catalog
from enterprise_data_agent.catalog import profile_catalog, promote_candidate, write_proposals
from enterprise_data_agent.plan import ObjectGraph
from enterprise_data_agent.plan import QueryPlanner
from enterprise_data_agent.retrieve import Preflight
from enterprise_data_agent.retrieve import SemanticRetriever
from enterprise_data_agent.retrieve import IntentRouter, ontology_data_signals
from enterprise_data_agent.catalog import export_missing, load_pack

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "testdata" / "fixture"
PACK = ROOT / "models"
ONTOLOGY = FIXTURE / "legacy" / "semantic_model.json"
CATALOG = FIXTURE / "catalog.json"
_BANNED = ("合同", "订单", "客户", "回款", "发票", "应收", "负责人", "负责", "归谁")


@pytest.fixture(scope="module")
def config() -> dict:
    return json.loads((ROOT / "config/default.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def catalog() -> Catalog:
    return Catalog.load(CATALOG, umodel_pack=PACK)


@pytest.fixture(scope="module")
def ontology() -> dict:
    return json.loads(ONTOLOGY.read_text(encoding="utf-8"))


def test_config_data_signals_have_no_business_nouns(config):
    signals = config["routing"]["data_signals"]
    for word in _BANNED:
        assert word not in signals


def test_identifier_pattern_routes_without_a_quantity_word(catalog, config):
    confidence = config["routing"]["confidence"]
    bare = IntentRouter(data_signals=config["routing"]["data_signals"], confidence=confidence).classify("查一下 SK-0001")
    assert bare.intent == "needs_classification"
    routed = IntentRouter(
        data_signals=[],
        confidence=confidence,
        identifier_patterns=catalog.ontology["identifier_patterns"],
    ).classify("查一下 SK-0001")
    assert routed.intent == "data_query"
    assert routed.confidence == confidence["identifier"]
    candidate = IntentRouter(
        data_signals=[],
        confidence=confidence,
        identifier_patterns=[{"regex": r"(?<![A-Za-z0-9_-])ZZ-\d+", "status": "candidate"}],
    ).classify("瞅一眼 ZZ-9")
    assert candidate.intent == "data_query"
    blocked = IntentRouter(
        mutation_verbs=config["routing"]["mutation_verbs"],
        confidence=confidence,
        identifier_patterns=catalog.ontology["identifier_patterns"],
    ).classify("删除 SK-0001")
    assert blocked.intent == "unsafe"
    inspected = Preflight(catalog, config).inspect("查一下 SK-0001")
    assert inspected["route"]["intent"] == "data_query"
    assert any(match["value"] == "SK-0001" for match in inspected["entity_matches"])


def test_entity_display_name_routes_without_config_noun(catalog, config):
    bare = IntentRouter(
        data_signals=config["routing"]["data_signals"],
        confidence=config["routing"]["confidence"],
    ).classify("看看合同")
    assert bare.intent == "needs_classification"
    assert "合同" in ontology_data_signals(catalog.ontology)
    inspected = Preflight(catalog, config).inspect("看看合同")
    assert inspected["route"]["intent"] == "data_query"


def test_pack_covers_every_json_object(ontology):
    pack = load_pack(PACK)
    for bucket in ("canonical_entities", "relationships", "metrics", "dimensions"):
        packed = {item["id"]: item for item in pack[bucket]}
        for item in ontology[bucket]:
            assert item["id"] in packed
            for key, value in item.items():
                assert packed[item["id"]].get(key) == value
    packed_cases = pack["ambiguity_cases"]
    for item in ontology["ambiguity_cases"]:
        assert item in packed_cases
    packed_ids = pack["identifier_patterns"]
    for item in ontology["identifier_patterns"]:
        assert item in packed_ids


def test_pack_alone_answers_q018(config, monkeypatch):
    real_read = Path.read_text

    def guarded(self, *args, **kwargs):
        if self.name == "semantic_model.json":
            raise AssertionError("question path read semantic_model.json")
        return real_read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", guarded)
    catalog = Catalog.load(CATALOG, umodel_pack=PACK)
    from enterprise_data_agent.plan import SemanticRequest
    q = "每个销售代表的订单数是多少？"
    req = SemanticRequest(question=q, metric_ids=("order_count_by_rep",), dimension_ids=("sales_rep",), source="model")
    result = QueryPlanner(catalog, config).plan(q, execute=True, request=req)
    assert result.decision == "execute"
    assert result.plan.joins[0]["relationship_id"] == "order_to_rep"
    assert result.execution["ok"] is True


def test_export_missing_does_not_rewrite_existing(ontology, tmp_path):
    first = export_missing(ontology, tmp_path)
    assert first
    second = export_missing(ontology, tmp_path)
    assert second == []


def test_profile_writes_candidates_not_sql(catalog, config, tmp_path):
    docs = profile_catalog(catalog, config)
    assert docs
    assert all(doc["spec"]["status"] == "candidate" for doc in docs)
    assert any(doc["kind"] == "entity_set_link" for doc in docs)
    from enterprise_data_agent.agent import ToolRegistry, ToolSpec
    registry = ToolRegistry()
    with pytest.raises(ValueError, match="not allowed"):
        registry.register(ToolSpec("run_sql", "no", (), lambda arguments: {}))
    paths = write_proposals(docs, tmp_path)
    raw = paths[0].read_text(encoding="utf-8")
    assert "status: candidate" in raw
    assert "SELECT" not in raw


def test_candidate_edge_cannot_aggregate_until_reviewed(catalog, config, tmp_path):
    docs = [doc for doc in profile_catalog(catalog, config) if doc["kind"] == "entity_set_link"]
    path = write_proposals(docs[:1], tmp_path)[0]
    spec = docs[0]["spec"]
    graph = ObjectGraph(_with_relationships(catalog, [{
        "id": docs[0]["metadata"]["name"],
        "from": spec["from"],
        "to": spec["to"],
        "cardinality": spec["cardinality"],
        "status": "candidate",
    }]), config)
    fact = spec["from"].rpartition(".")[0]
    dest = spec["to"].rpartition(".")[0]
    hops, reason = graph.walk(fact, dest)
    assert hops == []
    assert reason == "fanout_risk"

    promote_candidate(path, reviewer="tester")
    promoted = load_pack(tmp_path)["relationships"][0]
    assert promoted["status"] == "known"
    assert promoted["cardinality"] == "one_to_many"
    still = ObjectGraph(_with_relationships(catalog, [promoted]), config)
    hops, reason = still.walk(fact, dest)
    assert hops == []
    assert reason == "fanout_risk"

    again = tmp_path / "reviewed"
    reviewed = write_proposals(docs[:1], again)[0]
    promote_candidate(reviewed, reviewer="tester", cardinality="many_to_one")
    safe = load_pack(again)["relationships"][0]
    walked, reason = ObjectGraph(_with_relationships(catalog, [safe]), config).walk(fact, dest)
    assert reason is None
    assert walked[0]["relationship_id"] == safe["id"]


def test_promote_requires_reviewer(catalog, config, tmp_path):
    docs = profile_catalog(catalog, config)[:1]
    path = write_proposals(docs, tmp_path)[0]
    with pytest.raises(ValueError, match="reviewer"):
        promote_candidate(path, reviewer="  ")


def test_profile_settings_are_bounded(catalog, config):
    cfg = json.loads(json.dumps(config))
    cfg["ontology_profile"]["sample_rows"] = 0
    with pytest.raises(ValueError, match="sample_rows"):
        profile_catalog(catalog, cfg)


def test_candidate_alias_changes_large_catalog_top5(config, tmp_path):
    from test_phase6 import _load_generate
    root = _load_generate().write_fixture(tmp_path, CATALOG, PACK)
    catalog = Catalog.load(root / "catalog.json", umodel_pack=PACK)
    question = "QX7口径汇总"
    before = [item.ref for item in SemanticRetriever(catalog, config["retrieval"]).retrieve(question)[1][:5]]
    assert "contracts.contract_header" not in before
    ontology = copy.deepcopy(catalog.ontology)
    ontology.setdefault("dimensions", []).append({
        "id": "qx7_candidate",
        "aliases": ["QX7口径"],
        "field": "contracts.contract_header.contract_number",
        "status": "candidate",
    })
    boosted = Catalog(catalog.systems, catalog.tables, ontology, catalog.root)
    after = [item.ref for item in SemanticRetriever(boosted, config["retrieval"]).retrieve(question)[1][:5]]
    assert "contracts.contract_header" in after


def test_replacing_known_edge_with_candidate_refuses_q018(catalog, config):
    ontology = copy.deepcopy(catalog.ontology)
    ontology["relationships"] = [
        item for item in ontology["relationships"] if item.get("id") != "order_to_rep"
    ]
    ontology["relationships"].append({
        "id": "profiled_order_to_rep",
        "from": "sales.orders.sales_rep_id",
        "to": "sales.sales_reps.sales_rep_id",
        "cardinality": "many_to_one",
        "status": "candidate",
    })
    swapped = Catalog(catalog.systems, catalog.tables, ontology, catalog.root)
    from enterprise_data_agent.plan import SemanticRequest
    q = "每个销售代表的订单数是多少？"
    req = SemanticRequest(question=q, metric_ids=("order_count_by_rep",), dimension_ids=("sales_rep",), source="model")
    result = QueryPlanner(swapped, config).plan(q, execute=True, request=req)
    assert result.decision == "refused"
    assert "fanout_risk" in result.reason
    assert result.execution is None


def _with_relationships(catalog: Catalog, relationships: list[dict]) -> Catalog:
    ontology = {"relationships": relationships}
    return Catalog(catalog.systems, catalog.tables, ontology, catalog.root)
