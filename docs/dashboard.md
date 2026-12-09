# 管理后台、权限体系与前端规范

后台路由位于 `/dashboard/*`，由自建后端纯服务端渲染（零前端框架、严苛 SHA-256 CSP、仅允许 HTTPS 公开源、响应 `Cache-Control: no-store`）。

## 1. 认证与细粒度 RBAC

- **登录方式**：`/dashboard/login`（`HttpOnly; Secure; SameSite=Lax` Session Cookie）并兼容 `Authorization: Basic`；环境变量 `SUPPORT_DASHBOARD_ADMIN_PASSWORD` 保留为兜底超级管理员。
- **安全护栏**：PBKDF2-HMAC-SHA256 在线程与存储锁外校验（防阻塞事件循环），含哑哈希防用户名枚举与按 IP/账号 LRU 限流；所有表单变更强制校验同源 `Origin`。
- **独立馆员账号与权限位**（`dashboard_users` / `dashboard_sessions`）：管理员可在 `/dashboard/admin/users` 增删改账号、启停与重置密码，按需勾选 5 项权限：
  - `view_workbench`：访问馆员工作台与只读服务监控页
  - `reply_reader`：通过面板直连 `custom/send` 回复读者
  - `close_case`：手工结案与忽略/恢复工单及私信
  - `draft_preset`：创建/编辑 `1.*` 模板草稿
  - `review_preset`：审核并热发布 `1.*` 模板
- **自助修改密码**（`/dashboard/account/password`）：所有已登录数据库账号（普通馆员与数据库管理员，不限细分权限位）均可通过侧边栏底部「修改密码」入口校验当前密码后自行改密；校验与哈希均在工作线程外锁执行，含 5 次/5 分钟独立失败限流、CAS 防并发覆盖与 `auth.password_changed` 审计日志，修改成功后立即清空该账号全量会话并跳转 `/dashboard/login?notice=pw-changed` 重新登录。环境变量内置兜底账号（`admin` / `librarian`）展示只读说明并拒绝网页端覆盖，仍由 `/etc/wechat-relay.env` 托管。
- 所有回复、结案、草稿与审核动作均记录 `operator_username`。

## 2. 馆员工作台、工单三态与直连回复

- **工单四态与忽略机制**（`SCHEMA_VERSION = 11`）：
  - `open`：待回复（默认视图仅展示未结案，支持切换「全部工单」查看已处理、已结案与已忽略记录）；
  - `replied`：馆员已回复、等待读者反馈（脱离默认待回复队列；同主题追问自动翻回 `open`，简短致谢或超 24h 无追问自动结案为 `auto:reader_ack` / `auto:timeout`）；
  - `closed`：已结案（72h 内同主题追问可由决策模型语义识别后自动重开）；
  - `ignored`：已忽略（针对广告、收藏夹转发等无需回复的误放行消息，通过 `POST /dashboard/librarian/cases/{case_id}/ignore` 与 `POST /dashboard/librarian/inbox/{event_seq}/ignore` 标记，需 `close_case` 权限与同源 CSRF；普通待办一键忽略，紧急工单需二次勾选确认防误触；忽略后移出待办、不计入今日新进/结案/平均响应耗时与评测候选导出，且彻底退出 72h 续聊重开链路；私信侧同步打标并在「隐藏智能客服已回复」筛选下自动隐藏，支持在「全部工单」与「全部私信」随时一键恢复/撤销，直接回复已忽略记录也会自动清除忽略状态）。
