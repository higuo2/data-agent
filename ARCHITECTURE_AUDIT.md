# 企业级智能问数 Data Agent 深度架构审计报告

> 审计范围：`src/enterprise_data_agent/`（共 7,473 行）、`config/default.json`、`models/`、`tests/`（共 327 个测试）  
> 审计模式：只读摸底（未修改任何业务代码、配置、模型包或 `progress.md`）  
> 行号基线：commit `c2c4bbd`（2026-12-10）；P0 重构落地后行号即漂移，引用前请按新基线重核  
> 文档定位：一次性架构审计快照，不持续维护；待办取舍与项目进度以 `progress.md` 为准（`AGENTS.md` 单一状态记录要求）

---

## 一、全局架构认知与边界确认

### 1. 系统核心主链路与分层结构

```text
[离线准备]  SQLite (sqlite_master / PRAGMA / 抽样)
              │  cli catalog / profile (仅产出 status: candidate)
              ▼
            catalog.json + models/<domain>/*.yaml (人审 promote -> status: known)
              │
              ▼
[运行时依赖分层]  agent/ ──▶ plan/ ──▶ retrieve/ ──▶ catalog/ ──▶ connector.py (唯一 sqlite3.connect 入口)

[问句主链路]
  用户问句
    │
    ▼
  DataAgent.run() [agent/agent.py]
    ├─ pending_clarification? ──Yes──▶ _run_resume() ──▶ ask_user + submit_semantic_query
    ├─ model.enabled=false ──────────▶ _run_new(): route ─▶ search_systems ─▶ discover_schema ─▶ locate_value ─▶ submit_semantic_query ─▶ execute_plan
    └─ model.enabled=true  ──────────▶ _run_model(): LLM 从 7 个已注册工具中选步并提交 SemanticRequest
                                         │ (禁止 run_sql；禁止 joins/sql/field_id 等物理键)
                                         ▼
  QueryPlanner.plan() [plan/planner.py]
    ├─ 预检/路由: Preflight.inspect() [IntentRouter + SemanticRetriever + ExactEntityLinker + AmbiguityDetector]
    ├─ 语义请求 & 槽位化: _slots_from_request() / _proposal() + 会话澄清合并
    ├─ 规划器编译: PlanGenerator.joins_to() [ObjectGraph 沿 status:known 边 BFS] ─▶ QueryPlan
    └─ 校验器: QueryPlanValidator.validate() [重算源/字段/口径/粒度/1:N扇出/币种/时间/预算]
         │
         ▼ (executable=True 时由 execute_plan 触发)
  QueryExecutor.execute() [plan/executor.py]
    └─ SqlRenderer.render() (标识符白名单 + 参数绑定) ─▶ SqliteConnector (mode=ro + PRAGMA query_only=ON)
```

### 2. 核心数据流与架构红线总结（10 句以内）

1. 本系统以纯 Python Harness（`DataAgent`）驱动 7 个已注册只读工具，在关闭模型时按固定流水线运行、开启模型时由 LLM 逐步决策并提交不含物理路径的 `SemanticRequest`。
2. 语义请求经 `QueryPlanner` 映射为面向业务实体的计划，多表关联只能由 `PlanGenerator`（`ObjectGraph`）沿 `status: known` 的认证边做有界 BFS 生成，严禁 LLM 自选 `joins`、物理列名或作者式 SQL。
3. 所有计划在执行前必须经 `QueryPlanValidator` 独立重算校验，强制守住防 `fanout_risk`（1:N 需认证 `role_filter` 或 `current_filter`、禁止 `fanout_warning` 入聚合）、防跨币种混加、防跨库 JOIN 与预算上限等物理安全不变式。
4. 最终由 `QueryExecutor` 通过 `SqlRenderer` 生成带白名单引号与参数绑定的只读 SQL，经全仓唯一允许调用 `sqlite3.connect` 的 `connector.py`（`mode=ro` + `PRAGMA query_only=ON`）安全取数，并在内存完成组合减除、规范实体映射与币种分组 Top-N。
5. 业务词表、短语规则、阈值、提示词与澄清模板全部外置在 `config/default.json` 与 `models/` YAML 包中，离线 `ontology_profile` 产出的 `candidate` 候选对象仅用于检索加分，未经人工 `promote` 不可用于聚合。
6. `tests/test_architecture_hygiene.py` 守护三条硬红线：严禁在 `src/` 与 `models/` 中硬编码数据实例（如 `SK-0001`、城市名）、严禁在 `src/` 中硬编码业务长问句短语、严禁在 `models/**/metric/*.yaml` 中删减过滤口径。
7. `tests/test_phase14.py` 守护密钥与配置红线（禁止明文 API key/私钥入库，`.gitignore` 隔离 `config/local.json` 与 `.env`），`tests/test_phase11.py` 守护问数路径 `sqlite3.connect` 仅限 `connector.py`。
8. 当前基线验证结果：`python -m pytest -q` 全量 **327 passed**（`327 tests collected`），所有架构卫生与安全测试全部通过。

---

## 二、四维深度架构自检

### 维度一：代码臃肿定位（Bloat & Hotspots）

#### 1. 核心源码行数 Top 5 文件（`src/enterprise_data_agent/` 总计 7,473 行）

前 5 个文件合计 **4,868 行**，占全库核心源码的 **65.1%**：

| 排名 | 文件路径 | 行数 | 占 `src/` 比例 | 核心问题 |
|---|---|---:|---:|---|
| 1 | `src/enterprise_data_agent/plan/planner.py` | 2,023 | 27.1% | 超级上帝文件，集会话状态机、双轨纠偏、5 种模式编译、DB 采样与比价后处理于一身 |
| 2 | `src/enterprise_data_agent/plan/queryplan.py` | 971 | 13.0% | 校验规则虽内聚，但与 `planner.py`/`executor.py` 存在多处结构解析与约束重复 |
| 3 | `src/enterprise_data_agent/agent/agent.py` | 699 | 9.4% | 主循环 `_run_model` 堆叠了过多补丁式恢复分支与结果标签修正 |
| 4 | `src/enterprise_data_agent/plan/executor.py` | 682 | 9.1% | 混杂 SQL 渲染、查询执行、规划期值域采样与跨源内存归并分析 |
| 5 | `src/enterprise_data_agent/plan/slots.py` | 493 | 6.6% | 与 `semantic.py` 形成平行的槽位模型，并承载复杂的正则切词取值抽取 |

