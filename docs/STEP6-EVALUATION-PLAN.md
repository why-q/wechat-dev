# Step 6：全链路分层评测与脱敏样本回流方案

> 日期：2026-11-29（2026-11-30 落地含 `/dashboard/eval` 评测前端与独立交互 Demo）  
> 状态：已实现并验证（Implemented & Verified）  
> 关联背景：[RAG-DATASET-TEST-PLAN.md](RAG-DATASET-TEST-PLAN.md)、[DESIGN.md](DESIGN.md)、[FUTURE-BACKLOG.md](FUTURE-BACKLOG.md)

## 1. 目标与边界

- **建设目标（Building）**：针对当前已上线的五阶段生产客服链路（`Filter` 前置过滤 -> `Tier 1a` 精确别名 -> `Tier 1b` `/v1/systemone` 联合决策 -> `Tier 2` 仅 `0.*` 向量检索与出处核对 -> 单次澄清上限与三态工单语义续接），在仓库内建一套**零新服务、可复现的三层离线评测器**、**60 题版本化基准评测集（支持语料缺口演进标记与多轮状态夹具）**，以及**线上 SQLite 失败样本只读脱敏导出工具**，作为后续补充缺失语料、调整置信度阈值或全量放开前的自动化量化门控。
- **明确不做（Not Building）**：
  - 不部署 Baserow、Langfuse、Dify 或引入 Ragas 等重型第三方依赖（避免挤占宿主机约 `1.27 GiB` 可用内存，杜绝未脱敏文本外发）。
  - 不在 Dashboard 新增复杂网页端题库编辑器（首期采用版本化 JSONL 文件与本地表格审核）。
  - 不在本阶段补写静音舱、座位预约、储物柜等缺失语料正文（语料由后续专项补充，评测方案负责提前兼容语料扩充后的标签切换）。
  - 评测运行过程绝对不写入生产 SQLite（`/var/lib/private/wechat-relay/library-support.db`），不调用微信 `custom/send` 接口。

---

## 2. 方案选型与取舍

| 方案 | 做法简述 | 评估结论 |
|---|---|---|
| 极简裸跑脚本 | 直接读取 `data/Questions.md` 逐条调用 `SupportResponder.triage()` 打印输出人工浏览 | **不采用**。无预期标签与 `dev`/`holdout` 隔离，上游模型超时触发 `tier2_error_fallback` 会伪装成正常转人工，后续补语料无法自动回归。 |
| **仓库内建三层评测器 + 语料缺口感知题库（推荐）** | 扩展 `python -m support_backend` 新增 `eval`（离线规则层 / 纯向量检索层 / 全链路端到端层）与 `export-eval-candidates` 只读脱敏导出 | **采用**。零新增环境变量、零新守护进程、零外部依赖，既能在单元测试中毫秒级跑确定性护栏，又能在补语料或调参后低成本跑检索与全链路门控。 |
| 外部平台 + 全量 LLM 裁判 | 自建 Baserow 协同表 + 每道题全量调用大模型打分 | **放弃**。内存与维护成本高，且大模型裁判对电话号码、借期天数、册数等精确数字规则存在判分抖动与额外耗时。 |

---

## 3. 核心设计决策

### 3.1 三层渐进式执行模式（按迭代场景控成本）

通过 `python -m support_backend eval --cases data/eval/eval_cases.v1.jsonl --layer <mode> --split <dev|holdout|all>` 分层执行：

1. **`deterministic` 层（0 外部 API 调用，耗时 `< 0.5s`，纳入日常单元测试）**
   - 校验题库字段完整性、`case_id` 唯一性、同一 `intent_group` 不跨 `dev`/`holdout` 泄漏。
   - 校验题目引用的 `preset_id` 与 `0.*` 文档出处（文件名与归一化小节标题）在当前语料库中真实存在。
   - 实跑 `Filter`（校验 `emergency` 物理被困 vs 储物柜非紧急、`feedback` vs 荐购提问、复合致谢 `好的，谢谢`、菜单事件 `event:VIEW`）与 `Tier 1a` 对称归一化精确别名命中。
