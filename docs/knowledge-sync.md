# 语料管理、公众号文章清洗与索引热重载

## 1. 统一可写运行时 Markdown 资产与首次幂等 Seed

静态仓库中的 [rag-poc/corpus/](../rag-poc/corpus/) 与 [data/seed-assets/](../data/seed-assets/) 在 `wechat-relay.service` 中仅作为**只读初始种子**挂载；系统首次启动或运行 `python -m support_backend migrate-assets` 时按类别执行幂等迁移并在 `/var/lib/private/wechat-relay/.seed-state.json` 登记，迁移完成后运行时**仅读写可写目录**（已删除的文档/卡片/规则绝不会在重启后复活）：

| 类别 | 只读初始种子 | 运行时可写目录 | 用途与管理能力 |
|---|---|---|---|
| `0.*.md` / `9.*.md` | `rag-poc/corpus/` | `SUPPORT_DYNAMIC_CORPUS_DIR`（`/var/lib/private/wechat-relay/corpus`） | `0.` 进入 Tier 2 向量索引（`SUPPORT_RUNTIME_INDEX_DIR`），`9.` 作背景资料；全部支持在线新建/编辑/删除/直传，`0.` 变更自动触发原子重建索引与热重载 |
| `1.*.md` | `rag-poc/corpus/` | `SUPPORT_DYNAMIC_PRESETS_DIR`（`/var/lib/private/wechat-relay/presets`） | Tier 1 固定答案与 YAML 别名精确匹配（迁移按 `preset_id` 去重，动态优先）；支持新建/编辑/删除、规范 `.md` 确定性护栏校验直发以及 AI 双审草稿发布 |
| 固定模板 `*.md` | `data/seed-assets/templates/` | `SUPPORT_TEMPLATES_DIR`（`/var/lib/private/wechat-relay/templates`） | 10 个系统必选回复模板（继承 SQLite `builtin_template_overrides` 线上覆写，禁彻底删空、支持恢复默认与损坏回退告警）+ 自定义扩展模板 |
| 过滤规则 `*.md` | `data/seed-assets/filters/` | `SUPPORT_FILTERS_DIR`（`/var/lib/private/wechat-relay/filters`） | 8 组前置过滤与工单续接兜底规则 + 自定义规则；支持 ReDoS 校验、启停切换、实时单句/草稿试测与高危规则保存前确定性评测回归门控 |
| LLM 提示词 `*.md` | `data/seed-assets/prompts/` | `SUPPORT_PROMPTS_DIR`（`/var/lib/private/wechat-relay/prompts`） | 8 个系统必需 LLM 提示词（Tier 1b 决策结构与 Chat 包装、Tier 2 RAG 合成、澄清提问、模板生成/自审/终审、评测语义裁判）+ 自定义提示词；必需占位符/结构键校验、必需槽位禁删保护与热重载 |
| 策略规则 `*.md` | `data/seed-assets/policies/` | `SUPPORT_POLICIES_DIR`（`/var/lib/private/wechat-relay/policies`） | 4 类系统策略（自学习准入护栏、脱敏与官方号码/邮箱保留、文章清洗 Chrome/编审词、站点品牌与长文出处格式）+ 自定义策略；ReDoS 校验、系统槽位禁删保护与实时生效 |
| 暂存区 | — | `SUPPORT_ARTICLES_DIR`（`/var/lib/private/wechat-relay/articles`） | 待清洗/审核的上传或同步文章 |

## 2. 管理员「知识与规则」资产库与热重载（`/dashboard/admin/rag`）

模块：[dashboard_rag.py](../support_backend/dashboard_rag.py)、[rag_pipeline.py](../support_backend/rag_pipeline.py)、[assets_migration.py](../support_backend/assets_migration.py)、[templates.py](../support_backend/templates.py)、[filter_rules.py](../support_backend/filter_rules.py)、[prompts.py](../support_backend/prompts.py)、[policies.py](../support_backend/policies.py)。

- **9 页签全量可视化**：`全部资产`、`0. 向量检索`（含实装分块）、`1. 标准卡片`、`固定模板`、`过滤规则`（含实时消息分流试测面板）、`LLM 提示词`、`策略规则`、`9. 背景资料`与`暂存文档`（含模拟切块预览）；若磁盘模板、过滤规则、提示词或策略 `.md` 解析异常，顶部与 `/dashboard/admin/monitor` 同步展示告警。
- **统一上传、批量导入导出与分流**：支持多 `.md` 与 `.zip` 上传（可选目标层：`暂存区` / `智能识别自动导入` / 直入 `0.`、`1.`、`固定模板`、`过滤规则`、`LLM 提示词`、`策略规则`、`9.`），并支持 `GET /dashboard/admin/rag/export?scope=...` 一键打包导出；暂存区仍支持单篇/批量分流至 `0.`、`1.`（生成待双审草稿）或 `9.`。
- **墓碑防回流与 CLI 工具**：暂存清单 `manifest.json` 经锁保护并记录 `rejected`/`promoted` 墓碑；提供 `python -m support_backend migrate-assets [--dry-run] [--json]` 幂等迁移与 `python -m support_backend export-assets --to <dir>` 全量导出（并保留 `export-corpus` / `export-presets` 兼容命令）。

## 3. Obsidian Web Clipper 本地清洗（当前主用采集方式）

微信官方 `freepublish/batchget` 不包含群发通知文章且直爬公开页易触发反爬，当前主用浏览器 Obsidian Web Clipper 手动精选剪藏 `.md`，再执行清洗（[obsidian_cleaner.py](../support_backend/obsidian_cleaner.py)）：

```bash
rag-poc/.venv/bin/python -m support_backend clean-obsidian examples --out data/cleaned-articles
# 可选：--keep-name（保留原文件名）、--dry-run（仅输出清洗统计 JSON）
```

自动完成：从首行回填 `author` 与 `published`（ISO 日期）、归一化公众号链接为 HTTPS、剔除图片与文末编审名单/`Read more`、修复邮箱与列表转义瑕疵、将加粗小节与序号规范为 `##`/`###` 标题层级。

## 4. 微信云托管文章同步链路（备用）

保留「云托管 `POST /sync/articles` → 自建后端 `POST /relay/articles/ingest`」链路备用（[articles.py](../support_backend/articles.py)）：

- **云托管侧**：需显式配置独立 `WECHAT_ARTICLE_SYNC_TOKEN` 后启用（不复用 `WECHAT_FORWARD_TOKEN`），优先走免鉴权云调用分页拉取 `freepublish/batchget` 或 `material`（支持 `source`、`start_offset`、`page_size`、`max_pages`、`forward_batch_size`、`dry_run`）。
- **自建后端侧**：`POST /relay/articles/ingest`（单包上限 `8 MiB`，需管理 Bearer Token）经 `BeautifulSoup4` + `html-to-markdown`（v3）剥离媒体与噪音、转为纯文本 GFM Markdown、注入 YAML frontmatter 并按 `content_sha256` 幂等落盘至 `SUPPORT_ARTICLES_DIR`；`GET /relay/articles` 可查询归档列表。
