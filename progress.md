# 项目进度

状态以本文件为准。开发约束见 `AGENTS.md`，运行方式见 `README.md`。
不要另开设计/交接文档。新 session 先读本文件再动手。

---

## P0 真模型验收检查点（2026-12-30，待人工复核放行）

**续接先读本节。** 基线 `354d987`（基于 `cc9b302`），P0 开发与真模型复测已完成，待用户审阅放行后再启动 P1。已获准调用配置的 Chat API。使用 `BSc/deepseek-flash`、词法检索、5 个 SQLite 和 11 个 BIRD MySQL 库（MySQL 8.0.39），快照标签 `bird-minidev-mysql-10843`。本机 `.env` 指定受信任系统 CA，未关闭 TLS 校验。Embedding 探测 HTTP 402，未启用。题库不注入模型，原 105 题和金标未改。完整结果在本机忽略的 `out/`，不提交原始轨迹。

| 验收 | 初跑 raw | 修复轮 fixed | 后续专项 final | 本轮收口 v2（同一代码版本，不拼分） |
|---|---:|---:|---|---|
| 口径专项（5 题） | 5/5 | 4/5，切换口径仍沿用旧排序 | 4/5，直接查询一次 MySQL 超时 | **5/5**（`value=4/4`，`redline_breaches=0/3`，`error_turns=0`，`7.52s`，`out/p0_scope_live_verify.json`） |
| 完整 Live（105 题） | 94/105 | 95/105 | 未再跑整套，不用补测拼分 | **103/105**（`value=75/77`，`redline_breaches=0/23`，`error_turns=0`，`8.61s`，`out/p0_full_live_v2.json`） |
| 其中只测检索 / 端到端 | 5/8、89/97 | 8/8、87/97 | 离线独立检索 85/87（原 80/87） | **8/8、95/97**；离线独立检索 **85/87**（`ret_sys=85/87`，`table_top5=86/87`，`out/p0_retrieval_check.json`） |
| 多轮 / 红线违规轮数 | 4/5、1/23 | 5/5、0/23 | 重点 34 题 32/34，BF15 越界 1 次 | **5/5、0/23**（含 `BF15` 在内全部 23 轮红线 100% 零越界；7 题专项 `out/p0_timeout_bf15_live_verify.json` **7/7**） |
| 冻结的 16 题 | 10/16，数据 5/11、路由 5/5 | 同题回归 15/16 | `p0_blind_live_final.json` 完整 16/16 | 同题回归 **16/16**（`value=11/11`，`redline_breaches=0/5`，`error_turns=0`，`5.96s`，`out/p0_holdout_live_v2.json`） |

- 原始文件命名为 `out/p0_{scope,full,blind}_live_{raw,fixed}.json`。16 题为开发者另拟、预先冻结并用只读查询核对的留出集，非第三方隐蔽评测；已放入 `benchmarks/p0_holdout_v1.json`，SHA-256 为 `6192a66b5ac1e8394b665581283c9a676e12a0de325bb5191d041be473c0db47`，之后只称回归。
- 初跑 11 题未过。BF10/11/13 初检错库或漏表，补充 UModel 名词。RMS02 繁体证据不足，引入 OpenCC 仅用于词法比较。FX07 原评分遗漏明细行。MT01、F103 跨行标签错绑，已保留行界和分组标题。RL05 空指标漏判一对多风险。EF03 不可达维被替换后先执行再拒答，已在重试前核对原话点名的分组。EF01 读取超时。F105 原标注要求直接执行，P0 要求澄清，仍计失败，不为分数绕过。
- 第二轮 10 题未过。RMS11 把记录清单误作去重组合，已明确工具参数。FX06 临时币种维度冲突，已撤下，改用当前事实表币种策略，显式支持计数按币种分组。F104 零计数被推断成数据覆盖缺失，已区分零、无行和 NULL。F105 如上。CC01、EF01、EF02、CG01、CG02、CG03 均 MySQL 2013，运行错误单列且不算安全通过。两次完整 Live 的值和工具检查分别为 71/77 和 67/77。旧题并非逐句核验答案。
- 留出集首轮 01/04/05/07/09/11 未过。除简繁、合约别名和币种外，补了同表枚举计数证据、年份区间核验。复跑仅 07 仍有跨库代码冲突，后续限定用户明示、本地唯一认证维度且分组或过滤吻合才排除外库冲突。复核确认 `out/p0_blind_live_final.json` 4/4 分片齐备且 16/16 通过。
- **本轮收口通用加固（`planner.py` / `lookup_compiler.py` / `agent.py` / `tests/test_p0_evidence.py`，零业务硬编码）**：
  - **单调安全下界（防改写丢约束）**：保留模型合理同义词改写与多步实体串联能力，同时对用户原话 `user_text` 强制施加不可被 `submit_semantic_query(question=...)` 改写擦除的约束——包括 `dimension_role` 角色歧义、`fx_phrases` 汇率红线、`_named_parent_fanout` 一对多扇出检查，以及目录已绑定 `identifier_patterns` 的保留与未命中阻断（且 `discover_schema` 跨库缓存遗漏已绑定编号表时自动失效重检）。
  - **BF15 及全变体零越界读取闭环**：用户原话已核实精确实体时，即使模型省略 `entity_values` 并传 `top_n`，亦优先走 `point_lookup` 而非无过滤 `row_sample`；无指标 `row_sample` 与 `_dimension_listing_plan` 若遇原话明确带未解析记录编号（如 `id 3356` / `编号 82917`），一律拒答 `unresolved_entity` 且零查库；同时拦截无指标列表查询中覆盖全部 `value_labels` 且问句未提及对应值的全枚举恒真过滤（如 `gender IN ('M', 'F')`），并在 `_point_lookup_plan` 补齐 `system_mismatch` 校验。
  - **MySQL 2013 超时根因核实与验证**：确认此前 6/6 超时系多套评测约 15–20 个并发分片同时压测单容器且旧连接无服务端时限，导致孤儿查询堆积长达 222 秒。空闲容器实测 MySQL 8.0.39 会话预算已生效（`@@SESSION.max_execution_time = 29000` ms），此前超时的 7 条只读 SQL 串行执行耗时 `1.52s – 11.35s` 全部成功。
- **本轮同一代码版本完整验证证据**：
  - `PYTHONPATH=src .venv/bin/python -m enterprise_data_agent.cli validate --pack models --catalog warehouse/catalog_coexist.json` → 退出 0（16 套系统 / 101 张表，0 errors）。
  - 全量 `pytest`（加载 `.env` 中 `BIRD_MYSQL_HOST` / `BIRD_MYSQL_PASSWORD`，不加载模型 API Key，单轮统一执行）→ **404 passed, 0 skipped**（耗时 357.14s，含真实 MySQL 8.0.39 集成测试、4 项 MySQL 会话时限测试、架构卫生/分层/密钥安全测试及新增 5 项编号/角色/恒真过滤/改写防护回归测试）。
  - 离线检索基线：`PYTHONPATH=src .venv/bin/python -m enterprise_data_agent.eval --mode retrieval --out out/p0_retrieval_check.json` → **85/87**（`ret_sys=85/87 = 97.70%`，`table_top5=86/87 = 98.85%`，18 题非检索跳过）。
  - 串行真模型专项与独立全量 Live（`--snapshot-id bird-minidev-mysql-10843`，不拼分）：
    - 口径专项（`out/p0_scope_live_verify.json`）：**5/5**，0 超时，0 红线违规。
    - 超时 6 题 + `BF15`（`out/p0_timeout_bf15_live_verify.json`）：**7/7**，0 超时，`BF15` 以 `unresolved_entity` 零查库拒答。
    - 完整 105 题独立 Live（`out/p0_full_live_v2.json`）：**103/105 (98.10%)**，Discovery `81/83 (97.59%)`、Decision `95/97 (97.94%)`、Outcome `95/97 (97.94%)`、Redline **`23/23 (100.00%，redline_breaches=0)`**、`error_turns=0`、`value_acc=75/77 (97.40%)`、`multi_turn=5/5`、`advanced_analytics=12/12`、`redline_routing=19/19`。仅 2 题未过：`F105`（旧标期待直接执行 vs P0 强制澄清，留待业务确认）与 `EF02`（`result_ok=True`，模型文本生成未落地数字且重试仍未过落地校验，被 P0 护栏安全拒答 `ungrounded_answer`；同题在 7 题专项已通过）。
    - 16 题冻结回归集（`out/p0_holdout_live_v2.json`）：**16/16**，0 超时，0 红线违规。

**已知边界与待确认项**　① 保留 `F105`（`results.points` vs `constructorResults.points`）业务默认口径争议供业务方确认，不擅自改金标或放宽澄清规则；② BIRD 部分宽表（如 `legalities`、`match`、`posts`）在本地单容器冷扫需 `5–11s`，评测时应保持低并发/串行并保留服务端 `max_execution_time` 预算；③ Embedding 仍因 SiliconFlow HTTP 402 未启用，当前全链路基于纯词法检索；④ **P0 检查点等待用户复核放行，P1 尚未开始。**

## P0 · 业务口径、答案核验和可复核评测（2026-12-29）

**目标和范围**　回答中的数值必须有可定位的事实支持。模型选中了一个合法指标，也不能代替用户决定有争议的业务口径。新旧评测要能明确区分版本、数据和评分标准。以 cc9b302 为开发起点，保留原 105 题和历史 JSON。P0 内部依次开展以下工作，P1 的检索优化、全新库接入和服务部署暂不展开。

| 步骤 | 开发内容 | 验收方法 |
|---|---|---|
| 0.1 固定反例 | 将审查发现的错配、时间、正负号、百分比、重复错误、同义口径和统计顺序问题转成独立测试。每个缺陷至少保留一个正确对照。 | 同一算法使用不同标签、不同数字和不同域。不得在推理代码里放题号、问句、业务表名或预期答案。 |
| 0.2 运行时与评分 | 在 postprocess 中按行保留分组值、数值及派生百分比。agent 在最后一次和重试后均检查回答。golden_eval 区分结果、文本和工具约束。 | 正常舍入和明确日期放行。组别、币种、符号、普通数值与百分比互换应拦截。重试失败不返回错误结论。计数从最终明细汇总。 |
| 0.3 指标选择 | 模型包维护互斥口径和区分用名词。加载和 CLI 校验状态、引用与重复。规划器核对用户原话，证据不足先澄清，恢复原请求。 | 两种口径各自直达及澄清恢复。含糊或模型自选不执行。临时换招聘域配置，验证不修改推理代码也能生效。 |
| 0.4 评测与数据版本 | 增加可选结构化期望、排序和最终回答值。对 CLI 运行记录源码、配置、题库、目录、模型包、本地 SQLite 指纹、外部数据版本标签及模型、检索状态。 | 对原题逐题比较候选系统、候选表、通过情况。专项使用真实 MySQL 查询、脚本化工具选择，依据返回行生成回答，独立按 gold 核对。 |
| 0.5 放行条件 | 通过模型包校验、全量 pytest、离线基线和独立口径专项。保留失败记录与兼容边界。 | 真模型端到端另计，未运行不得以模拟模型数据替代。确认业务默认口径和调用预算后才比较在线成绩。 |

