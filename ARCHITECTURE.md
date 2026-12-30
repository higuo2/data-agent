# Data Agent 架构与接库指南

本文档面向开发者，说明系统的核心分工、问数执行链路、新库接入流程以及代码边界。安装与运行步骤见 [README.md](README.md)。

---

## 1. 核心架构与设计选择

项目将**离线建模接入**和**在线自然语言问数**拆成两条解耦链路，中间只通过**数据目录（`warehouse/catalog_coexist.json`）**和**业务模型包（`models/` YAML）**衔接：

```text
离线接入链路（数据负责人 + CLI）
  只读数据源 ─▶ cli catalog（扫表结构/导入字典）
             ─▶ cli profile（统计探针 + 语义起草 candidate）
             ─▶ 人工审核 + cli promote（确认口径与安全边升格 known）
             ─▶ cli validate（静态校验发布）
                                  │
                                  ▼
                数据目录（物理位置） + UModel YAML 模型包（业务定义）
                                  │
                                  ▼
在线问数链路（纯 Python Agent 循环，硬禁 run_sql）
  用户提问 ─▶ 路由与多库检索（search_systems / discover_schema / locate_value）
           ─▶ 提交结构化语义请求（submit_semantic_query: SemanticRequest）
           ─▶ 确定性规划与安全校验（ObjectGraph 寻路 + QueryPlanValidator）
           ─▶ 只读参数化执行（SqlRenderer + ReadOnlyConnector）
           ─▶ 派生计算与数值落地核验（compare_results / check_answer_grounding）
           ─▶ 返回结论与溯源卡片（final_answer + provenance）
```

### 为什么不让大模型直接写 SQL

直接 Text-to-SQL 在多库、宽表、复杂口径场景下有三类典型隐患：模型猜错物理表或神秘列名、在 1:N 关联上把金额算重、以及面对未建模指标或口径歧义时胡乱兜底。

本项目的分工是：
- **大模型负责**：理解自然语言、多库探索与口语改写、选择认证的指标/维度 ID、拆解多步分析以及组织最终回答。
- **确定性 Python 负责**：沿认证对象图生成 JOIN、注入指标固定过滤条件、检查基数/扇出/币种/角色歧义、渲染方言 SQL 并绑定参数、在输出前核对回答里的数字是否真的来自查询结果。

代价是遇到尚未建模的指标或复杂算子时，需要先补充 YAML 模型包或扩展计划生成器算子，而不能靠模型临场写 SQL 绕过。

---

## 2. 在线问数全链路：以 `bird_financial` 为例

以下按真实执行链路，结合 `bird_financial`（捷克银行，8 表 107 万行）拆解一次问数如何完成。

### 2.1 多库发现与选库纠偏

面对 16 套系统、101 张表，用户不会说出系统名或表名。系统把目录和业务模型包索引进词法检索器（可选 Hybrid 向量召回，默认关闭），并向 Agent 暴露 `search_systems` 和 `discover_schema` 工具。

- 当初检选对时（如 `BF01` “按捷克大区统计银行贷款总额是多少？”），`discover_schema` 直接返回 `bird_financial` 下的认证指标、可达维度（`allowed_dimensions`）、枚举值标签（`value_labels`）和受阻关系（`blocked_relations`）。
- 当初检被跨库同名概念干扰时（如 `SC03` “学生社团一共有多少成员？”，词法初选排第一的是代码社区 `bird_codebase_community`），Agent 通过查看候选表和系统说明，在工具循环内主动切到 `bird_student_club` 纠正选库并答出 `33` 人。

### 2.2 语义请求与对象图自动寻路（`BF01` 两跳 JOIN）

`BF01` 的难点在于：`loan` 表里没有大区字段，大区存放在 `district` 表的 `A3` 列，且 `loan` 必须经由 `account` 跳两张表才能连到 `district`。

模型在 `submit_semantic_query` 中只提交语义名称，不传表名、列名或 JOIN：

```json
{
  "question": "按捷克大区统计银行贷款总额是多少？",
  "metric_id": "bird_financial_loan_amount",
  "dimension_ids": ["bird_financial_district_region"]
}
```

Python 规划器依据模型包中的 4 份认证 YAML 完成编译：