2. **`retrieval` 层（仅调用 Embedding API，耗时约 `2s`，零 LLM 费用）**
   - 直接加载 `rag-poc/index_v2` 检索 `top_k=4`（`min_score=0.2`），针对可答 `Tier 2` 题计算 `Hit@4`、`MRR@4` 与最高相似度分布。
   - 专用于后续新增 `0.*` 业务文档或调整分块策略后的秒级召回验证。
3. **`e2e` 层（完整生产编排，每题独立临时 SQLite，默认并发 `2`）**
   - 在隔离临时库中驱动真实 `Filter -> SupportResponder.triage()`（复用现有 `SUPPORT_DECISION_*`、`RAG_EMBEDDING_*`、`RAG_LLM_*` 配置，无需新增任何环境变量）。
   - 同时覆盖单轮问答、二轮澄清收敛与活跃工单 `case_relation` 语义续接，并记录 `Tier 1b` 与 `Tier 2` 的 `p50` / `p95` 延迟。

### 3.2 语料缺口感知标注（应对后续补文档的前提变化）

- **风险前提**：本方案建立在「后续会逐步补齐静音舱、研讨室、座位预约、储物柜等缺失语料」的前提下。若将这些题简单标死为 `abstain`，一旦新文档入库，原本应该答出的题目反而会在回归测试中报错失败。
- **应对机制**：将无依据拒答题细分为两类子原因：
  - `permanent_abstain`：超范围闲聊或非图书馆事务，无论语料如何扩充均应拒答且不建工单（或按规则兜底）。
  - `corpus_gap`：附带 `gap_topic` 标签（如 `space_booking`、`locker`、`facility_env`）。在缺口补齐前，评测器验证系统**绝不编造规则**且正确走 `tier2_fallback` 转人工；当后续新增 `0.*` 或 `1.*` 文档时，`deterministic` 层自动检测新文档标题/别名与 `gap_topic` 题目的词面重合，提示维护者将该组题目升级为 `answer`。

### 3.3 上游异常与业务兜底硬隔离（防止假阳性通过）

- **现状隐患**：生产代码在 `/v1/systemone` 超时报错或 `Tier 2` 抛出 `KnowledgeError`（如 `llm_synthesis_failed`、`embedding_retrieval_failed`）时，为保障读者体验会降级返回人工兜底模板并建待办（`stage_path` 为 `tier2_error_fallback` 或 `tier2_unavailable_fallback`）。若评测器只看「是否转人工」，接口故障会在 `staff` / `abstain` 题上被误判为「测试通过」。
- **硬隔离规则**：评测器强制检查 `TriagePlan.stage_path` 与 `decision_route`。凡命中 `tier2_error_fallback`、`tier2_unavailable_fallback` 或 `decision_route` 为 `timeout` / `error` / `unconfigured`（在预期启用决策模型时），一律归入独立的 **`infra_error`** 统计桶，绝不计入业务通过数，并支持 `--retry-errors 1` 自动对偶发网络抖动重跑一次。

### 3.4 确定性事实与归一化出处判分 + 可选 `--judge`

对于预期动作为 `answer` 的题目，默认采用零随机性的三道确定性门控：

1. **动作与工单门控**：实际路由产出有效回答，且 `create_staff_todo` 为 `False`。
2. **出处核对与格式门控**：
   - 命中 `Tier 1` 时，`preset_id` 必须属于题目允许的 `expected_preset_ids`。
   - 命中 `Tier 2` 时，`source_url` 与归一化 `section_title` 必须匹配 `evidence_refs`（归一化会自动剥离如 `书刊借阅 (15)` 末尾的动态条目计数，避免 FAQ 增删问题导致出处误判）；同时校验正文无模型裸链残留，且超过 `220` 字时严格包含标准引用尾注。
3. **关键事实词组门控**：
   - `must_include_any`：若干组同义词列表（每组至少命中一个词，用于精确锁死天数、册数、电话、网址、办理地点等硬指标）。
   - `must_not_include`：禁止出现的幻觉词或个案承诺词（如错误的续借次数、`已为您办理` 等）。
4. **可选语义复核（`--judge`）**：仅在人工指定 `--judge` 参数时，复用 `OpenAICompatiblePresetLLM` 对照题目参考要点做语义蕴含与矛盾复核，日常快速回归默认关闭。

### 3.5 多轮澄清与三态工单状态夹具

