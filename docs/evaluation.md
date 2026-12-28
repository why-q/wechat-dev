# 全链路分层评测与样本回流

评测分为确定性校验、向量检索和端到端分诊三层，供管理员在补充语料、调整模型或扩大灰度时回归。三层共用评测题库，可通过 CLI 或 `/dashboard/eval` 运行。

> [!IMPORTANT]
> 端到端评测和单题试跑使用独立的临时 SQLite 保存测试业务数据，不改写真实读者的业务记录，也不调用微信 `custom/send`。检索评测调用 Embedding API；端到端评测可调用分诊和问答模型，启用 `--judge` 时还可调用 `eval_judge`。

## 1. 三层评测模式

命令行和 `/dashboard/eval` 使用相同上限。端到端评测最多并发 4 题，检索和端到端评测每题最多重试 2 次。

```bash
# 1. 确定性离线层（不调用外部 API）
rag-poc/.venv/bin/python -m support_backend eval --layer deterministic --split all

# 2. 纯向量检索层（仅调 Embedding API，验证 0.* 召回）
rag-poc/.venv/bin/python -m support_backend eval --layer retrieval --split dev \
  --models-config /var/lib/private/wechat-relay/models.json

# 3. 全链路端到端层（Filter -> Tier 1 -> Tier 2，支持 --judge / --concurrency / --delay / --retry-errors）
rag-poc/.venv/bin/python -m support_backend eval --layer e2e --split dev --concurrency 1 --retry-errors 1 \
  --models-config /var/lib/private/wechat-relay/models.json
```

检索和端到端评测优先读取 `--models-config` 指定的文件。省略该参数时，读取环境变量 `SUPPORT_MODELS_CONFIG_PATH` 指定的文件，也可用 `--env-file` 提供该变量。指定的文件缺失或无效时，命令报错并退出。两处都未指定时，仍可用旧版模型环境变量。确定性评测不读取 `--env-file` 或模型配置；如需使用运行时资产，请传入路径参数或设置进程环境中的资产路径变量。

未传 `--index-dir` 时，检索和端到端评测优先使用配置中已有 `docstore.json` 的运行时索引，再使用 `SUPPORT_INDEX_DIR`（默认 `rag-poc/index_v2`）。

| 层级 | 覆盖内容 | 核心指标 |
|---|---|---|
| `deterministic` | Schema 完整性、`dev`/`holdout` 意图防泄漏、出处文件/小节存在性、`Filter` 护栏、Tier 1a 精确别名、`corpus_gap` 升级提示 | 必须 `100%` 通过 |
| `retrieval` | `0.*` 向量索引 `top_k=4`（`min_score=0.2`）召回诊断 | `Hit@4 >= 90%`、`MRR@4` |
| `e2e` | 完整分诊编排，支持 `active_clarification`（二轮澄清）与 `active_staff_case`（工单续接/致谢/新话题）前置夹具 | 可答合格率 `>= 80%`、非作答动作 `>= 90%`、`emergency` 与缺口不编造 `100%` |

## 2. 判分门控与统一评测题库

- **上游异常硬隔离（`infra_error`）**：凡命中 `tier2_error_fallback`、`tier2_unavailable_fallback` 或决策超时/报错，强制归入独立 `infra_error` 桶并透出精准上游错误码，绝不伪装成正常 `staff`/`abstain` 通过。
- **端到端判分**：先核对动作与工单标记。可答题还要核对 `expected_preset_ids` 或 `evidence_refs`，并检查每组 `must_include_any` 至少命中一项、没有命中未经否定的 `must_not_include` 短语。Tier 2 回复正文不得含裸链，走长答分支时必须附标准引用尾注。检索层命中任一预期出处即算命中；`--judge` 可额外调用 `eval_judge` 复核语义。
- **统一题库（`eval/cases.jsonl`）**：仓库 [data/seed-assets/eval/cases.jsonl](../data/seed-assets/eval/cases.jsonl) 含 68 道种子题，不代表运行时题量。首次启动或 `migrate-assets` 将种子迁入 `SUPPORT_EVAL_DIR` 下的 `cases.jsonl`（默认 `/var/lib/private/wechat-relay/eval/cases.jsonl`），并在 `.seed-state.json` 登记。创建该文件时合并历史 `custom_cases.jsonl`，也可通过 `migrate-assets --legacy-dynamic-cases` 合入旧动态题；不会向已存在的 `cases.jsonl` 追加旧题。
- **CLI 题库选择**：网页、CLI 和高危过滤规则回归可共用运行时题库。CLI 优先使用 `--cases`，其次使用 `--eval-dir`、存在的 `SUPPORT_EVAL_CASES_PATH`、`SUPPORT_EVAL_DIR`。没有配置题库时使用仓库种子；目录未初始化且尚无题库时也使用种子。已初始化的目录缺少 `cases.jsonl` 时，CLI 报错而不回退。
- **题库维护与语料缺口提醒（`corpus_gap`）**：网页「基准题库」页签支持对全量题目直接**新增、编辑（保留未展出的元数据字段）、删除（真删除不复活）与导出（`GET /dashboard/eval/cases/export`）**；删改 `0.*` 语料后若题库出处失效会直接校验报错，当新语料覆盖原 `corpus_gap` 关键词时给出「升级为可答题」快捷提醒；`intent_group` 严格隔离 `dev` 与 `holdout`。

后台评测中途停服后，重新打开评测工作台可查看最后保存的进度。任务会显示中断，不会自动重发模型请求。重新运行前请核对已生成的报告和模型用量。

## 3. 线上异常样本只读回流与网页端

候选样本仍按读者私信保管。自动遮蔽无法识别所有姓名、宿舍门牌、住址或求助细节。合入题库或对外分享前，请逐条核对问题、上下文和建议动作，删除身份线索，必要时改用虚构示例。未经复核的导出文件不得放进公开仓库。

- **回流范围与脱敏**：以只读模式打开来源 SQLite，从异常或低置信度分诊、非 `ok` 审计标注、工单和预设草稿提取样本。跳过已忽略的来源；分诊样本可用同批尚未忽略的消息重建。导出不带 OpenID 字段，并遮蔽可识别的手机号、邮箱和学号。草稿文件权限为 `0600`，人工复核后才能合入题库：
  ```bash
  rag-poc/.venv/bin/python -m support_backend export-eval-candidates \
    --db /var/lib/private/wechat-relay/library-support.db \
    --out /tmp/eval-candidates.jsonl
  ```
- **网页工作台（`/dashboard/eval`，仅管理员）**：提供「评测报告 / 基准题库 / 单题试跑 / 异常样本」四个页签，与 CLI 共用校验器，可使用同一份运行时索引和题库。
- **列表操作**：历史报告可从行尾图标直接切换查看；题库行尾提供编辑、沙盒试跑和删除，删除需要确认。候选样本的「转为评测题」按钮只会把已脱敏文本和建议动作带入题目编辑表单；管理员核对并提交后才写入运行期题库，扫描源 SQLite 保持只读。题目详情分别显示预期与实际动作。
