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

模型包 [bird_financial_loan_status.yaml](models/bird_financial/dimension/bird_financial_loan_status.yaml) 在 `value_labels` 中维护了代码与中英业务含义的对应关系（如 `D: ["违约欠款中", "Running contract, client in debt"]`）。规划器统一渲染参数化占位符 `WHERE f.\`status\` = ?`（参数 `['D']`，执行前由 `MySQLConnector._qmark_to_pyformat` 转为 PyMySQL 所需的 `%s`），返回 `11,217,804`。若模型提交了不在枚举值域中的过滤值，系统会反查同表兄弟维度给出改维提示，或发起值域澄清。

### 2.4 关键安全与正确性护栏

所有护栏都在确定性 Python 层强制执行，不依赖 Prompt 祈祷：

- **禁止自由 SQL 与写操作**：工具注册表硬禁 `run_sql`；入口语法快闸直接拦截明文 DDL/DML；`MySQLConnector` 强制 `SET SESSION TRANSACTION READ ONLY` 与服务端 `max_execution_time` 会话预算，`SqliteConnector` 强制 `mode=ro` 与 `PRAGMA query_only=ON`。
- **未建模表与未解析编号拦截（`BF14` / `BF15`）**：
  - `bird_financial.trans`（105 万行交易明细）未建认证指标，问“银行交易总额是多少？”时零证据闸和影子表检测会直接拒答 `insufficient_evidence`（未执行业务查询 SQL），防止模型偷换 `loan.amount`。
  - 问 `client id 3356` 的现金提现记录时，先通过只读 `locate_value` 核实实体编号；未解析编号禁止退化为无过滤抽样或全枚举恒真过滤（如 `gender IN ('M','F')`），直接拒答 `unresolved_entity`（未调用 `execute_plan`，业务 SQL 为空）。
  - 用户原话中的角色冲突、汇率要求、扇出短语和已声明编号作为**单调安全下界**，不会被模型后续改写 `submit_semantic_query(question=...)` 擦除。
- **歧义澄清与 1:N 防扇出**：
  - 互斥口径（如 F1 [points_basis.yaml](models/bird_formula_1/constraint/points_basis.yaml) 中的车手积分 vs 车队官方积分）或同概念多角色（如合同买方城市 vs 卖方城市）未明确时，挂起会话返回选项，用户确认后从 `SessionState` 恢复原请求执行。
  - 1:N 关系（如订单到商品明细、合同到参与方）必须具备认证 `role_filter` 或 `current_filter` 才能通过静态校验；执行聚合前，`QueryExecutor` 还会通过 `uniqueness_sql` 对事实表主键执行运行时唯一性预检，一旦底层数据在过滤后仍存在重复键（例如同一合同出现两条重复 `BUYER` 记录），直接报 `fanout_risk` 并拒答，杜绝金额静默翻倍。
  - 独立校验器 `QueryPlanValidator` 会从目录重新核验指标/维度认证状态、指标声明的固定业务过滤条件（如 `status='SIGNED'`）、关系边状态与基数，不信任上游传入计划的自声明字段。
  - 多币种金额事实表默认按币种分组，禁止跨币种相加；无币种字段的库禁止编造货币单位。
- **派生计算与回答数值落地核验**：
  - 跨期同比/差值/占比由模型拆成单期认证查询后交 `compare_results` 确定性计算，不让模型手算。
  - `final_answer` 输出前由 `check_answer_grounding` 逐行核对分组标签、数值、正负号、数量/百分比单位（`% / 万 / 亿`）与时间窗，拦截幻觉数字并最多有界重试 1 次；仍不通过则拒答 `ungrounded_answer`（例如评测中的 `EF02`）。不编造货币单位由币种策略元信息与工具提示共同约束。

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
  --dest models