- **面板直连回复与多模态看图/发图**：支持工单、48h 内私信流与对话历史弹窗直接补答；支持纯文字、单次多图（选图或连续 `Ctrl+V` 粘贴截图，PNG/JPG/GIF，单张上限 10MB、单次最多 5 张，支持逐张预览与移除）及文字配多图同发（前端按 `文字数 + 图片数` 实时计算并在 ≥ 2 条时显著提示「本次将消耗 N 条额度」，后端前置校验全部图片与剩余额度 ≥ N 后经 `cgi-bin/media/upload` + `custom/send` 顺序发送，Nginx 对 `/dashboard/librarian/(cases|inbox)/` 放宽至 `52m` / `60s`）。读者转发的公众号文章/链接以安全卡片展示，入站/出站图片经登录鉴权接口 `GET /dashboard/media/{attachment_id}`（符合 `img-src 'self' data:` CSP）呈现缩略图与点击大图预览；纯图片回复不触发 `1.*` 模板草稿扫描。馆员回复不受自动回复灰度白名单门控。
- **影子回复确认实发与快捷模板填入**：私信流中的 `shadow`（影子未发送）卡片在具备 `reply_reader` 权限且处于 48h/5 条额度内时展示「采用并发送」（原生 `<details>` 两步二次确认 + 后端校验 `confirm=yes`，`POST /dashboard/librarian/inbox/{event_seq}/shadow/{reply_id}/send`，同源 CSRF + 每读者并发锁 + 幂等防重发，发送成功后原地晋升为 `sent`、清除忽略标记并记入 `operator_username` 与扣减额度，失败则保留 `shadow` 便于重试）与「填入回复框」；48h 内手写回复区同步提供快捷模板下拉（`1.*` 模板及内置 `feedback`/`vague_complaint`/`unknown` 模板）+「填入回复框」（仅填充不自动发送）。一旦该私信（或同批次/关联工单）已由馆员实发回复或标记忽略，未发送的参考草稿自动折叠为默认隐藏的「查看参考草稿（未发送）」抽屉，撤销忽略且未回复时恢复展开。
- **私信与分诊审计纠偏闭环**：
  - 私信流文本消息支持一键「转入反馈」（`POST /dashboard/librarian/inbox/{event_seq}/to-feedback`，需 `close_case`；48h/5 条额度内可选勾选 `send_receipt=yes` 且需 `reply_reader` 权限以同步补发 `feedback` 模板回执）与「转人工工单」（`POST /dashboard/librarian/inbox/{event_seq}/to-staff`），均自动清除忽略标记并幂等防重复建单/建反馈。
  - 管理员「最近分诊路由审计」（`/dashboard/admin`）支持扩展的 `triage_feedback` 路由标注（新增 `feedback`、`vague_complaint`、`greeting`、`unknown`），以及一键「转入意见反馈」（`/dashboard/admin/triage/{run_id}/to-feedback`）、「补建人工工单」（`/dashboard/admin/triage/{run_id}/to-staff`）、「前往私信回复」直达锚点与「沉淀为快捷触发词」（`/dashboard/admin/triage/{run_id}/learn-rule`，强制经 `validate_exact_candidate` 2–18 字精确整句与隐私/排障安全护栏，通过后即时热加载至 `learned_routing_rules`；长句或复杂语义误判引导保存标注后进入评测集回归）。
  - `eval_export` 在线评测候选扫描同步纳入 `triage_feedback`（`expected_route <> 'ok'`）记录并映射为推荐 `suggested_action`，打通「分诊标注 → 候选池 → `/dashboard/eval` 回归用例」闭环。
- **自动模板草稿扫描**：每次馆员回复后，后台异步调用 `preset_workflow` 评估回复是否含可复用公共知识，自动生成待审 `1.*` 草稿。

## 3. `1.*` 标准模板 AI 双审与热重载（`/dashboard/presets`）

- **运行时叠加层**：只读仓库 `rag-poc/corpus/` 保持不动；已发布模板原子写入 `SUPPORT_DYNAMIC_PRESETS_DIR`（默认 `/var/lib/private/wechat-relay/presets/`），文件名带 `preset_id` 防同名覆盖。`PresetCatalog` 合并加载（同 `preset_id` 动态优先）并即刻热刷新运行时 `SupportResponder`。
- **AI 生成与合并**：支持新建（`create`）或并入已有同类模板（`merge`，展示新旧 Diff）。
- **双审门控**：发布前依次通过确定性护栏（别名冲突、单字泛化词、手机号/邮箱/学号/个案措辞检查）+ 独立 AI 审核器复核；同时以 `asyncio.Lock` 与 `preset_drafts` 乐观锁防止并发覆盖或绕过驳回。
- **修改补充说明（`SCHEMA_VERSION = 12`，`preset_drafts.revision_note`）**：编辑待审核草稿时可填写「修改补充说明」（选填，上限 1000 字），保存草稿或点击「AI 终审并发布生效」时持久落库并作为顶层 `editor_revision_note` 字段一并提交 AI 终审，用于向终审模型说明政策更新、时间/地点/规则勘误或有意删减旧条款等背景，避免前后模板事实差异导致反复驳回；该说明不会写入对外发布的 `1.*.md` 模板文件，不触发面向读者的确定性脱敏拦截，也不可豁免候选正文的隐私/个案与触发安全红线，并在已发布/已驳回只读页签保留为审计记录。

