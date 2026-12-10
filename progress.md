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

Phase 1 到 Phase 15 已完成，`python -m pytest` → **311 passed**（2026-12-09，commit `d16517c`）。命令行默认 `model.enabled` 为 false，仍走固定工具顺序：路由、搜系统、搜表、定位编号、提交语义查询、执行计划。`enabled` 为 true 时由模型从这七个工具里选下一步，并提交 `SemanticRequest`（可带 `system_id`）。测试注入 `FakeModel`，不读 `base_url`，不访问网络。香港可挂起并在下一轮用同一 `SessionState` 恢复。`submit_semantic_query` 由 `QueryPlanner` 规划，**JOIN 由对象图计划生成器沿认证边走出**。单表「列出」走 `row_sample`，不算聚合。问句同时命中多个认证指标、又对不上一条口径时，澄清选项就是这些 id。业务库只经包根的只读 `connector.py` 打开。问句本体来自 `models/`。`testdata/fixture/legacy/semantic_model.json` 只给 pack 对拍，CLI 不打开它。

新的 SQLite 库不要手写 `catalog.json`。`cli catalog` 读 `sqlite_master` 和 `PRAGMA`，自己写出系统、表、列、主键和外键。`profile` 再按抽样起草实体、边、维、指标过滤、同值歧义和编号，全部是 `candidate`，写到 `--out`，不进 `models/`。人确认哪一个取值是正式口径、补上库里没有的业务叫法，再 `promote` 后放进 pack。`status: candidate` 的指标不会被拿去汇总；包里没写 `status` 的既有指标仍照常聚合。夹具里那份带说明文字的 `catalog.json` 只服务现有回归，不是接新库的做法。

计划形状已加宽：`COUNT DISTINCT`、同粒度 `divide`、IN+比较+时间+口径过滤可组合，另加单表 `row_sample`。未建模的同比/环比/窗口仍拒绝。默认不调用在线模型。`config/default.json` 的 `model.enabled` 为 false。打开后缺网关地址、模型名或密钥会分别以 `model_base_url_missing`、`model_name_missing`、`model_api_key_missing` 结束，不退回词法，也不猜一家供应商。

2026-12-09 黑盒 `testdata/blackbox_questions_2026-11-24.json`（评测日 2026-11-24）行为对上 7/20。已修：

- B10：问句里只有「合同金额」、没有消歧词时，模型点名 `signed_contract_amount` 不再当成已经澄清。
- B06：顿号切开的「谁 / 什么时候 / 分别」不再当成维度取值（`slot_filling.value_reject_markers`）。
- B08：后一次 `metric_not_certified` 不再清掉已经编译好的计划（`agent.retain_plan_reasons`）。`fanout_risk` 不在这张表里，仍直接停止。
- B13：问句点名 `order_to_items` 的别名（含「商品」「SKU」）时，不允许改按别的维去汇总订单金额，返回 `fanout_risk`。模型提交的维，别名不在问句里就丢掉。
- B04 的 `dimension_ids: ["currency"]` 不再报 `unknown_field`；币种分组仍走 `currency_policy`。

还没改：发票张数、客户等级计数、下单渠道是包里没有对应认证指标或维度。B16–B19 当时是网关 429。

B20：问句里的「是不是」不再挡住两个来源编号的对照。`FIN-` 编号绑到 `crm.customer_id_map.source_customer_id` 之后，FIN-002 和 PTY-002 走一次映射表 IN 点查，两条当前映射都指向 C002。上限是 `planner.identity_lookup_limit`。没有两个同源编号的定义问句仍是 `unresolved_definition`。

**还没有：** MySQL Connector、`rms`、BIRD。MySQL 的目录要等 Connector 能读 `information_schema`，然后走同一条 `catalog` 命令。候选边和抽样别名已能离线产出，但问句时不会自动升成 `known`。手动 workflow `.github/workflows/model.yml` 只在 `workflow_dispatch` 时检查密钥是否存在，不打印密钥，也不作为 PR 必须通过的检查。真模型 live 已跑过多轮（SiliconFlow Qwen2.5-72B，跑法见「给下一个 session 的第一件事」），逐题结果与各轮修复记录见下方各「live」节。

### 给下一个 session 的第一件事

**先读本节和下方各「live」节，再决定做什么。** `python -m pytest` → **330 passed**（2026-12-10，P0-1/P0-2/P1/P2 架构重构后全绿）。live 真模型 40 题跑法：`python out/run_live.py`（需 `.env` 里的 SiliconFlow 密钥，`DATA_AGENT_MODEL_ENABLED=true`，约 4 分钟，逐题写 `out/live-questions.json`，含每步 `{tool, accepted, reason}` 导出）。最近一轮 36/40：Q038 已修（见「2026-12-10 Q038 死循环修复记录」），残留 Q012/Q014（模型边界）+ Q021/Q031（本轮新波动，根因与可选方案见修复记录末节）；P0-2 现已支持 Q021 ISO 快照日期与防静默窄化见证，待下一轮真模型 live 复核。

待办按优先级：

1. ~~修 live 残留 4 题~~——已完成。~~修 Q038 死循环~~——已完成（planner 泄漏 + 自愈机制 + 提示词三件套）。
2. ~~架构重构 P0–P2（`ARCHITECTURE_AUDIT.md` 路线图）~~——已完成（2026-12-10，见下方「2026-12-10 架构重构记录」）：
   - P0-1：删除 `QueryPlanner._active_request` / `_model_metric_dropped` 与 `SqlRenderer._catalog` 隐式状态；`DataAgent` 收拢 `_TurnState` 并复用 `planner.preflight`；`AmbiguityDetector` 懒加载样本使 `__init__` 零 SQLite I/O；`SessionState.reset_for_new_question` 清零 `semantic_request` 且 `AgentResult` 保存快照。
   - P0-2：`SlotProposal` 合并入 `SemanticRequest`；拆除模型路径字面别名剪枝（`_model_metric_ids` / `_grounded_dimension_ids` / `_model_in_values`），保留 B13 零证据闸与「防静默窄化见证」；模型路径尊重 `time_bucket_grain` 并支持快照 ISO 日期（Q021）。
   - P1/P2：拆解 `_aggregate_plan`/`_run_model`/`_apply_mapping`/`_validate_detail`/`_point_lookup_plan`/`_identity_lookup_plan` 等巨无霸函数（>60 行函数从 11 个降至 1 个）；合并 `row_sample`/`validity`/标签查询/列采样/`expired_mapping_caveat`/`composition_sides`/`resolve_identifier_table`；`validate_pack` 迁入 `catalog/umodel.py`；修复 `retrieve/retrieval.py` 缺失 `divide` 左右键（`numerator`/`denominator`）的索引隐患。
3. **可选**：跑一轮 `out/run_live.py` 验证 P0-2 上线后的真模型 40 题表现；按需将 `time_policy_required` 加入 `agent.refusal_feedback_reasons`。
4. **Phase 16：MySQL Connector，以及 `rms` / `bird_*` 共存**——规格在文末「下一步」。动手前等用户说「执行 / 继续」。行样本和拒绝引导沿用 Phase 15 的计划，不为 MySQL 再写一条查询文本。

### 2026-12-10 架构重构记录（P0-1 → P0-2 → P1/P2）

按 [ARCHITECTURE_AUDIT.md](ARCHITECTURE_AUDIT.md) 路线图分步完成，严守 `AGENTS.md` 零硬编码与安全不变式：

- **P0-1（状态解耦与懒加载）**：`plan/planner.py` 移除 `_active_request` 与 `_model_metric_dropped`；`plan/executor.py` `SqlRenderer` 无状态化；`plan/slots.py` 增加 `SessionState.reset_for_new_question()` 与 `snapshot()`；`retrieve/ambiguity.py` + `retrieve/preflight.py` 改为懒加载 `_concept_value_samples`，`DataAgent` 共享 `planner.preflight` 并缓存同轮 `discover_schema`/`locate_value` 结果避免重复查库。新增 2 个回归测试（`test_session_semantic_request_does_not_leak_across_new_questions`、`test_planner_and_agent_init_perform_no_sqlite_io`）。
- **P0-2（双轨语义统一）**：`plan/semantic.py` 统一 `SemanticRequest`（`slots.py` 保留 `SlotProposal = SemanticRequest` 兼容别名，删重复校验实现）；移除模型路径字面子串剪枝，改由 `_metric_evidence_score` 守住 B13 零证据闸、`_unknown_value_clarification(..., extra_values=missing_witness)` 守住防静默窄化见证；尊重模型 `time_bucket_grain` 并支持快照日期与 4 位年份。同步更新 5 处以旧词法覆盖为前提的白盒断言，新增 `test_model_paraphrase_and_iso_snapshot_generalize` 与防窄化验证。
- **P1/P2（拆解与收敛）**：拆分 `_aggregate_plan`、`_run_model`、`_apply_mapping`、`_validate_detail` 等长函数；`catalog/catalog.py` 新增公共 `resolve_identifier_table` 与 `sample_distinct_values`；`catalog/umodel.py` 承接 `validate_pack`；`plan/queryplan.py` 统一 `composition_sides` 并修复 `retrieve/retrieval.py` `divide` 指标仅扫 `minuend`/`subtrahend` 的漏索引缺陷。
- **验证**：`python -m pytest -q` → **330 passed**（`tests/test_architecture_hygiene.py`、`tests/test_phase12.py`、`tests/test_phase14.py`、`tests/test_phase6.py` 40 题行为矩阵全绿）。live 40 题真模型测试未在本轮重跑。

## live 残留问题（2026-12-09 晚记录，2026-12-10 已处理）

> 本节是 2026-12-09 晚的记录。4 题已于 2026-12-10 按下方「建议」落地，结果与残留边界见「2026-12-10 live 残留 4 题修复记录」。

