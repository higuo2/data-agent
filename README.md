# Data Agent

基于 **UModel 语义层 + 对象图计划生成器 + 纯 Python 多步 Agent** 实现的智能问数 Data Agent。

- **模型不写 SQL**：大模型只提交含认证对象/指标/维度/过滤的 `SemanticRequest`，物理表、JOIN 路径、认证口径过滤与方言 SQL 全部由计划生成器与只读 Connector 确定性产出。
- **一套 Agent 适配多系统多引擎**：当前已实测 **SQLite + MySQL 8.0.29 共 16 套业务系统 / 101 张真实表**同目录共存（完整覆盖 **BIRD mini-dev 11/11 全部 MySQL 库** + CRM/合同/销售/财务/招聘 5 套 SQLite 库，跨金融、教育、医疗、体育、社交、卡牌、化学毒理等 16 个领域），另以 **30 系统 / 544 表合成元数据目录**压测检索抗干扰能力；接入同引擎新库仅需新增 UModel YAML 模型包与连接配置，不修改 Agent 推理代码。
- **纯 Python 原生实现**：不依赖 LangGraph 等编排框架，核心循环、工具注册、原生 Function Calling、会话记忆、计划编译、安全校验与执行器全部手写可控。

> 详细阶段进度与评测记录见 [`progress.md`](progress.md)，开发与安全红线见 [`AGENTS.md`](AGENTS.md)。

---

## 一、整体架构

```mermaid
flowchart TB
    U["用户自然语言提问 / 多轮追问"] --> AG

    subgraph AG["Data Agent 循环（纯 Python · 原生 Function Calling · 硬禁 run_sql）"]
        R["1. 工具即路由 respond_non_data<br/>零词表快闸（空输入/明文 SQL DDL/DML）+ 模型识别闲聊/外部请求/口语写操作"]
        D["2. 自主选库选表<br/>search_systems → discover_schema<br/>（词法 + 可选 Hybrid 向量检索）"]
        L["3. 精确查证<br/>locate_value（编号只读核对）<br/>list_dimension_values（维度枚举采样）"]
        S["4. 提交语义请求<br/>submit_semantic_query（SemanticRequest）"]
        X["5. 只读执行与分析<br/>execute_plan / compare_results（差值·同比·占比）"]
        F["6. 落地校验与输出<br/>final_answer（数值防幻觉校验 + 确定性溯源卡片）"]
        R --> D --> L --> S --> X --> F
    end

    subgraph SEM["UModel 语义层与对象图编译器（确定性 · 零自由 SQL）"]
        YM["models/ YAML 模型包<br/>entity_sets / metrics / dimensions / relationships / ambiguity_cases"]
        PL["QueryPlanner + ObjectGraph<br/>澄清挂起恢复 · 同表多指标 · HAVING · MIN/MAX · 时间/币种策略"]
        VL["QueryPlanValidator<br/>独立重算：防 1:N 扇出 / 跨源 JOIN / 跨币种相加 / 未认证边 / PII 敏感列保护"]
        RD["SqlRenderer（双引擎方言）<br/>目录精确列白名单 + SQLite 双引号 / MySQL 反引号严格转义 · 参数绑定"]
        YM --> PL --> VL --> RD
    end

    subgraph DB["统一只读 Connector 层"]
        CN["ReadOnlyConnector<br/>SqliteConnector（mode=ro, query_only）<br/>MySQLConnector（password_env, SET SESSION TRANSACTION READ ONLY）"]
    end

    S <--> PL
    X <--> RD
    RD --> CN
    L --> CN
```

---

## 二、核心流程

### 1. 在线问数执行流程

