# 图书馆 AI 客服：项目背景与演进记录

## 1. 业务背景与现状

新部署将微信回调写入凭据和中继管理凭据分开。远程回调与转发使用 HTTPS。桌面通知可能显示在锁屏上，因此读者原文与工单摘要只在已登录的工作台展示。

云托管使用无签名推送时，先将入口限制为微信托管网关专用，再显式设置 `WECHAT_CLOUD_PUSH_ENABLED=true`。仅配置转发地址和转发令牌不会启用无签名推送。公网回调应设置 `WECHAT_TOKEN`，服务会优先校验签名。

本项目由汕头大学图书馆数字化建设方向主导，为微信服务号打造智能客服与馆员协同工作台，减少因读者不熟悉规章引发的重复咨询与投诉。

前期梳理了近一个月脱敏私信样本 [data/Questions.md](data/Questions.md)（86 条）。仓库代码覆盖微信云托管转发、自建消息处理、RAG、工单协同与管理后台。本文保留项目背景与演进记录；历史表中的「上线」「真机测试」只表示当时记录的状态，不能证明当前生产服务、灰度名单或云托管配置仍在运行。

| 渠道 | 现状 | 本项目范围 |
|---|---|---|
| 公众号私信咨询/投诉 | 读者在服务号聊天框发私信 | 已接入云托管转发与自建后端，支持白名单灰度自动回复与面板直复 |
| 客服投诉独立渠道 | 接入方式尚未说明 | 业务目标之一，暂未开展技术对接 |
| 校长邮箱投诉 | 图书馆无访问权限 | 不在本次范围 |

注意：公众号入口不含文章底部评论，不使用第三方客服系统。

## 2. 语料边界与隐私红线

- **语料三分法与单一可写运行根目录**（静态仓库 [rag-poc/corpus/](rag-poc/corpus/) 与 [data/seed-assets/](data/seed-assets/) 仅作只读初始种子，首次幂等迁入 `/var/lib/private/wechat-relay/` 后由运行时目录统一读写）：
  - `1.*.md`（基线 3 份：`图书续借`、`图书预约`、`开馆时间`）：仅作 Tier 1 固定答案与 YAML 别名匹配，不入向量库。
  - `0.*.md`（基线 5 份：`咨询台`、`常见问题`、`服务项目`、`联系我们`、`规章制度`）：唯一进入 Tier 2 向量索引（`index_v2`）。
  - `9.*.md`（基线 3 份：`学科馆员`、`本馆简介`、`机构设置`）：背景资料，不纳入检索。
- **服务边界**：自动客服仅处理通用规章与公开自助指引；个人核查、投诉处置、对规定有异议等诉求一律生成馆员待办转人工（`0.*` 对储物柜、饮水机、密集书库、座位预约等业务尚有语料缺口，见 [待办清单](docs/backlog.md)）。
- **隐私红线**：`inbound_events`、读者图片元数据与文件，以及 `relay-events.jsonl` 默认不设自动过期，只有管理员手动清空历史时才删除，旧库与恢复后的记录也按此规则保留。数据库、回调日志和媒体文件均受限权限保护；`/relay/events` 与 `/relay/send-test` 仅限管理员 Token 访问。运行日志、监控与评测导出不得含明文 OpenID、读者原文或凭据。

## 3. 运行与测试环境

- **仓库部署配置与历史推送路径**：仓库提供 `wechat-relay.service`、Nginx 与 [环境变量模板](deploy/wechat-relay.env.example)。服务单元通过绝对 `BindReadOnlyPaths` 挂载代码，部署前需按服务器 checkout 路径核对；云托管入口为 [app.py](app.py)，配置 `WECHAT_FORWARD_URL` 与 `WECHAT_FORWARD_TOKEN`。历史记录曾使用 `master -> origin/main` 推送路径，仅说明当时流程，不代表当前分支策略或发布流程。实际 `/etc/wechat-relay.env`、`models.json` 与云托管控制台配置不在仓库中，本页不能确认线上当前状态。
- **历史测试记录**：项目记录包含 `tests/`、`rag-poc/tests/` 自动化与三层评测，也记有正式服务号白名单真机测试；这些是当时的验证记录，不代表当前服务和白名单配置仍在运行。

