# 微信公众号文章同步与 Markdown 清洗归档

> **当前策略（2026-11-30）**：由于微信官方 `freepublish/batchget` 不含「群发通知」文章且服务端直爬公开链接易触发反爬，现已切换为 **Obsidian Web Clipper 手动精选剪藏 + `clean-obsidian` 本地清洗**（见第 5 节）；下文云托管 `/sync/articles` 与后端 `/relay/articles/ingest` 链路保留备用。

## 1. 目标与边界

通过「微信云托管拉取 → 自建后端清洗落盘」链路，将自有微信公众号已发布文章批量转换为纯文本 Markdown（含 YAML frontmatter），独立归档在 `/var/lib/private/wechat-relay/articles/`，为后续 RAG 语料筛选与入库做准备。

- **当前不包含**：暂不自动导入 `rag-poc/corpus/`，不改动现有 Tier 1 / Tier 2 向量索引；正文图片与音视频暂不支持，清洗阶段统一剔除仅保留纯文本与表格。
- **HTML→MD 引擎**：`BeautifulSoup4` 预清洗 + `html-to-markdown`（v3，Rust 引擎，内置 `skip_images=True` 与 GFM 表格转换）。

## 2. 架构与接口

### 2.1 云托管侧（`app.py`）

- **触发接口**：`POST /sync/articles`
  - **鉴权**：`Authorization: Bearer <WECHAT_ARTICLE_SYNC_TOKEN>`（需在云托管显式配置 `WECHAT_ARTICLE_SYNC_TOKEN` 后才启用该接口，未配置时返回 `404`，不复用 `WECHAT_FORWARD_TOKEN`）。
  - **调用模式**：云托管纯转发模式下自动优先走免鉴权云调用 `http://api.weixin.qq.com/cgi-bin/freepublish/batchget`（可通过 `WECHAT_OPEN_API_ENABLED` 或请求体 `use_open_api` 显式控制）。
  - **目标接收端**：默认由 `WECHAT_FORWARD_URL` 自动推导为 `{origin}/relay/articles/ingest`（亦可用 `WECHAT_ARTICLE_INGEST_URL` 覆盖）；推送后端鉴权优先使用可选的 `WECHAT_ARTICLE_INGEST_TOKEN`（后端拆分 `RELAY_INGEST_TOKEN` / `RELAY_ADMIN_TOKEN` 时配置为 `RELAY_ADMIN_TOKEN`），未配置时回退至 `WECHAT_FORWARD_TOKEN`。
  - **请求体参数（全部可选，默认空对象即全量同步 `freepublish`）**：

| 参数 | 默认值 | 说明 |
|---|---|---|
| `source` | `"freepublish"` | `"freepublish"`（已发布消息）或 `"material"`（历史永久图文素材 `type=news`） |
| `start_offset` | `0` | 起始偏移量 |
| `page_size` | `20` | 单页条数（微信上限 `20`） |
| `max_pages` | `50` | 单次触发最大翻页数（上限 `500`） |
| `forward_batch_size` | `5` | 每次 POST 推送给后端的条目数（`1~20`，避免单包过大） |
| `dry_run` | `false` | `true` 时仅测试拉取并返回统计，不推送后端 |
| `use_open_api` | `null` | `null` 自动推导，`true` 走云调用，`false` 走 `access_token` |

### 2.2 自建后端侧（`relay_receiver.py` + `support_backend/articles.py`）

- **`POST /relay/articles/ingest`**（`Bearer RELAY_AUTH_TOKEN`，单包上限 `8 MiB`）
  - 兼容微信原始 `items[].content.news_item[]` 与扁平 `articles[]` 两种结构。
  - 清洗流程：
    1. 移除 `<script>`/`<style>`/`<img>`/`<svg>`/`<video>`/`<audio>`/`<mpvoice>`/`<mp-common-*>` 等媒体与隐藏节点；
    2. 清理零宽字符（`\u200b` 等）与微信 UI 噪音文案（「预览时标签不可点」等）；
    3. 正文含 `<h1>` 时整体下移一级标题，保留 `# 文章标题` 为文档唯一一级标题；
    4. 使用 `html-to-markdown` 转换为 ATX 标题 + GFM 表格纯文本 Markdown；
    5. 注入 YAML frontmatter（`title`、`source`、`article_id`、`article_index`、`author`、`digest`、`update_time`、`update_timestamp`、`origin_source`、`content_sha256`、`empty_content`、`fetched_at`）；
    6. 按 `doc_key` 与 `content_sha256` 幂等去重、原子落盘（`0600` 权限），维护 `manifest.json` 与 `sync-runs.jsonl`。
  - 纯图海报推送（正文清洗后为空）标记 `empty_content: true`，便于后续入库前过滤。