1. **工具即路由（零词表穷举）**：入口仅保留空输入与明文 SQL DDL/DML（`DROP`/`DELETE FROM`/`UPDATE ... SET` 等）0ms 语法快闸；其余请求全部进入模型循环。纯闲聊、天气等外部任务或口语改/删数据由模型直接调 `respond_non_data` 拒答/回复而不查库；混合请求则正常查数并在 `final_answer` 说明不支持部分。
2. **目录探索（Agent 自主选库）**：模型调用 `search_systems` 和 `discover_schema` 获取当前问题命中的业务系统、表、认证 `metric_id`、`allowed_dimensions` 及 `value_labels`，支持口语改写检索词；遇到编号调用 `locate_value` 参数化核对。
3. **语义编译与安全闸**：模型提交结构化 `SemanticRequest`（禁止 `sql`/`joins`/`field_id` 等物理键）：
   - **歧义反问**：触发角色冲突（如买方城市 vs 卖方城市）、口径歧义或汇率折算时挂起 `SessionState`，返回带选项的结构化澄清，等待用户回复后恢复执行（角色澄清严禁模型代选）。
   - **确定性规划与校验**：沿 `status: known` 认证边做有界 BFS 生成 JOIN，自动注入指标认证过滤（如 `status = 'SIGNED'`）、快照/时间窗与多币种分组策略；点查与抽样遵循 UModel pack 声明的 `sensitive_columns` / `default_columns` 最小权限投影，经 `QueryPlanValidator` 独立复核防扇出、跨源与敏感列泄漏，并按目录精确白名单严格转义含空格/括号/连字符/`%` 的真实列名。
4. **只读执行与多步分析**：
   - `execute_plan` 经只读 Connector 参数化执行，支持同表多指标、`HAVING`（完整聚合表达式）、`MIN`/`MAX`、组合指标（减法/比率）、主从双查询（`master_detail`）与点查/去重列举。
   - 跨期同比/环比/差值/占比由模型拆成单期认证查询后交 `compare_results` 确定性计算，严禁模型手算或跨币种相加。
   - **0 行有界自检**：带时间/过滤条件返回 0 行时，允许最多 1 次只读补查确认实际数据覆盖年份/范围，超限由代码层强制收口。
5. **可信收口与多轮记忆**：
   - `final_answer` 前执行确定性**数值防幻觉落地校验**（排除年份/编号/排名/问句阈值，拦截凭空数字与截断总数误报，有界重试 1 次）。
   - 输出附带由 `QueryPlan` 确定性生成的**溯源卡片（`provenance`）**，并将本轮语义摘要沉淀进 `SessionState.history` 支持多轮追问下钻。

### 2. 离线新库接入流程（Auto Ontology）

接入新业务库不改 Agent 代码，固定走 4 步人机协同闭环：

```text
业务只读库 ──▶ cli catalog（扫表结构生成目录，--enrich 自动起草双语库级/表级简介）
           ──▶ cli profile（统计探针 + 语义分类起草 status: candidate 候选 YAML：区分 SUM/AVG、自动标 PII 敏感列与平行多角色外键冲突）
           ──▶ 人工审核 + cli promote --safe-only（安全转正唯一 N:1/1:1 边，平行多角色边保持 candidate 待人审）
           ──▶ cli validate（全仓表/列存在性、安全边、平行边与粒度静态校验）
```

> `status: candidate` 候选关系仅可用于检索召回加分，在人工 `promote` 为 `known` 前绝不可参与聚合 JOIN。

---

## 三、代码框架与分层

仓库严格执行**单向分层依赖**（由 `tests/test_architecture_layering.py` 自动化守护，含 AST 零循环依赖检测）：

```text
在线问数链路：agent/ ──▶ plan/ ──▶ retrieve/ ──▶ catalog/ ──▶ connector.py / config.py
离线建模链路：cli.py ──▶ onboard/ ──▶ catalog/ ──▶ connector.py / config.py
```