#### 2. 超过 60 行的“巨无霸函数”清单（共 11 个）

| 行数 | 位置 | 函数名 | 职责过载说明 |
|---:|---|---|---|
| 172 | `src/enterprise_data_agent/plan/planner.py:858-1029` | `QueryPlanner._aggregate_plan` | 依次包办：扇出检查、指标字段与聚合校验、口径过滤、快照过滤、维/币种/过滤表路径拼接、实体过滤、比较/IN 注入、时间窗/分桶、币种策略、规范实体映射与 `canonical_filter` 回填、Top-N 与 `QueryPlan` 组装 |
| 132 | `src/enterprise_data_agent/agent/agent.py:191-322` | `DataAgent._run_model` | LLM 决策循环中混入：防重调拦截、禁止 `ask_user`、缺省 `question` 补齐、越权键终止 vs 格式错重试、无计划执行拦截、`unknown_value` 澄清喂回、`system_mismatch` 清字段记录、`retain_plan_reasons` 快照回滚、`refusal_feedback_once` 状态追踪 |
| 116 | `src/enterprise_data_agent/plan/planner.py:262-377` | `QueryPlanner._plan_question` | 同时承担：重置隐式实例状态、调用 `Preflight`、4 个词法早退分支（`fx`/`explore`/`definition`/`_paired_metrics`）、实体过滤、双轨槽位转化、3 类澄清触发、`_build` 编译与 `_emit` 执行 |
| 91 | `src/enterprise_data_agent/plan/executor.py:509-599` | `QueryExecutor._apply_mapping` | 集映射表元数据校验、有效映射 SQL 查询、多对一扇出检测、内存 GroupBy 合并、`canonical_filter` 过滤、排序、分币种 Top-N 与 `_relabel` 名称回填于一体 |
| 75 | `src/enterprise_data_agent/plan/planner.py:1348-1422` | `QueryPlanner._point_lookup_plan` | 混杂单实体校核、映射表 `validity` 与 `label` 构造、点查 `QueryPlan` 构建以及 `master_detail` 从表子计划升级 |
| 71 | `src/enterprise_data_agent/plan/planner.py:1872-1942` | `QueryPlanner._paired_metrics` | 在规划器内部绕开单计划模型，独立执行：词法双指标识别、词法维度剥离、循环调用 `_build` + `validator.validate` + `executor.execute` + `build_comparison` |
| 64 | `src/enterprise_data_agent/plan/planner.py:734-797` | `QueryPlanner._row_sample_plan` | 混杂候选表裁决、`comparisons` 借用求和指标、"最近"时间排序、口径过滤注入与 `row_sample` 计划构建 |
| 64 | `src/enterprise_data_agent/plan/planner.py:1251-1314` | `QueryPlanner._identity_lookup_plan` | 与 `_point_lookup_plan` 高度重叠地构造映射表 `IN` 点查、`validity` 窗口与 `label` 关联配置 |
| 63 | `src/enterprise_data_agent/plan/planner.py:527-589` | `QueryPlanner._build` | 串联 `list_phrases`、`count_phrases` 顶替、ngram 模糊护栏、模型丢指标阻断、`dimension_value` 一次性消费与点查回退 |
| 62 | `src/enterprise_data_agent/plan/queryplan.py:470-531` | `QueryPlanValidator._validate_detail` | 递归校验子计划、扫描关系表匹配认证主从边、校验主从等值键值一致性 |
| 61 | `src/enterprise_data_agent/plan/planner.py:1443-1503` | `QueryPlanner._detail_sub_plan` | 扫描关系别名、歧义判断、系统匹配与 `row_sample` 子计划组装 |

*(注：`retrieve/retrieval.py:115-174` 的 `SemanticRetriever.search` 恰好 60 行，处于临界线。)*

#### 3. 承担超过 2 种以上职责的文件清单

1. **`src/enterprise_data_agent/plan/planner.py`（6 种职责）**：
   - 会话与澄清状态机（`plan`、` _resume`、`_clarification_satisfied`、`_metric_guidance`）；
   - 双轨槽位转换与词法复核（`_proposal`、`_slots_from_request`、`_model_metric_ids`、`_grounded_dimension_ids`、`_model_in_values`）；
   - 5 种查询模式计划编译（`_aggregate_plan`、`_composite_plan`、`_point_lookup_plan`、`_row_sample_plan`、`_identity_lookup_plan`）；
   - 编译期直接触发数据库 I/O 与执行（`_emit` L392、`_paired_metrics` L1905 调 `executor.execute`；`_dimension_value_clarification` L1122、`_unknown_value_clarification` L1215 调 `executor.lookup_values`）；
   - 多结果对比分析与告诫文案格式化（`build_comparison` L105-147、`_emit` L393-411）；
   - 结果 DTO 序列化（`PlanningResult.to_json` L62-102）。
2. **`src/enterprise_data_agent/plan/executor.py`（4 种职责）**：
   - SQL 方言渲染（`SqlRenderer` L109-342）；
   - 校验门禁与只读查询执行（`execute`、`_probe_unique_key`、`_execute_composite`、`_execute_master_detail`）；
   - 供规划期澄清使用的列值采样（`lookup_values` L399-440）；
   - 执行后内存分析引擎：结果集相减/相除（`_combine_metric_rows`）、跨源实体合并与重标（`_apply_mapping`、`_relabel`、`_attach_label`）、分币种排序截断（`_top_n_per_currency`）。
3. **`src/enterprise_data_agent/agent/agent.py`（4 种职责）**：
   - 工具注册与适配器封装（`_bind_tools`、`_tool_*` L524-699）；
   - 固定顺序编排与恢复流程（`_run_new`、`_run_resume`、`_after_plan`、`_after_execute`）；
   - LLM 纠错恢复状态机（`_run_model`、`_reject_tool`、`_retry_model_clarification`、`_refusal_feedback_once`、`_record_mismatch`、`retain_plan_reasons`）；
   - 展示层后处理与 NLG 润色（`_postprocess` 行截断、`_polish_guidance` 调 `model.phrase`、`_finish` 标签修正）。
