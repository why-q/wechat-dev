# 公告板功能设计方案（Bulletin Board）

## 1. 目标

为管理后台新增「公告板」（`/dashboard/announcements`），支持管理员向全体馆员发布信息、置顶重要公告，以及对已发布公告进行编辑并重新发送。

## 2. 权限与角色

- **所有已登录账号（管理员与馆员）**：可访问 `/dashboard/announcements` 浏览公告板，并在「馆员工作台」（`/dashboard/librarian`）顶部直接看到置顶公告摘要。
- **仅管理员（`principal.is_admin`）**：可发布新公告、置顶/取消置顶、编辑并重新发送（或仅保存修改）、删除公告；所有写接口强制同源 `Origin` CSRF 校验并写入 `system_logs` 审计日志。

## 3. 数据模型（`SCHEMA_VERSION = 9`）

新增 SQLite 表 `announcements`：

- `announcement_id`：自增主键
- `title`（1–120 字，单行归一化）、`content`（1–4000 字，保留换行）
- `is_pinned`（0/1）、`pinned_at_epoch`（置顶时间，置顶区按其倒序）
- `author_username` / `author_display_name` / `created_at_epoch` / `created_at_utc`
- `updated_by` / `updated_by_display_name` / `updated_at_epoch` / `updated_at_utc`
- `last_sent_by` / `last_sent_by_display_name` / `published_at_epoch` / `published_at_utc`
- `publish_seq`（全局单调递增序列，由 `schema_meta.announcement_publish_seq` 维护，删除/恢复不倒退）
- `send_count`（发送次数：首次发布为 1，每次「保存并重新发送」+1）

排序规则：`is_pinned DESC, COALESCE(pinned_at_epoch, 0) DESC, published_at_epoch DESC, announcement_id DESC`。

保留策略：`announcements` 归入 `RESTORABLE_CONFIG_TABLES`（不在 `OPERATIONAL_HISTORY_TABLES` 中），清空读者对话历史时保留公告，备份恢复勾选配置时可一并恢复且保持 `announcement_publish_seq` 单调。

## 4. 重新发送与实时触达

- **发布公告**与**编辑并重新发送**均分配新的单调 `publish_seq`，刷新 `published_at_epoch`（置顶公告同步刷新 `pinned_at_epoch` 使其回到置顶首位），并递增 `send_count`。
- **仅保存修改**仅更新标题/正文/置顶状态与 `updated_at_*`，不递增 `publish_seq` / `send_count`，不重复打扰在线馆员。
- 扩展 `GET /dashboard/notifications/poll`（可选游标 `after_announcement_seq`）与 `notifications.py` 客户端脚本：在线馆员收到管理员新发布或修订重发的公告时（排除发布者本人，且覆盖 L1/L2/L3 全部提醒等级），触发桌面通知与页内 Toast，并自动刷新工作台置顶公告条。

## 5. 页面与视觉规范

- 沿用「阅览室」暖纸色/黑夜双主题令牌，纯服务端渲染（零新增页面脚本、遵循既有 SHA-256 CSP）。
- 公告板侧边栏入口置于「馆员工作台」下方；置顶公告使用完整赭色细边框与浅暖底色（不使用单侧色条）；动态标题与正文使用无衬线字体，静态标题纳入宋体子集。
- 馆员可见文案保持前台口语化中文，零技术术语。