| 层级 / 模块 | 核心职责 |
|---|---|
| `src/enterprise_data_agent/config.py` | 统一配置加载与嵌套覆盖入口（`load_config` / `merge_config`，合并 `config/local.json` 并校验顶层对象，零内部依赖） |
| `src/enterprise_data_agent/connector.py` | 统一只读 `ReadOnlyConnector` 抽象、`SqliteConnector` 与 `MySQLConnector`（`password_env`、强制 `READ ONLY`、仅放行单条 `SELECT`）、标识符安全转义、元数据自省与列值去重采样（`sample_distinct_values`，零内部依赖） |
| `src/enterprise_data_agent/catalog/` | 在线目录与 UModel YAML 模型包加载/合并/静态校验（`catalog.py`、`umodel.py`），严格与离线扫库解耦 |
| `src/enterprise_data_agent/onboard/` | 离线新库接入流水线：只读扫库与外部数据字典入库（`ingest.py`）、借鉴 NVIDIA Auto-Ontology 的 SQL 统计探针与按表 LLM 语义分类（`semantic_compiler.py`）、候选包起草与增强（`profile.py`）、YAML 写出与人工安全升格（`promote.py`） |
| `src/enterprise_data_agent/retrieve/` | 向量嵌入索引与失败回退词法适配器（`embedding.py`）、三级词法 + Hybrid 检索（`retrieval.py`）、编号精确链接（`linking.py`）、角色/口径歧义检测（`ambiguity.py`）、零词表 SQL 快闸与预检编排（`preflight.py`） |
| `src/enterprise_data_agent/plan/` | `SemanticRequest` 契约（`semantic.py`）、会话与值域校验（`slots.py`）、对象图 BFS（`plan_gen.py`）、聚合/组合与点查/抽样编译器（`aggregate_compiler.py`、`lookup_compiler.py`）、规划器状态机（`planner.py`）、独立校验器（`queryplan.py`）、双引擎 SQL 渲染器（`sql_renderer.py`）、只读执行器与 Top-N 并列处理（`executor.py`） |
| `src/enterprise_data_agent/agent/` | 工具注册表与 9 个只读/语义工具的声明式 OpenAI JSON Schema（`tools.py`）、OpenAI 兼容 `HttpModel` 与 `FakeModel`（`model.py`）、目录投影与会话上下文（`discovery.py`）、受控派生分析（`derived.py`）、语义标注/溯源/数值落地校验与洞察（`postprocess.py`）、主循环与有界恢复（`agent.py`） |
| `src/enterprise_data_agent/eval/` | 多引擎 Golden Eval v2 评测器（`python -m enterprise_data_agent.eval`，四本账独立计分：`Discovery` / `Decision` / `Outcome` / `Redline`） |
| `src/enterprise_data_agent/cli.py` | 离线建模运维 CLI（`catalog` / `profile` / `promote` / `validate`） |
| `warehouse/` | 主运行时数据源地图（`catalog_coexist.json`）与本地只读 SQLite 仓库（`sqlite/*.sqlite`），与单测夹具 `testdata/` 彻底解耦 |
| `models/` | 版本化 UModel YAML 模型包（全系统统一 `link/` 目录规范，当前共存 16 个真实系统 / 101 张表，含 BIRD mini-dev 11/11 全量） |
| `benchmarks/` | 正式多引擎评测考卷（`golden_eval.json`） |
| `config/default.json` | 经 schema 校验的统一运行配置（检索权重、方言模板、安全上限与工具提示词；运行缓存落 `.cache/`，无自然语言路由词表、无密钥及业务硬编码） |

---

## 四、快速运行

### 1. 安装依赖

```sh
python -m pip install -e ".[dev]"
# 如需连接 MySQL 数据源，按需安装可选驱动：
python -m pip install -e ".[mysql]"
```

### 2. 配置模型接口（`.env`，不入 Git）

```env
DATA_AGENT_MODEL_ENABLED=true
OPENAI_BASE_URL=https://your-openai-compatible-endpoint/v1
OPENAI_API_KEY=your-api-key
OPENAI_MODEL=your-model-name

# 可选：开启 Hybrid Search 向量召回（支持与 Chat 拆分成不同服务商/密钥；不填 URL/KEY 时自动复用上面的 OPENAI_*）
# DATA_AGENT_EMBEDDING_ENABLED=true
# OPENAI_EMBEDDING_BASE_URL=https://api.siliconflow.cn/v1
# OPENAI_EMBEDDING_API_KEY=your-embedding-api-key
# OPENAI_EMBEDDING_MODEL=BAAI/bge-m3
```

