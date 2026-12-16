# 知识、规则与评测资产库、文章清洗与索引热重载

## 1. 统一可写运行时资产与首次幂等 Seed

馆内常识保存在 [BASE.md](../data/seed-assets/prompts/BASE.md)。管理员可在运行目录 `SUPPORT_PROMPTS_DIR` 下维护同名文件，重新加载提示词后生效。只写可以公开的稳定事实，如本部与新校区的称呼、哪些业务两校区通用。模型用它理解读者的表达，不把它当作规章、联系方式或引用来源。

静态仓库中的 [rag-poc/corpus/](../rag-poc/corpus/) 与 [data/seed-assets/](../data/seed-assets/) 在 `wechat-relay.service` 中仅作**只读初始种子**挂载。系统首次启动或执行 `python -m support_backend migrate-assets` 时按类别执行幂等迁移并在 `/var/lib/private/wechat-relay/.seed-state.json` 登记，之后运行时**仅读写可写目录**（已删除的文档、卡片、规则或题库不会在重启后复活）：

| 类别 | 只读初始种子 | 运行时可写目录 | 用途与管理能力 |
|---|---|---|---|
| `0.*.md` / `9.*.md` | `rag-poc/corpus/` | `SUPPORT_DYNAMIC_CORPUS_DIR`（`/var/lib/private/wechat-relay/corpus`） | `0.` 进入 Tier 2 向量索引（`SUPPORT_RUNTIME_INDEX_DIR`），`9.` 作背景资料；支持在线新建/编辑/删除/直传，以及 `0.` 与 `9.` 之间单篇/批量双向转移，`0.` 增删改转均自动触发原子重建索引与热重载 |
| `1.*.md` | `rag-poc/corpus/` | `SUPPORT_DYNAMIC_PRESETS_DIR`（`/var/lib/private/wechat-relay/presets`） | Tier 1 固定答案与 YAML 别名精确匹配（迁移按 `preset_id` 去重，动态优先）；支持在线新建/编辑/删除、规范 `.md` 校验直发及 AI 双审草稿发布 |
| 固定模板 `*.md` | `data/seed-assets/templates/` | `SUPPORT_TEMPLATES_DIR`（`/var/lib/private/wechat-relay/templates`） | 11 个系统必选模板（含 AI 答复提示，正文最多 600 UTF-8 字节；迁移继承 SQLite `builtin_template_overrides` 线上覆写，禁删空、支持恢复默认与损坏回退告警）+ 自定义扩展模板 |
| 过滤规则 `*.md` | `data/seed-assets/filters/` | `SUPPORT_FILTERS_DIR`（`/var/lib/private/wechat-relay/filters`） | 8 组前置过滤与工单续接兜底规则 + 自定义规则；支持 ReDoS 校验、启停切换、实时单句试测与高危规则保存前确定性评测回归门控 |
| LLM 提示词 `*.md` | `data/seed-assets/prompts/` | `SUPPORT_PROMPTS_DIR`（`/var/lib/private/wechat-relay/prompts`） | 8 个系统必需 LLM 提示词（Tier 1b 决策结构与 Chat 包装、Tier 2 RAG 合成、澄清提问、模板生成/自审/终审、评测语义裁判）+ 自定义提示词；强制校验必需占位符与结构键 |
| 策略规则 `*.md` | `data/seed-assets/policies/` | `SUPPORT_POLICIES_DIR`（`/var/lib/private/wechat-relay/policies`） | 4 类系统策略（自学习准入护栏、脱敏与公有联络保留、文章清洗 Chrome/编审词、站点品牌与长文出处格式）+ 自定义策略；ReDoS 校验与站点品牌热生效 |
| 评测题库 `cases.jsonl` | `data/seed-assets/eval/cases.jsonl` | `SUPPORT_EVAL_DIR`（`/var/lib/private/wechat-relay/eval/cases.jsonl`） | 统一 JSONL 评测题库（迁移继承历史 `custom_cases.jsonl` 并支持一次性 `--legacy-dynamic-cases` 合并）；网页 `/dashboard/eval?tab=cases` 支持全量新增/编辑/删除/导出（`.jsonl`），CLI 与高危过滤规则门控共用同一运行期文件 |
| 暂存区 | 无 | `SUPPORT_ARTICLES_DIR`（`/var/lib/private/wechat-relay/articles`） | 待清洗/审核的上传或同步文章 |

自定义模板、提示词和策略可保存、编辑和备份，供馆员参考。自动回复、模型调用和策略处理只读取对应的系统条目。要调整线上行为，请编辑对应的系统条目。

## 2. 管理员「知识与规则」资产库（`/dashboard/admin/rag`）

核心模块：[dashboard_rag.py](../support_backend/dashboard_rag.py)、[rag_pipeline.py](../support_backend/rag_pipeline.py)、[assets_migration.py](../support_backend/assets_migration.py)、[templates.py](../support_backend/templates.py)、[filter_rules.py](../support_backend/filter_rules.py)、[prompts.py](../support_backend/prompts.py)、[policies.py](../support_backend/policies.py)。