## 4. 浏览器桌面通知与分级提醒（`notifications.py`）

- **增量轮询接口**：`GET /dashboard/notifications/poll`（要求管理员或 `view_workbench`，严格脱敏不返回 OpenID/`account_id`，灰度入组口令内容脱敏），同时跟踪三路游标：
  1. **全部读者消息**（`after_inbound_id` -> `inbound_events.seq`，仅在 Level 1 时携带请求）：返回剔除微信菜单等 `event` 推送的真实读者来信，用于 Level 1 全量提醒并直达 `/dashboard/librarian?view=inbox#inbox-{seq}`。
  2. **人工回复提醒**（`after_id` -> `staff_case_messages.item_id`）：仅推送仍为 `open` 的读者消息，自动归类「紧急事项 / 智能客服兜底 / 需人工跟进 / 读者追问 / 待人工回复」。
  3. **服务宕机告警**（`after_monitor_id` -> `monitor_alerts`）：仅在内置依赖首次转入 `down` 且无备用模型候选兜底时触发，跳转 `/dashboard/admin/monitor`。
- **三级提醒频率设置**（侧边栏常驻切换，按浏览器 `localStorage` 持久化并跨标签实时同步，同时控制桌面通知与页内 Toast）：
  - **Level 1（`L1 全部`）**：只要有读者新消息进来就提醒（含自动回复、人工工单、紧急事项与服务不可用；同轮询已命中工单的消息自动去重不重复弹窗）。
  - **Level 2（`L2 人工`，默认）**：仅在智能客服兜底、需人工跟进、读者追问、紧急事项或服务不可用时提醒；不轮询普通来信明细。
  - **Level 3（`L3 紧急`）**：仅提醒紧急求助私信与内置依赖服务不可用；常规人工工单静默更新侧栏待办角标与工作台自动刷新，不弹窗打扰。
- **前端体验**：侧边栏常驻通知开关、测试按钮与三级选择器；支持 `Notification` API 时弹窗（紧急项 `requireInteraction: true`），不支持或被拒时降级为页内 Toast 与侧边栏待办角标；放宽提醒等级（如 `L2/L3 -> L1`、`L3 -> L2`）时立即重锚游标防补弹历史消息，并通过 `localStorage` + `tag` 实现多标签去重与游标防倒退，点击直达对应工单或私信锚点。

## 5. 实时消息分流航图（`dashboard_flow.py`）

- **独立页签与权限**：左侧导航独立页签「分流航图」（`/dashboard/flow`），管理员与拥有 `view_workbench` 权限的馆员均可访问；配套 `GET /dashboard/flow/feed`（`Cache-Control: no-store`、严格脱敏不返回 OpenID 与 `account_id`）执行 2.5 秒双游标（`after_seq` + `after_run_id`）增量雷达轮询。
- **航图结构与动态效果**：采用阅览室航空航图视觉（自适应白天/黑夜/系统主题；`prefers-reduced-motion` 下滚动切换为即时跳转并保留核心航机轨迹与航路动态可视化），以 5 个空域扇区 + 6 个中继节点（`微信入站`、`前置过滤`、`合批调度`、`Tier 1a 快道`、`Tier 1b 决策`、`Tier 2 RAG`）+ 7 个处理方法闸口呈现完整分流拓扑。每条入站消息以双行信息卡片矢量航机（直接展示读者原文与具体分流方法/耗时，不含无意义编号）沿贝塞尔航路飞行并留下尾流与节点雷达脉冲；在途批次在 `合批调度` / `Tier 1b` 盘旋待命，分诊完成后自动离轨落地。
- **速度调节与原地详情**：工具栏内置实时速度调节器（`0.25×` / `0.5×` / `1×` / `2×` / `4×`，支持飞行中平滑变速并持久化）；全程原地检视不跳转其他 Tab，点击任意消息在航图下方原地展示读者原文、中文路径步进、过滤/决策置信度、模板或知识库出处、工单状态及系统完整回复正文；同时支持点击节点筛选航路、一键「重放最近」与「模拟试飞」（7 航路演示，不写库）。