1. **指标定义** [bird_financial_loan_amount.yaml](models/bird_financial/metric/bird_financial_loan_amount.yaml)：锁定事实表 `bird_financial.loan`、度量列 `amount` 与聚合方式 `sum`。
2. **维度定义** [bird_financial_district_region.yaml](models/bird_financial/dimension/bird_financial_district_region.yaml)：将“捷克大区”映射到物理列 `bird_financial.district.A3`。
3. **两跳认证边** [bird_financial_loan_to_account.yaml](models/bird_financial/link/bird_financial_loan_to_account.yaml) 与 [bird_financial_account_to_district.yaml](models/bird_financial/link/bird_financial_account_to_district.yaml)：均为 `status: known` 且 `cardinality: many_to_one`。

`ObjectGraph` 从事实表 `bird_financial.loan` 出发，在 `max_join_hops` 限制内仅沿已认证且无扇出风险的边做 BFS，自动产出两跳连接路径；再由 `QueryPlanValidator` 独立复核字段白名单、基数和只读约束，最终由 `SqlRenderer` 按 MySQL 方言渲染并执行：

```sql
SELECT SUM(f.`amount`) AS `metric_0`, d1.`A3` AS `dim_0`
FROM `loan` AS f
INNER JOIN `account` AS d0 ON f.`account_id` = d0.`account_id`
INNER JOIN `district` AS d1 ON d0.`district_id` = d1.`district_id`
GROUP BY d1.`A3`
LIMIT 100
```

### 2.3 业务枚举映射与参数绑定（`BF04`）

当用户问“违约欠款中的贷款总额是多少？”时，底层列 `loan.status` 存的是单字母代码 `A / B / C / D`。

模型包 [bird_financial_loan_status.yaml](models/bird_financial/dimension/bird_financial_loan_status.yaml) 在 `value_labels` 中维护了代码与中英业务含义的对应关系（如 `D: ["违约欠款中", "Running contract, client in debt"]`）。规划器将过滤条件归一为绑定参数 `WHERE f.\`status\` = ?`（参数 `['D']`），返回 `11,217,804`。若模型提交了不在枚举值域中的过滤值，系统会反查同表兄弟维度给出改维提示，或发起值域澄清。

### 2.4 关键安全与正确性护栏

所有护栏都在确定性 Python 层强制执行，不依赖 Prompt 祈祷：

- **禁止自由 SQL 与写操作**：工具注册表硬禁 `run_sql`；入口语法快闸直接拦截明文 DDL/DML；`MySQLConnector` 强制 `SET SESSION TRANSACTION READ ONLY` 与服务端 `max_execution_time` 会话预算，`SqliteConnector` 强制 `mode=ro` 与 `PRAGMA query_only=ON`。
- **未建模表与未解析编号零越界拦截（`BF14` / `BF15`）**：
  - `bird_financial.trans`（105 万行交易明细）未建认证指标，问“银行交易总额是多少？”时零证据闸和影子表检测会直接拒答 `insufficient_evidence`，防止模型偷换 `loan.amount`。
  - 问 `client id 3356` 的现金提现记录时，未解析编号禁止退化为无过滤抽样或全枚举恒真过滤（如 `gender IN ('M','F')`），直接拒答 `unresolved_entity`，全程零查库。
  - 用户原话中的角色冲突、汇率要求、扇出短语和已声明编号作为**单调安全下界**，不会被模型后续改写 `submit_semantic_query(question=...)` 擦除。
- **歧义澄清与 1:N 防扇出**：
  - 互斥口径（如 F1 [points_basis.yaml](models/bird_formula_1/constraint/points_basis.yaml) 中的车手积分 vs 车队官方积分）或同概念多角色（如合同买方城市 vs 卖方城市）未明确时，挂起会话返回选项，用户确认后从 `SessionState` 恢复原请求执行。
  - 1:N 关系（如订单到商品明细、合同到参与方）必须具备认证 `role_filter` 或 `current_filter` 且满足唯一性，否则直接报 `fanout_risk` 并终止，绝不自动放宽重试。
  - 多币种金额事实表默认按币种分组，禁止跨币种相加；无币种字段的库禁止编造货币单位。
- **派生计算与回答数值落地核验**：
  - 跨期同比/差值/占比由模型拆成单期认证查询后交 `compare_results` 确定性计算，不让模型手算。
  - `final_answer` 输出前由 `check_answer_grounding` 逐行核对分组标签、数值、正负号、单位与时间窗，拦截幻觉数字并最多有界重试 1 次；仍不通过则拒答 `ungrounded_answer`（例如评测中的 `EF02`）。