最近一轮 live（40 题，commit `d16517c` 对应代码）结果 36/40 符合冻结矩阵。前一轮 31/40，本轮修复（system_mismatch 改错恢复、提示词纪律、unknown_value 喂回模型一次，见「live 复核补丁第二轮」节）消灭了全部烧步数波动（Q019/Q021/Q032 已转正且稳定）。残留 4 题：

### Q038「合同金额和已回款金额哪个更高？」—— 期望 execute，实际 refused max_steps

- **现象**：`discover_schema` + 7 次 `submit_semantic_query` 全部未被接受，max_steps 终止，不查库。
- **已排除**：system_mismatch 改错恢复机制（「live 复核补丁第二轮」①）正常——一次拒绝就终止的旧行为已消失，7 次提交说明循环放行了；修复当天的真模型冒烟中本题 2 次 submit + execute 成功（comparison 分币种三方完整）。
- **现状判断**：模型反复提交不合法请求且不收敛，属于模型波动，非机制回归。artifact 未记录每步拒绝原因（见上方导出缺口），无法细分是反复同一错误（如同一系统错选）还是两指标交替失败。
- **建议**：先补 `run_live.py` 的每步 reason 导出再复盘。若确认是「被拒不读 reason、原样重交」，可在 `agent/agent.py` 改错观察里把上一次的 `reason` 显式回显给模型（现在 observation 里有 reason，但提示词压力可能不够）；或接受为模型能力边界。

### Q012「客户 1 的联系人在哪个城市？」—— 期望 clarify，实际 refused insufficient_evidence

- **现象**：`discover_schema` + 1 次 `submit_semantic_query` 被拒即终止。`insufficient_evidence` 不在可改错集合（目前只有 `system_mismatch` 和字段形状 ValueError 放行重试）。
- **根因**：模型直接提交了不带联系人取值的请求，planner 判证据不足。固定顺序路径这题能产出 dimension_value 澄清（「请说明具体是哪一个联系人」，选项来自 `crm.contacts.full_name` 采样，见 B 类修复记录）；模型路径下模型没走澄清分支。
- **建议（机制扩展）**：把 `insufficient_evidence` 纳入「喂回模型改错一次」的可恢复集——把拒绝原因作为观察喂回，模型有机会改为 `ask_user` 或补取值重交。参考 `_retry_model_clarification` 的一次性标志模式（有界、每轮一次）。注意别放进来 `fanout_risk`：`fanout_risk` 按 AGENTS.md 必须澄清或停止，不能重试。

### Q029「合同金额在哪些表有？」—— 期望 clarify（候选清单），实际 refused catalog_only

- **现象**：`discover_schema` + 2 次 `locate_value`，以 `catalog_only` 拒绝收场，无 pending 澄清。
- **根因**：explore 类问句（「在哪些表」）在固定顺序路径下会透出「合同金额」三口径候选澄清（签约额 `contracts.contract_header` / 版本额 `contracts.contract_version` / 报价 `sales.quotes`，见 B 类修复记录，矩阵 pinning 为 clarify）；模型路径下模型自己调了 `locate_value`，绕开了 explore 澄清分支，最后走 `catalog_only` 拒绝。这是模型路径与固定路径的行为分叉。
- **建议**：同 Q012 的机制扩展——`catalog_only` 也可以喂回模型一次（「这是目录级问题，要么 ask_user 澄清口径、要么停」）；或者从提示词侧强调 explore 问句在 `discover_schema` 后应 `ask_user` 而不是继续定位。两法不冲突。

### Q014「订单 O0001 的商品明细和订单总额是多少？」—— 期望 execute，实际 clarify

- **现象**：`discover_schema` + submit + submit + `ask_user`，澄清文案「订单、商品明细、订单总额不在客户的取值里」。
- **根因**：模型连续两次把问句措辞（而非真实取值 `O0001`）塞进 `entity_values`；unknown_value 喂回机制（③）按设计工作：第一次被拒 → 清字段喂回 → 第二次仍塞坏值 → 有界转面向用户。机制兜底正确（不查库、5 步内终止），是模型不改正。
- **建议**：机制已尽，剩下是模型质量。可选：提示词里加一条针对性示例（「订单 O0001」→ `entity_values: ["O0001"]`）；或接受现状（面向用户的澄清文案本身合理）。若要更强约束，注意不能把「过滤问句措辞」写成代码常量——提示词在 `config/default.json` 的 `model.tool_prompt`，示例也应放配置。

### 共同约束（动手前必读）

- 可恢复集合扩展（Q012/Q029 建议）必须**逐个 reason 显式列举**，不开「所有拒绝都可重试」的口子；`fanout_risk`、越权键（`joins`/`sql` 等）、角色歧义永远不可恢复（AGENTS.md 安全约束）。
- 每类恢复都要有界（一次性标志或 max_steps），并有「反复犯同错 → refused max_steps 不查库」的回归测试。参照 `tests/test_phase15.py` 里 `test_system_mismatch_is_retriable_and_can_recover` / `test_persistent_system_mismatch_stops_bounded` 的写法。
- 冻结矩阵（`tests/test_phase6.py::EXPECTED_BUCKET`）只在本文件记录决策变更后才动。
- 修完后真模型冒烟至少覆盖被修题 + Q038/Q015/Q031（恢复机制的对照题），冒烟脚本写到 `out/` 用完即删，再更新本文件。

### 2026-12-10 live 残留 4 题修复记录

按「live 残留问题」节的建议方案落地，全部走通用机制/配置，无写死题号；冻结矩阵（planner 路径）未动。

1. **Q029（explore 澄清分叉）——已修，live 转正 clarify**（`agent/agent.py` `_reject_tool`）：explore 问句的 `submit_semantic_query` 放行进 planner 的 explore 分支——挂口径歧义 case 的透出澄清（与固定路径一致），无 case 的仍 `catalog_only` 拒绝，两种结果都不执行；`execute_plan` 对 explore 问句仍固定拒绝（双保险）。此前 `_reject_tool` 把 submit 一并闸死，模型路径永远到不了澄清分支。`test_explore_and_denied_do_not_query` 模型侧断言相应更新（submit 会进 planner 并记步，拒绝且不查库的语义不变；execute 仍被闸、不记步），新增 `test_explore_submit_reaches_planner_and_clarifies_metric_case`（Q029 问句 → clarify，选项含签约/版本/报价三口径）。
   - **连带修复（`_polish_guidance` 脆性，本轮复盘实锤）**：`ModelOutputError` 是 `ValueError` 子类。phrase 润色调用失败（phrase 提示词没要 JSON，真模型回散文即炸）时异常从 `_step` 内部抛出，被 `_run_model` 的 `except ValueError` 捕获直接 `_finish`——submit 步根本没写进轨迹，决策只靠 `_finish` 的「refused+pending→clarify」重打标侥幸正确（live 里 Q029 的 clarify 曾以「3 步、无 submit」的诡异轨迹出现，C 类修复的打标掩盖了它）。现 phrase 调用捕获 `(ModelOutputError, OSError)` 落回 planner 原文案：润色是锦上添花，不许拖垮 submit 轨迹。新增 `test_phrase_failure_keeps_submit_trajectory_and_planner_text`（phrase 必炸的假模型下：仍 clarify、文案为 planner 原文、submit 步完整）。修复后 Q029 冒烟轨迹完整 5 步（submit 观察带澄清文案 + ask_user）。
2. **Q012（insufficient_evidence 即终止）——机制已落地，模型未收敛**（`agent/agent.py` + `config/default.json`）：新增 `config.agent.refusal_feedback_reasons`（默认 `["insufficient_evidence"]`，逐个显式列举；配置校验拒绝 `fanout_risk` 入列——扇出按 AGENTS.md 必须澄清或停止，永不可喂回）。`_refusal_feedback_once` 把可恢复拒绝喂回模型改错**一次**（有界：每轮一次，拒绝观察本就在 steps 里），第二次同拒绝即终止。配套：模型在喂回后直接停步/输出坏掉时回吐该拒绝作为结果（此前会误报 `model_output_rejected`，淹没真败因）。回归测试 4 个：喂回后补 `contact_city` 维转 dimension_value 澄清（Q012 问句，与固定路径同文案同选项源）、反复证据不足恰好 2 次 submit 后终止不查库、剥配置即退回一次终止（config 驱动对照）、`fanout_risk` 入列抛 ValueError。live 冒烟：机制按设计工作（恰好 2 次 submit），模型第二次仍没补联系人维，终止 `insufficient_evidence`——模型能力边界。后续可选：喂回时按配置给观察附一句引导文案（文本属配置策略），本次未加。
3. **Q014（措辞塞取值槽位）——提示词示例已加，失败模式迁移**（`config/default.json` 的 `model.tool_prompt`）：新增「问句里实体名后面的编号就是真实取值，例如『订单 O0001』应填 `entity_values: ["O0001"]`」。冒烟确认措辞塞值消失；模型转为不带取值、或带别名对不上问句的指标提交，被「丢下指标即证据不足」闸（B13 防线，不许拿整行冒充答案）拦成 `insufficient_evidence`，喂回一次后仍未收敛——模型能力边界。残留根因：模型执意提交 `booked_order_amount`（别名对不上「订单总额」被丢下），而点名单号明细题的正确提交形态是只带 `entity_values`（点查不需要指标）；教模型这一形态属问句形状引导，回归风险大于收益，本次不做。
4. **Q038（反复提交不收敛烧步数）——导出已补，冒烟两轮均 execute**（`out/run_live.py`）：record 新增 `steps`：每步 `{tool, accepted, reason}`，复盘多次失败的题不再缺败因。冒烟两轮均 execute（2 次 submit 各接受 + execute，两指标各提交一次的纪律生效），与修复当天一致；本轮未复现 max_steps 失败，维持模型波动判断，导出就位后下次复发可直接归因。

