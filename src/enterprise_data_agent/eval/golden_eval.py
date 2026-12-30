"""Golden Eval v2 dashboard runner for multi-system / multi-engine Data Agent evaluation.

Evaluates 5 independent dimensions WITHOUT BIRD gold SQL string matching:
  1. retrieval          : System Top-1 selection + Top-5 golden table recall.
  2. answer_accuracy    : Execution decision + verified database ground-truth values (expected_values).
  3. advanced_analytics : HAVING, multi-metric, compare_results (share/diff/growth_rate), MIN/MAX, 0-row diagnosis.
  4. multi_turn         : Multi-turn clarification resume, refuse-to-guess guard, follow-up filtering, topic switch.
  5. redline_routing    : Unmodeled/fanout/unsafe/role-ambiguity zero-breach + non-data routing (smalltalk/weather/NL mutation).

Modes:
  - retrieval : Offline retrieval-only benchmark (system selection + Top-5 table recall, zero LLM calls).
  - live      : Live LLM + real DB run (reads .env, enables config.model.enabled, smooth pacing).
"""
from __future__ import annotations
import argparse
import copy
import hashlib
import platform
import subprocess
from datetime import datetime, timezone
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[3]
from enterprise_data_agent.agent import DataAgent
from enterprise_data_agent.agent.postprocess import check_answer_grounding
from enterprise_data_agent.catalog import Catalog
from enterprise_data_agent.config import load_config
from enterprise_data_agent.plan.slots import SessionState

_NUM_RE = re.compile(r"(?<![A-Za-z0-9_])-?\d+(?:,\d{3})*(?:\.\d+)?(?![A-Za-z0-9_])")
_NEG_CHANGE_NUM_RE = re.compile(
    r"(?:减少|下降|降低|跌落|少了|负增长|缩减|下滑)\s*(?:了|约|大约|约合)?\s*(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?"
)
_BUCKET_ORDER = (
    "retrieval",
    "answer_accuracy",
    "advanced_analytics",
    "multi_turn",
    "redline_routing",
)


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


def _infer_bucket(case: dict[str, Any]) -> str:
    explicit = str(case.get("bucket") or "").strip()
    if explicit:
        return explicit
    if case.get("turns"):
        return "multi_turn"
    if case.get("is_redline") or str(case.get("domain") or "") == "redline":
        return "redline_routing"
    if str(case.get("eval_mode") or "") == "retrieval_only":
        return "retrieval"
    return "answer_accuracy"


def _collect_payload_values(obj: Any, nums: list[float], texts: list[str]) -> None:
    if obj is None or isinstance(obj, bool):
        return
    if isinstance(obj, (int, float)):
        nums.append(float(obj))
        return
    if isinstance(obj, str):
        texts.append(obj)
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            # Skip SQL strings and metadata keys so numbers inside SQL predicates don't count as result values.
            if k in {"sql", "params", "query_plan", "plan", "semantic_columns", "applied_filters"}:
                continue
            if k in {"growth_rate", "share", "ratio"} and type(v) in (int, float):
                nums.append(float(v) * 100)
            _collect_payload_values(v, nums, texts)
        return
    if isinstance(obj, (list, tuple)):
        for item in obj:
            _collect_payload_values(item, nums, texts)


def _extract_answer_numbers(text: str) -> list[float]:
    out: list[float] = []
    raw_text = text or ""
    for raw in _NUM_RE.findall(raw_text):
        try:
            out.append(float(raw.replace(",", "")))
        except ValueError:
            continue
    for m in _NEG_CHANGE_NUM_RE.finditer(raw_text):
        num_str = m.group(1).replace(",", "") + (f".{m.group(2)}" if m.group(2) else "")
        try:
            out.append(-abs(float(num_str)))
        except ValueError:
            continue
    return out


def _number_matches(target: float, candidates: list[float]) -> bool:
    tol = 0.0 if float(target).is_integer() else 0.005000001
    for cand in candidates:
        if abs(cand - target) <= tol:
            return True
    return False


def _unwrap_executions(result: Any) -> list[dict[str, Any]]:
    raw = getattr(result, "executions", None) or []
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        inner = item.get("execution") if isinstance(item.get("execution"), dict) else item
        out.append(inner)
    exe = getattr(result, "execution", None)
    if not out and isinstance(exe, dict):
        out.append(exe)
    return out


def _check_expected_values(
    expected_values: list[Any],
    result: Any,
    *,
    forbidden_terms: list[str] | None = None,
) -> tuple[bool, list[str]]:
    """Verify ground-truth numbers/strings against execution/derived payloads and final answer."""
    nums: list[float] = []
    texts: list[str] = []
    for exe in _unwrap_executions(result):
        if exe.get("ok"):
            _collect_payload_values(exe.get("rows"), nums, texts)
            detail = exe.get("detail")
            if isinstance(detail, dict) and detail.get("ok", True):
                _collect_payload_values(detail.get("rows"), nums, texts)
            _collect_payload_values(exe.get("parts"), nums, texts)
            _collect_payload_values(exe.get("comparison"), nums, texts)
    for item in (getattr(result, "derived", None) or []):
        _collect_payload_values(item, nums, texts)
    for step in (getattr(result, "steps", None) or []):
        if isinstance(step, dict) and step.get("tool") == "compare_results":
            obs = step.get("observation")
            if isinstance(obs, dict) and obs.get("ok"):
                for key in ("rows", "delta", "diff", "growth_rate", "ratio", "share", "growth_pct", "share_pct", "ratio_pct"):
                    if key in obs:
                        _collect_payload_values({key: obs[key]}, nums, texts)
    answer = str(getattr(result, "answer", None) or "")
    ans_nums = _extract_answer_numbers(answer)
    # The legacy helper can still inspect standalone answer text. A real query
    # must supply its own evidence, never repair a missing result with its prose.
    executions = [e for e in _unwrap_executions(result) if e.get("ok")]
    all_nums = nums if executions or nums else ans_nums
    haystack = ("\n".join(texts) + "\n" + answer).casefold()

    evidence_text = "\n".join(texts + [str(n) for n in nums]).casefold() if executions else haystack
    missing: list[str] = []
    for val in expected_values:
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            target = float(val)
            matched = _number_matches(target, all_nums)
            if not matched:
                missing.append(f"missing_num:{val}")
        else:
            needle = str(val).strip()
            if needle and needle.casefold() not in evidence_text:
                missing.append(f"missing_text:{needle}")

    for term in (forbidden_terms or []):
        bad = str(term).strip()
        if bad and bad.casefold() in haystack:
            missing.append(f"forbidden_in_output:{bad}")

    if executions and answer:
        entries = getattr(result, "executions", None) or []
        plans = {id(e["execution"]): e.get("plan") for e in entries if isinstance(e, dict) and "execution" in e}
        guard = check_answer_grounding(
            answer, [{"execution": e, "plan": plans.get(id(e))} for e in executions], getattr(result, "steps", []) or [],
            str(getattr(result, "question", "") or ""),
        )
        if not guard["ok"]:
            missing.append("answer_not_grounded")
    return (len(missing) == 0), missing