## 6. 公告板（`dashboard_announcements.py`）

- **角色分层交互**：
  - **管理员**：左侧导航保留「公告板」管理页（`/dashboard/announcements`），支持全部/置顶筛选、发布新公告（`POST /dashboard/admin/announcements/create`）、置顶/取消置顶（`POST /dashboard/admin/announcements/{id}/pin`）、编辑并重新发送或仅保存修改（`POST /dashboard/admin/announcements/{id}/edit`）及两步确认删除（`POST /dashboard/admin/announcements/{id}/delete`），所有写操作强制同源 `Origin` CSRF 校验并记入 `system_logs` 审计日志。
  - **馆员**：侧边栏不展示独立公告页（直接访问 `/dashboard/announcements` 将 303 重定向至默认工作台并自动唤起浮窗 `?announcements=open`）；改在工作区右上角常驻公告提醒图标，存在未读公告时亮起红点并弹出小框提醒「有新的公告」，点击图标或小框弹出原生 `<dialog>` 浮窗阅读（正文下仅展示管理员名称与日期，不显示重发/编辑字样）；馆员经 `/dashboard/login` 登录时（一次性 Cookie `library_dashboard_login_announce=1`）及**每天首次进入页面时**（按账号记录当日日期 `library_dashboard_ann_daily_shown_v1:<user>`）均默认自动弹出公告浮窗（若有公告），以滚动列表呈现并按置顶优先 + 发布日期从新到旧排序。
- **未读追踪、编辑重发与实时推送**：`announcements` 表与按账号记录已读水位的 `announcement_reads` 表（均归入 `RESTORABLE_CONFIG_TABLES`，清空业务历史时保留）由全局单调 `schema_meta.announcement_publish_seq` 驱动。管理员发布或「保存并重新发送」时递增 `publish_seq` 与 `send_count`、刷新发送时间并重新点亮馆员未读红点，「仅保存修改」与置顶切换则静默更新不重亮红点。`GET /dashboard/announcements/feed` 提供滚动列表数据，`POST /dashboard/announcements/read`（同源 CSRF 校验、钳制至当前最大 `publish_seq`）在打开浮窗后自动标为已读并跨标签清除红点；`GET /dashboard/notifications/poll` 同步返回 `announcement_unread_count` 与增量新/重发公告，实时更新右上角红点并向其他在线馆员跨 L1/L2/L3 推送提醒，馆员点击页内 Toast 原地打开浮窗定位至对应公告。

## 7. 历史数据维护、一键备份与反馈导出

