"""Zero-LLM-token static repository health, anti-hardcoding, and full-live-neediness auditor."""
from __future__ import annotations
import ast
import json
import re
import subprocess
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import yaml

ROOT = Path(__file__).resolve().parents[4]
SRC = ROOT / "src" / "enterprise_data_agent"
HIGH_IMPACT_PREFIXES = (
    "src/enterprise_data_agent/agent/",
    "src/enterprise_data_agent/plan/",
    "src/enterprise_data_agent/retrieve/",
    "src/enterprise_data_agent/catalog/",
    "src/enterprise_data_agent/connector.py",
    "config/default.json",
    "models/",
    "warehouse/catalog_coexist.json",
)


def _check_cycles() -> list[list[str]]:
    modules: dict[str, Path] = {}
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).with_suffix("")
        parts = list(rel.parts)
        mod = ".".join(["enterprise_data_agent", *(parts[:-1] if parts[-1] == "__init__" else parts)])
        modules[mod] = path
    edges: dict[str, set[str]] = {m: set() for m in modules}
    for mod, path in modules.items():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        pkg_parts = mod.split(".") if path.name == "__init__.py" else mod.split(".")[:-1]
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in modules and alias.name != mod:
                        edges[mod].add(alias.name)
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
    return cycles


def _scan_src_hardcoding() -> tuple[list[str], list[str]]:
    sys_branch_re = re.compile(
        r"""(?:==|in\s*\{)\s*["'](?:bird_[a-z0-9_]+|rms|contracts|sales|crm|finance)["']""",
        re.I,
    )
    qscan_re = re.compile(r"\b(?:term_in_question|sql_mutation_guard|_named_parent_fanout|fx_phrases|check_answer_grounding)\b")
    branches: list[str] = []
    qscan_sites: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if "/eval/" in rel:
            continue
        for idx, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if sys_branch_re.search(line):
                branches.append(f"{rel}:{idx}")
            if qscan_re.search(line) and stripped.startswith(("def ", "if ", "return ")):
                qscan_sites.append(f"{rel}:{idx}: {stripped[:72]}")
    return branches, qscan_sites


def _scan_leaks() -> list[str]:
    leaks: list[str] = []
    user_path_re = re.compile(r"[A-Za-z]:\\Users\\|/Users/[A-Za-z0-9_.-]+/")
    secret_re = re.compile(r"(?:BEGIN PRIVATE KEY|AKIA[0-9A-Z]{16}|sk-[A-Za-z0-9]{20,})")
    scan_paths = [
        ROOT / "config" / "default.json",
        ROOT / "warehouse" / "catalog_coexist.json",
        *(ROOT / "scripts").glob("*.py"),
    ]
    for path in scan_paths:
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if user_path_re.search(text):
            leaks.append(f"user_path:{path.relative_to(ROOT).as_posix()}")
        if secret_re.search(text):
            leaks.append(f"secret_pattern:{path.relative_to(ROOT).as_posix()}")
    return leaks