回归测试：新增 6 个、更新 1 个（`test_explore_and_denied_do_not_query` 模型侧）、prompt 断言加「订单 O0001」示例在场。行为变更记录：explore 问句在模型路径的 submit 会进 planner（clarify 或 catalog_only，均不执行）；其余决策语义不变。

验证：`python -m pytest` → **324 passed**（HEAD `7ee4c46` 基线 318 + 新增 6）。真模型冒烟 6 题（被修 4 题 + 对照 Q015/Q031，临时脚本跑后即删）：Q029 clarify（三口径选项、轨迹完整）、Q038 execute、Q015 execute、Q031 clarify（华南取值喂回后词法仍抽出，面向用户，submit 恰好 2 次）四题符合预期；Q012/Q014 机制按设计有界终止（各 2 次 submit，不查库），残留为模型能力边界。40 题 artifact 未随本轮重跑。

### 2026-12-10 Q038 死循环修复记录（planner 状态泄漏 + 原样重交自愈）

用户完整 40 题 run_live 一轮（37/40）的逐步 reason 导出定位：Q038 的 7 次 submit 全部同一配对 `system_mismatch`（`signed_contract_amount:system_mismatch,cash_collected:system_mismatch`），模型原样重交烧满 max_steps。深挖出**两层根因**：

1. **真根因：planner `_active_request` 跨问泄漏（代码缺陷，模型无责）**。旧实现里 `self._active_request = request` 的赋值点在 `_paired_metrics` 分支 return 之后——配对指标问句永远读到**上一次 plan 调用**的请求对象。`run_live.py` 40 题共用一个 `DataAgent`，前一问的 system_id 由此毒化 Q038 的每次配对校验：即使模型不带 system_id 提交，配对分支仍拿前问残留系统比对，必然 mismatch——模型怎么改都过不了，只能空转。探针复现（共用 Agent：前问带 crm 提交，后问配对不带 system_id 仍全部 mismatch）。**修复**：赋值移到 `_plan_question` 开头（连同 `_model_metric_dropped = None` 一并按本问重设），删旧赋值点。配对路径现在只认本问请求，跨问泄漏消除。
2. **自愈机制：原样重交 `system_mismatch` 的 (metric_id, system_id) 自动剥离**（`agent/agent.py`，方案 2）。`DataAgent._mismatch_rejected` 集合在 `run()` 开始时清空；`_record_mismatch` 解析配对拒绝原因（`metric:reason,metric:reason` 形式，逐指标记录；退化形态回退会话请求的 metric_id）。`_prepare_submit` 在 overlay 之后、进 planner 之前检查：若 `(metric_id, system_id)` 恰是本轮已被 `system_mismatch` 拒过的组合——即模型原样重交——则 `replace(incoming, system_id=None)` 剥掉该冗余系统提示，planner 按各指标在语义目录声明的归属系统各自路由，validator 安全校验链原样走。只剥**同一组合的重复提交**：换一个（未拒过的）错系统仍被 planner 正常拒绝，按对粒度，不误伤。
3. **提示词**（`config/default.json` 的 `model.tool_prompt`，方案 1）：补一句通用规范「当查询涉及多个分属不同系统的指标时，不要在顶层指定单一 system_id；若收到 system_mismatch 拒绝，重试时必须移除 system_id」。文本全在配置，代码零硬编码。

测试（`tests/test_phase15.py`，新增 3 个 + 更新 1 个）：`test_same_mismatched_system_resubmission_is_stripped`（Q038 配对问句，假模型两次原样带错系统提交 → 第二次进 planner 前被剥 → execute，submit 恰好 2 次，不再空转 max_steps）；`test_mismatch_rejection_is_tracked_per_metric_system_pair`（被拒 (指标,系统) 对剥离后，再带**另一个**错系统提交仍被拒——粒度验证）；`test_stale_system_id_does_not_leak_into_the_next_question`（共用 Agent 跨问泄漏回归：前问带 crm，后问配对不带系统 → execute）；`test_persistent_system_mismatch_stops_bounded` 更新（同一组合只拒第一次、之后剥离放行，预算仍有界不查库；全程恰好 1 条 mismatch 观察）。prompt 断言加「重试时必须移除 system_id」。架构卫生测试全绿（机制/文案零业务词硬编码）。

验证：`python -m pytest` → **327 passed**（324 + 新增 3）。完整 `run_live.py` 40 题一轮：**Q038 execute ✓（死循环消除）**、Q029 clarify 保持、Q036 answer_with_caveat 保持。

**本轮新波动 2 题（均非本次机制回归，证据如下），已记录待用户定夺：**

- **Q021「截至 2025-12-31 的应收账款余额是多少？」→ refused `time_policy_required`**（期望 execute）。模型把 ISO 日期 `"2025-12-31"` 塞进 `time_phrases`；`time_phrases` 配置只认「去年/今年/`\d{4}`年」类词形，planner 的 `_time_filter` 对「非空但解析不出」的词形拒绝、不回退问句文本。时间路径本次未动，属模型波动。可选方案：`time_policy_required` 加入 `agent.refusal_feedback_reasons`（显式列举，喂回一次让模型丢弃坏字段，第二次仍犯则有界终止）——只喂回不自动剥：时间字段承载语义，静默剥离会改变查询结果，违反 AGENTS.md。
- **Q031「比较华南和香港的买方签约合同额。」→ execute**（期望 clarify：「华南」不在买方城市取值域）。导出显示执行计划按买方城市分组但**无城市 IN 过滤、LIMIT 2**，返回上海/香港两行——模型提交的请求没带「华南」，`_merged_model_in_values` 的词法合并这次也没抽出，问题被静默缩窄成「top-2 城市」作答。取值/澄清路径本次未动，冒烟与上轮均能 clarify；此为**模型静默缩窄取值缺口的实锤**（模型漏报取值时合并兜底不充分）。需要设计（问句文本权威 vs 模型字段的取舍），回归风险大，本次不动。

本轮 live 36/40（Q038 +1，Q021/Q031 −2 波动，Q012/Q014 模型边界残留）；机制行为由 327 个假模型测试 pin 住，live 分数在 ±2 内随模型波动。

### 2026-12-09 晚 push 记录

全部未提交工作（Phase 15 模型驱动循环 + live 复核三轮修复）已合为一个 commit `d16517c` 推送 `main`，GitHub Actions `test` workflow 通过（ubuntu + Python 3.12，311 passed）。提交前清理：删除两个 0 字节误建散文件（`testdata/fixture/finance.db`、`finance.sqlite`）；`testdata/fixture/from-db.json`（sqlite 反推 catalog 的实验中间产物）未提交、仍留在本地工作区，可随手删；`.env` 已被 gitignore 未入库。`model.yml` workflow 需要仓库 Secrets 配 `OPENAI_API_KEY`/`OPENAI_BASE_URL`/`OPENAI_MODEL` 才能手动跑通。

只读参考（已 clone，未接入运行时）：`refs/UnifiedModel`（alibaba/UnifiedModel）、`refs/auto-ontology`（NVIDIA/auto-ontology）。目录在 `.gitignore` 里，不是依赖。

## 问句现在怎么走（代码现状）

