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

## 2. 判分与防假通过设计

- **上游异常硬隔离（`infra_error`）**：凡命中 `tier2_error_fallback`、`tier2_unavailable_fallback` 或决策超时/报错，强制归入独立 `infra_error` 桶并透出精准上游错误码，绝不伪装成正常 `staff`/`abstain` 通过。
- **确定性三道门控**：动作与工单标记正确 → 出处匹配（自动剥离小节标题末尾动态计数，校验无裸链与 `>220` 字长答引用格式）→ `must_include_any` 事实词组全命中且零 `must_not_include` 禁词。可选 `--judge` 调用 `eval_judge` 槽位复核语义。
- **语料缺口感知（`corpus_gap`）**：将无依据拒答细分为 `permanent_abstain` 与 `corpus_gap`。关键词出现在文档标题时只提示人工复核；只有当前出处有效且同 `intent_group`、`split`、`question` 的动态答案案例能替换对应缺口题。

### 默认数据集编译与动态文档适用性

- CLI 默认将 `data/eval/eval_cases.v1.jsonl` 与 [动态补充集](../data/eval/eval_cases.dynamic.v1.jsonl) 编译为同一评测集；网页工作台复用同一编译器。动态文件缺失时仅运行静态集。
- 编译器按有效 `0.*` 来源解析文档、小节及来源 URL；动态案例仅保留当前可用的出处。任一 `must_include_any` 事实组必须仍能在其有效出处中找到，避免同名/同小节内容漂移后继续执行过期答案。
- `evidence_refs` 对检索判分仍是 OR：命中任一有效出处即可；E2E 回答则必须命中每个 `must_include_any` 事实组。需要跨文档组合事实的题目须逐组声明事实。
- 只有动态答案案例的 `intent_group`、`split`、`question` 与静态 `corpus_gap` 案例完全相同，且出处与事实均适用时，才替换该缺口题。关键词出现在文档标题仍只产生缺口警告，不会自动升级答案题。
- 删除或覆盖动态文档后，失效案例不会进入默认评测集；若无仍适用的同键答案案例，原静态缺口题恢复。未来文档可通过工作台现有人工审核覆盖层新增带出处与事实组的案例。
- `--cases FILE` 显式指定独立数据集，不叠加默认动态集；如需组合，另传 `--dynamic-cases FILE`。`--no-dynamic-cases` 可禁用默认补充集。`SUPPORT_EVAL_DYNAMIC_CASES_PATH` 可指定补充文件；运行时语料/索引默认读取 `SUPPORT_DYNAMIC_CORPUS_DIR` 与已构建的 `SUPPORT_RUNTIME_INDEX_DIR`，也可用 `--dynamic-corpus` / `--index-dir` 显式指定。
- 补充题库只从 `data/eval/` 读取，不复制进向量索引或生产运行日志；E2E 仍在隔离临时 SQLite 中运行。


## 3. 基准覆盖与分布

- 静态基准共 `68` 题（`34 dev` / `34 holdout`），动态补充集共 `43` 题（`21 dev` / `22 holdout`）。当前两道适用答案替换原缺口题后，默认评测集共 `109` 题（`54 dev` / `55 holdout`）。
- 动态补充集覆盖全部 `20` 篇运行时公开 `0.*` 文档，每篇至少两道主要案例；来源与 split 均衡，避免单一文档主导整体分数。
- `dyn_001` 仅在匹配 `eval_043` 的来源和事实组有效时替换静音舱缺口；`dyn_003` 同理替换 `eval_048`，其两个问法均明确指向历史 `2026—27` 学年考试通知。
- 静态与动态基准持续覆盖 Tier 1/2 答案变体、歧义澄清、馆员跟进、永久/待补语料拒答、Filter 护栏及工单续接；`intent_group` 不跨 `dev` 与 `holdout`。

## 4. 线上异常样本只读回流与网页端

- **命令行导出**：使用 `?mode=ro` 只读打开线上 SQLite，自动剥离 OpenID 并脱敏手机号/邮箱/学号，输出 `0600` 草稿文件供人工改写后合入题库：
  ```bash
  rag-poc/.venv/bin/python -m support_backend export-eval-candidates \
    --db /var/lib/private/wechat-relay/library-support.db \
    --out /tmp/eval-candidates.jsonl
  ```
- **网页工作台（`/dashboard/eval`，仅管理员）**：提供「评测报告 / 基准题库（静态基准 + 当前适用的动态补充集 + 运行期覆盖）/ 单题试跑（零生产写入沙盒）/ 异常样本（只读脱敏回流）」四个页签，复用与 CLI 相同的基准编译规则，并读取当前运行时索引与动态语料。