---

## 3. 接入新数据库：以 `bird_financial` 为例

新增一个同引擎（MySQL 或 SQLite）数据库无需修改 Agent 推理代码，按 5 步离线命令行流程完成接入：

### 第 1 步：只读扫库生成目录（`cli catalog`）

从 MySQL 元数据提取表、列、主键与外键，并合并外部数据字典 CSV（如 BIRD 官方 `database_description/`，把 `A3`、`status` 等代码列的业务含义写入目录）：

```sh
PYTHONPATH=src python -m enterprise_data_agent.cli catalog \
  --config config/default.json \
  --mysql "bird_financial=bird_ro@127.0.0.1:3306/bird_financial?password_env=BIRD_MYSQL_PASSWORD" \
  --description "bird_financial=捷克银行贷款、账户、客户与银行卡业务库" \
  --descriptions "bird_financial=path/to/database_description/bird_financial" \
  --out out/bird_financial_catalog.json
```

如原表缺少表注释，可加 `--enrich` 调用配置的模型批量起草中英双语表描述与粒度说明（会产生模型调用费用）。

### 第 2 步：统计探针与起草候选模型包（`cli profile`）

只读抽样统计列基数、空值率与分布特征，自动起草 `status: candidate` 的实体集、指标、维度与关系边；同时自动识别敏感 PII 列、排除外键/`*_id` 类垃圾求和指标，并标记平行多角色外键冲突：

```sh
PYTHONPATH=src python -m enterprise_data_agent.cli profile \
  --catalog out/bird_financial_catalog.json \
  --config config/default.json \
  --out out/candidates/bird_financial
```

如希望借助 LLM 辅助生成双语别名与 `value_labels` 枚举标签，可追加 `--enrich`；增量接入已有系统时可加 `--existing-pack models` 跳过已认证表。

> **安全边界**：所有 `status: candidate` 的对象仅用于提升检索召回，在人工审核升格为 `known` 之前，**绝不会参与聚合查询或 JOIN**。

### 第 3 步：业务与数据负责人人工审核

打开 `out/candidates/bird_financial/` 检查并确认四类业务决策：
- **指标口径**：明确金额/计数聚合列、固定业务过滤条件（如仅统计已签合同）以及是否涉及多币种或互斥口径。
- **维度与枚举**：核对常用分组列别名与 `value_labels`（如 `loan.status` 的 `A/B/C/D` 含义）。
- **关系基数**：确认哪些外键是安全的 `many_to_one` / `one_to_one`，哪些 1:N 边需要 `role_filter` 或应保持拦截。
- **保留未建模边界**：不需要对外开放聚合的表（例如 `bird_financial.trans`）可不建立认证指标，系统会自动拒绝越权查询。

### 第 4 步：安全升格发布（`cli promote`）

填写审核人将确认后的候选定义升格为 `status: known` 并合入 `models/`（`--safe-only` 会自动跳过无角色过滤的 1:N 风险边）：

```sh
PYTHONPATH=src python -m enterprise_data_agent.cli promote \
  --path out/candidates/bird_financial \
  --reviewer "data-owner" \
  --accept-suggested --safe-only \
  --dest models/bird_financial
```

将系统定义合并到运行目录（如 `warehouse/catalog_coexist.json`）中。

### 第 5 步：静态校验与回归验证（`cli validate` + `eval`）

```sh
PYTHONPATH=src python -m enterprise_data_agent.cli validate \
  --pack models \
  --catalog warehouse/catalog_coexist.json

PYTHONPATH=src python -m enterprise_data_agent.eval --mode retrieval --out out/retrieval_after_onboard.json
```

校验确认全部表/列存在、无非法平行边或粒度冲突，并在新旧系统上跑检索与问答回归，确保零退化。如果要接入**新的数据库引擎**（如 PostgreSQL），只需在 `connector.py` 新增只读 Connector 并在 `config/default.json` 补充时间分桶方言模板，Agent 与规划器代码保持不变。

---

## 4. 设计参考与实现边界

本项目在设计上重点借鉴了以下两个开源项目，均采用纯 Python 原生实现，不依赖其托管服务或运行时：

### 阿里 UnifiedModel (UModel)

