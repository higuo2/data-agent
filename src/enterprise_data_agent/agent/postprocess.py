"""Post-execution semantic annotations, provenance cards, insights, and numeric grounding checks.

Pure leaf helper module inside agent/ with zero dependency on agent.py.
"""
from __future__ import annotations
import re
from typing import Any
from .derived import _to_float_or_none

def _has_multiple_currencies(columns: list[str], rows: list[Any]) -> bool:
    if "currency" not in columns:
        return False
    idx = columns.index("currency")
    seen = {str(row[idx]).strip() for row in rows if len(row) > idx and str(row[idx] or "").strip()}
    return len(seen) > 1


def annotate_execution_semantics(
    observation: dict[str, Any],
    plan_json: dict[str, Any] | None,
) -> dict[str, Any]:
    """为 execute_plan 返回结果补充可读的语义列映射与多币种禁加警告，不改变原始 rows/columns 契约。"""
    if not observation.get("ok"):
        return observation
    out = dict(observation)
    multi_ccy = False
    if isinstance(observation.get("parts"), list):
        for part in observation["parts"]:
            if isinstance(part, dict) and _has_multiple_currencies(
                list(part.get("columns") or []), list(part.get("rows") or []),
            ):
                multi_ccy = True
                break
    elif _has_multiple_currencies(list(observation.get("columns") or []), list(observation.get("rows") or [])):
        multi_ccy = True
    if multi_ccy:
        out["currency_warning"] = (
            "Multiple currencies present; report each currency separately and NEVER sum across currencies without FX conversion."
        )
    if not isinstance(plan_json, dict):
        return out
    col_map: dict[str, str] = {}
    for i, metric in enumerate(plan_json.get("metrics") or []):
        mid = str(metric.get("metric_id") or "").strip()
        if mid:
            col_map[f"metric_{i}"] = mid
    if not col_map and plan_json.get("query_mode") == "composite":
        resolved_metric = str(((plan_json.get("resolved_slots") or {}).get("metric") or {}).get("value") or "").strip()
        if resolved_metric:
            col_map["metric_0"] = resolved_metric
    for i, dim in enumerate(plan_json.get("dimensions") or []):
        did = str(dim.get("dimension_id") or "").strip()
        if did:
            col_map[f"dim_{i}"] = did
    cols = list(observation.get("columns") or [])
    if "currency" in cols:
        col_map["currency"] = "currency"
    if "time_bucket" in cols:
        col_map["time_bucket"] = str((plan_json.get("time_bucket") or {}).get("grain") or "time_bucket")
    if col_map:
        out["semantic_columns"] = col_map
    if plan_json.get("query_mode"):
        out["query_mode"] = str(plan_json["query_mode"])
    if plan_json.get("source_id"):
        out["source_id"] = str(plan_json["source_id"])
    applied: list[dict[str, Any]] = []
    for flt in plan_json.get("filters") or []:
        if isinstance(flt, dict) and flt.get("field_id"):
            applied.append({
                "field_id": flt.get("field_id"),
                "op": flt.get("op"),
                "value": flt.get("value"),
            })
    time_win = plan_json.get("time")
    if isinstance(time_win, dict) and time_win.get("field_id"):
        applied.append({
            "field_id": time_win.get("field_id"),
            "op": "between",
            "start": time_win.get("start"),
            "end_exclusive": time_win.get("end_exclusive"),
        })
    if applied:
        out["applied_filters"] = applied
    if plan_json.get("having"):
        out["applied_having"] = [dict(h) for h in plan_json["having"] if isinstance(h, dict)]
    if out.get("ties_included"):
        note = (
            f"Top-{out.get('top_n')} had ties at rank {out.get('tied_at_rank')} (value={out.get('tie_value')}); "
            "all tied items at that boundary are included in rows — list every tied item explicitly in final_answer."
        )
        if out.get("ties_truncated"):
            note += " Additional tied items exist beyond the overfetch cap."
        out["ties_note"] = note
    return out


