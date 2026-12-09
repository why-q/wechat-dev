# 图书馆 AI 客服：项目背景与演进记录

## 1. 业务背景与现状

本项目由汕头大学图书馆数字化建设方向主导，为微信服务号打造智能客服与馆员协同工作台，减少因读者不熟悉规章引发的重复咨询与投诉。

前期梳理了近一个月脱敏私信样本 [data/Questions.md](data/Questions.md)（86 条）。当前系统已全面落地并进入白名单灰度真机运行：涵盖「微信云托管极简转发 + 自建服务器全栈处理」、Filter 分流与即时抢占调度、Tier 1 别名/多协议决策路由、Tier 2 仅 `0.*` 语料 RAG 引用、三态工单与 72h 语义续聊、RBAC 多账号与面板直连回复、`1.*` 模板 AI 双审热重载、四层 RAG 文档库与索引热重载、多提供商 `models.json` 与并发限流、三层评测工作台、内置依赖健康监控、浏览器桌面通知及四级脱敏运行日志。

| 渠道 | 现状 | 本项目范围 |
|---|---|---|
| 公众号私信咨询/投诉 | 读者在服务号聊天框发私信 | 已接入云托管转发与自建后端，支持白名单灰度自动回复与面板直复 |
| 客服投诉独立渠道 | 接入方式尚未说明 | 业务目标之一，暂未开展技术对接 |
| 校长邮箱投诉 | 图书馆无访问权限 | 不在本次范围 |

注意：公众号入口不含文章底部评论，不使用第三方客服系统。

## 2. 语料边界与隐私红线

- **语料三分法**（静态基线在 [rag-poc/corpus/](rag-poc/corpus/)，运行期动态叠加层在 `/var/lib/private/wechat-relay/`）：
  - `1.*.md`（基线 3 份：`图书续借`、`图书预约`、`开馆时间`）：仅作 Tier 1 固定答案与 YAML 别名匹配，不入向量库。
  - `0.*.md`（基线 5 份：`咨询台`、`常见问题`、`服务项目`、`联系我们`、`规章制度`）：唯一进入 Tier 2 向量索引（`index_v2`）。
  - `9.*.md`（基线 3 份：`学科馆员`、`本馆简介`、`机构设置`）：背景资料，不纳入检索。
- **服务边界**：自动客服仅处理通用规章与公开自助指引；个人核查、投诉处置、对规定有异议等诉求一律生成馆员待办转人工（`0.*` 对静音舱、座位预约等新业务尚有语料缺口，见 [待办清单](docs/backlog.md)）。
- **隐私红线**：`inbound_events` 与 `relay-events.jsonl` 均以 `0600` 权限落盘并执行 7 天过期清理（保留明文回调记录供管理员热备份与 `/relay/events`、`/relay/send-test` 排障回放，仅限 `admin` Token 与管理员后台访问）；运行日志、监控与评测导出严禁泄露明文 OpenID、读者原文与凭据。

## 3. 运行与测试环境

- **部署架构**：自建服务器开发并推送至 GitHub（`master -> origin/main`）。微信云托管仅同步 [app.py](app.py)（配置 `WECHAT_FORWARD_URL` 与 `WECHAT_FORWARD_TOKEN` 两项变量）；业务服务与配置统一驻留自有服务器 `wechat-relay.service`、Nginx（`wechat-dev.997881.xyz`）、`/etc/wechat-relay.env`（`0600`）与 `/var/lib/private/wechat-relay/models.json`（`0600`）。
- **测试验证**：除自动化单测（`tests/`、`rag-poc/tests/`）与三层离线/在线评测外，通过正式服务号 + 白名单（静态 `SUPPORT_AUTO_REPLY_ALLOWLIST` 与口令动态入组）开展受控真机测试，非白名单读者保持全流程 `shadow` 记录。

## 4. 关键演进与决策记录

