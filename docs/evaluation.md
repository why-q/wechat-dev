# 全链路分层评测与样本回流

仓库内置零外部服务依赖的三层评测引擎（`eval_schema.py` / `eval_runner.py` / `eval_export.py` / `eval_workspace.py`）、60 题版本化基准集（[data/eval/eval_cases.v1.jsonl](../data/eval/eval_cases.v1.jsonl)）及管理员评测工作台 `/dashboard/eval`，作为补充语料、调整模型或放开灰度前的量化门控。

> [!IMPORTANT]
> 评测运行绝对不写入生产 SQLite，不调用微信 `custom/send`；所有端到端用例在独立临时 SQLite 中隔离执行。

## 1. 三层评测模式

通过 CLI 或 `/dashboard/eval` 网页端触发：

```bash
# 1. 确定性离线层（0 API 调用，<0.5s，纳入日常单测）
rag-poc/.venv/bin/python -m support_backend eval --layer deterministic --split all

# 2. 纯向量检索层（仅调 Embedding API，验证 0.* 召回）
rag-poc/.venv/bin/python -m support_backend eval --layer retrieval --split dev

# 3. 全链路端到端层（Filter -> Tier 1 -> Tier 2，支持 --judge / --concurrency / --delay / --retry-errors）
rag-poc/.venv/bin/python -m support_backend eval --layer e2e --split dev --concurrency 1 --retry-errors 1
```

| 层级 | 覆盖内容 | 核心指标 |
|---|---|---|
| `deterministic` | Schema 完整性、`dev`/`holdout` 意图防泄漏、出处文件/小节存在性、`Filter` 护栏、Tier 1a 精确别名、`corpus_gap` 升级提示 | 必须 `100%` 通过 |
| `retrieval` | `0.*` 向量索引 `top_k=4`（`min_score=0.2`）召回诊断 | `Hit@4 >= 90%`、`MRR@4` |
| `e2e` | 完整分诊编排，支持 `active_clarification`（二轮澄清）与 `active_staff_case`（工单续接/致谢/新话题）前置夹具 | 可答合格率 `>= 80%`、非作答动作 `>= 90%`、`emergency` 与缺口不编造 `100%` |

## 2. 判分与防假通过设计

- **上游异常硬隔离（`infra_error`）**：凡命中 `tier2_error_fallback`、`tier2_unavailable_fallback` 或决策超时/报错，强制归入独立 `infra_error` 桶并透出精准上游错误码，绝不伪装成正常 `staff`/`abstain` 通过。
- **确定性三道门控**：动作与工单标记正确 → 出处匹配（自动剥离小节标题末尾动态计数，校验无裸链与 `>220` 字长答引用格式）→ `must_include_any` 事实词组全命中且零 `must_not_include` 禁词。可选 `--judge` 调用 `eval_judge` 槽位复核语义。
- **语料缺口感知（`corpus_gap`）**：将无依据拒答细分为 `permanent_abstain`（永久超范围）与 `corpus_gap`（待补语料如静音舱/座位预约/储物柜）。缺口未补前校验系统不编造规则；后续补齐对应 `0.*`/`1.*` 文档时，`deterministic` 层自动提示将该组用例升级为 `answer`。

## 3. 首批 60 题基准集分布

按 `intent_group` 等比拆分为 `30 dev`（日常调参）与 `30 holdout`（冻结验收）：

- `answer`（24 题）：Tier 1 固定答案口语变体 + Tier 2 `0.*` 长短答与跨节规则
- `clarify`（8 题）：高歧义短词 + 二轮澄清夹具收敛/超限兜底
- `staff`（10 题）：个案核查、逾期免罚、现场投诉、系统持续报错
- `abstain`（8 题）：`corpus_gap` 5 题 + `permanent_abstain` 3 题
- `filter_guard`（6 题）：真紧急 vs 储物柜/账号非紧急、反馈 vs 荐购、致谢、菜单事件
- `case_continuity`（4 题）：`replied` 致谢结案、追问重开、`open` 追加、活跃期跨主题新提问

## 4. 线上异常样本只读回流与网页端

- **命令行导出**：使用 `?mode=ro` 只读打开线上 SQLite，自动剥离 OpenID 并脱敏手机号/邮箱/学号，输出 `0600` 草稿文件供人工改写后合入题库：
  ```bash
  rag-poc/.venv/bin/python -m support_backend export-eval-candidates \
    --db /var/lib/private/wechat-relay/library-support.db \
    --out /tmp/eval-candidates.jsonl
  ```
- **网页工作台（`/dashboard/eval`，仅管理员）**：提供「评测报告 / 基准题库（静态基准 + 运行期覆盖）/ 单题试跑（零生产写入沙盒）/ 异常样本（只读脱敏回流）」四个页签，自动读取当前运行时索引与动态语料。
