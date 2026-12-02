# 命令行入口：默认走 Data Agent 循环；口径明确时才只读查库。
from __future__ import annotations
import argparse
import json
from pathlib import Path
from .agent import DataAgent
from .catalog import Catalog


def main() -> None:
    p = argparse.ArgumentParser(description="Run a data question through the Agent loop")
    p.add_argument("--catalog", type=Path, required=True)
    p.add_argument("--ontology", type=Path, required=True)
    p.add_argument("--umodel-pack", type=Path, default=None)
    p.add_argument("--config", type=Path, default=Path("config/default.json"))
    p.add_argument("--question", required=True)
    args = p.parse_args()
    config = json.loads(args.config.read_text(encoding="utf-8")) if args.config.exists() else {}
    catalog = Catalog.load(args.catalog, args.ontology, umodel_pack=args.umodel_pack)
    result = DataAgent(catalog, config).run(args.question)
    print(json.dumps(result.to_json(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
