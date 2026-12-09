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

Phase 1 到 Phase 14 已完成，`python -m pytest` → **239 passed**。命令行默认走 `DataAgent` 循环：路由、搜系统、搜表、定位编号、提交语义查询、执行计划。香港可挂起并在下一轮用同一 `SessionState` 恢复。`submit_semantic_query` 仍由 `QueryPlanner` 填槽，**JOIN 由对象图计划生成器沿认证边走出**。业务库只经包根的只读 `connector.py` 打开。问句本体来自 `models/`。`testdata/fixture/legacy/semantic_model.json` 只给 pack 对拍，CLI 不打开它。

新的 SQLite 库不要手写 `catalog.json`。`cli catalog` 读 `sqlite_master` 和 `PRAGMA`，自己写出系统、表、列、主键和外键。`profile` 再按抽样起草实体、边、维、指标过滤、同值歧义和编号，全部是 `candidate`，写到 `--out`，不进 `models/`。人确认哪一个取值是正式口径、补上库里没有的业务叫法，再 `promote` 后放进 pack。`status: candidate` 的指标不会被拿去汇总；包里没写 `status` 的既有指标仍照常聚合。夹具里那份带说明文字的 `catalog.json` 只服务现有回归，不是接新库的做法。

计划形状已加宽：`COUNT DISTINCT`、同粒度 `divide`、IN+比较+时间+口径过滤可组合。未建模的同比/环比/窗口仍拒绝。大脑目前是确定性策略，没有在线大模型。

**还没有：** 在线模型选工具、MySQL Connector、`rms`、BIRD。MySQL 的目录要等 Connector 能读 `information_schema`，然后走同一条 `catalog` 命令。候选边和抽样别名已能离线产出，但问句时不会自动升成 `known`。

### 给下一个 session 的第一件事

评审通过后做 **Phase 15：在线模型**。规格在文末「下一步」。动手前等用户说「执行 / 继续」。`needs_classification` 的口语到那时才交给模型，模型仍不写 SQL。

只读参考（已 clone，未接入运行时）：`refs/UnifiedModel`（alibaba/UnifiedModel）、`refs/auto-ontology`（NVIDIA/auto-ontology）。目录在 `.gitignore` 里，不是依赖。

## 问句现在怎么走（代码现状）

