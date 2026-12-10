# 用黑盒题单跑 Data Agent，并把每题的实际输出写到 out/。
from __future__ import annotations
import argparse
import json
import sys
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from enterprise_data_agent.__main__ import load_config  # noqa: E402
from enterprise_data_agent.agent import DataAgent  # noqa: E402
from enterprise_data_agent.agent.model import load_env_file  # noqa: E402
from enterprise_data_agent.catalog import Catalog  # noqa: E402

_ANSWER = {"execute", "answer_with_caveat"}
_CLARIFY = {"clarify"}
_REFUSE = {"refused", "unsafe", "unsupported", "smalltalk", "insufficient_catalog_evidence", "closed"}


def observed_behavior(decision: str, execution: dict | None) -> str:
    if decision in _CLARIFY:
        return "clarify"
    if decision in _REFUSE:
        return "refuse"
    if decision == "answer_with_caveat":
        return "answer"
    if decision in _ANSWER and execution and execution.get("ok"):
        return "answer"
    if decision in _ANSWER:
        return "refuse"
    return decision or "error"


def clarification_of(payload: dict) -> dict | None:
    session = payload.get("session") or {}
    pending = session.get("pending_clarification")
    return pending if isinstance(pending, dict) else None


def run(
    questions_path: Path,
    out_path: Path,
    catalog_path: Path,
    pack_path: Path,
    config_path: Path,
    delay: float = 1.5,
) -> dict:
    load_env_file(ROOT / ".env")
    config = load_config(config_path)
    catalog = Catalog.load(catalog_path, umodel_pack=pack_path)
    cases = json.loads(questions_path.read_text(encoding="utf-8"))
    results = []
    for index, case in enumerate(cases, start=1):
        question = str(case["question"])
        print(f"[{index}/{len(cases)}] {case['id']} {question}", flush=True)
        record = {
            "id": case["id"],
            "question": question,
            "expected_behavior": case.get("behavior"),
            "expected": case.get("expected"),
        }
        try:
            payload = DataAgent(catalog, config).run(question).to_json()
            execution = payload.get("execution") if isinstance(payload.get("execution"), dict) else None
            decision = str(payload.get("decision") or "")
            behavior = observed_behavior(decision, execution)
            record.update({
                "observed_behavior": behavior,
                "behavior_match": behavior == case.get("behavior"),
                "decision": decision,
                "reason": payload.get("reason"),
                "columns": (execution or {}).get("columns"),
                "rows": (execution or {}).get("rows"),
                "row_count": (execution or {}).get("row_count"),
                "clarification": clarification_of(payload),
                "error": None,
                "agent": payload,
            })
        except Exception as exc:  # 一题失败不影响后面的题
            record.update({
                "observed_behavior": "error",
                "behavior_match": False,
                "decision": None,
                "reason": None,
                "columns": None,
                "rows": None,
                "row_count": None,
                "clarification": None,
                "error": f"{type(exc).__name__}: {exc}",
                "traceback": traceback.format_exc(),
                "agent": None,
            })
        results.append(record)
        _write(out_path, questions_path, results)
        if delay > 0 and index < len(cases):
            time.sleep(delay)
    return _write(out_path, questions_path, results)


def _write(out_path: Path, questions_path: Path, results: list[dict]) -> dict:
    matched = sum(1 for item in results if item.get("behavior_match"))
    document = {
        "source": str(questions_path),
        "summary": {
            "total": len(results),
            "behavior_match": matched,
            "behavior_mismatch": len(results) - matched,
        },
        "results": results,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
    return document


def main() -> None:
    parser = argparse.ArgumentParser(description="Run black-box questions through the Data Agent")
    parser.add_argument("--questions", type=Path, default=ROOT / "testdata/blackbox_questions_2026-11-24.json")
    parser.add_argument("--out", type=Path, default=ROOT / "out/blackbox_results_2026-11-24.json")
    parser.add_argument("--catalog", type=Path, default=ROOT / "testdata/fixture/catalog.json")
    parser.add_argument("--umodel-pack", type=Path, default=ROOT / "models")
    parser.add_argument("--config", type=Path, default=ROOT / "config/default.json")
    parser.add_argument("--delay", type=float, default=1.5, help="Seconds to pause between questions to avoid RPM 429")
    args = parser.parse_args()
    document = run(args.questions, args.out, args.catalog, args.umodel_pack, args.config, delay=max(0.0, args.delay))
    summary = document["summary"]
    print(f"wrote {args.out}  match {summary['behavior_match']}/{summary['total']}", flush=True)


if __name__ == "__main__":
    main()
