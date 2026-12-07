from __future__ import annotations
import json
import shutil
from pathlib import Path
import pytest
from enterprise_data_agent.catalog import Catalog
from enterprise_data_agent.planner import QueryPlanner
from enterprise_data_agent.umodel import load_pack, merge_ontology

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "testdata" / "enterprise-data-agent-fixture"
PACK = FIXTURE / "umodel"
ONTOLOGY = FIXTURE / "benchmark" / "semantic_model.json"
CATALOG = FIXTURE / "benchmark" / "catalog.json"


@pytest.fixture(scope="module")
def config() -> dict:
    return json.loads((ROOT / "config/default.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def json_ontology() -> dict:
    return json.loads(ONTOLOGY.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def json_catalog() -> Catalog:
    return Catalog.load(CATALOG, ONTOLOGY)


@pytest.fixture(scope="module")
def pack_catalog() -> Catalog:
    return Catalog.load(CATALOG, ONTOLOGY, umodel_pack=PACK)


def _by_id(items: list[dict], key: str = "id") -> dict:
    return {str(item.get(key)): item for item in items}


def test_pack_loads_phase7_slice():
    pack = load_pack(PACK)
    assert {"customer", "contract"} <= {e["id"] for e in pack["canonical_entities"]}
    assert {"contract_to_party", "version_to_header"} <= {r["id"] for r in pack["relationships"]}
    assert {"signed_contract_amount"} <= {m["id"] for m in pack["metrics"]}
    assert {"buyer_city", "seller_city"} <= {d["id"] for d in pack["dimensions"]}
    assert any(item.get("value") == "香港" for item in pack["ambiguity_cases"])
    assert any(item.get("table") == "contracts.contract_header" for item in pack["identifier_patterns"])
    assert "src" not in pack["relationships"][0]


def test_pack_slice_matches_handwritten_json(json_ontology):
    pack = load_pack(PACK)
    entities = _by_id(json_ontology["canonical_entities"])
    for item in pack["canonical_entities"]:
        assert item == entities[item["id"]]
    rels = _by_id(json_ontology["relationships"])
    for item in pack["relationships"]:
        assert item == rels[item["id"]]
    metrics = _by_id(json_ontology["metrics"])
    for item in pack["metrics"]:
        assert item == metrics[item["id"]]
    dims = _by_id(json_ontology["dimensions"])
    for item in pack["dimensions"]:
        assert item == dims[item["id"]]
    hk = next(c for c in json_ontology["ambiguity_cases"] if c.get("value") == "香港")
    assert hk in pack["ambiguity_cases"]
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
    assert len(merged["canonical_entities"]) == len(json_ontology["canonical_entities"])


def test_unknown_kind_is_rejected(tmp_path):
    path = tmp_path / "bad.yaml"
    path.write_text(
        "kind: spl_query\nmetadata:\n  name: nope\nspec: {}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="unsupported kind"):
        load_pack(tmp_path)


def test_q001_hongkong_and_sk_match_json_baseline(json_catalog, pack_catalog, config):
    json_planner = QueryPlanner(json_catalog, config)
    pack_planner = QueryPlanner(pack_catalog, config)
    q001 = json_planner.plan("去年签署的合同总金额是多少？", execute=True)
    q001_pack = pack_planner.plan("去年签署的合同总金额是多少？", execute=True)
    assert q001.decision == q001_pack.decision == "execute"
    assert q001.executable is True and q001_pack.executable is True
    assert q001.plan.metrics[0]["metric_id"] == q001_pack.plan.metrics[0]["metric_id"] == "signed_contract_amount"
    assert q001.execution["row_count"] == q001_pack.execution["row_count"]
    assert q001.execution["rows"] == q001_pack.execution["rows"]

    hk = json_planner.plan("香港地区的已签合同金额是多少", execute=True)
    hk_pack = pack_planner.plan("香港地区的已签合同金额是多少", execute=True)
    assert hk.decision == hk_pack.decision == "clarify"
    assert hk.executable is False and hk_pack.executable is False
    assert hk.execution is None and hk_pack.execution is None

    sk = json_planner.plan("SK-0001 的含税合同金额是多少", execute=True)
    sk_pack = pack_planner.plan("SK-0001 的含税合同金额是多少", execute=True)
    assert sk.decision == sk_pack.decision == "execute"
    assert any(f["value"] == "SK-0001" for f in sk_pack.plan.filters)
    assert any(f["value"] == "SIGNED" for f in sk_pack.plan.filters)
    assert sk.execution["rows"] == sk_pack.execution["rows"]


def test_yaml_alias_change_affects_slots_without_code_edit(json_catalog, config, tmp_path):
    dest = tmp_path / "umodel"
    shutil.copytree(PACK, dest)
    metric = dest / "contracts" / "metric" / "signed_contract_amount.yaml"
    text = metric.read_text(encoding="utf-8")
    old = "  aliases:\n    - 合同金额\n    - 签约金额\n    - 合同额\n    - signed contract value\n"
    new = "  aliases:\n    - 认证签约口径\n"
    assert old in text
    metric.write_text(text.replace(old, new), encoding="utf-8")
    overlay = Catalog.load(CATALOG, ONTOLOGY, umodel_pack=dest)
    from enterprise_data_agent.slots import extract_slots
    original = extract_slots("合同金额是多少", json_catalog.ontology, config)
    changed = extract_slots("合同金额是多少", overlay.ontology, config)
    assert "signed_contract_amount" in original.metric_ids
    assert "signed_contract_amount" not in changed.metric_ids
    recovered = extract_slots("认证签约口径是多少", overlay.ontology, config)
    assert "signed_contract_amount" in recovered.metric_ids


def test_load_pack_requires_directory(tmp_path):
    file_path = tmp_path / "not-a-pack.yaml"
    file_path.write_text("kind: entity_set\n", encoding="utf-8")
    with pytest.raises(ValueError, match="not a directory"):
        load_pack(file_path)
