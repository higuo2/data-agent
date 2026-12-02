# 项目进度

状态以本文件为准。开发约束见 `AGENTS.md`，怎么运行见 `README.md`。
不要另开设计/交接文档。新 session 先读本文件再动手。

## 大目标

做出**通用企业级智能问数 Data Agent**。用户用自然语言问业务数据，不必知道哪个系统、哪个库、哪张表。面对几十个系统、成百上千张表，不能只命中固定问句格式。

主管对产品的拆法：

1. **UModel**（[alibaba/UnifiedModel](https://github.com/alibaba/UnifiedModel)）建模各业务系统的数据结构与存储位置，统一成对象图，**并据此生成可执行的查询计划**。闭源/Go 缺口用 Python 补，不要求问句进官方 MCP。
2. **Data Agent** 拿着这份计划去连真实系统取数。它是多步任务：拆解目标、识别数据、调用查询工具、检查结果、生成分析；进一步可以自动探索。先不用 LangGraph，用纯 Python 写 harness。
3. **模型不对物理表写 SQL**。语义请求只含认证对象/指标/维/过滤等名字。JOIN、口径过滤、方言 SQL 由计划生成器和 Connector 产生。一套 Agent 推理代码，新库以模型包进入同一目录。

[NVIDIA Auto Ontology](https://github.com/NVIDIA/auto-ontology) 用来减轻人工同义词和实体对齐，不采用它的 `run_sql` / `ask_question`。评测上，[BIRD](https://github.com/AlibabaResearch/DAMO-ConvAI/tree/main/bird) 的 `bird-mini-dev`（MySQL）转成 `bird_*` 包，与招聘库 `rms` 放进同一个模型目录，测选库、选表、歧义反问和 `rms` 零退化。BIRD 金 SQL 字符串匹配不是通过条件。

旧招聘仓库 `Hoiikk/umodel-agent-platform` 是对照基线（字段和追问写在代码里），不是 alibaba/UnifiedModel。本目录是干净重写。`rms` 和 `bird-mini-dev` **不在当前仓库里**，导入时写清来源。

## 主管验收（细则在 `AGENTS.md`）

1. 区分问数、闲聊、天气等外部工具、写操作、不支持、需澄清。
2. 用户不知道系统/库/表。UModel 系统简介交给 **Agent 决策** 选哪套系统。
3. 同一库几百张表里找到 1～3 张并聚合。实体对齐用 UModel + Auto Ontology，少靠人工词表。
4. `SK-xxx` 定位到声明过的字段，只读精确核对。
5. 买方/卖方都有「香港」时反问，不猜；会话记住回答。
6. 计划由对象图生成，不是模型写 SQL。聚合要有口径、粒度、基数/扇出检查。
7. 厚 Agent：工具注册、多步观察、记忆、后处理、终止、有界重试。没有这些就不能叫 Agent。
8. 不改推理代码，只加模型包和连接配置，接入新库。第一种新引擎仍要写 Connector。共存考场是 `rms` + `bird_*`。

生产前再补权限、审计、预算、密钥等控制。

## 现在到哪

Phase 1 到 Phase 9 已完成，`python -m pytest` → **207 passed**。命令行默认走 `DataAgent` 循环：路由、搜系统、搜表、定位编号、提交语义查询、执行计划。香港可挂起并在下一轮用同一 `SessionState` 恢复。`submit_semantic_query` 仍由 `QueryPlanner` 填槽，**JOIN 由对象图计划生成器沿认证边走出**。合同/客户最小切片可从 UModel YAML pack 覆盖。

计划形状已加宽：`COUNT DISTINCT`、同粒度 `divide`、IN+比较+时间+口径过滤可组合。未建模的同比/环比/窗口仍拒绝。大脑目前是确定性策略，没有在线大模型。

**还没有：** 在线模型选工具、Auto Ontology、JSON 全量迁 pack、多引擎 Connector、`rms`、BIRD。

### 给下一个 session 的第一件事

评审通过后做 **Phase 10：Auto Ontology 候选包**。扫表结构 + 抽样 → 候选 YAML，人审后升 `known`。不要接 Auto Ontology 的 `run_sql` / `ask_question`，不要在计划生成器之外让候选边进入聚合。动手前等用户说「执行 / 继续」。

只读参考（已 clone，未接入运行时，未开始 Phase 10）：`refs/UnifiedModel`（alibaba/UnifiedModel）、`refs/auto-ontology`（NVIDIA/auto-ontology）。目录在 `.gitignore` 里，不是依赖。

## 问句现在怎么走（代码现状）

```
用户问句
  → DataAgent 循环（纯 Python；工具注册表，禁止 run_sql）
       route → search_systems → discover_schema → locate_value
       → submit_semantic_query（SemanticRequest → PlanGenerator 沿认证边出计划）
       → 澄清则 ask_user 挂起；可执行则 execute_plan
       → 0 行则有界重试同一语义请求；fanout_risk 不换边、不执行
  → QueryPlanValidator + QueryExecutor（仅 SQLite）
```

## 问句目标怎么走（对齐主管）

```
用户问句
  → Data Agent 循环（纯 Python；先不用 LangGraph）
       工具：路由、search_systems、discover_schema、locate_value、
            ask_user、submit_semantic_query、execute_plan
  → 语义请求（认证对象/指标/维/过滤/分组/排序/limit；不含物理 SQL、不含自选 JOIN）
  → UModel 计划生成器（对象图 + Storage → 可执行计划；注入口径、检查基数）
  → Connector（SQLite / 以后 MySQL）只读执行
  → 观察结果：空结果或校验失败则反思（改语义请求或反问；扇出不换未认证边）
  → 需要时多步再查，再分析；自动探索用同一套工具
```

代码入口：`src/enterprise_data_agent/`。配置：`config/default.json`。夹具：`testdata/enterprise-data-agent-fixture/`。大目录生成器：`testdata/large-catalog/generate.py`（测试时写临时目录，不入库）。

## 已完成

### Phase 1 — 目录发现与解析

- 读取并校验目录和语义模型。数据库路径不能逃出测试数据根目录。
- 规则路由：数据问题、闲聊、已配置的外部工具、写操作、暂不支持。词表和置信度在 `config/default.json`。
- 词法检索：表、字段、指标别名、粒度、中文字片段；打分权重可配置。
- 精确编号查找：只读 SQLite，参数绑定，并绑到编号模式声明的表和列。
- 歧义检测：角色或指标口径不清时返回澄清。角色词和提示语来自语义模型。
- 预检 JSON 仍是发现证据。`selected_system` 只是最高分表所属系统，还不是 Agent 决策。

### Phase 2 — 查询计划校验、执行与规划

- `queryplan.py`：校验器按目录重算数据源、字段、指标、粒度、连接基数、角色过滤、币种、时间、聚合和行数上限。
- 扇出：带 `fanout_warning` 的关系（如 `order_to_items`）和时间快照关系拒绝。一对多仅在角色列单值等值时放行。
- 非法计划只返回结构化原因，不生成 SQL。
- `executor.py`：白名单标识符、参数绑定、`mode=ro`、`PRAGMA query_only=ON`。
- `planner.py`：从预检/槽位生成一份计划。连接和字段由规划器从本体填，不由问句发明。

### Phase 3 — 槽位填充与多轮澄清

- `SlotProposal` 只接受指标、维度、时间词和币种。带 `sql`、`joins` 或 `field_id` 的提案拒绝。
- `SessionState` 保存未完成计划和澄清。放弃短语在配置里。澄清不能跳过。
- 默认别名匹配是子序列。没有在线大模型；测试用词法或注入槽位。

### Phase 4 — 时间分桶、比较、IN 与 Top-N

- 分桶必须是本体 `time_role` 列。比较和 `IN` 只落到认证度量或已选定的单一角色维。
- Top-N 为 `ORDER BY metric_0 LIMIT N`。同比、环比、窗口函数当前仍 `unmatched_constraint`（实现缺口，不是永久禁令）。

### Phase 5 — 版本、组合指标、快照、跨源映射

- 当前版本：`current_filter` + 唯一性探测。
- `net_sales`：两个认证聚合分别执行再按分组键相减。
- 快照：`as_of_date` 等值过滤。
- 跨系统客户：有效期映射表第二次只读查询后内存对齐，不写跨库 JOIN。

### Phase 6 — 大目录检索

- 生成器造 30 个系统、544 张表（含同名表和废弃表）。只写元数据，不造业务行。
- 三级检索。大目录 9 条召回题黄金表均在 Top-5（9/9）。
- 40 题行为矩阵冻结当前直线规划器的决策，不是 40/40 答对。

### Phase 7 — UModel pack 加载

- 最小 pack：`customer`、`contract`、`contract_to_party`、`version_to_header`、`signed_contract_amount`、`buyer_city`、`seller_city`、香港歧义、`SK-` 编号。信封 `kind` / `metadata` / `spec`。
- `umodel.py` 转成现有 ontology 列表并按 id 覆盖。未知 kind 拒绝。
- 这是 pack 适配，**还不是**「UModel 生成可执行计划」。规划器未改。净销售、财务仍在 JSON。

### Phase 8 — 厚 Agent 骨架

- `tools.py`：注册表按名字调度。`run_sql` 不能注册、不能调用。
- `agent.py`：纯 Python 循环。工具：`route`、`search_systems`、`discover_schema`、`locate_value`、`ask_user`、`submit_semantic_query`、`execute_plan`。`submit_semantic_query` 调用现有 `QueryPlanner.plan(..., execute=False)`。
- 闲聊和写操作只走 `route`，不查库。问数至少五步再执行。香港 `ask_user` 挂起，下一轮同一 `SessionState` 恢复后才 `execute_plan`。
- `fanout_risk` 和同比等 `unmatched_constraint` 不执行。0 行按 `agent.max_retries` 重提同一语义请求，不换 JOIN。结果行按 `max_result_rows` 截断。`max_steps` 在配置里，改配置不改代码。
- 策略是确定性顺序，没有在线大模型选工具。

### Phase 9 — 对象图计划生成

- `semantic.py`：`SemanticRequest` 只含认证指标/维/过滤/分组/limit。带 `joins` / `sql` / `field_id` 拒绝。
- `plan_gen.py`：从 `status: known` 边 BFS。扇出警告、候选边、无 role/current 的 1:N 不能进聚合。`planner.max_join_hops` 在配置里（默认 3）。1:N 若声明了 `current_filter` 则注入后放行。
- JOIN 可多跳：退款 → 订单 → 销售代表 用 `from_model_id` 链到上一跳，不是从 fact 再发明一条边。
- 算子：`COUNT DISTINCT`（Q018 沿 `order_to_rep`）；同粒度 `divide`（订单付款率 = 已付/已订）；IN + 比较 + 时间窗 + 认证口径可组合。COUNT 不算金额，不强制按币种分组。
- 反例：`order_to_items` 扇出、候选 `customer_to_contract`、买方城市 `max_join_hops=0`、比率子计划带扇出 JOIN、分组粒度不一致。改 allowlist 或 hops 不改代码。
- `QueryPlanner` 仍填槽和澄清；`submit_semantic_query` 的计划来自生成器。新指标 `order_count_by_rep`、`order_payment_rate` 和边 `order_to_rep` 写在 JSON（尚未迁 pack）。

### 证据

- 2026-11-24：`/opt/anaconda3/bin/pytest -q` → **76 passed**。
- 2026-11-26：`python -m pytest` → **91 / 109 / 118 / 168 passed**（Phase 3～6）。
- 2026-11-30：`python -m pytest` → **175 passed**（加 Phase 7 共 7 个）。
- 2026-11-30：`python -m pytest` → **187 passed**（上项 175 个加上 Phase 8 共 12 个）。
- 夹具上执行过 Q001、买方城市聚合、`SK-0001`、香港澄清、月分桶、版本金额、净销售相减、应收快照、跨源客户。改配置或 YAML 别名会改行为，不改代码。
- Phase 8：Q001 轨迹为 route → 检索 → 定位 → submit → execute；「你好」和「删掉合同」不执行；香港先澄清再「买方」执行；改 `agent.max_steps=2` 后 Q001 在执行前停止。
- 2026-12-02：`python -m pytest` → **207 passed**（上项 187 个加上 Phase 9 共 20 个）。
- Phase 9：Q018 `COUNT(DISTINCT order_id)` 且不连 `order_items`；「订单付款率」两条认证计划相除；「今年每月比较华南和香港的买方签约合同额前 5，金额大于 100000」同时带 IN、比较、月桶、SIGNED；改 `max_join_hops=0` 后买方城市不可达。

## 语义平台怎么接

### 三块职责

- **UModel**：对象图真源（pack）+ **计划生成**（Phase 9 的 Python `PlanGenerator`：语义请求 → 沿认证边 → `QueryPlan` → 方言 SQL）。官方 Query Service / MCP `query_spl_execute` 不是问句路径：那是让模型写查询文本。
- **Auto Ontology**：离线扫表结构和抽样，产出描述、同义词、候选边、歧义提示，全部 `candidate`。人审后升 `known` 或写成认证指标。禁止提案自动变 `known`，禁止 `run_sql`。
- **Agent**：多步调用工具；提交语义请求；拿计划让 Connector 取数；检查结果；必要时再查或反问。

### 离线 vs 问句时

```
【离线】                                      【问句时】
表结构 + 抽样
  → Auto Ontology 出候选 YAML                  Agent 循环
  → 人审口径 / 一对多边 / 指标                  → 语义请求
  → pack 进入同一 models 目录                   → 计划生成器（内存对象图）
                                               → Connector
```

问句时不跑 Auto Ontology，不让模型写 SQL/SPL 字符串。

### Pack 与目录

| 东西 | 格式 | 谁维护 |
|------|------|--------|
| UModel pack | YAML 目录 | 提案 + 人审 |
| `semantic_model.json` | 未迁完的对照 | 迁完后不再当真源 |
| `catalog.json` | 物理表/列/库路径 | 以后可与 Storage 对齐 |
| `config/default.json` | 阈值、句式、重试 | 不改成 YAML |

Phase 7 已拆合同/客户最小切片。`status: known` 才能用于聚合连接；`candidate` 只给检索加分。

## 未完成与已知限制

实现缺口（要做，不是永远禁止）：

- Agent 循环已有，但选工具是固定顺序，不是模型决策。`search_systems` 的结果还没有回写进规划器。
- 同比、环比、窗口，当前会 `unmatched_constraint`。变宽靠计划生成器加算子和 Agent 多步查询，不靠模型写 SQL。认证多跳（如退款 → 订单 → 销售代表）已可走；未建模或带 `fanout_warning` 的边仍拒绝。
- 没有 Auto Ontology。检索仍是词法。
- 执行器只有 SQLite。没有 Connector 接口。没有 `rms`、没有 BIRD。
- 没有在线模型。槽位是词法或测试注入。
- `routing.data_signals` 仍含「合同」「订单」「客户」。应从 EntitySet 来。
- 没有生产权限、审计、预算。

测试与夹具限制：

- 40 题矩阵随计划生成器更新：Q018 现为 execute（`COUNT DISTINCT` 沿 `order_to_rep`）。Q007、Q013、Q034、Q039 金标为澄清但会执行。Q014 不连 `order_items`。Q031 把「华南」当城市。
- Q009「今年每月」在夹具 2026 年可以 0 行。
- `test_executor_connects_read_only` 只检查 SQL 以 `SELECT` 开头。

## 决策

- 主管要的是语义平台出计划 + 厚 Agent 取数，不是「四种 SQL 形状封顶」。Phase 1–7 的校验、检索、pack 加载留下；Phase 8 把规划升为 `submit_semantic_query` 工具；Phase 9 已换成对象图计划生成。
- 模型提交语义请求，不提交 SQL、SPL、JOIN 列表、物理列名。计划生成器可以输出带方言的可执行 SQL；那不是「模型写 SQL」。
- 扇出、未认证口径、角色不清：澄清或拒绝。Agent 重试只改语义请求里的过滤/指标/系统选择，不换未认证边。
- 新问法：先看对象图能否声明；再给计划生成器加算子并回归；复杂分析拆成多步认证查询。不以 BIRD 金 SQL 为成功标准。
- 第一种新引擎写 Connector；同引擎第二个库只加包和连接配置。跨引擎不在单条 SQL 里 JOIN。
- `rms` 来自旧招聘工作，`bird-mini-dev` 来自 BIRD；都要转成 pack 后才进本仓库的模型目录。
- 可变词表和阈值在 pack 或 `config/default.json`。配置/pack 变更必须有测试。
- 排序分是证据不是置信度。不编造数字。

## 下一步

Phase 9 已完成，停在这里等评审。未点名的阶段不要提前开工。

1. **Phase 10 — Auto Ontology 候选包（下一刀）**  
   扫 INFORMATION_SCHEMA + 抽样 → 候选 YAML。人审升 `known`。剩余 JSON 迁进 pack。清理 `routing.data_signals` 业务词。大目录对比开/关候选别名的 Top-5。禁止 `run_sql`，禁止候选边直接进聚合。

2. **Phase 11 — Connector + `rms` / `bird_*` 共存**  
   抽出只读 Connector，加 MySQL（BIRD 需要）。同一模型目录放 `rms` 与 `bird_*`。评测选库、选表、反问、`rms` 零退化。不以金 SQL 匹配为通过。生产控制在这之后单独立项。