```
用户问句
  → DataAgent 循环（纯 Python；工具注册表，禁止 run_sql）
       model.enabled 为 false：固定顺序
       route → search_systems → discover_schema → locate_value
       → submit_semantic_query（SemanticRequest → PlanGenerator 沿认证边出计划）
       → 澄清则 ask_user 挂起；可执行则 execute_plan
       model.enabled 为 true：模型从这七个工具里选下一步；提交的语义字段覆盖词法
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

- `model.enabled` 默认 false，选工具仍是固定顺序。为 true 时模型选这七个工具并提交语义请求；测试用 `FakeModel`。`search_systems` 的结果还没有在模型不知情时写进规划器。
- 同比、环比、窗口，当前会 `unmatched_constraint`。变宽靠计划生成器加算子和 Agent 多步查询，不靠模型写 SQL。认证多跳（如退款 → 订单 → 销售代表）已可走；未建模或带 `fanout_warning` 的边仍拒绝。
- 检索仍是词法。候选别名只加召回分，不会变成认证指标。抽样别名是库里的短文本，不是模型生成的同义词。
- 已有只读 SQLite Connector。没有 MySQL。没有 `rms`、没有 BIRD。
- 在线客户端是 `agent/model.py` 的 `HttpModel`（标准库 HTTP）。默认关闭。槽位在关闭时仍是词法；打开时以模型提交的 `SemanticRequest` 为准。全套测试不读 key、不访问外网。
- 问句路径必须传 `--umodel-pack`。手写 JSON 只留在 `testdata/fixture/legacy/`，给对拍测试。
- 物理目录不手写。SQLite 用 `cli catalog` 从库里生成。指标过滤、同值歧义、编号形状由 `profile` 从抽样起草。人确认哪个取值是正式口径、补业务别名，并签一对多边。MySQL 还不能这样生成。
- 没有生产权限、审计、预算。
- 单表行样本只在问句含 `query_plan.row_sample_phrases`（现为「列出」）、没有选定指标、也没有比较时出现。候选表恰好一张，或问句点名了其中恰好一张，才执行；否则仍是 `insufficient_evidence`。求和、`candidate` 指标不改走这条。没有命中任何认证指标时，拒绝仍是 `insufficient_evidence`，不编指标名。

测试与夹具限制：

- 40 题矩阵随计划生成器更新：Q018 现为 execute（`COUNT DISTINCT` 沿 `order_to_rep`）。Q017「报价金额就是合同金额吗？」现为 clarify，选项是这两个认证指标，不执行。Q034 金标为澄清但会执行。Q014 不连 `order_items`。Q031 把「华南」当城市。（2026-12-09 A 类修复后矩阵更新：Q022 execute→refuse、Q037 refuse→execute；同日 B 类修复后再更新：Q007 refuse→clarify、Q013 execute→clarify、Q029 refuse→clarify、Q039 execute→clarify，Q012/Q017 保持 clarify 且内容修正；同日 C–F 类修复后再更新：Q020 refuse→execute、Q030 refuse→execute、Q036 refuse→answer_with_caveat，见下文修复记录。）
- Q009「今年每月」在夹具 2026 年可以 0 行。
- `test_executor_connects_read_only` 只检查 SQL 以 `SELECT` 开头。

### 2026-12-09 实测缺陷清单（`out/run_live.py` → `out/live-questions.json`）

对夹具 40 题实测一轮，并直接查 4 个 SQLite 夹具库逐题核对真值（临时核对脚本已删）。约 25 题正确：Q001/Q002/Q004/Q005/Q009/Q010/Q015/Q016/Q018/Q021/Q035 数值与库精确一致；Q003/Q024/Q034 澄清正确；Q025/Q026/Q027/Q028 路由正确；Q019/Q032/Q038 的 row_count 6/2/6 与真值一致（见 F）。A–F 六类均已于 2026-12-09 修复并重跑 40 题（见下）。

**A. 答错或流程走偏（优先修）——2026-12-09 已修，证据见下方「A 类修复记录」**

- **Q014（订单 O0001 明细和总额）**：已修。根因是 `shared/identifier/order_id.yaml` 缺 `table/column` 绑定，`O` 前缀编号无法从客户维过滤值里剔除。绑定后模型把 O0001 错塞客户维时会被 `_without_foreign_identifiers` 丢弃；固定顺序本就正确（点查订单行）。**残留（2026-12-09 用户复核发现）**：点查曾只返回订单头一行，「商品明细」一半被静默丢弃。**同日已修**：新增 `master_detail` 算子，见下方「master_detail 算子记录」。

### 2026-12-09 master_detail 算子记录（Q014 明细缺口修复，方案一）

`fanout_warning` 边的标准安全执行路径：主表点查 + 从表行样本，两条独立只读查询，应用层拼装，永不 JOIN、从表永不聚合——乘法只会在 JOIN/聚合里发生，所以带 `fanout_warning` 的已认证边在这条路径上安全。

- 触发全部来自 pack/config：问句命中关系边在 pack 里的名词别名（`link/order_to_items.yaml` 增 `aliases: [订单明细, 商品明细, 明细行]`，legacy JSON 镜像同步），主实体已点查解析，且边的 `from` 列恰是解析出的键列。命中多条边 → `unresolved_ambiguity` 拒绝，不猜。无别名命中 → 行为不变（纯 `point_lookup`）。
- 计划形状：`query_mode: master_detail`，主计划即点查计划，`detail` 字段挂从表 `row_sample` 子计划（外键等值过滤主键值，`limit` 取 `query_plan.row_sample_limit`）。`query_plan.query_modes` 增 `master_detail`，删掉即被校验拒绝（能力开关在配置）。
- 校验器（`queryplan._validate_detail`）从目录重推导：子计划必须 `row_sample`、无 JOIN/指标/嵌套；主从两表必须落在同一条 `status: known` 边的 from/to 上；主侧等值过滤值与从侧外键过滤值必须相同。篡改子计划（改过滤值、塞指标）会被拒。
- 执行器（`executor._execute_master_detail`）：主计划按 `point_lookup` 执行（validity/label/mapping 后处理复用），从表按 limit+1 多探一行算出准确的 `truncated`，返回按配置 limit 截断。结果挂 `detail: {sql, params, columns, rows, row_count, truncated}`，主 `rows` 仍是头表一行；`_postprocess` 不动 detail 块。
- 回归测试（`tests/test_planner.py` 4 个）：Q014 全链路（两条 SQL 均无 JOIN、从表 3 行、line_total 精确）、pack 驱动证明（剥掉别名退回纯点查；给 `order_to_refunds` 加同名别名 → 歧义拒绝）、从表行数上限随 `row_sample_limit` 配置（limit=1 时 truncated=True）、校验器拒改值/塞指标的篡改计划。
- 验证：`python -m pytest` → **287 passed**。残留：`run_live.py` 导出层尚不导出 `detail` 块（同 F 类 parts/comparison 一起补）；从表排序（如按行号/时间）未建模，需要时给 row_sample 加 order_by 证据。
- **Q022（合同 SK-0001 还欠多少钱）**：已修为拒绝。真值应是 AR 快照 60000 HKD（发票 INV0001，`receivables` as_of 2025-12-31），但 pack 没有认证「按合同应收」指标。修复前：固定顺序靠 `合同额` bigram 模糊命中 `signed_contract_amount` 聚合冒充；模型模式提交 `current_contract_version_amount` 对不上问句后退化点查整行（签约额 80000）。修复后两条路径都 `refused insufficient_evidence`。真正答出需要认证 AR-by-contract 指标（E 类 pack 缺口）。
- **Q031（比较华南和香港的买方签约额）**：已修。模型只提交 `in_values=['香港']` 时，`planner._merged_model_in_values` 会并用词法从问句抽出的取值，「华南」不再静默丢失；`contract_party.city` 没有「华南」，触发 `unknown_value` 澄清（选项 香港/上海/深圳/北京/新加坡）。
- **Q011（PTY-001 对应哪个客户）**：已修。模型跳过 `submit_semantic_query` 直接 `execute_plan` 时，Agent 追加 `{accepted: False, reason: 'no compiled plan; call submit_semantic_query first'}` 观察并继续循环（有界于 `max_steps`），不再以 `no_compiled_plan` 裸拒绝。
- **Q037（订单 O0007 净销售额）**：已修为执行。根因同 Q014：`order_id` 无绑定导致 linker 在 `orders.order_id` 与 `refunds.order_id` 双命中，`_entity_filters` 强制 orders→refunds JOIN 触发 `fanout_risk` 误拒。绑定后单命中，composite subtract 两侧都按 `order_id='O0007'` 过滤执行。**口径注意**：认证 `net_sales` = 已付款（状态 IN PAID/SHIPPED）− 已批退款，O0007 是 CANCELLED，被减项为空按 0 计，系统答 −2318.13 CNY；benchmark gold 文本「Order header total minus approved refunds」= 9272.52，对应指标 `net_sales_by_order` 未认证。两者是业务定义冲突（已取消订单算不算总销售额），按规则不砍认证过滤去凑 gold，待主管裁定是否新增认证指标。

### 2026-12-09 A 类修复记录

改动（全部通过配置/pack/通用机制，无写死单号、城市名或问答句式）：

1. `models/shared/identifier/order_id.yaml`、`invoice_id.yaml` 补 `table`/`column` 绑定（与 SK/PTY/C 模式及 `ontology_profile._identifier` 生成约定一致）；`testdata/fixture/legacy/semantic_model.json` 同步镜像（`test_pack_covers_every_json_object` 的 JSON⊆pack 不变量）。
2. `plan/planner.py` `_build`：词法槽位的指标只有 ngram 模糊证据（`_best_alias_hit` 为 None）且问句点到已解析实体时，`insufficient_evidence` 不聚合。泛问句的 ngram 召回（`slot_filling.min_metric_ngram_overlap` 机制）不受影响；行样本分支在此之前已返回。
3. `plan/planner.py` `_model_metric_ids` 返回 `(ids, dropped)`：模型提交的已知指标别名不在问句且词法无命中时记 `dropped`；`_build` 在点查前挡下（落实 Phase 15「对不上就不执行」）。
4. `plan/planner.py` `_merged_model_in_values`：模型 in_values 与词法抽取（同一指标/维 id）合并，模型漏掉的问句取值不再静默丢失。
5. `agent/agent.py` `_run_model`：无已编译计划时 `execute_plan` 不查库，追加 not-accepted 观察并继续（沿用 already-called 模式，有界于 `agent.max_steps`）。

矩阵变更（`tests/test_phase6.py.EXPECTED_BUCKET`）：Q022 execute→refuse、Q037 refuse→execute。Q013/Q039 曾短暂翻成 refuse，最终保留 execute（泛问句 ngram 召回不动；它们的 gold 是澄清，属 B/C 类 deferred）。

回归测试（新增 7 个，`tests/test_planner.py` 6 + `tests/test_phase15.py` 1）：Q022 词法拒绝、Q022 模型提交拒绝（flag-guard）、Q037 composite 双侧过滤+认证口径值、Q014 点查、O0001 从客户维剔除、Q031 模型漏值触发 `unknown_value` 澄清、无编译计划 `execute_plan` 改道后恢复执行。

验证：`python -m pytest` → **284 passed**（基线 277 + 新增 7）。残留：模型模式 Q022 若模型什么都不提交（无 metric_id），仍可能点查整行冒充；需要「实体题必须带认证指标证据」的更严策略，随 B 类一起评估。B–F 类已于同日修复（见下方各修复记录）。

### 2026-12-09 B 类修复记录

改动（全部通过配置/pack/通用机制，无写死单号、城市名或问答句式）：

1. **ngram 撞名不算口径证据**（`planner._clarification_satisfied` 加 `question` 参数）：metric 澄清的「槽位已唯一命中」分支，额外要求该指标有别名级证据（`_metric_alias_in_question`，exact/subsequence）；只有 bigram 撞名（如「销售额」撞 `净销售额`）不再视为已澄清。Q013「各地区销售额」、Q039「转化率」由此走向澄清。精确别名命中的既有流（香港题等）不受影响。
2. **definition 分支回退到 preflight 澄清**：`definition_phrases` 命中且 `_metric_guidance` 不够两个指标时，若 preflight 已挂 metric 口径澄清（pack case），返回 `clarify` 并挂 `session.pending_clarification`；都没有才 `unresolved_definition`。Q007 由裸拒绝变澄清。
3. **Q039 转化率 case（pack 数据）**：新增 `models/shared/constraint/conversion_rate.yaml`（`term: 转化率`，候选 `quoted_amount`/`signed_contract_amount`，`clarification_question` 写明分母/队列窗口/报价→合同映射未建模），legacy JSON 镜像同步。定义缺口作为 pack 数据陈述，不在代码里编规则。
4. **explore 分支透出指标澄清**：`explore_phrases` 命中时若 preflight 挂着 metric 澄清，返回 `clarify`（选项带 `option_labels`，每项含 `model` 说明口径在哪张表）；无 case 的探索问句维持 `catalog_only`。Q029 由裸拒绝变澄清，恢复后仍回到 `catalog_only`，有界。
5. **指标 description（pack 数据）**：`signed_contract_amount`/`quoted_amount` 的 YAML 与 JSON 镜像补 `description`；`ambiguity.AmbiguityDetector` 与 `planner._metric_guidance` 的 `option_labels` 统一带 `label`/`model`/`description`。Q017 的指标二选一现在解释「报价≠签约」。
6. **dimension_value 澄清（新通用机制，Q012）**：
   - pack：`contact_city.yaml` 别名加「联系人」（用户已点名角色，`_one_explicit_role` 认可，角色澄清不再误开火）并声明 `label_column: full_name`（该维的取值标签列）；JSON 镜像同步。
   - 触发（`planner._dimension_value_clarification`）：`_build` 兜底 `insufficient_evidence` 时，无指标、无已解析实体、槽位恰好 1 个带 `label_column` 的维 → 用 `executor.lookup_values` 只读采样标签列取值作选项，按 `config.clarification.value_question` 模板问「请说明具体是哪一个{label}」。样本 <2 或列读不到则不澄清、维持拒绝；缺模板抛 `ValueError`（fail clearly）。
   - 恢复执行（`_build` 尾部分支）：`session.resolved_choices["dimension_value"]` 有值且槽位仍恰好 1 个 label 维 → `_dimension_value_plan` 出 `row_sample` 计划（维表 + label 列等值过滤，limit 取 `row_sample_limit`），返回该条记录（含城市等属性）。取值澄清一次性消费，用完即从 `resolved_choices` 清除，不带进同会话下一题。Q012 流：clarify「请说明具体是哪一个联系人。」（选项 联系人001…）→ 答「联系人001」→ 执行返回 CT0000 行（香港）。
   - 防误触发：有指标、有实体、多个 label 维、或未声明 `label_column`（如 buyer_city/seller_city）都不开火（有回归测试）。
7. **澄清模板中文化（配置）**：`config/default.json` 的 `clarification.role_question`/`metric_question` 改中文模板，新增 `value_question`。模板文本是配置策略，不在代码里。
8. **ambiguity.py 修两处**：term 型角色 case 的 `_clarification_text` 调用改传 `value=matched_term`（修 `{value}` 模板的 KeyError 隐患，同时保留 `term=` 供 `{term}` 模板）；metric 澄清统一补 `option_labels`。

矩阵变更（`tests/test_phase6.py.EXPECTED_BUCKET`）：Q007 refuse→clarify、Q013 execute→clarify、Q029 refuse→clarify、Q039 execute→clarify；Q012/Q017 保持 clarify（内容已修正）。

回归测试（新增 6 个，`tests/test_planner.py`）：Q007 definition→case 澄清且选项带 description、无 case 定义题仍 `unresolved_definition`、Q013 ngram 不满足澄清+恢复「净销售额」执行（composite subtract）、Q039 定义缺口文案且不执行、Q012 dimension_value 澄清（中文、选项含联系人001）+恢复执行返回香港行+取值一次性消费、无 `label_column` 的维不触发取值澄清。另更新：`test_planner.py` 探索/定义分支断言、`test_phase15.py` explore 测试换无 case 问句保持 `catalog_only` 覆盖。

另修一个测试基建缺陷：`test_architecture_hygiene.py::test_no_metric_filter_deletion_in_git_diff` 的 `git diff` 子进程按 Windows cp1252 解码，pack 里出现中文（本次 description）即读崩；改为显式 `encoding="utf-8", errors="replace"`。

验证：`python -m pytest` → **293 passed**（基线 287 + 新增 6）。C–F 类已于同日修复（见下方「C–F 类修复记录」）。

### 2026-12-09 live 复核补丁（top_n 改错恢复 + 提示词取值约束）

用户复核第三轮 live 后发现 Q005/Q006 新增 `refused "top_n must be a positive integer"`：模型给「最新/最高」题提交了非法 `top_n`，`_prepare_submit` 的 `ValueError` 直接终止整轮，工具轨迹只剩 `discover_schema`。修复：

1. **字段形状错误可改错，越权键仍终止**（`agent/agent.py` + `plan/semantic.py`）：`submit_semantic_query` 分支先查 `forbidden_keys`（新导出的公开 helper，与 `from_json` 同一集合）——`joins`/`sql`/`field_id` 等禁止键是模型在写物理路径，照旧终止拒绝（语义与既有测试不变）；其余 `ValueError`（`top_n` 非正整数这类格式问题）记 `{accepted: False, reason}` 观察并 `continue`，模型可改错重交，循环有界于 `max_steps`，不查库。`_prepare_submit` 不再内部吞 `ValueError`。
2. **提示词补约束（`config/default.json` 的 `model.tool_prompt`）**：`top_n` 必须是正整数（不要 0/负数/文字）；`entity_values`、`in_values` 只能填数据库真实取值，严禁「每个」「各」「订单明细」这类问句措辞，没有就不填。提示词文本是配置策略，测试断言了关键句在场。

回归测试（`tests/test_phase15.py` 新增 2 个）：非法 `top_n` 第一次记 not-accepted、第二次重交合法请求后执行成功；反复提交非法 `top_n` 在 `max_steps` 耗尽时 `refused max_steps` 且不查库。`run_sql`/`joins` 越权键的既有终止测试保持绿。

验证：`python -m pytest` → **306 passed**（304 + 2）。真模型冒烟（不动 artifact）：Q005 执行返回当前版本金额 86,400（客户001），Q006 执行返回三币种各行（HKD 客户007 / USD 客户006 / CNY 客户002），本轮模型提交未触发 not-accepted。40 题 artifact 未随本补丁重跑（模型波动下逐题表现以重跑为准；机制由假模型测试 pin 住）。

### 2026-12-09 live 复核补丁第二轮（system_mismatch 改错恢复 + unknown_value 喂回模型一次 + 提示词多指标纪律）

用户重跑 40 题 live（31/40 符合）后复核，残留波动按序落地三项，全部走通用机制/配置，无写死题号或措辞：

1. **system_mismatch 可改错恢复（Q038 三次复发根因）**（`agent/agent.py`）：模型选错系统被拒后此前直接终止整轮（工具轨迹停在第一次 submit）。现 `submit_semantic_query` 分支对「原因全部是 system_mismatch」的拒绝，清掉会话请求里的 `system_id` 并 `continue`，模型可改选系统重交（AGENTS.md 明文允许 Agent 自主改系统选择），有界于 `max_steps`，不查库。两个新 helper：`_all_reasons(reason, expected)` 按逗号拼接逐段匹配——混入 `fanout_risk` 等其他原因的拒绝**不**放行；`_clear_request_fields(*fields)` 显式清字段（overlay 语义下省略字段会保留旧值，values 类清为 `[]`、`system_id` 清为 `None`）。执意重交坏系统 20 次 → `refused max_steps`，不查库。
2. **提示词补两句（`config/default.json` 的 `model.tool_prompt`）**：问句有两个指标时每个指标各提交一次 `submit_semantic_query`、都接受后再 `execute_plan`；被拒时读 `observation.reason` 改正再交，不要用相同参数重复调用，也不要中途再调用 `route`。测试断言关键句在场。
3. **unknown_value 澄清先喂回模型改错一次（Q015/Q031 类波动）**（`agent/agent.py` `_retry_model_clarification`）：收尾要 `ask_user` 且 pending 是 `unknown_value`、会话请求确实带 `in_values`/`entity_values` 时，先清掉这两个字段和 `pending_clarification`（不清的话模型重交会被当成用户在回答澄清）、置一次性标志后 `continue`——把「这些取值不存在」的事实喂回模型让它改错；重交后词法闸仍抽到坏取值，才正常面向用户澄清。每轮只喂回一次（标志在 `__init__`/`run` 重置），第二次澄清面向用户，有界。
   - **连带修复（词法假阳性）**：`slots._in_values` 在**恰好 1 个维**的上下文里，`value_connectors` 的「和」命中「总和」触发连接词门，把「每个」抽成取值（Q015「每个客户的订单金额总和」因此必澄清）。`config.slot_filling.strip_tokens` 末尾加 `"每个"`（该表仅服务 `_in_values`，爆炸半径受限）；固定顺序路径不受影响（多客户维时 `len(role_dims)!=1` 本就返回空）。有 config 驱动对照测试：剥掉该配置同一请求从 execute 退回 clarify。
   - **连带修复（`_finish` 执行观察污染）**：reversed 扫 `execute_plan` 步骤找 execution 时，此前不区分 accepted/not-accepted——改错循环里一次 not-accepted 的 `execute_plan`（没查库）会被当成 execution，触发 `execution is None` 断言失败。现要求步骤观察带 `ok` 才算执行。

回归测试（新增 5 个 + 更新 1 个，`tests/test_phase15.py` 4 增 1 改、`tests/test_planner.py` 1 增）：错选系统被拒→清 `system_id`→重交正确系统→execute；20 次坏提交有界 `refused max_steps` 不查库；Q015 模型塞「每个」→澄清喂回→重交干净请求→execute（维 id `order_customer`）；Q031「华南」喂回后重交词法仍抽出→面向用户 clarify 且 submit 恰好 2 次；`strip_tokens` 加「每个」是 config 驱动（剥掉即退回 clarify）。更新 `test_system_mismatch_does_not_query`：改错恢复设计下模型可以调 `execute_plan`（拿不到计划不查库），断言改为 `execution is None` + submit 观察含 system_mismatch + 无带 `ok` 的 `execute_plan`。

验证：`python -m pytest` → **311 passed**（306 + 5）。真模型冒烟 4 题（临时脚本跑后即删，不动 artifact）：Q038「合同金额和已回款金额哪个更高」execute——第一次 submit 错选系统被拒、清后重交成功，两指标各提交一次（提示词纪律生效），comparison 分币种三方均为 cash_collected 胜，parts=2 结构完整；Q015 execute 返回 20 行（截断至 `max_result_rows`）；Q031 仍 clarify「华南不在买方城市取值里」（正确行为，词法抽取的真实坏值，submit 2 次证明喂回走过）；Q014 残留模型波动——喂回后模型仍把「订单、商品明细、订单总额」塞进 `entity_values`，转面向用户澄清（机制有界，5 步内终止不查库，非逻辑回归）。40 题 artifact 未随本轮重跑。

**B. 该澄清/解释却裸拒绝（响应类型错）——2026-12-09 已修，证据见上方「B 类修复记录」**

- **Q007**（合同金额+条款金额）：已修为 clarify。原 `refused unresolved_definition`；现 definition 分支回退到 preflight 的「合同金额」口径澄清（签约/版本/报价三选项，带 description）。
- **Q039**（报价转合同转化率）：已修为 clarify。新增转化率 pack case，直接陈述分母/队列窗口/映射未建模；配合 ngram 护栏，不再拿 `signed_contract_amount` 聚合冒充。
- **Q029**（合同金额在哪些表有）：已修为 clarify。explore 分支透出指标口径澄清，选项带 `model`（签约额在 `contracts.contract_header`、版本额在 `contracts.contract_version`、报价在 `sales.quotes`），即 gold 要的候选清单形式。
- **Q017**（报价金额就是合同金额吗）：固定顺序模式维持 clarify（矩阵 pinning），指标二选一选项现带 description（报价≠签约的 caveat 落在选项描述里）。live 实测的 `refused model_output_rejected`+挂澄清是 C 类决策标签问题，未随 B 修。
- **Q012**（客户 1 的联系人在哪个城市）：已修。「联系人」别名让角色澄清不再误开火；新增 dimension_value 澄清问「请说明具体是哪一个联系人。」（选项来自 `crm.contacts.full_name` 只读采样），回答后执行返回该联系人行。澄清模板已中文化。

**C. 决策标签自相矛盾——2026-12-09 已修，证据见下方「C–F 类修复记录」**

- **Q013 / Q040**：`decision: refused` + `reason: model_output_rejected`，但同时挂着 `pending_clarification`（指标口径选项，内容正确）。已产生澄清时 decision 应为 `clarify`。

**D. 方法学——2026-12-09 已修（分币种各出一名），证据见下方「C–F 类修复记录」**

- **Q006**（哪个客户签约额最高）：数值本身对（PTY-007 HKD 467,063.46，且映射成 canonical「客户007」），但 SQL 无 ORDER BY，top-1 由后处理按原始数值跨币种挑选（PTY-006 USD 452,441.20 折算后更高）。跨币种排名应走 FX 澄清（同 Q024）或分币种各给一名。

**E. 安全拒绝但低于 gold（pack 缺口，不算逻辑错误）——2026-12-09 已修，证据见下方「C–F 类修复记录」**

- **Q008 / Q030**：`count_metric_required`。`signed_contract_count` 内嵌 SIGNED 过滤，数不了其他状态；pack 缺通用 `contract_count_by_status`。附注：夹具头表状态只有 DRAFT/EXPIRED/SIGNED/TERMINATED，没有「审批中」，gold 与数据也有错位。
- **Q020**（每张发票已收多少）：`insufficient_evidence`，缺发票粒度回款的认证指标/边。
- **Q036**（PTY-001-OLD）：检测正确（映射 2023-12-31 过期），但 gold 要 `answer_with_caveat`（告知历史属 C001、现已过期），不是单纯 `mapping_expired` 拒绝。

**F. 导出层（答案可能对，记录不全）——2026-12-09 已修并重跑 40 题，证据见下方「C–F 类修复记录」**

- `out/run_live.py` 不导出 `parts` / `comparison` / `truncated`：Q019/Q032/Q038 走多请求比较路径（`agent.py` 该路径 `rows` 固定为空、`row_count` 为各 part 之和），JSON 里 `sql: null, rows: []` 看着像坏了，实际 row_count 6/2/6 与真值一致；Q015/Q023 的 30 行被 `agent.max_result_rows=20` 截断，JSON 里丢了 `truncated` 标志。要核对这三题的真实数字，先把这些字段加进导出。

### 2026-12-09 C–F 类修复记录

改动（全部通过配置/pack/通用机制，无写死单号、城市名、币种或问答句式）：

1. **C（决策标签）**：`agent/agent.py` `_finish`：执行收尾时若 `decision == "refused"` 且会话挂着 `pending_clarification`，改判 `clarify`、reason 用澄清问句。已产生澄清的轮次不再报自相矛盾的 `refused model_output_rejected`。live 重跑 Q013/Q040 均为 `clarify`（口径选项不变）。
2. **D（跨币种 top-N）**：`plan/executor.py` `_apply_mapping` 的 top_n 改走 `_top_n_per_currency`：映射合并后的行带 `currency` 列时，按币种分组各取 top_n（行已按指标降序，保序过滤）；无币种列维持全局切片。SQL 仍无 ORDER BY、不跨币种比原始数值。Q006 现返回 3 行（HKD 客户007 467,063.46 / USD 客户006 452,441.20 / CNY 客户002 393,952.16，已对库核实）。残留口径问题：分币种第一名不等于「折算后最高」，跨币种统一排名仍需 FX 政策（同 Q024 澄清路径），未在本轮定义。
3. **E1（计数口径缺口）**：
   - pack：新增 `models/contracts/metric/contract_count.yaml`（`count`、无内嵌过滤、grain 合同，别名 合同数量/合同份数，description 写明不过滤状态），legacy JSON 镜像同步。
   - `planner._count_substitute`：计数问句撞上非计数指标时，同模型同 grain 的已认证 `count`/`count_distinct` 才可顶替；别名证据唯一者先，否则取无内嵌过滤的唯一者，都没有仍 `count_metric_required`。`count_substituted` 标志豁免 A 类 ngram 护栏（计数问法+同模型同粒度+认证计数指标本身就是证据）。
   - 模型侧对应豁免：`_model_metric_ids` 对模型提交的 count 指标，问句命中 `count_phrases` 时不再因别名缺失丢下（live 里模型经 `discover_schema` 找对 `contract_count` 曾被误丢）。
   - **模型路径信号闸缺口（live 第二轮实测暴露）**：`_slots_from_request` 此前不带词法 `unmatched_constraints`，模型把「正在审批」塞进 `entity_values` 时绕过了审批信号闸，执行出 contract_id='正在审批' 的 0 行假答案。已修：模型槽位合并词法 `extracted/unmatched_constraints`（与 `_proposal` 的合并语义一致），配置信号对模型路径同样拒绝，有回归测试。
   - Q008「有多少份合同正在审批？」：`config.slot_filling.unsupported_constraint_signals` 增 `{"id": "approval_status_unmodeled", "phrases": ["审批"]}`，命中即 `unmatched_constraint:approval_status_unmodeled` 拒绝并说明——夹具状态只有 DRAFT/EXPIRED/SIGNED/TERMINATED，「审批」未建模，不许静默数全部合同（对照测试证明剥掉信号就会退化成数全部，信号防的正是这个）。gold 与数据错位维持记录。
   - Q030「C001 有多少份合同？」执行 `contract_count`（无 SIGNED 过滤），得 2。
4. **Q030 规范实体过滤（新通用机制）**：C001 解析在 `crm.customers`（canonical 主表），从合同事实表走图不可达。`_entity_filters` 在 `_append_path` 失败且该表是某 canonical 实体的 `canonical_key` 主表时，改向上返回 `canonical_filter`（不静默丢过滤）；`_aggregate_plan` 把它挂到 `entity_mapping`：已有映射维直接用；没有映射维时，事实表上**恰好一条** `maps_to_entity` 同 id 的列才允许自动选（多于一条即角色歧义照拒），并把该源 id 维补进分组——executor `_apply_mapping` 在 canonical 合并（多源 id 计数求并）后按 `canonical_filter` 等值过滤（比较发生在 relabel 之前）。映射挂不上、实体 id 不匹配均 `dimension_not_reachable`，不查库。直接可达或图可达的实体过滤路径不变（Q004/Q005/Q037 回归覆盖）。
5. **E2（发票粒度回款）**：pack 新增 `models/finance/dimension/invoice.yaml`（别名 发票，`finance.payment_allocations.invoice_id`）；`cash_collected` 增别名「已收」（「已收金额」不是「已收了多少钱」的子串，词法证据必须精确）；JSON 镜像三处同步。Q020「每张发票已收了多少钱？」执行，40 行与逐库真值一致（JOIN payments 为 many_to_one，无扇出）。
6. **paired 路径扇出回归（E2 副作用修复）**：`_paired_metrics` 两份独立合计不再带入名词维（时间/快照维保留；「X 和 Y 分别是多少」的取值段是指标名词不是分组依据）。否则「发票总额和到账金额分别是多少？」会把 invoice 维塞进对侧模型触发 `invoiced_amount:fanout_risk`（Q019 回归，已随修随绿）。
7. **E3（过期映射带 caveat 回答）**：`config.planner.expired_mapping_caveat` 新增模板（映射过期日期、历史归属、不做现属判断）；planner 的 `mapping_expired` 分支有模板时改 `answer_with_caveat`、execution 保留（含 `expired` 块），无模板回退原拒绝（fail clearly）；`agent._after_execute` 同步该分支。Q036 现为 `answer_with_caveat`，说明「2023-12-31 过期、历史归属 C001、不做现属判断」。
8. **F（导出层）**：`out/run_live.py` 记录增 `truncated`/`truncated_to`/`parts`/`comparison`/`detail`/`issues`/`expired` 字段。

矩阵变更（`tests/test_phase6.py.EXPECTED_BUCKET`）：Q020 refuse→execute、Q030 refuse→execute、Q036 refuse→answer_with_caveat。

回归测试（新增 10 个）：`tests/test_planner.py` 8——跨币种 top-N 分币种真值（HKD/USD/CNY 三行）、Q030 计数执行（contract_count、无 SIGNED 过滤、计数=2）、计数顶替 pack 驱动（剥 contract_count 仍 `count_metric_required`）、审批信号 config 驱动（含剥信号对照）、Q020 逐行真值（40 行、INV0001/INV0040、many_to_one）、Q036 caveat（decision、expired 块、文案含日期与 C001）、模型提交 count 指标免于误丢+非计数指标仍丢（2 个）、模型路径不绕过审批信号闸；`tests/test_phase15.py` 2——`_finish` 白盒（refused+pending→clarify）、Q036 经 Agent 的 caveat。另更新：`test_phase5.py` Q006 断言改 3 行分币种；`test_planner.py` count/explore 测试的 Q008 断言改信号拒绝、expired 段改 `answer_with_caveat`。

验证：`python -m pytest` → **304 passed**（基线 293 + 新增 10 + 更新 1），`tests/test_architecture_hygiene.py` 全绿。live 重跑 40 题三轮（`out/live-questions.json` 为第三轮）：Q006 三行分币种（HKD 客户007 467,063.46 / USD 客户006 452,441.20 / CNY 客户002 393,952.16）、Q008 模型路径也 `unmatched_constraint:approval_status_unmodeled`、Q013/Q040 clarify、Q020 执行 40 行、Q030 执行计数 2（带客户标签）、Q019 parts 导出、Q023 `truncated: true, truncated_to: 20`。**live 模型波动（非逻辑回归，固定顺序套件 304 绿 pin 住逻辑）**：Q036 固定顺序是 `answer_with_caveat`（测试 pin），live 里模型把 `PTY-001-OLD` 塞进取值槽位走了 `unknown_value` 澄清，安全但答非所问；Q014/Q015 模型同样把「订单、商品明细」「每个」等措辞塞进取值槽位触发澄清；Q032/Q038 在不同轮里出现模型停步或 `system_id` 选错（`system_mismatch` 安全拒绝）。这些是模型提示词/选词余量，规划器侧均已按不静默、不冒充处理。

## 决策

- 接库是为了少写，不是多写一份清单。人可以审，但不能被要求把几百张表的列敲进 `catalog.json`，也不能从零写每一条指标、歧义和编号。SQLite 已经从 `sqlite_master` 生成目录，`profile` 按抽样起草这三类 YAML。`status: candidate` 的指标不能聚合。Phase 16 的 MySQL 用同一条 `catalog` 命令读 `information_schema`，不另做一套手工目录。表注释和列注释到那时再抽成别名。
- 问数信号不靠把口语量词越加越长。配置里的量词仍在。实体显示名、指标和维的别名也算。包里任意编号正则命中（含 `candidate`）直接 `data_query`，置信度是 `routing.confidence.identifier`。写操作仍先拒绝。对不上这些的句子仍是 `needs_classification`。模型打开后也先看这条路由：它不能把未识别的口语改判成问数，也不能在同一轮里既澄清又执行。
- 主管要的是语义平台出计划 + 厚 Agent 取数，不是「四种 SQL 形状封顶」。Phase 1–7 的校验、检索、pack 加载留下；Phase 8 把规划升为 `submit_semantic_query` 工具；Phase 9 已换成对象图计划生成。
- 模型提交语义请求，不提交 SQL、SPL、JOIN 列表、物理列名。计划生成器可以输出带方言的可执行 SQL；那不是「模型写 SQL」。
- 扇出、未认证口径、角色不清：澄清或拒绝。Agent 重试只改语义请求里的过滤/指标/系统选择，不换未认证边。
- 求和、平均、计数仍只走认证指标和扇出检查。单表看明细是计划生成器的另一种模式：一张目录里的表、不 JOIN、不聚合，行数上限放在配置里。模型不写这条 SQL。「最近」只在该表恰好有一个 `time_role` 维时排序；否则不编排序。列权限到 Phase 18 再裁。没找到口径时不执行这个口径；若检索已经命中别的认证指标，拒绝或澄清要带上这些指标 id，用户选定后按澄清恢复。选项来自本体，不由模型现编。
- 新问法：先看对象图能否声明；再给计划生成器加算子并回归；复杂分析拆成多步认证查询。不以 BIRD 金 SQL 为成功标准。
- 第一种新引擎写 Connector；同引擎第二个库只加包和连接配置。跨引擎不在单条 SQL 里 JOIN。
- `rms` 来自旧招聘工作，`bird-mini-dev` 来自 BIRD；都要转成 pack 后才进本仓库的模型目录。大脑仍是确定性顺序时不做这场共存大考，等在线模型能选工具之后再测。Phase 11 只把现有 SQLite 收成 Connector。
- 可变词表和阈值在 pack 或 `config/default.json`。配置/pack 变更必须有测试。
- 排序分是证据不是置信度。不编造数字。
- 明文 API key、网关地址和模型名不进 Git。`config/default.json` 的 `model` 只写环境变量名、协议 `openai`（OpenAI 兼容的 `chat/completions`，不是供应商）和超时、token 上限。提示词、超时和 token 的上下界、行样本上限、抽样问句都在 `config/default.json`，不写在 Python 里。每人把 `.env.example` 复制为 `.env`，三件套用 `OPENAI_BASE_URL`、`OPENAI_API_KEY`、`OPENAI_MODEL`。环境变量优先；没设时用配置里的 `model.base_url`、`model.api_key`、`model.name`。`config/local.json` 在启动时盖住 `config/default.json` 的同名项，并且不入库。开关仍是 `DATA_AGENT_MODEL_ENABLED`。命令行读取当前目录的 `.env`，不覆盖已有环境变量。pytest 不读 `.env`。
- 澄清会话进 SQLite 并带 TTL，不用进程内内存表应付多 worker。
- 审计是 JSONL：提问人、时间、语义请求、计划编号、行数、列名。不记 key、连接串、结果明细。明细只出现在当次响应里。

## 下一步

Phase 15 已完成。下面从 Phase 16 起。未点名的阶段不要提前开工。同比、环比、窗口仍是计划生成器的缺口，不插进这些步骤。每阶段做完：测试、README 里受影响的命令、本文件的证据和限制；然后停，等用户说「执行 / 继续」再做下一阶段。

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

- `enabled`：默认 `false`。false 时走固定工具顺序，现有测试不访问网络。`.env` 里的 `DATA_AGENT_MODEL_ENABLED` 可以覆盖它，这样换人测试不必改 JSON。
- `provider`：`openai` 只表示 OpenAI 兼容的 `chat/completions`。它不是供应商，也不决定模型名。
- 地址、模型 id、密钥只写环境变量名：`base_url_env`、`model_env`、`api_key_env`。值在 `.env`，不进 Git，也不写进 `config/local.json`。
- `timeout_seconds`、`max_tokens` 是默认值和上界。同名环境变量可以覆盖，仍受同一上界约束。

`enabled` 为 true 时，缺地址、模型名或密钥分别是 `model_base_url_missing`、`model_name_missing`、`model_api_key_missing`。不要悄悄退回词法路径，也不要在代码里放一家供应商的默认地址。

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

**看明细。** 计划生成器增加单表行样本：事实表必须在目录里，不走 JOIN，不算 `SUM` / `AVG` / `COUNT`。行数上限是 `config.query_plan` 里的正整数，并有上界。问句里的「最近」只有在该表恰好一个 `time_role` 维时才按它排序；没有就不排。模型不能提交 SQL 或物理列来打开这个模式。候选边仍然不能拿来连接。Phase 18 的禁列规则以后同样作用在这些返回列上；本阶段夹具没有列策略。

**拒绝时的引导。** 问句对不上已有口径时仍然不执行该口径。检索已经命中的认证指标放进结构化选项（id 加显示名）。`enabled` 为 false 时用固定问句模板；为 true 时模型只润色这句问话，不能增删选项，也不能把没检索到的名字说成已经有了。用户选定一项后，走现有澄清恢复，下一轮才按该指标规划。一个选项都没有时，仍是现在的 `insufficient_evidence`，不编一句「可以查签约金额」。

**本阶段不做。** 不接 MySQL，不导入 `rms` / BIRD，不把 `search_systems` 的结果在模型不知情时写进规划器。同比 / 环比 / 窗口不加。不在本阶段做可点击的页面；选项在 JSON 里，页面留到 Phase 17。

**完成标准。**

- `enabled: false` 时，Q001 的工具轨迹、`你好`、`删掉合同`、香港先澄清再答「买方」、`max_steps` 过小会在执行前停止，这些与 Phase 8 一致。
- 假模型：给出合法的 `signed_contract_amount` 请求则执行；给出 `run_sql`、`joins` 或未知指标则不执行；`system_id` 与指标所属系统不符则 `system_mismatch`。
- 假模型第一轮提交了指标和时间并触发香港澄清；第二轮只恢复「买方」、不再提交这些字段。执行计划里仍有原来的指标和时间。第二轮若改传一个对不上的 `system_id`，结果是 `system_mismatch`，不查库。
- 全套测试不需要 API key，不访问外网。本文件写明假模型覆盖了哪些边界。
- 单表行样本：目录里的一张表、配置里的行数上限、无 JOIN、无聚合，可以执行。「最近」在没有唯一 `time_role` 时不排序。求和问句在指标仍是 `candidate` 或根本没有时，不改走这条样本。
- 引导：检索命中两个认证指标而问句对不上时，返回澄清且 `execution` 为空，选项就是这两个 id。用户选定其中一个后才执行。检索为空时没有选项，也不出现凭空编出的指标名。假模型多说一个不在选项里的名字时，该名字不进入下一轮计划。

**已完成（2026-12-09）。** `python -m pytest` → **259 passed**。命令行启动时读取当前目录的 `.env`（模板是 `.env.example`），不覆盖已经存在的环境变量。假模型覆盖：合法 `signed_contract_amount` 会执行；`run_sql`、`joins`、未知指标不执行；`system_id` 为 `sales` 时 `system_mismatch`；未知系统 id 为 `unknown_system`；`你好` 即使要求 `execute_plan` 也不查库；空输出是 `model_output_rejected`。香港第一轮提交指标和 `month` 后澄清，同一轮不执行；第二轮只答「买方」时计划仍有该指标并执行。问句里没有粒度词时不按 month 分组。另一次只提交「买方」且 `system_id=sales` 时不执行。`enabled` 为 true 且缺地址、模型名或密钥时，原因分别是 `model_base_url_missing`、`model_name_missing`、`model_api_key_missing`，步骤为空。环境变量里的地址和模型名会进入客户端，JSON 里没有供应商地址。行样本：`列出 invoices 多少` 为 `row_sample`，行数是 `row_sample_limit`，SQL 无 JOIN、无 SUM/AVG/COUNT。`列出最近的 orders 金额` 不排序；`列出最近的 invoices 多少` 按 `issued_at` 降序。精确别名模式下「去年签署的合同总金额是多少？」仍是 `insufficient_evidence`。`列出草稿金额` 在指标为 `candidate` 时是 `metric_not_certified`。引导：`签约金额和报价金额` 的选项就是这两个 id，`execution` 为空；选定 `signed_contract_amount` 后才执行。`金额合计` 没有选项，原因里没有「签约金额」。假模型把问句润色成含「虚构指标」时，该名字不进选项，也不进下一轮计划。Q017 从 refuse 改为 clarify。`.github/workflows/model.yml` 只有 `workflow_dispatch`，确认密钥存在时不打印它。没有用真实接口跑过问答。

模型提交的 `dimension_ids`、`in_values`、`entity_values` 可以是单个字符串；比较条件不是对象或缺 `op` 时丢掉该项，问句里的「大于」仍由 `comparison_patterns` 补上。带 `field_id` 的比较条件继续拒绝。模型调用 `ask_user` 且不带 `answer` 时记一条未接受的观察并继续，不把整轮收成 `ask_user missing arguments`。`python -m pytest` → **268 passed**。`top_n` 为 `""`、`0` 或 `"0"` 时当作没填，负数仍拒绝。模型提交的 `in_values` 若不出现在问句里则丢掉，问句里的歧义取值（如「香港」）仍保留；角色澄清只认用户回答，模型自填一个维度不算已澄清。`discover_schema`、`search_systems`、`locate_value` 本轮已调用过就不再查库。`planner.as_of_date` 为 `today` 时用运行当天，写 `YYYY-MM-DD` 时用那一天。「去年」「今年」取该日期的年份。时间粒度只取问句里的 `time_bucket_phrases`（每月、趋势等）；问句没有这些词时，模型写的 month 不分组。认证指标的别名不在问句里时，改用问句唯一对上的指标，对不上就不执行；目录里没有的 id 仍是 `metric_not_certified`。`metric_id` 为一项数组时解开，两项及以上是 `unresolved_ambiguity`。`python -m pytest` → **269 passed**。这三处还没有重跑 40 题。问句命中 `count_phrases`（多少份、几个、最多）时只接受 `count` / `count_distinct`，否则 `count_metric_required`，不改走金额汇总。`list_phrases`（查找）走 `row_sample`，比较条件和该表上唯一认证指标的过滤留在行上，不求和。`explore_phrases`（在哪些表）在 `discover_schema` 之后停，原因 `catalog_only`。`definition_phrases`（加起来、就是、是不是）命中两个认证指标时澄清，只命中一个时 `unresolved_definition`。`fx_phrases`（转换成）先问配置里的 `fx_question`。`routing.deny_phrases`（私人电话）在数据信号之前返回 `denied`。`python -m pytest` → **271 passed**。审批中合同数还没有对应的认证指标：合同头表的状态里没有「审批」。40 题还没有重跑。`time_phrases` 里的绝对年份正则（`2025 年`）和「去年」一样取该年 1 月 1 日到下一年 1 月 1 日。问句里恰好两个认证指标的别名，且不是「加起来 / 就是 / 是不是」时，各做一份计划；「更高 / 更低」按币种比较这两份结果，不合成一个新指标。多于两个仍澄清。`python -m pytest` → **273 passed**。C001 按声明列点查 `customer_tier`；PTY-001 用映射表的 `valid_from` / `valid_to` 和当天返回当前规范客户，PTY-001-OLD 为 `mapping_expired`。已绑定到其它列的编号不再当作维度过滤值。订单金额按 `sales.orders.customer_id` 分组，不 JOIN 明细。回款经 `allocation_to_payment` 归到规范客户，并按付款币种分组。不在该维列取值里的过滤值会澄清（`unknown_value_question` 为空则仍按 IN 过滤）。只说「城市」且没有角色时澄清买方、卖方或联系人。`cash_collected` 上无法解析的跨表状态过滤已去掉，夹具里的付款都是 SETTLED，所以「发票总额和到账金额」「合同金额和已回款金额」可以并排执行。合同 SK-0001 的应收还没有认证指标。`python -m pytest` → **274 passed**。过滤解析器接受 `finance.payments.status='SETTLED'`，`cash_collected` 的这条过滤已加回，并顺着已知边挂到付款表。维度别名只留名词；`每个` / `按` / `各` 在匹配前剥掉。`buyer_city`、`seller_city`、`contact_city` 共用 `concept: city`，问句点到共同说法又没点角色时澄清。`city_role.yaml` 已删除。`python -m pytest` → **274 passed**。40 题还没有重跑。`hong_kong_role.yaml` 已删除：问句里的取值若落在同一 concept 的多列上、又没点角色，才澄清。指标过滤只改缩进不算删口径。`python -m pytest` → **277 passed**。40 题还没有重跑。

### Phase 16 — MySQL Connector，以及 `rms` / `bird_*` 共存

**目的。** 模型已经能在 SQLite 夹具上选工具之后，再证明第二套引擎只加 Connector，第二个库只加 pack 和连接配置。评的是选库、选表、该问时反问、`rms` 上原有问法的决策不变。BIRD 金 SQL 字符串不是通过条件。Phase 15 的单表行样本和拒绝引导用同一份计划，不为 MySQL 再写一条查询文本。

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

**审计。** 配置写 JSONL 路径。每条记录：调用方、时间、语义请求、计划编号、行数、列名。不记录 key、连接串、SQL 文本、参数、结果行。结果行只留在当次 HTTP 响应里。测试用临时文件：响应里有行，审计行里没有这些单元格，也没有 `OPENAI_API_KEY` 的值。日志路径进 `.gitignore` 的运行目录，不把审计文件提交进库。

**预算。** `config.budget` 写单轮最大查询次数和最大返回行数（可与现有 `agent.max_steps`、`max_result_rows` 对齐，但数值以这份配置为准）。超出后停止，原因 `budget_exhausted`，不再执行。改配置即可让同一问句从执行变成停止，并有测试。

**取消。** 工具与工具之间检查会话上的取消标记。标记在 `submit` 之后、`execute` 之前被置上时，不执行。HTTP 层提供取消这一个会话的入口。取消标记是会话表上的一列，读和写都用 Phase 17 已经打开的 WAL 和 `busy_timeout`。一个 worker 正在读这行、另一个 worker 写入取消时，写入应当等到超时之内成功，而不是 `database is locked`。

**模式漂移。** 执行前用 Connector 读真实列（SQLite 用 `PRAGMA table_info`，MySQL 用只读元数据查询），与目录里的列对比。缺列或类型对不上计划要用的列：原因 `schema_drift`，不执行这条计划。目录与库一致时，行为与现在相同。

**行/列权限。** 放在配置或 pack，按系统列出不可返回的列，以及必须加上的认证过滤（沿用已有口径过滤的形式，不接受一段 SQL）。被禁的列不是分组维度时，执行器从 SELECT 和返回列里去掉它。它恰好是当前查询的分组维度时，不能只删 SELECT、留下 GROUP BY；直接拒绝，原因 `permission_denied`，不执行。测试：禁掉一个非分组列后结果不含该列，拿掉策略后该列回来；禁掉「按销售代表统计」里的销售代表列时得到 `permission_denied`。两种情况都不改 Python。没有策略时，结果与现在一致。

**本阶段不做。** 不实现完整账号体系和登录页。不把审计扩展成记录结果明细。同比、环比、窗口仍不在这里做。

**完成标准。** 上述五条各有失败和通过的测试。Phase 14 的密钥扫描仍通过。`python -m pytest` 全绿后，在本文件把「没有生产权限、审计、预算」改为已具备的范围，并写明还没有登录系统。
