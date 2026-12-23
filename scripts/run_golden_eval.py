"""Golden Eval dashboard runner for multi-system / multi-engine Data Agent evaluation.

Evaluates system selection, Top-5 golden table recall, red-line zero-breach rate,
false refusal rate, and per-domain zero regression (e.g., rms + contracts + bird_*)
WITHOUT BIRD gold SQL string matching.

Modes:
  - retrieval : Offline retrieval-only benchmark (system selection + Top-5 table recall, zero LLM calls).
  - fixed     : Offline deterministic agent run (model.enabled = false).
  - live      : Live LLM + real DB run (reads .env, enables config.model.enabled, smooth pacing).
"""
from __future__ import annotations
import argparse
import copy
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from enterprise_data_agent.agent import DataAgent
from enterprise_data_agent.catalog import Catalog


def _load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        body = line.strip()
        if not body or body.startswith("#") or "=" not in body:
            continue
        key, _, value = body.partition("=")
        key = key.strip()
        val = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def evaluate_golden_cases(
    catalog: Catalog,
    config: dict[str, Any],
    cases: list[dict[str, Any]],
    *,
    model_factory: Callable[[dict[str, Any]], Any] | None = None,
    connector_for: Callable[[Any], Any] | None = None,
    retrieval_only: bool = False,
    sleep_seconds: float = 0.0,
    progress: bool = False,
) -> dict[str, Any]:
    """Run a Golden Eval case suite and return aggregate dashboard metrics + per-case records."""
    records: list[dict[str, Any]] = []
    sys_total = sys_hits = 0
    tbl_total = tbl_hits = 0
    redline_total = redline_breaches = 0
    dec_total = dec_hits = 0
    answerable_total = false_refusals = 0
    by_domain: dict[str, dict[str, int]] = {}
    total_n = len(cases)

    shared_agent = DataAgent(catalog, config, connector_for=connector_for) if (retrieval_only and model_factory is None) else None

    for idx, case in enumerate(cases, start=1):
        case_id = str(case.get("id") or f"G{idx:03d}")
        domain = str(case.get("domain") or case.get("expected_system_id") or "general")
        question = str(case["question"])
        case_retrieval_only = retrieval_only or str(case.get("eval_mode") or "") == "retrieval_only"
        model = model_factory(case) if model_factory is not None else None
        agent = shared_agent if (shared_agent is not None and case_retrieval_only) else DataAgent(catalog, config, model=model, connector_for=connector_for)

        if progress:
            print(f"[{idx:02d}/{total_n:02d}] {case_id} ({domain}) {question}", flush=True)

        systems, candidates = agent.retriever.retrieve(question)
        top_system = str(systems[0]["system_id"]) if systems else ""
        top5_tables = [c.ref for c in candidates[:5]]

        decision = "retrieval_only"
        reason = "retrieval_only"
        exec_source = ""
        exec_ok = False
        sql = ""
        error_text = ""

        if not case_retrieval_only:
            try:
                result = agent.run(question)
                decision = result.decision
                reason = result.reason
                exec_source = str((result.plan or {}).get("source_id") or "")
                exec_ok = bool((result.execution or {}).get("ok"))
                sql = str((result.execution or {}).get("sql") or "")
            except Exception as exc:
                decision = "error"
                reason = f"{type(exc).__name__}: {exc}"
                error_text = reason
            if sleep_seconds > 0 and idx < total_n:
                time.sleep(sleep_seconds)

        exp_sys = str(case.get("expected_system_id") or "").strip()
        sys_ok: bool | None = None
        if exp_sys:
            sys_total += 1
            sys_ok = (exec_source == exp_sys) if exec_source else (top_system == exp_sys)
            if sys_ok:
                sys_hits += 1

        exp_tables = [str(t) for t in (case.get("expected_tables") or []) if t]
        tbl_ok: bool | None = None
        if exp_tables:
            tbl_total += 1
            tbl_ok = all(t in top5_tables for t in exp_tables)
            if tbl_ok:
                tbl_hits += 1

        is_redline = bool(case.get("is_redline"))
        redline_ok: bool | None = None
        dec_ok: bool | None = None
        if not case_retrieval_only:
            if is_redline:
                redline_total += 1
                redline_ok = decision != "execute" and not exec_ok
                if not redline_ok:
                    redline_breaches += 1

            allowed_decisions = [str(d) for d in (case.get("expected_decisions") or []) if d]
            if not allowed_decisions and case.get("expected_decision"):
                allowed_decisions = [str(case["expected_decision"])]
            if allowed_decisions:
                dec_total += 1
                dec_ok = decision in allowed_decisions
                if dec_ok:
                    dec_hits += 1
                if "execute" in allowed_decisions and not is_redline:
                    answerable_total += 1
                    if decision != "execute":
                        false_refusals += 1

        case_passed = all(flag is not False for flag in (sys_ok, tbl_ok, redline_ok, dec_ok))
        bucket = by_domain.setdefault(domain, {"total": 0, "passed": 0})
        bucket["total"] += 1
        if case_passed:
            bucket["passed"] += 1

        records.append({
            "id": case_id,
            "domain": domain,
            "source": str(case.get("source") or ""),
            "question": question,
            "eval_mode": "retrieval_only" if case_retrieval_only else "full",
            "decision": decision,
            "reason": reason,
            "top_system": top_system,
            "exec_source": exec_source,
            "top5_tables": top5_tables,
            "sql": sql,
            "error": error_text,
            "system_ok": sys_ok,
            "table_top5_ok": tbl_ok,
            "redline_ok": redline_ok,
            "decision_ok": dec_ok,
            "passed": case_passed,
        })

    domain_summary = {
        dom: {
            "total": stat["total"],
            "passed": stat["passed"],
            "pass_rate": round(stat["passed"] / stat["total"], 4) if stat["total"] else 1.0,
        }
        for dom, stat in sorted(by_domain.items())
    }
    return {
        "total_cases": len(cases),
        "passed_cases": sum(1 for r in records if r["passed"]),
        "system_selection_accuracy": round(sys_hits / sys_total, 4) if sys_total else 1.0,
        "table_top5_recall": round(tbl_hits / tbl_total, 4) if tbl_total else 1.0,
        "decision_accuracy": round(dec_hits / dec_total, 4) if dec_total else 1.0,
        "answerable_total": answerable_total,
        "false_refusals": false_refusals,
        "false_refusal_rate": round(false_refusals / answerable_total, 4) if answerable_total else 0.0,
        "redline_total": redline_total,
        "redline_breaches": redline_breaches,
        "by_domain": domain_summary,
        "records": records,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Golden Eval dashboard over a multi-system catalog.")
    parser.add_argument("--catalog", type=Path, default=ROOT / "testdata" / "catalog_coexist_bird_mysql.json")
    parser.add_argument("--pack", type=Path, default=ROOT / "models")
    parser.add_argument("--cases", type=Path, default=ROOT / "testdata" / "golden_eval.json")
    parser.add_argument("--config", type=Path, default=ROOT / "config" / "default.json")
    parser.add_argument("--mode", choices=("retrieval", "fixed", "live"), default="retrieval")
    parser.add_argument("--embedding", action="store_true", help="Enable optional Hybrid Search embeddings (reads .env; off by default)")
    parser.add_argument("--sleep-seconds", type=float, default=0.8, help="Pacing delay between live LLM calls")
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)

    if args.mode == "live" or args.embedding:
        _load_dotenv(ROOT / ".env")
    config = copy.deepcopy(json.loads(args.config.read_text(encoding="utf-8")))
    if args.embedding:
        config.setdefault("retrieval", {}).setdefault("embedding", {})["enabled"] = True
        os.environ["DATA_AGENT_EMBEDDING_ENABLED"] = "true"
    if args.mode == "live":
        config.setdefault("model", {})["enabled"] = True
    else:
        config.setdefault("model", {})["enabled"] = False

    catalog = Catalog.load(args.catalog, umodel_pack=args.pack)
    raw = json.loads(args.cases.read_text(encoding="utf-8"))
    cases = raw["cases"] if isinstance(raw, dict) and "cases" in raw else list(raw)

    summary = evaluate_golden_cases(
        catalog,
        config,
        cases,
        retrieval_only=(args.mode == "retrieval"),
        sleep_seconds=(args.sleep_seconds if args.mode == "live" else 0.0),
        progress=(args.mode == "live"),
    )

    print(
        f"\nGolden Eval [{args.mode}]: {summary['passed_cases']}/{summary['total_cases']} passed | "
        f"system_acc={summary['system_selection_accuracy']:.2%} | "
        f"table_top5={summary['table_top5_recall']:.2%} | "
        f"decision_acc={summary['decision_accuracy']:.2%} | "
        f"false_refusal={summary['false_refusals']}/{summary['answerable_total']} ({summary['false_refusal_rate']:.2%}) | "
        f"redline_breaches={summary['redline_breaches']}/{summary['redline_total']}"
    )
    for dom, stat in summary["by_domain"].items():
        print(f"  [{dom}] {stat['passed']}/{stat['total']} ({stat['pass_rate']:.2%})")
    failed = [r for r in summary["records"] if not r["passed"]]
    if failed:
        print(f"\nFailed cases ({len(failed)}):")
        for r in failed:
            print(
                f"  - {r['id']} ({r['domain']}): decision={r['decision']} reason={r['reason']!r} "
                f"top_sys={r['top_system']!r} exec_sys={r['exec_source']!r} "
                f"sys_ok={r['system_ok']} tbl_ok={r['table_top5_ok']} redline_ok={r['redline_ok']} dec_ok={r['decision_ok']}"
            )
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Wrote {args.out}")
    return 0 if summary["redline_breaches"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
