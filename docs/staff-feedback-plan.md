# 馆员问题反馈页面设计方案（Staff Feedback）

## 1. 目标与角色分工

为已登录的馆员与管理员建立独立的内部协同反馈通道（`/dashboard/staff-feedback`），支持反馈 BUG（含浏览器录屏演示复现流程）、权限申请、功能建议及其他事项：

- **馆员（任意已登录账号，含零细分权限账号）**：
  - 左侧栏常驻「问题反馈」入口；零权限馆员登录后默认落页至 `/dashboard/staff-feedback`，可直接向管理员申请开通工作台/回复/审核权限。
  - 表单支持类型选择（`BUG 反馈` / `权限申请` / `功能建议` / `其他事项`）、标题（1–120 字）、关联页面（自动根据同源 `document.referrer` 预填）、正文（1–4000 字），以及多模态附件上传与内置网页录屏。
  - 我的反馈列表展示状态、管理员回复与「新回复」角标；`待处理（open）` 状态可两步确认撤回。
- **管理员（`principal.is_admin`）**：
  - 左侧栏展示「馆员反馈」及实时未处理角标（`open` 数量）。
  - 支持按状态（`全部` / `待处理` / `处理中` / `已解决` / `已关闭`）与类型筛选；支持内嵌 `<video>` 回放录屏、图片灯箱预览与原件下载；针对 `权限申请` 提供「前往账号权限 →」快捷入口；可更新状态、填写处理回复（`admin_reply`，最多 2000 字）及两步确认删除。

## 2. 数据模型（`SCHEMA_VERSION = 13`）

- **`staff_feedback_items`**：`feedback_id`、`category`、`title`、`content`、`page_context`、`status`、`submitter_username` / `submitter_display_name`、`created_at_*` / `updated_at_*`、`admin_reply`、`handled_by*` / `handled_at_*`、`submitter_unread_reply`。
- **`staff_feedback_attachments`**：`attachment_id`、`feedback_id`（`ON DELETE CASCADE`）、`kind`（`image` / `video` / `file`）、`original_filename`、`mime_type`、`byte_size`、`storage_name`、`sha256`、`created_at_*`。
- **隔离保留策略**：两张表均**不**纳入 `OPERATIONAL_HISTORY_TABLES` 与 `RESTORABLE_CONFIG_TABLES`，日常 7 天读者消息清理、清空读者历史与运行期数据恢复均不影响内部馆员反馈与附件。

## 3. 媒体存储、网页录屏与安全边界

- **本地存储与限额（`StaffFeedbackMediaStore`）**：默认存放在数据库同级 `staff-feedback-media/`（可通过 `SUPPORT_STAFF_FEEDBACK_MEDIA_DIR` 覆写），目录 `0700`、文件 `0600`、扁平 UUID 文件名。
  - 单次最多 **6 个附件**（其中最多 **2 段视频**），总上限 **80 MB**。
  - **图片**：PNG / JPEG / GIF / WebP，单张 ≤ **10 MB**。
  - **视频**：MP4 / WebM / MOV / MKV（Magic Byte 校验 ISO BMFF 剔除 HEIC/M4A 等非视频品牌，EBML 区分 WebM/MKV），单段 ≤ **50 MB**。
  - **文档**：PDF（`%PDF-`）与 UTF-8 纯文本/日志（`.txt`/`.log`/`.md`/`.csv`/`.json`，拒绝 NUL 字节与 HTML/SVG/Script 起始标签），单份 ≤ **10 MB**。
  - 若多文件上传中途校验失败或入库异常，立即清理当次已写入磁盘的文件，防止孤儿文件残留。
- **浏览器内置录屏**：调用 `navigator.mediaDevices.getDisplayMedia` + `MediaRecorder`（支持可选附带声音），实时展示计时与体积，限制最长 180 秒 / 48 MB，停止（含浏览器原生停止共享按钮）或取消时自动释放全部媒体流轨道；通过 `XMLHttpRequest` 上传并展示实时百分比进度条。
- **Range 流式播放与安全头**：
  - `GET /dashboard/staff-feedback/attachments/{attachment_id}` 使用 `FileResponse` 原生支持 HTTP `206 Partial Content` 分片拖拽播放，校验权限（仅提交者本人或管理员可访问，防 IDOR）并二次嗅探文件头；文档与 `?download=1` 强制 `Content-Disposition: attachment`（ASCII 回退名 + RFC 5987 UTF-8 文件名）。
  - `/dashboard/staff-feedback` 专属 CSP 仅对该路由放行 `img-src 'self' data: blob:` 与 `media-src 'self' blob:`，并附带 `STAFF_FEEDBACK_SCRIPT_SHA256`；提交接口配置每账号 5 分钟 10 次滑窗限流与同源 `Origin` CSRF 校验。
  - `deploy/nginx-wechat-dev-test.conf` 针对 `/dashboard/staff-feedback/submit` 放宽至 `86m` / `120s`，针对 `/dashboard/staff-feedback/attachments/` 放宽超时至 `120s`。

## 4. 实时通知与审计

- `GET /dashboard/notifications/poll` 支持管理员增量游标 `after_staff_feedback_id` 与待处理数 `staff_feedback_open_count`，向管理员推送桌面与页内 Toast 提醒；向馆员返回 `staff_feedback_unread_reply_count` 点亮侧边栏「问题反馈」未读回复角标，打开反馈页即自动清零。
- 提交、状态更新/回复、撤回与删除均写入 `system_logs`（`staff_feedback.created` / `updated` / `withdrawn` / `deleted`）。
