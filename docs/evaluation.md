# 全链路分层评测与样本回流

仓库内置零外部服务依赖的三层评测引擎（`eval_schema.py` / `eval_runner.py` / `eval_export.py` / `eval_workspace.py`）、统一可写评测题库与管理员评测工作台 `/dashboard/eval`，作为补充语料、调整模型或放开灰度前的量化门控。

> [!IMPORTANT]
> 评测运行绝对不写入生产 SQLite，不调用微信 `custom/send`；所有端到端用例在独立临时 SQLite 中隔离执行。

## 1. 三层评测模式

命令行和 `/dashboard/eval` 使用相同上限。端到端评测最多并发 4 题，检索和端到端评测每题最多重试 2 次。

```bash
# 1. 确定性离线层（0 API 调用，<0.5s，纳入日常单测）
rag-poc/.venv/bin/python -m support_backend eval --layer deterministic --split all

# 2. 纯向量检索层（仅调 Embedding API，验证 0.* 召回）
rag-poc/.venv/bin/python -m support_backend eval --layer retrieval --split dev \
  --models-config /var/lib/private/wechat-relay/models.json

# 3. 全链路端到端层（Filter -> Tier 1 -> Tier 2，支持 --judge / --concurrency / --delay / --retry-errors）
rag-poc/.venv/bin/python -m support_backend eval --layer e2e --split dev --concurrency 1 --retry-errors 1 \
  --models-config /var/lib/private/wechat-relay/models.json
```

检索和端到端评测优先读取 `--models-config` 指定的文件。省略该参数时，读取环境变量 `SUPPORT_MODELS_CONFIG_PATH` 指定的文件，也可用 `--env-file` 提供该变量。指定的文件缺失或无效时，命令报错并退出。两处都未指定时，仍可用旧版模型环境变量。确定性评测无需模型配置。

| 层级 | 覆盖内容 | 核心指标 |
|---|---|---|
| `deterministic` | Schema 完整性、`dev`/`holdout` 意图防泄漏、出处文件/小节存在性、`Filter` 护栏、Tier 1a 精确别名、`corpus_gap` 升级提示 | 必须 `100%` 通过 |
| `retrieval` | `0.*` 向量索引 `top_k=4`（`min_score=0.2`）召回诊断 | `Hit@4 >= 90%`、`MRR@4` |
| `e2e` | 完整分诊编排，支持 `active_clarification`（二轮澄清）与 `active_staff_case`（工单续接/致谢/新话题）前置夹具 | 可答合格率 `>= 80%`、非作答动作 `>= 90%`、`emergency` 与缺口不编造 `100%` |

## 2. 判分门控与统一评测题库

- **上游异常硬隔离（`infra_error`）**：凡命中 `tier2_error_fallback`、`tier2_unavailable_fallback` 或决策超时/报错，强制归入独立 `infra_error` 桶并透出精准上游错误码，绝不伪装成正常 `staff`/`abstain` 通过。
- **确定性三道门控**：动作与工单标记正确 → 出处匹配（`evidence_refs` 在检索层为 OR 命中；自动剥离小节标题末尾动态计数，校验无裸链与 `>220` 字长答引用格式）→ `must_include_any` 事实词组全命中且零 `must_not_include` 禁词（跨文档题须逐组声明）。可选 `--judge` 调用 `eval_judge` 槽位复核语义。
- **统一单一真源（`eval/cases.jsonl`）**：取消旧三层拆分与隐式动态顶替。仓库 [data/seed-assets/eval/cases.jsonl](../data/seed-assets/eval/cases.jsonl) 仅作只读初始种子（68 道基线题；运行期总题数会随迁移和人工增删变化）；首次启动或 `migrate-assets` 幂等迁入 `SUPPORT_EVAL_DIR/cases.jsonl`（`/var/lib/private/wechat-relay/eval/cases.jsonl`）并在 `.seed-state.json` 登记，同时自动合并历史 `custom_cases.jsonl`（另支持 `--legacy-dynamic-cases` 一次性合入）。此后网页端 `/dashboard/eval`、CLI `eval`（可用 `--eval-dir` / `--cases` 覆写）与高危过滤规则回归门控共用同一份运行时 `cases.jsonl`。
- **题库维护与语料缺口提醒（`corpus_gap`）**：网页「基准题库」页签支持对全量题目直接**新增、编辑（保留未展出的元数据字段）、删除（真删除不复活）与导出（`GET /dashboard/eval/cases/export`）**；删改 `0.*` 语料后若题库出处失效会直接校验报错，当新语料覆盖原 `corpus_gap` 关键词时给出「升级为可答题」快捷提醒；`intent_group` 严格隔离 `dev` 与 `holdout`。

后台评测中途停服后，重新打开评测工作台可查看最后保存的进度。任务会显示中断，不会自动重发模型请求。重新运行前请核对已生成的报告和模型用量。

## 3. 线上异常样本只读回流与网页端

候选样本仍按读者私信保管。自动遮蔽无法识别所有姓名、宿舍门牌、住址或求助细节。合入题库或对外分享前，请逐条核对问题、上下文和建议动作，删除身份线索，必要时改用虚构示例。未经复核的导出文件不得放进公开仓库。

- **回流范围与脱敏**：扫描支持 `?mode=ro` 只读打开线上 SQLite，自动纳入管理员分诊审计标注的 `triage_feedback`（`expected_route <> 'ok'`）并排除已忽略（`ignored`）记录；全程剥离 OpenID 并脱敏手机号/邮箱/学号，输出 `0600` 草稿文件供人工审核后合入题库：
  ```bash
  rag-poc/.venv/bin/python -m support_backend export-eval-candidates \
    --db /var/lib/private/wechat-relay/library-support.db \
    --out /tmp/eval-candidates.jsonl
  ```
- **网页工作台（`/dashboard/eval`，仅管理员）**：提供「评测报告 / 基准题库（统一运行期题库 CRUD 与 `.jsonl` 导出）/ 单题试跑（零生产写入沙盒）/ 异常样本（只读脱敏回流）」四个页签，与 CLI 共享同一校验器、运行时索引与题库文件。
- **列表操作**：历史报告可从行尾图标直接切换查看；题库行尾提供编辑、沙盒试跑和删除，删除需要确认。候选样本的「转为评测题」按钮只会把已脱敏文本和建议动作带入题目编辑表单；管理员核对并提交后才写入运行期题库，扫描源 SQLite 保持只读。题目详情分别显示预期与实际动作。
