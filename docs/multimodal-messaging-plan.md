# 多模态消息处理设计方案（链接、表情包、图片）

> 状态：已定稿（Approved） · 拟定与确认日期：2026-12-05

### 已确认决策
1. **孤立单张图片路由（方案 A）**：读者无活跃工单、仅发单张图片且后续无文字时，不自动回复也不强建工单，仅在收件箱展示（触发 L1 全部消息通知）并写入短窗口待关联；若读者在关联窗口内补发文字且该轮转人工，则自动将该图片并入工单。读者已有活跃工单（`open` 或 24h 内 `replied`）时发图，直接追加到该工单时间线并将 `replied` 切回 `open`。
2. **上下文关联窗口时长**：默认 **3 分钟（180 秒）**，通过环境变量 `SUPPORT_CONTEXT_MEDIA_WINDOW_SECONDS` 可配（适用于孤立链接后补文字、先发图后发文字）。
3. **馆员回复框多图与图文同发交互**：支持纯文字、纯图片（单次支持多选或连续 `Ctrl+V` 粘贴最多 5 张截图）或「文字 + 多张图片」同一次提交；前端按 `文字数 + 图片数` 实时显著标出「本次将消耗 N 条额度」（不足时拦截提交），后端在校验全部图片魔数/上限与剩余 48h 额度 ≥ N 后顺序发出。
4. **管理员历史备份（ZIP）**：默认仅打包数据库与中继日志；提供复选框**可选打包本地图片文件**（恢复时若 ZIP 含 `media/` 目录则校验魔数与路径安全后自动还原）。

---

## 1. 背景与协议事实

### 1.1 微信服务号协议核实：表情包 vs 图片

| 读者发送内容 | 微信推送 `MsgType` | 关键字段 / 内容 | 协议层区分能力 |
|---|---|---|---|
| 微信自带小表情 / Emoji（`[微笑]`、`/::)`、😂） | `text` | 文本符号 | 在 `filters.py` 剥离（补齐变体选择符与 ZWJ 过滤） |
| 微信表情包（商店 / 收藏 / 动态表情） | **`text`**（非 `image`） | 固定占位文本 `[收到不支持的消息类型，暂无法显示]` / `【收到不支持的消息类型，暂无法显示】`（英文端 `[Unsupported message type]` 等），无 `PicUrl`/`MediaId` | 与 `image` 100% 区分；与小程序卡片、名片、合并转发、微信文件同属该占位文本 |
| 普通图片（拍照 / 相册截图） | **`image`** | 含 `PicUrl` 与 `MediaId`（临时素材 3 天有效） | 协议层天然独立 |
| 转发公众号文章 / 网页卡片 | **`link`** | 含 `Title`、`Description`、`Url` | 协议层天然独立 |
| 例外：表情包存相册后按图片发送 | **`image`** | 与普通图片相同 | 静态梗图不可区分；动图可按 `GIF` 魔数标记 |

### 1.2 云托管零改动基础

`app.py` 已将原始请求体 `raw_body` 完整转发给自建后端并写入 `inbound_events.raw_body`。后端直接从 `raw_body`（兼容 XML 与云托管 JSON）提取 `link`（`Title`/`Description`/`Url`）与 `image`（`MediaId`/`PicUrl`），无需重新部署微信云托管。

---

## 2. 技术设计

### 2.1 表情包占位文本过滤（`support_backend/filters.py`）
- 新增 `is_wechat_unsupported_placeholder()`，整句匹配半角 `[]` / 全角 `【】`、中英文逗号及常见英文占位文本，在 `_WECHAT_EMOJI_RE` 之前归类为 `invalid`（`reason="wechat_unsupported_placeholder"`），静默入库绝不触发模板/AI/工单。
- `_strip_edge_punctuation` 增加对 Unicode 变体选择符（`\ufe0e`/`\ufe0f`）、零宽连接符（`\u200d`）与键帽组合符（`\u20e3`）的剔除，修复纯 Emoji（如 `❤️`、`👍🏻`）漏入提问路径的边缘问题。
- 后台收件箱与通知将该类消息展示为温和提示文案「表情包或微信暂不支持的消息」，不裸露原始占位括号文本。