## 4. 关键演进与决策记录

跨部门协作：有工作台权限的馆员可查看共享的读者私信、对话历史及其附件，并看到承办部门与工单状态。工单编号、内部记录、办理权限和工单通知仅当前承办部门及管理员可见。

| 日期 | 里程碑与核心决策 | 详述文档 |
|---|---|---|
| 2026-11-25 | 验证微信 `getMsgList` 仅返回已回复消息，放弃拉取方案改为前向实时采集；确定分流蓝图与语料三分法。 | [architecture.md](docs/architecture.md) |
| 2026-11-26 | 跑通「云托管转发 -> 自建后端 -> 直连 `custom/send`」双向闭环；落地 Filter、SQLite WAL、默认即时抢占调度（替代 3s 强制等待）、Tier 1a/1b `/v1/systemone`、Tier 2 仅 `0.*` 引用与白名单灰度。 | [architecture.md](docs/architecture.md) |
| 2026-11-27 | 收敛云托管为 2 变量纯转发，配置集中至 `/etc/wechat-relay.env`；新增私信口令动态白名单；自建服务域名切至 `wechat-dev.997881.xyz`；上线服务端渲染 Dashboard 初版。 | [README.md](README.md) |
| 2026-11-28 | 接入内联 SVG 运营图表与 7 天留存清理；落地独立馆员 RBAC、48h 面板直连回复、工单三态流转（`open`/`replied`/`closed`）、三层语义工单续接与 `1.*` 模板 AI 双审热重载。 | [dashboard.md](docs/dashboard.md) |
| 2026-11-29 | 重构后台为固定侧边栏布局并补齐分诊审计纠偏闭环（误判标注与一键生成模板草稿）。 | [dashboard.md](docs/dashboard.md) |
| 2026-11-30 | 定稿「阅览室」视觉与自托管宋体子集；切换文章采集为 Obsidian Web Clipper 本地清洗并上线 `/dashboard/admin/rag` 热重载；落地首版三层评测引擎、`models.json` 多提供商主备链与 8 项依赖监控及桌面通知。 | [dashboard.md](docs/dashboard.md)、[knowledge-assets.md](docs/knowledge-assets.md)、[evaluation.md](docs/evaluation.md)、[model-config.md](docs/model-config.md)、[observability.md](docs/observability.md) |
| 2026-12-01 | 完成全仓审计与多轮独立 Review 集中加固（Token 拆分、SSRF/防爆破、紧急求助「硬正则 + 语义路由」、72h 已结工单语义续聊）；上线四级脱敏运行日志 `/dashboard/admin/logs`、提供商并发闸门、瞬态退避与精准错误码透出。 | [architecture.md](docs/architecture.md)、[observability.md](docs/observability.md)、[model-config.md](docs/model-config.md) |
| 2026-12-02 | 打通 `openai_responses` 协议并将模型配置收口至 `models.json`；开放馆员只读监控与宕机通知；拆分 `greeting` 与 `vague_complaint` 路由；完成五处 Fallback 链路加固并首次精简全仓文档体系。 | [model-config.md](docs/model-config.md)、[architecture.md](docs/architecture.md) |
| 2026-12-03 | 落地自学习词库闭环（`learned_routing_rules`，高置信度且 ≥2 独立读者自动晋升、分诊误判熔断、`export-learned-rules` 回写）；上线「分流航图」（`/dashboard/flow`）、管理员热备份/恢复/一键清空历史、全量意见反馈导出（`.md`/`.csv`）；扩展评测至 `68` 静态 + `43` 动态（默认编译 `109` 题），新增可选 `SUPPORT_RAG_PRESET_SCAN_ENABLED` 开关并完成 5 轮质量闭环收敛。 | [architecture.md](docs/architecture.md)、[dashboard.md](docs/dashboard.md)、[evaluation.md](docs/evaluation.md) |
| 2026-12-04 | 上线浏览器通知三级提醒频率设置（`L1 全部` / `L2 人工`[默认] / `L3 紧急`），扩展 `/dashboard/notifications/poll` 支持按需增量来信流与跨标签游标同步。 | [dashboard.md](docs/dashboard.md) |
| 2026-12-05 | 上线公告板（管理员页 + 馆员右上角红点与登录/每日首进 `<dialog>` 浮窗）；落地多模态消息闭环（表情包占位过滤、链接解析与 180s 上下文关联、不走 AI 的馆员看图与单次多达 5 图回复）；新增工单/私信「忽略」第四态与撤销、全站居中等待/结果弹窗（`#dashboard-feedback-dialog`）及待审草稿 `revision_note` 修改补充说明。 | [architecture.md](docs/architecture.md)、[dashboard.md](docs/dashboard.md) |
| 2026-12-08 | 完成 6 类硬编码资产全量迁移至统一可写 Markdown 根目录（语料、卡片、10 模板、8 过滤规则、8 LLM 提示词、4 业务策略），升级 `/dashboard/admin/rag` 为 9 页签「知识与规则」资产库；新增 Tier 1b `feedback` 语义路由、全量分级 `route_confidence` 门控与分诊审计/私信纠偏沉淀闭环。 | [knowledge-assets.md](docs/knowledge-assets.md)、[architecture.md](docs/architecture.md)、[dashboard.md](docs/dashboard.md) |
| 2026-12-09 | 上线馆员向管理员反馈协同页面（`SCHEMA_VERSION = 13`、`/dashboard/staff-feedback`，支持零权限落页、多模态附件与 `getDisplayMedia` 网页录屏、Range `206` 回放与实时通知）；完成馆员使用指南编写与全仓文档清理、去重、对齐及 `humanizer-zh` 润色。 | [dashboard.md](docs/dashboard.md)、[librarian-guide.md](docs/librarian-guide.md) |
| 2026-12-09 | 统一评测题库为第 7 类动态资产（`eval`）：取消静态/动态/覆盖层三层拆分与隐式缺口顶替，以 `data/seed-assets/eval/cases.jsonl` 作只读种子、`/var/lib/private/wechat-relay/eval/cases.jsonl` 作单一可写运行期真源；支持网页端全量编辑/真删除/导出、CLI/高危过滤规则门控共用及备份恢复 ZIP 校验。 | [knowledge-assets.md](docs/knowledge-assets.md)、[evaluation.md](docs/evaluation.md)、[dashboard.md](docs/dashboard.md) |
| 2026-12-10 | 移除自学习词条 Markdown 回写 CLI 与页面提示；SQLite 仍为规则真源，运行时直接加载已生效词条。模板删除不级联删除自学习记录，缺失目标仍保留为孤儿并可重新绑定；未改既有删除行为。 | [dashboard.md](docs/dashboard.md) |
| 2026-12-11 | Tier 2 回复披露 AI 生成并提供「反馈：具体问题」反馈口令，提示文案可在固定模板中编辑；「人工」直转 `staff_todo`，开放工单后续消息不再重复回执，且抢占未完成 AI 批次。 | [architecture.md](docs/architecture.md) |
| 2026-12-11 | **方案讨论/待确认**：记录流通部首接、校区分队、部门流转及校区知识范围方案；AI 已答消息是否进入人工待办仍待用户确认，尚未实现或上线。 | [circulation-and-campus-design.md](docs/circulation-and-campus-design.md) |
| 2026-12-11 | **方案修订**：用户确定校区只作事项标签，不按校区分队列；流通部可查 AI 已答私信且不自动生成待办。新版取代上一行的校区分队及待确认提案，具体流转和权限边界仍属拟议，尚未实现或上线。 | [circulation-and-campus-design.md](docs/circulation-and-campus-design.md) |
| 2026-12-11 | **已实现，待最后验证（当日尚未部署）**：Schema 升至 16，含 13 张读者业务历史表；增加部门归属、工单范围与原子转派/退回；加入校区标记、现场事项同单续接和基于动态检索证据的服务台联系方式直答。旧数据库账号可由管理员显式分配部门；环境变量共用馆员账号须先创建独立馆员账号；管理员保留全局访问。次日部署与健康检查记录见下行。 | [circulation-and-campus-design.md](docs/circulation-and-campus-design.md)、[librarian-guide.md](docs/librarian-guide.md)、[dashboard.md](docs/dashboard.md)、[architecture.md](docs/architecture.md) |
| 2026-12-12 | **已部署并通过当日健康检查**：部署提交 `df82375`；按私有备份副本完成迁移与完整性校验，重启后的服务当时处于运行状态。记录仅说明当日验证，不代表当前线上状态。详见 [circulation_campus_deployed](PROGRESS.jsonl) 与 [流通工单与校区知识方案](docs/circulation-and-campus-design.md)。 |