def main() -> int:
    print("=== DATA AGENT STATIC REPO AUDIT (0 external LLM tokens) ===")

    # 1) Scale
    cat_doc = json.loads((ROOT / "warehouse" / "catalog_coexist.json").read_text(encoding="utf-8"))
    systems = cat_doc.get("systems") or []
    tables = sum(len(s.get("tables") or []) for s in systems)
    engines = Counter(str(s.get("engine") or "sqlite") for s in systems)
    yaml_status = Counter()
    parallel_cnt = 0
    for fp in (ROOT / "models").rglob("*.yaml"):
        obj = yaml.safe_load(fp.read_text(encoding="utf-8"))
        if isinstance(obj, dict) and isinstance(obj.get("spec"), dict):
            yaml_status[str(obj["spec"].get("status") or "unset")] += 1
            if obj["spec"].get("parallel_role_conflict"):
                parallel_cnt += 1
    print(
        f"[1. Scale] systems={len(systems)} {dict(engines)} | tables={tables} | "
        f"YAMLs={sum(yaml_status.values())} {dict(yaml_status)} | parallel_conflict_links={parallel_cnt}"
    )

    # 2) Architecture
    cycles = _check_cycles()
    timeline_tests = [p.name for p in (ROOT / "tests").glob("test_phase*.py")] + [p.name for p in (ROOT / "tests").glob("test_combo_*.py")]
    top_files = sorted(
        ((len(p.read_text(encoding="utf-8").splitlines()), p.relative_to(SRC).as_posix()) for p in SRC.rglob("*.py")),
        reverse=True,
    )[:5]
    top_str = ", ".join(f"{name}({n})" for n, name in top_files)
    print(f"[2. Arch ] circular_imports={len(cycles)} | timeline_tests={len(timeline_tests)} | largest={top_str}")

    # 3) Hardcoding & runtime scan
    branches, qscan_sites = _scan_src_hardcoding()
    print(f"[3. Hyg  ] hardcoded_system_branches={len(branches)} ({branches[:4]}) | runtime_guard_sites={len(qscan_sites)}")

    # 4) Config & safety bounds
    cfg = json.loads((ROOT / "config" / "default.json").read_text(encoding="utf-8"))
    n_len = len(str(cfg["model"].get("native_tool_prompt") or ""))
    l_len = len(str(cfg["model"].get("tool_prompt") or ""))
    tools_src = (SRC / "agent" / "tools.py").read_text(encoding="utf-8")
    run_sql_banned = '"run_sql"' in tools_src and "_FORBIDDEN" in tools_src
    print(
        f"[4. Safe ] native_prompt={n_len}/1000 | legacy_prompt={l_len}/1600 | "
        f"model.enabled={cfg['model'].get('enabled')} | emb.enabled={cfg['retrieval']['embedding'].get('enabled')} | "
        f"run_sql_banned={run_sql_banned}"
    )

    # 5) Secret / path leaks
    leaks = _scan_leaks()
    print(f"[5. Leak ] issues={len(leaks)} ({leaks or 'none'})")

    # 6) Latest full live eval & FULL_LIVE_NEEDED decision
    out_dir = ROOT / "out"
    live_files = sorted(
        (p for p in out_dir.glob("golden_eval_v2_live_*.json") if "redline_fix" not in p.name and "targeted" not in p.name),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    ) if out_dir.is_dir() else []
    if live_files:
        latest = live_files[0]
        data = json.loads(latest.read_text(encoding="utf-8"))
        mtime_iso = datetime.fromtimestamp(latest.stat().st_mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        ld = data.get("ledgers") or {}
        rl = ld.get("redline") or {}
        print(
            f"[6. Eval ] latest_full={latest.name} ({mtime_iso}): "
            f"{data.get('passed_cases')}/{data.get('evaluated_cases')} | "
            f"val={ld.get('outcome', {}).get('value_hits')}/{ld.get('outcome', {}).get('value_total')} | "
            f"redline_breaches={rl.get('breaches')}/{rl.get('total')}"
        )
        # Check commits made after latest live file timestamp
        git_log = subprocess.run(
            ["git", "log", f"--since={mtime_iso}", "--name-only", "--pretty=format:"],
            cwd=ROOT, capture_output=True, text=True,
        ).stdout
        wt = subprocess.run(["git", "status", "--porcelain"], cwd=ROOT, capture_output=True, text=True).stdout
        touched = {ln.strip().replace("\\", "/") for ln in git_log.splitlines() if ln.strip()}
        for ln in wt.splitlines():
            if len(ln) >= 4:
                touched.add(ln[3:].strip().replace("\\", "/"))
        hi = sorted(p for p in touched if any(p.startswith(pref) for pref in HIGH_IMPACT_PREFIXES))
        need_full = bool(hi)
        print(f"           high_impact_changes_since_eval={len(hi)} ({', '.join(hi[:5]) or 'none'})")
        print(f"           FULL_LIVE_NEEDED = {'YES (ask user approval first)' if need_full else 'NO (save tokens)'}")
    else:
        print("[6. Eval ] latest_full=NONE | FULL_LIVE_NEEDED = YES (ask user approval first)")

    return 0 if (not cycles and not timeline_tests and not branches and not leaks and run_sql_banned) else 1


if __name__ == "__main__":
    raise SystemExit(main())
