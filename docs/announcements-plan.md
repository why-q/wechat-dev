# 公告板功能设计方案（Bulletin Board）

## 1. 目标与角色交互差异

为管理后台提供管理员向全体馆员发布内部通知的能力，支持置顶与编辑后重新发送，并针对管理员与馆员区分交互形态：

- **管理员（`principal.is_admin`）**：侧边栏保留「公告板」管理页（`/dashboard/announcements`），支持发布新公告、置顶/取消置顶、编辑并重新发送（或仅保存修改）、两步确认删除与按全部/置顶筛选；所有写接口强制同源 `Origin` CSRF 校验并记入 `system_logs` 审计日志。
- **馆员（`not principal.is_admin`）**：
  - **不提供独立公告板页面**：侧边栏不显示「公告板」入口；若直接访问 `/dashboard/announcements`，303 重定向至默认工作台并自动唤起公告浮窗（`?announcements=open`）。
  - **右上角提醒图标 + 未读红点 + 小框提醒**：在工作区右上角常驻公告提醒图标（桌面端与页头同行右对齐、不增加顶栏高度；侧栏收起与移动端自然融入顶部导航条右侧），有新公告或未读公告时亮起红点并在图标下方弹出小框提醒（`有新的公告` + 最新标题预览，点击即开浮窗、`×` 仅收起小框保留红点）。
  - **登录及每日首次进入默认显示公告浮窗**：馆员通过 `/dashboard/login` 登录成功时设置一次性短效 Cookie（`library_dashboard_login_announce=1`），且客户端按账号记录当日日期（`library_dashboard_ann_daily_shown_v1:<user>`），登录及每天首次进入页面时若有公告均默认自动弹出公告浮窗（当日再次刷新或切换页签不重复打扰）。
  - **浮窗滚动列表与排序**：浮窗采用原生 `<dialog>` 居中展示滚动列表，置顶公告固定在顶部，其余按发布/重发日期从新到旧倒序排列，清晰标注日期、发送者、`置顶`、`未读` 与 `已修订重发` 状态；打开阅读后自动调用 `POST /dashboard/announcements/read` 标记已读并消除红点（跨标签同步）。

## 2. 数据模型（`SCHEMA_VERSION = 10`）

1. **`announcements` 表**（`SCHEMA_VERSION = 9` 引入）：
   - `announcement_id`、`title`（1–120 字）、`content`（1–4000 字）
   - `is_pinned`、`pinned_at_epoch`
   - `author_username` / `author_display_name` / `created_at_*`
   - `updated_by` / `updated_by_display_name` / `updated_at_*`
   - `last_sent_by` / `last_sent_by_display_name` / `published_at_*`
   - `publish_seq`（全局单调递增序列，由 `schema_meta.announcement_publish_seq` 维护）
   - `send_count`（首次发布为 1，每次「保存并重新发送」+1）
2. **`announcement_reads` 表**（`SCHEMA_VERSION = 10` 新增）：
   - `username TEXT PRIMARY KEY`、`last_read_publish_seq INTEGER NOT NULL DEFAULT 0`、`read_at_epoch REAL`、`read_at_utc TEXT`
   - 未读判定：`publish_seq > last_read_publish_seq`。发布新公告或管理员「编辑并重新发送」时分配更高 `publish_seq`，自动重新点亮馆员未读红点；「仅保存修改」与置顶切换不递增 `publish_seq`，不产生误报。
   - `mark_announcements_read` 将 `up_to_seq` 钳制至当前最大 `publish_seq` 并单调推进，防止客户端传入过大游标导致永久静音。

保留策略：`announcements` 与 `announcement_reads` 均归入 `RESTORABLE_CONFIG_TABLES`（不在 `OPERATIONAL_HISTORY_TABLES` 中），清空读者对话历史时完整保留。

## 3. 实时触达与接口

- `GET /dashboard/announcements/feed`：所有已登录账号可用，返回按置顶优先 + 日期倒序排列的公告列表与当前用户的 `unread_count`、`last_read_seq`、`latest_seq`。
- `POST /dashboard/announcements/read`：同源 CSRF 校验，标记当前账号已读至指定 `up_to_seq` 并返回最新 `unread_count`。
- `GET /dashboard/notifications/poll`：支持 `after_announcement_seq`，同步返回 `announcement_unread_count` 与 `announcement_total_count`，在线实时点亮/同步右上角红点；收到新公告或重发公告时向其他在线馆员跨 L1/L2/L3 推送桌面通知与页内 Toast，馆员点击 Toast 直接原地唤起公告浮窗并定位至对应公告。