```

（`promote` 会按 YAML 内的 `metadata.domain` 和对象类型自动归位到 `models/<domain>/<kind>/`。）随后将系统定义合并到运行目录（如 `warehouse/catalog_coexist.json`）中。

### 模型包的构建与审核方式

仓内 `models/` 共包含 **615 份 YAML**（77 份 `entity_set`、223 份 `metric_set`、178 份 `dimension`、113 份 `entity_set_link`、17 份 `ambiguity_case`、7 份 `identifier_pattern`），按以下四层协作方式构建与维护，避免纯手工编写词表：

| 阶段 | 主要工作 |
|---|---|
| **自动化生成** | `cli catalog` / `cli profile` 完成只读表结构扫描、列基数与空值探针、候选实体与外键关系起草，自动拦截外键/`*_id` 求和指标与敏感 PII 列 |
| **LLM 辅助建模** | 结合外部数据字典 CSV（`--descriptions`）与 `--enrich`，批量起草中英双语表/列描述、业务别名、候选指标及枚举 `value_labels` |
| **人工语义精修** | 对核心业务域（5 套合成库及 `bird_financial` 等重点 BIRD 域）补充业务口径过滤、角色过滤、互斥口径约束与重点枚举含义，并对批产域进行抽审转正 |
| **静态校验与回归** | 通过 `cli validate` 校验全部表/列引用与关系约束，并运行检索与问答回归确保多库共存零退化 |

> **候选关系与审核状态说明**：615 份 YAML 由三部分构成：**533 份**显式标记 `status: known` 的正式定义、**41 份**省略 `status` 字段的早期核心/共享手工定义（加载时默认按已认证生效，涵盖 `contracts`/`crm`/`finance`/`sales`/`shared`），以及 **41 份**刻意保留的 `status: candidate`（含 1 份 `candidate_requires_validity_filter`）风险关系边（`533 + 41 + 41 = 615`）。保留这些未转正关系边的目的是在规划阶段精准区分 `fanout_risk` 与 `dimension_not_reachable` 并辅助检索提示，它们**永不参与聚合 JOIN**。部分批量接入的 BIRD 域在元数据中保留了历史批审/自动核验标记（如 `human_review_batch*`、`phase5_auto_verify`），其审核深度弱于重点精修域，后续生产接入应统一纳入数据负责人人工审批并显式补齐白名单状态。

### 第 5 步：静态校验与回归验证（`cli validate` + `eval`）

```sh
PYTHONPATH=src python -m enterprise_data_agent.cli validate \
  --pack models \
  --catalog warehouse/catalog_coexist.json

PYTHONPATH=src python -m enterprise_data_agent.eval --mode retrieval --out out/retrieval_after_onboard.json
```

校验确认全部表/列存在、无非法平行边或粒度冲突，并在新旧系统上跑检索与问答回归，确保零退化。如果要接入**新的数据库引擎**（如 PostgreSQL），只需在 `connector.py` 新增只读 Connector、在目录加载/引擎白名单与 `config/default.json` 补充方言模板及 `onboard/` 接入适配，在线 Agent 推理与规划器主链路无需重写。

---

## 4. 设计参考与复用/自研决策

本项目重点参考了以下两个开源项目的架构思想，并结合“关系型 BI 多库问数 + 严禁模型写 SQL”的约束选择纯 Python 原生实现，不依赖其托管服务或运行时：

| 参考项目 | 借鉴的核心设计 | 未直接复用源码的原因 | 本项目对应实现与边界 |
|---|---|---|---|
| **[阿里 UnifiedModel (UModel)](https://github.com/alibaba/UnifiedModel)** | 借鉴其将物理存储与业务语义解耦的核心思想：用版本化 YAML 分离建模 `entity_set` / `metric_set` / `dimension` / `entity_set_link`，由对象图而非 LLM 生成可执行查询计划 | 上游开源提供 Go 本地服务、CLI、MCP、OpenAPI 与 Python SDK，偏向云观测与 SPL 生态；本项目面向关系型数据库 BI 聚合场景，选择在纯 Python 中自研轻量对象图规划器，以便直接集成业务口径、1:N 防扇出唯一性预检、多币种策略与独立查询校验 | 自研纯 Python 加载校验、对象图 BFS 寻路、查询规划与只读方言渲染：[umodel.py](src/enterprise_data_agent/catalog/umodel.py)、[plan_gen.py](src/enterprise_data_agent/plan/plan_gen.py)、[queryplan.py](src/enterprise_data_agent/plan/queryplan.py)、[sql_renderer.py](src/enterprise_data_agent/plan/sql_renderer.py)；当前未直接集成上游运行时，也未完成协议双向兼容验证 |
| **[NVIDIA Auto Ontology](https://github.com/NVIDIA/auto-ontology)** | 借鉴其离线自动本体起草思路：先通过只读统计探针与 LLM 语义分类自动生成 `status: candidate` 候选本体，再经人工审核升格为 `known`，显著降低多库手工词表维护成本 | 上游在线路径提供带目录与表列检查的 `run_sql` / `ask_question` 能力，但本项目要求在线阶段彻底禁止模型生成 SQL；同时为保持轻量零重框架依赖，选择纯 Python 原生实现离线接入流程 | 自研轻量离线接入流水线：[ingest.py](src/enterprise_data_agent/onboard/ingest.py)、[semantic_compiler.py](src/enterprise_data_agent/onboard/semantic_compiler.py)、[profile.py](src/enterprise_data_agent/onboard/profile.py)、[promote.py](src/enterprise_data_agent/onboard/promote.py)；彻底隔离离线起草与在线查询，11 个 BIRD MySQL 库均通过该流水线完成目录与候选模型接入 |

---

## 5. 代码结构与生产化边界

源码位于 [src/enterprise_data_agent/](src/enterprise_data_agent/)，核心模块保持单向分层依赖（零循环依赖，由 [tests/test_architecture_layering.py](tests/test_architecture_layering.py) 守护）：

```text
在线链路: agent/ ──▶ plan/ ──▶ retrieve/ ──▶ catalog/ ──▶ connector.py / config.py
离线链路: cli.py ──▶ onboard/ ──▶ catalog/ ──▶ connector.py / config.py
         (注: .env 加载已下沉至 config.py，cli validate 全程不导入 agent/；仅 --enrich 分支按需延迟导入 agent.model 调用模型)