- **`GET /relay/articles`**（`Bearer RELAY_AUTH_TOKEN`）
  - 查询已归档文章列表与统计（`total_count`、`non_empty_count`、`empty_count`），支持 `limit` 与 `include_empty`。

## 3. 落盘目录结构

默认目录：`SUPPORT_ARTICLES_DIR=/var/lib/private/wechat-relay/articles`（已在 `wechat-relay.service` 中配置，独立于 `rag-poc/corpus/`）。

```text
/var/lib/private/wechat-relay/articles/
├── manifest.json                         # 幂等索引与元数据快照
├── sync-runs.jsonl                       # 每次入库审计日志
└── 2025-11-30_a1b2c3d4e5_图书馆座位预约说明.md
```

## 4. 部署与操作命令

### 4.1 前置配置检查

1. **微信云托管控制台**：进入服务 →「云调用」→「微信令牌权限配置」，勾选 `cgi-bin/freepublish/batchget`（如需同步旧素材可同时勾选 `cgi-bin/material/batchget_material`），**重新部署新版本**使权限生效。
2. **自建服务器 Nginx**：同步 `deploy/nginx-wechat-dev-test.conf` 中的 `location ^~ /relay/articles`（放宽 `client_max_body_size 8m` 与 `proxy_read_timeout 60s`）并 `nginx -t && systemctl reload nginx`。
3. **自建服务器 systemd**：同步 `wechat-relay.service` 中的 `SUPPORT_ARTICLES_DIR` 并重启 `wechat-relay.service`。

### 4.2 实测与同步命令

```bash
# 1. 先做 1 条 dry-run 核验微信开放接口权限与总文章数
curl -sS -X POST "https://<云托管域名>/sync/articles" \
  -H "Authorization: Bearer <WECHAT_ARTICLE_SYNC_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"dry_run": true, "page_size": 1, "max_pages": 1}'

# 2. 全量同步已发布文章到自建后端并清洗落盘
curl -sS -X POST "https://<云托管域名>/sync/articles" \
  -H "Authorization: Bearer <WECHAT_ARTICLE_SYNC_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"source": "freepublish", "page_size": 20, "max_pages": 50}'

# 3. 查看后端已归档的 Markdown 列表
curl -sS "https://wechat-dev.997881.xyz/relay/articles?limit=20" \
  -H "Authorization: Bearer <RELAY_AUTH_TOKEN>"
```

## 5. Obsidian Web Clipper `.md` 清洗工具（当前主用）

使用浏览器 Obsidian Web Clipper 剪藏公众号文章后，运行：

```bash
/root/Work/wechat_dev_test/rag-poc/.venv/bin/python -m support_backend clean-obsidian \
  /root/Work/wechat_dev_test/examples \
  --out /root/Work/wechat_dev_test/data/cleaned-articles
```

可选参数：
- `--keep-name`：保留原始文件名（默认规范化为 `{YYYY-MM-DD}_{hash8}_{title}.md`）。
- `--dry-run`：仅输出清洗统计 JSON，不写文件。

清洗内容：
1. 自动从正文首行（如 `汕头大学图书馆 *Nov 12, 2026, 2:57 PM*`）提取并回填 frontmatter 的 `author` 与 `published`（ISO `YYYY-MM-DD`），并归一化 `http://mp.weixin.qq.com/` 为 HTTPS。
2. 剔除所有 Markdown 图片（`![...](...)`）、重复/带前缀的顶部标题（如 `## 通知 | ...`）、文末编审名单（`文案|`、`排版|`、`初审|`、`复审|`、`终审|`）、`汕头大学图书馆宗旨`、`点击阅读原文` 与 `Read more`。
3. 修复 Obsidian Clipper 转义瑕疵（如邮箱 `o\_refslib@stu.edu.cn` → `o_refslib@stu.edu.cn`、有序列表 `1\.` → `1.`、`** ：` → `**：`）。
4. 自动将 `**活动 亮点**`、`**参与方式** （超简单！）`、`温馨提示` 与拆行的 `**01**`+`**平台登录**` 规范为 `##` / `###` 标题层级，便于后续接入 `MarkdownNodeParser`。