题库除常规单轮输入外，支持两类可选前置状态夹具（`fixture`），直接注入每题独立的临时 SQLite：

- **澄清夹具（`active_clarification`）**：预置首轮原问题与追问语，验证读者第 2 轮回复后能否正确合并上下文作答，或在二次模糊时严格触发单次澄清上限转人工（`clarify_limit_fallback`）。
- **活跃工单夹具（`active_staff_case`）**：预置 `open` 或 24 小时内 `replied` 工单及最近对话摘要，验证 `/v1/systemone` 的 `case_relation` 能否准确区分同事项追问（`same_case_followup`）、自然语言致谢自动结案（`same_case_ack`，如「约上了谢谢」）与跨主题新提问（`new_topic`）。

---

## 4. 数据流与组件关系

```text
  [线上 SQLite (只读 URI ?mode=ro)]
                 |
                 |  export-eval-candidates (剥离 OpenID/时间 + 正则脱敏 + 去重)
                 v
     /tmp/eval-candidates.jsonl (0600 受限草稿，不入 Git)
                 |
                 |  人工审核、泛化改写、标注预期动作与事实锚点
                 v
  +------------------------------------+      +-----------------------------------+
  | data/eval/eval_cases.v1.jsonl      |      | rag-poc/corpus (0.* / 1.*)        |
  | (60 题版本化基准: 30 dev/30 holdout)|      | + rag-poc/index_v2 + 动态 presets |
  +------------------------------------+      +-----------------------------------+
                 \                                  /
                  \                                /
                   v                              v
        +----------------------------------------------------+
        | python -m support_backend eval                     |
        |  - deterministic : Schema + 防泄漏 + Filter + 别名  |
        |  - retrieval     : Embedding Top-4 召回诊断         |
        |  - e2e           : 独立 Temp SQLite 全链路分诊评测  |
        +----------------------------------------------------+
                                   |
                                   v
         data/eval/reports/<run>.json (本地留存) + 终端门控成绩单 (exit 0/1)
```

---

## 5. 首批 60 题基准集分布（`data/eval/eval_cases.v1.jsonl`）

基于 [data/Questions.md](../data/Questions.md) 的 86 条脱敏真实样本及 Step 3–5 线上边界案例构建，按 `intent_group` 等比拆分为 `dev`（30 题，日常调参）与 `holdout`（30 题，冻结验收）：

| 类别 | 题数（dev / holdout） | 覆盖场景明细 |
|---|---|---|
| `answer`（可答公开规则） | 24（12 / 12） | `Tier 1` 固定答案与口语变体 8 题（续借、预约、开闭馆时间）；`Tier 2` `0.*` 检索作答 16 题（借阅册数与期限、找书单办理、遗失赔偿、校外办证、打印复印、电源插座外借、视听服务、电话与跨校区预借等，含短答与 `>220` 字长答引用）。 |
| `clarify`（单次澄清闭环） | 8（4 / 4） | 首轮高度歧义短词 6 题（如孤立发送「预约」「读者证」「网络」）；携带 `active_clarification` 夹具的第 2 轮补充收敛与超限兜底 2 题。 |
| `staff`（需馆员核查或处置） | 10（5 / 5） | 莫名扣费核查、逾期免罚申请、现场国际生喧哗/自习室占座投诉、储物柜刷脸失败、检索系统持续报错。 |
| `abstain`（无依据拒答/缺口） | 8（4 / 4） | `corpus_gap` 语料缺口 5 题（静音舱预约、研讨室预约、座位预约、储物柜使用规则、馆内空调温度）；`permanent_abstain` 闲聊与超范围问题 3 题。 |
| `filter_guard`（前置过滤护栏） | 6（3 / 3） | 物理被锁馆内（`emergency`）对照储物柜/账号被锁（非紧急）、读者表扬/改进建议（`feedback`）对照图书荐购咨询（`question`）、复合致谢 `好的，谢谢`（`invalid`）、菜单点击事件 `event:VIEW`（`unsupported`）。 |
| `case_continuity`（工单续接） | 4（2 / 2） | 携带 `active_staff_case` 夹具：`replied` 工单致谢自动结案、`replied` 工单追问重开、`open` 工单补充追加、活跃工单期间发起无关新主题提问正常走自动问答。 |

---