- **一键备份（仅管理员）**：`POST /dashboard/admin/history/backup`（同源 CSRF 校验、`Cache-Control: no-store`），通过 SQLite 在线热备份（`sqlite3.Connection.backup`）原子打包 `support.sqlite`、`backup-manifest.json`（含各业务表行数、`schema_version` 与媒体/资产计数）与 `relay-events.jsonl`（若存在）为 `wechat-support-backup-YYYYMMDD-HHMMSS.zip`；支持可选勾选 `include_media=yes` 打包本地图片附件（`media/`）与 `include_assets=yes` 同步打包全部 6 类 Markdown 知识与规则资产（`assets/{corpus,presets,templates,filters,prompts,policies,.seed-state.json}`）。
- **备份导入恢复（仅管理员）**：位于「服务总览」（`/dashboard/admin#history-maintenance`），通过 `POST /dashboard/admin/history/restore`（Nginx 单路由放宽至 `64m`，后端限上传 `64 MB` / 解压 `256 MB` 防 Zip Bomb、拒绝路径穿越与损坏/未来版本 SQLite）支持上传备份 `.zip` 或单个 `.sqlite` 文件；勾选确认后在单事务内按父表先于子表顺序恢复 12 张业务历史表（含 `media_attachments`）及 `relay-events.jsonl`，若 ZIP 含 `media/` 图片则校验文件名与魔数后同步还原至本地图片目录（不含则清理旧残留图）；可选勾选同步恢复白名单、模板草稿与自学习词库，以及 `restore_assets=yes` 校验还原 Markdown 资产并触发全部 Catalog 热重载与向量索引重建；始终保留账号、当前登录会话、运行日志与探活历史；自动归档原备份中未完成的合批防重复发信，保持自增序列号单调不倒退，并记入 `history.restored` 审计日志。
- **一键清空历史记录（仅管理员）**：位于「服务总览」（`/dashboard/admin#history-maintenance`），通过 `POST /dashboard/admin/history/clear` 执行；前端展开二次确认区后必须勾选确认框并手动完整输入确认语句 `我明白此操作不可逆，确认清空全部历史记录` 方可解锁提交，后端再次强校验管理员权限、同源 `Origin`、复选框与确认语句。清空前先取消并排空在途合批/分诊任务，随后按外键安全顺序原子清空 12 张对话与分流业务表（含 `media_attachments`）、本地图片目录及 `relay-events.jsonl`；严格保留账号会话、白名单、标准模板与自学习词库、RAG 文档、模型配置、运行日志与服务探活历史，且不重置自增序列号以确保分流航图与桌面通知游标不卡死。
- **意见反馈单独导出成文档**：`GET /dashboard/feedback/export?format=md|csv`（要求管理员或 `view_workbench`，阻止跨站请求，响应 `Cache-Control: no-store`），导出全量 `feedback_records`（不受面板 20 条预览截断），严格剥离 `reader_id` 与 `account_id`；支持 Markdown 文档（`.md`）与带 UTF-8 BOM 且防表格公式注入的 `.csv`，入口位于「馆员工作台 · 意见反馈」面板及「服务总览 · 历史数据维护」面板。

## 8. 统一等待进度与结果反馈弹窗（`#dashboard-feedback-dialog`）

- **全站居中模态弹窗**：将原先隐蔽的页内 `.form-notice` 文本条与右下角小浮窗统一升级为阅览室风格原生 `<dialog id="dashboard-feedback-dialog">` 居中弹窗（由现有 CSP 哈希脚本 `NOTICE_TOAST_SCRIPT` 驱动并暴露 `window.__dashboardFeedback` API，被动轮询的读者来信/服务宕机/公告提醒仍沿用右下角 `#dashboard-notif-toasts`），全面覆盖**等待中**、**成功**、**提示/警告**与**失败/驳回**四类操作反馈。
- **耗时请求即时进度动画**：为全站耗时操作（`AI 终审并发布生效`、AI 生成模板草稿、RAG 向量索引重建/文档晋升/删除与上传、模型连通测试、服务探活、评测沙盒试跑/候选扫描/任务启动、微信消息与图片回复、历史数据恢复与清空）配置 `data-pending-immediate="1"` 与专属说明文案，提交瞬间即弹出含旋转指示环、流动进度条与 `已等待 X.X 秒` 实时计时的锁定弹窗并防重复提交（不提前禁用 `submitter` 保留按钮 `name/value`；超过 10 秒自动切换安抚提示；支持 `pageshow` bfcache 自动复位）；普通 POST 表单若响应超过 `220ms` 亦自动切出等待弹窗。
- **文件下载与弹窗 AJAX 闭环**：管理员「一键备份全部数据」（`data-download-submit="1"`）通过 `fetch` + `Blob` 下载并串联等待中与成功/失败弹窗；馆员对话历史弹窗内 AJAX 发信与客户端校验错误通过 `window.__dashboardFeedback` 叠加顶层弹窗提醒。
- **结构化明细与防刷新重弹**：`render_notice_html` 支持可选 `title` 与 `details` 列表；`AI 终审驳回` 直接在失败弹窗内展示驳回原因与修改建议（同时保留草稿卡片内 `audit-box` 便于对照修改），模型连通测试卡片与 RAG Markdown 校验框通过 `data-feedback-modal="1"` + `data-feedback-keep="1"` 同步弹窗提示并保留原卡片，后台评测任务完成/中断自动跳转并弹窗播报，同时通过 `history.replaceState` 清理 `result`/`msg`/`draft_id` 防止刷新重复弹窗。