### 2.2 链接消息上下文绑定（`support_backend/media.py` + `db.py` + `pipeline.py`）
- 从 `raw_body` 提取 `MsgType=link` 的 `Title`/`Description`/`Url`（或裸 URL 文本），仅放行 `http://`/`https://`，存入 `inbound_events.link_meta_json`。
- **存在活跃上下文时**：
  - 进行中批次（`open`/`processing`）→ 拼接结构化链接文本并入当前批次；
  - 有效澄清态（`awaiting_reply`）→ 作为提问入批触发澄清合并；
  - 活跃工单（`open` 或 24h 内 `replied`）→ 直接追加到 `staff_case_messages`（`replied` 切回 `open`）。
- **无活跃上下文（孤立链接）**：
  - 静默入库（`context_consumed_at_epoch IS NULL`），不触发 AI 回复也不建工单；
  - 若读者在 `SUPPORT_CONTEXT_MEDIA_WINDOW_SECONDS`（默认 `180` 秒）内补充文字提问，自动将未消费的链接元信息（`[读者附带链接] 标题：…｜摘要：…｜链接：…`）拼接至本轮分诊问题上下文并标记已消费；超窗无下文保持静默。
- 默认不抓外网 URL 正文，仅依靠 `Title`/`Description`/`Url` 与本地语料，拿不准自然转人工由馆员点击安全外链核实。

### 2.3 图片消息支持（不走 AI，仅馆员看图与发图）
- **数据模型（`SCHEMA_VERSION = 10`）**：
  - 新增 `media_attachments` 表（纳入 `OPERATIONAL_HISTORY_TABLES`），记录 `attachment_id`、`direction`（`inbound`/`outbound`）、`event_seq`/`batch_id`/`case_id`/`reply_id`、`wechat_media_id`、`source_url`、`mime_type`、`byte_size`、`storage_name`、`sha256`、`fetch_status`、`fetch_error`、`created_at_epoch`、`expires_at_epoch`。
  - 兼容迁移补充字段：`inbound_events`（`link_meta_json`、`context_consumed_at_epoch`）、`staff_case_messages`（`attachment_id`、`link_meta_json`）、`outbound_replies`（`msg_type`、`attachment_id`）。
- **本地托管与鉴权看图**：
  - 本地图片目录默认位于数据库同级 `media/`（可由 `SUPPORT_MEDIA_DIR` 覆写），目录 `0700`、文件 `0600`、扁平 UUID 文件名（防路径穿越）。
  - 入站 `image` 在后台异步调用 `GET https://api.weixin.qq.com/cgi-bin/media/get` 拉取（失败时仅对微信官方图床白名单域名 `PicUrl` 做 SSRF 安全回退），魔数校验 JPEG/PNG/GIF/WebP 且上限 10MB。
  - 新增鉴权端点 `GET /dashboard/media/{attachment_id}`（需登录且具备工作台查看权限，`X-Content-Type-Options: nosniff`，严格匹配后台 CSP `img-src 'self' data:`）。
- **路由边界（方案 A，AI 永不接触图片）**：
  - 已有活跃工单（`open` / 24h 内 `replied`）→ 立即追加图片至 `staff_case_messages`（`replied` 切回 `open`）。
  - 无活跃工单 → 静默留存收件箱并处于 `SUPPORT_CONTEXT_MEDIA_WINDOW_SECONDS` 窗口内；若窗口内读者发文字，图片仅绑定到 `batch_id`（不修改传给 AI 的文本），当且仅当该轮最终新建/重开/追加工单时自动把图片挂入工单时间线。
- **馆员发图（出站）**：
  - `_WeChatDirectClient.upload_image_media`（`cgi-bin/media/upload?type=image`，支持 PNG/JPEG/JPG/GIF，上限 10MB）+ `send_image`（`cgi-bin/message/custom/send`，`msgtype="image"`）。
  - 工单回复框、收件箱回复框与对话历史弹窗均支持选图 + `Ctrl+V` 粘贴截图；图文同发时显式标出「本次将消耗 2 条额度」并校验剩余额度 ≥ 2；纯图回复不触发 `1.*` 模板沉淀扫描。
  - `deploy/nginx-wechat-dev-test.conf` 对 `/dashboard/librarian/(cases|inbox)/[0-9]+/reply` 单独配置 `client_max_body_size 12m;`。
- **留存、清空与可选备份恢复**：
  - `purge_expired_events` 与 `clear_operational_history` 同步清理对应磁盘图片文件。
  - 管理员一键备份默认仅打包数据库与中继日志；勾选 `include_media=yes` 时打包 `media/` 下有效图片；导入恢复自动识别并安全还原 `media/` 文件。