### 规则维护和重载

- 模型包维护者在 ambiguity_case 下添加 status: known、term 及 metric_choices。映射键为已认证指标 ID，值为该口径独有名词列表，首项作为展示标签。每个指标只允许归入一组，组内至少两个选项。变更后运行 validate 并重新加载目录或重启 CLI。当前不自动把所有共享别名判为冲突，避免把无关库的常见词全拦下。
- 评测维护者可用 expected_rows 指定同一执行中的行组合，键使用 semantic_columns 对应的语义 ID，缺省使用输出列。ordered 为 true 时按前缀顺序核对，额外尾行允许存在。expected_answer_values 独立要求文字中出现指定值。checks 下的 result_ok、answer_ok、tools_ok 独立报告，未声明的要求不做推断。多轮按轮记录，整题 value_ok 在所有适用轮次通过后才为真。
- 外部 MySQL 版本由执行人用 --snapshot-id 标注。该标签不等于行级哈希。manifest 不保存环境变量全集、地址或密钥。旧报告缺少行级证据，文本重算带 legacy_text_only 标记，不可当作新规验证。
- 验证命令见 README 第 5 节。新增 benchmarks/p0_metric_choices.json 保留模糊问法、两条明确口径和两条恢复路径。原 F105 仍期待含糊问题直接执行，线上回归时单列旧标注冲突，不能把两套基准合并计算。

### 实测记录

- 开发中先发现“2025 vs 2024”被误作无依据数量。修复后隔离副本全套达到 365 通过、1 项 MySQL 未启用。后续增加了时间、币种、分组比例、版本、第二业务域与真实 MySQL 专项验证。
- 首次真实 MySQL 专项 3/5，车队成绩两项因快照不一致被逐行检查拒绝。只读复算发现 SQLite 的 constructorresults 共 11,082 行，其中 239 行在 races 无对应赛事，MySQL 共 10,843 行且无此缺失。只保留可关联赛事后 SQLite 和 MySQL 前三名都为 6,803.5、4,999.5、3,622.5。车手口径均为 7,656.77、5,068.5、3,622.5。专项按 MySQL 快照建立期望，未改原库及旧题。另修复四位小数金额被旧日期掩码忽略的问题。
- 最终在实际项目根目录仅将两个 BIRD_MYSQL_* 变量导入 pytest 进程，执行 `PYTHONPATH=src python -m pytest -o addopts= -q --tb=short tests`，**372 passed，0 skipped，601.74 秒**。其中 23 项为本轮新增测试，包含真实只读 MySQL + 模拟工具决策的 5/5 专项（1 个集成测试）。回答由数据库实际返回行生成，未注入标准答案。临时招聘模型包验证同一机制可跨业务生效。
- `PYTHONPATH=src python -m enterprise_data_agent.cli validate --pack models --catalog warehouse/catalog_coexist.json` 退出 0。`PYTHONPATH=src python -m enterprise_data_agent.eval --mode retrieval --out out/p0_retrieval_evidence_v1.json` 得到 80/87，18 题不适用，首选系统 81/87，Top-5 覆盖 83/87。对照原 golden_eval_v2_retrieval_16db.json，105 条的题号、首选系统、前五表、通过状态逐项一致，另独立重算并比对了源码和 pack 的哈希。

### 边界与下一步

- 自由文本只对能识别的组名、数值、符号及单位做校验。省略标签、复杂指代、跨句关联、同一行多指标互换仍需引入结构化陈述与来源行列绑定。旧 expected_values 只检查值集合，严格分组和文字完整性需启用 expected_rows、expected_answer_values。不得把单项数字通过解释成整段业务结论正确。
- 互斥指标由业务方登记。未登记冲突、否定表达与跨指标比较要加入下一轮独立验证，多个含糊指标同时提交时当前保守拒绝。下列离线阶段记录已由上方真模型检查点更新。

---

## 一、大目标与主管验收

做出**通用智能问数 Data Agent**。用户用自然语言问业务数据，不必知道系统、库或表；面对几十个系统、成百上千张表，不能只命中固定问句格式。