```
用户问句
  → DataAgent 循环（纯 Python；工具注册表，禁止 run_sql）
       route → search_systems → discover_schema → locate_value
       → submit_semantic_query（SemanticRequest → PlanGenerator 沿认证边出计划）
       → 澄清则 ask_user 挂起；可执行则 execute_plan
       → 0 行则有界重试同一语义请求；fanout_risk 不换边、不执行
  → QueryPlanValidator + QueryExecutor → SqliteConnector（只读业务库）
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

代码入口：`src/enterprise_data_agent/`（`catalog/`、`retrieve/`、`plan/`、`agent/`，包根只留 `connector.py`）。配置：`config/default.json`。模型包：`models/`。夹具：`testdata/fixture/`。大目录生成器：`testdata/large-catalog/generate.py`（测试时写临时目录，不入库）。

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
- `QueryPlanner` 仍填槽和澄清；`submit_semantic_query` 的计划来自生成器。

### Phase 10 — Auto Ontology 候选包

- `ontology_profile.py`：只读打开 SQLite，用 `PRAGMA table_info` / `foreign_key_list` 扫结构，再对文本列 `SELECT DISTINCT ... LIMIT ?` 抽样。库文件为空或打不开时退回目录里的列和外键。产出实体、1:N 边、低基数维，全部 `status: candidate`。同一条 `profile` 后来还起草指标、歧义和编号，见下面「接库」。
- `promote_candidate` 必须有 reviewer 才把 `candidate` 改成 `known`。默认基数仍是 `one_to_many`，升状态之后没有 role/current 仍然 `fanout_risk`。人审可以同时把基数改成 `many_to_one`。
- 不注册、不调用 `run_sql`。问句路径不跑 profiler。
- `export_missing` 把 JSON 里还没有的对象写入 pack 目录（现在是 `models/`）。pack 覆盖全部实体、边、指标、维、歧义和编号。只加载 pack 时 Q018 仍能执行。已有 YAML 不覆盖。
- `routing.data_signals` 去掉「合同 / 订单 / 客户 / 回款 / 发票 / 应收 / 负责人 / 归谁」。这些词从实体 `display_name` 和指标、维别名来。只剩配置里的量词时，「看看合同」不会当成问数。
- 大目录：没有候选别名时 `QX7口径汇总` 的 Top-5 不含 `contracts.contract_header`；加上 `status: candidate` 的别名后进入 Top-5。把 `order_to_rep` 换成同路径的 candidate 边，Q018 拒绝且不执行。

### Phase 11 — 只读 SQLite Connector

- `connector.py` 在包根。`open_sqlite` 从 `config.sqlite` 读 `query_only` 和 `busy_timeout_ms`（毫秒换成秒）。只接受 `SELECT` / `PRAGMA`；`INSERT` 在进驱动前拒绝。
- `QueryExecutor`、`ExactEntityLinker`、`ontology_profile` 都经这个类打开业务库，并可注入假 Connector。渲染和引号仍在执行器与编号定位里。
- 会话库不在本阶段。`sqlite3.connect` 的 pytest 只扫业务源码，允许出现的文件是 `connector.py`。

### Phase 12 — 目录整理

- 源码按依赖分成 `catalog/`、`retrieve/`、`plan/`、`agent/`。包根库模块只剩 `connector.py`。没有平铺转发文件。`executor.py` 仍在 `plan/`。
- 模型包在 `models/crm`、`contracts`、`sales`、`finance`、`shared`。七个非 ASCII 文件名改成短英文，YAML 里的 id 和正则没改。
- 夹具在 `testdata/fixture/`：`catalog.json` 与 `data/*.sqlite` 同级，`questions.jsonl`、`generate_data.py` 也在这里。`legacy/semantic_model.json` 只给对拍。
- `Catalog.load` 的根目录是 `catalog.json` 所在目录。问句必填 `--umodel-pack`。`__main__.py` 去掉了 `--ontology`。
- 大目录生成器从 pack 写出 `ontology.json`，不再复制 `semantic_model.json`。Top-5 和 40 题矩阵没改权重。
- 根上 `Makefile` 的 `make test` 只跑 `python -m pytest`。

### Phase 13 — 运维 CLI

- 新入口 `python -m enterprise_data_agent.cli`。问句仍走 `python -m enterprise_data_agent`。
- `profile` 调用已有扫描，`--out` 必填，路径里带 `models` 就拒绝。写出的对象都是 `candidate`。除了实体、边、维，还写 `metric/`、`constraint/`、`identifier/`。
- `promote` 没有评审人或评审人是空白就失败，文件不改。不带 `--cardinality` 时基数不动，并写入 `reviewed_by`。
- `validate` 只读 pack 和 `catalog.json`。不认识的 `kind`、缺 `spec`、`status` 既不是 `known` 也不是 `candidate` 开头，都会失败。指标模型、边的两端、维字段、实体 `canonical_key` 必须对上目录里的表。组合指标的分子分母、被减数减数必须是本包里的指标 id。不要求每张表另有实体文件。
- 已知的一对多、又没有 role/current 的边：已经写了 `fanout_warning` 的留在包里，查询校验会引用这段警告并拒绝聚合。没有这段警告的会被 `validate` 拒绝。`contract_to_terms`、`order_to_refunds`、`invoice_to_allocations` 原来就是这种静默边，补上了警告。问句结果不变，这三条本来就不能拿去聚合。
- `make validate` 和 `make profile` 只转调 CLI。`profile` 写到 `out/profile`，不写进 `models/`。

### Phase 14 — CI

- `.github/workflows/test.yml`：`push` 和 `pull_request` 上 `pip install -e ".[dev]"`，然后 `python -m pytest`。Python 3.12。不启数据库，不设 API key，没有手动的模型 workflow。
- 密钥扫描在 `tests/test_phase14.py`，本机和 CI 同一条。扫 `config/default.json` 和 `models/**/*.yaml`。`BEGIN PRIVATE KEY`、`AKIA` 失败。名为 `api_key`、`apikey`、`secret`、`password` 的字段，值不是空、也不是全大写的环境变量名，就失败。`example_identifier: SK-0001` 和 `SK-` 正则放过。
- `.gitignore` 增加 `config/local.json`。

### 接库 — 目录从数据库生成

- `python -m enterprise_data_agent.cli catalog --config config/default.json --out <catalog.json> --system <id>=<sqlite 文件>`。可以重复 `--system`。
- 只读打开库，`SELECT` `sqlite_master` 列出表，`PRAGMA table_info` / `foreign_key_list` 收列、主键和外键。跳过 `sqlite_*`。不写表说明，不写指标。
- 库文件必须落在这份 `catalog.json` 的父目录里面，和问句加载时的路径检查一样。
- `profile` 接着起草，仍全部 `candidate`，仍不写进 `models/`：
  - 数值列配上「取值只出现在这一列」的低基数文本列，每个取值一份 `sum` 过滤，例如 `status='SIGNED'` 和 `status='VOID'` 各一份。不把其中一个当成公司口径，也不编业务别名。
  - 同一个不含数字的抽样值出现在两列或更多列，写一条歧义，角色指向这两列已经生成的维。问句里出现这个值就澄清。
  - 一列里至少两个值共用字母前缀加数字后缀（如 `SK-0001`、`SK-0002`），写一条编号正则，绑定这张表和这一列。两列都像编号就两条都写。
- 问句如果只点了数值列名、没点取值，走澄清。如果只点中一个仍是 `candidate` 的取值，拒绝执行，原因 `metric_not_certified`。候选歧义和候选编号一旦装进本体就可以用来澄清和精确查找。包里没有 `status` 字段的指标保持可用。
- 之后人 `promote` 确认的文件放进 `models/`，再 `validate`。

### 证据

- 2026-11-24：`/opt/anaconda3/bin/pytest -q` → **76 passed**。
- 2026-11-26：`python -m pytest` → **91 / 109 / 118 / 168 passed**（Phase 3～6）。
- 2026-11-30：`python -m pytest` → **175 passed**（加 Phase 7 共 7 个）。
- 2026-11-30：`python -m pytest` → **187 passed**（上项 175 个加上 Phase 8 共 12 个）。
- 夹具上执行过 Q001、买方城市聚合、`SK-0001`、香港澄清、月分桶、版本金额、净销售相减、应收快照、跨源客户。改配置或 YAML 别名会改行为，不改代码。
- Phase 8：Q001 轨迹为 route → 检索 → 定位 → submit → execute；「你好」和「删掉合同」不执行；香港先澄清再「买方」执行；改 `agent.max_steps=2` 后 Q001 在执行前停止。
- 2026-12-02：`python -m pytest` → **207 passed**（上项 187 个加上 Phase 9 共 20 个）。
- 2026-12-07：`python -m pytest` → **218 passed**（上项 207 个加上 Phase 10 共 11 个）。
- 2026-12-07：`python -m pytest` → **223 passed**（上项 218 个加上 Phase 11 共 5 个）。签约合同额聚合仍执行；`INSERT` 被拒绝且行数不变；`busy_timeout_ms` 改为 1500 时连接超时是 1.5 秒。
- 2026-12-08：`python -m pytest` → **226 passed**（上项 223 个加上 Phase 12 共 3 个）。`PYTHONPATH=src python -m enterprise_data_agent --catalog testdata/fixture/catalog.json --umodel-pack models --question "SK-0001 的含税合同金额是多少？"` → `execute`，1 行，`80000.0 HKD`。不读 `semantic_model.json` 时 Q018 仍执行。
- 2026-12-08：`python -m pytest` → **231 passed**（上项 226 个加上 Phase 13 共 5 个）。现有 `models/` 加 `testdata/fixture/catalog.json` 时 `validate` 通过；临时的 known 1:N 且无 role/current 失败；把指标模型改成不存在的表、或把付款率分子改成不存在的 id，失败信息里有该文件名。
- 2026-12-09：`python -m pytest` → **232 passed**。`cli catalog` 从自建 SQLite 写出 `warehouse.sku` 与 `warehouse.inventory`，外键是 `sku_id → sku`，不含 `sqlite_sequence`。库文件不在目录父路径内则拒绝。
- 2026-12-09：`python -m pytest` → **233 passed**。自建库 `deals` 含 `SK-0001`/`SIGNED` 与 `SK-0002`/`VOID`，买方城市和卖方城市都有「香港」。`profile` 写出 `status='SIGNED'` 与 `status='VOID'`、香港歧义、`SK-` 编号。问「signed_amount 的金额是多少」澄清且不执行；问「SIGNED 的金额是多少」拒绝，原因 `metric_not_certified`；问「香港的金额」澄清。`SK-0001` 精确命中 `contract_number`。既有夹具问句仍通过。
- 2026-12-09：`python -m pytest` → **234 passed**。问句命中包里任意编号正则（含 `candidate`）即 `data_query`，置信度读 `routing.confidence.identifier`（0.85）。「查一下 SK-0001」不再停在 `needs_classification`，并精确命中 `contract_number`。「删除 SK-0001」仍是 `unsafe`。没有正则时这句话仍待分类。
- 2026-12-09：`python -m pytest` → **239 passed**。现有 `config/default.json` 和 `models/` 通过密钥扫描。临时 `api_key: sk-live-abc`、`BEGIN PRIVATE KEY`、`AKIA` 失败；`DATA_AGENT_API_KEY`、空密码、`SK-0001` 通过。`.gitignore` 含 `config/local.json`。workflow 只跑 pytest，不含 MySQL，也没有 `workflow_dispatch`。
- Phase 9：Q018 `COUNT(DISTINCT order_id)` 且不连 `order_items`；「订单付款率」两条认证计划相除；「今年每月比较华南和香港的买方签约合同额前 5，金额大于 100000」同时带 IN、比较、月桶、SIGNED；改 `max_join_hops=0` 后买方城市不可达。

## 语义平台怎么接

### 三块职责

- **UModel**：对象图真源（pack）+ **计划生成**（Phase 9 的 Python `PlanGenerator`：语义请求 → 沿认证边 → `QueryPlan` → 方言 SQL）。官方 Query Service / MCP `query_spl_execute` 不是问句路径：那是让模型写查询文本。
- **Auto Ontology**：离线扫表结构和抽样，产出候选实体、边、维、按取值拆开的指标、同值歧义、编号形状，全部 `candidate`。人确认哪份取值是正式口径并补业务别名，再升 `known`。禁止提案自动变 `known`，禁止 `run_sql`。
- **Agent**：多步调用工具；提交语义请求；拿计划让 Connector 取数；检查结果；必要时再查或反问。

### 离线 vs 问句时

```
【离线】                                      【问句时】
给连接
  → 引擎目录生成 catalog.json                  Agent 循环
    （SQLite：sqlite_master；MySQL 待接）        → 语义请求
  → 扫描出候选 YAML                             → 计划生成器（内存对象图）
    （实体、边、维、指标、歧义、编号）
  → 人确认取值和一对多边                       → Connector
  → 签过字的文件进入 models/
