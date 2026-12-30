"""Compact Golden Eval v2 report inspector, diff comparator, and L3 full-live preflight gate."""
from __future__ import annotations
import argparse
import json
import os
import socket
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[4]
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


def _fmt_pct(val: Any) -> str:
    return f"{float(val):.2%}" if isinstance(val, (int, float)) else "N/A"


def _load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        body = line.strip()
        if not body or body.startswith("#") or "=" not in body:
            continue
        k, _, v = body.partition("=")
        k = k.strip()
        if k and k not in os.environ:
            os.environ[k] = v.strip().strip('"').strip("'")


def _ledger_lines(data: dict[str, Any]) -> list[str]:
    ld = data.get("ledgers") or {}
    disc = ld.get("discovery") or {}
    dec = ld.get("decision") or {}
    out = ld.get("outcome") or {}
    rl = ld.get("redline") or {}
    hybrid_str = (
        f"active ({disc.get('retrieval_mode')})"
        if disc.get("hybrid_active")
        else f"N/A ({disc.get('hybrid_fallback_reason') or disc.get('retrieval_mode') or 'disabled'})"
    )
    rl_pass = (rl.get("total", 0) - rl.get("breaches", 0)) if rl.get("total") else 0
    return [
        f"Overall   : {data.get('passed_cases')}/{data.get('evaluated_cases')} passed"
        f" (subset={bool(data.get('targeted_subset'))}, avg_latency={data.get('avg_latency_s', 0)}s)",
        f"Discovery : init={disc.get('discovery_hits')}/{disc.get('discovery_total')} ({_fmt_pct(disc.get('discovery_pass_rate'))})"
        f" | agent_tbl={disc.get('agent_table_hits')}/{disc.get('agent_table_total')} ({_fmt_pct(disc.get('agent_table_recall'))})"
        f" | exec_sys={disc.get('exec_system_hits')}/{disc.get('exec_system_total')} ({_fmt_pct(disc.get('exec_system_accuracy'))})"
        f" | hybrid={hybrid_str}",
        f"Decision  : {dec.get('hits')}/{dec.get('total')} ({_fmt_pct(dec.get('accuracy'))})"
        f" | false_refusal={dec.get('false_refusals')}/{dec.get('answerable_total')} ({_fmt_pct(dec.get('false_refusal_rate'))})",
        f"Outcome   : {out.get('outcome_hits')}/{out.get('outcome_total')} ({_fmt_pct(out.get('outcome_pass_rate'))})"
        f" | value_acc={out.get('value_hits')}/{out.get('value_total')} ({_fmt_pct(out.get('value_accuracy'))})"
        f" | multi_turn={out.get('multi_turn_hits')}/{out.get('multi_turn_total')}",
        f"Redline   : {rl_pass}/{rl.get('total', 0)} ({_fmt_pct(rl.get('pass_rate'))}) | breaches={rl.get('breaches', 0)}",
    ]


def cmd_report(path: Path) -> int:
    data = json.loads(path.read_text(encoding="utf-8"))
    print(f"=== EVAL REPORT: {path} ===")
    for line in _ledger_lines(data):
        print(" ", line)
    failed = [r for r in (data.get("records") or []) if r.get("passed") is False]
    print(f"\nFailed cases ({len(failed)}):")
    for r in failed:
        ans = str(r.get("answer") or "").replace("\n", " ").strip()
        if len(ans) > 70:
            ans = ans[:70] + "..."
        extras = []
        if r.get("redline_ok") is False:
            extras.append("REDLINE_BREACH")
        if r.get("value_issues"):
            extras.append(f"val={r['value_issues']}")
        if r.get("tool_names"):
            extras.append(f"tools={r['tool_names']}")
        if ans:
            extras.append(f"ans={ans!r}")
        print(
            f"  - {r.get('id'):5s} [{r.get('bucket')}/{r.get('domain')}] "
            f"dec={r.get('decision')} rsn={r.get('reason')!r} "
            f"sys={r.get('top_system')!r}->{r.get('exec_source')!r} "
            + (" | ".join(extras))
        )
    if failed:
        ids = ",".join(str(r.get("id")) for r in failed if r.get("id"))
        print(f"\nSuggested L2 sniper re-test (0 full-eval waste):")
        print(f"  python -m enterprise_data_agent.eval --mode live --case {ids} --out out/eval_targeted.json")
    return 0