- **项目地址**：<https://github.com/alibaba/UnifiedModel>
- **借鉴点**：用版本化 YAML（`entity_set` / `metric_set` / `dimension` / `entity_set_link`）统一描述各业务系统的数据结构、存储位置和对象关系，由对象图而非大模型生成可执行查询计划。
- **本项目对应实现**：
  - [catalog/umodel.py](src/enterprise_data_agent/catalog/umodel.py)：YAML 模型包加载、合并与静态校验。
  - [plan/plan_gen.py](src/enterprise_data_agent/plan/plan_gen.py)：`ObjectGraph` 沿 `status: known` 安全边做有界 BFS 生成 JOIN。
  - [plan/queryplan.py](src/enterprise_data_agent/plan/queryplan.py) 与 [plan/sql_renderer.py](src/enterprise_data_agent/plan/sql_renderer.py)：独立计划校验与 SQLite/MySQL 双引擎只读 SQL 渲染。
- **实现边界**：未部署上游 Go 运行时，也未验证与上游服务的协议双向兼容；扩展了本项目所需的角色过滤、多币种策略、互斥口径约束与只读校验规则。

### NVIDIA Auto Ontology

- **项目地址**：<https://github.com/NVIDIA/auto-ontology>
- **借鉴点**：通过离线扫库统计探针 + 语义分类自动起草候选本体与同义词，降低手工维护词表成本，再由人工审核转正，把“候选发现”与“正式查询”严格隔离。
- **本项目对应实现**：
  - [onboard/ingest.py](src/enterprise_data_agent/onboard/ingest.py) 与 [onboard/semantic_compiler.py](src/enterprise_data_agent/onboard/semantic_compiler.py)：只读扫表、外部 CSV 数据字典合并、SQL 客观统计探针（含 PII 样本扣留）与按表语义分类。
  - [onboard/profile.py](src/enterprise_data_agent/onboard/profile.py) 与 [onboard/promote.py](src/enterprise_data_agent/onboard/promote.py)：起草 `status: candidate` 候选 YAML、检测平行外键冲突与人工安全升格。
- **实现边界**：明确**不采用**其 `run_sql` / `ask_question` 自由 SQL 问答路径；历史查询日志挖掘与表结构漂移自动重扫尚未实现。

---

## 5. 代码结构与生产化边界

源码位于 [src/enterprise_data_agent/](src/enterprise_data_agent/)，执行严格的单向分层依赖（零循环依赖，由自动化测试守护）：

```text
在线链路: agent/ ──▶ plan/ ──▶ retrieve/ ──▶ catalog/ ──▶ connector.py / config.py
离线链路: cli.py ──▶ onboard/ ──▶ catalog/ ──▶ connector.py / config.py
```

| 模块 | 职责 |
|---|---|
| `config.py` / `config/default.json` | 统一配置加载与校验（权重、方言模板、安全上限、工具提示词），禁止在代码中散落业务常量 |
| `connector.py` | 统一只读 `ReadOnlyConnector` 契约、`SqliteConnector`、`MySQLConnector` 与标识符安全转义 |
| `catalog/` | 运行时目录加载、路径边界校验、UModel YAML 加载与静态合法性检查 |
| `onboard/` | 离线新库接入流水线（扫库、字典合并、统计探针、候选起草与人工升格） |
| `retrieve/` | 三级词法 + 可选 Hybrid 检索、精确编号链接、角色/口径歧义检测与明文 SQL 写操作快闸 |
| `plan/` | `SemanticRequest` 契约、会话状态、对象图 BFS、聚合/点查/主从编译、独立校验、SQL 渲染与只读执行 |
| `agent/` | 工具注册表（9 个只读/语义工具，硬禁 `run_sql`）、OpenAI 兼容 `HttpModel`、受控派生分析、数值落地校验与主循环 |
| `eval/` | 四本账评测器（Discovery / Decision / Outcome / Redline 独立计分与可复核 manifest） |

### 当前边界

当前版本面向本地命令行与多库验证场景。若部署为企业在线服务，还需补充以下工程能力：
- HTTP API 服务化与多用户会话隔离；
- 身份传递与按用户维度的行/列级访问控制（RLS / CLS）；
- 生产级审计日志、全局查询预算与中断取消；
- 密钥托管服务集成与自动表结构漂移检测；
- 可选 Embedding 向量召回服务（默认关闭，当前基线完全运行在纯词法检索下）。