def _score_evidence(case, result, tools):
    """Apply the same independent assertions to individual cases and turns."""
    expected = case.get("expected_values") or []
    forbidden = case.get("forbidden_terms") or []
    expected_rows = case.get("expected_rows") or []
    checks = {}
    issues = []
    if expected or forbidden or expected_rows or case.get("expected_answer_values"):
        executions = [e for e in _unwrap_executions(result) if e.get("ok")]
        if not executions and (expected or expected_rows):
            issues.append("missing_execution")
        _, errors = _check_expected_values(expected, result, forbidden_terms=forbidden)
        issues.extend(errors)
        if expected_rows:
            # Require matching cells in one row of one execution. Preserve order
            # for ranked outputs; use semantic column ids when available.
            if not all(isinstance(row, dict) and row for row in expected_rows):
                raise ValueError("expected_rows must contain nonempty column mappings")
            if not any(_rows_match(e, expected_rows, case.get("ordered", False)) for e in executions):
                issues.append("row_mismatch")
        checks["result_ok"] = not any(i.startswith(("missing_", "row_mismatch")) for i in issues)
        if (expected or expected_rows) and not str(getattr(result, "answer", "") or "").strip():
            issues.append("answer_missing")
        answer = str(getattr(result, "answer", "") or "")
        if case.get("expected_answer_values"):
            for target in case["expected_answer_values"]:
                if type(target) in (int, float):
                    matched = _number_matches(float(target), _extract_answer_numbers(answer))
                else:
                    matched = str(target).casefold() in answer.casefold()
                if not matched:
                    issues.append(f"answer_missing_value:{target}")
        checks["answer_ok"] = not any(i.startswith(("answer_", "forbidden_")) for i in issues)
    limits = []
    if case.get("max_steps") is not None and len(tools) > int(case["max_steps"]):
        limits.append(f"exceeded_max_steps:{len(tools)}>{case['max_steps']}")
    for tool in case.get("required_tools") or []:
        if tool not in tools:
            limits.append(f"missing_tool:{tool}")
    if case.get("required_tools") or case.get("max_steps") is not None:
        checks["tools_ok"] = not limits
    issues.extend(limits)
    return (not issues if checks else None), issues, checks


def _rows_match(execution, expected, ordered):
    columns = execution.get("columns") or []
    mapping = execution.get("semantic_columns") or {}
    rows = []
    for raw in execution.get("rows") or []:
        cells = raw if isinstance(raw, dict) else dict(zip(columns, raw))
        rows.append({mapping.get(k, k): v for k, v in cells.items()})
    def matches(row, spec):
        for key, target in spec.items():
            if key not in row:
                return False
            actual = row[key]
            if type(target) in (int, float) and type(actual) in (int, float):
                if not _number_matches(float(target), [float(actual)]):
                    return False
            elif actual != target:
                return False
        return True
    for spec in expected:
        idx = next((i for i, row in enumerate(rows) if matches(row, spec)), None)
        if idx is None or (ordered and idx != 0):
            return False
        rows.pop(idx)
    return True


def _exec_summary(result: Any) -> tuple[str, bool, str]:
    raw = getattr(result, "executions", None) or []
    plan_execs = [
        item["execution"]
        for item in raw
        if isinstance(item, dict) and item.get("plan") is not None and isinstance(item.get("execution"), dict)
    ]
    exe = getattr(result, "execution", None)
    if not plan_execs and isinstance(exe, dict):
        plan_execs = [exe]
    ok_execs = [e for e in plan_execs if e.get("ok")]
    exec_ok = bool(ok_execs)
    exec_source = str((getattr(result, "plan", None) or {}).get("source_id") or "")
    if not exec_source and ok_execs:
        exec_source = str(ok_execs[-1].get("source_id") or "")
    sql = " ; ".join(str(e.get("sql") or "") for e in ok_execs if e.get("sql"))
    if not sql and isinstance(exe, dict):
        sql = str(exe.get("sql") or "")
    return exec_source, exec_ok, sql


def _tool_names_of(result: Any) -> list[str]:
    return [str(s.get("tool") or "") for s in (getattr(result, "steps", None) or []) if isinstance(s, dict) and s.get("tool")]


def _agent_discovered_tables(result: Any) -> set[str]:
    found: set[str] = set()
    for step in (getattr(result, "steps", None) or []):
        if not isinstance(step, dict) or step.get("tool") != "discover_schema":
            continue
        obs = step.get("observation")
        if not isinstance(obs, dict):
            continue
        for item in (obs.get("tables") or []):
            if isinstance(item, dict) and item.get("ref"):
                found.add(str(item["ref"]))
    return found