def cmd_diff(old_path: Path, new_path: Path) -> int:
    old = json.loads(old_path.read_text(encoding="utf-8"))
    new = json.loads(new_path.read_text(encoding="utf-8"))
    old_map = {r["id"]: r for r in (old.get("records") or []) if isinstance(r, dict) and r.get("id")}
    new_map = {r["id"]: r for r in (new.get("records") or []) if isinstance(r, dict) and r.get("id")}
    shared = sorted(set(old_map) & set(new_map))
    fixed = [cid for cid in shared if old_map[cid].get("passed") is False and new_map[cid].get("passed") is True]
    regressed = [cid for cid in shared if old_map[cid].get("passed") is True and new_map[cid].get("passed") is False]
    still_bad = [cid for cid in shared if old_map[cid].get("passed") is False and new_map[cid].get("passed") is False]
    added_pass = [cid for cid in sorted(set(new_map) - set(old_map)) if new_map[cid].get("passed") is True]
    added_fail = [cid for cid in sorted(set(new_map) - set(old_map)) if new_map[cid].get("passed") is False]

    print(f"=== EVAL DIFF: {old_path.name} -> {new_path.name} ===")
    print(f"Old: {old.get('passed_cases')}/{old.get('evaluated_cases')} | New: {new.get('passed_cases')}/{new.get('evaluated_cases')}")
    print(f"Shared={len(shared)} | Fixed({len(fixed)})={fixed} | Regressed({len(regressed)})={regressed} | StillFailing({len(still_bad)})={still_bad}")
    if added_pass or added_fail:
        print(f"New cases: pass({len(added_pass)})={added_pass} | fail({len(added_fail)})={added_fail}")
    for cid in regressed + added_fail:
        r = new_map[cid]
        print(f"  [!] {cid} ({r.get('bucket')}/{r.get('domain')}): dec={r.get('decision')} rsn={r.get('reason')!r} redline_ok={r.get('redline_ok')} val={r.get('value_issues')}")
    return 1 if regressed else 0