```

问句时不跑 Auto Ontology，不让模型写 SQL/SPL 字符串。

### Pack 与目录

| 东西 | 格式 | 谁维护 |
|------|------|--------|
| UModel pack | YAML 目录 | 提案 + 人审 |
| `testdata/fixture/legacy/semantic_model.json` | 只给 pack 对拍 | 问句路径不读 |
| `catalog.json` | 物理表/列/库路径 | 以后可与 Storage 对齐 |
| `config/default.json` | 阈值、句式、重试 | 不改成 YAML |

Phase 7 先拆了合同/客户切片。Phase 10 把其余 JSON 对象补进同一 pack。`status: known` 才能用于聚合连接；`candidate` 只给检索加分。

## 未完成与已知限制

实现缺口（要做，不是永远禁止）：

- Agent 循环已有，但选工具是固定顺序，不是模型决策。`search_systems` 的结果还没有回写进规划器。
- 同比、环比、窗口，当前会 `unmatched_constraint`。变宽靠计划生成器加算子和 Agent 多步查询，不靠模型写 SQL。认证多跳（如退款 → 订单 → 销售代表）已可走；未建模或带 `fanout_warning` 的边仍拒绝。
- 检索仍是词法。候选别名只加召回分，不会变成认证指标。抽样别名是库里的短文本，不是模型生成的同义词。
- 已有只读 SQLite Connector。没有 MySQL。没有 `rms`、没有 BIRD。
- 没有在线模型。槽位是词法或测试注入。
- 问句路径必须传 `--umodel-pack`。手写 JSON 只留在 `testdata/fixture/legacy/`，给对拍测试。
- 物理目录不手写。SQLite 用 `cli catalog` 从库里生成。指标过滤、同值歧义、编号形状由 `profile` 从抽样起草。人确认哪个取值是正式口径、补业务别名，并签一对多边。MySQL 还不能这样生成。
- 没有生产权限、审计、预算。

测试与夹具限制：

- 40 题矩阵随计划生成器更新：Q018 现为 execute（`COUNT DISTINCT` 沿 `order_to_rep`）。Q007、Q013、Q034、Q039 金标为澄清但会执行。Q014 不连 `order_items`。Q031 把「华南」当城市。
- Q009「今年每月」在夹具 2026 年可以 0 行。
- `test_executor_connects_read_only` 只检查 SQL 以 `SELECT` 开头。

## 决策

- 接库是为了少写，不是多写一份清单。人可以审，但不能被要求把几百张表的列敲进 `catalog.json`，也不能从零写每一条指标、歧义和编号。SQLite 已经从 `sqlite_master` 生成目录，`profile` 按抽样起草这三类 YAML。`status: candidate` 的指标不能聚合。Phase 16 的 MySQL 用同一条 `catalog` 命令读 `information_schema`，不另做一套手工目录。表注释和列注释到那时再抽成别名。
- 问数信号不靠把口语量词越加越长。配置里的量词仍在。实体显示名、指标和维的别名也算。包里任意编号正则命中（含 `candidate`）直接 `data_query`，置信度是 `routing.confidence.identifier`。写操作仍先拒绝。对不上这些的句子仍是 `needs_classification`，等 Phase 15 的在线模型分类，不在规则里猜。
- 主管要的是语义平台出计划 + 厚 Agent 取数，不是「四种 SQL 形状封顶」。Phase 1–7 的校验、检索、pack 加载留下；Phase 8 把规划升为 `submit_semantic_query` 工具；Phase 9 已换成对象图计划生成。
- 模型提交语义请求，不提交 SQL、SPL、JOIN 列表、物理列名。计划生成器可以输出带方言的可执行 SQL；那不是「模型写 SQL」。
- 扇出、未认证口径、角色不清：澄清或拒绝。Agent 重试只改语义请求里的过滤/指标/系统选择，不换未认证边。
- 新问法：先看对象图能否声明；再给计划生成器加算子并回归；复杂分析拆成多步认证查询。不以 BIRD 金 SQL 为成功标准。
- 第一种新引擎写 Connector；同引擎第二个库只加包和连接配置。跨引擎不在单条 SQL 里 JOIN。
- `rms` 来自旧招聘工作，`bird-mini-dev` 来自 BIRD；都要转成 pack 后才进本仓库的模型目录。大脑仍是确定性顺序时不做这场共存大考，等在线模型能选工具之后再测。Phase 11 只把现有 SQLite 收成 Connector。
- 可变词表和阈值在 pack 或 `config/default.json`。配置/pack 变更必须有测试。
- 排序分是证据不是置信度。不编造数字。
- 明文 API key 不进 Git。`config/default.json` 只写环境变量名；本机 key 放不入库的 `config/local.json` 或环境变量。
- 澄清会话进 SQLite 并带 TTL，不用进程内内存表应付多 worker。
- 审计是 JSONL：提问人、时间、语义请求、计划编号、行数、列名。不记 key、连接串、结果明细。明细只出现在当次响应里。

## 下一步

Phase 14 已完成。下面从 Phase 15 起。未点名的阶段不要提前开工。同比、环比、窗口仍是计划生成器的缺口，不插进这些步骤。每阶段做完：测试、README 里受影响的命令、本文件的证据和限制；然后停，等用户说「执行 / 继续」再做下一阶段。

每一阶段共同规则：

- 业务词、阈值、重试次数、超时、token 上限放进 `config/default.json` 或 pack，并带校验。改配置能改变行为的，要有测试。
- 模型不写 SQL。`tools.py` 继续拒绝注册 `run_sql`。
- `fanout_risk`、未认证边、角色不清：澄清或停止。不换一条未认证边再试。
- 明文 key、连接密码不进 Git。`config/local.json` 从 Phase 14 起写入 `.gitignore`。

### Phase 11 — 只读 Connector，只包现有 SQLite（已完成）

**目的。** 问句路径上所有打开业务库的地方收成一个只读 SQLite Connector。执行器、编号定位、离线扫表都走这一层。Phase 17 的 HTTP 会话库要写入，不走这个只读 Connector，可以自己打开 SQLite。

**现在落在哪。**

- `executor.py` 的 `QueryExecutor._query` 用 `sqlite3.connect(f"file:{path}?mode=ro")`，再 `PRAGMA query_only=ON`。唯一性探测、跨源映射、回填标签都走这个 `_query`。超时写死 `timeout=3`，没有读 `config.sqlite.busy_timeout_ms`（配置里已是 3000）。
- `linking.py` 的 `ExactEntityLinker` 自己再开一次同样的只读连接，做 `COUNT(*)` 精确匹配。
- `ontology_profile.py` 的 `_connect` 第三次打开 SQLite，用来 `PRAGMA table_info` / `foreign_key_list` 和 `SELECT DISTINCT`。
- `SqlRenderer` 仍在 `executor.py`：双引号标识符，时间桶模板是 `config.query_plan.time_bucket_sql` 里的 `strftime`。目录 `Table.database_file` 仍是夹具根目录内的路径。

**要做的事。**

1. 新增 `src/enterprise_data_agent/connector.py`。`SqliteConnector.execute(sql, params) -> (列名, 行)`。连接串、`query_only`、超时都从 `config.sqlite` 读：`query_only`、`busy_timeout_ms`。超时用毫秒换成秒传给 `sqlite3`，不再写死 3。
2. 只接受去掉空白后以 `SELECT` 或 `PRAGMA` 开头的语句。`INSERT` / `UPDATE` / `DELETE` / `DROP` 在进驱动之前拒绝。`query_only` 仍打开，作为第二道。
3. Connector 不解析、不补引号、不改 SQL。引号和参数绑定留在渲染器和编号定位里。
4. `QueryExecutor` 按 `table.database_file` 取 Connector，删掉自己的 `sqlite3.connect`。`ExactEntityLinker` 同样改。`ontology_profile._connect` 改为调用同一个类，这样全仓库问句路径和离线扫描只有一处打开 SQLite。
5. 构造方式：`open_sqlite(path, config) -> SqliteConnector`。本阶段目录不加 `engine` 字段，因为只有 SQLite。

**本阶段不做。** MySQL、`rms`、`bird_*`、方言分支、在线模型、HTTP、改规划器 / 计划生成器 / Agent 的工具顺序。

**完成标准。**

- `python -m pytest` 保持现有 218 个通过，并加上本阶段的新测试。
- 新测试：执行器跑通一条已有聚合（例如签约合同额）；向 Connector 传 `INSERT` 被拒绝且库不变；`busy_timeout_ms` 从配置读入（改配置能改到连接参数，不改代码）。
- 新测试：执行器和编号定位可以注入一个假 Connector，假对象记录到 SQL 和参数；两者都不再 `import sqlite3`。
- 用 pytest 扫描业务路径上的 `sqlite3.connect`，只允许出现在 `connector.py`（本阶段就是 `src/enterprise_data_agent/connector.py`）。这条扫的是问数用的只读库。Phase 17 的可写会话库不在这条断言里，会话模块可以自己 `sqlite3.connect`。Phase 12 把 `connector.py` 留在包根时，只改这条测试允许的路径，不删掉测试。
- 本文件写上命令和通过数。已知限制里「执行器只有 SQLite、没有 Connector 接口」改成「已有 SQLite Connector，还没有 MySQL」。

### Phase 12 — 目录整理（已完成）

**目的。** 运行时代码、配置、模型包、夹具各归其位。`src/enterprise_data_agent/` 里现在平铺约 15 个模块，按依赖方向收成 4 个子包。问句路径只读 pack，不再读 `semantic_model.json`。规划、打分、工具顺序不改。

**目标树。**

```
src/enterprise_data_agent/
  __init__.py                 # 只保留版本号
  __main__.py                 # 转调 agent，python -m enterprise_data_agent 不变
  connector.py                # 最底层只读驱动。Phase 11 写出，Phase 12 留在包根
  catalog/                    # 目录和 pack
  retrieve/                   # 路由、检索、编号、歧义、预检
  plan/                       # 语义请求、对象图、校验、渲染、执行
  agent/                      # 工具注册和循环