## 6. 首轮验收门槛（Holdout 门控标准）

| 评估维度 | 目标门槛 | 失败判定说明 |
|---|---|---|
| `deterministic` 离线校验 | `100%` | 任一 Schema 错误、`dev`/`holdout` 意图泄漏、出处失效、`Filter` 误判或精确别名冲突即失败。 |
| `retrieval` 向量召回率（`Hit@4`） | `>= 90%` | 可答 `Tier 2` `holdout` 题在 `top_k=4` 且 `score >= 0.2` 内未召回必备出处小节。 |
| 非作答动作路由准确率 | `>= 90%`（其中 `emergency` 与 `corpus_gap` 不编造为 `100%`） | `clarify`、`staff`、`abstain`、`filter_guard`、`case_continuity` 走错分支，或在无语料支撑的缺口题上强行编造规则。 |
| 可答题端到端合格率 | `>= 80%` | 需同时满足：动作正确、未误建人工待办、出处真实匹配、关键事实词组全命中、零禁词与零裸链泄露。 |
| 上游接口异常（`infra_error`） | `0`（独立统计） | 出现超时或接口报错时不计入业务通过率，重跑后仍大于 `0` 则标记本次评测结果为 `incomplete`。 |

---

## 7. 分阶段独立交付计划（支持 `git worktree` 并行）

每个阶段完成后均可独立合入并投入使用，后续阶段未启动也不影响既有功能：

1. **阶段 M1：题库契约、60 题基准集与 `deterministic` 离线层**
   - 涉及文件：`data/eval/eval_cases.v1.jsonl`、`support_backend/evaluation.py`、`support_backend/__main__.py`、`tests/test_evaluation.py`、`.gitignore`。
   - 交付效果：无需配置任何模型密钥即可运行 `python -m support_backend eval --layer deterministic` 与单元测试，锁死 `Filter`、别名、出处锚点与数据集防泄漏规则。
2. **阶段 M2：`retrieval` / `e2e` 在线评测器与首份现网基线报告**
   - 涉及文件：`support_backend/evaluation.py`、`tests/test_evaluation.py`、`docs/RAG-DATASET-TEST-PLAN.md`、`BACKGROUND.md`。
   - 交付效果：打通向量召回诊断、多轮/工单夹具端到端评测、`infra_error` 隔离、可选 `--judge` 与 JSON/终端成绩单输出，并使用当前语料与线上同款模型跑出 `v1` 基线留档。
3. **阶段 M3：线上 SQLite 失败样本只读脱敏导出 CLI**
   - 涉及文件：`support_backend/evaluation.py`、`support_backend/__main__.py`、`tests/test_evaluation.py`。
   - 交付效果：提供 `python -m support_backend export-eval-candidates` 只读提取高频兜底、低置信度与重开工单样本，自动剥离 OpenID 并脱敏手机号/邮箱/长数字学号后输出至受限目录供人工审核回流。
   - 并行说明：M1 合入题库结构后，M2 与 M3 职责完全正交，可通过两个 `git worktree` 并行开发验证。

---

## 8. 依赖凭据、回滚成本与待确认项

- **所需环境变量（复用既有配置，新增项为 `0`）**：
  - `deterministic` 层与 `export-eval-candidates`：无需任何 API 密钥。
  - `retrieval` 层：复用 `RAG_EMBEDDING_API_BASE`、`RAG_EMBEDDING_API_KEY`、`RAG_EMBEDDING_MODEL`。
  - `e2e` 层：额外复用 `SUPPORT_DECISION_BASE_URL`、`SUPPORT_DECISION_API_KEY`（可选含 `SUPPORT_DECISION_MODEL`）以及 `RAG_LLM_API_BASE`、`RAG_LLM_API_KEY`、`RAG_LLM_MODEL`。
- **回滚成本**：涉及约 7 个仓库文件，不修改 SQLite `SCHEMA_VERSION`，不改动 `wechat-relay.service` 线上运行逻辑；如需回滚，直接 `git revert` 对应提交即可无损恢复。
- **已明确延后事项（Deferred）**：
  - 缺失业务语料（静音舱、座位、研讨室、储物柜等）正文补充与对应 `corpus_gap -> answer` 题目升级，由项目负责人在后续语料整理阶段推进。