4. **`src/enterprise_data_agent/catalog/umodel.py`（3 种职责）**：
   - UModel YAML Pack 加载与本体列表合并（`load_pack`、`merge_ontology`）；
   - 旧版 JSON 到 YAML 的离线迁移导出器（`export_missing` L90-161，内含旧迁移前缀 `("SK-", "PTY-", "FIN-", "INV", "C\\d", "O\\d")` L128）；
   - 对象键规范化（`_to_ontology_item`、`_item_key`）。
5. **`src/enterprise_data_agent/cli.py`（3 种职责）**：
   - CLI 参数解析与命令分发（`main` L14-44）；
   - 业务包语义与结构合法性校验引擎（`validate_pack` L104-150、`_unsafe_known_link` L153-166——核心模型校验逻辑滞留在 CLI 层而非 `catalog/`）；
   - 目录表索引读取（`_catalog_tables` L190-199）。
6. **`src/enterprise_data_agent/catalog/ontology_profile.py`（3 种职责）**：
   - 从 SQLite 元数据反推 `catalog.json`（`catalog_from_sqlite` L15-73）；
   - 数据抽样与候选 YAML 生成（`profile_catalog` L76-119）；
   - 人审升格与文件落盘（`write_proposals`、`promote_candidate` L122-164）。

---

### 维度二：过度防御与“双轨大脑”冲突（Over-Defensiveness & Dual-Track Friction）

在 `model.enabled = true` 模式下，LLM 已经通过 `discover_schema` 获取了真实英文 `metric_id` 与 `dimension_ids`，并构造了结构化的 `SemanticRequest`。但当前调用链：

```text
DataAgent._run_model (agent.py:275)
  └─▶ DataAgent._tool_submit (agent.py:610)
        └─▶ QueryPlanner.plan (planner.py:214)
              └─▶ QueryPlanner._plan_question (planner.py:262)
                    ├─ [抢跑] 词法早退与 _paired_metrics (L283-320) ── 尚未读取 request 即拦截
                    └─▶ QueryPlanner._slots_from_request (planner.py:621)
                          ├─ _model_metric_ids (L671)         ── 用别名子串复核 LLM metric_id
                          ├─ _grounded_dimension_ids (L655)   ── 用别名子串删除 LLM dimension_ids
                          ├─ _merged_model_in_values (L646)   ── _model_in_values (L696) 删改后再拼词法 _in_values
                          └─ _time_bucket_grain (L629)        ── 完全丢弃 LLM 的 time_bucket_grain
```

#### 1. 词法子串/正则二次审查 LLM 结构化输出的防御函数全盘点

| 函数 / 代码段 | 位置 | 机制与副作用 | 实测导致的问题证据 |
|---|---|---|---|
| `_model_metric_ids` | `planner.py:671-694` | 对 LLM 提交的已认证 `metric_id`，用 `_best_alias_hit(question, aliases)` 做词法子串/子序列复核；未命中则丢弃该指标（设 `_model_metric_dropped` 阻断后续点查），或用词法 `_ranked_ids` 替代（另为 `count_phrases` 特判豁免 L686-690） | 问句换说法时（如“订单总额”对应 `booked_order_amount` 别名“已订金额”，见 `progress.md` L110 Q014），LLM 选对指标却被误删并拒为 `insufficient_evidence` |
| `_grounded_dimension_ids` | `planner.py:655-669` | 对 LLM 提交的 `dimension_ids`，逐个调用 `_best_alias_hit(question, aliases)`；只要模型选出的维度在问句里没有字面别名命中，即静默丢弃（`continue`） | 废掉 LLM 对同义/口语表达的维度映射能力（如“买家的城市”若缺“买家”别名会被静默丢维导致结果粒度错误） |
| `_model_in_values` & `_merged_model_in_values` | `planner.py:696-717`, `646-653` | `_model_in_values` 要求值长度 >=2 且原样出现在 `question` 子串中（否则丢弃并扫描歧义表/样本值）；`_merged_model_in_values` 再把结果与词法 `_in_values`（`slots.py:436-493`）合并 | 1) LLM 规范化取值（如 `"Hong Kong"`→`"香港"`）或单字符编码被误删；2) 词法 `_in_values` 在“总和”中误触连接词“和”抽出 `"每个"` 污染模型路径（`progress.md` L444 Q015），被迫不断在 `strip_tokens` 打补丁 |
| `_slots_from_request` 时间桶与约束覆盖 | `planner.py:625-640` | 第 629 行调用词法 `_time_bucket_grain(question)` 并直接赋给第 639 行 `time_bucket_grain`，**完全忽略 `request.time_bucket_grain`**；第 637-638 行全盘继承词法 `extracted_constraints`/`unmatched_constraints`，grain 冲突在第 639 行单独判（`None if conflict`） | LLM 结构化输出 `time_bucket_grain="month"` 在无配置短语的问句中失效；词法正则与模型判断打架 |
| `_time_window` 词形正则审查 | `planner.py:1831-1870` | 虽接受 `request.time_phrases`，但仍强行过 `matched_time_phrases`（仅认 `去年/今年/\d{4}年`），解析不出即拒 `time_policy_required` | LLM 将时间规范化为 ISO 日期 `"2025-12-31"` 填入 `time_phrases` 时被直接拒绝（`progress.md` L131 Q021） |
| `_paired_metrics` 词法抢跑 | `planner.py:318-320, 1872-1942` | 在 `_slots_from_request` 之前运行，只看 `question` 的 `_partition_hits` 与 `extract_slots`，忽略 LLM 传入的 `metric_id` / `dimension_ids` / `in_values` | 当问句含双指标别名时，即使用户通过提示词要求 LLM 分两次提交单指标请求，第一次提交就被抢跑全编，且曾因 `_active_request` 触发 Q038 死循环（`progress.md` L119-122） |
| `_build` 词法模式劫持 | `planner.py:536, 552, 577` | `list_phrases`（“查找”）、`count_phrases`（`_count_substitute`）、`_wants_row_sample`（“列出”）直接根据问句关键词改写或替换 LLM 的 `metric_id` | 即使 `slots.source == "model"`，只要问句带特定动词，就会把已选聚合指标强行改道或要求计数顶替 |
| `_clarification_satisfied` & `_disambiguating_term_present` | `planner.py:467-525` | 若命中古典 `ambiguity_cases`，即使 LLM 提交了明确 `metric_id` 或 `dimension_id`，仍要求 `question` 字面包含 `disambiguating_terms` 或已通过 `SessionState` 用户回答 | 对 **角色歧义**（`buyer_city` vs `seller_city`）属于合理防猜；但与 `AmbiguityDetector`（`retrieve/ambiguity.py`）形成双层重复检测 |
| `_slots_from_request` docstring 自相矛盾 | `planner.py:621-623` | docstring 自称「模型提交的字段直接成为槽位，不再用词法补指标或时间」，同函数 L629/L639 却用词法 grain 覆盖模型字段——实现与自己的契约打架，是双轨冲突最直接的证据 | 维护者按 docstring 推理会误判模型路径行为（以为词法已退场），改造时容易漏判 |

