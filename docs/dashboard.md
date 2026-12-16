# 管理后台、权限体系与前端规范

后台路由位于 `/dashboard/*`，采用自建后端纯服务端渲染（零前端框架、严苛 SHA-256 CSP、仅允许 HTTPS 公开源、响应 `Cache-Control: no-store`）。

## 1. 认证与细粒度 RBAC

- **登录与安全护栏**：`/dashboard/login` 下发 `HttpOnly; Secure; SameSite=Lax` Session Cookie 并兼容 `Authorization: Basic`；环境变量 `SUPPORT_DASHBOARD_ADMIN_PASSWORD` 保留为兜底超级管理员。PBKDF2-HMAC-SHA256 在线程与存储锁外校验，含哑哈希防用户名枚举与 IP/账号 LRU 限流；所有写表单校验同源 `Origin`。
- **独立馆员账号（`/dashboard/admin/users`）**：管理员可增删改账号、启停与重置密码，按需勾选 5 项权限：
  列表每个账号占一行。点击整行或「编辑」打开账号详情，在弹窗中保存权限与状态、重置密码或删除账号。点击列表右上角「新建账号」打开创建表单。关闭弹窗会丢弃未提交的修改。
  删除需二次确认，立即撤销会话和登录凭据；历史记录及操作人保留，删除的用户名不可重用。当前登录管理员不能删除自身；无环境变量兜底管理员时，不能删除最后一个启用的管理员。
  - `view_workbench`：访问馆员工作台、分流航图与只读服务监控页
  - `reply_reader`：通过面板直连 `custom/send` 回复读者
  - `close_case`：手工结案、忽略/恢复工单及私信，以及私信转反馈/转人工
  - `draft_preset`：创建/编辑 `1.*` 模板草稿
  - `review_preset`：审核并热发布 `1.*` 模板，管理自学习词库
- **自助修改密码（`/dashboard/account/password`）**：所有已登录数据库账号（不限细分权限位）均可在侧栏底部「修改密码」校验旧密码后改密；含 5 次/5 分钟独立限流、CAS 防并发覆盖与 `auth.password_changed` 审计，改密后立即清空该账号全量会话并跳转登录页。环境变量兜底账号仍由 `/etc/wechat-relay.env` 托管。
- **部门范围与存量账号**：部门独立于管理员/馆员角色及五项操作权限。旧数据库馆员账号可在账号页直接分配部门；环境变量共用馆员账号不能在账号页分配，管理员须新建独立馆员账号并明确分配部门。未分配账号按工作台权限查看私信和读者附件，不可管理工单。管理员保留全局访问。
- 所有回复、结案、草稿与审核动作均记录 `operator_username`。

## 2. 馆员工作台、工单流转与纠偏闭环（`/dashboard/librarian`）

- **可见范围**：有「查看工作台」权限的馆员均可查看读者私信、对话历史、读者附件、意见反馈和分流航图，包括未分配部门的馆员。私信列表和对话历史共享承办部门与工单状态。工单编号、内部备注、结案说明、流转和工单通知仅当前承办部门和管理员可见。持有「回复读者」权限可回复已转派的私信；跨部门回复只发送私信，不改变工单状态或内部对话。
- **转派与退回**：流通部可在私信或工单中点「转到其他部门」。已有工单转派只改变承办部门；未建单的私信关联原消息创建工单，不复制对话。其他部门如需退回流通部再分配，点「退回流通部」并填写必填的内部理由；不能横转。退回不是工单已处理或结案后的必经操作。流转记录保存前后部门、时间、操作人和理由，工单状态与原对话保持不变。
- 跨部门查看读者历史时，只能看到其他部门已确认发出的工单回复。发送中、发送失败或结果未确认的工单回复和对应附件仅对当前承办部门及管理员可见。
- **部门草稿范围**：保留原有 `draft_preset` 权限。馆员可从本部门工单生成草稿；全局草稿管理仅流通部和管理员可见。公共模板不按部门隔离。
- **校区澄清草稿**：采用并发送关联工单的校区追问会更新工单的询问记录。只有承办部门中有回复权限的馆员和管理员可以发送。工单转派后，其他部门仍可回复普通私信。