- **9 页签全量可视化**：`全部资产`、`0. 向量检索`（含实装分块）、`1. 标准卡片`、`固定模板`、`过滤规则`（含实时消息分流试测）、`LLM 提示词`、`策略规则`、`9. 背景资料` 与 `暂存文档`（含模拟切块预览）。磁盘资产解析异常时，页面顶部与 `/dashboard/admin/monitor` 同步告警。
- **查看与编辑**：列表行末用图标打开原文、预览和管理操作。Markdown 原文弹窗显示全文；从资产列表或预览可进入编辑弹窗，保存后保留当前筛选和权限限制。
- **`1.*.md` 直发与双审并存**：管理员直接上传规范 `1.*.md` 经确定性护栏校验（YAML 结构、`preset_id` 唯一、别名无冲突、正文 ≤ 1800 UTF-8 字节、无隐私/个案措辞）后立即热发布生效；暂存区「AI 生成草稿 → 双审」流程同步保留。
- **批量导入导出与墓碑保护**：支持多 `.md` 与 `.zip` 上传（可选目标层：`暂存区` / `智能识别自动导入` / 指定类别）及 `GET /dashboard/admin/rag/export?scope=...` 导出；暂存清单 `manifest.json` 记录 `rejected`/`promoted` 墓碑防回流。
- 维护前先备份运行目录。`build-index --dynamic-corpus <运行语料目录>` 按线上迁移状态选择语料，已完成迁移的目录即使清空，也不会重新加入已删种子。`clean-obsidian --policies-dir <运行策略目录>` 使用与后台一致的清洗规则。两个命令都支持 `--env-file`。执行批量迁移时请避开在线编辑时段。
- 使用 `python -m support_backend migrate-assets [--dry-run] [--json]` 迁移资产。运行 `python -m support_backend export-assets --to <dir>` 保存全量快照时，请指定新目录或空目录，避免上次导出的旧文件混入新快照。`export-corpus` 和 `export-presets` 仍可同步到已有目录。
- 导入 ZIP 或多篇 Markdown 前，请检查目标名称。同批文件重名，或 `0.`、`9.` 语料与已有文件同名时，整批导入会停止。请先改名。要更新原文，请打开已有文档编辑。清洗上传的同源文章按内容区分版本。

编辑语料、暂存文档、标准卡片、固定模板、过滤规则、提示词或策略规则时，若另一位管理员先保存或删除了这条内容，页面会提示保存冲突并保留当前输入。请打开最新版本，合并修改后再保存。

## 3. Obsidian Web Clipper 本地清洗（主用采集）

微信官方 `freepublish/batchget` 不包含群发通知文章且直爬公开页易触发反爬，日常主用 Obsidian Web Clipper 剪藏 `.md` 后本地清洗（[obsidian_cleaner.py](../support_backend/obsidian_cleaner.py)）：

```bash
rag-poc/.venv/bin/python -m support_backend clean-obsidian examples --out data/cleaned-articles
# 可选：--keep-name（保留原文件名）、--dry-run（仅输出清洗统计 JSON）
```

自动完成：回填 `author` 与 `published`（ISO 日期）、归一化公众号链接为 HTTPS、剔除图片与文末编审名单/`Read more`（规则由 `article_cleaning_rules.md` 托管）、修复邮箱与列表转义瑕疵、规范小节为 `##`/`###` 标题层级。

默认输出文件名包含内容摘要。同一链接、标题和日期下的不同版本会分别保存。指定 `--keep-name` 时沿用原文件名，重跑会覆盖同名输出。

## 4. 微信云托管文章同步链路（备用）

保留「云托管 `POST /sync/articles` → 自建后端 `POST /relay/articles/ingest`」链路备用（[articles.py](../support_backend/articles.py)）：

- 每个云托管进程同时只执行一次同步，试运行也计入。收到 `409` 时请等当前任务结束再试。客户端断开后，正在运行的同步仍会继续。
- 微信返回的分页数据缺少文章列表或列表格式错误时，同步会报错。已经归档的批次仍然保留，可重新发起同步。
- 试运行和正式同步都按文章条数和完整请求的 8 MiB 上限拆包。归档失败时，可从响应的 `next_offset` 续跑。单条超限时，响应会给出位置和所需字节数，需先处理该条内容。
- **云托管侧**：需显式配置独立 `WECHAT_ARTICLE_SYNC_TOKEN` 后启用（不复用 `WECHAT_FORWARD_TOKEN`），分页拉取 `freepublish/batchget` 或 `material`。
- **向后端归档**时，若已拆分令牌，在云托管配置 `WECHAT_ARTICLE_INGEST_TOKEN`，值与后端 `RELAY_ADMIN_TOKEN` 一致。缺省时会沿用 `WECHAT_FORWARD_TOKEN`，仅有回调写入权限的令牌不能归档文章。
- **自建后端侧**：`POST /relay/articles/ingest`（单包上限 `8 MiB`，需管理 Bearer Token）剥离媒体与噪音转为纯文本 GFM Markdown，注入 YAML frontmatter 后按 `content_sha256` 幂等落盘至 `SUPPORT_ARTICLES_DIR`；`GET /relay/articles` 可查归档列表。

文章同步日志 `sync-runs.jsonl` 和语料操作日志 `promotion-log.jsonl` 各按 8 MiB 轮转，保留当前文件和上一份。需要长期保存操作记录时，请定期另行归档。轮转不影响文章正文、清单或读者历史。