#### 2. 清晰界定：物理安全不变式（必须保留） vs 过度防御（应移除或改造）

| 分类 | 具体规则 / 校验项 | 所在位置 | 处理结论 |
|---|---|---|---|
| **必须保留的物理安全不变式** | 1. **禁止模型写 SQL 与物理路径**：封禁 `run_sql`、拦截 `joins`/`sql`/`field_id`/`metrics`/`filters` | `tools.py:7,27,38`、`semantic.py:11-19` | **绝对保留**（`AGENTS.md` 核心红线） |
| **必须保留的物理安全不变式** | 2. **图可达性与防 JOIN 扇出**：仅沿 `status: known` 边 BFS；`fanout_warning` 禁入聚合；1:N 须有认证 `role_filter` 或 `current_filter`；`unique_key` 运行时唯一性探针 | `plan_gen.py:108-161`、`queryplan.py:599-717`、`executor.py:445-455`、`planner.py:870`（`_named_parent_fanout`） | **绝对保留**（防止聚合指标静默翻倍） |
| **必须保留的物理安全不变式** | 3. **防跨币种混加与多币种策略**：金额聚合在含 `currency` 列的表上强制 `group_by_currency` 或 `single_currency`；跨币种禁止直接比大小或混合 Top-N | `queryplan.py:869-911`、`executor.py:602-616`、`planner.py:124-147` | **绝对保留** |
| **必须保留的物理安全不变式** | 4. **目录 ID 合法性、指标认证与口径保护**：ID 必须存在于 `Catalog`/Ontology、`status != candidate`、数值类型匹配、粒度一致、保留 YAML 内嵌 `filters`、不跨系统 JOIN | `queryplan.py:533-597, 938-962`、`planner.py:549-550` | **绝对保留** |
| **必须保留的物理安全不变式** | 5. **歧义不静默代选 & 未知取值不静默查 0 行 & 未建模约束阻断**：角色冲突必须反问（不准猜测）；`WHERE` 过滤值不在列取值域内须反馈/澄清；`unsupported_constraint_signals`（同比/环比/审批等）阻断 | `ambiguity.py:42-74`、`planner.py:477-480, 1207-1228`、`slots.py:138-142` | **保留内核，解除词法耦合**：只做值域存在性/歧义冲突校验，不强迫字面子串一致 |
| **应移除的过度防御（双轨冲突源）** | 1. **`_model_metric_ids` / `_grounded_dimension_ids` 的字面别名复核** | `planner.py:655-694` | **移除或降级为仅记录诊断分**：LLM 给出认证 ID 即可信，安全性由 `QueryPlanValidator` + `_named_parent_fanout` + 口径歧义门保障，无需再用子串匹配“废掉”语义泛化 |
| **应移除的过度防御（双轨冲突源）** | 2. **`_model_in_values` 字面裁剪与 `_merged_model_in_values` 词法并集** | `planner.py:646-653, 696-717` | **在模型路径下移除词法 `_in_values` 强行合并**：直接用库列存在性校验（`lookup_values`）把关真实取值，而非用 `question` 子串去剪裁 LLM 输出 |
| **应移除的过度防御（双轨冲突源）** | 3. **`_slots_from_request` 忽略 `request.time_bucket_grain` 及死板时间正则** | `planner.py:629, 639, 1841` | **修复**：`model` 路径优先采用 `request.time_bucket_grain`，扩展 `_time_window` 接收规范化年份/日期对象而非逼迫 LLM 说黑话 |
| **应移除的过度防御（双轨冲突源）** | 4. **`_paired_metrics` 与 `_build` 动词关键词在模型路径的抢跑覆盖** | `planner.py:318, 536, 552, 577` | **分离路径**：模型路径完全以 `SemanticRequest` 语义为准，不再让问句里的 `"查找"/"多少份"` 覆盖 LLM 明确提交的认证 `metric_id` |

---

### 维度三：过度设计（Over-Engineering & Patch-itis）

#### 1. “打补丁式”局部特判与功能高度重合的辅助函数

1. **同一概念多份平行实现（Copy-Paste 演化痕迹）**：
   - **双份槽位/请求契约**：`slots.py` 的 `SlotProposal`（`_FORBIDDEN_SLOT_KEYS`、`_string_tuple`、`_comparison_tuple`）与 `semantic.py` 的 `SemanticRequest`（`_FORBIDDEN`、`_string_tuple`、`_comparison_tuple`、`_top_n`）几乎镜像重复，迫使 `_plan_question` 在 L329 做 `SemanticRequest → SlotProposal`，又在 L353 做 `SlotProposal → SemanticRequest` 的来回倒腾。
   - **三份 `row_sample` 构建器**：`_row_sample_plan`（`planner.py:781-796`）、`_dimension_value_plan`（`planner.py:1160-1175`）、`_detail_sub_plan`（`planner.py:1483-1502`）各自硬拼相同的 `QueryPlan.from_json` 字典与币种兜底逻辑。
   - **两份高度重合的点查/映射构建器**：`_identity_lookup_plan`（`planner.py:1260-1314`）与 `_point_lookup_plan`（`planner.py:1366-1412`）重复了整段 24 行的 `validity` + `label` 解析字典逻辑。
   - **两份标签查询器 & 重复的规范实体查找**：`executor.py` 的 `_relabel`（L618-637）与 `_attach_label`（L653-678）都在拼相同的 `SELECT key, col FROM table WHERE key IN (...)`；`planner.py` 同时存在 `_canonical_entity`（L1230）和 `_canonical_entity_for_table`（L1745）。
   - **两份澄清选项构造器**：`ambiguity.py:76-90` (`_metric_option_labels`) 与 `planner.py:834-845` (`_metric_guidance`) 重复构建 `option_labels` 字典。
   - **四处分散的 `identifier_patterns` 表列解析**：`linking.py:54-65`、`retrieval.py:244-248`、`queryplan.py:430-435`、`planner.py:2017-2022` 各自重复 `if "." not in table: table = f"{system_id}.{table}"` 逻辑。
   - **四处散落的 `composition` 左右键映射**：`planner.py:35-42`、 `queryplan.py:349-351`、`executor.py:488-490`，且 `retrieval.py:231` 遗漏了 `"numerator"/"denominator"` 导致 `divide` 组合指标无法把分母/分子所属表计入表检索别名索引（潜伏缺陷）。
   - **三处重复的 `time_role` 列扫描**：`planner.py` 已定义了 `_time_role_fields`（L816-824），但 `_time_bucket`（L1578-1584）和 `_time_window`（L1856-1862）仍各重写了一遍完全相同的循环。
   - **三处重复的列采样 SQL**：`executor.lookup_values`（`executor.py:412`）、`preflight._sample_column`（`preflight.py:152`）、`ontology_profile._sampled_labels`（`ontology_profile.py:268`）各拼一遍 `SELECT DISTINCT "col" FROM "table" LIMIT ...`。

