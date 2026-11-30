# 浏览器通知与人工回复提醒设计

## 1. 背景与目标

针对图书馆智能客服后台（`/dashboard/*`）新增实时通知功能，满足两项核心要求：

1. **浏览器通知（Web Notifications API）**：在浏览器支持且安全上下文允许的前提下，支持管理员/值班馆员一键开启、暂停、手动测试并接收原生桌面/浏览器通知；不支持或权限被拒时优雅降级为页面内非阻塞提醒与导航角标，不报错、不阻塞既有功能。
2. **人工回复提醒**：当读者私信需要人工介入回复时——包括智能客服回退兜底（`tier2_fallback`、`tier2_unavailable_fallback`、`tier2_error_fallback`、`decision_unknown_fallback`、`clarify_limit_fallback`）、明确需人工跟进（`decision_staff`、`tier2_staff`）、读者在待办/已回复工单上继续追问或重新打开近期工单（`decision_case_followup`、`fallback_case_followup`、`staff_case_appended`、`reopened_closed_case_followup`）以及紧急事项（`emergency`）——即时提醒管理员前往处理。

## 2. 数据来源与零隐私泄漏边界

- 复用现有 SQLite `staff_cases`、`staff_case_messages` 与 `triage_runs` 表，无需破坏性 Schema 迁移。
- 所有进入人工回复流程的读者消息均会写入 `staff_case_messages(sender_role='reader')` 且关联 `staff_cases(status='open')`；读者简短致谢自动结案时 `staff_cases.status` 为 `closed`，天然不触发误报。
- 以单调递增的 `staff_case_messages.item_id` 作为增量游标 `after_id`：
  - 首次加载仅初始化 `latest_id` 与当前待办计数，不回放历史通知风暴；
  - 后续轮询携带 `?after_id=<cursor>`，仅返回新增的 `sender_role='reader'` 且关联工单仍为 `open` 的记录；
  - 结合 `case_kind` 与最近 `triage_runs.stage_path` / 工单内读者消息序号归类原因标签：`紧急事项`、`智能客服兜底`、`需人工跟进`、`读者追问`、`待人工回复`。
- **隐私脱敏**：轮询接口严禁返回 `reader_id`（OpenID）、`account_id` 或原始请求头，仅返回工单编号、原因标签、截断摘要与跳转锚点 `/dashboard/librarian?view=cases#case-{case_id}`。

## 3. 接口、权限与安全约束

- **路由**：`GET /dashboard/notifications/poll`
  - 复用 HTTPS 公网来源校验与现有 Session Cookie / Basic Auth 鉴权；
  - 要求管理员角色或拥有 `view_workbench` 权限，其他角色返回 `403`；
  - 响应头保持 `Cache-Control: no-store`、`X-Content-Type-Options: nosniff`、`Vary: Authorization, Cookie`。
- **CSP 严格合规**：通知脚本作为纯静态常量 `NOTIFICATION_SCRIPT`，以 SHA-256 哈希注入所有 `_page_frame` 页面的 `Content-Security-Policy`（登录页继续隔离，不加载通知脚本），保持零 `'unsafe-inline'` 脚本与零内联事件属性。

## 4. 前端交互与跨标签去重

- **侧边栏通知控制条（`.notif-bar`）**：位于侧边栏底部外观切换上方，在全部已登录工作台页面常驻：
  - 自动检测 `window.Notification` 与 `window.isSecureContext`：不支持时显示「不支持通知」并保持页面内提醒可用；
  - 支持 `default`（点击「开启通知」在用户手势内调用 `Notification.requestPermission()` 并发出确认通知）、`granted + 开启`（可暂停、可点「测试」即时验证浏览器通知）、`granted + 暂停`、`denied`（提示在浏览器站点设置放行）四种状态。
- **实时角标与标题提示**：侧边栏「馆员工作台」链接显示实时待回复计数角标（含紧急事项时呈警示红），浏览器标签标题自动附加 `(N 待回复)` 前缀。
- **跨标签防重与合批**：通过 `localStorage` 同步开关状态与已通知游标，并配合 `Notification` `tag` 参数避免多标签重复弹窗；单次轮询返回多条新私信时自动合并摘要，防止弹窗刷屏；紧急事项附带 `requireInteraction: true`。
- **点击直达**：点击浏览器通知或页面右下角 Toast 中的「前往回复」，自动聚焦窗口并跳转至 `/dashboard/librarian?view=cases#case-{case_id}`，高亮并展开对应工单回复面板。
