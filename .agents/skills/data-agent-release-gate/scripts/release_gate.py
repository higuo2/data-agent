"""Diff-aware fast/full release gate for Data Agent (0 external LLM tokens, compact output)."""
from __future__ import annotations
import argparse
import json
import os
import socket
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
ALWAYS_GUARDS = [
    "tests/test_architecture_layering.py",
    "tests/test_security_secrets.py",
    "tests/test_architecture_hygiene.py",
]
FORBIDDEN_STAGED_PREFIXES = ("out/", ".cache/", ".env", "config/local.json", "refs/")


def _changed_files(base: str | None = None) -> list[str]:
    files: set[str] = set()
    wt = subprocess.run(["git", "status", "--porcelain"], cwd=ROOT, capture_output=True, text=True).stdout
    for line in wt.splitlines():
        if len(line) >= 4:
            path = line[3:].strip()
            if " -> " in path:
                path = path.split(" -> ", 1)[1].strip()
            files.add(path.replace("\\", "/"))
    if base:
        diff = subprocess.run(["git", "diff", "--name-only", base, "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout
        for line in diff.splitlines():
            if line.strip():
                files.add(line.strip().replace("\\", "/"))
    return sorted(files)


def _map_tests(changed: list[str]) -> list[str]:
    selected: list[str] = list(ALWAYS_GUARDS)

    def add_glob(pattern: str) -> None:
        for p in sorted(ROOT.glob(pattern)):
            rel = p.relative_to(ROOT).as_posix()
            if rel not in selected:
                selected.append(rel)

    for path in changed:
        if path.startswith("tests/test_") and path.endswith(".py") and (ROOT / path).is_file():
            if path not in selected:
                selected.append(path)
        elif path.startswith("src/enterprise_data_agent/connector.py"):
            add_glob("tests/test_connector_*.py")
            add_glob("tests/test_multi_engine_*.py")
        elif path.startswith("src/enterprise_data_agent/config.py"):
            add_glob("tests/test_architecture_layering.py")
        elif path.startswith("src/enterprise_data_agent/catalog/"):
            add_glob("tests/test_catalog_*.py")
            add_glob("tests/test_plan_validator_and_executor.py")
        elif path.startswith("src/enterprise_data_agent/onboard/") or path == "src/enterprise_data_agent/cli.py":
            add_glob("tests/test_onboard_*.py")
            add_glob("tests/test_multi_engine_*.py")
        elif path.startswith("src/enterprise_data_agent/retrieve/"):
            add_glob("tests/test_preflight_*.py")
            add_glob("tests/test_retrieval_*.py")
            add_glob("tests/test_hybrid_*.py")
        elif path.startswith("src/enterprise_data_agent/plan/"):
            add_glob("tests/test_plan_*.py")
            add_glob("tests/test_planner.py")
        elif path.startswith("src/enterprise_data_agent/agent/") or path == "src/enterprise_data_agent/__main__.py":
            add_glob("tests/test_agent_memory_and_fc.py")
            add_glob("tests/test_agent_analytics_and_redlines.py")
            add_glob("tests/test_agent_registry_and_loop.py")
            add_glob("tests/test_derived_analysis.py")
        elif path.startswith("src/enterprise_data_agent/eval/"):
            add_glob("tests/test_multi_engine_*.py")
            add_glob("tests/test_agent_analytics_and_redlines.py")
        elif path == "config/default.json":
            add_glob("tests/test_agent_memory_and_fc.py")
            add_glob("tests/test_multi_engine_*.py")
    return selected


def _tcp_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=1.0):
            return True
    except OSError:
        return False


def _run_pytest(targets: list[str], env_override: dict[str, str | None] | None = None) -> tuple[bool, str]:
    env = dict(os.environ)
    if env_override:
        for k, v in env_override.items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = v
    cmd = [sys.executable, "-m", "pytest", "-q", *targets]
    proc = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True)
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    tail = lines[-1] if lines else (proc.stderr.strip().splitlines()[-1] if proc.stderr.strip() else f"exit={proc.returncode}")
    if proc.returncode != 0:
        failed = [ln for ln in lines if ln.startswith("FAILED ")]
        if failed:
            tail = f"{tail} | {'; '.join(failed[:3])}"
    return proc.returncode == 0, tail


def main() -> int:
    p = argparse.ArgumentParser(description="Diff-aware fast/full release gate (0 external LLM tokens).")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--changed", action="store_true", help="Run prompt caps, cli validate, guards, and diff-mapped tests only (default)")
    mode.add_argument("--full", action="store_true", help="Run full pytest suite (dual live+offline when local MySQL is reachable)")
    p.add_argument("--base", default=None, help="Optional git base ref for --changed (e.g. HEAD~1)")
    args = p.parse_args()
    full = bool(args.full)

    changed = _changed_files(args.base)
    results: list[tuple[str, bool, str]] = []

    # 1) Prompt length caps
    cfg = json.loads((ROOT / "config" / "default.json").read_text(encoding="utf-8"))
    n_len = len(str(cfg["model"].get("native_tool_prompt") or ""))
    l_len = len(str(cfg["model"].get("tool_prompt") or ""))
    results.append(("prompt_caps", n_len < 1000 and l_len < 1600, f"native={n_len}/1000 legacy={l_len}/1600"))

    # 2) cli validate
    val = subprocess.run(
        [sys.executable, "-m", "enterprise_data_agent.cli", "validate", "--pack", "models", "--catalog", "warehouse/catalog_coexist.json"],
        cwd=ROOT, capture_output=True, text=True,
    )
    results.append(("cli_validate", val.returncode == 0, "0 errors" if val.returncode == 0 else val.stdout.strip()[:120]))

    # 3) Dirty / forbidden path hygiene check
    staged = subprocess.run(["git", "diff", "--cached", "--name-only"], cwd=ROOT, capture_output=True, text=True).stdout.splitlines()
    bad_staged = [s for s in staged if any(s.replace("\\", "/").startswith(pref) for pref in FORBIDDEN_STAGED_PREFIXES)]
    results.append(("staged_hygiene", not bad_staged, "clean" if not bad_staged else f"FORBIDDEN staged: {bad_staged}"))

    # 4) Pytest (fast changed vs full)
    if not full:
        targets = _map_tests(changed)
        ok, summary = _run_pytest(targets)
        results.append((f"pytest_changed({len(targets)})", ok, summary))
    else:
        mysql_up = _tcp_open("127.0.0.1", 3306) and bool(os.environ.get("BIRD_MYSQL_PASSWORD"))
        if mysql_up:
            ok_live, sum_live = _run_pytest([], {"BIRD_MYSQL_HOST": "127.0.0.1"})
            results.append(("pytest_full_mysql", ok_live, sum_live))
        else:
            results.append(("pytest_full_mysql", True, "skipped (127.0.0.1:3306 offline or BIRD_MYSQL_PASSWORD unset)"))
        ok_off, sum_off = _run_pytest([], {"BIRD_MYSQL_HOST": None, "BIRD_MYSQL_PASSWORD": None})
        results.append(("pytest_full_offline", ok_off, sum_off))

    mode_label = "FULL" if full else "CHANGED"
    print(f"=== RELEASE GATE [{mode_label}] (changed_files={len(changed)}, external_llm_tokens=0) ===")
    for name, ok, detail in results:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name:22s}: {detail}")
    all_ok = all(ok for _, ok, _ in results)
    print(f"GATE_STATUS = {'PASS' if all_ok else 'FAIL'}")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