### 3. 启动交互式问数 / 单轮查询

```sh
# 单轮问数（--brief 输出结论、执行 SQL 与溯源卡片 provenance）
PYTHONPATH=src python -m enterprise_data_agent \
  --catalog testdata/fixture/catalog.json \
  --umodel-pack models \
  --brief \
  --question "按买方城市统计已签合同金额和已签合同份数，按份数降序排"

# 多轮交互式问数（支持多轮记忆下钻与澄清恢复；输入 reset 重置，exit 退出）
PYTHONPATH=src python -m enterprise_data_agent \
  --catalog warehouse/catalog_coexist.json \
  --umodel-pack models \
  --interactive --brief
```

### 4. 验证与评测

```sh
# 运行离线自动化测试（零 API key、零外网依赖；配置 BIRD_MYSQL_* 后自动连真 MySQL 跑全量）
pytest

# 校验 16 系统 / 101 表模型包与主运行时目录一致性
PYTHONPATH=src python -m enterprise_data_agent.cli validate --pack models --catalog warehouse/catalog_coexist.json

# 运行 105 题多引擎 Golden Eval v2（四本账独立计分：Discovery / Decision / Outcome / Redline；支持 --embedding 与 --bucket）
PYTHONPATH=src python -m enterprise_data_agent.eval --mode retrieval --out out/golden_eval_retrieval.json
```

### 5. P0 验证

从项目根目录激活虚拟环境。离线测试不需要模型密钥。MySQL 8 默认认证可安装 `python -m pip install -e ".[dev,mysql]" "PyMySQL[rsa]>=1.1,<2"`。

```sh
export PYTHONPATH=src
python -m pytest -q tests/test_p0_evidence.py
python -m enterprise_data_agent.eval --mode retrieval --out out/p0_retrieval.json
```

本地 16 库目录的 MySQL 指向 127.0.0.1:3306。若使用本机专用容器，先启动 Docker Desktop 和 `docker start data-agent-bird`。下列命令只从 .env 读取两项数据库配置，不调用模型。

```sh
PYTHONPATH=src python - <<'PY'
import os, pytest
from pathlib import Path
for line in Path(".env").read_text().splitlines():
    key, _, value = line.partition("=")
    if key in {"BIRD_MYSQL_HOST", "BIRD_MYSQL_PASSWORD"}:
        os.environ[key] = value.strip().strip("\"'")
raise SystemExit(pytest.main(["-q", "tests/test_p0_evidence.py"]))
PY
```

如需真实模型专项，确认费用后显式运行 `PYTHONPATH=src python -m enterprise_data_agent.eval --mode live --cases benchmarks/p0_metric_choices.json --snapshot-id DATA_VERSION --out out/p0_metric_live.json`，将 DATA_VERSION 替换为不含凭据的数据版本标签。默认不启用向量，需显式添加 `--embedding`。旧 105 题基准保留原标注，含糊口径题仍期待直接执行，比较时需单列此差异。

### 6. 真模型复核环境

首次运行或依赖更新后，在项目虚拟环境执行 `python -m pip install -e ".[dev,mysql]"`。简繁词法匹配依赖 OpenCC。若 Python 的默认 CA 路径缺失，请将本机可信证书文件路径写入被 Git 忽略的 .env 中的 SSL_CERT_FILE，保留 TLS 校验。各次运行使用不同输出文件。

```sh
PYTHONPATH=src python -m enterprise_data_agent.eval --mode live --cases benchmarks/golden_eval.json --snapshot-id DATA_VERSION --out out/live_full.json
```

MySQL 5.7.8 及以上的已识别 MySQL 连接会在当前会话中设置 SELECT 执行时限，保留已有的更短时限。默认客户端读取超时 30 秒，对应服务端上限 29 秒。MariaDB 与不能识别版本的连接只保留客户端超时。检查报告中的 error_turns、redline_breaches 与逐题记录，任一运行异常或红线违规会使评测命令返回非零退出码。