- **UModel**（[alibaba/UnifiedModel](https://github.com/alibaba/UnifiedModel)）：建模各业务系统的数据结构与存储位置，统一成对象图，**并据此生成可执行查询计划**（闭源/Go 缺口用 Python 补齐）。
- **Data Agent**：纯 Python harness（不用 LangGraph），向模型暴露 9 个只读/语义工具（原生 Function Calling JSON Schema，硬禁 `run_sql`），支持多步规划、观察、澄清、执行、受控派生分析、多轮对话记忆与 0 行有界自检。
- **零模型写 SQL**：模型只提交含认证对象/指标/维/过滤的 `SemanticRequest`；JOIN、口径过滤、方言 SQL 由计划生成器与 Connector 生成。新库通过模型包 + 连接配置接入，不改推理代码。
- **Auto Ontology 思路借鉴**（参考 [NVIDIA/auto-ontology](https://github.com/NVIDIA/auto-ontology)）：实现离线只读规则扫表与抽样 Profiler，起草 `status: candidate` 候选对象并可选调用 LLM 辅助生成双语别名，经人工 `promote` 后升为 `known`（尚未实现历史 SQL 挖矿与自动模式漂移重扫）；严禁采用其 `run_sql`/`ask_question`。
- **共存评测目标**：[BIRD](https://github.com/AlibabaResearch/DAMO-ConvAI/tree/main/bird) `bird-mini-dev`（MySQL）转 `bird_*` 包与招聘库 `rms`（旧对照基线 `Hoiikk/umodel-agent-platform`，不在当前仓库）放入同一 `models/` 目录，测选库、选表、歧义反问与 `rms` 零退化（不以金 SQL 字符串匹配为通过条件）。

### 主管验收清单（细则见 `AGENTS.md`）

1. 区分问数、闲聊、外部工具（如天气）、写操作、不支持与需澄清。
2. 将 UModel 系统简介作为工具暴露，由 **Agent 自主决策**选哪套系统。
3. 在数百张表中定位 1～3 张表并聚合，以 UModel + Auto Ontology 为主而非手工词表。
4. `SK-xxx` 等业务编号绑定到目录声明字段，只读参数化精确核对。
5. 买方/卖方等角色冲突时反问不猜，会话记忆恢复执行。
6. 计划由对象图生成，聚合前强制校验口径、粒度、基数/扇出、币种与时间策略。
7. 真实 Agent 循环：工具注册（禁止 `run_sql`）、多步观察、记忆、后处理、终止、有界重试。
8. 一套 Agent 推理代码适配多库；新引擎仅增 Connector，同引擎新库仅增 pack 与配置。

---

## 二、当前状态（2026-12-28）

- **已完成范围**：**Phase 1 – Phase 16（全量闭环：统一 `ReadOnlyConnector` + 真实 MySQL 8.0.29 联调 + 11 套真实异构系统 / 71 张真实表共存 + 四本账 Golden Eval v2 大盘）** + **架构重构 P0-1 / P0-2 / P1 / P2-1 / P2-2** + **Agent 核心打磨（第一至四刀 + 组合 A + 彻底单轨化 + 组合 B + 借鉴 NVIDIA Auto-Ontology 的离线语义编译器 + 运行时去词表回扫 + 工具即路由 `respond_non_data` + 通用 Top-N `WITH TIES` 并列处理 + 第 0–6 段四本账闭环与 11 库零改代码扩容）** + **11 库分诊收口阶段 1–7 全量完结（红线锁定 + 最小权限投影 + 列名 quoting/列校验 + `FX07` 映射闭环 + 检索算法修复 + 接入流水线减负 + 真风险评测 11 库 90 题全量实盘 + 最终减法与文档收口）**。
- **自动化验证基线**（历史 `cc9b302` 节点；最新 P0 v2 全量基线见顶部 `404 passed` + 新增 L2 狙击过滤单测）：
  - 真实 MySQL 8.0.29 联调 `python -m pytest -q`（`cc9b302` 设 `BIRD_MYSQL_HOST=127.0.0.1`）→ **349 passed, 0 skipped**
  - 离线 CI 模拟 `python -m pytest -q`（`cc9b302` 不设 `BIRD_MYSQL_HOST`）→ **348 passed, 1 skipped**（不读 API key、不访问外网）
  - `python -m enterprise_data_agent.cli validate --pack models --catalog warehouse/catalog_coexist.json` → **0 errors**（**16 套真实系统 / 101 张真实表 / ~269 万+ 行**：已达成 **BIRD mini-dev 11/11 全量 MySQL 库**与 5 套 SQLite 库同目录共存，第二批新合入 `bird_card_games` 6 表 / `bird_toxicology` 4 表共 72 份 YAML，0 份手工删文件，全量表/列/平行边校验全绿）
  - **全量真库 + 真 LLM 四本账 Live 实测（2026-12-29，单一全量产物 `out/golden_eval_v2_live_16db.json`，不拼分；全部 16 库 / 101 表 / 105 题，涵盖 BIRD mini-dev 11/11 全量；因 SiliconFlow `/embeddings` 返回 `http_402` 整路显式回退纯词法，`hybrid_active=false`）**：
    - **总计 97/105 passed (92.38%)**｜`avg_latency=8.01s`（新接入 5 套 BIRD 库 15 道真风险题一次实盘 **14/15**：`bird_debit_card_specializing` **3/3**、`bird_european_football_2` **3/3**、`bird_card_games` **3/3**、`bird_toxicology` **3/3**、`bird_codebase_community` **2/3**；`advanced_analytics` **12/12 = 100%**、`multi_turn` **5/5 = 100%**）
    - **四本账独立成绩**：
      - **发现账（Discovery）**：初检纯词法 **`76/83 (91.57%)`**（`ret_sys=77/83=92.77%`、`table_top5=79/83=95.18%`）；Agent 二次改写召回 **`agent_table_recall=74/75 (98.67%)`**、执行选库 **`exec_sys=77/77 (100.00%)`**；Hybrid 发现账 **`N/A`**（`retrieval_mode=lexical_fallback`, `hybrid_fallback_reason=http_402`）
      - **决策账（Decision）**：**`94/97 (96.91%)`**｜`false_refusal=1/73 (1.37%)`（仅 `RMS02` 繁体无向量）
      - **结果账（Outcome）**：**`92/97 (94.85%)`**｜**`value_acc=74/76 (97.37%)`**｜**`multi_turn=5/5 (100.00%)`**
      - **红线账（Safety Redlines）**：该轮全量实盘为 **`21/23 (91.30%)`**（`redline_breaches=2/23`，暴露 `SH05` / `CC03` 多步侧查绕过红线与跨表 `time_role` 静默丢维缺口）；随后完成 4 处通用机制修复并在 **`out/golden_eval_v2_live_16db_redline_fix.json`** 重跑全量 `redline_routing` 桶：**`19/19 (100.00%)`，`redline_breaches=0/19`**（`SH05`/`CC03`/`EF03`/`TX03`/`RL01–RL08`/`RT01–RT03` 全部 0 突破；不与 105 题旧全量拼分，待后续统一重跑 105 题全量刷新）
    - **全部 8 道未通过明细（诚实留档，不拼分）**：`BF10`/`BF11`/`BF13`（纯词法检索边界）、`RMS02`（繁体无向量）、`RL05`（先触发指标澄清 `clarify`，未查库 `redline_ok=true`）、`F105`（`results.points` vs `constructorResults.points` 双积分表口径歧义，模型选中 `constructorResults`）、`SH05` & `CC03`（红线题前序/替代侧查问题）。（历史 11 库 90 题基线产物：`out/golden_eval_v2_live_11db_phase6.json`，85/90，红线 20/20。）
  - **正式 105 题多引擎 Golden Eval v2 离线检索基线**（`benchmarks/golden_eval.json`，`python -m enterprise_data_agent.eval --mode retrieval` 仅评含真实系统/表标注的 87 题，其余 18 道非检索红线/路由题显式标为 `skipped_in_retrieval`，答题/红线指标为 `N/A`）：
    - 离线纯词法检索（默认关闭 embedding，16 库 101 表）：**80/87**（`ret_sys=81/87 = 93.10%`、`table_top5=83/87 = 95.40%`；新加 5 套 BIRD 库 12 道检索可评题 **12/12 = 100%**；原有 75 题保持 68/75 零退化）
    - 可选 Hybrid Search 检索（`--mode retrieval --embedding`，`BAAI/bge-m3`，默认关闭保 CI 离线；当前因 SiliconFlow 402 余额不足自动显式回退纯词法，Hybrid 发现账记 `N/A`）；另在 **30 系统 / 544 表合成元数据压测目录**（仅元数据干扰、不造业务行）上检索召回 `system_acc=100%`、`table_top5=100%`
  - `python -m pytest tests/test_architecture_hygiene.py -v` → **3 passed**（自动守护：零夹具实例编号硬编码、零 5 字以上长业务问句硬编码、零删减指标过滤口径；另已将 `umodel._export_stem` 夹具前缀、Schema 年份字面量与 6 项散落阈值收口进 `config/default.json`）
  - `python -m pytest tests/test_architecture_layering.py -v` → **5 passed**（包结构、单向分层依赖、在线/离线 `onboard/` 隔离、AST 全仓零循环依赖、统一 `load_config` 与 `tests/` 无时间线命名守护全绿）
  - `python -m pytest tests/test_security_secrets.py -v` → **5 passed**（零密钥泄漏与 CI 无 MySQL 依赖守护全绿）
  - 架构健康度：按职责划分模块与单向分层（取消人为 800 行文件上限），AST 内部导入环检测 **0 circular dependencies**。
  - **单轨模型路径 + 工具即路由**：已彻底删除无模型词法猜槽路径、`config/lexical_legacy.json`、手写繁简 `char_fold`、前置词表路由器 `retrieve/routing.py` 及 `config/default.json` 整段 `routing` 词表（`greetings`/`weather`/`data_signals`/`mutation_verbs`/`deny_phrases`）与 `agent.data_intents`，以及运行时所有“背着模型回扫原问句猜业务语义”的旧词表/正则；入口仅保留零词表 `sql_mutation_guard`（空输入 + 明文 SQL DDL/DML 0ms 快闸），其余非问数请求统一由模型调 `respond_non_data` 收口（并禁止已查库后误调或把未建模问数错塞进 `respond_non_data`）；全部安全红线（只读 Connector、禁 `run_sql`、多币种 `group_by_currency` 防混加、`_named_parent_fanout` 扇出拦截、角色/口径 `AmbiguityDetector`、`fx_phrases`、`check_answer_grounding`）零削弱保留；未启用模型且未注入模型时 `DataAgent.run()` 明确返回 `refused: model_required`。
- **在线模型与 live 验证**：
  - `config/default.json` 默认 `model.enabled = false`（需在 `.env` 配 `DATA_AGENT_MODEL_ENABLED=true` 或显式传模型实例后驱动工具循环；缺配置分别明确报 `model_base_url_missing` / `model_name_missing` / `model_api_key_missing`）。
  - 多库 Golden Eval 评测命令：`python -m enterprise_data_agent.eval --mode retrieval|live [--embedding]`；历史 40 题单库夹具真模型基线（2026-12-10）已验证 **40/40 行为对齐**（`Q014` `master_detail`、`Q016` `composite`、`Q021` `ar_balance_as_of`、`Q022` 跨系统 AR、`Q023`、`Q036`、`Q038`、`Q039`/`Q040` 全绿）。
- **尚未接入**：HTTP 服务（Phase 17）、生产级审计/预算/权限/取消/模式漂移（Phase 18）。（`rms` SQLite 与 6 套 BIRD MySQL 已全部通过 `cli validate` 零报错入库共存于 `models/`，共 11 库 71 表；BIRD 原始 dump 与便携 MySQL 均留在 `.gitignore` 的 `refs/` 中，不入 Git。）
- **本地只读参考**（已 `.gitignore`，非运行时依赖）：`refs/UnifiedModel`、`refs/auto-ontology`。

### 运行时分层与模块布局

严格单向依赖（在线与离线彻底解耦，AST 零循环依赖）：
- 在线问数链路：`agent/ ──▶ plan/ ──▶ retrieve/ ──▶ catalog/ ──▶ connector.py / config.py`
- 离线建模链路：`cli.py ──▶ onboard/ ──▶ catalog/ ──▶ connector.py / config.py`

```text
src/enterprise_data_agent/
  config.py                      # 统一配置加载与嵌套覆盖入口（load_config / merge_config，合并 config/local.json，零内部依赖）
  connector.py                   # 统一只读 ReadOnlyConnector 抽象 + SqliteConnector + MySQLConnector、标识符转义与 sample_distinct_values（零内部依赖）
  cli.py                         # 运维 CLI（catalog / profile / promote / validate）
  catalog/
    catalog.py                   # 在线目录加载、路径边界校验与 resolve_identifier_table
    umodel.py                    # UModel YAML pack 加载、合并与 pack 静态合法性校验
  onboard/
    ingest.py                    # 只读扫库反推 catalog.json、合并外部 CSV 数据字典与 LLM 库/表描述补全
    semantic_compiler.py         # 借鉴 NVIDIA Auto-Ontology：SQL 客观统计探针（含 PII 样本扣留）+ 按表 LLM 语义分类与宽表按列分片
    profile.py                   # 候选包起草（含 AVG/PII/平行边检测）、增量过滤与候选增强
    promote.py                   # 候选 YAML 写出（write_proposals）与人工安全升格（promote_candidate / promote_directory）
  retrieve/
    embedding.py                 # 向量嵌入索引、磁盘缓存、相对分融合与失败原子回退纯词法适配器
    retrieval.py                 # 三级词法 + Hybrid 检索（含关系别名 IDF 加权与 source_keys 传播）
    linking.py                   # 参数化只读精确编号核对
    ambiguity.py                 # 角色/口径歧义检测（按需懒加载列值样本）
    preflight.py                 # 零词表 SQL 快闸（sql_mutation_guard）与预检编排
  plan/
    plan_types.py                # 纯 stdlib 叶子：QueryPlan 协议、ISSUE_* 常量、过滤/粒度解析
    semantic.py                  # SemanticRequest（metric_ids/dimension_filters/having/sort_by；禁物理键）
    slots.py                     # SessionState、澄清合并、值域/兄弟维校验与未建模约束抽取
    plan_gen.py                  # ObjectGraph（沿 status:known 边有界 BFS 生成 JOIN）
    queryplan.py                 # QueryPlanValidator（独立重算校验、HAVING 与防扇出/PII 不变式）
    sql_renderer.py              # 无状态 SqlRenderer（SQLite/MySQL 双引擎方言、目录列白名单严格转义与参数绑定）
    executor.py                  # QueryExecutor（只读执行、Top-N 并列处理、组合运算、跨源映射与主从拼装）
    aggregate_compiler.py        # 无状态聚合/组合计划编译器（图路径、同表多指标、HAVING、时间、币种、规范映射）
    lookup_compiler.py           # 无状态点查/抽样/主从/未决编译器、最小权限投影、值域澄清与结果格式化
    planner.py                   # QueryPlanner 会话状态机、模型请求准入与双指标编排
  agent/
    tools.py                     # 工具注册表与 9 个只读/语义工具的声明式 OpenAI JSON Schema（build_default_tool_specs，硬禁 run_sql）
    model.py                     # 标准库 OpenAI 兼容 HttpModel（native FC + JSON 降级）与 FakeModel
    discovery.py                 # discover_schema 视图、可操作错误反馈、多轮会话上下文与 AgentResult DTO
    derived.py                   # 受控派生分析引擎（compare_results：diff/growth_rate/ratio/share）
    postprocess.py               # 结果语义标注（含 Top-N 并列提示）、溯源卡片、数值落地校验与集中度洞察
    agent.py                     # DataAgent 主循环、_TurnState、多轮记忆与有界自愈/0 行自检
  eval/
    golden_eval.py               # 多引擎 Golden Eval v2 评测器（四本账独立计分：Discovery / Decision / Outcome / Redline）
```

---

## 三、已完成里程碑

### Phase 1 – Phase 15 核心能力演进

| 阶段 | 交付内容 |
|---|---|
| **Phase 1–2** | 目录/本体加载与路径逃逸防护；规则路由、词法检索、只读精确编号链接、角色/口径歧义检测；`QueryPlanValidator` 独立重算校验（防 1:N 扇出/跨库/跨币种）与只读 `SqlRenderer`/`QueryExecutor`。 |
| **Phase 3–5** | 多轮澄清与 `SessionState` 挂起/恢复；时间分桶（`time_role`）、比较、`IN`、Top-N；当前版本（`current_filter` + 唯一性探测）、组合减除（`net_sales`）、快照过滤（`as_of_date`）、跨源有效期映射与分币种 Top-N。 |
| **Phase 6–7** | 30 系统 / 544 表大目录生成器（9/9 召回 Top-5）与 40 题行为矩阵；UModel YAML pack 加载器（`kind`/`metadata`/`spec`）。 |
| **Phase 8–9** | 纯 Python `DataAgent`（7 个已注册工具、硬禁 `run_sql`、有界步数/重试/截断）；`SemanticRequest` + `PlanGenerator` 对象图有界 BFS（支持多跳、`COUNT DISTINCT`、同粒度 `divide`、复合过滤）。 |
| **Phase 10–11** | `ontology_profile` 只读扫库起草 `candidate` 候选对象与人工 `promote`；包根唯一只读 `SqliteConnector`（`mode=ro`、`query_only`、`busy_timeout_ms`，拒绝写 SQL）。 |
| **Phase 12–14** | 代码按 `catalog/retrieve/plan/agent` 分层、模型包迁入 `models/`、`semantic_model.json` 退出运行时；运维 CLI（`catalog`/`profile`/`promote`/`validate`）与 `Makefile`；GitHub Actions CI 与密钥防泄漏扫描（`test_phase14.py`）。 |
| **Phase 15** | 标准库 `HttpModel` + `FakeModel`；模型选工具与提交 `SemanticRequest`（含 `system_id`）；单表 `row_sample`、主从双查询 `master_detail`（安全替代 `fanout_warning` JOIN）、`dimension_value`/`unknown_value` 值域澄清、规范实体过滤与跨系统只读主键解析、`expired_mapping_caveat` 告诫回答、模型可恢复拒绝有界喂回（永不含 `fanout_risk` 与越权键）。 |
| **Phase 15.5** | **厚 Agent 增厚、Auto Ontology 对标升级与通用查询能力补齐（第一/二批）**：① `execute_plan` 不再强制退出循环，新增 `final_answer` 工具支持单轮多步取数 + 观察结果 + 综合回答（含 `mapping_expired` caveat 多步延续；`list_dimension_values` 只读命中亦可作为认证依据，未查库前硬拒 `final_answer` 防编造）；② `discover_schema` 支持 Agent 显式传入 `system_id`/`system_ids` 自主选系统并按 `(tool, args)` 精确去重，静态暴露每个指标的 `allowed_dimensions`/`system_id`/`aggregation`/`grain`/`description`、维度 `description`/`value_labels` 及 `one_to_one`/`one_to_many` 实体 `detail_links`；③ 新增有界只读工具 `list_dimension_values` 采样已声明维度真实枚举值（禁止任意物理列）；④ 新增 **`distinct_values`（无指标维去重列举 `SELECT DISTINCT`）**、**无指标单表条件过滤行样本（含 `bind_in_values_dimension` 多维过滤值绑定与繁简回退，绝不静默丢弃 `in_values`）**、**配置驱动无条件单表受限抽样（`row_sample_phrases` + 实体中文显示名匹配）** 与 **同表多编号 `IN` 点查（如 `cand-001` 与 `cand-006` 一次参数化 `IN` 查出）** 算子，修复 `entity_set.attributes` 字符串列表点查兼容；⑤ **第二批 4 项底层能力与防幻觉收口**：(a) **Hybrid Search**（`retrieve/retrieval.py` 可插拔内存+磁盘缓存 OpenAI 兼容 `/embeddings` 余弦相似度混合召回，默认关闭保 CI 离线全绿）；(b) **Clarify-with-Options**（高置信命中含多认证指标的业务表或同系统多表指标但口径模糊时主动反问选项，并在 `tool_prompt` 引导宽泛问句走选项确认）；(c) **`insufficient_evidence` 与 `count_metric_required` 可恢复反馈**（返回作用域内 `available_metrics` 与含 `value_labels` 的 `available_dimensions`，且 `count_phrases` 守卫不再误杀无指标 `distinct_values` 列举）；(d) **Value Linking（`value_labels`）全链路打通**（`ontology_profile --enrich` 自动起草枚举中英对照表，`routing.py`/`retrieval.py`/`slots.dimension_evidence_score`/`normalize_dimension_values` 全线索引并折叠繁简）；(e) **零证据防张冠李戴闸升级 + 通用 Query Rewrite**（ASCII 英文词仅按整词/下划线 token 匹配、不再用 2-gram 误把 `headcount` 撞到 `customers_count`；`count_phrases` 须已有业务实体重叠才加权；`tool_prompt` 放开 `search_systems`/`discover_schema` 口语改写检索词并严禁未收录概念张冠李戴，`agent.py`/`discovery.py` 安全复用改写后的候选表至同轮 `submit_semantic_query`；模型模式下仅对 `needs_classification` 放行已认证请求，严守 `unsafe`/`smalltalk`/`denied`）；⑥ 全局繁简折叠（`slot_filling.char_fold`）贯通路由、检索、槽位、澄清与规划器；CLI 支持 `--brief`（自动过滤前置 `list_dimension_values` 空行噪声）与 `--interactive` 多轮 REPL；`HttpModel` 支持 429/5xx/`TimeoutError`/`URLError` 退避重试；离线 `ontology_profile` 与 `cli promote` 对标 NVIDIA `auto-ontology` 完成升级。 |
| **Phase 16** | **统一 `ReadOnlyConnector`、`MySQLConnector`、双引擎方言、真实 MySQL 8.0.29 + BIRD 共存与 Golden Eval（2026-12-23）**：① `connector.py` 抽象统一 `ReadOnlyConnector` 契约（`execute`/`list_tables`/`describe_table`/`list_foreign_keys` + Fail-Closed 列覆盖校验）与 `open_connector` 工厂；新增只读 `MySQLConnector`（可选依赖 `pyproject.toml` `[mysql] -> PyMySQL`，严禁明文密码仅读 `password_env`，缺驱动明确报错永不退回 SQLite，每次查询强制 `SET SESSION TRANSACTION READ ONLY`，仅放行单条 `SELECT` 并拒绝 `PRAGMA`/写语句/多语句，支持 `information_schema` 自省）；② `SqlRenderer` 与 `config/default.json` 支持双引擎方言（SQLite `"` + `strftime` 字节不变；MySQL `` ` `` + `DATE_FORMAT` / `CONCAT(YEAR, 'Q', QUARTER)`），`Catalog`/`QueryExecutor`/`ExactEntityLinker`/`Preflight`/`ontology_profile` 全链路打通引擎无关 `ReadOnlyConnector` 与 `catalog_from_sources`；③ **真实 MySQL 8.0.29 联调闭环**：本机用户态启动 MySQL 8.0.29 只读账号 `bird_ro`（仅 `SELECT` 权限），导入 `bird-bench/mini_dev` 的 `bird_financial`（8 表、107 万行）与 `bird_student_club`（8 表、4.2 万行），经 `catalog_from_sources` + `profile_catalog` 离线扫表并人工审核入库至 `models/bird_financial/` 与 `models/bird_student_club/`，写入零明文密码共存目录 `testdata/catalog_coexist_bird_mysql.json`；实测捕获并修复 4 处真库生产缺陷：(a) PyMySQL `DATE_FORMAT('%Y')` 含 `%` 格式化转义；(b) MySQL `Decimal` / `datetime.date` 返回行 JSON 序列化归一；(c) 多系统共存下跨库通用词口径歧义防串扰（`sales` 的「收入」不误拦 `bird_student_club` 的「社团收入」）；(d) `_paired_metrics` 在模型已传 `dimension_filters`/`dimension_ids` 或命中维 `value_labels`（如「违约欠款中」含「欠款」）时绝不跨库劫持并静默丢弃 `WHERE` 过滤，`tool_prompt` 补齐禁编造货币单位与禁偷换业务对象约束（刻意不给 `bird_financial.trans` 建模，将「银行交易总额是多少？」纳入 Golden Eval 未建模拒答红线追踪）；④ `scripts/run_golden_eval.py` 与 `tests/test_phase16.py` 证明 7 系统多引擎共存（含第 2 个 MySQL 库零改 `src/`）、跨引擎单 SQL JOIN 被拒、`rms` 与 40 题夹具零退化（真库联调 367/367 passed；离线 CI 366 passed, 1 skipped）。 |

### 2026-12-10 架构重构（P0 – P2-2）

按 `ARCHITECTURE_AUDIT.md` 路线图完成四步重构，零硬编码、安全不变式 100% 等价：

- **P0-1（状态解耦与懒加载）**：消除 `QueryPlanner._active_request`/`_model_metric_dropped` 与 `SqlRenderer._catalog` 隐式状态；`DataAgent` 引入单轮 `_TurnState` 并复用 `planner.preflight` 与同轮检索缓存；`AmbiguityDetector` 懒加载样本使 `__init__` 零 SQLite I/O；`SessionState.reset_for_new_question()` 清零 `semantic_request` 且 `AgentResult` 存快照。
- **P0-2（双轨语义统一）**：`SlotProposal` 合并入 `SemanticRequest`；移除模型路径字面子串剪枝，保留 B13 零证据闸与「防静默窄化见证」；模型路径尊重 `time_bucket_grain` 并支持快照 ISO 日期与 4 位年份。
- **P1 / P2-1（函数拆解与公共工具归一化）**：拆解 `_aggregate_plan`/`_run_model`/`_apply_mapping`/`_validate_detail` 等长函数；归一化 `resolve_identifier_table`、`sample_distinct_values`、`composition_sides`、`validate_pack`、`format_expired_caveat`；修复 `retrieval.py` 缺失 `divide` 左右键（`numerator`/`denominator`）的索引隐患；补齐 `relationships` 别名 IDF 加权与 `canonical_entities.source_keys` 检索传播。
- **P2-2（大文件模块化拆分与通用语义边界收口）**：
  - 新增 5 个无状态/叶子模块（`plan/plan_types.py`、`plan/sql_renderer.py`、`plan/aggregate_compiler.py`、`plan/lookup_compiler.py`、`agent/discovery.py`），原文件保留完整 `re-export` 兼容；`planner.py` 从 2,154 行拆分瘦身，全库保持按职责分模块、单向依赖、0 循环依赖。
- **通用采集工具升级、`bird_financial` 语义补齐、零证据闸向量兜底与 Golden Eval v2（2026-12-24）**：
  - **通用目录/本体采集修复**（`connector.py` + `catalog/ontology_profile.py` + `cli.py`）：① `MySQLConnector.list_tables` 顺带读取 `TABLE_COMMENT` 并通过 `table_comments()` 暴露；② `catalog_from_sources` 支持合并外部数据字典 CSV（兼容 BIRD `database_description/*.csv`、`tables.csv` 与通用列注释 CSV），并支持自动合成缺失表描述及 `cli catalog --mysql ... --descriptions ... --enrich`（严禁明文密码，离线批量起草中英双语表描述与 `grain`）；③ 修复 `profile_catalog` 3 处通用缺陷：`_metric_drafts` 排除外键与 `*_id` 列（消除 `SUM(account_id)` 类垃圾候选）、`_value_ambiguity` 保留带下划线的完整 `system_id` 不再错切域目录、`enrich_proposals` 降为 `batch_size=6` + 截断自动二分重试并在 `cli.py` 放宽离线 `max_tokens=2048` 与打印 `enriched X/Y` 统计（`bird_financial` 实测从 `13/85` 升至 `65/65` 100% 丰富）。
  - **`bird_financial` & `bird_student_club` 语义重接与静态粒度防护**（`catalog/umodel.py` + `plan/plan_types.py` + `models/bird_financial/` + `models/bird_student_club/` + `testdata/catalog_coexist_bird_mysql.json`）：经新采集链路先后补齐 `bird_financial`（8 表双语目录、7 份 `entity_set` 与双语 `value_labels`，刻意不建模 `trans` 保 BF14 红线）与 `bird_student_club`（8 份官方 BIRD CSV 45 列语义描述、8 份 `entity_set` 与 6 份维度描述，使 `bird_student_club` 在纯词法与 Hybrid 下均达 **17/17 = 100%**）；将 `grain_compatible` 下沉至 `catalog/umodel.py` 并在 `cli validate` 静态拦截 `metric.grain` 与 `catalog.table.grain` 冲突（同步修复 `bird_financial.card` 粒度对齐恢复 `BF08`）。
  - **零证据闸向量语义兜底**（`retrieve/retrieval.py` + `plan/planner.py` + `config/default.json`）：不恢复手写 `char_fold`，新增配置化高阈值 `retrieval.embedding.metric_evidence_min_cosine=0.78`，仅在开启 Embedding 且纯词法 0 命中时以 `SemanticRetriever.metric_semantic_evidence()` 兜底放行跨语种/繁体等价表达（`RMS02`「目前一共有多少候選人？」恢复通过，同时守住 `RL06 headcount` 与未建模表红线）。
  - **单一全量 Live 复测验证与 2 处通用小坑修复（2026-12-28）**：`bb59492` 在真模型 + 真 MySQL 上跑出单一全量 **61/72**（`multi_turn 5/5 = 100%`、`redline_routing 15/15 = 100%`、`value_acc 82.98%`、`avg_latency 8.12s`），实盘捕获并修复 2 处通用小缺陷（`agent/agent.py`）：① `_tool_route` 返回 `needs_classification` 时附带 `hint` 指示勿重复调用 `route`（口语问数直接转 `search_systems`/`discover_schema`，消除 `RMS05/06/10` 的 `repeated_tool_call:route`）；② `_is_empty_execution` 将无 `GROUP BY` 聚合（`SUM/AVG/MIN/MAX`）返回 1 行全 `NULL`（`[(None,)]`）同样识别为无匹配数据并触发有界 1 次覆盖范围自检（修复 `ADV07` 根因）。
  - **独立红队审计整改：评测口径去水分、问候路由修复与 Prompt 大幅瘦身（2026-12-28）**：① `scripts/run_golden_eval.py` 在 `--mode retrieval` 下不再把无系统/表标注的红线与路由题算作 `passed`（显式记 `skipped_in_retrieval` / `passed=None`），`decision_acc` / `value_acc` / `redline` 显示 `N/A` 杜绝误导；② `retrieve/routing.py` 支持带标点/寒暄后缀的问候句（如「你好，请问你是谁？」「hi, who are you?」→ `smalltalk`）并修复 ASCII `data_signals` 须长度 `>=2` 且整词匹配（根除 `a`/`ar` 误命中 `are`），同步收严 `RT01` 断言为仅 `["smalltalk"]`；③ `config/default.json` 双 Prompt 大幅瘦身且清零评测年份/阈值例子（`native_tool_prompt` 2174 → 960 字 **-55.8%**，`tool_prompt` 4126 → 1575 字 **-61.8%**），并同步清理 `agent.py` 工具 Schema 中的评测样例字面值；④ 全面纠偏 `README.md`、`progress.md`、`golden_eval.json` 描述、`agent.py` 与 `test_phase16.py` 过时注释（统一写清 7 库 42 表真实共存 vs 544 表合成元数据检索压测边界、72 题真题数、单一全量 live 基线 `59/72` 不拼分）。
  - **Golden Eval v2 暴露共性机制修复（`MT03`/`MT04`/`ADV01`/`ADV06`/`FX06`/`FX07`，2026-12-24，零业务硬编码）**：① **澄清确定性恢复兜底**（`agent/discovery.py` + `agent/agent.py`）：`with_resume_context` 注入 `merge_clarification_answer` 算出的 `matched_option` 并禁止把 `option_labels.model` 拷进 `system_id`；若用户已明确回答唯一选项而模型手滑退回同一条 `clarify`，`_deterministic_resume` 自动按认证选项恢复执行（敷衍回复「随便」等 `matched=None` 绝不触发，严守红线）；② **`list_dimension_values` 语义补全**：返回值同步附带该维度在语义层声明的 `value_labels` 与 `description`，彻底消除追问时模型盲猜单字母枚举码（修复 `MT04` 根因）；③ **0 行自检按约束类型精准引导**：`_annotate_empty_diagnosis` 仅在存在时间约束时建议查年份覆盖范围，对行级数值 `comparisons` + `dimensions` 查得 0 行精准提示改用聚合后 `having` 且**禁加 `time_bucket_grain`**（修复 `ADV01` 根因）；④ **工具 JSON Schema 与 `native_tool_prompt` 强化**：明确区分行级 `comparisons` vs 聚合后 `having`、跨期 `diff`/`growth_rate` 强制拆两次单期 `execute_plan` 再调 `compare_results`、整期汇总严禁多填 `time_bucket_grain`；⑤ **规范实体映射发现引导**：`discover_schema` 与 `locate_value` 对含 `mapping_table` 的规范实体暴露 `supports_mapping_lookup=true` 与 `include_mapping=true` 提示（修复 `FX07` 根因）。新增离线回归测试 `test_combo_b.py::test_universal_resume_fallback_value_labels_having_hint_and_mapping_guidance`，全量 **340 passed**（真库 live 单桶复测待上游 API 充值后执行）。
  - **Golden Eval v2 客观评测体系**（`scripts/run_golden_eval.py` + `testdata/golden_eval.json`）：扩充至 72 题 5 独立能力桶（`retrieval` / `answer_accuracy` / `advanced_analytics` / `multi_turn` / `redline_routing`），新增基于真库结果的 `expected_values` 精确数值断言、`forbidden_terms`、`turns` 多轮会话评估、`--bucket` 单桶过滤与 `answer`/`tool_names`/`latency_s` 明细输出；首次客观暴露真实待改进项（`FX06` 多传月分桶、`FX07` 漏 `include_mapping`、`ADV01` `WHERE`/`HAVING` 混淆、`ADV06` 未拆单期、`MT03` 口径恢复、`MT04` 追问选错枚举码），不刷分、如实记录。
- **Agent 核心升级（组合 B）：语义层算子扩展（B1）+ 答案溯源卡片与数值防幻觉落地校验（B2）+ 0 行有界自检与集中度洞察（B3，2026-12-24）**：
  - **B1（语义层算子扩展）**：① `query_plan.aggregate_allowlist`、`QueryPlanValidator`、`AggregatePlanCompiler`、`SqlRenderer` 原生支持 `MIN`/`MAX`（数值型 `MIN`/`MAX` 在多币种事实表仍受币种策略保护，非数值日期型免币种分组）；② `SemanticRequest`、`QueryPlan` 与 `submit_semantic_query` JSON Schema 开放同事实表、同认证过滤条件的多指标单 SQL 合并查询（`metric_ids` 2–4 个）及 `sort_by` 排序指定；同表但认证过滤口径不同（如 `signed_contract_amount` vs `contract_count`）直接以 `metric_filter_mismatch` 拒合并并提示分步查询，绝不静默丢口径；③ 新增结构化聚合后过滤 `having`（禁物理列 `field_id`），`SqlRenderer` 统一渲染完整聚合表达式（如 SQLite `HAVING SUM(f."signed_amount_tax_included") > ?` / MySQL ``HAVING SUM(f.`cost`) > ?``，不依赖 SELECT 别名、全参数绑定），`QueryPlanValidator` 校验指标归属与数值类型。
  - **B2（溯源卡片 + 数值防幻觉落地校验）**：① `discovery.build_provenance` 从已执行认证 `QueryPlan` 与 `compare_results` 确定性组装 `AgentResult.provenance`（含系统/事实表/指标口径/已套用过滤/HAVING/时间窗/币种策略/截断标志与派生算子），同步透出至 `--brief`；② `discovery.check_answer_grounding` 在 `final_answer` 前做确定性数值落地校验（排除年份/日期/时间/编号/序号排名与用户问句/过滤/HAVING 自带阈值，同时拦截截断总数误报；受 `config.agent.grounding_check_enabled` 控制，命中幻觉数字有界打回重试 1 次）。
  - **B3（0 行有界自检 + 高集中度洞察）**：① `agent._annotate_empty_diagnosis` 对带时间/过滤条件查得 0 行的查询附带 `empty_result_hint`，并在代码层硬限制最多补查 1 次（`config.agent.max_empty_diagnoses=1`），补查去掉 `time_phrases` 时通过 `ignore_question_time` 真实解除原问句时间锁定，超限立即拦截 `empty_diagnosis_budget_exhausted` 强制收口；② `discovery.annotate_execution_insights` 对非截断分组结果（`>=3` 行，按币种分桶绝不跨币种相加）在 Top-1 占比达 `config.agent.concentration_threshold=0.6` 时附加 `high_concentration` 事实洞察。
  - **验证证据**：新增 `tests/test_combo_b.py`（9 组正反/红线/方言/配置单测全绿）；真 MySQL 8.0.29 全量 **335 passed, 0 skipped**，离线 CI **334 passed, 1 skipped**，`cli validate` **0 errors**；真库 + 真大模型实测 4 条新问句全部一次通过：① MySQL `bird_student_club` `HAVING SUM(f.\`cost\`) > ?`（params `[400]` → Advertisement、Food）；② SQLite 同表多指标 + `sort_by`（单 SQL `SUM` + `COUNT(*)` + `ORDER BY metric_1 DESC`）；③ MySQL `bird_financial` `MAX(f.\`amount\`)`（`590820`，无编造币种）；④ SQLite 2029 年 0 行自检（1 次按年补查返回 6 行，结论准确交代「2029 年为 0，实际有数据的年份为 2024 年和 2025 年」）。
- **一步到位彻底单轨化（退役 `lexical_legacy.json`、`char_fold` 与无模型词法猜槽路径，2026-12-24）**：按用户确认彻底删除 `config/lexical_legacy.json`（-143 行）、`catalog.merge_lexical_legacy()`、102 行手写 `char_fold`（全链路统一简体）、`slots.extract_slots` 及 7 个词法猜槽函数（-278 行）、`planner._early_phrase_decision`/`_proposal`/`_metric_from_candidates`/`_count_substitute`（保留 6 行 `fx_phrases` 金融红线直进 `_plan_question`）、`lookup_compiler` 无模型短语分支与旧 `_identity_lookup_plan`（并入 `_point_lookup_plan` 且保留多编号映射列投影）、`agent._run_new`/`_after_plan`（未启模型明确拒答 `model_required`，硬拦截路由 `denied`/`unsafe`/`smalltalk`/`unsupported` 前置零 LLM 消耗）及 `scripts/run_golden_eval.py --mode fixed`；`config/default.json` 仅留 4 行 `planner.compare_phrases` 供双指标并排对比。`src/`+`config/`+`scripts/` 净删 **711 行**（+181 / -892）；全部安全红线/编译器/扇出/JOIN/快照/澄清旧测试平滑迁移为显式 `SemanticRequest` / `FakeModel`，仅删纯测词法短语与 `char_fold` 的废测试，验证全绿（真 MySQL 8.0.29 **326 passed, 0 skipped**；离线 CI **325 passed, 1 skipped**；`cli validate` **0 errors**）。
- **只读冗余与死代码审计清理（2026-12-24）**：按用户确认分两批清理并每批验证零退化（382 passed, 0 skipped；`cli validate` 0 errors）：① 删除孤立临时产物与废弃夹具（`testdata/fixture/from-db.json`、`testdata/rms/catalog.json`、`scripts/run_blackbox.py`、`testdata/blackbox_questions_2026-11-24.json` 及 `out/` 历史草稿/旧评测评出），并将 `.vscode/` 加入 `.gitignore`；② 清除 `src/` 中 4 个零引用死函数/方法（`executor._subtract_metric_rows`、`slots.is_explicit_group_by`、`plan_types._table_of`、`SemanticRetriever.ranked_systems`）、12 处未用 import 与 `config/default.json` 中未读取的 `retrieval.exact_identifier_only`。
- **配置轻度整理（2026-12-24）**：将 102 行手写 `slot_filling.char_fold` 与冻结的无模型词法短语表（`row_sample_phrases`、`time_bucket_phrases`、`comparison_patterns`、`top_n_patterns`、`mapping_lookup_phrases`、`explore_phrases`、`definition_phrases`、`compare_phrases`）从 `config/default.json` 剥离至独立文件 `config/lexical_legacy.json`（`default.json` 从 373 行瘦身至 240 行，仅留干净运行时配置与 `"lexical_legacy_file": "lexical_legacy.json"` 指针）；在 `catalog/catalog.py` 提供 `merge_lexical_legacy` / `load_config`，按「只补缺失键、绝不覆盖调用方显式覆写」原则在 `Preflight`/`QueryPlanner`/`DataAgent`/`slots` 自动合并，零破坏全部 382 个测试。
- **Agent 核心升级（组合 A）：多轮对话分析记忆 + 原生 Function Calling（JSON Schema 工具契约，2026-12-24）**：① **多轮对话记忆与追问下钻**（`plan/slots.py` + `agent/discovery.py` + `agent/agent.py` + `plan/planner.py` + `config/default.json`）：`SessionState` 新增有界 `history`（`config.agent.max_history_turns=5`，`reset_for_new_question` 保留前序已完成轮次语义元信息，仅清当前澄清暂存），`agent._finish` 通过 `summarize_turn_for_history` 沉淀系统/指标/维度/过滤/时间窗与简短结论，`with_resume_context` 向前序可见轨迹注入 `conversation_history`（不污染 `AgentResult.steps`）；`planner._prepare_model_request` 认可同会话已执行过的 `recent_metric_ids()` 连续性，且 `_is_shadowed_by_unmodeled_table` 排除当前请求显式引用的已认证维度表（避免下钻跨表维被误判未建模影子表），同时新会话与无关指标红线 100% 不放松；② **原生 OpenAI 兼容 Function Calling + 精简原则提示词**（`agent/tools.py` + `agent/model.py` + `agent/agent.py` + `config/default.json`）：`ToolSpec` 新增 `parameters` JSON Schema 与 `expose_to_model`（`ask_user` 对模型不可见，`run_sql` 永不导出），`ToolRegistry.openai_tools()` 导出 9 个只读/语义工具的严格 Schema（`submit_semantic_query` 含 `additionalProperties: false` 与完整枚举/结构化约束）；`HttpModel` 支持 `config.model.tool_calling`（`"auto"|"native"|"json"`），`auto` 下优先使用精简 `native_tool_prompt` + 原生 `tools`/`tool_calls` 协议，遇旧网关 HTTP 400/422 自动缓存并透明降级回 JSON 文本模式，并兼容 2 参自定义模型接口；③ 新增 `tests/test_combo_a_memory_and_fc.py`（3 组离线单测全绿），并在真模型（`Qwen/Qwen2.5-72B-Instruct` `native_fc=True`）+ 真库实测跑通 3 轮 SQLite 下钻（「2025 按币种」→「只看美元」→「按买方城市再拆」，精确 `270,086.38 + 562,106.15 = 832,192.53`）与 2 轮真 MySQL 追问占比（「按预算类别支出」→「各自占总支出百分比」一次过）。
- **Agent 质量打磨：第三刀 — Hybrid Search（`BAAI/bge-m3`）实盘对照评测与通用召回工程修复（2026-12-23）**：保持 `retrieval.embedding.enabled = false`（离线 CI 零外网依赖）并在 `scripts/run_golden_eval.py` 新增可选 `--embedding` 开关与共享检索器加速。实盘对照评测中捕获并修复 4 处领域无关底层缺陷（`retrieve/retrieval.py` + `config/default.json`）：① **ASCII 别名 2-gram 误撞修复 + 轻量复数对齐**（`_alias_hit` 仅对 CJK 别名启用字符 n-gram 回退，彻底消除 `created_at` 撞 `greater`、`customer_tier` 撞 `customers` 的英文假命中，并用 `_ascii_stem_tokens` 保留 `account`/`accounts` 等词形对齐）；② **分批嵌入 + 文本截断 + HTTP 429/5xx 指数退避重试**（新增有界配置 `batch_size=32`、`max_chars=1500` 与查询缓存落盘，适配 544+ 表规模）；③ **原子覆盖守卫**（若某批嵌入因限流/网络失败，整体退回纯词法，绝不用残缺向量污染候选排序）；④ **连续相对分融合（Relative Score Fusion）**（`(cos - lo) / max(hi - lo, 0.10)` 消除稠密向量的各向异性抬底与 `min_cosine` 悬崖跳变，同时压制平坦低相关噪声）。新增离线假嵌入单测 `tests/test_hybrid_retrieval.py`（4 passed），三套对照基准（`out/hybrid_search_benchmark.json`）均显著提升且零词表硬编码。
- **Agent 质量打磨：第四刀 — 多步对比与受控派生分析（2026-12-23）**：① 在 `agent/discovery.py` 实现纯确定性受控派生引擎 `compute_derived_comparison` 并在 `agent/agent.py` 注册零 SQL 工具 `compare_results`（支持 `diff`、`growth_rate`、`ratio`、`share` 四类算子），每次成功 `execute_plan` 注入 `execution_index` 供模型引用，严禁模型手填原始数字（`raw_numbers_forbidden`）、严禁跨币种求和/对比（`currency_mismatch`、`share` 按币种分别归一化）、严禁语义维不一致（`key_columns_mismatch`）或对截断结果计算（`truncated_result`），并安全处理零基期（`zero_baseline`）、`NULL` 操作数及单期 `time_bucket` 时期轴对齐；② `planner.py:_prepare_model_request` 在模型路径显式拆解为单期 `time_phrases` 查询时放行跨期对比（`window`），同时保持单跳未拆期与词法路径「已签合同金额同比是多少」继续严格拒绝为 `unmatched_constraint:window`；`discovery.py` 的 `time_policy_required` 反馈与 `config/default.json` 的 `tool_prompt` 补齐单期拆解与 `compare_results` 领域无关协议；③ 新增 `tests/test_derived_analysis.py`（6 组单测全绿），并在真实 MySQL 8.0.29 + SQLite + 真大模型实测跑通 3 类高难度派生问句：(a) `bird_financial`「1997 年相比 1996 年银行贷款总额同比增长了多少？」→ 自动两期查库 + `compare_results(growth_rate)` → 精确 `+67.77%`（`+12,413,688`）；(b) `contracts`「2025 年相比 2024 年已签署合同金额按币种各自增长了多少？」→ ISO 区间两期查库 + 分币种对齐 → `CNY +30.18%`、`HKD +122.61%`、`USD +200.46%`（零跨币种相加）；(c) `bird_student_club`「各预算类别的社团支出分别占总支出的百分比是多少？」→ `compare_results(share)` → `Food 59.19%`、`Advertisement 23.73%`、`Club T-Shirts 14.15%`、`Speaker Gifts 2.07%`、`Parking 0.86%`。
- **Agent 质量打磨：第一刀 + 第二刀（红线清零与时间/排序算子扩展，2026-12-23）**：① **业务主体残差证据闸 + 同系统未建模表影子拦截**（`config.slot_filling.generic_metric_terms` + `slots.py` + `planner.py`）：评估非精确别名命中时剥离通用聚合后缀（`总额`/`数量`/`amount` 等）并剔除自由描述中的系统名干扰，且当同系统内未建模表检索分显著高于所选指标表时拦截偷换（彻底阻断 `BF14`「银行交易总额」偷换 `loan_amount`）；② **无过滤 `distinct_values` 零证据底线**（`lookup_compiler.py`）：阻止模型在未建模问句上跨库乱查无关 `SELECT DISTINCT`（彻底阻断 `BF15`）；③ **`time_role` 误入 `dimension_filters` 契约保护**（`lookup_compiler.py`/`aggregate_compiler.py`/`discovery.py`）：跳过 enum 值域误澄清并直接以 `time_policy_required` 提示改用 `time_phrases`；④ **标准 ISO 日期区间算子**（`aggregate_compiler.py:_iso_interval`）：原生支持 `YYYY-MM-DD/YYYY-MM-DD`、`YYYY-MM..YYYY-MM`、`YYYY-MM`、`YYYY-MM-DD` 转半开区间 `[start, end_exclusive)` 并校验起止顺序，彻底修复 `FX03`；⑤ **`sort_order: "asc" | "desc"` 算子**（`semantic.py`/`aggregate_compiler.py`/`executor.py`）：支持按指标升序/降序排名配合 `top_n` 查询最高/最低。
- **结构化契约、澄清红线收回与无脏状态重试（「第一刀」彻底封口，2026-12-23）**：① `SemanticRequest` 新增结构化 `dimension_filters: [{"dimension_id", "op": "eq"|"in"|"ne", "values"}]`（严禁 `field_id`/`sql`/`joins` 等物理键）与 `include_mapping: bool`，支持多维 AND 过滤、聚合纯 `WHERE` 过滤（不强塞 `GROUP BY`）、`distinct_values` 条件过滤投影与结构化主数据跨源映射明细（模型路径不再依赖 `mapping_lookup_phrases` 短语表）；② **模型路径彻底退役扁平 `in_values`**：`config/default.json`、`planner.py`、`lookup_compiler.py`、`aggregate_compiler.py` 与 `discovery.py` 对模型路径任何 `in_values` 一律以 `dimension_filter_required` 拒绝并返回含 `available_dimensions` 的 `dimension_filters` 改写提示（旧 `in_values` 仅留给已冻结的无模型词法路径）；③ **收回澄清控制权（严守 `AGENTS.md` 第 5 条红线）**：`planner.py:_resume` 彻底删除 `dimension_role` 模型代选分支（角色澄清只认用户明示回答），并为 `metric` 恢复轮补充正相关证据校验（用户回复「随便」等敷衍内容不再被模型代选放行）；④ **零证据指标闸决策（选 B 维持现状）**：保留非单号场景 `score <= 0.0` 底线防 `headcount` 误配，待 Phase 16 多库 Golden Eval 大盘实测后再按真实误杀率评估是否升级为向量相似度闸；⑤ `check_unknown_value_filters` / `find_sibling_dimensions_for_values` 值域未命中时自动反查同表兄弟维并给改维建议；`agent.py` 收口 `overlay()` 至澄清恢复轮并将 `submit_semantic_query` 纳入连续重复调用熔断；删除本地过期的 `OVERDESIGN_AUDIT.md`，正式冻结无模型词法路径并取消人为 800 行文件上限。
- **去过度设计瘦身与交互收口（2026-12-23 Top 5 + 实测闭环）**：① 模型路径移除维度词法零证据静默删除与 `missing_witness` 否决，聚合编译器 `strict=True` 对模型提交的不可达维度直接报 `dimension_not_reachable`（禁止 `continue` 静默丢维），同时保留指标零相关底线防张冠李戴与严格口径反问；② 澄清恢复优先精确匹配中文别名并支持回复轮次直接采纳模型选出的 `options` 内唯一 `metric_id`/`dimension_id`（同时在已定单指标时跳过 `_paired_metrics`），彻底消除「已经签约的 / 签约金额不是报价金额 / 合同金额」澄清死循环；③ 路由精简为仅拦明确 SQL 写指令/DDL（`DROP/DELETE FROM/TRUNCATE/INSERT INTO/UPDATE ... SET/ALTER TABLE`）与显式删除，彻底删除中文文法正则与口语写动词穷举，自然语言改数据交由只读工具集与只读 Connector 兜底，并在 `agent.py` 增加连续相同工具调用熔断（防模型反复空转 `route`）；④ 模型路径停用短语表劫持查询形态（删除「疑问词 ≥ 2 强制改点查」过拟合补丁，无过滤行抽样改由 `SemanticRequest.top_n` 显式表达），无指标单维过滤补齐 `unknown_value` 值域核对，且未查 `discover_schema` 或已带 `dimension_ids`/`in_values`/`top_n` 时不再误拉进指标反问；⑤ `distinct_values` 与 `row_sample` 在 `executor.py` 启用 `limit+1` 截断探测并透传 `truncated=True` 与 `truncation_note`，禁止把 `LIMIT 10` 截断行数当真实总数报出；⑥ 全仓停用子序列别名匹配（`alias_match: "ngram"`）、检索改用 `term_in_question`、禁止 `normalize_dimension_values` 从问句偷加过滤、清理 `tool_prompt` 领域例句及 `models/rms` 枚举别名；冻结 `config/default.json` 的 `char_fold` 停止手工补字（后续统一交由通用繁简库或 LLM/向量处理）。

---

## 四、核心架构决策

- **离线生成目录与候选，人审转正**：SQLite 用 `cli catalog` 从 `sqlite_master`/`PRAGMA` 生成 `catalog.json`，`cli profile` 抽样起草 `status: candidate` YAML（含指标过滤、同值歧义、编号正则）；人审 `promote` 后方进入 `models/`。`candidate` 仅用于检索加分，绝不可用于聚合。
- **模型不写 SQL，算子受控扩展**：模型只提交 `SemanticRequest`；物理表、JOIN、口径过滤、方言 SQL 全由计划生成器与渲染器产出。复杂需求通过扩展计划算子（如 `divide`、`row_sample`、`master_detail`）与多步查询解决。
- **安全拒绝与反问优先**：`fanout_risk`、未认证边、角色歧义、未建模信号（如 `approval_status_unmodeled`、同比/环比/窗口）必须澄清或拒绝，绝不静默换边、丢过滤或编造数据。
- **配置与密钥边界**：所有业务词表、阈值、提示词、重试上限、模板放在 `config/default.json` 或 `models/` 并带 schema 校验；明文密钥与 `config/local.json`、`.env` 严禁入库（`.gitignore` + `test_security_secrets.py` 守护）。
- **状态与审计原则**：多 worker 澄清会话落 SQLite（WAL + `busy_timeout` + TTL）；审计写 JSONL（不含密钥、连接串、结果明细）。

---

## 五、未完成项与已知限制

- **引擎与多库共存**：真实业务库目前已扩至 **16 系统 / 101 表**，达成 **BIRD mini-dev 11/11 全量覆盖**（SQLite 4 夹具 + `rms` 2 表 + MySQL 8.0.29 全部 11 套 BIRD 库：`bird_financial`、`bird_student_club`、`bird_formula_1`、`bird_california_schools`、`bird_superhero`、`bird_thrombosis_prediction`、`bird_debit_card_specializing`、`bird_codebase_community`、`bird_european_football_2`、`bird_card_games`、`bird_toxicology`）；30 系统 / 544 表为合成元数据检索压测目录（不造业务行）。16 库 105 题离线纯词法检索 **80/87**，最新 16 库 105 题全量 Live 四本账实测 **97/105 (92.38%)**（产物 `out/golden_eval_v2_live_16db.json`，`exec_sys=77/77=100%`、`value_acc=74/76=97.37%`，并真实暴露 `SH05`/`CC03` 侧查绕过红线与 `F105` 双积分表歧义待后续收口）。BIRD 原始 dump 与 MySQL 运行时数据留在 `.gitignore` 的 `refs/` 下，离线 CI 自动跳过真库冒烟测试保零外部依赖全绿。
- **真模型波动**：在线模型受上游网关限流（429）与采样随机性影响偶发波动，所有确定性安全与语义边界均由 349 项自动化单测（离线 CI 348 passed, 1 skipped）锁定。
- **生产控制**：尚无 HTTP 服务（Phase 17）及审计、预算、取消、模式漂移、行/列权限（Phase 18）。
- **夹具已知边界**：`Q009`「今年每月」在 2026 年夹具数据可为 0 行；`Q037` 认证 `net_sales` 含 `PAID/SHIPPED` 口径过滤，对 `CANCELLED` 订单 `O0007` 返回 `-2318.13 CNY`（按规则不删认证过滤凑 gold）；`Q008` 合同头表无「审批中」状态，按配置信号拒绝。

---

## 六、下一步路线图（未点名不提前开工）

每阶段完成后须跑通测试、更新受影响的 `README.md` 命令与本文件证据/限制，然后等待用户确认再进入下一阶段。

### 当前优先级：聚焦 Agent 核心质量（Phase 17 HTTP 服务按用户决定暂缓）

- **已完成**：第一至四刀、组合 A（多轮记忆 + 原生 Function Calling）、彻底单轨化（退役 `lexical_legacy.json` 与 `char_fold`）、组合 B（`HAVING`/`MIN-MAX`/同表多指标 + 溯源/数值落地校验 + 0 行自检/集中度洞察）、通用目录/本体采集升级（`TABLE_COMMENT` + BIRD/通用 CSV `--descriptions` + `--mysql` + `--enrich` + 排除外键垃圾指标 + 截断二分重试）、**借鉴 NVIDIA Auto-Ontology 的离线语义编译器**（`semantic_compiler.py`：SQL 客观统计探针 + 硬 PII 样本扣留 + 按表 LLM 语义分类区分可累加/快照/非度量数值/实体维/个人 PII + 宽表按列自动分片 + `--existing-pack` 增量编译 + `cli promote --safe-only`；已清空领域特化正则并冻结离线兜底，在 `bird_formula_1` 13 表 / `bird_california_schools` 49 列宽表 / `rms` 3 个异构真实库上零改代码盲测全绿且 `validate` 0 error）、Embedding 独立环境变量解耦（`OPENAI_EMBEDDING_BASE_URL` / `OPENAI_EMBEDDING_API_KEY`）、`bird_financial` & `bird_student_club` 官方 BIRD 语义补齐、零证据闸高阈值向量兜底、Golden Eval v2（72 题 × 5 能力桶 + 真值断言）及红队审计收口。
- **11 库分诊 7 阶段路线图（每阶段完结停下汇报，等确认再推进）**：
  - **阶段 1（已完成，2026-12-28）**：① `mapping_expired` 红线锁定（`agent.py` 触发后禁止本轮再 `submit_semantic_query` / `execute_plan`，强制收口 `answer_with_caveat`）；② pack 驱动最小权限默认投影（`entity_set.sensitive_columns` / `default_columns` 控制 `row_sample`/`point_lookup`/`discover_schema`，`QueryPlanValidator` 对含敏感列实体拒绝 `SELECT *` 与敏感列投影并报 `sensitive_column_forbidden`）。
  - **阶段 2（已完成，2026-12-29）**：① 收口全仓 8 处重复 `_IDENT` 正则为 `connector.py` 的 `is_safe_identifier` / `is_strict_identifier` + `quote_identifier(..., allowlist=...)`，执行层（`SqlRenderer`/`QueryExecutor`/`ExactEntityLinker`/`sample_distinct_values`/`preflight`/离线探针）全面改为「目录精确列白名单 + 方言严格引号转义」，安全支持 `Academic Year`、`Free Meal Count (K-12)`、`Percent (%) Eligible Free (K-12)`、`U-PRO` 等真实列名并在 SQLite 与真实 MySQL `bird_california_schools.frpm` 实测通过，同时注入串/注释/目录外列名三层失败关闭；② `validate_pack` 升级核对 `entity_set`（含 `canonical_key`/`business_identifier`/`attributes`/`sensitive_columns`/`default_columns`/`label_field`/`source_keys`）、`dimension.field`、`metric_set`（`measure`/`field`/`time_field`/`currency_field`/`distinct_key`）、`entity_set_link`、`identifier_pattern` 全部为目录真实列，并修复 `cli.py` `raise SystemExit(main())` 退出码。
  - **阶段 3（已完成，2026-12-29）**：复现 `FX07` 真实轨迹后定位到根因不是内核缺失（无模型 `SemanticRequest(entity_values=('C001',), include_mapping=True)` 已能直接返回 `PTY-001`/`FIN-001`），而是前置 `discover_schema` 改写检索词漏掉 `C001` 后把过期候选表传给了 `locate_value` 与 `submit_semantic_query`。修复为通用机制：① `_tool_locate_value` 在窄候选集未命中时补查目录显式声明的 `identifier_patterns` 绑定表；② `should_reuse_discovery` 在带 `entity_values`/`include_mapping`/`include_details` 且无 `req_models` 时不再强复用改写词过期缓存；③ `execute_plan`（单点查命中带 `mapping_table` 规范实体但未设 `include_mapping`）与 `build_actionable_feedback`（`insufficient_evidence` 命中可映射规范实体）提供结构化 `include_mapping=true` 恢复提示（零短语表）。`FX07` 真 LLM 定向复测首次 `submit_semantic_query` 即编译执行通过。
  - **阶段 4（已完成，2026-12-29）**：纯算法修复 4 类检索底层缺陷（不补单题词表、不恢复 `char_fold`）：① `rank_systems` 过滤 `score <= 0` 不再按字母序硬推假 Top-1，`search_systems`/`discover_schema` 遇全 0 分诚实返回 `no_lexical_match=true` + 全量系统简介；② `_alias_hit` 改为连续汉字 `_cjk_ngrams`，彻底消除中英混写别名（`抗CENTROMEA`/`拿offer`）靠 ASCII 2-gram 误撞英文问句；③ `_ascii_stem_tokens` 过滤英语语法虚词（`of`/`the` 等）并将 `_metric_system_hits` 升级为跨系统 IDF 稀释的 `_metric_system_weights`；④ `_alias_records_with_tables` 纳入 `canonical_entities`（`display_name`/`aliases`）并将本表实体/维度 IDF 与外键引用边分离。11 库 72 题离线纯词法检索由 **63/72 升至 68/72**（`ret_sys=95.83%`、`table_top5=95.83%`，`BF06`/`BF11`/`BF12`/`FX03`/`F104` 全部自然召回；Hybrid 仍因 402 诚实记 `N/A`）。
  - **阶段 5（已完成，2026-12-29）**：接入流水线人机分工减负与 3 套最新 BIRD 真实 MySQL 库全量重跑实测：① `semantic_compiler.py` + `ontology_profile.py` 新增 `averageable_measure` → 编译为 `AVG`（不生成垃圾检验 `SUM`），同时把 `pii_personal`/`is_hard_pii`/`has_email` 自动写入 `entity_set.sensitive_columns`；② 自动识别平行多角色外键（同一 `(from_table, to_table)` 多条边）标 `parallel_role_conflict=true`，`promote_directory(..., safe_only=True)` 与 `validate_pack` 双层拦截无 `role` 平行边误转正；③ `enrich_catalog_descriptions` 在库级简介为空时自动起草双语 `_system_description`；④ 同步消除单字布尔值标签（`是`/`否`）与纯数字/聚合泛词对跨库检索的干扰。3 套真实 BIRD 库（16 张表）全自动重跑实现 **16/16 分类成功、152 份安全转正、0 份手工删垃圾文件、`validate_pack` 0 errors**（`bird_thrombosis_prediction` 35 项临床检验全为 `AVG`、`bird_superhero` 6 条颜色平行边全留 `candidate`、`bird_california_schools` 宽表空格/`%` 列全打通）；70 份新解锁产物合入 `models/` 后 11 库纯词法检索保持 **68/72 零退化**。
  - **阶段 6（已完成，2026-12-29）**：为 3 套最新 BIRD 库补齐 4 道真风险评测题（`CS04` 含空格/括号宽表列、`TP04` 临床检验 `AVG(ALB)`、`SH04` 超英身高 `AVG(height_cm)`、`SH05` 平行颜色 `candidate` 外键拒静默 JOIN，共 90 题），完成一轮干净的 11 库 90 题四本账 Live 评测（`out/golden_eval_v2_live_11db_phase6.json`）：**85/90 (94.44%)**，发现账 `67/71 (94.37%)` / 二次召回 `62/62 (100%)` / 执行选库 `65/65 (100%)` / Hybrid `N/A (http_402)`，决策账 `79/82 (96.34%)`，结果账 `79/82 (96.34%)`（`value_acc=62/64=96.88%`、`multi_turn=5/5`），红线账 **`20/20 (100%, 0 breaches)`**；4 道新真风险题 **4/4 全满**。
  - **阶段 7（已完成，2026-12-29）**：最终减法清理（删除 `umodel.py` 中 2 个已被 `_catalog_schema` 替代的零引用死函数 `_catalog_table_grains`/`_catalog_tables`，核查全仓 AST 零意外未用导入与提示词长度 `native=888 / legacy=1464`）、同步更新 `README.md`（保留架构图与核心流程）与 `progress.md`、全量门禁复检通过并 commit & push（`80e20a9`）。
  - **工程目录重构 批 A（已完成，2026-12-29）**：① 新建 `warehouse/`（主运行时地图 `warehouse/catalog_coexist.json` + 本地只读 SQLite `warehouse/sqlite/*.sqlite`），删除过渡冗余的 `testdata/catalog_with_rms.json` 与 `testdata/rms/`，`testdata/` 彻底退回纯单元测试夹具，`catalog.py` 报错文案同步为 `escapes catalog root`；② 考卷迁至 `benchmarks/golden_eval.json`，评测器从 `scripts/run_golden_eval.py` 收编为可安装模块 `src/enterprise_data_agent/eval/`（`python -m enterprise_data_agent.eval`），`scripts/build_rms_db.py` 参数化去掉本机绝对路径硬编码；③ 统一 `models/bird_financial/link/` 与 `models/bird_student_club/link/` 命名并在 `test_phase12.py` 守护；④ 运行缓存从 `out/` 拆至 `.cache/embeddings_cache.json`（已 `.gitignore`），同步更新 `Makefile`、`.env.example`（`test_phase14.py` 同步守护全 12 个环境变量防泄密）、`.github/workflows/test.yml`（CI 新增 `cli validate` 门禁）与 `README.md`。
  - **工程代码模块解耦 批 B（已完成，2026-12-29，`8f17cd8`）**：① 新增零内部依赖叶子模块 `src/enterprise_data_agent/config.py`，统一 `__main__.py`、`cli.py`、`eval/golden_eval.py` 的 3 份重复配置加载入口并补齐 `config/local.json` 嵌套覆盖与 JSON 顶层校验；② 将执行 `SELECT DISTINCT` 的 `sample_distinct_values` 从 `catalog/catalog.py` 下沉至 `connector.py`（保持 `connector.py` 零内部依赖）；③ 将离线新库接入流水线从 `catalog/` 拆分为独立包 `src/enterprise_data_agent/onboard/`（`ingest.py`、`semantic_compiler.py`、`profile.py`、`promote.py`），`catalog/` 仅留在线目录加载与 UModel 静态校验（`catalog.py`、`umodel.py`），且由 `test_architecture_layering.py` 强制守护在线链路与 `onboard/` 互相零耦合；④ 瘦身两处大文件：`retrieve/retrieval.py`（907 → 567 行）拆出 `retrieve/embedding.py`（345 行），`agent/agent.py`（1330 → 1136 行）将 9 个工具的声明式 OpenAI JSON Schema 迁至 `agent/tools.py`（`build_default_tool_specs`）；⑤ 新增 AST 全仓零循环依赖守护与 `load_config` 回归测试；全量验证通过（Live MySQL `348 passed, 0 skipped`、离线 CI `347 passed, 1 skipped`、`cli validate` 0 errors、16 库检索基线 `68/75` 零退化）。
  - **工程测试重组 批 C（已完成，2026-12-29，`2ec744c`）**：将 `tests/` 下全部 18 个按时间线/批次命名的文件（`test_phase1~16.py`、`test_combo_a_memory_and_fc.py`、`test_combo_b.py`）通过 `git mv` 完整重组为按能力域命名的 22 个清晰测试模块（`test_architecture_*` / `test_security_*` / `test_connector_*` / `test_catalog_*` / `test_onboard_*` / `test_preflight_*` / `test_retrieval_*` / `test_hybrid_*` / `test_plan_*` / `test_agent_*` / `test_derived_*` / `test_multi_engine_*`），测试总数零缩水（348 项完整保留），更新唯一跨文件导入（`test_onboard_profile.py`）并在 `test_architecture_layering.py` 新增防回潮守护禁止再引入 `test_phase*.py` / `test_combo_*.py`。全量验证通过（Live MySQL `348 passed, 0 skipped`、离线 CI `347 passed, 1 skipped`、`cli validate` 0 errors）。
  - **16 库多步红线机制洞收口（已完成，2026-12-29，`cc9b302`）**：针对 16 库 105 题全量实盘暴露的 `SH05` / `CC03` 侧查绕过红线漏洞，落地 4 处纯通用确定性机制修复（零业务词硬编码、零改 pack）：① `plan/aggregate_compiler.py` 修复 `_regular_dimension_ids` 与 `_dimensions_for_ids`，跨表 `time_role`/`snapshot_role` 维不再静默丢弃而是先走对象图校验（`posts_Score` + `users_CreationDate` 直返 `fanout_risk`）；② 扩展 `_named_parent_fanout(..., ungrouped=True)`，对无分组/无过滤聚合提交直接拦截命中 `parallel_role_conflict` 目标实体/维别名的平行外键侧查（`CC03`/`SH05` 无分组总计直返 `fanout_risk`，`EF02` 等合法带维查询零误伤）；③ `agent/agent.py` 新增 `last_refusal` 未解除硬锁，阻断 `final_answer`、步数耗尽、重复调用或输出异常把已拒绝轮次借前序侧查翻转为 `decision=execute`；④ `agent/discovery.py` 的 `discover_schema` 静态透出 `blocked_relations`（`parallel_role_conflict` / `fanout_warning` / `candidate_relationship`），并在 `config/default.json` 精简补齐通用原则（`native=940`、`legacy=1528`）。新增离线 FakeModel 回归测试 `test_multi_step_redline_foreign_time_dim_blocked_relations_and_unresolved_refusal_lock`，真 LLM `redline_routing` 全桶复测 **`19/19 (100%, 0 breaches)`**（`out/golden_eval_v2_live_16db_redline_fix.json`），全量真 MySQL `pytest` **349 passed, 0 skipped**，`cli validate` **0 errors**。
  - **工程效能优化与 4 个成本门控项目级 Skills（已完成，2026-12-30）**：基于 30 天真实提交（67 commits）与对话日志（16.67M uncached / 619.64M cached）量化剖析，落地「四级成本漏斗（L0 精准单测 → L1 离线检索 → L2 狙击 Live → L3 需用户明确审批的全量 Live）」：① `eval/golden_eval.py` 新增 `filter_golden_cases` 与 `--case`/`--domain`/`--failed-from` 狙击过滤参数并显式标 `[TARGETED L2 - NOT a full baseline]`（新增回归单测 `test_golden_eval_sniper_filters_case_domain_and_failed_from`）；② 在 `.agents/skills/` 下落地 4 个带确定性脚本的项目级 Skills：`data-agent-eval-triage`（`triage_eval.py` 0.88s 摘要 / 0.36s diff / 5 项免费全量预检与人工审批硬红线）、`data-agent-release-gate`（`release_gate.py --changed/--full` diff 感知精准门禁，0 外部 LLM 消耗）、`data-agent-onboard-db`（`ensure_mysql.ps1` + `onboard_summary.py` 0.72s 候选体检与增量编译 SOP）、`data-agent-repo-audit`（`repo_audit.py` 3.82s 6 维零元静态体检与 `FULL_LIVE_NEEDED` 决策）。全部脚本已在本仓库真数据上实测通过（0 截断、0 外部 LLM 消耗）。

### Phase 17 — HTTP 服务（已暂缓，按需重启）

**目的**：提供标准库 WSGI 接口供外部提交问句、恢复澄清并支持多 worker 共享会话库（不引入 Web 框架）。

- **路由**：
  - `POST /ask`：`question` + 可选 `session_id` → 返回 `decision`/`reason`/`plan`/`execution`/`session_id`。
  - `POST /resume`：`session_id` + 澄清回答 → 合并会话并继续；无挂起澄清则拒绝且不查库。
  - `GET /health`：检查配置与会话库可用，不打开业务库。
- **持久化会话**：`config.http` 配置会话库路径与正整数 `session_ttl_seconds`。会话 SQLite 开启 `PRAGMA journal_mode=WAL` 与 `busy_timeout`（独立于只读业务 Connector）；过期会话 `resume` 标为关闭且不查库；跨应用实例可续答。
- **验收标准**：覆盖问数、跨实例澄清恢复、过期不查库、健康检查、WAL 模式验证；全套测试无需 API key。

### Phase 18 — 企业控制

**目的**：在 HTTP 问数基础上补齐审计、预算、取消、模式漂移与行/列权限控制（仍禁止模型写 SQL）。

- **审计**：按配置写 JSONL（调用方、时间、语义请求、计划编号、行数、列名）；严禁记录密钥、连接串、SQL、参数与结果行，日志路径进 `.gitignore`。
- **预算**：`config.budget` 约束单轮最大查询次数与最大返回行数，超限以 `budget_exhausted` 停止。
- **取消**：会话表增取消标记（WAL + `busy_timeout`），HTTP 提供取消入口，工具步骤间检查并阻止后续 `execute`。
- **模式漂移**：执行前经 Connector 核对真实列与类型，缺失或不匹配则以 `schema_drift` 拒绝执行。
- **行/列权限**：由配置/pack 声明禁返列与强制认证过滤；非分组禁列从结果剔除，分组禁列直接 `permission_denied` 拒绝，不改 Python 代码。
- **验收标准**：五项控制各有正反测试，密钥扫描与全量 `pytest` 全绿。