2. **绕过主干的快捷分支与“补丁层”**：
   - **问句表层分支**：`planner._plan_question` L283-320 为个别问法长出了 4 个早退捷径（`fx_phrases`、`explore_phrases`、`definition_phrases` 三段回退链、`_paired_metrics`）；`_build` L536-589 塞入 `list_phrases`、`count_phrases` 顶替、`dimension_value` 特判、`ngram` 特判与 `_model_metric_dropped` 拦截。
   - **Agent 补丁式错误恢复**：`agent.py` 的 `_run_model` L208-320 为了修复 live 评测中发现的单题波动，逐个叠加了 5 个状态补丁（`_unknown_value_retried`、`_refusal_feedback_used`、`last_refusal`、`_mismatch_rejected` 剥离、`retained_plan` 快照回滚），最后在 `_finish` L506-509 用一段 `if decision == "refused" and pending: decision = "clarify"` 兜底擦屁股。
   - **双份 `mapping_expired` 文案渲染**：`planner._emit`（L393-411）和 `agent._after_execute`（L448-456）各实现了一遍 `expired_mapping_caveat` 模板替换。

3. **分散的特殊配置**：
   - `config/default.json` 中的问句短语触发器散落在 4 个层级：`routing.*`（L22-78）、`query_plan.row_sample_*`（L103-104）、`planner.*_phrases`（L130-175）、`slot_filling.*`（L205-218）；澄清文案散落在 `ontology_profile.*_question`、`clarification.*`、`query_plan.metric_guidance_question`、`planner.fx_question` / `unknown_value_question` 四处。

#### 2. 统一元模型抽象的可行性评估

- **统一结果策略表（Clarification & Recovery Policy Table）**：当前 `clarify` 有 5 种离散生成入口（`Preflight.ambiguity`、`fx_policy`、`metric_guidance`、`unknown_value`、`dimension_value`），`refused` 恢复有 4 种离散逻辑（字段格式错、`system_mismatch`、`retain_plan_reasons`、`refusal_feedback_reasons`）。完全可以收敛为一个统一的 **状态迁移策略表**（`OutcomePolicy[reason_or_kind]`），声明式规定：`target_decision`（`clarify` / `refused` / `answer_with_caveat`）、`model_recoverable`（`bool`）、`max_retries_per_turn`、`clear_request_fields`、`retain_previous_plan`，彻底消灭 `_run_model` 与 `_finish` 中的 `if/elif` 补丁堆叠。
- **统一计划编译原语**：将 `QueryPlanner` 的 5 种模式（`aggregate`、`composite`、`point_lookup`、`row_sample`、`master_detail`）抽象为统一的 `QueryPlanBuilder` 原语，特别是 `row_sample` 与 `point_lookup`（含 `validity`/`label`）各自收敛为单一构造函数；`paired_metrics` 退化为多语义请求（`list[SemanticRequest]`）的批处理，不再单独复制整套编译+执行链路。

---

### 维度四：状态耦合与副作用（State Coupling & Side Effects）

#### 1. 跨函数传递的隐式实例状态清单

| 类与属性 | 定义/重置点 | 隐式读写调用链与风险 |
|---|---|---|
| `QueryPlanner._active_request` | `planner.py:211`（初始化）、`L275`（`_plan_question` 开头重设） | `_plan_question` → `_paired_metrics` (`L1901`) / `_build` (`L571`) / `_row_sample_plan` (`L756`) / `_dimension_value_plan` (`L1154`) / `_detail_sub_plan` (`L1477`) → `_system_mismatch` (`L720`) 隐式读取 `self._active_request`。若未来调用路径绕过 `_plan_question`（如 `plan()` 在 `session.closed` L225 或 `_resume` L229-231 早退，或外部直接测试子方法），状态会残留；且不可重入/非线程安全。此前曾直接引发 live Q038 跨问毒化事故（`progress.md` L121） |
| `QueryPlanner._model_metric_dropped` | `planner.py:212`、`L271` | `_plan_question` → `_slots_from_request` (`L631`) 写入 → `_build` (`L579`) 隐式读取决定是否阻断点查。纯函数输入输出不透明，增加单测与状态推理成本 |
| `SqlRenderer._catalog` | `executor.py:121, 155, 231` | `render` / `_render_aggregate` / `uniqueness_sql` 把参数 `catalog` 存到 `self._catalog`，下游 `_build_where` (`L297`) 与 `_time_clauses` (`L319`) 忽略参数传递而偷读 `self._catalog`，破坏 `SqlRenderer` 无状态性 |
| `DataAgent` 10 个实例字段 | `agent.py:122-131`（`__init__`）、`L149-158`（`run`） | `_session`、`_compiled`、`_compiled_many`、`_pair_question`、`_table_refs`、`_unknown_value_retried`、`_refusal_feedback_used`、`_mismatch_rejected` 等全挂在 `DataAgent` 实例上。`_tool_discover_schema` 写 `_table_refs` 供 `_tool_locate_value` 读；`_tool_submit` 写 `_compiled`/`_compiled_many`/`_pair_question` 供 `_tool_execute` 读。`DataAgent` 无法并发复用，状态全靠 `run()` 手动清零维持 |
| `FakeModel.choices` | `model.py:126, 135` | `choose()` 直接 `pop(0)` 消费列表；单次异常或重试计数偏差会污染同实例后续状态 |

