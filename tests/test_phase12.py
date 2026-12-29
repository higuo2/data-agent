from __future__ import annotations
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "enterprise_data_agent"

_PACKAGES = {
    "catalog": {"__init__.py", "catalog.py", "ingest.py", "umodel.py", "ontology_profile.py", "semantic_compiler.py"},
    "retrieve": {"__init__.py", "retrieval.py", "linking.py", "ambiguity.py", "preflight.py"},
    "plan": {
        "__init__.py",
        "semantic.py",
        "slots.py",
        "plan_gen.py",
        "plan_types.py",
        "queryplan.py",
        "sql_renderer.py",
        "aggregate_compiler.py",
        "lookup_compiler.py",
        "planner.py",
        "executor.py",
    },
    "agent": {"__init__.py", "tools.py", "discovery.py", "derived.py", "postprocess.py", "agent.py", "model.py"},
    "eval": {"__init__.py", "__main__.py", "golden_eval.py"},
}
_UPPER = {
    "catalog": ("retrieve", "plan", "agent", "eval"),
    "retrieve": ("plan", "agent", "eval"),
    "plan": ("agent", "eval"),
    "agent": ("eval",),
}


def test_package_root_keeps_only_the_connector():
    assert {path.name for path in SRC.glob("*.py")} == {"__init__.py", "__main__.py", "connector.py", "cli.py"}
    for package, names in _PACKAGES.items():
        assert {path.name for path in (SRC / package).glob("*.py")} == names


def test_imports_point_downward():
    connector = (SRC / "connector.py").read_text(encoding="utf-8")
    assert "enterprise_data_agent" not in connector
    for package, names in _UPPER.items():
        for path in (SRC / package).glob("*.py"):
            text = path.read_text(encoding="utf-8")
            for name in names:
                assert f"..{name}" not in text
                assert f"enterprise_data_agent.{name}" not in text


def test_fixture_and_pack_live_outside_the_old_tree():
    assert (ROOT / "models" / "contracts" / "metric" / "signed_contract_amount.yaml").is_file()
    assert (ROOT / "models" / "shared" / "constraint" / "contract_amount.yaml").is_file()
    assert (ROOT / "warehouse" / "catalog_coexist.json").is_file()
    assert (ROOT / "benchmarks" / "golden_eval.json").is_file()
    assert not list((ROOT / "models").rglob("entity_set_link"))
    assert (ROOT / "testdata" / "fixture" / "catalog.json").is_file()
    assert (ROOT / "testdata" / "fixture" / "legacy" / "semantic_model.json").is_file()
    assert not (ROOT / "testdata" / "enterprise-data-agent-fixture").exists()
    assert (ROOT / "Makefile").is_file()