```

| 模块 | 职责 |
|---|---|
| `config.py` / `config/default.json` | 统一配置加载与校验（检索权重、方言模板、安全上限与在线 Agent 主提示词集中在 `config/default.json`；各工具 JSON Schema 与离线分类提示词随对应模块维护） |
| `connector.py` | 统一只读 `ReadOnlyConnector` 契约、`SqliteConnector`、`MySQLConnector` 与标识符安全转义 |
| `catalog/` | 运行时目录加载、路径边界校验、UModel YAML 加载与静态合法性检查 |
| `onboard/` | 离线新库接入流水线（扫库、字典合并、统计探针、候选起草与人工升格） |
| `retrieve/` | 三级词法 + 可选 Hybrid 检索、精确编号链接、角色/口径歧义检测与明文 SQL 写操作快闸 |
| `plan/` | `SemanticRequest` 契约、会话状态、对象图 BFS、聚合/点查/主从编译、独立校验、SQL 渲染与只读执行 |
| `agent/` | 工具注册表（9 个对模型暴露的只读/语义工具，另含 1 个内部澄清记录器 `ask_user`，硬禁 `run_sql`）、OpenAI 兼容 `HttpModel`、受控派生分析、数值落地校验与主循环 |
| `eval/` | 四本账评测器（Discovery / Decision / Outcome / Redline 独立计分与可复核 manifest） |

### 当前边界与演进项

当前版本定位为本地命令行与多库验证原型（已在 Python 3.12 环境完成 400+ 条自动化测试与 16 库实测，多轮会话状态保存在进程内存），以下已知技术边界明确列为后续演进项：
- **受控语义覆盖边界**：目录已接入 16 库 101 张表，其中已建模直接聚合指标涉及 78 张表（其余表作为关联维表或有意留白）；8 道 BIRD 英文原题（`BF10–13`、`SC09–12`）涉及尚未建模的复合计算或多条件自由过滤，当前采用 `retrieval_only` 评估而非放开自由 SQL，后续通过补充认证指标与计划生成器算子扩展。
- **跨库值歧义作用域**：`AmbiguityDetector` 当前在全局范围匹配 `ambiguity_case`，部分批产短字符/通用词值约束（如单字母或符号）在跨库场景下存在误触发风险，后续应将值歧义限定在当前候选/目标系统作用域内并收紧离线起草过滤。
- **评测回答完整性检查与多列平行外键**：主评测集（`evidence-v1`）侧重于核对关键结果值是否出现在执行结果与回答中，对多分组回答的完整性覆盖校验有待收紧（分组题需补齐完整 `expected_rows` 并重跑基线）；对同一对表间的多列平行外键（如 `home_team` / `away_team`）当前采用 Fail-Closed 拦截，后续需支持维度绑定 `via_relationship_id` 与按 join 索引分配表别名。
- **连接池、协议与企业化控制**：`MySQLConnector` 按查询建连、`HttpModel` 采用单轮轨迹压缩、Hybrid 向量召回尚未开展大规模对照实验；只读数据库账号不等同于用户级数据授权，上线服务化还需补充连接池、标准多轮 `tool` role 交互、身份传递、行/列级权限（RLS / CLS）、生产审计、预算取消、`cli promote` 差异预览与表结构漂移自动重扫。
