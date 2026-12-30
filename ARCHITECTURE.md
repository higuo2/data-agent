# Data Agent 架构与验收说明

[运行说明](README.md) · [105 题评测报告](out/evaluation.md) · [逐题结果](out/scorecard.json)

## 主管速读

业务同事问“按城市统计已签合同金额”，有两个问题要先解决。城市可能指买方或卖方，同一笔合同金额也可能因为关联了两条参与方记录而重复。系统把前一个选择交给提问人，把后一个检查交给查询规划器。主管可以从这两个决策判断一次问数是否可信。

项目把数据库接入和日常问数分成两个流程。接入时，数据负责人审核表之间的关系和指标定义。问数时，Agent 在这些定义中选择要查的对象，Python 负责生成并检查查询。这样，同一个业务定义可以在不同问法和多轮追问中重复使用。

```text
接入阶段    只读数据源 → 采集表结构 → 生成候选定义 → 人工审核 → 校验发布
                                                           ↓
共享资料            数据目录（数据在哪） + 业务模型包（含义和计算规则）
                                                           ↓
问数阶段    用户 → Agent 寻找候选 → 提交指标和维度 → 校验计划 → 只读执行 → 回答核验
                     ↑                    │
                     └── 用户补充条件 ← 口径有歧义
```

当前已验证 SQLite 和 MySQL 共用一套问数代码，联合目录含 16 个系统、101 张表。已有全量真模型评测通过 103/105。验收时还需关注两道未通过的题，以及新增数据库后能否维持已有系统的表现。

## 一次问数如何完成

### 先确认城市指谁

样例库里有 40 份合同、80 条参与方记录。每份合同对应买方和卖方各一条。若一份 100 元的合同关联双方再求和，报表会多算 100 元。即使双方恰好位于同一座城市，这个错误也会发生。

| 步骤 | 谁做决定 | 合同样例中发生了什么 |
| --- | --- | --- |
| 理解问题 | Agent | 识别出要按城市分组统计金额，检索合同系统、指标和候选维度。用户无需提供表名 |
| 澄清角色 | 用户 | 买方城市与卖方城市都符合“城市”。系统保留原问题，等待用户选择，随后恢复请求 |
| 提交请求 | 模型 | 提交指标 `signed_contract_amount` 和维度 `buyer_city`。模型的工具参数中没有自由 SQL 或自选关联路径 |
| 生成计划 | Python 规划器 | 通过合同编号关联双方表，限定角色为买方，保留已签条件，按城市与币种汇总含税金额 |
| 校验和执行 | 校验器与连接器 | 检查关联是否使一份合同重复出现、字段是否允许读取。通过后绑定参数并只读执行 |
| 核对回答 | Agent 与核验代码 | 对照查询结果检查分组、数值和单位。证据不足时可在限定次数内重试，仍无法核对则拒答 |

**三个可直接打开的定义**　[签约金额](models/contracts/metric/signed_contract_amount.yaml)规定金额列、已签条件和币种策略。[买方城市](models/contracts/dimension/buyer_city.yaml)限定买方角色。[合同与参与方的关系](models/contracts/link/contract_to_party.yaml)声明一对多，要求使用角色过滤。检索命中某张表之后，仍需通过这些规则才能执行。

### 用样例数据复核一组金额