- **校区常识**：用 `BASE.md` 帮助模型理解本部、新校区、口语与错别字，不把读者的不同写法逐一列成关键词。图书预约两校区通用，不追问校区。只有公开资料和标准答复能作为业务答案的依据。
- **现场问题识别**：先匹配馆员批准的自学习整句精确词，未命中时由 AI 结合语境判断。不再用场所和冷热等词的组合硬判。只学现场处置意图，不学读者校区，不自动批准。校区明确就直接登记，不明才追问。

- **后台渐进披露**：列表先显示一行识别信息；正文、附件、诊断和逐条操作放入展开详情。新增和配置用按钮打开弹窗；搜索、筛选和无需填写的快捷操作留在页面上。
- **馆员反馈的真实署名**：原「代录 / 测试提交」只会创建管理员本人署名的正式反馈，并不能代馆员提交。管理员界面移除此入口，处理和历史查询不变。
- **消息恢复与发送核对**：回调落盘后可补入业务库。清空或恢复历史后，旧的待办不得触发新回复。重启时只恢复明确尚未发送的回复。微信可能已接收但回执丢失时，保留记录供馆员核对，避免重复打扰读者。图片下载可安全重试。
- **历史维护的范围**：先等待馆员正在发送的回复结束，再清空或恢复。恢复以数据库提交结果决定保留哪一批图片和中继日志。只上传数据库文件时保留现有中继日志。咨询图片没有一同备份时，恢复后无法查看。

