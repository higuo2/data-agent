# Data Agent

基于 **UModel 语义层 + 对象图计划生成器 + 原生 Python Agent** 的多库自然语言问数工具。

用户只需要用自然语言提问，不需要知道系统名、表名或列名。大模型只负责理解意图、探索目录并提交结构化语义请求（`SemanticRequest`），不编写自由 SQL；真正的表关联、口径过滤、安全校验和只读 SQL 生成全部由确定性的 Python 代码完成。

项目已支持 SQLite 与 MySQL 共用同一套问数代码，当前联合目录已完成 **16 个业务系统、101 张表的元数据接入**（BIRD mini-dev 11 个 MySQL 库 + 5 个本地合成 SQLite 样例库），支持已建模范围内的语义查询。接入同引擎新库只需新增目录配置和 YAML 模型包，无需修改 Agent 推理代码。

**核心工程实现与设计借鉴**：
- **纯 Python 多步 Agent 循环**：无重框架黑盒，内置目录发现、多库纠偏、会话记忆、澄清挂起/恢复与受控派生计算；硬禁 `run_sql`。
- **确定性对象图查询规划器**：借鉴 [阿里 UnifiedModel (UModel)](https://github.com/alibaba/UnifiedModel) 的语义层与对象关系建模思想，纯 Python 自研对象图寻路、独立计划校验、1:N 运行时防扇出唯一性预检、多币种策略校验与只读方言渲染。
- **离线自动建模接入流水线**：借鉴 [NVIDIA Auto Ontology](https://github.com/NVIDIA/auto-ontology) 的离线扫库探针与语义起草思路，纯 Python 自研目录采集、字典合并、统计探针、LLM 语义起草与人工安全升格发布。
- **工程验证与四本账评测**：400+ 条自动化测试与覆盖发现/决策/结果/红线四本账的回归评测框架。

| 参考项目 | 借鉴的核心设计 | 本项目原生实现范围 |
|---|---|---|
| **[阿里 UnifiedModel (UModel)](https://github.com/alibaba/UnifiedModel)** | 实体集/指标集/维度/关系边分离建模、由对象图生成查询计划 | 纯 Python 自研加载校验、BI 对象图规划、防扇出与只读 SQL 渲染（未直接集成上游 Go 运行时） |
| **[NVIDIA Auto Ontology](https://github.com/NVIDIA/auto-ontology)** | 离线扫库统计探针 + LLM 语义起草候选本体再经人审转正 | 纯 Python 自研离线接入 CLI，将候选建模与在线禁 `run_sql` 查询彻底隔离 |

## 它能做什么：以 BIRD 银行库（`bird_financial`）为例

在 BIRD 的捷克银行库（8 张表、107 万行）里，贷款表 `loan` 和地区表 `district` 不能直接关联，必须经 `account` 跳两张表；地区表的大区列名是无语义代码 `A3`；贷款状态则是单字母 `A / B / C / D`。

| 典型场景 | 示例问题 | 实际行为与输出 |
|---|---|---|
| **两跳对象图 JOIN**（`BF01`） | 按捷克大区统计银行贷款总额是多少？ | 模型只提交指标 `bird_financial_loan_amount` 和维度 `bird_financial_district_region`。Python 规划器沿两条认证关系边自动生成 `loan → account → district.A3` 两跳只读 SQL，返回 8 个大区总额（如南摩拉维亚 `19,678,848`）。 |
| **语义枚举映射**（`BF04`） | 违约欠款中的贷款总额是多少？ | 语义层将“违约欠款中”映射为参数化过滤 `status = 'D'`，返回 `11,217,804`，同时因库内无币种字段而严守不编造货币单位的规则。 |
| **未建模与编号红线**（`BF14` / `BF15`） | 银行交易总额是多少？ / 查 `client id 3356` 的现金提现 | `trans`（105 万行）未建认证指标，直接拒答 `insufficient_evidence`（未执行业务 SQL）；编号 `3356` 经只读实体核实未解析后拒答 `unresolved_entity`（未调用 `execute_plan`），绝不拿 `loan` 张冠李戴或退化为全表抽样。 |
| **多库选错自动纠偏**（`SC03`） | 学生社团一共有多少成员？ | 16 库共存下词法初检错选了代码社区库，Agent 查看目录后主动切回 `bird_student_club` 并查出 `33` 人。 |
| **口径与角色歧义反问**（`F105` / 合同样例） | 按车队统计 F1 比赛总积分前三 / 按城市统计已签合同金额 | 面对车手积分 vs 车队官方积分、买方城市 vs 卖方城市等冲突，挂起会话请用户确认，再基于会话记忆恢复执行，避免金额翻倍或选错口径。 |

下面以 `BF01` 为例展示模型与规划器的实际分工：

```text
用户问题: 按捷克大区统计银行贷款总额是多少？

1. Agent 探索目录: discover_schema -> 命中 bird_financial 系统及认证指标/维度
2. Agent 提交语义请求（不含 SQL/JOIN/列名）:
   metric_id="bird_financial_loan_amount", dimension_ids=["bird_financial_district_region"]
3. Python 对象图编译并校验（自动沿 loan -> account -> district 两跳寻路）:
   SELECT SUM(f.`amount`) AS `metric_0`, d1.`A3` AS `dim_0`
   FROM `loan` AS f
   INNER JOIN `account` AS d0 ON f.`account_id` = d0.`account_id`
   INNER JOIN `district` AS d1 ON d0.`district_id` = d1.`district_id`
   GROUP BY d1.`A3` LIMIT 100
4. 只读执行 + 回答数值落地核验 -> 输出 8 个大区的贷款总额与数据溯源卡片
```

> 详细架构原理、完整接库流程以及对 [阿里 UnifiedModel (UModel)](https://github.com/alibaba/UnifiedModel) 和 [NVIDIA Auto Ontology](https://github.com/NVIDIA/auto-ontology) 的设计借鉴，请阅读 [ARCHITECTURE.md](ARCHITECTURE.md)。

---

## 快速开始（BIRD MySQL 完整接入与复现）

仓库随包提供 16 库联合目录 [warehouse/catalog_coexist.json](warehouse/catalog_coexist.json)、完整 YAML 模型包 [models/](models/) 与 5 个合成 SQLite 样例库；BIRD 的 11 个 MySQL 原始数据与在线聊天模型需按以下步骤准备。

### 1. 安装依赖

推荐使用 **Python 3.12**（当前全量开发与离线测试验证环境；源码已通过 Python 3.10+ 语法检查，但完整测试矩阵目前在 Python 3.12 上完成验证）。在项目根目录（含 [pyproject.toml](pyproject.toml)）执行：

```sh
python3 -m venv .venv
source .venv/bin/activate          # Windows PowerShell: .\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev,mysql]"
```

> 若仅跑本地离线验证与 SQLite 单元测试，安装 `python -m pip install -e ".[dev]"` 即可；MySQL 8 所需的 `PyMySQL[rsa]` 已包含在 `[mysql]` 扩展中。

### 2. 30 秒离线快检（无需 MySQL 与模型密钥）

在配置 MySQL 和模型接口前，可先用随包自带的目录、模型包与合成 SQLite 样例验证核心链路：

```sh
# 校验 16 个系统、101 张表的目录与 YAML 模型包一致性（退出码为 0）
PYTHONPATH=src python -m enterprise_data_agent.cli validate \
  --pack models --catalog warehouse/catalog_coexist.json

# 验证角色歧义停止执行，以及指定买方城市后生成带角色过滤的只读 SQL
PYTHONPATH=src python -m pytest -q tests/test_planner.py -k "ambiguous_city or buyer_city"

# 复现 16 库词法初检选库表现（特意选取两道初检偏离案例 SC03、FX06）
PYTHONPATH=src python -m enterprise_data_agent.eval --mode retrieval --case SC03,FX06
```

> 说明：第三条命令特意选取两道多库共存下的初检偏离案例，离线词法检索预期系统初选命中 `0/2`、Top-5 表召回 `1/2`；在历史在线评测中，两题均由多步 Agent 通过后续目录探索完成选库纠偏并答对（见 [out/evaluation.md](out/evaluation.md)）。

### 3. 获取 BIRD mini-dev 数据集

从官方仓库下载 BIRD mini-dev（MySQL 版本与数据字典）：

- **官方仓库**：<https://github.com/bird-bench/mini_dev>
- 下载发布包（`minidev.zip`）并解压，其中包含 MySQL 导出文件（`MINIDEV_mysql/BIRD_dev.sql`）以及各库字段说明目录（`database_description/*.csv`，供离线建模 `--descriptions` 使用）。

### 4. 导入 MySQL 8 并创建只读账号

`warehouse/catalog_coexist.json` 默认连接 `127.0.0.1:3306`（可通过 `.env` 的 `BIRD_MYSQL_HOST` 覆盖为任意测试机地址），使用只读账号 `bird_ro`（密码从环境变量 `BIRD_MYSQL_PASSWORD` 读取，不写明文），对应以下 11 个 MySQL 库名：

| MySQL 库名 | 对应 BIRD 领域 | 表数量 |
|---|---|---:|
| `bird_financial` | 捷克银行（主线示例库） | 8 |
| `bird_student_club` | 学生社团 | 8 |
| `bird_formula_1` | F1 赛车 | 13 |
| `bird_california_schools` | 加州学校与 SAT | 3 |
| `bird_superhero` | 超级英雄 | 10 |
| `bird_thrombosis_prediction` | 血栓临床检验 | 3 |
| `bird_debit_card_specializing` | 借记卡加油交易 | 5 |
| `bird_codebase_community` | 代码问答社区 | 8 |
| `bird_european_football_2` | 欧洲足球 | 7 |
| `bird_card_games` | 万智牌卡牌 | 6 |
| `bird_toxicology` | 化学毒理分子 | 4 |

> 如果只想先跑通本文档的 `bird_financial` 示例，只需建库并导入 `bird_financial` 即可；如需运行完整 16 库问数或全量评测，请将 11 个库分别导入对应的 `bird_*` 数据库中（官方单文件 `BIRD_dev.sql` 默认导出到单一库 `BIRD2`，可按各域表清单拆分或从官方分库 SQL 导入对应库名）。

以创建只读账号 `bird_ro` 并授权为例（用 MySQL 管理员连接执行）：

```sql
CREATE DATABASE IF NOT EXISTS bird_financial CHARACTER SET utf8mb4;
-- 若需完整 16 库共存，请依次创建其余 10 个 bird_* 数据库并导入对应表数据

CREATE USER IF NOT EXISTS 'bird_ro'@'%' IDENTIFIED BY 'REPLACE_WITH_STRONG_PASSWORD';
GRANT SELECT ON `bird_%`.* TO 'bird_ro'@'%';
FLUSH PRIVILEGES;
```

导入单个库示例：

```sh
mysql -h 127.0.0.1 -u root -p bird_financial < path/to/bird_financial.sql
```

> 本项目的 `MySQLConnector` 每次查询都会强制执行 `SET SESSION TRANSACTION READ ONLY`，并在 MySQL 5.7.8+ 自动设置服务端 `max_execution_time` 防止慢查询失控。仍建议数据库层仅授予 `SELECT` 最小权限。

### 5. 配置 `.env`

复制模板文件到项目根目录：

```sh
cp -n .env.example .env
```

填入任意支持原生 Tool Calling 的 OpenAI 兼容聊天模型与 MySQL 只读连接信息（地址末尾不要带 `/`）：

```dotenv
DATA_AGENT_MODEL_ENABLED=true
OPENAI_BASE_URL=https://your-gateway.example/v1
OPENAI_MODEL=your-model-id
OPENAI_API_KEY=YOUR_API_KEY

# 默认使用词法检索；如需启用可选 Hybrid 向量召回，再设为 true 并填写 Embedding 接口
DATA_AGENT_EMBEDDING_ENABLED=false

# MySQL 只读连接（BIRD_MYSQL_HOST 会覆盖目录中的默认 127.0.0.1）
BIRD_MYSQL_HOST=127.0.0.1
BIRD_MYSQL_PASSWORD=REPLACE_WITH_STRONG_PASSWORD
```

### 6. 运行第一条 BIRD 问数

运行 `bird_financial` 主线查询（`--brief` 输出结论、执行 SQL、参数与溯源卡片 `provenance`）：

```sh
# 1) 两跳对象图 JOIN（loan -> account -> district.A3）
PYTHONPATH=src python -m enterprise_data_agent \
  --catalog warehouse/catalog_coexist.json \
  --umodel-pack models --brief \
  --question "按捷克大区统计银行贷款总额是多少？"

# 2) 枚举值语义映射（违约欠款中 -> status = 'D'）
PYTHONPATH=src python -m enterprise_data_agent \
  --catalog warehouse/catalog_coexist.json \
  --umodel-pack models --brief \
  --question "违约欠款中的贷款总额是多少？"

# 3) 未建模表红线验证（trans 未建认证指标，应拒答且零查库）
PYTHONPATH=src python -m enterprise_data_agent \
  --catalog warehouse/catalog_coexist.json \
  --umodel-pack models --brief \
  --question "银行交易总额是多少？"
```

启动多轮交互模式（支持澄清追问、下钻与会话记忆；输入 `reset` 重置，`exit` 退出）：

```sh
PYTHONPATH=src python -m enterprise_data_agent \
  --catalog warehouse/catalog_coexist.json \
  --umodel-pack models --interactive --brief
```

> 如何接入你自己的 MySQL 或 SQLite 数据库（`cli catalog → cli profile → 人工审核 → cli promote → cli validate`），详见 [ARCHITECTURE.md](ARCHITECTURE.md#3-接入新数据库以-bird_financial-为例)。

---

## 目录结构

```text
.
├── README.md                  # 项目简介、快速开始、目录说明与评测入口
├── ARCHITECTURE.md            # 系统架构、问数链路、新库接入指南与设计边界
├── pyproject.toml / Makefile  # 依赖声明、安装入口与常用校验命令
├── SHA256SUMS                 # 交付包全量文件的 SHA-256 完整性校验清单
├── config/                    # 运行时统一配置与工具提示词（default.json）
├── src/enterprise_data_agent/ # 核心源码（agent / plan / retrieve / catalog / onboard / eval）
├── models/                    # 16 套业务系统的 YAML 模型包（指标、维度、实体集、认证关系与约束）
├── warehouse/                 # 16 库联合目录（catalog_coexist.json）与 5 个合成 SQLite 样例库
├── benchmarks/                # 评测题库（输入：105 题主集、16 题留出集、5 题口径专项）
├── out/                       # 评测摘要与逐题评测记录（输出：evaluation.md 与实跑 JSON）
├── tests/                     # 单元、集成、架构分层与安全红线自动化测试（400+ 条）
└── testdata/                  # 离线测试夹具（4 套合成 SQLite、问题集与大目录生成器）
```

---

## 自动化测试与评测复核

### 常用验证命令

```sh
# 1. 运行自动化测试（Python 3.12 离线环境验证通过 407 passed, 2 skipped；配齐 BIRD_MYSQL_* 后全量执行）
PYTHONPATH=src python -m pytest -o addopts= -q -rs tests

# 2. 离线检索基线（零模型 API 调用，仅测 16 库 101 表初检选库与 Top-5 表召回）
PYTHONPATH=src python -m enterprise_data_agent.eval --mode retrieval --out out/retrieval.json

# 3. 复核单题/抽样题的初检选库表现（例如 SC03、FX06）
PYTHONPATH=src python -m enterprise_data_agent.eval --mode retrieval --case SC03,FX06 --out out/retrieval_sample.json

# 4. 真模型端到端复测（会调用付费聊天接口；可用 --case 仅跑指定题号，--snapshot-id 标注数据版本）
PYTHONPATH=src python -m enterprise_data_agent.eval \
  --mode live \
  --cases benchmarks/golden_eval.json \
  --case BF01,BF04,BF14,BF15 \
  --snapshot-id bird-minidev-mysql-10843 \
  --out out/live_sample.json
```

### 评测构成与已知限制

- **105 题四本账历史回归基线**（[benchmarks/golden_eval.json](benchmarks/golden_eval.json)）：按**发现（Discovery）/ 决策（Decision）/ 结果（Outcome）/ 红线（Redline）**四本账独立计分，覆盖 BIRD 11 个 MySQL 库、5 个合成业务 SQLite 库与安全红线题。在现有评分规则（`evidence-v1`）下，单轮全量真模型历史实测通过 **103 / 105（98.10%）**，其中 23 轮红线检查 **0 违规**、运行错误 **0**（纯词法检索，模型 `BSc/deepseek-flash`，数据标签 `bird-minidev-mysql-10843`；该轮评测后仅合入了少量边界安全/校验增强与文档整理，详见 [out/evaluation.md](out/evaluation.md)）。**该成绩为现有评分规则下的工程回归通过率，不代表 BIRD 官方排行榜成绩**；其中部分宽表题在问句中保留了括号字段名，且 8 道 BIRD 英文原题（`BF10–13`、`SC09–12`）当前仅做检索评估。
- **16 题无列名留出回归集**（[benchmarks/p0_holdout_v1.json](benchmarks/p0_holdout_v1.json)）与 **5 题口径专项**（[benchmarks/p0_metric_choices.json](benchmarks/p0_metric_choices.json)）：前者全部为不带物理表名/列名的自然口语与繁简/英文单表问句（含 2 题精确行级 `expected_rows` 校验、9 题数值校验与 5 题红线拦截），历史实测 **16 / 16**；后者专项验证互斥业务口径的含糊澄清、明确直达与多轮恢复，已纳入 MySQL 集成测试 [tests/test_p0_evidence.py](tests/test_p0_evidence.py)（配置 `BIRD_MYSQL_HOST` 后执行；历史在线专项复测 **5 / 5**，本包 `out/` 随附主集与留出集的逐题实跑 JSON）。
- **2 道未通过题**（诚实留档，不做绕过）：
  1. `F105`（口径歧义）：基准旧标注期待直接给出 F1 车队积分排名，系统按互斥口径规则强制先澄清“车手比赛积分”还是“车队官方积分”，未直接查库。
  2. `EF02`（回答落地拦截）：SQL 执行与数值结果均正确，但模型生成的文字回答未通过数值落地核验，系统主动拒答 `ungrounded_answer` 而不输出无依据文本。
- **随包文件说明**：仓库自带 5 个合成 SQLite 样例库、16 库 101 表目录与模型包、[Makefile](Makefile) 快捷入口及三份评测集；BIRD 11 个 MySQL 原始库与模型接口需按上文自行准备。
- 详细汇总、5 条代表性 SQL 抽查与逐题评测记录（含每题 SQL、工具调用序列、回答与 `manifest` 指纹）见 [评测摘要](out/evaluation.md)、[105 题逐题评测记录](out/golden_eval_live.json) 与 [16 题留出集评测记录](out/holdout_eval_live.json)。交付包根目录附带 `SHA256SUMS` 供核对文件完整性。

---

## 常见问题

| 现象 | 排查方式 |
|---|---|
| 问数返回 `model_required` | 检查 `.env` 中 `DATA_AGENT_MODEL_ENABLED=true` 以及 `OPENAI_BASE_URL`、`OPENAI_MODEL`、`OPENAI_API_KEY` 是否填写完整。 |
| 报 `ModuleNotFoundError` | 确认已激活 `.venv` 并在项目根目录执行，或显式加 `PYTHONPATH=src`。 |
| 离线校验通过，执行时报 MySQL 错误 | 确认 MySQL 8 已启动、11 个 `bird_*` 库已导入、`bird_ro` 具有 `SELECT` 权限，且 `.env` 中 `BIRD_MYSQL_PASSWORD` 正确。 |
| 请求模型时报 TLS 证书校验失败 | 在 `.env` 中设置 `SSL_CERT_FILE` 指向本机可信 CA 证书路径，保留 TLS 校验，不要关闭证书验证。 |
| 宽表并发查询超时 | MySQL 连接默认客户端超时 30 秒、服务端会话预算 29 秒；单容器本地评测建议串行或低并发执行。 |
