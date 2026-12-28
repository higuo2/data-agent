"""Controlled derived analysis engine (compare_results: diff, growth_rate, ratio, share).

Operates strictly on prior certified execute_plan outputs; never accepts raw numbers or invents metrics.
"""
from __future__ import annotations
from typing import Any

_DERIVED_OPERATIONS = frozenset({"diff", "growth_rate", "ratio", "share"})
_FORBIDDEN_DERIVED_KEYS = frozenset({"left_value", "right_value", "values", "numbers", "rows", "sql"})


def _to_float_or_none(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _currency_signature(execution: dict[str, Any], plan: dict[str, Any]) -> tuple[str, str | None]:
    cols = list(execution.get("columns") or [])
    if "currency" in cols:
        return ("by_currency", None)
    policy = plan.get("currency_policy") if isinstance(plan, dict) else None
    if isinstance(policy, dict):
        mode = str(policy.get("mode") or "none")
        val = policy.get("currency_value")
        if mode == "single_currency" and val:
            return ("single_currency", str(val))
        if mode == "group_by_currency":
            return ("by_currency", None)
    return ("none", None)


def _load_metric_execution(
    executions: list[dict[str, Any]],
    raw_index: Any,
    label: str,
) -> tuple[tuple[int, dict[str, Any], dict[str, Any]] | None, dict[str, Any] | None]:
    if not isinstance(raw_index, int) or isinstance(raw_index, bool) or raw_index < 0 or raw_index >= len(executions):
        return None, {
            "ok": False,
            "queried": False,
            "reason": "invalid_execution_index",
            "field": label,
            "available_indices": list(range(len(executions))),
            "hint": f"Pass a valid integer {label} from previous execute_plan observation.execution_index.",
        }
    entry = executions[raw_index]
    exe = entry.get("execution") if isinstance(entry, dict) else None
    plan = entry.get("plan") if isinstance(entry, dict) else None
    if not isinstance(exe, dict) or not exe.get("ok"):
        return None, {
            "ok": False,
            "queried": False,
            "reason": "execution_not_ok",
            "field": label,
            "index": raw_index,
            "hint": f"Execution {raw_index} did not succeed; only ok=true certified execute_plan results can be compared.",
        }
    if exe.get("truncated"):
        return None, {
            "ok": False,
            "queried": False,
            "reason": "truncated_result",
            "field": label,
            "index": raw_index,
            "hint": f"Execution {raw_index} is truncated by row limit; cannot compute exact comparison or share on partial rows.",
        }
    cols = list(exe.get("columns") or [])
    if "metric_0" not in cols:
        return None, {
            "ok": False,
            "queried": False,
            "reason": "no_metric_column",
            "field": label,
            "index": raw_index,
            "hint": f"Execution {raw_index} has no certified metric_0 column; run an aggregate metric query first.",
        }
    return (raw_index, exe, plan if isinstance(plan, dict) else {}), None


def compute_derived_comparison(
    executions: list[dict[str, Any]],
    arguments: dict[str, Any],
    digits: int = 6,
) -> dict[str, Any]:
    """受控派生计算：只对本轮已执行认证结果（按 execution_index 引用）做 diff / growth_rate / ratio / share。
    严禁接受模型手填数字、严禁跨币种求和、严禁对截断结果算占比或对比。"""
    bad_keys = sorted(_FORBIDDEN_DERIVED_KEYS & set(arguments.keys()))
    if bad_keys:
        return {
            "ok": False,
            "queried": False,
            "reason": "raw_numbers_forbidden",
            "forbidden_keys": bad_keys,
            "hint": "compare_results only accepts execution_index references (left_index/right_index/index), never raw numbers.",
        }
    operation = str(arguments.get("operation") or "").strip().lower()
    if operation not in _DERIVED_OPERATIONS:
        return {
            "ok": False,
            "queried": False,
            "reason": "unsupported_operation",
            "allowed_operations": sorted(_DERIVED_OPERATIONS),
            "hint": "Set operation to one of: diff, growth_rate, ratio, share.",
        }
    if operation == "share":
        raw_idx = arguments.get("index")
        if raw_idx is None:
            raw_idx = arguments.get("left_index")
        if raw_idx is None:
            metric_indices = [
                i for i, e in enumerate(executions)
                if isinstance(e, dict)
                and isinstance(e.get("execution"), dict)
                and e["execution"].get("ok")
                and "metric_0" in (e["execution"].get("columns") or [])
            ]
            if len(metric_indices) == 1:
                raw_idx = metric_indices[0]
        loaded, err = _load_metric_execution(executions, raw_idx, "index")
        if err is not None:
            return err
        idx, exe, _plan = loaded  # type: ignore[misc]
        cols = list(exe.get("columns") or [])
        col_idx = {c: i for i, c in enumerate(cols)}
        metric_pos = col_idx["metric_0"]
        key_cols = [c for c in cols if c != "metric_0"]
        has_ccy = "currency" in col_idx
        ccy_pos = col_idx.get("currency")
        raw_rows = list(exe.get("rows") or [])
        totals: dict[Any, float] = {}
        parsed: list[tuple[list[Any], Any, float | None]] = []
        for row in raw_rows:
            val = _to_float_or_none(row[metric_pos])
            if val is not None and val < 0:
                return {
                    "ok": False,
                    "queried": False,
                    "reason": "negative_values_not_supported_for_share",
                    "index": idx,
                    "hint": "Share-of-total is undefined when metric values contain negatives.",
                }
            scope = row[ccy_pos] if (has_ccy and ccy_pos is not None) else None
            if val is not None:
                totals[scope] = totals.get(scope, 0.0) + val
            parsed.append((row, scope, val))
        out_rows: list[dict[str, Any]] = []
        for row, scope, val in parsed:
            total = totals.get(scope, 0.0)
            key_obj = {c: row[col_idx[c]] for c in key_cols}
            if val is None or total == 0.0:
                share_val = None
                share_pct = None
            else:
                ratio = val / total
                share_val = round(ratio, digits)
                share_pct = round(ratio * 100.0, 2)
            out_rows.append({
                "key": key_obj,
                "value": round(val, digits) if val is not None else None,
                "total": round(total, digits),
                "share": share_val,
                "share_pct": share_pct,
            })
        sem = dict(exe.get("semantic_columns") or {})
        return {
            "ok": True,
            "queried": False,
            "operation": "share",
            "index": idx,
            "metric": sem.get("metric_0"),
            "currency_scoped": has_ccy,
            "key_columns": key_cols,
            "semantic_columns": sem,
            "rows": out_rows,
        }

    # Binary operations: diff, growth_rate, ratio
    left_loaded, err = _load_metric_execution(executions, arguments.get("left_index"), "left_index")
    if err is not None:
        return err
    right_loaded, err = _load_metric_execution(executions, arguments.get("right_index"), "right_index")
    if err is not None:
        return err
    left_idx, left_exe, left_plan = left_loaded  # type: ignore[misc]
    right_idx, right_exe, right_plan = right_loaded  # type: ignore[misc]

    left_ccy = _currency_signature(left_exe, left_plan)
    right_ccy = _currency_signature(right_exe, right_plan)
    if left_ccy != right_ccy:
        return {
            "ok": False,
            "queried": False,
            "reason": "currency_mismatch",
            "left_currency": left_ccy,
            "right_currency": right_ccy,
            "hint": "Cannot compare executions with mismatched currency policies or currencies; re-query both with matching currency policy.",
        }

    left_cols = list(left_exe.get("columns") or [])
    right_cols = list(right_exe.get("columns") or [])
    left_keys = [c for c in left_cols if c != "metric_0"]
    right_keys = [c for c in right_cols if c != "metric_0"]
    left_sem = dict(left_exe.get("semantic_columns") or {})
    right_sem = dict(right_exe.get("semantic_columns") or {})
    if left_keys != right_keys or any(left_sem.get(c) != right_sem.get(c) for c in left_keys):
        return {
            "ok": False,
            "queried": False,
            "reason": "key_columns_mismatch",
            "left_key_columns": left_keys,
            "right_key_columns": right_keys,
            "hint": "Both executions must share identical grouping columns and semantic dimensions.",
        }

    # 若两边都带 time_bucket 且各自仅含 1 个不同的时间桶（例如单期查询误带了 time_bucket_grain=year），
    # 将该时间桶视为对比的两个时期轴而非行对齐键，按剩余非时间维度（如 currency / dim_0 或标量）对齐。
    align_keys = list(left_keys)
    left_period: Any = None
    right_period: Any = None
    if "time_bucket" in align_keys:
        lt_pos = left_cols.index("time_bucket")
        rt_pos = right_cols.index("time_bucket")
        left_buckets = {row[lt_pos] for row in (left_exe.get("rows") or [])}
        right_buckets = {row[rt_pos] for row in (right_exe.get("rows") or [])}
        if len(left_buckets) == 1 and len(right_buckets) == 1 and left_buckets != right_buckets:
            left_period = next(iter(left_buckets))
            right_period = next(iter(right_buckets))
            align_keys = [c for c in align_keys if c != "time_bucket"]

    def _index_rows(exe: dict[str, Any], cols: list[str], key_cols: list[str]) -> tuple[dict[tuple[Any, ...], float | None] | None, bool]:
        cidx = {c: i for i, c in enumerate(cols)}
        mpos = cidx["metric_0"]
        mapping: dict[tuple[Any, ...], float | None] = {}
        for row in exe.get("rows") or []:
            ktuple = tuple(row[cidx[c]] for c in key_cols)
            if ktuple in mapping:
                return None, True
            mapping[ktuple] = _to_float_or_none(row[mpos])
        return mapping, False

    left_map, left_dup = _index_rows(left_exe, left_cols, align_keys)
    right_map, right_dup = _index_rows(right_exe, right_cols, align_keys)
    if left_dup or right_dup or left_map is None or right_map is None:
        return {
            "ok": False,
            "queried": False,
            "reason": "duplicate_group_keys",
            "hint": "Duplicate grouping keys found; cannot align rows deterministically.",
        }

    ordered_keys = list(left_map.keys()) + [k for k in right_map if k not in left_map]
    if not ordered_keys and not align_keys:
        ordered_keys = [()]

    out_rows = []
    for ktuple in ordered_keys:
        lv = left_map.get(ktuple)
        rv = right_map.get(ktuple)
        item: dict[str, Any] = {
            "key": {c: v for c, v in zip(align_keys, ktuple)},
            "left_value": round(lv, digits) if lv is not None else None,
            "right_value": round(rv, digits) if rv is not None else None,
        }
        if lv is None or rv is None:
            if operation in {"diff", "growth_rate"}:
                item["diff"] = None
            if operation == "growth_rate":
                item["growth_rate"] = None
                item["growth_pct"] = None
            elif operation == "ratio":
                item["ratio"] = None
                item["ratio_pct"] = None
            item["note"] = "missing_or_null_operand"
        else:
            diff_val = round(lv - rv, digits)
            if operation == "diff":
                item["diff"] = diff_val
            elif operation == "growth_rate":
                item["diff"] = diff_val
                if rv == 0.0:
                    item["growth_rate"] = None
                    item["growth_pct"] = None
                    item["note"] = "zero_baseline"
                else:
                    gr = (lv - rv) / rv
                    item["growth_rate"] = round(gr, digits)
                    item["growth_pct"] = round(gr * 100.0, 2)
            elif operation == "ratio":
                if rv == 0.0:
                    item["ratio"] = None
                    item["ratio_pct"] = None
                    item["note"] = "zero_denominator"
                else:
                    rt = lv / rv
                    item["ratio"] = round(rt, digits)
                    item["ratio_pct"] = round(rt * 100.0, 2)
        out_rows.append(item)

    result_payload: dict[str, Any] = {
        "ok": True,
        "queried": False,
        "operation": operation,
        "left_index": left_idx,
        "right_index": right_idx,
        "left_metric": left_sem.get("metric_0"),
        "right_metric": right_sem.get("metric_0"),
        "key_columns": align_keys,
        "semantic_columns": left_sem,
        "rows": out_rows,
    }
    if left_period is not None and right_period is not None:
        result_payload["left_period"] = left_period
        result_payload["right_period"] = right_period
    return result_payload