运行 [离线合同演示](README.md#离线合同演示) 即可看到下列六行。固定模拟器只提供模型的工具选择和语义参数。第一次请求缺少角色，Agent 会话等待澄清。第二次用户明确买方后，系统继承上一轮指标，自行选择关联路径并读取 SQLite。金额从实际返回行格式化，脚本不读取评测答案。

| 买方城市 | 币种 | 已签合同含税金额 |
| --- | --- | ---: |
| 上海 | CNY | 590,928.24 |
| 上海 | HKD | 700,595.19 |
| 上海 | USD | 430,507.81 |
| 香港 | CNY | 415,885.55 |
| 香港 | HKD | 568,996.85 |
| 香港 | USD | 678,661.80 |

核对终端里的 SQL。角色筛选出现在关联条件中，已签条件出现在过滤条件中，城市和币种同时进入分组。不同币种相加前需要另行确定汇率和折算日期。

安装依赖后，在项目根目录执行以下两项测试。第一项验证歧义时停止执行，第二项验证明确买方后生成的计划和实际结果。两项都使用本地样例。

```sh
python -m pytest -q tests/test_planner.py::test_ambiguous_city_is_not_executed tests/test_planner.py::test_buyer_city_question_plans_and_executes
```

## 接入新库

以新增一个采购系统为例。业务方希望回答“本季度各供应商的采购额是多少”。如果采购单头记录总金额，采购明细记录商品，接入时就要明确一笔采购按订单还是按明细计算。以下是实施示例，采购系统需要自行准备。

```text
只读连接 → 提取目录 → 生成候选指标和关系 → 数据负责人审核 → 发布模型包 → 校验与回归
                            ↑                    │
                            └── 口径或关联待确认 ──┘
```

| 环节 | 负责人 | 交付物与放行条件 |
| --- | --- | --- |
| 连接数据 | 数据库管理员 | 提供只读账号、库名和允许访问的对象。密钥通过环境变量传入 |
| 采集结构 | 接入工程师 | `catalog` 读取表、字段和主键。核对系统描述、表用途和主键是否完整 |
| 起草定义 | 接入工程师 | `profile` 从结构和数据特征提出候选对象、维度与关系。候选关系可以辅助检索，聚合计划只使用通过审核的关系 |
| 确定口径 | 业务负责人和数据负责人 | 确认已批准订单是否计入、退款如何处理、按什么日期和币种统计。核对订单与明细的关系，避免把订单金额重复累加 |
| 发布和验证 | 接入工程师 | 用 `promote` 发布经过确认的定义，执行 `validate`，加载新目录与模型包，在新旧系统上分别回归 |

已支持的引擎可以复用同一套 Agent。换成新的数据库引擎时，还需要实现连接、方言渲染和只读执行验证。接入时的 `--enrich` 会尝试调用模型，需预先确认费用和可发送的数据范围。

### 离线体验候选生成

下面用已有合同样例模拟一个刚接入的系统。SQLite 文件必须位于目录文件所在目录或其子目录中，因此把示例目录写在 `testdata/fixture/` 下。草案单独写入 `out/demo_candidates/`，便于逐项审核。正式发布前应由负责人对照源数据核实业务含义。

```sh
python -m enterprise_data_agent.cli catalog --system demo=testdata/fixture/data/contracts.sqlite --config config/default.json --out testdata/fixture/demo_catalog.json
python -m enterprise_data_agent.cli profile --catalog testdata/fixture/demo_catalog.json --config config/default.json --out out/demo_candidates
```

在 [接入测试](tests/test_onboard_profile.py) 中可查看候选与已审核关系的区别。可用以下命令验证发布和候选约束。

```sh
python -m pytest -q tests/test_onboard_profile.py::test_profile_writes_candidates_not_sql tests/test_onboard_profile.py::test_candidate_edge_cannot_aggregate_until_reviewed tests/test_onboard_profile.py::test_promote_requires_reviewer
```

## 两个上游项目如何影响了设计

**验收时可打开这两条链路。** 在新库接入工具里看字段和关系怎样成为候选，在合同演示里看已审核的关系如何约束查询。两个上游项目提供了设计思路。交付代码没有直接调用它们的 SDK、托管查询接口或在线服务。

我在接库时借鉴 NVIDIA 的候选生成与审核流程，在问数时沿用阿里 UModel 对对象和关系的建模思路。两者通过同一套 YAML 业务定义衔接。下面按实际代码说明各自影响了哪个决策。

### 阿里 UModel：业务对象如何落到可执行查询

[上游项目](https://github.com/alibaba/UnifiedModel) 通过模型包描述对象、数据集、关系和存储映射。我把其中的对象和关系思路用于问数。以合同为例，模型只需要表达“已签金额”和“买方城市”，物理字段和连接条件由程序决定。

| 可以检查的实现 | 验收时看什么 |
| --- | --- |
| [模型加载](src/enterprise_data_agent/catalog/umodel.py) 与 [合同模型包](models/contracts/) | 一个金额定义固化已签条件和币种策略。买方和卖方复用同一个城市字段，分别绑定不同的角色 |
| [对象图与计划生成](src/enterprise_data_agent/plan/plan_gen.py) | `ObjectGraph` 从合同主体沿可用关系寻找参与方。关系声明一对多，带上买方条件后才允许沿这条路径统计合同金额 |
| [计划校验](src/enterprise_data_agent/plan/queryplan.py) 与 [SQL 生成](src/enterprise_data_agent/plan/sql_renderer.py) | 独立检查关联基数、过滤和允许的字段。通过后生成目标引擎的 SQL 并绑定参数。可在演示中直接查看输出 |

这条链路由项目自己的 Python 实现运行，无需部署上游服务。模型包使用了 UModel 风格的结构，并扩展了金额、角色和币种等项目规则。本次验收范围是项目的规划和执行行为，尚未验证与上游服务的协议兼容性或模型包双向导入。

### NVIDIA Auto Ontology：数据库信息如何变成可用的业务定义

[上游项目](https://github.com/NVIDIA/auto-ontology) 从现有结构、元数据和查询上下文起草语义定义，再交给业务专家核实。我把候选生成和正式发布分开，避免自动推测出的表关系直接影响报表金额。

1. [结构采集](src/enterprise_data_agent/onboard/ingest.py) 和 [特征分析](src/enterprise_data_agent/onboard/profile.py) 读取表、列和键等信息，生成候选定义。上面的合同样例能从 6 张表起草 66 份文件。这个数量衡量草案规模，采纳率和节省工时尚未测量。
2. 负责人确认指标、关系基数与角色过滤。[审核发布](src/enterprise_data_agent/onboard/promote.py) 要求填写审核人。候选关系可以帮助发现数据，聚合前仍需通过认证与计划校验。这是本地审核流程，审核人的身份由实际发布流程保障。
3. [接入回归](tests/test_onboard_profile.py) 验证候选关系的限制与审核要求。即使结构相似，财务确认收入的日期、退货是否冲减等问题也需要业务方给出定义。

当前接入流程可选模型辅助描述和分类。历史查询挖掘、自动识别结构变更并发起重审仍待实现。在线问数使用项目自己的工具与规划器。可从 [依赖清单](pyproject.toml) 和 [命令入口](src/enterprise_data_agent/cli.py) 核对两项参考的使用范围。

## 同类开源项目怎么做

| 项目 | 从问题到执行的做法 | 对本项目的启示 |
| --- | --- | --- |
| [WrenAI](https://github.com/Canner/WrenAI) | 将指标、单位和关联规则等业务上下文提供给 Agent，用于生成受治理的 SQL，并支持图表与仪表盘 | 审阅一个指标时，应能同时找到它的定义、关联条件和示例问题 |
| [Vanna](https://github.com/vanna-ai/vanna) | 以自然语言生成 SQL，通过工具执行查询，再将结果返回给用户 | 演示时应同时展示用户看见的结论和可以追溯的执行依据 |

本项目选择让模型表达“要统计什么”，由程序决定“用哪些物理字段、怎样关联和怎样执行”。这种分工便于在执行前统一拦截重复计数和歧义。代价是遇到从未建模的指标或计算方式时，需要先补充业务定义或规划器能力。上述比较依据各项目公开说明，未做同题、同库的横向准确率测试。

## 源码导读

沿着开头的合同问题，可以从命令行一路跟到查询结果。源码位于 [src/enterprise_data_agent](src/enterprise_data_agent/)。

| 阅读顺序 | 入口 | 重点 |
| --- | --- | --- |
| 1. 接收问题 | [命令行](src/enterprise_data_agent/__main__.py) · [Agent 循环](src/enterprise_data_agent/agent/agent.py) | 交互会话如何保留上轮问题、澄清选项和执行记录 |
| 2. 找到合同系统 | [候选排序](src/enterprise_data_agent/retrieve/retrieval.py) · [工具定义](src/enterprise_data_agent/agent/tools.py) | 问题如何与库表描述、字段和业务别名匹配，模型可提交哪些参数 |
| 3. 确认买卖双方 | [业务模型](models/contracts/) · [目录加载](src/enterprise_data_agent/catalog/catalog.py) | 买方城市和卖方城市共用同一个字段，角色过滤决定选取哪一行 |
| 4. 编译查询 | [规划器](src/enterprise_data_agent/plan/planner.py) · [独立校验](src/enterprise_data_agent/plan/queryplan.py) | 指标的固定过滤条件如何进入计划，遇到关联后金额可能重复时如何处理 |
| 5. 执行和回答 | [SQL 生成](src/enterprise_data_agent/plan/sql_renderer.py) · [执行器](src/enterprise_data_agent/plan/executor.py) · [回答核验](src/enterprise_data_agent/agent/postprocess.py) | 如何绑定参数、执行只读查询、核对分组标签和数字 |
| 6. 检查行为 | [问数回归](tests/test_agent_model_runtime.py) · [证据核验](tests/test_p0_evidence.py) · [评分实现](src/enterprise_data_agent/eval/golden_eval.py) | 分别检查工具决策、查询结果和回答文本 |

业务名称、指标和关系在 [models](models/) 中维护，连接目录描述实际的表与列。[默认配置](config/default.json) 管理检索权重、模型开关和执行限制。调整业务定义后需重新加载目录，再做模型包校验和回归测试。

## 验收时还要看什么

- **问错库后能否纠正。** 检索评测只看初始候选。多步问数还允许 Agent 根据后续发现修正选择。可对照 [离线示例](README.md#选库复核) 和 [逐题判定](out/scorecard.json) 查看同一题在两种检查下的表现。
- **查对了能否说对。** [全量报告](out/evaluation.md) 中一题因统计口径冲突先澄清，另一题查到了正确结果却未能给出有依据的最终回答。两题均计入失败。
- **新系统能否复用。** 用相同问法在新接入系统和原有系统上做选库、选表、口径和数值回归，记录每道退步的题。当前成绩覆盖指定题库和快照。
- **上线需要哪些条件。** 当前交付支持本地命令行验收。正式服务上线前还需验证身份传递、逐用户行列权限、审计、查询预算与取消、密钥管理和表结构变更处理。
