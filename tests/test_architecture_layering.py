from __future__ import annotations
import ast
import json
from pathlib import Path
import pytest
from enterprise_data_agent.config import load_config

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "enterprise_data_agent"

_PACKAGES = {
    "catalog": {"__init__.py", "catalog.py", "umodel.py"},
    "onboard": {"__init__.py", "ingest.py", "profile.py", "promote.py", "semantic_compiler.py"},
    "retrieve": {"__init__.py", "embedding.py", "retrieval.py", "linking.py", "ambiguity.py", "preflight.py"},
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
    "catalog": ("onboard", "retrieve", "plan", "agent", "eval"),
    "onboard": ("retrieve", "plan", "agent", "eval"),
    "retrieve": ("onboard", "plan", "agent", "eval"),
    "plan": ("onboard", "agent", "eval"),
    "agent": ("onboard", "eval"),
}


def test_package_root_keeps_only_leaf_modules_and_entrypoints():
    assert {path.name for path in SRC.glob("*.py")} == {"__init__.py", "__main__.py", "config.py", "connector.py", "cli.py"}
    for package, names in _PACKAGES.items():
        assert {path.name for path in (SRC / package).glob("*.py")} == names


def test_imports_point_downward():
    connector = (SRC / "connector.py").read_text(encoding="utf-8")
    assert "enterprise_data_agent" not in connector
    config_mod = (SRC / "config.py").read_text(encoding="utf-8")
    assert "enterprise_data_agent" not in config_mod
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
    assert not list((ROOT / "tests").glob("test_phase*.py"))
    assert not list((ROOT / "tests").glob("test_combo_*.py"))


def test_zero_circular_imports_across_src():
    """AST 静态依赖图验证：src/enterprise_data_agent 全模块零循环依赖。"""
    modules: dict[str, Path] = {}
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).with_suffix("")
        parts = list(rel.parts)
        if parts[-1] == "__init__":
            mod = ".".join(["enterprise_data_agent", *parts[:-1]])
        else:
            mod = ".".join(["enterprise_data_agent", *parts])
        modules[mod] = path

    edges: dict[str, set[str]] = {m: set() for m in modules}
    for mod, path in modules.items():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        pkg_parts = mod.split(".") if path.name == "__init__.py" else mod.split(".")[:-1]
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    target = alias.name
                    if target in modules and target != mod:
                        edges[mod].add(target)
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    base_parts = pkg_parts[: len(pkg_parts) - (node.level - 1)]
                    base = ".".join([*base_parts, *(node.module.split(".") if node.module else [])])
                else:
                    base = node.module or ""
                if not base.startswith("enterprise_data_agent"):
                    continue
                if base in modules and base != mod:
                    edges[mod].add(base)
                for alias in node.names:
                    sub = f"{base}.{alias.name}"
                    if sub in modules and sub != mod:
                        edges[mod].add(sub)

    state: dict[str, int] = {}
    cycles: list[list[str]] = []

    def dfs(u: str, stack: list[str]) -> None:
        state[u] = 1
        stack.append(u)
        for v in sorted(edges[u]):
            st = state.get(v, 0)
            if st == 1:
                cycles.append(stack[stack.index(v):] + [v])
            elif st == 0:
                dfs(v, stack)
        stack.pop()
        state[u] = 2

    for m in sorted(modules):
        if state.get(m, 0) == 0:
            dfs(m, [])
    assert cycles == [], f"circular imports detected: {cycles}"


def test_unified_load_config_merges_local_overlay_and_rejects_non_object(tmp_path):
    base = tmp_path / "default.json"
    local = tmp_path / "local.json"
    base.write_text(json.dumps({"model": {"enabled": False, "name": "base"}, "a": 1}), encoding="utf-8")
    local.write_text(json.dumps({"model": {"enabled": True}}), encoding="utf-8")

    merged = load_config(base, local_path=local)
    assert merged == {"model": {"enabled": True, "name": "base"}, "a": 1}

    no_merge = load_config(base, merge_local=False, local_path=local)
    assert no_merge["model"]["enabled"] is False

    bad = tmp_path / "bad.json"
    bad.write_text("[1, 2, 3]", encoding="utf-8")
    with pytest.raises(ValueError, match="JSON object"):
        load_config(bad, merge_local=False)