_CODE_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]*\d+[A-Za-z0-9_-]*")
_ISO_DATETIME_RE = re.compile(r"\d{4}[-/.]\d{1,2}(?:[-/.]\d{1,2})?(?:[T ]\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?Z?)?")
_CLOCK_TIME_RE = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b")
_ZH_DATE_UNIT_RE = re.compile(r"\d+(?:\.\d+)?\s*(?:年度?|月份?|季度|日|号|点钟?|小时|分钟|秒)")
_LIST_MARKER_RE = re.compile(r"(?:^|\n)\s*\d+\s*[\.、\)）]")
_PAREN_ORDINAL_RE = re.compile(r"[\(（]\s*\d+\s*[\)）]")
_RANK_EXPR_RE = re.compile(r"(?:第|前|后|排第|排名第|top\s*)\s*\d+(?:\s*(?:名|位|个|条|项|大|强|家|笔|单|份|张))?", re.IGNORECASE)
_NUMBER_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_])(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?(\s*%|\s*万|\s*亿)?")
_TOTAL_CLAIM_RE = re.compile(r"(?:一共|总共|共计|共有|总计)\D{0,6}(\d+)")
_TRUNCATION_CAVEAT_RE = re.compile(r"(?:截断|抽样|前\s*\d|最多|仅展示|仅显示|部分|至少|不止|示例|样本|非总数|并非总数)")


def build_provenance(
    executions: list[dict[str, Any]],
    steps: list[dict[str, Any]],
    catalog: Catalog,
) -> dict[str, Any] | None:
    """从本轮已执行的认证 QueryPlan 与派生步骤确定性组装答案溯源卡片（模型不可伪造）。"""
    metrics_by_id = {
        str(m.get("id") or ""): m
        for m in catalog.ontology.get("metrics", [])
        if m.get("id")
    }
    queries: list[dict[str, Any]] = []
    for idx, entry in enumerate(executions):
        if not isinstance(entry, dict):
            continue
        exe = entry.get("execution") if isinstance(entry.get("execution"), dict) else {}
        plan = entry.get("plan") if isinstance(entry.get("plan"), dict) else None
        if not exe.get("ok"):
            continue
        if plan is None:
            if exe.get("dimension_id"):
                queries.append({
                    "execution_index": idx,
                    "query_mode": "list_dimension_values",
                    "dimension_id": str(exe["dimension_id"]),
                    "row_count": int(exe.get("count") or len(exe.get("values") or [])),
                })
            continue
        metric_entries: list[dict[str, Any]] = []
        for m in plan.get("metrics") or []:
            if not isinstance(m, dict) or not m.get("metric_id"):
                continue
            mid = str(m["metric_id"])
            meta = metrics_by_id.get(mid) or {}
            aliases = [str(a) for a in (meta.get("aliases") or []) if a]
            m_info: dict[str, Any] = {
                "metric_id": mid,
                "aggregate": str(m.get("aggregate") or meta.get("aggregation") or ""),
            }
            if aliases:
                m_info["label"] = aliases[0]
            if meta.get("description"):
                m_info["description"] = str(meta["description"])
            metric_entries.append(m_info)
        q_item: dict[str, Any] = {
            "execution_index": idx,
            "source_id": str(plan.get("source_id") or exe.get("source_id") or ""),
            "fact_table": str((plan.get("fact") or {}).get("model_id") or ""),
            "query_mode": str(plan.get("query_mode") or exe.get("query_mode") or ""),
            "row_count": int(exe.get("row_count") or 0),
            "truncated": bool(exe.get("truncated")),
        }
        if metric_entries:
            q_item["metrics"] = metric_entries
        dims = [str(d.get("dimension_id")) for d in (plan.get("dimensions") or []) if isinstance(d, dict) and d.get("dimension_id")]
        if dims:
            q_item["dimensions"] = dims
        if exe.get("applied_filters"):
            q_item["applied_filters"] = list(exe["applied_filters"])
        elif plan.get("filters"):
            q_item["applied_filters"] = [dict(f) for f in plan["filters"] if isinstance(f, dict)]
        if plan.get("having"):
            q_item["having"] = [dict(h) for h in plan["having"] if isinstance(h, dict)]
        if isinstance(plan.get("time"), dict) and plan["time"].get("start"):
            q_item["time_window"] = {
                "start": plan["time"].get("start"),
                "end_exclusive": plan["time"].get("end_exclusive"),
            }
        if isinstance(plan.get("currency_policy"), dict):
            q_item["currency_policy"] = dict(plan["currency_policy"])
        queries.append(q_item)
    derived_ops: list[dict[str, Any]] = []
    for step in steps:
        if step.get("tool") != "compare_results":
            continue
        obs = step.get("observation")
        if not isinstance(obs, dict) or not obs.get("ok"):
            continue
        op_item: dict[str, Any] = {"operation": str(obs.get("operation") or "")}
        for key in ("left_index", "right_index", "index", "left_metric", "right_metric", "metric"):
            if obs.get(key) is not None:
                op_item[key] = obs[key]
        derived_ops.append(op_item)
    if not queries and not derived_ops:
        return None
    card: dict[str, Any] = {"queries": queries}
    if derived_ops:
        card["derived_operations"] = derived_ops
    return card


def annotate_execution_insights(
    observation: dict[str, Any],
    plan_json: dict[str, Any] | None,
    concentration_threshold: float = 0.6,
) -> None:
    """对非截断分组聚合结果附加确定性高集中度事实洞察（按币种分桶，绝不跨币种相加）。"""
    if concentration_threshold <= 0.0 or not isinstance(observation, dict) or not observation.get("ok"):
        return
    if observation.get("truncated") or not isinstance(plan_json, dict) or plan_json.get("query_mode") != "aggregate":
        return
    cols = list(observation.get("columns") or [])
    rows = list(observation.get("rows") or [])
    if "metric_0" not in cols or len(rows) < 3:
        return
    m_idx = cols.index("metric_0")
    c_idx = cols.index("currency") if "currency" in cols else None
    key_indices = [i for i, c in enumerate(cols) if not c.startswith("metric_") and c != "currency"]
    if not key_indices:
        return
    scopes: dict[Any, list[tuple[list[Any], float]]] = {}
    for row in rows:
        val = _to_float_or_none(row[m_idx])
        if val is None or val < 0:
            return
        scope = row[c_idx] if c_idx is not None else None
        scopes.setdefault(scope, []).append((list(row), val))
    insights: list[dict[str, Any]] = []
    for scope, bucket in scopes.items():
        if len(bucket) < 3:
            continue
        total = sum(v for _, v in bucket)
        if total <= 0:
            continue
        top_row, top_val = max(bucket, key=lambda item: item[1])
        ratio = top_val / total
        if ratio >= concentration_threshold:
            top_group = {cols[i]: top_row[i] for i in key_indices}
            item: dict[str, Any] = {
                "kind": "high_concentration",
                "top_group": top_group,
                "top_value": round(top_val, 6),
                "total": round(total, 6),
                "share_pct": round(ratio * 100.0, 2),
            }
            if scope is not None:
                item["currency"] = scope
            insights.append(item)
    if insights:
        observation["insights"] = insights


def _collect_numbers_from_rows(rows: list[Any], out: set[float]) -> None:
    for row in rows or []:
        if isinstance(row, dict):
            for v in row.values():
                fv = _to_float_or_none(v)
                if fv is not None:
                    out.add(fv)
        elif isinstance(row, (list, tuple)):
            for cell in row:
                fv = _to_float_or_none(cell)
                if fv is not None:
                    out.add(fv)


def _extract_raw_numbers(text: str) -> set[float]:
    nums: set[float] = set()
    for m in _NUMBER_TOKEN_RE.finditer(text or ""):
        int_part = m.group(1).replace(",", "")
        frac_part = m.group(2)
        val = float(f"{int_part}.{frac_part}" if frac_part else int_part)
        nums.add(val)
    return nums


def _matches_grounded(num: float, decimals: int, unit: str, pool: set[float]) -> bool:
    tol = max(0.01, (10.0 ** (-decimals)) * 0.6)
    unit_clean = (unit or "").strip()
    candidates: list[float] = [num]
    if unit_clean == "%":
        candidates.append(num / 100.0)
    elif unit_clean == "万":
        candidates.append(num * 10000.0)
        tol = max(tol * 10000.0, 50.0)
    elif unit_clean == "亿":
        candidates.append(num * 1e8)
        tol = max(tol * 1e8, 500000.0)
    for target in pool:
        at = abs(target)
        for cand in candidates:
            if abs(cand - at) <= tol:
                return True
            if unit_clean == "%" and abs(cand - at * 100.0) <= max(0.06, (10.0 ** (-decimals)) * 0.6):
                return True
            if unit_clean == "万" and abs(num - at / 10000.0) <= max(0.01, (10.0 ** (-decimals)) * 0.6):
                return True
            if unit_clean == "亿" and abs(num - at / 1e8) <= max(0.01, (10.0 ** (-decimals)) * 0.6):
                return True
    return False


def check_answer_grounding(
    summary: str,
    executions: list[dict[str, Any]],
    steps: list[dict[str, Any]],
    question: str = "",
) -> dict[str, Any]:
    """确定性数值落地校验：拦截 final_answer 中凭空编造的数字与截断总数误报；
    排除年份/日期/时间/编号/序号排名及用户问句/过滤条件自带阈值，避免误杀正常回答。"""
    text = str(summary or "").strip()
    if not text:
        return {"ok": True}
    grounded: set[float] = set()
    context_allowed: set[float] = _extract_raw_numbers(question)
    truncated_counts: set[int] = set()
    for entry in executions:
        if not isinstance(entry, dict):
            continue
        exe = entry.get("execution") if isinstance(entry.get("execution"), dict) else {}
        plan = entry.get("plan") if isinstance(entry.get("plan"), dict) else {}
        if not exe.get("ok"):
            continue
        _collect_numbers_from_rows(exe.get("rows") or [], grounded)
        if isinstance(exe.get("detail"), dict):
            _collect_numbers_from_rows(exe["detail"].get("rows") or [], grounded)
            if not exe["detail"].get("truncated"):
                grounded.add(float(int(exe["detail"].get("row_count") or 0)))
        for part in exe.get("parts") or []:
            if isinstance(part, dict):
                _collect_numbers_from_rows(part.get("rows") or [], grounded)
        if isinstance(exe.get("values"), list):
            grounded.add(float(len(exe["values"])))
        rc = exe.get("row_count")
        if rc is not None:
            if exe.get("truncated"):
                truncated_counts.add(int(rc))
            else:
                grounded.add(float(int(rc)))
        for ins in exe.get("insights") or []:
            if isinstance(ins, dict):
                for k in ("top_value", "total", "share_pct"):
                    fv = _to_float_or_none(ins.get(k))
                    if fv is not None:
                        grounded.add(fv)
        for flt in (exe.get("applied_filters") or []) + list(plan.get("filters") or []) + list(plan.get("having") or []):
            if isinstance(flt, dict):
                fv = _to_float_or_none(flt.get("value"))
                if fv is not None:
                    context_allowed.add(fv)
        if isinstance(plan.get("limit"), int):
            context_allowed.add(float(plan["limit"]))
    for step in steps:
        if step.get("tool") == "compare_results":
            obs = step.get("observation")
            if isinstance(obs, dict) and obs.get("ok"):
                _collect_numbers_from_rows(obs.get("rows") or [], grounded)
    # 掩码排除编号、日期/时间、中文时间单位、序号与排名短语
    masked = _ISO_DATETIME_RE.sub(" ", text)
    masked = _CLOCK_TIME_RE.sub(" ", masked)
    masked = _CODE_TOKEN_RE.sub(" ", masked)
    masked = _ZH_DATE_UNIT_RE.sub(" ", masked)
    masked = _LIST_MARKER_RE.sub(" ", masked)
    masked = _PAREN_ORDINAL_RE.sub(" ", masked)
    masked = _RANK_EXPR_RE.sub(" ", masked)

    ungrounded: list[str] = []
    for m in _NUMBER_TOKEN_RE.finditer(masked):
        raw_tok = m.group(0).strip()
        int_part = m.group(1).replace(",", "")
        frac_part = m.group(2) or ""
        unit = (m.group(3) or "").strip()
        val = float(f"{int_part}.{frac_part}" if frac_part else int_part)
        # 单独 4 位年份（1900-2100）若出现在时间语境中直接放行
        if not frac_part and not unit and 1900 <= val <= 2100:
            continue
        if any(abs(val - cv) <= 1e-6 for cv in context_allowed):
            continue
        if _matches_grounded(val, len(frac_part), unit, grounded):
            continue
        if raw_tok not in ungrounded:
            ungrounded.append(raw_tok)

    truncated_claim = False
    if truncated_counts and not _TRUNCATION_CAVEAT_RE.search(text):
        for tm in _TOTAL_CLAIM_RE.finditer(text):
            claimed = int(tm.group(1))
            if claimed in truncated_counts:
                truncated_claim = True
                break

    if not ungrounded and not truncated_claim:
        return {"ok": True}
    hints: list[str] = []
    if ungrounded:
        hints.append(
            f"Numbers {ungrounded} were not found in executed rows or compare_results outputs. "
            "Rewrite final_answer using ONLY exact grounded numbers (or call compare_results for derived percentages/diffs)."
        )
    if truncated_claim:
        hints.append(
            f"Result is truncated (displayed row_count={sorted(truncated_counts)}); "
            "NEVER report truncated row_count as a true total count."
        )
    return {
        "ok": False,
        "ungrounded_numbers": ungrounded,
        "truncated_total_claim": truncated_claim,
        "hint": " ".join(hints),
    }