- **工单四态与忽略**：
  - `open`：待回复（默认视图仅展示未结案，支持切换「全部工单」）。
  - `replied`：馆员已回复、等待读者反馈（脱离待办；同主题追问翻回 `open`，致谢或 24h 无追问自动结案为 `auto:reader_ack` / `auto:timeout`）。
  - `closed`：已结案（72h 内同主题追问可语义识别自动重开）。
  - `ignored`：已忽略（针对广告或误放行消息，通过 `POST /dashboard/librarian/{cases/{case_id},inbox/{event_seq}}/ignore` 标记，需 `close_case`；在「操作」里选择忽略，紧急工单还需勾选确认）。忽略后退出待办、统计、评测候选与 72h 续聊，并在「隐藏智能客服已回复」与「隐藏已回复」下隐藏；可在「全部工单」/「全部私信」随时恢复，直接回复也会自动撤销忽略。
- **面板直连回复与多图/看图**：
  - 普通待办、紧急工单、已处理或已结案工单和读者私信都可点消息或「回复」打开对话历史。回复区可填入常用模板，编辑后再发送。结案、忽略、转派、恢复等功能按权限显示在「操作」菜单里。馆员回复不受自动回复灰度白名单限制。
  - 支持纯文字、单次多图（选图或连续 `Ctrl+V` 粘贴截图；PNG/JPG/GIF，单张 ≤ 10MB、单次最多 5 张）及图文同发；前端按 `文字数 + 图片数` 实时提示总消耗条数，后端校验剩余 48h/5 条额度后顺序发出（Nginx 对 `/dashboard/librarian/(cases|inbox)/` 放宽至 `52m` / `60s`）。
  - 转发链接展示为安全卡片；入站/出站图片经鉴权接口 `GET /dashboard/media/{attachment_id}`（符合 `img-src 'self' data:` CSP）缩略图与大图预览；纯图回复不触发模板草稿扫描。
- **影子回复采用、快捷模板与纠偏**：
  - 私信流中智能客服回复默认折叠，点击「智能客服已回复」或「智能客服已回复·转人工」状态标签可查看实发记录；未成功发送的回复或 `shadow` 草稿点击「智能客服发送失败」或「智能客服参考草稿」查看，混合记录可能显示「智能客服回复记录」。`shadow` 回复在有 `reply_reader` 权限且处于 48h 额度内时，支持「采用并发送」（`<details>` 两步确认 + `POST /dashboard/librarian/inbox/{event_seq}/shadow/{reply_id}/send`，防重发，成功后晋升为 `sent`）与「填入回复框」。点「填入回复框」会在对话历史里打开草稿供馆员修改，不会自动发送。
  - 私信文本支持一键「转入反馈」（`/inbox/{event_seq}/to-feedback`，48h 内可选同步补发回执）与「转人工工单」（`/inbox/{event_seq}/to-staff`）。
  - 管理员「最近分诊路由审计」（`/dashboard/admin`）支持 `triage_feedback` 误判标注（含 `feedback`/`vague_complaint`/`greeting`/`unknown`）、一键转反馈/补建工单、私信直达锚点，以及将 2-18 字短句经安全护栏校验后直接「沉淀为快捷触发词」（`/dashboard/admin/triage/{run_id}/learn-rule`）；标注记录同步流入在线评测候选池。
- **自动模板草稿扫描**：馆员每次文字回复后，后台异步调用 `preset_workflow` 提取公共知识生成待审 `1.*` 草稿。

## 3. `1.*` 标准模板双审与自学习词库（`/dashboard/presets`）

- **模板草稿生成与双审热重载**：支持新建（`create`）或并入已有同类模板（`merge` 展示 Diff）。发布前依次通过确定性护栏（别名冲突、单字泛化词、隐私/个案措辞）与独立 AI 终审，以 `asyncio.Lock` 与乐观锁防并发覆盖；通过后原子写入 `SUPPORT_DYNAMIC_PRESETS_DIR` 并即刻热刷新运行态。
- **修改补充说明（`revision_note`）**：编辑待审草稿可填最多 1000 字的「修改补充说明」，保存与终审时作为 `editor_revision_note` 传给 AI 终审说明口径变更或删改原因，防止因前后差异反复驳回；该说明不写入对外 `1.*.md`，也不豁免正文隐私与安全红线，并在已发布/已驳回页签保留审计。
- **自学习词库管理（`/dashboard/admin/learned-rules` → 重定向至 `/dashboard/presets?tab=active|learned`）**：支持按目标模板或规则流查看候选池、已生效规则、已停用与已拉黑规则，人工一键批准/拉黑/停用、手工新增精确词或全句锚定正则（`^...$`，审批前强制跑确定性评测回归门控）；自学习词条及状态保存在 SQLite，运行时直接加载已生效规则参与路由；模板 Markdown `aliases` 与自学习词库保持独立，不做规则回写。
- 其他 6 类动态 Markdown 资产管理见 [知识与规则资产库](knowledge-assets.md)（`/dashboard/admin/rag`）。