#### 2. 纯编译/初始化/规划阶段直接发起数据库 I/O 的调用点

| 调用时机 | 调用链与位置 | 实际执行的 SQL 与架构影响 |
|---|---|---|
| **对象初始化期 (`__init__`)** | `DataAgent.__init__` (`agent.py:119`) → `QueryPlanner.__init__` (`planner.py:202`) → `Preflight.__init__` (`preflight.py:32`) → `_concept_value_samples` (`preflight.py:103-157`) | 仅仅实例化 `DataAgent` 或 `QueryPlanner`，就会对所有多角色 `concept` 列打开 SQLite 并执行 `SELECT DISTINCT` 采样！且 `DataAgent` 自己建了一套 `router/retriever/linker`，`QueryPlanner.preflight` 又建了**第二套**重复组件 |
| **规划编译期 (`plan()` 每次调用)** | `QueryPlanner._plan_question` (`planner.py:276`) → `Preflight.inspect` (`preflight.py:51`) → `ExactEntityLinker.link` (`linking.py:72`) | 每次 `submit_semantic_query` 编译计划时都会重新全量检索表并执行 `SELECT COUNT(*)` 查库。在 `model.enabled=true` 时，Agent 此前已调用过 `discover_schema` 和 `locate_value`，此处产生**重复查库**与冗余 I/O |
| **规划编译期（未知值检查）** | `QueryPlanner._plan_question` (`planner.py:345`) → `_unknown_value_clarification` (`planner.py:1215`) → `QueryExecutor.lookup_values` (`executor.py:412, 431`) | 在“纯编译”阶段（`execute=False`）打开 SQLite 执行 `SELECT DISTINCT` 及 `SELECT 1 ... WHERE CAST(col AS TEXT) = ?` |
| **规划编译期（标签值澄清）** | `QueryPlanner._plan_question` (`planner.py:362`) → `_dimension_value_clarification` (`planner.py:1122`) → `QueryExecutor.lookup_values` (`executor.py:412`) | 在“纯编译”阶段（`execute=False`）打开 SQLite 执行 `SELECT DISTINCT` 采出选项列表 |
| **编译与执行混杂** | `QueryPlanner._emit` (`planner.py:392`)、`QueryPlanner._paired_metrics` (`planner.py:1905`) | 在 `execute=True` 分支中由规划器直接调用 `self.executor.execute(built)`，使 `QueryPlanner` 强依赖 `QueryExecutor` |

#### 3. `SessionState` 生命周期污染风险

1. **`semantic_request` 跨新问句永久残留（高危）**：
   - `QueryPlanner.plan()` (`planner.py:233-238`) 在处理新问题（`not session.pending_clarification`）时重置了 `original_question`、`answers`、`resolved_choices`、`partial_plan`，**唯独漏掉了重置 `session.semantic_request`！**
   - 当调用方传入一个已完成上轮问答的 `SessionState` 发起新问题时，`DataAgent._prepare_submit` (`agent.py:400-402`) 会执行 `SemanticRequest.from_json(stored).overlay(incoming)`，`_tool_submit` (`agent.py:608-609`) 也会回退读取 `self._session.semantic_request`——**上一轮问题的 `metric_id`、`system_id`、`dimension_ids`、`in_values` 会直接污染下一轮全新问句！**
2. **`_retry_model_clarification` 半吊子清理残留字段**：
   - `agent.py:389-391` 在模型塞入非法取值触发 `unknown_value` 澄清时，只清空了 `in_values` 和 `entity_values` 及 `pending_clarification`，但该次坏提交顺手写入 `semantic_request` 的其他字段（如误填的 `top_n`、`comparisons`、`dimension_ids`）仍残留在 `session.semantic_request` 中并通过 `overlay()` 延续到下一跳。
3. **`resolved_choices["dimension_value"]` 粘滞风险**：
   - `planner.py:582-588` 仅在 `_dimension_value_plan` 成功返回时 `pop("dimension_value")`。若澄清回答后因其他条件走入不同分支或返回 `None`，该一次性选择不会消费清除。
4. **`AgentResult.session` 共享可变引用与 `partial_plan` 残留**：
   - `agent.py:517-520` 直接把 `self._session` 引用放进 `AgentResult`，后续轮次修改 `SessionState` 会反向篡改历史 `AgentResult`；`_resume` (`planner.py:259`) 清除 `pending_clarification` 时未同步清除 `partial_plan`；且 `SessionState` 缺乏 `session_id` / `updated_at` / `schema_version`，尚不满足 Phase 17 持久化 SQLite 会话库要求。

---

## 三、重构路线图（P0 / P1 / P2）

> 原则：保持 **0 硬编码**、**0 删减指标口径**、**安全校验不变式 100% 等价**；每一步重构均以全量 327 测试 + `test_architecture_hygiene.py` + `tests/test_phase6.py::EXPECTED_BUCKET` 40 题行为矩阵作为回归门禁。

### P0：高危耦合解耦与双轨冲突消除（必须优先执行）

#### P0-1：清除隐式实例状态与 `SessionState` 跨问污染，剥离初始化/编译期隐式 I/O
- **具体方案**：
  1. 引入不可变 `PlanContext`（或显式函数参数）传递 `active_request`、`model_metric_dropped` 和 `preflight_evidence`，彻底删除 `QueryPlanner._active_request` 与 `QueryPlanner._model_metric_dropped`；在 `SqlRenderer` 中删除 `self._catalog`，将 `catalog` 显式传入 `_build_where` / `_time_clauses`。
  2. 引入单轮 `TurnState` 承载 `DataAgent.run()` 内的 `_compiled`、`_compiled_many`、`_table_refs`、`_mismatch_rejected` 等瞬时状态，使 `DataAgent` 无跨请求可变字段。
  3. 修复 `SessionState`：`QueryPlanner.plan()` 在非 `pending_clarification` 分支同步清零 `session.semantic_request`；`_resume()` 解决澄清时同步清理 `partial_plan`；`AgentResult` 保存 `SessionState` 深拷贝或不可变快照。
  4. **I/O 与重复组件剥离**：删除 `QueryPlanner` 中重复的 `Preflight`（或使 `DataAgent` 与 `QueryPlanner` 共享同一套检索/路由/链接实例）；`Preflight.__init__` 不再在构造函数中直接查库采样，改为显式懒加载或由独立 `ValueCatalog` 服务按需提供；在 `model.enabled=true` 且已执行过 `locate_value` 时复用已有 `entity_matches` 观察，避免 `submit_semantic_query` 重复扫描表与 `COUNT(*)`。将 `lookup_values` 显式收敛为前置校验服务接口，使核心 `compile_plan()` 成为纯内存无 I/O 函数。
