# 命令行入口：默认走 Data Agent 循环；口径明确时才只读查库。
from __future__ import annotations
import argparse
import json
from pathlib import Path
from typing import Callable
from .agent import DataAgent
from .agent.model import load_env_file
from .catalog import Catalog
from .plan.slots import SessionState


def merge_config(base: dict, overlay: dict) -> dict:
    """本地配置盖住同名项。嵌套对象逐项合并，不把整个 model 段换成三行。"""
    merged = dict(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = merge_config(merged[key], value)
        else:
            merged[key] = value
    return merged


def load_config(path: Path) -> dict:
    config = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    local = Path("config/local.json")
    if local.is_file() and local.resolve() != path.resolve():
        overlay = json.loads(local.read_text(encoding="utf-8"))
        if isinstance(overlay, dict):
            config = merge_config(config, overlay)
    return config


def _brief_execution(item: dict) -> dict:
    if "values" in item and "rows" not in item:
        return {"ok": item.get("ok"), "dimension_id": item.get("dimension_id"), "values": item.get("values")}
    out: dict = {
        "ok": item.get("ok"),
        "row_count": item.get("row_count"),
        "columns": item.get("columns"),
        "rows": item.get("rows"),
    }
    for key in (
        "source_id",
        "query_mode",
        "semantic_columns",
        "applied_filters",
        "truncated",
        "sql",
        "params",
        "comparison",
    ):
        val = item.get(key)
        if val not in (None, [], {}):
            out[key] = val
    if isinstance(item.get("detail"), dict):
        det = item["detail"]
        out["detail"] = {
            "row_count": det.get("row_count"),
            "truncated": det.get("truncated"),
            "columns": det.get("columns"),
            "rows": det.get("rows"),
        }
    if isinstance(item.get("parts"), list) and item["parts"]:
        out["parts"] = [_brief_execution(part) for part in item["parts"] if isinstance(part, dict)]
    return out


def format_brief(result) -> dict:
    payload = result.to_json()
    brief: dict = {
        "question": payload.get("question"),
        "decision": payload.get("decision"),
        "reason": payload.get("reason"),
        "tool_names": payload.get("tool_names") or [],
    }
    if payload.get("answer") is not None:
        brief["answer"] = payload["answer"]
    if payload.get("provenance") is not None:
        brief["provenance"] = payload["provenance"]
    pending = (payload.get("session") or {}).get("pending_clarification")
    if pending:
        brief["clarification"] = pending
    if payload.get("decision") == "refused":
        for step in reversed(payload.get("steps") or []):
            obs = step.get("observation") if isinstance(step, dict) else None
            if step.get("tool") == "submit_semantic_query" and isinstance(obs, dict) and obs.get("feedback"):
                brief["suggestion"] = obs["feedback"]
                break
    raw_execs = [
        item.get("execution") if isinstance(item.get("execution"), dict) else item
        for item in (payload.get("executions") or [])
        if isinstance(item, dict)
    ]
    sql_execs = [ex for ex in raw_execs if "rows" in ex or "parts" in ex]
    shown = sql_execs or raw_execs
    if len(shown) > 1:
        brief["executions"] = [_brief_execution(ex) for ex in shown]
    elif len(shown) == 1:
        brief["execution"] = _brief_execution(shown[0])
    elif isinstance(payload.get("execution"), dict):
        brief["execution"] = _brief_execution(payload["execution"])
    return brief


def run_interactive(
    agent: DataAgent,
    brief: bool = True,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> None:
    """多轮交互式问数循环，保持 SessionState 以支持澄清反问与恢复。"""
    session = SessionState()
    output_fn("Data Agent interactive mode (type 'exit' or 'quit' to stop, 'reset' to clear session).")
    while True:
        prompt = "[clarify]> " if session.pending_clarification else "> "
        try:
            line = input_fn(prompt)
        except (EOFError, KeyboardInterrupt):
            break
        text = line.strip()
        if not text:
            continue
        if text.casefold() in {"exit", "quit", ":q"}:
            break
        if text.casefold() in {"reset", ":reset"}:
            session = SessionState()
            output_fn("Session reset.")
            continue
        try:
            result = agent.run(text, session=session)
        except Exception as exc:
            output_fn(json.dumps({
                "question": text,
                "decision": "error",
                "reason": f"{type(exc).__name__}: {exc}",
            }, ensure_ascii=False, indent=2))
            continue
        session = result.session or session
        output = format_brief(result) if brief else result.to_json()
        output_fn(json.dumps(output, ensure_ascii=False, indent=2))
        if session.pending_clarification:
            output_fn("(提示：请直接回复以上选项，或输入 reset / 放弃 取消当前澄清并提问新问题)")
        if session.closed:
            session = SessionState()


def main() -> None:
    p = argparse.ArgumentParser(description="Run a data question through the Agent loop")
    p.add_argument("--catalog", type=Path, required=True)
    p.add_argument("--umodel-pack", type=Path, required=True)
    p.add_argument("--config", type=Path, default=Path("config/default.json"))
    p.add_argument("--question", default=None)
    p.add_argument("--interactive", "-i", action="store_true", help="Start multi-turn interactive REPL")
    p.add_argument("--brief", action="store_true", help="Print compact summary without full schema/plan trace")
    args = p.parse_args()
    if not args.interactive and not args.question:
        p.error("Provide --question or --interactive")
    load_env_file(Path.cwd() / ".env")
    config = load_config(args.config)
    catalog = Catalog.load(args.catalog, umodel_pack=args.umodel_pack)
    agent = DataAgent(catalog, config)
    if args.interactive:
        run_interactive(agent, brief=bool(args.brief))
        return
    result = agent.run(args.question)
    output = format_brief(result) if args.brief else result.to_json()
    print(json.dumps(output, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
