# 语料管理、公众号文章清洗与索引热重载

## 1. 语料三分法与运行时叠加层

静态基线语料位于 [rag-poc/corpus/](../rag-poc/corpus/)（systemd 下只读挂载），运行期增量文档写入动态目录，免改动 Git 仓库即可实时生效：

| 前缀 | 静态基线 | 动态目录 | 用途 |
|---|---|---|---|
| `0.*.md` | `rag-poc/corpus/` | `SUPPORT_DYNAMIC_CORPUS_DIR`（`/var/lib/private/wechat-relay/corpus`） | 唯一进入 Tier 2 向量索引（`SUPPORT_RUNTIME_INDEX_DIR`）的公开资料 |
| `1.*.md` | `rag-poc/corpus/` | `SUPPORT_DYNAMIC_PRESETS_DIR`（`/var/lib/private/wechat-relay/presets`） | Tier 1 固定答案与 YAML 别名精确匹配，不入向量库 |
| `9.*.md` | `rag-poc/corpus/` | `SUPPORT_DYNAMIC_CORPUS_DIR` | 背景参考资料，不纳入自动客服检索 |
| 暂存区 | — | `SUPPORT_ARTICLES_DIR`（`/var/lib/private/wechat-relay/articles`） | 待清洗/审核的上传或同步文章 |

## 2. 管理员 RAG 文档库与热重载（`/dashboard/admin/rag`）

模块：[dashboard_rag.py](../support_backend/dashboard_rag.py)、[rag_pipeline.py](../support_backend/rag_pipeline.py)。

- **四层资产可视化**：统一查看 `0.` 向量检索文档及实装分块、`1.` 固定答案卡片、`9.` 背景资料与暂存文档（含模拟切块预览）。
- **上传与分流**：支持多 `.md` 上传（默认启用 Obsidian Web Clipper 自动清洗，Nginx 限额 `4m`）。单篇或批量分流动作：
  - 分流至 `0.` 向量检索：写入动态 `0.*.md`，后台触发原子重建向量索引并无停机热重载 `Tier2KnowledgeResponder`；
  - 分流至 `1.` 固定卡片：调用 `preset_workflow` 生成待双审 `preset_drafts` 草稿接入 `/dashboard/presets`；
  - 分流至 `9.` 背景资料：直接归档动态 `9.*.md`，不触发重建。
- **墓碑防回流与导出**：暂存清单 `manifest.json` 经锁保护并记录 `rejected`/`promoted` 墓碑，防止已处理文章在下次同步时重新出现；支持通过 `python -m support_backend export-corpus` 将运行期动态文档导出回 Git 仓库。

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
