# Data Agent

用自然语言查询多个业务系统。用户只需说清想知道什么，Agent 负责找库、找表，遇到有歧义的业务口径会追问。模型提交结构化请求，由 Python 规划器根据已审核的指标和表关系生成只读查询。

> **用户**　按城市统计已签合同金额。
>
> **Agent**　要按买方城市还是卖方城市统计？
>
> **用户**　按买方城市。

这里的区别会改变统计结果。一份合同同时有买方和卖方，关联双方后直接求和会把金额算两遍。选定买方后，系统只关联买方记录，按城市和币种分别汇总已签合同的含税金额。可查看对应的[指标定义](models/contracts/metric/signed_contract_amount.yaml)和[买方城市定义](models/contracts/dimension/buyer_city.yaml)。

## 我具体做了什么

我把同一套 Python 问数流程接到了 SQLite 和 MySQL 上。业务同事可以直接说“合同金额”，接入人员可在业务模型包里统一维护金额的定义。下面四项工作可以分别验收。

| 我解决的问题 | 我做的实现 | 如何复核 |
| --- | --- | --- |
| 同一个词可能有多个业务含义 | 我把指标、角色和币种规则写进可审核的模型包。遇到“城市”歧义，Agent 暂停统计并保留上下文 | [运行两轮合同演示](#离线合同演示) |
| 关联多张表后可能重复算钱 | 我用 Python 实现对象图寻路、计划生成和独立校验。模型指定指标和维度，程序检查角色过滤与关联基数后生成只读 SQL | [查看合同关联和执行依据](ARCHITECTURE.md#一次问数如何完成) |
| 每接一个库都要重新梳理业务定义 | 我把表结构采集、候选生成和审核发布做成命令行工具。相同引擎下可复用现有问数流程 | [用 6 张表生成候选定义](ARCHITECTURE.md#接入新库) |
| 只看最终分数，难定位错误 | 我把初始选库、执行决策、结果和红线检查分别记录，能区分选错库、查错数据和回答缺少依据 | [核对逐题判定](out/scorecard.json) |

**两项设计参考**　 我借鉴了阿里 UModel 的对象与关系建模方式，以及 NVIDIA Auto Ontology 的候选起草与人工认证流程。在线查询规划和离线接入工具都在本项目中用 Python 实现。可沿[两个上游项目的代码对照](ARCHITECTURE.md#两个上游项目如何影响了设计)核实具体边界。

## 验收入口

| 想确认什么 | 查看或运行 |
| --- | --- |
| 能否在本机查出正确金额 | [离线合同演示](#离线合同演示) · [业务模型](models/contracts/) |
| 如何复用到其他系统 | [架构说明](ARCHITECTURE.md) · [源码导读](ARCHITECTURE.md#源码导读) |
| 评测覆盖了哪些问题 | [历史评测与两道失败题](out/evaluation.md) · [105 题基准](benchmarks/golden_eval.json) |
| 如何自由提问 | [交互问数](#交互问数) · [样例题](testdata/fixture/questions.jsonl) |

联合目录覆盖 **16 个系统、101 张表**。已有真模型基准通过 **103/105**，其中纯检索 8/8，其余任务 95/97，包含按预期澄清和拒答的题目。23 次红线检查零违规。完整复测需自行准备聊天模型与 11 个外部 MySQL 库。以下演示只使用包内数据。

## 离线合同演示

在解压出的 `Data-Agent` 目录（含 `pyproject.toml`）打开终端，使用 Python 3.10 及以上版本，建议 3.12。首次安装依赖需要访问软件源或使用已备好的本地安装包。若已有项目环境，直接运行最后一条命令。

**macOS / Linux**

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
python scripts/demo_contract.py
```

**Windows PowerShell**

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe scripts/demo_contract.py
```

[演示脚本](scripts/demo_contract.py) 用固定的工具调用模拟模型选择，自动输入“按城市统计已签合同金额”和“买方城市”。Agent 实际处理两轮会话、生成计划、校验并查询合成 SQLite。无需填写密钥、启动 MySQL 或访问网络。自由问法的理解能力需另用聊天模型验证。

**核对三个结果**

1. 角色未确定时出现澄清提示，统计查询尚未执行。
2. 补充买方后，终端打印生成的 SQL 和参数。角色为 `BUYER`，合同状态为 `SIGNED`。
3. 两座城市各有三行，分别保留三种币种。以下是上海的预期结果，可直接逐行核对。

```text
买方城市 | 币种 | 已签合同含税金额
上海 | CNY | 590,928.24
上海 | HKD | 700,595.19
上海 | USD | 430,507.81
```

## 离线快速检查

在项目根目录执行。PowerShell 下可将命令开头的 `python` 换成 `.\.venv\Scripts\python.exe`。

```sh
python -m enterprise_data_agent.cli validate --pack models --catalog warehouse/catalog_coexist.json
python -m pytest -q tests/test_planner.py -k "ambiguous_city or buyer_city"
```

目录校验成功时退出码为 0。测试检查角色有歧义时是否停止，以及明确买方后能否执行。要核对历史运行中的初选与执行来源，可查看下方的[选库复核](#选库复核)。

## 交互问数

**本节会调用聊天模型，按所用服务计费。** 先用项目自带的 [SQLite 样例](testdata/fixture/README.md) 体验开头的对话。样例包含 CRM、合同、销售和财务四个系统，共 24 张合成数据表。

### 配置聊天模型

首次使用时，从 [.env.example](.env.example) 复制一份到项目根目录的 `.env`。已有文件时直接编辑。问数命令优先使用终端已设置的环境变量。

```sh
cp -n .env.example .env
```

填写支持工具调用的 OpenAI 兼容接口，替换下面的占位值。地址末尾省略斜杠，程序会追加 `/chat/completions`。

```dotenv
DATA_AGENT_MODEL_ENABLED=true
OPENAI_BASE_URL=https://your-gateway.example/v1
OPENAI_MODEL=your-model-id
OPENAI_API_KEY=YOUR_API_KEY
DATA_AGENT_EMBEDDING_ENABLED=false
```

### 运行示例

```sh
python -m enterprise_data_agent \
  --catalog testdata/fixture/catalog.json \
  --umodel-pack models --interactive --brief
```

输入「按城市统计已签合同金额」，看到 `[clarify]>` 后输入「买方城市」。输入 `reset` 清空会话，输入 `exit` 退出。也可以直接指定买方，做一次单轮查询。

```sh
python -m enterprise_data_agent \
  --catalog testdata/fixture/catalog.json \
  --umodel-pack models --brief \
  --question "按买方城市统计已签合同金额。"
```

先看 JSON 中的 `decision`。需要澄清时看 `clarification`，拒答时看 `reason`。查询成功后，用 `answer` 查看结论，结合 `execution` 中的 SQL、参数和结果行核对数字，用 `provenance` 追溯数据来源。去掉 `--brief` 可查看完整工具调用和计划。

### 切换到多库环境

[联合目录](warehouse/catalog_coexist.json) 包含 5 个随包提供的 SQLite 库和 11 个需自行准备的 BIRD MySQL 库，共 101 张表。准备好相应的 MySQL 库后，使用上面的问数命令，将 `--catalog` 的值换成 `warehouse/catalog_coexist.json`。

连接 MySQL 前安装驱动，并按目录配置只读账号。默认连接为 `bird_ro@127.0.0.1:3306`，密码填入 `.env` 的 `BIRD_MYSQL_PASSWORD`。使用其他主机时，同时核对目录中的连接地址和集成测试使用的 `BIRD_MYSQL_HOST`。

```sh
python -m pip install -e ".[dev,mysql]" "PyMySQL[rsa]>=1.1,<2"
```

## 选库复核

这两题展示了初选和最终执行的区别。运行以下命令可检查首选系统和前五张候选表。两题在默认词法检索下都选错了首选系统，预期输出为 `0/2`。下面两列系统名取自同一轮历史真模型报告，可在[逐题结果](out/scorecard.json)中按题号查阅 `top_system` 和 `exec_source`。

```sh
python -m enterprise_data_agent.eval --mode retrieval --case SC03,FX06 --out out/retrieval_sample.json
```

| 题号 | 问题 | 初始首选库 | 最终执行库 | 真模型判定 |
| --- | --- | --- | --- | --- |
| `SC03` | 学生社团一共有多少成员？ | `bird_codebase_community` | `bird_student_club` | 通过 |
| `FX06` | 2025 年开出去的发票，按币种分别开了多少金额、多少张？ | `bird_debit_card_specializing` | `finance` | 通过 |

离线命令只重算初选。历史运行中，Agent 在后续步骤修正了这两题的选库，最后均通过。完整离线检索覆盖 87 题，85 题通过，另有 18 题缺少适用的检索标注。完整成绩仍按原始 105 题逐题判定统计。

## 测试与评测

| 要验证什么 | 如何运行 | 如何看结果 |
| --- | --- | --- |
| 口径澄清、回答数字与查询结果是否一致 | `python -m pytest tests/test_p0_evidence.py` | 默认使用脚本模拟模型决策，缺少 MySQL 主机配置时跳过真库专项 |
| 全部自动化测试 | `python -m pytest` | 查看失败项和跳过项。真库测试从当前进程读取 `BIRD_MYSQL_HOST` 和 `BIRD_MYSQL_PASSWORD` |
| 选库与候选表召回 | `python -m enterprise_data_agent.eval --mode retrieval --out out/retrieval.json` | 查看首选系统命中率、前五张候选表覆盖率和跳过题数 |

### 复核评测

先阅读[全量评测摘要](out/evaluation.md)，再用题号对照 [逐题判定](out/scorecard.json) 与 [题库](benchmarks/golden_eval.json)。本地运行的检索评测只核对选库与候选表，不能用它计算端到端答题率。

真模型评测使用 `--mode live`，会调用付费接口。复核单题时用 `--case` 指定题号，用 `--snapshot-id` 标注数据版本，用 `--out` 写入新的报告文件。**每次全量调用前都必须取得密钥持有人对本次运行的明确授权。** 请将新生成的报告保存在受控目录，因为其中可能含原始查询和答案。

## 数据与复现范围

- [合同等四个业务样例](testdata/fixture/README.md) 采用合成数据。可直接用 SQLite 问数，也可以阅读生成脚本了解数据分布。
- [联合目录](warehouse/catalog_coexist.json) 另含招聘样例和 11 个 MySQL 系统的结构定义。交付版招聘样例已清空电话和邮箱，简历正文替换为示例标记。外部 MySQL 原始数据和服务需自行准备。
- [自动化测试](tests/) 依赖空白配置模板、忽略规则和离线测试工作流来校验凭据处理。解压时请保留隐藏文件。可在项目根目录用 `python -m pytest -o addopts= -q -rs` 查看通过数和跳过原因。

## 常见问题

| 现象 | 检查方法 |
| --- | --- |
| 问数返回 `model_required` | 在项目根目录运行，检查 `.env` 中的启用开关、网关、模型名和密钥，以及终端是否已有同名变量 |
| 装了依赖仍然找不到模块 | 激活项目虚拟环境，在项目根目录执行 `export PYTHONPATH=src` |
| 离线检索通过，执行时报 MySQL 连接错误 | 检索只读取元数据。检查 MySQL 服务、只读账号权限和目录中的主机、端口及库名 |
| 模型请求证书校验失败 | 在终端设置 `SSL_CERT_FILE` 指向本机可信 CA 文件，保留 TLS 校验 |