编辑模板草稿时，如果其他人已保存或处理该草稿，系统会中止本次操作。请刷新页面，核对最新内容再提交。

## 4. 浏览器桌面通知与分级提醒（`notifications.py`）

桌面通知不展示读者原文或工单摘要。登录工作台后可在站内提醒中查看预览。新公告和馆员反馈更新在 L1、L2 弹窗，L3 仍会更新站内未读数。

- **增量轮询**：`GET /dashboard/notifications/poll`（管理员或 `view_workbench`，脱敏且遮蔽灰度入组口令）跟踪读者来信（`after_inbound_id`，仅 `L1` 请求）、人工工单待办（`after_id`）、服务宕机无备选告警（`after_monitor_id`）、公告（`after_announcement_seq`）及馆员反馈（`after_staff_feedback_id`）。来信提醒和工单待办按当前承办部门分发。未关联工单的来信归流通部提醒，管理员接收全量。
- **三级提醒频率**（侧栏常驻切换，`localStorage` 跨标签同步）：
  - `L1 全部`：提醒当前承办部门及管理员收到的真实读者来信，同一轮询里的工单提醒去重。未建单来信的提醒直达读者私信。
  - `L2 人工`（默认）：提醒智能客服兜底、人工跟进、读者追问、紧急求助和服务宕机。
  - `L3 紧急`：仅紧急求助与服务宕机弹窗，普通待办静默更新角标与工作台列表。
- 放宽提醒等级时自动重锚游标防补弹历史消息；`Notification` API 不可用或被拒时降级页内 Toast 与侧栏角标。

## 5. 实时消息分流航图（`/dashboard/flow`）

- 管理员与拥有 `view_workbench` 权限的馆员可用，配套脱敏接口 `GET /dashboard/flow/feed`（2.5 秒双游标 `after_seq` + `after_run_id` 增量轮询）。
- 以 5 个空域扇区、6 个中继节点（`微信入站` → `前置过滤` → `合批调度` → `Tier 1a` → `Tier 1b` → `Tier 2`）与 7 个处理闸口实时展示分流轨迹；支持在途盘旋、`0.25×-4×` 变速、点击节点筛选、原地展开读者原文与完整分流详情、重放最近与 7 航路模拟试飞（不写库）。

## 6. 公告板（`dashboard_announcements.py`）

- **管理员（`/dashboard/announcements`）**：点击「发布新公告」打开表单；列表默认只显示摘要，展开后可置顶/取消置顶、打开编辑弹窗或两步删除。编辑可选「保存并重新发送」（递增 `publish_seq` 与 `send_count` 并重亮红点）或「仅保存修改」（静默更新）；写操作校验 CSRF 并记入 `system_logs`。
- **馆员**：侧栏不设独立页面（直访跳转默认工作台并弹出 `?announcements=open`）；工作区右上角常驻公告图标与未读红点，登录及每日首次进入若存在公告默认弹出 `<dialog>` 滚动列表（置顶优先 + 日期倒序），打开后自动调用 `POST /dashboard/announcements/read` 标已读并跨标签消红点；在线新/重发公告经轮询实时弹窗定位。

## 7. 历史数据维护、备份与反馈导出

清空历史前，请确认备份已经下载。数据库超过 256 MiB、中继日志超过 64 MiB、单个知识或规则文件（含题库）超过 512 KiB、资产合计超过 16 MiB，或压缩包加上传表单超过 64 MiB 时，在线备份会报错。请先另行完整备份。若勾选了咨询图片，下载后请查看漏存数量。超限、文件不可读或备份期间历史被清空或恢复，都可能导致图片未打包。