## 参考资料

- [微信消息与事件推送介绍](https://developers.weixin.qq.com/doc/subscription/guide/dev/push/)
- [微信接收事件推送](https://developers.weixin.qq.com/doc/subscription/guide/product/message/Receiving_event_pushes.html)
- [微信发送客服消息 API](https://developers.weixin.qq.com/doc/service/api/customer/message/api_sendcustommessage)

2026-12-15 起，读者连续发消息时，等 5 秒没有新消息再一起处理。从第一条算起，最多等 15 秒。工单关联阈值为 0.5，减少分开发送书名和问题时的上下文丢失。

2026-12-15，读者私信、收发图片和回调记录改为永久保存，只有管理员手动清空历史记录时才删除。升级和恢复旧备份时，仍在库中的记录也按新规则保存。微信的 48 小时回复限制、对话上下文范围和运行日志保留期不变。

2026-12-17，原始中继回调日志改为默认保留 30 天。读者私信、图片和工单仍按原规则保存。后台下载的历史备份只包含可恢复的数据，不再携带认证表。已下载的旧备份仍需按敏感文件保管。

2026-12-17，取消云托管文章同步和中继文章写入入口，保留后台上传、编辑和已归档文章。云端无需再持有文章同步所用的中继管理凭据。外部模型连接要求 HTTPS，Responses 请求关闭应用态存储。

2026-12-16，旧单机应急服务在确认微信回调前保存本地待回复任务，重启后继续处理。发送结果不明时不自动重发，避免读者收到重复回复。队列只在发送前保留问题和收件人。云托管转发仍不持久化读者数据。

2026-12-16，分诊结果、工单或反馈和待发回复一起保存。重启后同一读者的旧任务先处理，其他读者可以并行。馆员接手或读者退出灰度后，系统在领取待发任务时重新判断是否还需自动回复。馆员回复期间收到的新消息仍待跟进。旧库升级到第 20 版时，保留历史回复，不补猜当时的读者消息序号。

2026-12-17，云托管保留公网访问限制。转发监控结合鉴权心跳和最近云入站，单列公网探测结果，避免把网关路由停用误判为转发中断。