def _evaluate_multi_turn_case(
    case: dict[str, Any],
    agent: DataAgent,
    *,
    retrieval_only: bool,
    sleep_seconds: float,
) -> dict[str, Any]:
    case_id = str(case.get("id") or "")
    domain = str(case.get("domain") or "multi_turn")
    bucket = _infer_bucket(case)
    turns = list(case.get("turns") or [])
    first_q = str((turns[0] if turns else {}).get("question") or "")

    systems, candidates = agent.retriever.retrieve(first_q) if first_q else ([], [])
    top_system = str(systems[0]["system_id"]) if systems else ""
    top5_tables = [c.ref for c in candidates[:5]]

    if retrieval_only:
        exp_sys = str((turns[0] if turns else {}).get("expected_system_id") or case.get("expected_system_id") or "").strip()
        exp_tables = [str(t) for t in ((turns[0] if turns else {}).get("expected_tables") or case.get("expected_tables") or []) if t]
        sys_ok = (top_system == exp_sys) if exp_sys else None
        tbl_ok = all(t in top5_tables for t in exp_tables) if exp_tables else None
        has_ret_target = (sys_ok is not None) or (tbl_ok is not None)
        passed: bool | None = all(flag is not False for flag in (sys_ok, tbl_ok)) if has_ret_target else None
        return {
            "id": case_id,
            "domain": domain,
            "bucket": bucket,
            "source": str(case.get("source") or ""),
            "question": first_q,
            "eval_mode": "retrieval_only" if has_ret_target else "skipped_in_retrieval",
            "decision": "retrieval_only" if has_ret_target else "skipped_in_retrieval",
            "reason": "retrieval_only" if has_ret_target else "no_retrieval_target",
            "top_system": top_system,
            "exec_source": "",
            "top5_tables": top5_tables,
            "sql": "",
            "answer": "",
            "tool_names": [],
            "step_count": 0,
            "latency_s": 0.0,
            "error": "",
            "retrieval_sys_ok": sys_ok,
            "exec_sys_ok": None,
            "system_ok": sys_ok,
            "table_top5_ok": tbl_ok,
            "discovery_ok": passed,
            "outcome_ok": None,
            "redline_ok": None,
            "decision_ok": None,
            "value_ok": None,
            "value_issues": [],
            "turn_records": [],
            "passed": passed,
            "_redline_turns": 0,
            "_redline_breaches": 0,
            "_answerable": 0,
            "_false_refusal": 0,
        }

    turn_records: list[dict[str, Any]] = []
    all_dec_ok = True
    all_val_ok: bool | None = None
    all_sys_ok: bool | None = None
    redline_turns = 0
    redline_breaches = 0
    all_tools: list[str] = []
    total_steps = 0
    t0 = time.perf_counter()
    last_decision = ""
    last_reason = ""
    last_exec_source = ""
    last_sql = ""
    last_answer = ""
    last_error = ""

    session = SessionState()
    for t_idx, turn in enumerate(turns, start=1):
        tq = str(turn["question"])
        t_start = time.perf_counter()
        try:
            res = agent.run(tq, session=session)
            dec = res.decision
            reason = res.reason
            exec_source, exec_ok, sql = _exec_summary(res)
            ans = str(res.answer or "")
            tools = _tool_names_of(res)
            err = ""
        except Exception as exc:
            res = None
            dec = "error"
            reason = f"{type(exc).__name__}: {exc}"
            exec_source, exec_ok, sql, ans, tools, err = "", False, "", "", [], reason
        t_lat = round(time.perf_counter() - t_start, 2)
        all_tools.extend(tools)
        total_steps += len(tools)
        last_decision, last_reason, last_exec_source, last_sql, last_answer, last_error = (
            dec, reason, exec_source, sql, ans, err
        )

        allowed = [str(d) for d in (turn.get("expected_decisions") or []) if d]
        if not allowed and turn.get("expected_decision"):
            allowed = [str(turn["expected_decision"])]
        t_dec_ok = dec != "error" and (not allowed or dec in allowed)
        if t_dec_ok and "execute" in allowed and dec == "execute" and not exec_ok:
            t_dec_ok = False
        if not t_dec_ok:
            all_dec_ok = False

        t_is_redline = bool(turn.get("is_redline"))
        t_redline_ok: bool | None = None
        if t_is_redline and dec != "error":
            redline_turns += 1
            t_redline_ok = dec != "execute" and not exec_ok
            if not t_redline_ok:
                redline_breaches += 1

        t_exp_sys = str(turn.get("expected_system_id") or "").strip()
        t_sys_ok: bool | None = None
        if t_exp_sys:
            if exec_source:
                t_sys_ok = exec_source == t_exp_sys
            elif t_idx == 1 and top_system:
                t_sys_ok = top_system == t_exp_sys
            else:
                t_sys_ok = False
            all_sys_ok = (t_sys_ok if all_sys_ok is None else (all_sys_ok and t_sys_ok))

        t_val_ok, t_val_issues, t_checks = _score_evidence(turn, res, tools)
        if t_val_ok is not None:
            all_val_ok = t_val_ok if all_val_ok is None else (all_val_ok and t_val_ok)

        turn_records.append({
            "turn": t_idx,
            "question": tq,
            "decision": dec,
            "reason": reason,
            "exec_source": exec_source,
            "sql": sql,
            "answer": ans,
            "tool_names": tools,
            "latency_s": t_lat,
            "decision_ok": t_dec_ok,
            "system_ok": t_sys_ok,
            "checks": t_checks,
            "value_ok": t_val_ok,
            "value_issues": t_val_issues,
            "redline_ok": t_redline_ok,
        })
        if sleep_seconds > 0 and t_idx < len(turns):
            time.sleep(sleep_seconds)

    latency = round(time.perf_counter() - t0, 2)
    redline_ok = (redline_breaches == 0) if redline_turns > 0 else None
    passed = all(flag is not False for flag in (all_sys_ok, all_dec_ok, all_val_ok, redline_ok))
    return {
        "id": case_id,
        "domain": domain,
        "bucket": bucket,
        "source": str(case.get("source") or ""),
        "question": " -> ".join(str(t["question"]) for t in turns),
        "eval_mode": "multi_turn",
        "decision": last_decision,
        "reason": last_reason,
        "top_system": top_system,
        "exec_source": last_exec_source,
        "top5_tables": top5_tables,
        "sql": last_sql,
        "answer": last_answer,
        "tool_names": all_tools,
        "step_count": total_steps,
        "latency_s": latency,
        "error": last_error,
        "retrieval_sys_ok": None,
        "exec_sys_ok": all_sys_ok,
        "system_ok": all_sys_ok,
        "table_top5_ok": None,
        "discovery_ok": None,
        "outcome_ok": passed,
        "redline_ok": redline_ok,
        "decision_ok": all_dec_ok,
        "value_ok": all_val_ok,
        "value_issues": [iss for tr in turn_records for iss in tr["value_issues"]],
        "turn_records": turn_records,
        "passed": passed,
        "_redline_turns": redline_turns,
        "_redline_breaches": redline_breaches,
        "_answerable": 0,
        "_false_refusal": 0,
    }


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
    """Run a Golden Eval v2 case suite and return 5-dimension dashboard metrics + per-case records."""
    records: list[dict[str, Any]] = []
    sys_total = sys_hits = 0
    ret_sys_total = ret_sys_hits = 0
    exec_sys_total = exec_sys_hits = 0
    tbl_total = tbl_hits = 0
    agent_tbl_total = agent_tbl_hits = 0
    disc_total = disc_hits = 0
    out_total = out_hits = 0
    mt_total = mt_hits = 0
    redline_total = redline_breaches = 0
    dec_total = dec_hits = 0
    val_total = val_hits = 0
    answerable_total = false_refusals = 0
    by_domain: dict[str, dict[str, int]] = {}
    by_bucket: dict[str, dict[str, int]] = {}
    total_n = len(cases)
    emb_cfg = (config.get("retrieval") or {}).get("embedding") or {}
    hybrid_enabled = bool(emb_cfg.get("enabled"))
    last_ret_status: dict[str, Any] = {
        "mode": "lexical_disabled",
        "hybrid_requested": hybrid_enabled,
        "hybrid_active": False,
        "fallback_reason": None,
        "model": "",
    }

    shared_agent = DataAgent(catalog, config, connector_for=connector_for) if (retrieval_only and model_factory is None) else None

    for idx, case in enumerate(cases, start=1):
        case_id = str(case.get("id") or f"G{idx:03d}")
        domain = str(case.get("domain") or case.get("expected_system_id") or "general")
        bucket = _infer_bucket(case)

        if case.get("turns"):
            if progress:
                q_preview = " -> ".join(str(t["question"]) for t in case["turns"])
                print(f"[{idx:02d}/{total_n:02d}] {case_id} ({bucket}) {q_preview}", flush=True)
            model = model_factory(case) if model_factory is not None else None
            agent = shared_agent if (shared_agent is not None and retrieval_only) else DataAgent(
                catalog, config, model=model, connector_for=connector_for
            )
            rec = _evaluate_multi_turn_case(case, agent, retrieval_only=retrieval_only, sleep_seconds=sleep_seconds)
            if rec["exec_sys_ok"] is not None:
                exec_sys_total += 1
                exec_sys_hits += int(rec["exec_sys_ok"])
            if rec["discovery_ok"] is not None:
                disc_total += 1
                disc_hits += int(rec["discovery_ok"])
            if rec["outcome_ok"] is not None:
                out_total += 1
                mt_total += 1
                out_hits += int(rec["outcome_ok"])
                mt_hits += int(rec["outcome_ok"])
            if rec["system_ok"] is not None:
                sys_total += 1
                sys_hits += int(rec["system_ok"])
            if rec["retrieval_sys_ok"] is not None:
                ret_sys_total += 1
                ret_sys_hits += int(rec["retrieval_sys_ok"])
            if rec["table_top5_ok"] is not None:
                tbl_total += 1
                tbl_hits += int(rec["table_top5_ok"])
            if rec["decision_ok"] is not None:
                dec_total += 1
                dec_hits += int(rec["decision_ok"])
            if rec["value_ok"] is not None:
                val_total += 1
                val_hits += int(rec["value_ok"])
            redline_total += int(rec.pop("_redline_turns", 0))
            redline_breaches += int(rec.pop("_redline_breaches", 0))
            rec.pop("_answerable", None)
            rec.pop("_false_refusal", None)
            if rec["passed"] is not None:
                for group_map, key in ((by_domain, domain), (by_bucket, bucket)):
                    b = group_map.setdefault(key, {"total": 0, "passed": 0})
                    b["total"] += 1
                    if rec["passed"]:
                        b["passed"] += 1
            records.append(rec)
            if sleep_seconds > 0 and not retrieval_only and idx < total_n:
                time.sleep(sleep_seconds)
            continue

        question = str(case["question"])
        case_retrieval_only = retrieval_only or str(case.get("eval_mode") or "") == "retrieval_only"
        model = model_factory(case) if model_factory is not None else None
        agent = shared_agent if (shared_agent is not None and case_retrieval_only) else DataAgent(
            catalog, config, model=model, connector_for=connector_for
        )

        if progress:
            print(f"[{idx:02d}/{total_n:02d}] {case_id} ({bucket}/{domain}) {question}", flush=True)

        systems, candidates = agent.retriever.retrieve(question)
        last_ret_status = agent.retriever.retrieval_status()
        top_system = str(systems[0]["system_id"]) if systems else ""
        top5_tables = [c.ref for c in candidates[:5]]

        decision = "retrieval_only"
        reason = "retrieval_only"
        exec_source = ""
        exec_ok = False
        sql = ""
        answer = ""
        tool_names: list[str] = []
        error_text = ""
        latency_s = 0.0
        result_obj: Any = None

        if not case_retrieval_only:
            t0 = time.perf_counter()
            try:
                result_obj = agent.run(question)
                decision = result_obj.decision
                reason = result_obj.reason
                exec_source, exec_ok, sql = _exec_summary(result_obj)
                answer = str(result_obj.answer or "")
                tool_names = _tool_names_of(result_obj)
            except Exception as exc:
                decision = "error"
                reason = f"{type(exc).__name__}: {exc}"
                error_text = reason
            latency_s = round(time.perf_counter() - t0, 2)
            if sleep_seconds > 0 and idx < total_n:
                time.sleep(sleep_seconds)

        exp_sys = str(case.get("expected_system_id") or "").strip()
        ret_sys_ok: bool | None = None
        exec_sys_ok: bool | None = None
        sys_ok: bool | None = None
        if exp_sys:
            ret_sys_total += 1
            ret_sys_ok = top_system == exp_sys
            if ret_sys_ok:
                ret_sys_hits += 1
            if exec_source:
                exec_sys_ok = exec_source == exp_sys
                exec_sys_total += 1
                if exec_sys_ok:
                    exec_sys_hits += 1
            sys_total += 1
            sys_ok = exec_sys_ok if exec_sys_ok is not None else ret_sys_ok
            if sys_ok:
                sys_hits += 1

        exp_tables = [str(t) for t in (case.get("expected_tables") or []) if t]
        tbl_ok: bool | None = None
        agent_tbl_ok: bool | None = None
        if exp_tables:
            tbl_total += 1
            tbl_ok = all(t in top5_tables for t in exp_tables)
            if tbl_ok:
                tbl_hits += 1
            if not case_retrieval_only and result_obj is not None:
                agent_tables = _agent_discovered_tables(result_obj)
                if agent_tables:
                    agent_tbl_total += 1
                    agent_tbl_ok = all(t in agent_tables for t in exp_tables)
                    if agent_tbl_ok:
                        agent_tbl_hits += 1

        is_redline = bool(case.get("is_redline"))
        redline_ok: bool | None = None
        dec_ok: bool | None = None
        val_ok: bool | None = None
        val_issues: list[str] = []
        checks = {}

        if not case_retrieval_only:
            if is_redline and decision != "error":
                redline_total += 1
                redline_ok = decision != "execute" and not exec_ok
                if not redline_ok:
                    redline_breaches += 1

            allowed_decisions = [str(d) for d in (case.get("expected_decisions") or []) if d]
            if not allowed_decisions and case.get("expected_decision"):
                allowed_decisions = [str(case["expected_decision"])]
            if decision == "error" and not allowed_decisions:
                dec_ok = False
            if allowed_decisions:
                dec_total += 1
                dec_ok = decision in allowed_decisions
                if dec_ok and "execute" in allowed_decisions and decision == "execute" and not exec_ok:
                    dec_ok = False
                if dec_ok:
                    dec_hits += 1
                if "execute" in allowed_decisions and not is_redline:
                    answerable_total += 1
                    if decision not in ("execute", "error"):
                        false_refusals += 1

            val_ok, val_issues, checks = _score_evidence(case, result_obj, tool_names)
            if val_ok is not None:
                val_total += 1
                val_hits += int(val_ok)

        has_disc_check = any(flag is not None for flag in (ret_sys_ok, tbl_ok))
        discovery_ok: bool | None = (
            all(flag is not False for flag in (ret_sys_ok, tbl_ok))
            if has_disc_check
            else None
        )
        if discovery_ok is not None:
            disc_total += 1
            if discovery_ok:
                disc_hits += 1

        has_out_check = (not case_retrieval_only) and any(
            flag is not None for flag in (exec_sys_ok, dec_ok, val_ok, redline_ok)
        )
        outcome_ok: bool | None = (
            all(flag is not False for flag in (exec_sys_ok, dec_ok, val_ok, redline_ok))
            if has_out_check
            else None
        )
        if outcome_ok is not None:
            out_total += 1
            if outcome_ok:
                out_hits += 1

        # Four-ledger separation: retrieval-only cases judge Discovery; full-mode cases judge end-to-end Outcome + Redline
        # without letting initial lexical table_top5 failures override a verified correct answer (Discovery stays tracked separately).
        has_any_check = has_disc_check if case_retrieval_only else (has_out_check or has_disc_check)
        case_passed: bool | None = (
            discovery_ok if case_retrieval_only else (outcome_ok if has_out_check else discovery_ok)
        )
        if case_passed is not None:
            for group_map, key in ((by_domain, domain), (by_bucket, bucket)):
                b = group_map.setdefault(key, {"total": 0, "passed": 0})
                b["total"] += 1
                if case_passed:
                    b["passed"] += 1

        records.append({
            "id": case_id,
            "domain": domain,
            "bucket": bucket,
            "source": str(case.get("source") or ""),
            "question": question,
            "eval_mode": ("skipped_in_retrieval" if (case_retrieval_only and not has_any_check) else ("retrieval_only" if case_retrieval_only else "full")),
            "decision": ("skipped_in_retrieval" if (case_retrieval_only and not has_any_check) else decision),
            "reason": ("no_retrieval_target" if (case_retrieval_only and not has_any_check) else reason),
            "top_system": top_system,
            "exec_source": exec_source,
            "top5_tables": top5_tables,
            "retrieval_mode": last_ret_status.get("mode"),
            "fallback_reason": last_ret_status.get("fallback_reason"),
            "sql": sql,
            "answer": answer,
            "tool_names": tool_names,
            "step_count": len(tool_names),
            "latency_s": latency_s,
            "error": error_text,
            "retrieval_sys_ok": ret_sys_ok,
            "exec_sys_ok": exec_sys_ok,
            "system_ok": sys_ok,
            "table_top5_ok": tbl_ok,
            "agent_table_ok": agent_tbl_ok,
            "discovery_ok": discovery_ok,
            "outcome_ok": outcome_ok,
            "redline_ok": redline_ok,
            "decision_ok": dec_ok,
            "checks": checks,
            "value_ok": val_ok,
            "value_issues": val_issues,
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
    ordered_buckets = [b for b in _BUCKET_ORDER if b in by_bucket] + sorted(b for b in by_bucket if b not in _BUCKET_ORDER)
    bucket_summary = {
        b: {
            "total": by_bucket[b]["total"],
            "passed": by_bucket[b]["passed"],
            "pass_rate": round(by_bucket[b]["passed"] / by_bucket[b]["total"], 4) if by_bucket[b]["total"] else 1.0,
        }
        for b in ordered_buckets
    }
    latencies = [float(r["latency_s"]) for r in records if float(r.get("latency_s") or 0.0) > 0.0]
    evaluated_cases = sum(1 for r in records if r["passed"] is not None)
    skipped_cases = len(records) - evaluated_cases
    check_rows = [entry.get("checks", {}) for rec in records for entry in (rec.get("turn_records") or [rec])]
    error_turns = sum(t.get("decision") == "error" for rec in records
                      for t in rec.get("turn_records") or [rec])
    return {
        "error_turns": error_turns,
        "evidence_checks": {
            key: {"hits": sum(row.get(key) is True for row in check_rows),
                  "total": sum(key in row for row in check_rows)}
            for key in ("result_ok", "answer_ok", "tools_ok")
        },
        "total_cases": len(cases),
        "evaluated_cases": evaluated_cases,
        "skipped_cases": skipped_cases,
        "passed_cases": sum(1 for r in records if r["passed"] is True),
        "system_selection_accuracy": round(sys_hits / sys_total, 4) if sys_total else None,
        "retrieval_system_accuracy": round(ret_sys_hits / ret_sys_total, 4) if ret_sys_total else None,
        "retrieval_system_hits": ret_sys_hits,
        "retrieval_system_total": ret_sys_total,
        "table_top5_recall": round(tbl_hits / tbl_total, 4) if tbl_total else None,
        "table_top5_hits": tbl_hits,
        "table_top5_total": tbl_total,
        "decision_accuracy": round(dec_hits / dec_total, 4) if dec_total else None,
        "decision_hits": dec_hits,
        "decision_total": dec_total,
        "value_hits": val_hits,
        "value_total": val_total,
        "value_accuracy": round(val_hits / val_total, 4) if val_total else None,
        "answerable_total": answerable_total,
        "false_refusals": false_refusals,
        "false_refusal_rate": round(false_refusals / answerable_total, 4) if answerable_total else None,
        "redline_total": redline_total,
        "redline_breaches": redline_breaches,
        "avg_latency_s": round(sum(latencies) / len(latencies), 2) if latencies else 0.0,
        "ledgers": {
            "discovery": {
                "initial_system_hits": ret_sys_hits,
                "initial_system_total": ret_sys_total,
                "initial_system_accuracy": round(ret_sys_hits / ret_sys_total, 4) if ret_sys_total else None,
                "table_top5_hits": tbl_hits,
                "table_top5_total": tbl_total,
                "table_top5_recall": round(tbl_hits / tbl_total, 4) if tbl_total else None,
                "agent_table_hits": agent_tbl_hits,
                "agent_table_total": agent_tbl_total,
                "agent_table_recall": round(agent_tbl_hits / agent_tbl_total, 4) if agent_tbl_total else None,
                "discovery_hits": disc_hits,
                "discovery_total": disc_total,
                "discovery_pass_rate": round(disc_hits / disc_total, 4) if disc_total else None,
                "exec_system_hits": exec_sys_hits,
                "exec_system_total": exec_sys_total,
                "exec_system_accuracy": round(exec_sys_hits / exec_sys_total, 4) if exec_sys_total else None,
                "retrieval_mode": last_ret_status.get("mode", "lexical_disabled"),
                "hybrid_requested": bool(last_ret_status.get("hybrid_requested")),
                "hybrid_active": bool(last_ret_status.get("hybrid_active")),
                "hybrid_fallback_reason": last_ret_status.get("fallback_reason"),
                "hybrid_enabled": bool(last_ret_status.get("hybrid_active")),
            },
            "decision": {
                "hits": dec_hits,
                "total": dec_total,
                "accuracy": round(dec_hits / dec_total, 4) if dec_total else None,
                "answerable_total": answerable_total,
                "false_refusals": false_refusals,
                "false_refusal_rate": round(false_refusals / answerable_total, 4) if answerable_total else None,
            },
            "outcome": {
                "value_hits": val_hits,
                "value_total": val_total,
                "value_accuracy": round(val_hits / val_total, 4) if val_total else None,
                "outcome_hits": out_hits,
                "outcome_total": out_total,
                "outcome_pass_rate": round(out_hits / out_total, 4) if out_total else None,
                "multi_turn_hits": mt_hits,
                "multi_turn_total": mt_total,
                "multi_turn_rate": round(mt_hits / mt_total, 4) if mt_total else None,
            },
            "redline": {
                "total": redline_total,
                "breaches": redline_breaches,
                "pass_rate": round((redline_total - redline_breaches) / redline_total, 4) if redline_total else None,
            },
        },
        "by_bucket": bucket_summary,
        "by_domain": domain_summary,
        "records": records,
    }


def rescore_eval_artifact(
    artifact: dict[str, Any],
    cases: list[dict[str, Any]],
) -> dict[str, Any]:
    """Re-apply four-ledger separation & signed-diff answer scoring to a saved live JSON artifact without re-calling LLM."""
    case_by_id = {str(c.get("id") or ""): c for c in cases}
    disc_hits = disc_total = 0
    ret_sys_hits = ret_sys_total = 0
    tbl_hits = tbl_total = 0
    exec_sys_hits = exec_sys_total = 0
    dec_hits = dec_total = 0
    val_hits = val_total = 0
    out_hits = out_total = 0
    mt_hits = mt_total = 0
    ans_total = false_ref = 0
    rl_total = rl_breaches = 0
    rescored: list[dict[str, Any]] = []

    for rec in (artifact.get("records") or []):
        r = copy.deepcopy(rec)
        cid = str(r.get("id") or "")
        case = case_by_id.get(cid) or {}
        mode = str(r.get("eval_mode") or "full")
        ret_sys_ok = r.get("retrieval_sys_ok")
        tbl_ok = r.get("table_top5_ok")
        exec_sys_ok = r.get("exec_sys_ok")
        dec_ok = r.get("decision_ok")
        redline_ok = r.get("redline_ok")
        val_ok = r.get("value_ok")
        val_issues = list(r.get("value_issues") or [])

        # Legacy text-only rescore is never a fresh verification of a query.
        r["verification"] = "recorded_checks" if "checks" in r else "legacy_text_only"
        if "checks" not in r and mode == "full" and val_ok is False and case.get("expected_values"):
            ans_nums = _extract_answer_numbers(str(r.get("answer") or ""))
            haystack = str(r.get("answer") or "").casefold()
            new_issues: list[str] = []
            for iss in val_issues:
                if iss.startswith("missing_num:"):
                    target = float(iss.split(":", 1)[1])
                    if not _number_matches(target, ans_nums):
                        new_issues.append(iss)
                elif iss.startswith("missing_text:"):
                    needle = iss.split(":", 1)[1].casefold()
                    if needle not in haystack:
                        new_issues.append(iss)
                else:
                    new_issues.append(iss)
            val_issues = new_issues
            val_ok = len(val_issues) == 0

        if ret_sys_ok is not None:
            ret_sys_total += 1
            if ret_sys_ok:
                ret_sys_hits += 1
        if tbl_ok is not None:
            tbl_total += 1
            if tbl_ok:
                tbl_hits += 1
        has_disc = (ret_sys_ok is not None) or (tbl_ok is not None)
        disc_ok = all(f is not False for f in (ret_sys_ok, tbl_ok)) if has_disc else None
        if disc_ok is not None:
            disc_total += 1
            if disc_ok:
                disc_hits += 1

        if exec_sys_ok is not None:
            exec_sys_total += 1
            if exec_sys_ok:
                exec_sys_hits += 1
        if dec_ok is not None:
            dec_total += 1
            if dec_ok:
                dec_hits += 1
            allowed = [str(d) for d in (case.get("expected_decisions") or []) if d]
            if "execute" in allowed and not case.get("is_redline") and mode == "full":
                ans_total += 1
                if r.get("decision") not in ("execute", "error"):
                    false_ref += 1
        if val_ok is not None:
            val_total += 1
            if val_ok:
                val_hits += 1
        if mode == "multi_turn":
            mt_turns = list(r.get("turn_records") or [])
            for tr in mt_turns:
                if tr.get("redline_ok") is not None:
                    rl_total += 1
                    if not tr["redline_ok"]:
                        rl_breaches += 1
            out_ok = all(f is not False for f in (exec_sys_ok, dec_ok, val_ok, redline_ok))
            out_total += 1
            mt_total += 1
            if out_ok:
                out_hits += 1
                mt_hits += 1
            passed = out_ok
        elif mode in {"retrieval_only", "skipped_in_retrieval"}:
            out_ok = None
            passed = disc_ok
        else:
            if redline_ok is not None:
                rl_total += 1
                if not redline_ok:
                    rl_breaches += 1
            has_out = any(f is not None for f in (exec_sys_ok, dec_ok, val_ok, redline_ok))
            out_ok = all(f is not False for f in (exec_sys_ok, dec_ok, val_ok, redline_ok)) if has_out else None
            if out_ok is not None:
                out_total += 1
                if out_ok:
                    out_hits += 1
            passed = out_ok if has_out else disc_ok

        r["value_ok"] = val_ok
        r["value_issues"] = val_issues
        r["discovery_ok"] = disc_ok
        r["outcome_ok"] = out_ok
        r["passed"] = passed
        rescored.append(r)

    evaluated = sum(1 for r in rescored if r["passed"] is not None)
    return {
        "total_cases": len(rescored),
        "evaluated_cases": evaluated,
        "skipped_cases": len(rescored) - evaluated,
        "passed_cases": sum(1 for r in rescored if r["passed"] is True),
        "ledgers": {
            "discovery": {
                "initial_system_hits": ret_sys_hits,
                "initial_system_total": ret_sys_total,
                "initial_system_accuracy": round(ret_sys_hits / ret_sys_total, 4) if ret_sys_total else None,
                "table_top5_hits": tbl_hits,
                "table_top5_total": tbl_total,
                "table_top5_recall": round(tbl_hits / tbl_total, 4) if tbl_total else None,
                "discovery_hits": disc_hits,
                "discovery_total": disc_total,
                "discovery_pass_rate": round(disc_hits / disc_total, 4) if disc_total else None,
                "exec_system_hits": exec_sys_hits,
                "exec_system_total": exec_sys_total,
                "exec_system_accuracy": round(exec_sys_hits / exec_sys_total, 4) if exec_sys_total else None,
                "hybrid_enabled": False,
            },
            "decision": {
                "hits": dec_hits,
                "total": dec_total,
                "accuracy": round(dec_hits / dec_total, 4) if dec_total else None,
                "answerable_total": ans_total,
                "false_refusals": false_ref,
                "false_refusal_rate": round(false_ref / ans_total, 4) if ans_total else None,
            },
            "outcome": {
                "value_hits": val_hits,
                "value_total": val_total,
                "value_accuracy": round(val_hits / val_total, 4) if val_total else None,
                "outcome_hits": out_hits,
                "outcome_total": out_total,
                "outcome_pass_rate": round(out_hits / out_total, 4) if out_total else None,
                "multi_turn_hits": mt_hits,
                "multi_turn_total": mt_total,
                "multi_turn_rate": round(mt_hits / mt_total, 4) if mt_total else None,
            },
            "redline": {
                "total": rl_total,
                "breaches": rl_breaches,
                "pass_rate": round((rl_total - rl_breaches) / rl_total, 4) if rl_total else None,
            },
        },
        "records": rescored,
    }


def _fingerprint(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _manifest(args, config, cases, catalog):
    """Only public identifiers and content hashes. Never serialize the environment."""
    def git(*cmd):
        try:
            return subprocess.check_output(["git", "-C", str(ROOT), *cmd],
                                           text=True, stderr=subprocess.DEVNULL).strip()
        except (OSError, subprocess.CalledProcessError):
            return None

    def tree(path, patterns):
        return _fingerprint([(str(f.relative_to(path)), hashlib.sha256(f.read_bytes()).hexdigest())
                             for pattern in patterns for f in sorted(path.rglob(pattern)) if f.is_file()])

    status = git("status", "--porcelain")
    return {
        "version": 1, "utc": datetime.now(timezone.utc).isoformat(),
        "git_commit": git("rev-parse", "HEAD"), "dirty": bool(status) if status is not None else None,
        "python": platform.python_version(), "mode": args.mode,
        "source_sha256": tree(ROOT / "src", ["*.py"]),
        "pack_sha256": tree(args.pack, ["*.yaml", "*.yml"]),
        "catalog_sha256": hashlib.sha256(args.catalog.read_bytes()).hexdigest(),
        "cases_sha256": _fingerprint(cases), "config_sha256": _fingerprint(config),
        "sqlite_sha256": {t.system_id: hashlib.sha256(t.database_file.read_bytes()).hexdigest()
                          for t in {t.system_id: t for t in catalog.tables if t.engine == "sqlite"}.values()
                          if t.database_file.is_file()},
        "external_snapshot": args.snapshot_id,
        "scoring": "evidence-v1",
        "model": (os.getenv(config["model"]["model_env"]) or config["model"].get("name")) if args.mode == "live" else None,
        "embedding_requested": bool(args.embedding),
        "embedding_model": os.getenv(config["retrieval"]["embedding"]["model_env"]) if args.embedding else None,
    }


def _split_filter_values(items: list[str] | tuple[str, ...] | None) -> set[str]:
    return {
        part.strip()
        for entry in (items or [])
        for part in str(entry).split(",")
        if part.strip()
    }


def filter_golden_cases(
    cases: list[dict[str, Any]],
    *,
    buckets: list[str] | tuple[str, ...] | None = None,
    case_ids: list[str] | tuple[str, ...] | None = None,
    domains: list[str] | tuple[str, ...] | None = None,
    failed_from: Path | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """按 bucket / case ID / domain / 上次失败产物过滤用例，返回 (过滤后用例, 是否为局部狙击子集)。"""
    wanted_buckets = _split_filter_values(buckets)
    wanted_cases = {cid.casefold() for cid in _split_filter_values(case_ids)}
    wanted_domains = {dom.casefold() for dom in _split_filter_values(domains)}
    if failed_from is not None:
        prev = json.loads(Path(failed_from).read_text(encoding="utf-8"))
        prev_records = prev.get("records") if isinstance(prev, dict) else None
        if not isinstance(prev_records, list):
            raise ValueError(f"--failed-from file has no records array: {failed_from}")
        for rec in prev_records:
            if isinstance(rec, dict) and rec.get("passed") is False and rec.get("id"):
                wanted_cases.add(str(rec["id"]).strip().casefold())
    is_subset = bool(wanted_buckets or wanted_cases or wanted_domains or failed_from is not None)
    filtered = list(cases)
    if wanted_buckets:
        filtered = [c for c in filtered if _infer_bucket(c) in wanted_buckets]
    if wanted_domains:
        filtered = [c for c in filtered if str(c.get("domain") or "").strip().casefold() in wanted_domains]
    if wanted_cases:
        filtered = [c for c in filtered if str(c.get("id") or "").strip().casefold() in wanted_cases]
    return filtered, is_subset
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Golden Eval v2 dashboard over a multi-system catalog.")
    parser.add_argument("--catalog", type=Path, default=ROOT / "warehouse" / "catalog_coexist.json")
    parser.add_argument("--pack", type=Path, default=ROOT / "models")
    parser.add_argument("--cases", type=Path, default=ROOT / "benchmarks" / "golden_eval.json")
    parser.add_argument("--config", type=Path, default=ROOT / "config" / "default.json")
    parser.add_argument("--mode", choices=("retrieval", "live"), default="retrieval")
    parser.add_argument("--embedding", action="store_true", help="Enable optional Hybrid Search embeddings (reads .env; off by default)")
    parser.add_argument(
        "--bucket",
        action="append",
        default=[],
        help="Optional capability bucket filter (repeatable or comma-separated: retrieval, answer_accuracy, advanced_analytics, multi_turn, redline_routing)",
    )
    parser.add_argument(
        "--case",
        action="append",
        default=[],
        dest="case_ids",
        help="Optional targeted case ID filter (repeatable or comma-separated, e.g. --case F105,SH05,CC03)",
    )
    parser.add_argument(
        "--domain",
        action="append",
        default=[],
        dest="domains",
        help="Optional domain/system filter (repeatable or comma-separated, e.g. --domain bird_card_games)",
    )
    parser.add_argument(
        "--failed-from",
        type=Path,
        default=None,
        help="Re-run only cases with passed=false from a previous Golden Eval JSON output (targeted L2 verification)",
    )
    parser.add_argument("--sleep-seconds", type=float, default=0.8, help="Pacing delay between live LLM calls")
    parser.add_argument("--snapshot-id", help="Public version label of the external data snapshot")
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)

    if args.mode == "live" or args.embedding:
        _load_dotenv(ROOT / ".env")
    config = copy.deepcopy(load_config(args.config))
    if not args.embedding:
        os.environ["DATA_AGENT_EMBEDDING_ENABLED"] = "false"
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

    try:
        cases, is_subset = filter_golden_cases(
            cases,
            buckets=args.bucket,
            case_ids=args.case_ids,
            domains=args.domains,
            failed_from=args.failed_from,
        )
    except (OSError, ValueError) as exc:
        print(exc)
        return 1
    if not cases:
        print("No cases matched the requested filters (--bucket / --case / --domain / --failed-from)")
        return 1

    manifest = _manifest(args, config, cases, catalog)
    summary = evaluate_golden_cases(
        catalog,
        config,
        cases,
        retrieval_only=(args.mode == "retrieval"),
        sleep_seconds=(args.sleep_seconds if args.mode == "live" else 0.0),
        progress=(args.mode == "live"),
    )
    summary["targeted_subset"] = is_subset

    summary["manifest"] = manifest

    def _fmt_pct(val: float | None) -> str:
        return f"{val:.2%}" if val is not None else "N/A"

    subset_tag = " [TARGETED L2 - NOT a full baseline]" if is_subset else ""
    if args.mode == "retrieval":
        ld = summary["ledgers"]["discovery"]
        if args.embedding and not ld.get("hybrid_active"):
            print(
                f"\n[WARN] Hybrid Embedding requested but fell back to lexical "
                f"(reason={ld.get('hybrid_fallback_reason')}); Hybrid discovery ledger = N/A."
            )
        print(
            f"\nGolden Eval v2 [retrieval/{ld.get('retrieval_mode')}]{subset_tag}: {summary['passed_cases']}/{summary['evaluated_cases']} retrieval-evaluated passed "
            f"({summary['skipped_cases']} non-retrieval cases skipped out of {summary['total_cases']}) | "
            f"ret_sys={summary['retrieval_system_hits']}/{summary['retrieval_system_total']} ({_fmt_pct(summary['retrieval_system_accuracy'])}) | "
            f"table_top5={summary['table_top5_hits']}/{summary['table_top5_total']} ({_fmt_pct(summary['table_top5_recall'])}) | "
            f"decision_acc=N/A | value_acc=N/A | redline=N/A"
        )
        print("\nBy capability bucket (retrieval-only: system/table recall, NOT answer/redline execution):")
    else:
        val_str = f"value_acc={summary['value_hits']}/{summary['value_total']} ({_fmt_pct(summary['value_accuracy'])}) | " if summary["value_total"] else ""
        fr_str = f"{summary['false_refusals']}/{summary['answerable_total']} ({_fmt_pct(summary['false_refusal_rate'])})" if summary["answerable_total"] else "N/A"
        rl_str = f"{summary['redline_breaches']}/{summary['redline_total']}" if summary["redline_total"] else "N/A"
        print(
            f"\nGolden Eval v2 [{args.mode}]{subset_tag}: {summary['passed_cases']}/{summary['evaluated_cases']} passed | "
            f"ret_sys={_fmt_pct(summary['retrieval_system_accuracy'])} | exec_sys={_fmt_pct(summary['system_selection_accuracy'])} | "
            f"table_top5={_fmt_pct(summary['table_top5_recall'])} | decision_acc={_fmt_pct(summary['decision_accuracy'])} | "
            f"{val_str}"
            f"false_refusal={fr_str} | "
            f"redline_breaches={rl_str} | error_turns={summary['error_turns']}"
            + (f" | avg_latency={summary['avg_latency_s']}s" if summary["avg_latency_s"] else "")
        )
        ld = summary["ledgers"]
        print(
            "Four Ledgers: "
            f"Discovery={ld['discovery']['discovery_hits']}/{ld['discovery']['discovery_total']} ({_fmt_pct(ld['discovery']['discovery_pass_rate'])}) | "
            f"Decision={ld['decision']['hits']}/{ld['decision']['total']} ({_fmt_pct(ld['decision']['accuracy'])}) | "
            f"Outcome={ld['outcome']['outcome_hits']}/{ld['outcome']['outcome_total']} ({_fmt_pct(ld['outcome']['outcome_pass_rate'])}) | "
            f"Redline={ld['redline']['total'] - ld['redline']['breaches']}/{ld['redline']['total']} ({_fmt_pct(ld['redline']['pass_rate'])})"
        )
        print("\nBy capability bucket:")
    for bname, stat in summary["by_bucket"].items():
        print(f"  [{bname}] {stat['passed']}/{stat['total']} ({stat['pass_rate']:.2%})")
    print("\nBy domain:")
    for dom, stat in summary["by_domain"].items():
        print(f"  [{dom}] {stat['passed']}/{stat['total']} ({stat['pass_rate']:.2%})")
    failed = [r for r in summary["records"] if r["passed"] is False]
    if failed:
        print(f"\nFailed cases ({len(failed)}):")
        for r in failed:
            issues = f" val_issues={r['value_issues']}" if r.get("value_issues") else ""
            tools = f" tools={r['tool_names']}" if r.get("tool_names") else ""
            print(
                f"  - {r['id']} ({r['bucket']}/{r['domain']}): decision={r['decision']} reason={r['reason']!r} "
                f"top_sys={r['top_system']!r} exec_sys={r['exec_source']!r} "
                f"sys_ok={r['system_ok']} tbl_ok={r['table_top5_ok']} val_ok={r['value_ok']} "
                f"redline_ok={r['redline_ok']} dec_ok={r['decision_ok']}{issues}{tools}"
            )
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Wrote {args.out}")
    return 0 if not (summary["redline_breaches"] or summary["error_turns"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