| 日期 | 里程碑与核心决策 | 详述文档 |
|---|---|---|
| 2026-11-25 | 验证微信 `getMsgList` 仅返回已回复消息，放弃拉取方案改为前向实时采集；确定分流蓝图与语料三分法。 | [architecture.md](docs/architecture.md) |
| 2026-11-26 | 跑通「云托管转发 -> 自建后端 -> 直连 `custom/send`」双向闭环；落地 Filter、SQLite WAL、默认即时抢占调度（替代 3s 强制等待）、Tier 1a/1b `/v1/systemone`、Tier 2 仅 `0.*` 引用与白名单灰度。 | [architecture.md](docs/architecture.md) |
| 2026-11-27 | 收敛云托管为 2 变量纯转发，配置集中至 `/etc/wechat-relay.env`；新增私信口令动态白名单；自建服务域名切至 `wechat-dev.997881.xyz`；上线服务端渲染 Dashboard 初版。 | [README.md](README.md) |
| 2026-11-28 | 接入内联 SVG 运营图表与 7 天留存清理；落地独立馆员 RBAC、48h 面板直连回复、工单三态流转（`open`/`replied`/`closed`）、三层语义工单续接与 `1.*` 模板 AI 双审热重载。 | [dashboard.md](docs/dashboard.md) |
| 2026-11-29 | 重构后台为固定侧边栏布局并补齐分诊审计纠偏闭环（误判标注与一键生成模板草稿）。 | [dashboard.md](docs/dashboard.md) |
| 2026-11-30 | 定稿「阅览室」视觉与自托管宋体子集；因微信文章接口覆盖受限，将采集切换为 Obsidian Web Clipper + 本地清洗并上线 `/dashboard/admin/rag` 四层资产管理与索引热重载；落地 60 题三层评测引擎与 `/dashboard/eval`；落地 `models.json` 多提供商主备链与 `/dashboard/admin/models`；上线 8 项内置依赖监控页与浏览器桌面通知。 | [dashboard.md](docs/dashboard.md)、[knowledge-sync.md](docs/knowledge-sync.md)、[evaluation.md](docs/evaluation.md)、[model-config.md](docs/model-config.md)、[observability.md](docs/observability.md) |
| 2026-12-01 | 完成全仓审计与多轮独立 Review 集中加固（Token 拆分、SSRF/防爆破、紧急求助「硬正则 + 语义路由」、72h 已结工单语义续聊、索引与并发修复）；上线四级脱敏运行日志页 `/dashboard/admin/logs` 及导出；落地提供商并发闸门、瞬态退避与精准错误码透出。 | [architecture.md](docs/architecture.md)、[observability.md](docs/observability.md)、[model-config.md](docs/model-config.md) |
| 2026-12-02 | 打通 `openai_responses` 协议并将模型配置彻底收口至 `models.json`（`build-index --models-config`）；开放馆员只读监控与服务宕机浏览器通知；拆分 `greeting` 问候与 `vague_complaint` 模糊抱怨路由；完成五处 Fallback 链路加固（出站重试补单、Tier 2 紧急出口、单候选退避、云托管三败兜底、崩溃建单补发）；精简整理全仓文档体系。 | [model-config.md](docs/model-config.md)、[architecture.md](docs/architecture.md) |
| 2026-12-03 | 落地反馈增强自学习词库闭环（`SCHEMA_VERSION = 8`、`learned_routing_rules`）：支持 `preset`/`greeting`/`vague_complaint`/`unknown`/`invalid` 全量覆盖、高置信度且 ≥2 独立读者自动热加载、低置信度入 `/dashboard/admin/learned-rules` 馆员批准/转锚定正则、分诊审计标误判自动熔断热卸载，并提供 `export-learned-rules` CLI 回写 `1.*.md` 别名与词库 JSON。 | [feedback-enhancement-plan.md](docs/feedback-enhancement-plan.md) |
| 2026-12-03 | 上线独立侧边栏页签「分流航图」（`/dashboard/flow` + `GET /dashboard/flow/feed`，馆员与管理员均可见）：以机场航空航图与双行详述矢量航机实时可视化微信消息经前置过滤、合批调度、Tier 1a/1b 与 Tier 2 分流至 7 大处理方法的全过程，支持 `0.25×`–`4×` 飞行速度实时调节、在途盘旋、原地消息完整详情检视（不跨 Tab 跳转）、节点筛选与 7 航路模拟试飞。 | [dashboard.md](docs/dashboard.md) |
| 2026-12-03 | 上线管理员历史数据维护与意见反馈独立导出：在 `/dashboard/admin` 新增一键 ZIP 在线热备份（`POST /dashboard/admin/history/backup`）、备份导入恢复（`POST /dashboard/admin/history/restore`，支持 `.zip`/`.sqlite`，防 Zip Bomb/路径穿越、单事务回滚、自动归档未完结批次防重复发信、可选恢复白名单/草稿/自学习词库并热重载）与带二次确认 + 强制确认语句门控的一键清空业务历史（`POST /dashboard/admin/history/clear`，清空 11 张业务表与 `relay-events.jsonl`，保留账号/白名单/模板词库/RAG/模型/日志/探活且保持自增序列单调不卡游标）；新增 `GET /dashboard/feedback/export` 支持全量脱敏意见反馈导出为 Markdown 文档与防公式注入 CSV（馆员工作台与服务总览均可用）。 | [dashboard.md](docs/dashboard.md) |
| 2026-12-03 | 完成 5 轮多 Agent 质量闭环并收敛至 0 Critical/High（修复动态预设编辑锁与回滚、云托管 2 变量维护兜底、自学习预设收件箱/shadow 放行、航图 `trigger_ref_id` 串号、宕机通知分页、词库导出权限与别名冲突、灰度口令脱敏）；确认保留 `relay-events.jsonl` 7 天 `0600` 明文回调记录以兼容 `/relay/events`、`/relay/send-test` 与管理员备份回放，同步收口隐私口径文档。 | [README.md](README.md)、[dashboard.md](docs/dashboard.md) |
| 2026-12-03 | 扩展评测基准至 68 道静态题，并新增覆盖当前公开 `0.*` 语料的 43 道动态补充题。CLI 与 `/dashboard/eval` 共用编译器；动态题须通过当前来源、章节和声明事实校验，且仅在证据有效时替换对应缺口题；馆员审核题保留基于当前出处的判分同义项。实库只读验证默认集为 109 题（54 dev / 55 holdout）。 | [evaluation.md](docs/evaluation.md) |
| 2026-12-03 | Tier 2（RAG）自动命中回复也可触发 `1.*` 模板沉淀扫描：扫描逻辑下沉为共享 `maybe_scan_preset_draft`（`preset_workflow.py`），馆员回复路由与 RAG 回复路径复用；新增按 `normalize_alias_text` 归一化问题的去重与 `｜来源：RAG 自动命中` 来源标注，草稿仍为 `draft` 待双审发布。默认关闭，需开启 `SUPPORT_RAG_PRESET_SCAN_ENABLED` 才启用，避免无人值守时扩大 LLM 花费与审核队列噪声。 | [architecture.md](docs/architecture.md) |
| 2026-12-04 | 上线浏览器通知三级提醒频率设置（`L1 全部` / `L2 人工`[默认] / `L3 紧急`）：扩展 `GET /dashboard/notifications/poll` 支持按需 `after_inbound_id` 增量拉取去噪脱敏的读者来信流（剔除微信菜单 `event` 并脱敏灰度入组口令），侧边栏通知条内嵌三级分段切换器并按浏览器 `localStorage` 跨标签同步；`L1` 自动对同轮询工单去重并直达 `#inbox-{seq}`，`L3` 仅弹紧急求助与服务宕机告警且保持角标与工作台静默刷新，放宽等级时自动重锚游标防止回放历史消息。 | [dashboard.md](docs/dashboard.md) |
| 2026-12-05 | 上线公告板功能与馆员浮窗阅读体验（`announcements` + `announcement_reads` 表、`/dashboard/announcements`、`/dashboard/announcements/feed`、`/dashboard/announcements/read`）：管理员在侧边栏「公告板」页发布、置顶/取消置顶、删除及编辑后「保存并重新发送」（分配单调 `publish_seq`、递增发送次数并重亮未读红点与推送提醒）或「仅保存修改」，全部写操作校验同源 CSRF 并入 `system_logs` 审计日志；馆员侧不设独立页面，改以右上角提醒图标 + 未读红点展示，点击唤起原生 `<dialog>` 滚动列表浮窗（置顶优先 + 按日期倒序，打开即标已读并跨标签消红点），且登录时默认自动弹出公告浮窗阅读。 | [dashboard.md](docs/dashboard.md)、[announcements-plan.md](docs/announcements-plan.md) |
| 2026-12-05 | 上线多模态消息处理闭环（`SCHEMA_VERSION = 10`、`media_attachments`、`support_backend/media.py`）：1) 过滤微信表情包降级占位文本（`[收到不支持的消息类型，暂无法显示]` / `【…】` / 英文变体）及组合 Emoji，彻底消除误触无关模板并在后台友好展示；2) 取消链接一刀切屏蔽，后端直接从转发 `raw_body` 解析公众号文章/网页卡片 `Title`/`Description`/`Url`（云托管零改动），支持 `SUPPORT_CONTEXT_MEDIA_WINDOW_SECONDS`（默认 `180s`）内先发链接后打字自动拼入分诊上下文及活跃批次/澄清/工单直并；3) 落地不走 AI 的馆员图片收发闭环（方案 A：孤立图片静默入收件箱并待关联，活跃工单发图直加并翻回 `open`，先图后字转人工自动挂单），本地 `0700`/`0600` 托管 + 鉴权 `GET /dashboard/media/{id}` 缩略图与大图预览，支持工作台/弹窗单次多选或连续 `Ctrl+V` 粘贴最多 5 张图（按 `文字 + 图片数` 实时提示「本次将消耗 N 条额度」并校验剩余额度 ≥ N，Nginx 路由放宽至 `52m` / `60s`），同步纳入 7 天过期删盘、一键清空及管理员 ZIP 备份可选打包/还原本地图片。 | [multimodal-messaging-plan.md](docs/multimodal-messaging-plan.md)、[architecture.md](docs/architecture.md)、[dashboard.md](docs/dashboard.md) |
| 2026-12-05 | 馆员工作台与读者私信新增「忽略（无需回复）」及一键撤销/恢复操作（`SCHEMA_VERSION = 11`，`inbound_events.ignored_at_epoch`/`ignored_by` 与 `staff_cases.status='ignored'`，暂不引入 RSI 自学习循环）：待办普通工单支持一键忽略、紧急工单需二次勾选确认，私信与关联工单状态双向同步；已忽略记录彻底退出 72h 语义续聊重开、待办通知、今日入队/已结/响应耗时统计与在线评测候选导出，在「隐藏智能客服已回复」下默认隐藏，并可在「全部工单」/「全部私信」随时撤销恢复。 | [dashboard.md](docs/dashboard.md) |
| 2026-12-05 | 上线全站统一等待进度与成功/警告/失败居中弹窗（`#dashboard-feedback-dialog`、`NOTICE_TOAST_SCRIPT`、`window.__dashboardFeedback`）：点击 `AI 终审并发布生效`、模板草稿生成、RAG 重建索引/晋升、模型连通测试、服务探活、沙盒试跑、微信回复/发图、历史恢复/清空等耗时请求立即弹出含动画进度条与实时等待计时的居中 `<dialog>` 弹窗（常规 POST 超 `220ms` 亦自动弹出，备份下载走 `fetch`+`Blob` 串联等待与完成弹窗，且防重复提交并兼容 bfcache）；全部页面操作结果（含 `dashboard_learned.py` 统一改用 `render_notice_html`、`AI 终审驳回` 携带驳回理由与建议明细、模型连通测试卡片、RAG Markdown 校验、评测完成/沙盒异常及历史弹窗内发信）均以醒目居中弹窗呈现，弹窗展示后清理瞬态 `result`/`msg`/`draft_id` URL 参数防刷新重弹。 | [dashboard.md](docs/dashboard.md) |
| 2026-12-08 | 完成硬编码资产全量迁移至动态 Markdown 体系（`assets_migration.py`、`templates.py`、`filter_rules.py`、`prompts.py`、`policies.py`、`data/seed-assets/`）：采用「单一可写运行时根目录 + 首次幂等 Seed 迁移（`.seed-state.json`）」统一托管 6 类资产——`0.`/`9.` 语料、`1.` 卡片、10 个系统固定回复模板、8 组前置过滤/续接规则、8 个系统 LLM 提示词（含 Tier 1b 决策结构/Chat 包装、Tier 2 RAG 合成、澄清、模板生成/自审/双审、评测语义裁判）与 4 类业务策略规则（自学习准入护栏、脱敏与公有联络保留、文章清洗规则、站点品牌与长文出处格式）；`/dashboard/admin/rag` 升级为 9 页签「知识与规则」资产库（支持在线编辑、新建/删改、系统必需槽位禁删保护与一键恢复默认、过滤规则 ReDoS 校验/实时试测与高危回归门控、Prompt 占位符校验、站点品牌热生效、多 `.md`/`.zip` 导入导出）；同步接入 `/dashboard/presets`、`/dashboard/eval`、`ServiceMonitor`、历史备份/恢复（`include_assets`/`restore_assets`）与 `migrate-assets`/`export-assets` CLI。 | [dynamic-markdown-assets-plan.md](docs/dynamic-markdown-assets-plan.md)、[knowledge-sync.md](docs/knowledge-sync.md)、[architecture.md](docs/architecture.md)、[dashboard.md](docs/dashboard.md) |
| 2026-12-08 | 新增 Tier 1b `feedback` 语义路由（识别非显式关键词的口语改进建议/表扬并入 `feedback_records` 与回执）、全量分级 `route_confidence` 门控（`greeting`/`vague_complaint`/`unknown` `>=0.65`、`feedback` `>=0.60`、`public_qa` 预设双门控 `>=0.60/0.65`、`clarify` `>=0.40`、`emergency` `>=0.35` 降级普通待办；同步修复非预设路径 `decision_confidence` 错录 `preset_ans.confidence` 的偏差），并打通分诊审计与私信流纠偏/沉淀闭环（扩展 `triage_feedback` 路由枚举、一键「转入意见反馈」含可选补发回执、一键「转人工工单」、私信快捷模板填入、2–18 字短句受护栏一键沉淀为 `learned_routing_rules` 触发词，以及 `triage_feedback` 自动接入 `eval_export` 评测候选池）。 | [architecture.md](docs/architecture.md)、[dashboard.md](docs/dashboard.md) |
| 2026-12-09 | 上线馆员向管理员反馈协同页面（`SCHEMA_VERSION = 13`、`staff_feedback_items`、`staff_feedback_attachments`、`StaffFeedbackMediaStore`、`/dashboard/staff-feedback`）：面向所有已登录馆员（含零细分权限账号，并作为零权限默认落页）提供 BUG 反馈、权限申请、功能建议与其他事项提交，支持文字、截图粘贴/上传、MP4/WebM/MOV/MKV 视频与 PDF/日志附件、浏览器内置 `getDisplayMedia` + `MediaRecorder` 录屏演示流程及 XHR 实时上传进度；管理员端支持状态与类型筛选、视频 HTTP `206` Range 内嵌播放、图片灯箱、权限申请快捷跳转账号页、处理回复、实时桌面/角标通知与两步删除（馆员可撤回 `open` 反馈），独立于读者业务历史保留。 | [staff-feedback-plan.md](docs/staff-feedback-plan.md)、[dashboard.md](docs/dashboard.md) |

## 参考资料

- [微信消息与事件推送介绍](https://developers.weixin.qq.com/doc/subscription/guide/dev/push/)
- [微信接收事件推送](https://developers.weixin.qq.com/doc/subscription/guide/product/message/Receiving_event_pushes.html)
- [微信发送客服消息 API](https://developers.weixin.qq.com/doc/service/api/customer/message/api_sendcustommessage)
