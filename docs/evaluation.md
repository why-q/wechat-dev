# 全链路分层评测与样本回流

仓库内置零外部服务依赖的三层评测引擎（`eval_schema.py` / `eval_runner.py` / `eval_export.py` / `eval_workspace.py`）、静态版本化基准集与按当前语料证据激活的动态补充集，以及管理员评测工作台 `/dashboard/eval`，作为补充语料、调整模型或放开灰度前的量化门控。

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

## 2. 判分门控与动态数据集编译

- **上游异常硬隔离（`infra_error`）**：凡命中 `tier2_error_fallback`、`tier2_unavailable_fallback` 或决策超时/报错，强制归入独立 `infra_error` 桶并透出精准上游错误码，绝不伪装成正常 `staff`/`abstain` 通过。
- **确定性三道门控**：动作与工单标记正确 → 出处匹配（`evidence_refs` 在检索层为 OR 命中；自动剥离小节标题末尾动态计数，校验无裸链与 `>220` 字长答引用格式）→ `must_include_any` 事实词组全命中且零 `must_not_include` 禁词（跨文档题须逐组声明）。可选 `--judge` 调用 `eval_judge` 槽位复核语义。
- **默认编译与语料缺口感知（`corpus_gap`）**：CLI 与 `/dashboard/eval` 共用编译器，默认合并静态集 [eval_cases.v1.jsonl](../data/eval/eval_cases.v1.jsonl) 与动态补充集 [eval_cases.dynamic.v1.jsonl](../data/eval/eval_cases.dynamic.v1.jsonl)（动态文件缺失时仅跑静态集；传 `--cases FILE` 默认不叠加动态集，可另配 `--dynamic-cases FILE` / `--no-dynamic-cases` / `SUPPORT_EVAL_DYNAMIC_CASES_PATH`）。运行时语料/索引默认读取 `SUPPORT_DYNAMIC_CORPUS_DIR` 与 `SUPPORT_RUNTIME_INDEX_DIR`，可用 `--dynamic-corpus` / `--index-dir` 覆写。
- **动态生效规则**：编译器校验当前有效 `0.*` 文档、小节与来源 URL，并要求 `must_include_any` 事实组能在对应出处中找到；仅当动态答案案例的 `intent_group`、`split`、`question` 与静态 `corpus_gap` 案例完全一致且证据有效时才替换对应缺口题（关键词仅出现在标题时只触发缺口复核提示）。删除或覆盖动态文档后，失效动态题自动退场，原静态缺口题恢复。

## 3. 基准覆盖与分布

- 静态基准共 `68` 题（`34 dev` / `34 holdout`），动态补充集共 `43` 题（`21 dev` / `22 holdout`）；当前两道适用答案替换对应缺口题后，默认编译集为 `109` 题（`54 dev` / `55 holdout`）。
- 动态补充集覆盖全部 `20` 篇运行时公开 `0.*` 文档（每篇至少两道主案例），其中 `dyn_001` 替换静音舱缺口（`eval_043`）、`dyn_003` 替换 2026–27 学年 24 小时阅览区缺口（`eval_048`）。
- 全库持续覆盖 Tier 1/2 答案变体、歧义澄清、馆员跟进、永久/待补语料拒答、`Filter` 护栏与工单续接；`intent_group` 严格隔离 `dev` 与 `holdout`。

## 4. 线上异常样本只读回流与网页端

- **回流范围与脱敏**：扫描支持 `?mode=ro` 只读打开线上 SQLite，自动纳入管理员分诊审计标注的 `triage_feedback`（`expected_route <> 'ok'`）并排除已忽略（`ignored`）记录；全程剥离 OpenID 并脱敏手机号/邮箱/学号，输出 `0600` 草稿文件供人工审核后合入题库：
  ```bash
  rag-poc/.venv/bin/python -m support_backend export-eval-candidates \
    --db /var/lib/private/wechat-relay/library-support.db \
    --out /tmp/eval-candidates.jsonl
  ```
- **网页工作台（`/dashboard/eval`，仅管理员）**：提供「评测报告 / 基准题库（静态 + 当前适用动态集 + 运行期覆盖）/ 单题试跑（零生产写入沙盒）/ 异常样本（只读脱敏回流）」四个页签，与 CLI 共享同一编译器和运行时索引。
