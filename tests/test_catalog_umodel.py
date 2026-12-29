from __future__ import annotations
import json
import shutil
from pathlib import Path
import pytest
from enterprise_data_agent.catalog import Catalog
from enterprise_data_agent.plan import QueryPlanner
from enterprise_data_agent.catalog import load_pack, merge_ontology

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "testdata" / "fixture"
PACK = ROOT / "models"
ONTOLOGY = FIXTURE / "legacy" / "semantic_model.json"
CATALOG = FIXTURE / "catalog.json"


@pytest.fixture(scope="module")
def config() -> dict:
    return json.loads((ROOT / "config/default.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def json_ontology() -> dict:
    return json.loads(ONTOLOGY.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def json_catalog() -> Catalog:
    return Catalog.load(CATALOG, ontology_path=ONTOLOGY)


@pytest.fixture(scope="module")
def pack_catalog() -> Catalog:
    return Catalog.load(CATALOG, umodel_pack=PACK)


def _by_id(items: list[dict], key: str = "id") -> dict:
    return {str(item.get(key)): item for item in items}


def test_pack_loads_phase7_slice():
    pack = load_pack(PACK)
    assert {"customer", "contract"} <= {e["id"] for e in pack["canonical_entities"]}
    assert {"contract_to_party", "version_to_header"} <= {r["id"] for r in pack["relationships"]}
    assert {"signed_contract_amount"} <= {m["id"] for m in pack["metrics"]}
    assert {"buyer_city", "seller_city"} <= {d["id"] for d in pack["dimensions"]}
    assert any(item.get("table") == "contracts.contract_header" for item in pack["identifier_patterns"])
    assert "src" not in pack["relationships"][0]


def test_pack_slice_matches_handwritten_json(json_ontology):
    pack = load_pack(PACK)
    for bucket in ("canonical_entities", "relationships", "metrics", "dimensions"):
        legacy = _by_id(json_ontology[bucket])
        for item in pack[bucket]:
            if item["id"] not in legacy:
                continue
            for key, value in legacy[item["id"]].items():
                assert item.get(key) == value
    sk = next(p for p in json_ontology["identifier_patterns"] if "SK-" in p["regex"])
    assert sk in pack["identifier_patterns"]


def test_merge_replaces_by_id_and_keeps_json_rest(json_ontology):
    overlay = load_pack(PACK)
    signed = next(item for item in overlay["metrics"] if item["id"] == "signed_contract_amount")
    signed["aliases"] = ["pack-only-alias"]
    merged = merge_ontology(json_ontology, overlay)
    metrics = _by_id(merged["metrics"])
    assert metrics["signed_contract_amount"]["aliases"] == ["pack-only-alias"]
    assert "net_sales" in metrics
    assert {e["id"] for e in json_ontology["canonical_entities"]} <= {e["id"] for e in merged["canonical_entities"]}


def test_unknown_kind_is_rejected(tmp_path):
    path = tmp_path / "bad.yaml"
    path.write_text(
        "kind: spl_query\nmetadata:\n  name: nope\nspec: {}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="unsupported kind"):
        load_pack(tmp_path)


def test_q001_hongkong_and_sk_match_json_baseline(json_catalog, pack_catalog, config):
    from enterprise_data_agent.plan import SemanticRequest
    json_planner = QueryPlanner(json_catalog, config)
    pack_planner = QueryPlanner(pack_catalog, config)
    q1 = "去年签署的合同总金额是多少？"
    req1 = SemanticRequest(question=q1, metric_ids=("signed_contract_amount",), time_phrases=("去年",), source="model")
    q001 = json_planner.plan(q1, execute=True, request=req1)
    q001_pack = pack_planner.plan(q1, execute=True, request=req1)
    assert q001.decision == q001_pack.decision == "execute"
    assert q001.executable is True and q001_pack.executable is True
    assert q001.plan.metrics[0]["metric_id"] == q001_pack.plan.metrics[0]["metric_id"] == "signed_contract_amount"
    assert q001.execution["row_count"] == q001_pack.execution["row_count"]
    assert q001.execution["rows"] == q001_pack.execution["rows"]

    q_hk = "香港地区的已签合同金额是多少"
    req_hk = SemanticRequest(question=q_hk, metric_ids=("signed_contract_amount",), source="model")
    hk = json_planner.plan(q_hk, execute=True, request=req_hk)
    hk_pack = pack_planner.plan(q_hk, execute=True, request=req_hk)
    assert hk.decision == hk_pack.decision == "clarify"
    assert hk.executable is False and hk_pack.executable is False
    assert hk.execution is None and hk_pack.execution is None

    q_sk = "SK-0001 的含税合同金额是多少"
    req_sk = SemanticRequest(question=q_sk, metric_ids=("signed_contract_amount",), entity_values=("SK-0001",), source="model")
    sk = json_planner.plan(q_sk, execute=True, request=req_sk)
    sk_pack = pack_planner.plan(q_sk, execute=True, request=req_sk)
    assert sk.decision == sk_pack.decision == "execute"
    assert any(f["value"] == "SK-0001" for f in sk_pack.plan.filters)
    assert any(f["value"] == "SIGNED" for f in sk_pack.plan.filters)
    assert sk.execution["rows"] == sk_pack.execution["rows"]


def test_load_pack_requires_directory(tmp_path):
    file_path = tmp_path / "not-a-pack.yaml"
    file_path.write_text("kind: entity_set\n", encoding="utf-8")
    with pytest.raises(ValueError, match="not a directory"):
        load_pack(file_path)
