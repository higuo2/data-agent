# Enterprise Data Agent

干净重写的企业数据助手。当前进度、目标和未完成项见 [`progress.md`](progress.md)。开发约束见 [`AGENTS.md`](AGENTS.md)。

当前命令行走 Data Agent 循环：路由、检索系统/表、编号定位、提交语义查询、只读执行。歧义、闲聊和写操作不会查库。语义请求只含认证名字；JOIN 由对象图计划生成器沿认证边产生，再渲染方言 SQL。别名变体如「合同总金额」可以规划；角色不清时返回澄清。按月分桶、比较、`IN`、Top-N、`COUNT DISTINCT`、同粒度比率、当前版本、组合指标和带有效期的客户映射已接入。

## 运行预检

在本目录、Python 3.10+：

```sh
PYTHONPATH=src python -m enterprise_data_agent \
  --catalog testdata/fixture/catalog.json \
  --umodel-pack models \
  --brief \
  --question "SK-0001 的含税合同金额是多少？"
```

加上 `--interactive`（可配合 `--brief`）进入多轮交互式问数模式，支持澄清反问后在同一会话中直接回复并恢复执行（输入 `reset` 清空会话，`exit` 退出）：

```sh
PYTHONPATH=src python -m enterprise_data_agent \
  --catalog testdata/fixture/catalog.json \
  --umodel-pack models \
  --interactive --brief
```

调用模型时，三件套用通用变量名：`OPENAI_BASE_URL`、`OPENAI_API_KEY`、`OPENAI_MODEL`。写在项目目录的 `.env` 里，或写在不入库的 `config/local.json` 的 `model.base_url`、`model.api_key`、`model.name`。环境变量优先。开关仍是 `DATA_AGENT_MODEL_ENABLED`。`config/default.json` 只写变量名、协议和上限，不写供应商或模型名。`provider` 为 `openai` 表示 OpenAI 兼容的 `chat/completions`，不是某一家供应商。命令行启动时读取当前目录的 `.env`，不覆盖已经存在的环境变量。`.env` 不进 Git。pytest 不读 `.env`。

换成 `香港地区的已签合同金额是多少？` 看澄清拒绝，换成 `你好` 看路由。输出里的 `preflight` 仍有候选表、指标和实体；`plan` 是查询计划，`execution` 只在计划通过校验后出现。大目录检索评测用 `testdata/large-catalog/generate.py` 在测试里生成 30 个系统、500+ 张表，不查业务行。

## 运行测试

```sh
python -m pip install -e ".[dev]"
pytest
```

连接真实 MySQL 数据源时按需安装可选驱动（CI 默认不装驱动、不起 MySQL）：

```sh
python -m pip install -e ".[mysql]"
```

多库 Golden Eval 评测脚本（统计选库准确率、黄金表 Top-5 召回、红线零突破与分域零退化）：

```sh
python scripts/run_golden_eval.py --catalog <catalog.json> --pack models --cases <cases.json> --out out/golden_eval.json
```

259 个测试。其中 26 个覆盖目录、路由、检索、编号和歧义；38 个覆盖查询计划的接受、拒绝和只读执行；13 个覆盖从问句到计划的接受和拒绝；14 个覆盖槽位填充和多轮澄清；18 个覆盖时间分桶、比较、`IN` 和 Top-N；9 个覆盖版本过滤、组合指标、快照日期和跨系统映射；50 个覆盖大目录三级检索、Top-5 召回、扇出零逃逸和 40 题行为矩阵；7 个覆盖 UModel YAML pack 与手写 JSON 对拍；12 个覆盖 Agent 循环、工具注册、澄清恢复和有界重试；20 个覆盖对象图走边、`COUNT DISTINCT`、同粒度比率、过滤组合和扇出/口径反例；12 个覆盖候选包扫描、人审升格、pack 覆盖 JSON、业务词改从实体来，以及候选别名对 Top-5 的影响；5 个覆盖只读 SQLite Connector、拒绝写入、超时配置和假连接注入；3 个覆盖包分层、import 方向和夹具新路径；7 个覆盖 `profile` / `promote` / `validate`、从 SQLite 生成目录，以及按抽样起草指标、歧义和编号；5 个覆盖密钥扫描和 CI workflow；20 个覆盖假模型选工具、语义请求、单表行样本、指标引导、OpenAI 兼容三件套，以及提示词和上限来自配置。`.github/workflows/test.yml` 在 push 和 PR 上跑同一套 pytest。`.github/workflows/model.yml` 只在手动触发时检查 `OPENAI_API_KEY`、`OPENAI_BASE_URL`、`OPENAI_MODEL` 是否存在，不打印密钥。默认 `model.enabled` 为 false。业务库经包根 `connector.py` 只读打开。问句读 `models/`，夹具在 `testdata/fixture/`。需要 `PyYAML`。`make test` 跑测试，`make validate` 检查 `models/`，`make profile` 把候选写到 `out/profile`。

维护 pack：

```sh
PYTHONPATH=src python -m enterprise_data_agent.cli catalog --config config/default.json --out <目录/catalog.json> --system <id>=<sqlite 文件>
PYTHONPATH=src python -m enterprise_data_agent.cli validate --pack models --catalog testdata/fixture/catalog.json
PYTHONPATH=src python -m enterprise_data_agent.cli profile --catalog testdata/fixture/catalog.json --config config/default.json --out out/profile
PYTHONPATH=src python -m enterprise_data_agent.cli promote --path <某个.yaml> --reviewer <名字>
```
