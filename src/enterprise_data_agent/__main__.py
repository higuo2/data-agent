# 命令行入口：默认走 Data Agent 循环；口径明确时才只读查库。
from __future__ import annotations
import argparse
import json
from pathlib import Path
from .agent import DataAgent
from .agent.model import load_env_file
from .catalog import Catalog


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


def main() -> None:
    p = argparse.ArgumentParser(description="Run a data question through the Agent loop")
    p.add_argument("--catalog", type=Path, required=True)
    p.add_argument("--umodel-pack", type=Path, required=True)
    p.add_argument("--config", type=Path, default=Path("config/default.json"))
    p.add_argument("--question", required=True)
    args = p.parse_args()
    load_env_file(Path.cwd() / ".env")
    config = load_config(args.config)
    catalog = Catalog.load(args.catalog, umodel_pack=args.umodel_pack)
    result = DataAgent(catalog, config).run(args.question)
    print(json.dumps(result.to_json(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