- **预计代码削减**：净削减 **~110 – 160 行**（消除重复组件挂载、状态重置补丁与冗余 `self._catalog` 传递，少量新增 `PlanContext`/`TurnState` 定义）。
- **涉及文件**：`src/enterprise_data_agent/plan/planner.py`、`src/enterprise_data_agent/plan/executor.py`、`src/enterprise_data_agent/plan/slots.py`、`src/enterprise_data_agent/retrieve/preflight.py`、`src/enterprise_data_agent/agent/agent.py`。
- **回归保障**：重点运行 `tests/test_phase15.py`（特别是 `test_stale_system_id_does_not_leak_into_the_next_question`）、`tests/test_phase11.py`（`test_sqlite_connect_only_in_connector`、fake connector 注入测试）及新增“同 `SessionState` 连续两问不串 `semantic_request`”回归测试。

#### P0-2：消除“双轨大脑”冲突，统一 `SemanticRequest` 与 `SlotProposal`
- **具体方案**：
  1. 将 `slots.py` 的 `SlotProposal` 与 `semantic.py` 的 `SemanticRequest` 合并为单一 `SemanticRequest`（增加 `source: "lexical" | "model"` 元数据字段），删除重复的 `_FORBIDDEN`、`_string_tuple`、`_comparison_tuple`、`_top_n` 实现，消除 `SemanticRequest ↔ SlotProposal` 双向转换与 `_slots_from_request` 的信息丢失。
  2. **信任 LLM 语义，保留物理/安全验证**：
     - 对 `source="model"` 的请求，移除 `_model_metric_ids` 与 `_grounded_dimension_ids` 的字面别名子串剪枝（保留 `status != "candidate"`、目录存在性校验、`_named_parent_fanout` 扇出阻断与 `_disambiguating_term_present` 口径歧义门）。
     - 移除 `_model_in_values` 的问句字面裁剪及 `_merged_model_in_values` 对模型请求的词法 `AND/和` 强行合并，保留 `_unknown_value_clarification`（列值域真实性校验）与 `unsupported_constraint_signals`（未建模信号阻断）。
     - 在模型路径下尊重 `request.time_bucket_grain`，并在 `_time_window` 中允许规范化年份/日期表达（兼顾 `time_policy_required` 安全性）。
     - 将 `_paired_metrics` 与 `_build` 中的 `list_phrases`/`count_phrases` 词法抢跑限制在 `source="lexical"` 轨道，不再劫持模型明确提交的 `SemanticRequest`。
     - **防静默窄化见证（移除词法取值合并的前置条件，2026-12-10 复核补充）**：词法抽取的问句取值保留为「校验见证」——模型提交的 `in_values` 覆盖问句明写取值才放行；漏报（如并列比较少报一项）则澄清/拒绝，不再把词法取值并集注入计划。Q031 翻车机理正是模型少报「华南」时 `lookup_values` 无从校验、按 top-2 城市静默执行；没有见证就移除合并，静默窄化会更频繁。
     - **B13 闸替代形态（2026-12-10 复核补充）**：`_model_metric_ids` 移除后 `_model_metric_dropped` 与「丢下指标即证据不足」闸一并消失。需保留等价物：提交的认证指标与问句证据完全无涉（诊断分为零）时仍阻断点查/聚合——防线从「字面子串剪枝」改为「零证据即拒」，不能随机制删除静默放开。建议先降级为诊断分跑一轮 live 40 题对比再真删。
- **预计代码削减**：净削减 **~220 – 280 行**（合并 `SlotProposal` + 删除双轨审查与往返转换代码）。
- **涉及文件**：`src/enterprise_data_agent/plan/planner.py`、`src/enterprise_data_agent/plan/slots.py`、`src/enterprise_data_agent/plan/semantic.py`、`src/enterprise_data_agent/agent/agent.py`。
- **回归保障**：全量运行 `tests/test_phase6.py`（确保 `model.enabled=false` 下 40 题 `EXPECTED_BUCKET` 零退化）、`tests/test_planner.py`（含 `B06`/`B08`/`B10`/`B13`/`Q012`/`Q014`/`Q022`/`Q031`/`Q037`）、`tests/test_phase15.py`（同步更新极少数以“词法删模型字段”为前提的旧白盒断言并补充同义泛化通过测试）。

---

### P1：明显臃肿拆分与合并瘦身

#### P1-1：拆解 `planner.py` 超级文件与 7 个巨无霸编译函数
- **具体方案**：
  1. 抽取 `build_comparison` 与 `PlanningResult` 序列化到 `plan/postprocess.py`（或迁入 `agent/` 展示层），让 `planner.py` 不再承担跨结果对比与 NLG 字典拼装。
  2. 抽取澄清策略与选项构造到统一模块（`plan/clarify.py` 或合并进 `retrieve/ambiguity.py`），合并 `AmbiguityDetector._metric_option_labels` 与 `QueryPlanner._metric_guidance` 的重复标签构造逻辑。
  3. 合并 3 套 `row_sample` 构建代码（`_row_sample_plan`、`_dimension_value_plan`、`_detail_sub_plan`）为单一共享工厂 `_build_row_sample_plan(...)`；合并 `_identity_lookup_plan` 与 `_point_lookup_plan` 共享的 `validity`/`label`/投影装配逻辑。
  4. 将 172 行的 `_aggregate_plan` 拆分为 4 个 30 行以内的清晰阶段函数：`_resolve_metric_filters`、`_resolve_dims_and_joins`、`_resolve_time_and_currency`、`_resolve_canonical_mapping`。
