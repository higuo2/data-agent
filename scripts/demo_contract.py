"""Run a scripted clarification and a real SQLite aggregation without a model service."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from enterprise_data_agent.agent import DataAgent, FakeModel, ToolChoice
from enterprise_data_agent.catalog import Catalog
from enterprise_data_agent.plan.slots import SessionState


def main() -> None:
    os.environ["DATA_AGENT_EMBEDDING_ENABLED"] = "false"
    os.environ["DATA_AGENT_MODEL_ENABLED"] = "true"
    config = json.loads((ROOT / "config/default.json").read_text(encoding="utf-8"))
    config["model"]["enabled"] = True  # Exercise the tool loop with the injected local model.
    catalog = Catalog.load(ROOT / "testdata/fixture/catalog.json", umodel_pack=ROOT / "models")
    question = "按城市统计已签合同金额"
    reply = "买方城市"
    model = FakeModel([
        ToolChoice("submit_semantic_query", {"question": question, "metric_id": "signed_contract_amount"}),
        ToolChoice("submit_semantic_query", {"question": reply}),
        ToolChoice("execute_plan", {}),
    ])
    agent = DataAgent(catalog, config, model)
    session = SessionState()
    print("离线示例 | 模拟模型工具选择，使用本地 SQLite 实际查询")
    print("用户：", question)
    first = agent.run(question, session=session)
    if first.decision != "clarify" or first.execution is not None:
        raise RuntimeError(f"未在歧义处停止：{first.decision} / {first.reason}")
    print("待澄清：", first.reason, "（尚未执行统计）")
    print("用户：", reply)
    second = agent.run(reply, session=session)
    if second.decision != "execute" or not second.execution or not second.execution["ok"]:
        raise RuntimeError(f"未能执行查询：{second.decision} / {second.reason}")
    result = second.execution
    if not result["rows"] or result.get("truncated"):
        raise RuntimeError("结果为空或被截断，请核对样例数据和查询限制。")
    print("SQL：", result["sql"])
    print("参数：", result["params"])
    print("买方城市     币种       已签合同含税金额")
    for amount, city, currency in sorted(result["rows"], key=lambda row: (row[1], row[2])):
        print(f"{city}         {currency}        {amount:>14,.2f}")


if __name__ == "__main__":
    main()