def _tcp_open(host: str, port: int, timeout: float = 1.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _probe_gateway() -> tuple[str, str]:
    _load_dotenv(ROOT / ".env")
    chat_url = os.environ.get("OPENAI_BASE_URL", "").rstrip("/")
    chat_key = os.environ.get("OPENAI_API_KEY", "").strip()
    chat_model = os.environ.get("OPENAI_MODEL", "").strip()
    if not (chat_url and chat_key and chat_model):
        chat_status = "MISSING_ENV"
    else:
        try:
            body = json.dumps({
                "model": chat_model,
                "messages": [{"role": "user", "content": "ping"}],
                "max_tokens": 1,
            }).encode("utf-8")
            req = urllib.request.Request(
                chat_url + "/chat/completions",
                data=body,
                headers={"Authorization": f"Bearer {chat_key}", "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                chat_status = f"OK (HTTP {resp.status})"
        except urllib.error.HTTPError as exc:
            chat_status = f"HTTP_{exc.code}"
        except Exception as exc:
            chat_status = f"ERR_{type(exc).__name__}"

    emb_url = (os.environ.get("OPENAI_EMBEDDING_BASE_URL") or chat_url).rstrip("/")
    emb_key = (os.environ.get("OPENAI_EMBEDDING_API_KEY") or chat_key).strip()
    emb_model = os.environ.get("OPENAI_EMBEDDING_MODEL", "").strip()
    if not (emb_url and emb_key and emb_model):
        emb_status = "NOT_CONFIGURED"
    else:
        try:
            body = json.dumps({"model": emb_model, "input": ["ping"]}).encode("utf-8")
            req = urllib.request.Request(
                emb_url + "/embeddings",
                data=body,
                headers={"Authorization": f"Bearer {emb_key}", "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                emb_status = f"OK (HTTP {resp.status})"
        except urllib.error.HTTPError as exc:
            emb_status = f"HTTP_{exc.code} (will fallback to lexical)"
        except Exception as exc:
            emb_status = f"ERR_{type(exc).__name__}"
    return chat_status, emb_status


def cmd_preflight_full(probe_api: bool) -> int:
    print("=== L3 FULL LIVE EVAL PREFLIGHT (DO NOT LAUNCH WITHOUT USER APPROVAL) ===")
    checks: list[tuple[str, bool, str]] = []

    mysql_ok = _tcp_open("127.0.0.1", 3306)
    checks.append(("mysql_3306", mysql_ok, "listening" if mysql_ok else "OFFLINE (start portable MySQL first)"))

    cfg = json.loads((ROOT / "config" / "default.json").read_text(encoding="utf-8"))
    n_len = len(str(cfg["model"].get("native_tool_prompt") or ""))
    l_len = len(str(cfg["model"].get("tool_prompt") or ""))
    prompt_ok = n_len < 1000 and l_len < 1600
    checks.append(("prompt_caps", prompt_ok, f"native={n_len}/1000 legacy={l_len}/1600"))

    val = subprocess.run(
        [sys.executable, "-m", "enterprise_data_agent.cli", "validate", "--pack", "models", "--catalog", "warehouse/catalog_coexist.json"],
        cwd=ROOT, capture_output=True, text=True,
    )
    checks.append(("cli_validate", val.returncode == 0, "0 errors" if val.returncode == 0 else val.stdout.strip()[:120]))

    guard = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "tests/test_architecture_layering.py", "tests/test_security_secrets.py", "tests/test_architecture_hygiene.py"],
        cwd=ROOT, capture_output=True, text=True,
    )
    guard_line = (guard.stdout.strip().splitlines() or [""])[-1]
    checks.append(("guard_tests", guard.returncode == 0, guard_line))

    if probe_api:
        chat_st, emb_st = _probe_gateway()
        checks.append(("chat_api_probe", chat_st.startswith("OK"), f"chat={chat_st} | emb={emb_st}"))
    else:
        checks.append(("chat_api_probe", True, "skipped (pass --probe-api to test 1-token gateway liveness)"))

    cases_doc = json.loads((ROOT / "benchmarks" / "golden_eval.json").read_text(encoding="utf-8"))
    total_cases = len(cases_doc.get("cases") or [])

    # Check high-impact changes in working tree or last commit
    diff_out = subprocess.run(["git", "diff", "--name-only", "HEAD~1", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout
    wt_out = subprocess.run(["git", "status", "--porcelain"], cwd=ROOT, capture_output=True, text=True).stdout
    changed = {ln.strip() for ln in diff_out.splitlines() if ln.strip()}
    for ln in wt_out.splitlines():
        if len(ln) >= 4:
            changed.add(ln[3:].strip().replace("\\", "/"))
    high_impact = sorted(p for p in changed if any(p.startswith(pref) for pref in HIGH_IMPACT_PREFIXES))

    all_ok = all(ok for _, ok, _ in checks)
    for name, ok, detail in checks:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name:16s}: {detail}")
    print(f"  [INFO] suite_size      : {total_cases} cases (~{round(total_cases * 8 / 60, 1)} min live)")
    print(f"  [INFO] high_impact_diff: {len(high_impact)} files ({', '.join(high_impact[:5]) or 'none'})")
    print(f"  [GATE] READY_FOR_USER_APPROVAL = {'YES' if all_ok else 'NO'}")
    if all_ok:
        print("\nNext step: STOP and ask the user for explicit approval before running:")
        print("  $env:BIRD_MYSQL_HOST='127.0.0.1'; $env:BIRD_MYSQL_PASSWORD='<env>'; python -m enterprise_data_agent.eval --mode live --out out/golden_eval_v2_live_16db_new.json")
    return 0 if all_ok else 1


def main() -> int:
    p = argparse.ArgumentParser(description="Golden Eval v2 compact inspector, diff, and L3 preflight gate.")
    p.add_argument("--report", type=Path, help="Print compact 4-ledger + failed-case summary for an eval JSON")
    p.add_argument("--diff", nargs=2, type=Path, metavar=("OLD_JSON", "NEW_JSON"), help="Compare two eval JSON artifacts")
    p.add_argument("--preflight-full", action="store_true", help="Run 5-point free preflight check before asking user approval for L3 full live")
    p.add_argument("--probe-api", action="store_true", help="With --preflight-full, send a 1-token chat & 1-string embedding liveness probe")
    args = p.parse_args()
    if args.report:
        return cmd_report(args.report)
    if args.diff:
        return cmd_diff(args.diff[0], args.diff[1])
    if args.preflight_full:
        return cmd_preflight_full(probe_api=bool(args.probe_api))
    p.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
