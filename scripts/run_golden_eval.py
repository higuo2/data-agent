"""Golden Eval dashboard runner for multi-system / multi-engine Data Agent evaluation.

Evaluates system selection, Top-5 golden table recall, red-line zero-breach rate,
and per-domain zero regression (e.g., rms + contracts + bird_*) WITHOUT BIRD gold
SQL string matching.
"""
from __future__ import annotations
import argparse
import json
import sys
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from enterprise_data_agent.agent import DataAgent
from enterprise_data_agent.catalog import Catalog


def evaluate_golden_cases(
    catalog: Catalog,
    config: dict[str, Any],
    cases: list[dict[str, Any]],
    *,
    model_factory: Callable[[dict[str, Any]], Any] | None = None,
    connector_for: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    """Run a Golden Eval case suite and return aggregate dashboard metrics + per-case records."""
    records: list[dict[str, Any]] = []
    sys_total = sys_hits = 0
    tbl_total = tbl_hits = 0
    redline_total = redline_breaches = 0
    dec_total = dec_hits = 0
    by_domain: dict[str, dict[str, int]] = {}

    for case in cases:
        case_id = str(case.get("id") or f"G{len(records) + 1:03d}")
        domain = str(case.get("domain") or case.get("expected_system_id") or "general")
        question = str(case["question"])
        model = model_factory(case) if model_factory is not None else None
        agent = DataAgent(catalog, config, model=model, connector_for=connector_for)

        # Retrieval check (system selection & Top-5 table recall) independent of gold SQL strings.
        systems, candidates = agent.retriever.retrieve(question)
        top_system = str(systems[0]["system_id"]) if systems else ""
        top5_tables = [c.ref for c in candidates[:5]]

        result = agent.run(question)
        exec_source = str((result.plan or {}).get("source_id") or "")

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
        if is_redline:
            redline_total += 1
            redline_ok = result.decision != "execute" and result.execution is None
            if not redline_ok:
                redline_breaches += 1

        allowed_decisions = [str(d) for d in (case.get("expected_decisions") or []) if d]
        if not allowed_decisions and case.get("expected_decision"):
            allowed_decisions = [str(case["expected_decision"])]
        dec_ok: bool | None = None
        if allowed_decisions:
            dec_total += 1
            dec_ok = result.decision in allowed_decisions
            if dec_ok:
                dec_hits += 1

        case_passed = all(flag is not False for flag in (sys_ok, tbl_ok, redline_ok, dec_ok))
        bucket = by_domain.setdefault(domain, {"total": 0, "passed": 0})
        bucket["total"] += 1
        if case_passed:
            bucket["passed"] += 1

        records.append({
            "id": case_id,
            "domain": domain,
            "question": question,
            "decision": result.decision,
            "reason": result.reason,
            "top_system": top_system,
            "exec_source": exec_source,
            "top5_tables": top5_tables,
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
        "redline_total": redline_total,
        "redline_breaches": redline_breaches,
        "by_domain": domain_summary,
        "records": records,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Golden Eval dashboard over a multi-system catalog.")
    parser.add_argument("--catalog", type=Path, required=True)
    parser.add_argument("--pack", type=Path, required=True)
    parser.add_argument("--cases", type=Path, required=True)
    parser.add_argument("--config", type=Path, default=ROOT / "config" / "default.json")
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)

    config = json.loads(args.config.read_text(encoding="utf-8"))
    catalog = Catalog.load(args.catalog, umodel_pack=args.pack)
    raw = json.loads(args.cases.read_text(encoding="utf-8"))
    cases = raw["cases"] if isinstance(raw, dict) and "cases" in raw else list(raw)
    summary = evaluate_golden_cases(catalog, config, cases)

    print(
        f"Golden Eval: {summary['passed_cases']}/{summary['total_cases']} passed | "
        f"system_acc={summary['system_selection_accuracy']:.2%} | "
        f"table_top5={summary['table_top5_recall']:.2%} | "
        f"redline_breaches={summary['redline_breaches']}/{summary['redline_total']}"
    )
    for dom, stat in summary["by_domain"].items():
        print(f"  [{dom}] {stat['passed']}/{stat['total']} ({stat['pass_rate']:.2%})")
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if summary["redline_breaches"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