如果下载提示「图片完整性待核对」，请先检查压缩包中 `backup-manifest.json` 的 `media_omitted_count` 和 `media/` 目录。确认所需图片都已留存后再清空历史。

恢复时，勾选资产会让各类资料回到备份时的状态，包括当时已清空的目录。旧备份若标明漏存了资产，只能取消勾选资产后恢复历史。

- **一键热备份（仅管理员，`POST /dashboard/admin/history/backup`）**：通过 `sqlite3.Connection.backup` 原子打包 `support.sqlite`、`backup-manifest.json` 与 `relay-events.jsonl` 为 ZIP；支持勾选 `include_media=yes` 打包本地图片与 `include_assets=yes` 打包全部 7 类运行期资产（含 6 类 Markdown 资产与统一评测题库 `eval/cases.jsonl`）。
  - 此页面用于恢复读者历史。附件选项只包含读者和馆员在咨询中发送的图片。整机迁移请按[离线归档流程](observability.md#容量预警与离线归档)复制完整状态目录，包括馆员反馈附件目录 `staff-feedback-media/`。反馈附件另设目录时需一同复制。
- **导入恢复（仅管理员，`POST /dashboard/admin/history/restore`）**：支持 `.zip` 或 `.sqlite`，上传上限 `64 MiB`。恢复会替换 13 张读者业务表的数据，备份未包含的咨询图片将不再可用。只有备份含 `relay-events.jsonl` 时才替换中继日志。原未完结合批自动归档，账号、会话、运行日志、探活与馆员反馈保留。
  - 勾选恢复配置还会覆盖自动回复白名单及退出记录、模板草稿、内置模板修改、自学习词库、公告和已读状态。7 类资产另行勾选，恢复后重新加载。
  - 清空和恢复都会先等正在发送的馆员回复结束。维护期间提交的旧回复不会自动补发，请刷新后核对工单。恢复若被中断，重启时会按数据库提交结果处理暂存的中继日志、咨询图片和勾选恢复的资产。
  - 导入后，系统会取消备份中尚未发送的回复。备份时正在发送的回复会显示为送达未确认，请先到微信后台核对。若页面提示部分图片仍在暂存，馆员仍可查看这些图片。服务下次启动时会重试发布。
  - 恢复语料后，系统在后台重建检索索引。新索引加载前，检索结果可能仍来自旧语料。重建中断后，服务下次启动时会继续处理。
- **一键清空历史（仅管理员，`POST /dashboard/admin/history/clear`）**：需二次确认并完整输入确认语句 `我明白此操作不可逆，确认清空全部历史记录`；排空在途任务后清空 13 张读者业务表、读者图片与 `relay-events.jsonl`，严格保留账号、配置规则、资产库、日志、探活与馆员反馈且不重置自增序列。
  - 清空过程中若服务中断，重启时会恢复尚未提交清空的图片和中继日志。若页面提示历史已清空但旧文件仍在隔离区，点击「仅清理上次残留」。此操作不会清空新消息、移除新图片或中断当前回复。
- **意见反馈导出（`GET /dashboard/feedback/export?format=md|csv`）**：管理员或 `view_workbench` 可用，全量导出脱敏后的 `feedback_records`（支持 `.md` 与带 UTF-8 BOM 防公式注入的 `.csv`）。

## 8. 统一等待进度与结果反馈弹窗（`#dashboard-feedback-dialog`）

- 全站同步/耗时操作反馈统一收口至原生居中 `<dialog id="dashboard-feedback-dialog">`（由 `NOTICE_TOAST_SCRIPT` / `window.__dashboardFeedback` 驱动；后台被动推送仍使用右下角 `#dashboard-notif-toasts`）。
- 耗时操作配置 `data-pending-immediate="1"`，提交瞬间弹出含进度条与实时等待计时的锁定弹窗防重复提交（兼容 bfcache）；普通 POST 超 `220ms` 自动切出等待弹窗；备份下载走 `fetch` + `Blob` 串联等待与完成弹窗；结果展示后通过 `history.replaceState` 清理瞬态 URL 参数防刷新重弹，并支持 AI 终审驳回明细弹窗。

## 9. 馆员问题反馈与管理员协同（`/dashboard/staff-feedback`）

- **全员可达与零权限落页**：所有已登录馆员均可见「问题反馈」入口，零细分权限账号登录后默认落地该页以便直接发起权限申请；管理员侧栏显示「馆员反馈」与待处理数角标。
- **多模态反馈与网页录屏**：支持 `BUG 反馈` / `权限申请` / `功能建议` / `其他事项`，支持 `Ctrl+V` 贴图、拖拽/选择图片（PNG/JPEG/GIF/WebP ≤ 10MB）、视频（MP4/WebM/MOV/MKV ≤ 50MB）与 PDF/UTF-8 文本日志（`.txt`/`.log`/`.md`/`.csv`/`.json` ≤ 10MB），单次最多 6 个附件（最多 2 段视频，总计 ≤ 80MB），并内置 `getDisplayMedia` + `MediaRecorder` 网页录屏（最长 3 分钟 / 48MB）与 XHR 实时上传进度条。
- **收起与展开**：每条反馈默认一行，显示状态和标题。管理员在宽屏上还能直接看到类型、提交人和提交时间。点击展开可查看完整标题、提交信息、正文、附件与处理记录。馆员通过「提交反馈」弹窗填写，管理员通过「处理与回复」弹窗更新状态和回复。管理员不再提供「代录 / 测试提交」，历史记录保持不变。
- 示例 Nginx 配置允许两次馆员反馈同时提交。如收到 HTTP 429，请稍后重试。
- **处理、流式播放与安全隔离**：本地附件由 `StaffFeedbackMediaStore`（`SUPPORT_STAFF_FEEDBACK_MEDIA_DIR`，`0700`/`0600`）托管；`GET /dashboard/staff-feedback/attachments/{id}` 严格校验提交者或管理员归属并支持视频 HTTP `206` Range 拖拽播放；专属 CSP 启用 `blob:` 媒体预览；提交含 5 分钟 10 次限流与失败删盘回滚，Nginx 对提交放宽至 `86m`/`120s`；馆员可撤回 `open` 反馈，管理员可筛选状态（`open`/`in_progress`/`resolved`/`closed`）、快捷跳转 `/dashboard/admin/users`、填写回复并两步删除，数据独立于读者业务历史保留。

## 10. 「阅览室」视觉规范与宋体子集

- **视觉定位**：暖纸色底 + 象牙白面板 + 书脊布面绿固定侧栏（`236px`，移动端折叠为吸顶条）+ 烫金品牌印记 + 1px 发丝线去噪 + 目录式下划线标签，支持白天/黑夜/系统三态主题。
- **后台运行时样式与字体**：服务端后台加载 [dashboard.css](dashboard-demo/dashboard.css) 与 `fonts/` 中自托管的 **Noto Serif SC SemiBold** 静态 UI 文案子集（`Dashboard Serif`，SIL OFL 1.1）。`wechat-relay.service` 将两者只读挂载到 `/srv/wechat-relay/`，后台通过 `/dashboard/static/dashboard.css` 和 `/dashboard/static/fonts/{name}` 提供。动态读者文本强制使用无衬线字体，避免缺字混排。
- **静态演示页范围**：`index.html` 与 `librarian.html` 标注快照 `2026-11-27 16:20`，`eval.html` 是带示例数据的 DEMO，页面数据标记为 `2026-11-30`。这些 HTML 页面各自内嵌样式，不是服务端渲染后台，也不会随后台界面自动更新。仓库 Nginx 示例配置将 `/demo/` 单独映射到 `/var/www/wechat-dashboard-demo/`；只在需要维护静态演示时同步 HTML。后台实际使用 `dashboard.css` 和 `fonts/`，这两项需与当前界面保持一致。
- 更新 `eval.html` 的内联脚本时，一并更新 Nginx `/demo/` 的 `script-src` SHA-256 校验值。该页只演示本地交互，浏览器禁止表单外发。
- **维护命令**：
  ```bash
  # 新增标题文案后重建字体子集
  uv run --with fonttools --with brotli python docs/dashboard-demo/fonts/build_font_subset.py

  # 渲染静态快照与无头浏览器截图回归
  uv run python docs/dashboard-demo/render_snapshots.py .tmp/snapshots
  docs/dashboard-demo/shoot.sh .tmp/snapshots 1440 900
  ```