- **预计代码削减**：净削减 **~320 – 420 行**（`planner.py` 从 2,023 行降至 ~700–850 行，消除所有 >60 行函数）。
- **涉及文件**：`src/enterprise_data_agent/plan/planner.py`、新建 `src/enterprise_data_agent/plan/clarify.py`（或 `postprocess.py`）、`src/enterprise_data_agent/retrieve/ambiguity.py`、`src/enterprise_data_agent/plan/__init__.py`。
- **回归保障**：`tests/test_planner.py`（50 个单测）、`tests/test_phase2.py`～`test_phase9.py`、以及包依赖单向性检查（严禁下层 `retrieve`/`catalog` 反向 import `plan`）。

#### P1-2：将 `DataAgent._run_model` 补丁堆叠收敛为声明式策略表
- **具体方案**：
  1. 提炼统一的 `RecoveryPolicy` 配置表，将 `forbidden_keys` 终止、`ValueError` 格式重试、`unknown_value` 澄清喂回、`system_mismatch` 清字段与去重剥离、`retain_plan_reasons` 回滚、`refusal_feedback_reasons` 喂回统一为数据驱动的动作分派器，将 `_run_model`（132 行）压缩至 ~55 行以内。
  2. 合并 `planner._emit` 与 `agent._after_execute` 两处重复的 `expired_mapping_caveat` 渲染逻辑为共享 helper。
  3. 移除 `_finish` 中“把 `refused` 临时改判为 `clarify`”的补丁掩盖，改为上游状态机直接输出确定性的 `decision`。
- **预计代码削减**：净削减 **~120 – 160 行**。
- **涉及文件**：`src/enterprise_data_agent/agent/agent.py`、`src/enterprise_data_agent/plan/planner.py`。
- **回归保障**：`tests/test_phase8.py`、`tests/test_phase15.py`（重点验证 `max_steps` 预算有界、所有 `fanout_risk` 与越权键永不重试、Q029/Q012/Q038 恢复边界不变）。

#### P1-3：瘦身 `executor.py` 并归位 `cli.py` 的包校验职责
- **具体方案**：
  1. 在 `executor.py` 中合并 `_relabel` 与 `_attach_label` 为共享的 `_lookup_label_map(...)`；将 91 行的 `_apply_mapping` 拆分为 `_load_valid_mapping`、`_aggregate_by_canonical`、`_finalize_mapped_rows`。
  2. 将 `cli.py` 中的 `validate_pack`、` _unsafe_known_link`、`_refs` 迁回 `catalog/umodel.py`（或 `catalog/validate.py`），使 `cli.py` 仅保留参数解析与输出格式化。
  3. 统一 `_COMPOSITION_SIDES` 常量到 `queryplan.py`（或 `catalog`），供 `planner.py`、`executor.py`、`retrieval.py` 共用，顺便修复 `retrieval.py:231` 缺失 `divide` 左右键（`numerator`/`denominator`）的潜在漏召回隐患。
- **预计代码削减**：净削减 **~80 – 120 行**。
- **涉及文件**：`src/enterprise_data_agent/plan/executor.py`、`src/enterprise_data_agent/plan/queryplan.py`、`src/enterprise_data_agent/retrieve/retrieval.py`、`src/enterprise_data_agent/cli.py`、`src/enterprise_data_agent/catalog/umodel.py`。
- **回归保障**：`tests/test_phase5.py`、`tests/test_phase9.py`、`tests/test_phase11.py`、`tests/test_phase13.py`（CLI `validate`/`promote`/`profile`/`catalog` 全覆盖）。

---

### P2：细节清理与配置/公共工具归一化

#### P2-1：消除零散重复与孤立辅助函数
- **具体方案**：
  1. 统一 `planner.py` 中 `_time_bucket` 与 `_time_window` 对 `_time_role_fields` 的重复遍历；合并 `_canonical_entity` 与 `_canonical_entity_for_table`。
  2. 在 `catalog/` 中提供公共 `resolve_identifier_table(item)` 与只读 `sample_distinct_values(connector, table, column, ...)`，消除 `linking.py`、`retrieval.py`、`queryplan.py`、`planner.py`、`preflight.py`、`executor.py`、`ontology_profile.py` 的多处重复。
  3. 将 `umodel.py:90-161` 的旧 JSON 迁移导出逻辑（含硬编码前缀 `("SK-", "PTY-", ...)`）从运行时包加载模块剥离到独立迁移工具或归档脚本中。
  4. 梳理 `config/default.json` 中分散在 `clarification`、`ontology_profile`、`query_plan`、`planner` 的提示模板与短语表（保留向下兼容校验）。
- **预计代码削减**：净削减 **~70 – 110 行**。
- **涉及文件**：`src/enterprise_data_agent/catalog/umodel.py`、`src/enterprise_data_agent/catalog/ontology_profile.py`、`src/enterprise_data_agent/retrieve/linking.py`、`src/enterprise_data_agent/retrieve/retrieval.py`、`src/enterprise_data_agent/retrieve/preflight.py`、`src/enterprise_data_agent/plan/planner.py`、`src/enterprise_data_agent/plan/queryplan.py`、`config/default.json`。
- **回归保障**：全量 `python -m pytest`（327+ 测试）+ `tests/test_architecture_hygiene.py` + `tests/test_phase14.py` + `tests/test_phase10.py` / `test_phase12.py`。

---

### 整体瘦身预期汇总

| 阶段 | 核心目标 | 预计净削减行数 | 预期效果 |
|---|---|---:|---|
| **P0** | 消除隐式状态/编译期 I/O/会话污染，拆除双轨词法互殴 | -330 ~ -440 行 | 彻底根治跨问状态泄漏，释放 LLM 语义泛化能力，纯编译与 DB I/O 解耦 |
| **P1** | 拆分 `planner.py` 与巨无霸函数，策略表化 Agent 恢复，归位 CLI 校验 | -520 ~ -700 行 | `planner.py` 降至 ~800 行以内，全库消除 >60 行函数，文件职责单一清晰 |
| **P2** | 归一化零散工具函数、清理迁移遗留与配置模板收敛 | -70 ~ -110 行 | 消除跨包复制粘贴，降低后续接入 MySQL Connector（Phase 16）改造成本 |
| **合计** | **全库 `src/`（当前 7,473 行）** | **-920 ~ -1,250 行（约 12%–17%）** | **在 100% 守住安全不变式与零回归前提下，架构大幅轻量化** |
