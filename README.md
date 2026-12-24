# Enterprise Data Agent

干净重写的企业级智能问数 Data Agent（纯 Python，无 LangGraph，模型严禁编写 SQL）。完整进度、里程碑、评测基线与未完成项见 [`progress.md`](progress.md)，开发约束见 [`AGENTS.md`](AGENTS.md)。

核心机制：UModel YAML 语义层（`models/`）+ 对象图计划生成器 + `QueryPlanValidator` 防扇出/多币种/口径校验 + 双引擎只读 Connector（SQLite & MySQL）+ 原生 Function Calling 多步 Data Agent（含多轮对话记忆、受控派生对比、同表多指标/`HAVING`/`MIN-MAX`、答案溯源卡片、数值防幻觉落地校验与 0 行有界自检）。

## 环境准备与模型配置

Python 3.10+：

```sh
python -m pip install -e ".[dev]"
```

如需连接真实 MySQL 数据源，按需安装可选驱动（CI 默认不装驱动、不起 MySQL）：

```sh
python -m pip install -e ".[mysql]"
```

本系统采用**单轨模型路径**（已退役无模型词法兜底；未启用模型时 `DataAgent.run()` 明确返回 `refused: model_required`）。在项目根目录创建 `.env`（不入 Git）或 `config/local.json`（不入 Git）配置 OpenAI 兼容接口三件套（环境变量优先）：

```env
DATA_AGENT_MODEL_ENABLED=true
OPENAI_BASE_URL=https://your-openai-compatible-endpoint/v1
OPENAI_API_KEY=your-api-key
OPENAI_MODEL=your-model-name
```

可选开启混合语义检索（Hybrid Search，默认关闭保 CI 离线运行）：

```env
DATA_AGENT_EMBEDDING_ENABLED=true
OPENAI_EMBEDDING_MODEL=BAAI/bge-m3
```

`config/default.json` 仅保存变量名、协议与安全上限，不含任何供应商地址或密钥；`pytest` 不读取 `.env`。

## 运行问数 CLI

单轮问数（`--brief` 输出精简结论、执行 SQL 与确定性溯源卡片 `provenance`）：

```sh
PYTHONPATH=src python -m enterprise_data_agent \
  --catalog testdata/fixture/catalog.json \
  --umodel-pack models \
  --brief \
  --question "SK-0001 的含税合同金额是多少？"
```

多轮交互式问数（支持多轮记忆下钻、澄清反问恢复；输入 `reset` 清空会话，`exit` 退出）：

```sh
PYTHONPATH=src python -m enterprise_data_agent \
  --catalog testdata/fixture/catalog.json \
  --umodel-pack models \
  --interactive --brief
```

7 系统多引擎共存目录（4 夹具 SQLite + `rms` SQLite + `bird_financial` / `bird_student_club` MySQL，需先设 `BIRD_MYSQL_PASSWORD` 等环境变量）：

```sh
PYTHONPATH=src python -m enterprise_data_agent \
  --catalog testdata/catalog_coexist_bird_mysql.json \
  --umodel-pack models \
  --interactive --brief
```

## 运行测试与评测

```sh
pytest
```

- 离线 CI 默认运行全部离线单测并自动跳过真实 MySQL 冒烟测试（零外网依赖、零 API key 依赖）；本地配置 `BIRD_MYSQL_HOST` / `BIRD_MYSQL_PORT` / `BIRD_MYSQL_USER` / `BIRD_MYSQL_PASSWORD` / `BIRD_MYSQL_DATABASE` 后可连真 MySQL 跑通全量测试（当前基线见 [`progress.md`](progress.md)）。
- `.github/workflows/test.yml` 在 push / PR 上运行离线 `pytest`；`.github/workflows/model.yml` 手动触发检查模型环境变量存在性（不打印密钥）。
- `make test` 跑测试，`make validate` 校验 `models/`，`make profile` 将候选模型包写到 `out/profile`。

多库 Golden Eval 评测脚本（56 题多引擎检索与 Live 大盘，支持可选 `--embedding` 对照）：

```sh
python scripts/run_golden_eval.py --mode retrieval --catalog testdata/catalog_coexist_bird_mysql.json --pack models --cases testdata/golden_eval.json --out out/golden_eval_retrieval.json
python scripts/run_golden_eval.py --mode retrieval --embedding --catalog testdata/catalog_coexist_bird_mysql.json --pack models --cases testdata/golden_eval.json --out out/golden_eval_hybrid.json
python scripts/run_golden_eval.py --mode live --catalog testdata/catalog_coexist_bird_mysql.json --pack models --cases testdata/golden_eval.json --out out/golden_eval_live.json
```

## 维护 UModel Pack

```sh
PYTHONPATH=src python -m enterprise_data_agent.cli catalog --config config/default.json --out <目录/catalog.json> --system <id>=<sqlite 文件>
PYTHONPATH=src python -m enterprise_data_agent.cli validate --pack models --catalog testdata/catalog_coexist_bird_mysql.json
PYTHONPATH=src python -m enterprise_data_agent.cli profile --catalog testdata/fixture/catalog.json --config config/default.json --out out/profile
PYTHONPATH=src python -m enterprise_data_agent.cli promote --path <某个.yaml> --reviewer <名字>
```