## 9. 「阅览室」视觉规范与宋体子集

- **视觉定位**：暖纸色底 + 象牙白面板 + 书脊布面绿固定侧栏（`228px`，移动端折叠为吸顶条）+ 烫金品牌印记 + 1px 发丝线去噪 + 目录式下划线标签，支持白天/黑夜/系统三态主题。
- **样式与字体挂载**：样式位于 [docs/dashboard-demo/dashboard.css](dashboard-demo/dashboard.css)，自托管 **Noto Serif SC SemiBold** 静态 UI 文案子集（`Dashboard Serif`，SIL OFL 1.1）位于 `docs/dashboard-demo/fonts/`，由 `wechat-relay.service` 只读挂载至 `/srv/wechat-relay/`。动态读者文本强制使用无衬线字体，避免缺字混排。
- **新增标题文案后重建字体子集**：
  ```bash
  uv run --with fonttools --with brotli python docs/dashboard-demo/fonts/build_font_subset.py
  ```
- **截图回归工具**：
  ```bash
  uv run python docs/dashboard-demo/render_snapshots.py .tmp/snapshots
  docs/dashboard-demo/shoot.sh .tmp/snapshots 1440 900
  ```

## 10. 馆员问题反馈与管理员协同（`dashboard_staff_feedback.py`）

- **全员可达与零权限落页**：新增 `/dashboard/staff-feedback` 页面及 `staff_feedback_items` / `staff_feedback_attachments` 两张表（`SCHEMA_VERSION = 13`，独立于读者业务历史保留）。所有已登录馆员（包含零细分权限账号）侧栏均可见「问题反馈」入口，零权限馆员登录后默认跳转该页以便直接申请权限；管理员侧栏显示「馆员反馈」与待处理数量角标。
- **多模态反馈与浏览器内置录屏**：支持提交 `BUG 反馈` / `权限申请` / `功能建议` / `其他事项`，支持 `Ctrl+V` 粘贴截图、拖拽/选择图片（PNG/JPEG/GIF/WebP ≤ 10MB）、视频（MP4/WebM/MOV/MKV ≤ 50MB）与 PDF/UTF-8 日志文档（`.txt`/`.log`/`.md`/`.csv`/`.json` ≤ 10MB），单次最多 6 个附件（含最多 2 段视频，总计 ≤ 80MB），支持基于 `getDisplayMedia` + `MediaRecorder` 的网页一键录屏（最长 3 分钟 / 48MB）及 XHR 实时上传进度条。
- **播放、处理、通知与安全护栏**：附件由 `StaffFeedbackMediaStore` 以 `0700`/`0600` 托管，通过 `GET /dashboard/staff-feedback/attachments/{id}` 进行登录与归属权（仅提交者或管理员）校验，使用 `FileResponse` 支持视频 HTTP `206` Range 拖拽播放与安全 `Content-Disposition` 下载；`/dashboard/staff-feedback` 专属 CSP 启用 `img-src 'self' data: blob:` 与 `media-src 'self' blob:` 并校验脚本 SHA-256，提交带同源 CSRF、5 分钟 10 次限流与失败自动回滚磁盘；`GET /dashboard/notifications/poll` 实时向管理员推送新反馈提醒，向馆员推送管理员回复未读角标，全部操作记录 `system_logs` 审计日志（详见 [staff-feedback-plan.md](staff-feedback-plan.md)）。