config/default.json
models/crm/
models/contracts/
models/sales/
models/finance/
models/shared/
testdata/fixture/             # catalog.json、data/*.sqlite、questions.jsonl、generate_data.py
tests/
```

Phase 13 的 `cli.py` 放在包根上，不放进 `agent/`，这样 `python -m enterprise_data_agent.cli` 这条命令不用改。

**四个子包里各放什么。** 只搬文件、改 import。类和函数仍是原来的实现。

| 子包 | 文件 | 允许依赖 |
|------|------|----------|
| 包根 `connector.py` | Phase 11 的只读驱动 | 不引用 `catalog`、`retrieve`、`plan`、`agent` |
| `catalog` | `catalog.py`、`umodel.py`、`ontology_profile.py` | 只引用 `connector.py` |
| `retrieve` | `routing.py`、`retrieval.py`、`linking.py`、`ambiguity.py`、`preflight.py` | `catalog` 和 `connector.py` |
| `plan` | `semantic.py`、`slots.py`、`plan_gen.py`、`queryplan.py`、`planner.py`、`executor.py` | `catalog`、`retrieve`、`connector.py` |
| `agent` | `tools.py`、`agent.py` | 上面各层 |

依赖是单向的：`agent` → `plan` → `retrieve` → `catalog` → `connector.py`。下层不 import 上层。

`connector.py` 放在包根，不放进 `catalog`。执行器、编号定位、离线扫表都要打开库，它是这三处共用的底层，不是元数据。它只接收路径和配置，不接收 `Catalog`。

`executor.py` 仍留在 `plan`。`planner.py` 今天就持有 `QueryExecutor`，执行器又引用 `queryplan`。若把执行器和连接器收进同一个 `exec/`，`plan` 和 `exec` 会循环导入。方言引号和时间桶模板留在 `executor.py` 的渲染器里，不放进 `connector.py`。

每个子包的 `__init__.py` 导出对外用的类型（如 `Catalog`、`QueryPlanner`、`DataAgent`）。测试改为从子包导入，例如 `from enterprise_data_agent.plan import QueryPlanner`。根上不留 `planner.py` 这种转发文件，否则平铺的 15 个文件还在。`slots.py` 今天引用了 `retrieval._char_ngrams`，搬走时只改这条 import 的路径。

对应关系：现在的 `testdata/enterprise-data-agent-fixture/umodel/<域>/` 整目录挪到 `models/<域>/`。四个业务域的目录名已经是目录里的 `system_id`（`crm`、`contracts`、`sales`、`finance`）。跨系统的指标、歧义、编号留在 `models/shared/`。SQLite 仍由 `catalog.json` 的 `database_file` 相对夹具根定位（现在是 `data/crm.sqlite` 等）。搬家后 `Catalog.load` 的根目录计算要跟着新路径改，库文件仍不许逃出夹具根。

**`semantic_model.json` 退出运行时。**

- 现在 `Catalog.load` 必读这份 JSON，pack 只是按 id 覆盖。`__main__.py` 的 `--ontology` 是必填。
- 改完后，问句路径的必填是模型目录（沿用 `--umodel-pack`，指向 `models/`）。不传 JSON 也能回答现在 pack 已覆盖的问题，包括 Q018。
- JSON 可以留一份在 `testdata/fixture/legacy/semantic_model.json`，只给「pack 覆盖了原 JSON 的每个对象」这条对拍测试。CLI 和 Agent 不打开它。
- `testdata/large-catalog/generate.py` 今天会复制这份 JSON 当检索用的本体。改为从 pack 装出同一份本体字典再写进临时目录。召回权重不调。Phase 6 的 Top-5 和 40 题矩阵必须仍是原来的结果。

**文件名改成 ASCII，文件里的 id 和正则不改。**

| 现在 | 改为 |
|------|------|
| `shared/constraint/合同金额.yaml` | `contract_amount.yaml` |
| `shared/constraint/收入_销售额.yaml` | `revenue_or_sales.yaml` |
| `shared/identifier/canonical_customer_C_d.yaml` | `canonical_customer.yaml` |
| `shared/identifier/source_customer_id_PTY-.yaml` | `source_customer_party.yaml` |
| `shared/identifier/source_customer_id_FIN-.yaml` | `source_customer_finance.yaml` |
| `shared/identifier/order_O_d.yaml` | `order_id.yaml` |
| `shared/identifier/invoice_INV.yaml` | `invoice_id.yaml` |

歧义词和编号正则留在 YAML 内容里。测试按 id 找对象，不按中文文件名。

**根上加一个 `Makefile`，只包已经存在的命令。** `make test` 跑 `python -m pytest`。`validate` / `profile` 要等 Phase 13 的 CLI 出现再加目标，避免根上有一条现在跑不通的命令。

**本阶段不做。** 不改 `QueryPlanner`、`PlanGenerator`、检索权重、Agent 工具顺序、Connector 行为。不把执行器再拆成第五个包。不把四个子包改名为 `semantic/`、`connectors/`、`server/`：`planner.py` 持有执行器，拆开就会循环导入；`server/` 和 `llm.py` 的文件要到 Phase 15、17 才存在，本阶段不建空目录。不建 `prompts/`、`vector_db/`、`few_shots/`。不把 `tests/test_phaseN.py` 重命名。不把 `refs/` 入库。`.github/workflows/` 的文件是 Phase 14 才写，本阶段不建一个会跑起来的空流水线。

**完成标准。**

- README 的命令改成新路径，并且能跑通「SK-0001 的含税合同金额是多少」。
- 一条测试证明：不读 `semantic_model.json` 时 Q018 仍执行。
- 大目录 9 条召回题黄金表仍在 Top-5。原有行为矩阵的决策不变。
- `python -m pytest` 全绿。包根上的库模块只剩 `connector.py`（另有 `__init__.py`、`__main__.py`）。`connector.py` 不 import 四个子包。`catalog` 不 import `retrieve`、`plan`、`agent`。本文件记录新路径和通过数。

### Phase 13 — 运维 CLI（已完成）

**目的。** 工程师用命令维护 pack：扫 SQLite 出候选、人审升格、检查已知边能不能拿去聚合。审 YAML 不走 HTTP。

**入口分开。** `python -m enterprise_data_agent` 仍是问句循环（现有 `__main__.py`）。新文件 `cli.py`，用法：

```
python -m enterprise_data_agent.cli profile --catalog <catalog.json> --config config/default.json --out <目录>
python -m enterprise_data_agent.cli promote --path <某个.yaml> --reviewer <名字> [--cardinality many_to_one]
python -m enterprise_data_agent.cli validate --pack models --catalog <catalog.json>
```

**profile。** 调用已有的 `profile_catalog` 和 `write_proposals`。打开库必须走 Phase 11 的 `SqliteConnector`。`--out` 必填，默认不许写成 `models/`，避免候选文件盖住已审 pack。写出的对象全部 `status: candidate`。`sample_rows`、`max_distinct_labels` 仍从 `config.ontology_profile` 读，0 或越界仍拒绝。

**promote。** 调用已有的 `promote_candidate`。没有 `--reviewer` 或评审人是空串：退出码非 0，文件不改。只有带了 `--cardinality` 才改基数；不带则保持文件里的原基数。写入 `metadata.reviewed_by`。

**validate。** 只读 pack，不查业务库，不升格。失败（退出码非 0，并打印文件路径和原因）的条件：

- `kind` 不是加载器认识的类型，或缺少 `spec`。
- `status` 不是 `candidate` 或 `known`。
- 一条边已经是 `known`，基数是 `one_to_many` 或带 `fanout_warning`，并且既没有 role 过滤也没有 `current_filter`。这种边升格后聚合仍会 `fanout_risk`，不允许放进运行包。
- `candidate` 的 1:N 允许存在（检索可以用，聚合本来就会拒绝）。
- 引用对不上。只读 `catalog.json`，不打开业务库。指标的 `spec.model`、边的 `spec.from` / `spec.to`、维的 `spec.field`，取出其中的 `系统.表`，必须是这份目录里的表。组合指标的 `numerator`、`denominator`、`minuend`、`subtrahend` 必须是本 pack 里的指标 id。不要求每张被引用的表都另有一份 `entity_set`：当前夹具里 `sales.refunds`、`contracts.contract_version` 有指标、没有独立实体文件，这种要通过。实体文件本身的 `canonical_key` 也要能对上目录里的表。

**Makefile。** 在 Phase 12 的 `make test` 之外，加上 `make validate` 和 `make profile`。这两条只转调上面的 CLI，不另写一套逻辑。`profile` 的 `--out` 没有安全默认值，目标里必须把输出目录写清楚，不能指向 `models/`。

**本阶段不做。** 不扫 MySQL（等 Phase 16 的 Connector 能读列之后，再给 `profile` 加引擎）。不在 HTTP 里加审阅接口。不自动把候选改成 `known`。

**完成标准。**

- 测试直接调用 CLI 入口（不必手敲终端）：`profile` 只写出 candidate，且不修改 `--out` 以外的文件；缺 reviewer 的 `promote` 失败；临时造的 known 1:N 且无 role/current，`validate` 失败；现有 `order_to_rep`（known、`many_to_one`）通过。
- 引用：现有 pack 加对应 `catalog.json` 时 `validate` 通过。临时把指标 `spec.model` 改成目录里没有的表，或把组合指标的 `numerator` 改成不存在的 id，`validate` 失败并打印该文件。
- 问句测试仍全绿。

### Phase 14 — CI（已完成）

**目的。** 每次 push / PR 在没有 key、没有 MySQL 的情况下跑完测试，并挡住把密钥写进配置或 pack。

**文件。** `.github/workflows/test.yml`。触发：`push` 和 `pull_request`。步骤：装 `pip install -e ".[dev]"`，然后 `python -m pytest`。不启数据库服务，不设 API key。从 PyPI 装依赖是允许的；测试进程自己不访问外网。

**密钥扫描放进 pytest，这样本机和 CI 同一条。** 扫 `config/default.json` 和 `models/**/*.yaml`。下面算失败：

- 出现 `BEGIN PRIVATE KEY`、`AKIA` 这类私钥或云厂商密钥前缀。
- JSON / YAML 里名为 `api_key`、`apikey`、`secret`、`password` 的字段，值不是空，也不是「只含大写字母、数字、下划线」的环境变量名。

不要误伤编号。本体里的 `SK-` 正则和样例 `SK-0001` 是业务编号，扫描必须放过。

**`.gitignore` 增加 `config/local.json`。** 本阶段还没有模型客户端，但先挡住有人把 key 文件提交进来。

**本阶段不做。** 不建会调用大模型的 workflow。那个手动 workflow 和客户端一起在 Phase 15 加，而且失败不挡住合并。不在 CI 里装 MySQL。

**完成标准。** 仓库里能看到 workflow；本地 pytest 含扫描测试，放一个临时密钥样例会失败，`SK-0001` 不会失败；`config/local.json` 被忽略。全套测试绿色。

### Phase 15 — 在线模型（对着现有 SQLite 夹具）

**目的。** 模型开始选下一步工具，并填写认证名字。计划仍由 `PlanGenerator` 沿对象图生成，SQL 仍由渲染器生成。CI 不打真实 API。

**配置（`config/default.json` 的 `model`）。** 缺字段要启动失败，数值要有上界。

- `enabled`：默认 `false`。false 时走今天的固定工具顺序，现有测试不访问网络。
- `provider`：先只做 OpenAI 兼容的 `chat/completions`。
- `base_url`、`name`、`timeout_seconds`、`max_tokens`。
- `api_key_env`：只写环境变量名，默认名 `DATA_AGENT_API_KEY`。值从环境变量读。`config/local.json` 可以在本机把 `enabled` 设为 true，也可以只给开发用，但 key 本身仍只放环境变量，不写进这个文件。

`enabled` 为 true 且环境变量里没有 key：本轮直接失败，原因 `model_api_key_missing`。不要悄悄退回词法路径，免得本机以为模型在答题。

**模型允许做的两件事。**

1. 从已注册工具里选下一个名字。名单就是现在这七个：`route`、`search_systems`、`discover_schema`、`locate_value`、`ask_user`、`submit_semantic_query`、`execute_plan`。返回 `run_sql` 或未注册的名字：停止，原因结构化，不执行，也不换一个工具自动重试。
2. 调用 `submit_semantic_query` 时，参数必须能被 `SemanticRequest.from_json` 接受。带 `joins`、`sql`、`field_id`、`field_ids`、`query_mode`、`metrics`、`filters`、`relationship_id`、`model_id` 的，拒绝且不执行。

本阶段给 `SemanticRequest` 增加一个可选字段 `system_id`。它只能是目录里的系统 id。未知 id 拒绝。它和该指标事实表所属系统不一致时，原因 `system_mismatch`，不查库。不填则仍按现在的检索给事实表。模型看不见物理列，也不能提交 JOIN。

**和规划器怎么接。** 今天 `_tool_submit` 只把问句交给 `planner.plan`，规划器内部重新做词法槽位，Agent 观察到的系统列表没有进规划。改成：

- `enabled` 为 false：`plan(question)` 与现在完全一致。
- `enabled` 为 true：模型给出的 `SemanticRequest` 传入 `plan`。其中的 `metric_id`、`dimension_ids`、时间桶、比较、`IN`、`top_n`、实体字面量、`system_id` 覆盖词法抽取，词法不得把它们改掉。澄清、粒度、币种、扇出、`PlanGenerator.joins_to` 仍在规划器里。模型不产出 `QueryPlan`。
- 指标 id 不在本体里：拒绝，不执行。
- 闲聊和写操作即使模型接着要求 `execute_plan`，也不查库（与 Phase 8 相同）。
- 香港这类澄清仍 `ask_user` 挂起；模型不得在同一轮里执行。
- 澄清恢复不由模型重填。会话里记下第一轮已经收下的 `SemanticRequest`。`resume` 只把用户回答交给现有的 `QueryPlanner._resume`：匹配选项后写入 `resolved_choices`，再用这份请求重新规划、校验、能执行才执行。模型第二轮不必再调用 `submit_semantic_query`。若它又调用了，没带上的 `metric_id`、`dimension_ids`、时间桶、比较、`IN`、`top_n`、实体字面量、`system_id` 保持第一轮的值，不能用空值把它们清掉；新带上的字段仍走同一套校验（未知 id、`system_mismatch`、禁止键）。
- `fanout_risk` 不执行，也不让模型再提交一条带 `relationship_id` 的请求。
- `max_steps`、`max_retries`、`max_result_rows` 继续有效。模型返回自然语言而不是工具调用：停止，原因 `model_output_rejected`，不自动再问一次然后执行。

客户端放在新模块里，用标准库发 HTTP，不引入会在导入时联网的 SDK。假模型实现同一接口，测试注入它，不读 `base_url`。

**CI。** 默认 `enabled: false`，假模型测试进普通 pytest。另加 `.github/workflows/model.yml`，只在手动 `workflow_dispatch` 时跑，不作为 PR 必须通过的检查。它使用仓库密钥里的环境变量，不把 key 写进日志。

**本阶段不做。** 不接 MySQL，不导入 `rms` / BIRD，不把 `search_systems` 的结果在模型不知情时写进规划器。同比 / 环比 / 窗口不加。

**完成标准。**

- `enabled: false` 时，Q001 的工具轨迹、`你好`、`删掉合同`、香港先澄清再答「买方」、`max_steps` 过小会在执行前停止，这些与 Phase 8 一致。
- 假模型：给出合法的 `signed_contract_amount` 请求则执行；给出 `run_sql`、`joins` 或未知指标则不执行；`system_id` 与指标所属系统不符则 `system_mismatch`。
- 假模型第一轮提交了指标和时间并触发香港澄清；第二轮只恢复「买方」、不再提交这些字段。执行计划里仍有原来的指标和时间。第二轮若改传一个对不上的 `system_id`，结果是 `system_mismatch`，不查库。
- 全套测试不需要 API key，不访问外网。本文件写明假模型覆盖了哪些边界。

### Phase 16 — MySQL Connector，以及 `rms` / `bird_*` 共存

**目的。** 模型已经能在 SQLite 夹具上选工具之后，再证明第二套引擎只加 Connector，第二个库只加 pack 和连接配置。评的是选库、选表、该问时反问、`rms` 上原有问法的决策不变。BIRD 金 SQL 字符串不是通过条件。

**MySQL Connector。**

- `pyproject.toml` 增加可选依赖（例如 PyMySQL）。默认安装和 Phase 14 的 CI 不装它，也不起 MySQL。
- 目录里的系统增加 `engine`：`sqlite` 或 `mysql`。`sqlite` 仍要 `database_file`，且路径留在夹具根内。`mysql` 要 `host`、`port`、`database`、`user`、`password_env`。密码只从该环境变量读。catalog 和 pack 里出现密码原文则拒绝加载。
- 工厂按 `engine` 选类。`engine=mysql` 但没装驱动：明确报错，禁止退回 SQLite。
- 连接后执行会话级只读（`SET SESSION TRANSACTION READ ONLY`）。只接受 `SELECT`。不接受 `PRAGMA`（那是 SQLite 的）。
- 渲染器按引擎选引号：SQLite 双引号，MySQL 反引号。`config.query_plan.time_bucket_sql` 改成按引擎分两套模板；SQLite 那套必须渲染出与现在相同的 `strftime` 表达式，已有执行测试的 SQL 形状不变。模板仍在配置里，不写死在业务代码里。
- 编号定位走同一个工厂。跨引擎禁止出现在同一条 SQL 里。要对齐两个系统，仍是两次语义请求再在内存里对结果（Phase 5 的做法）。

**目录和 pack。** 物理目录不手写。SQLite 已经由 `cli catalog` 生成。本阶段给 MySQL Connector 补上 `information_schema` 的表、列、主键、外键之后，同一条命令生成 MySQL 系统的目录。人审 `profile` 起草的候选 YAML，确认正式口径并补业务别名。`models/rms/` 用 SQLite Connector。`models/bird_<库名>/` 用 MySQL。导入时在本文件写来源：`rms` 来自旧招聘工作 `Hoiikk/umodel-agent-platform`，`bird_*` 来自 BIRD 的 `bird-mini-dev`。整份 BIRD 数据不进 Git。`profile` 扩展为：MySQL 的列和外键也经 Connector 读取，产出仍全部是 `candidate`。没有只读账号或库文件时，不虚构一份数据然后宣称大考通过；本文件记下缺什么，阶段停在这里。

**评测断言（对假模型或已启用的模型都一样）。**

- 招聘问法选中 `rms`，BIRD 问法选中对应的 `bird_*`，不串库。
- 黄金表出现在该库检索的 Top-5 里；角色或口径不清时澄清。
- 计划生成器表达不了的题：`refuse` 或 `unmatched_constraint`，计入覆盖，不算 Agent 失败。
- 把 `rms` 与 `bird_*` 和现有夹具放在同一个模型目录后，现有 Q001、Q018、香港澄清的决策与不加这些包时相同。
- 一条测试证明：新增第二个 MySQL 系统只增加目录里的系统条目和 pack，不新增 Python 模块。用假 MySQL Connector 即可，CI 不必连真库。真库执行另有一条，没有环境变量时跳过，不让 Phase 14 的必过检查依赖 MySQL。

**本阶段不做。** 不把金 SQL 当断言。不在一条 SQL 里连接 SQLite 和 MySQL。不在这一阶段做 HTTP 和审计。

### Phase 17 — HTTP 服务

**目的。** 进程外面能提交问句、接着回答澄清、取回计划和结果。多个 worker 共用一份会话库。

**依赖。** 不引入 Web 框架。用标准库 WSGI，测试直接调用应用对象，不要求先占一个端口。

**路由。**

- `POST /ask`：正文有 `question`，可选 `session_id`。返回 `decision`、`reason`、`plan`、`execution`（结果行允许出现在这次响应里）、`session_id`。
- `POST /resume`：`session_id` 加用户的澄清回答。合并进原会话再继续。没有这轮挂起的澄清则拒绝，不查库。
- `GET /health`：进程能读配置和会话库即成功，不查业务表。

**会话。** `config.http` 写会话库路径和 `session_ttl_seconds`（必须为正整数）。表存在一个 SQLite 文件里：会话 id、`SessionState` 的 JSON、更新时间、过期时间。这不是进程内字典。过期后再 `resume`：会话标为关闭，不规划、不执行。两个应用实例指向同一个文件时，一个实例挂起的香港问题，另一个实例用「买方」可以继续并执行。

打开这个会话文件时执行 `PRAGMA journal_mode=WAL`，并把 `PRAGMA busy_timeout` 设为 `config.sqlite.busy_timeout_ms`。这样两个 worker 同时读、写同一行时会等待，而不是抛出 `database is locked`。这个文件要能写入，不能走 Phase 11 那个只读业务 Connector（那里开了 `query_only`，并且只接受 `SELECT` / `PRAGMA` 读）。

**本阶段不做。** 不在 HTTP 里审 YAML。不写审计文件（Phase 18）。不把结果行写进会话库。身份先只做一个可选的调用方名字，供下一阶段审计使用；没有完整登录。

**完成标准。** 测试覆盖：问数返回计划；香港先澄清、resume 后才有 `execution`；过期会话不查库；健康检查不打开业务库；响应可以有结果行。会话库的 `journal_mode` 是 `wal`。全套测试仍不需要 API key（`model.enabled` 仍默认 false）。

### Phase 18 — 企业控制

**目的。** 在已经能通过 HTTP 问数的前提下，补上审计、预算、取消、模式漂移、行/列权限。仍不让模型写 SQL。

**审计。** 配置写 JSONL 路径。每条记录：调用方、时间、语义请求、计划编号、行数、列名。不记录 key、连接串、SQL 文本、参数、结果行。结果行只留在当次 HTTP 响应里。测试用临时文件：响应里有行，审计行里没有这些单元格，也没有 `DATA_AGENT_API_KEY` 的值。日志路径进 `.gitignore` 的运行目录，不把审计文件提交进库。

**预算。** `config.budget` 写单轮最大查询次数和最大返回行数（可与现有 `agent.max_steps`、`max_result_rows` 对齐，但数值以这份配置为准）。超出后停止，原因 `budget_exhausted`，不再执行。改配置即可让同一问句从执行变成停止，并有测试。

**取消。** 工具与工具之间检查会话上的取消标记。标记在 `submit` 之后、`execute` 之前被置上时，不执行。HTTP 层提供取消这一个会话的入口。取消标记是会话表上的一列，读和写都用 Phase 17 已经打开的 WAL 和 `busy_timeout`。一个 worker 正在读这行、另一个 worker 写入取消时，写入应当等到超时之内成功，而不是 `database is locked`。

**模式漂移。** 执行前用 Connector 读真实列（SQLite 用 `PRAGMA table_info`，MySQL 用只读元数据查询），与目录里的列对比。缺列或类型对不上计划要用的列：原因 `schema_drift`，不执行这条计划。目录与库一致时，行为与现在相同。

**行/列权限。** 放在配置或 pack，按系统列出不可返回的列，以及必须加上的认证过滤（沿用已有口径过滤的形式，不接受一段 SQL）。被禁的列不是分组维度时，执行器从 SELECT 和返回列里去掉它。它恰好是当前查询的分组维度时，不能只删 SELECT、留下 GROUP BY；直接拒绝，原因 `permission_denied`，不执行。测试：禁掉一个非分组列后结果不含该列，拿掉策略后该列回来；禁掉「按销售代表统计」里的销售代表列时得到 `permission_denied`。两种情况都不改 Python。没有策略时，结果与现在一致。

**本阶段不做。** 不实现完整账号体系和登录页。不把审计扩展成记录结果明细。同比、环比、窗口仍不在这里做。

**完成标准。** 上述五条各有失败和通过的测试。Phase 14 的密钥扫描仍通过。`python -m pytest` 全绿后，在本文件把「没有生产权限、审计、预算」改为已具备的范围，并写明还没有登录系统。
