# 图书馆 AI 客服：项目背景与演进记录

## 1. 业务背景与现状

本项目由汕头大学图书馆数字化建设方向主导，为微信服务号打造智能客服与馆员协同工作台，减少因读者不熟悉规章引发的重复咨询与投诉。

前期梳理了近一个月脱敏私信样本 [data/Questions.md](data/Questions.md)（86 条）。当前系统已全面落地并进入白名单灰度真机运行，形成「微信云托管极简转发 + 自建服务器全栈处理」完整闭环：覆盖 Filter 分流与默认防抖合批调度、Tier 1 别名/自学习词库/多协议决策路由、Tier 2 仅 `0.*` 公开语料 RAG 引用、四态工单与 72h 语义续聊、RBAC 独立账号与多图直连回复、`1.*` 模板 AI 双审热重载、6 类动态 Markdown 资产与 9 页签「知识与规则」资产库、多提供商 `models.json` 与并发限流、三层评测工作台、内置依赖健康监控、四级脱敏日志、分级桌面通知、分流航图、公告板及馆员问题反馈页面。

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
- **隐私红线**：`inbound_events` 与 `relay-events.jsonl` 均以 `0600` 权限落盘并执行 7 天过期清理（保留明文回调记录供管理员热备份与 `/relay/events`、`/relay/send-test` 排障回放，仅限 `admin` Token 与管理员后台访问）；运行日志、监控与评测导出严禁泄露明文 OpenID、读者原文与凭据。

## 3. 运行与测试环境

- **部署架构**：自建服务器开发并推送至 GitHub（`master -> origin/main`）。微信云托管仅同步 [app.py](app.py)（配置 `WECHAT_FORWARD_URL` 与 `WECHAT_FORWARD_TOKEN` 两项变量）；业务服务与配置统一驻留自有服务器 `wechat-relay.service`、Nginx（`wechat-dev.997881.xyz`）、`/etc/wechat-relay.env`（`0600`）与 `/var/lib/private/wechat-relay/models.json`（`0600`）。
- **测试验证**：除自动化单测（`tests/`、`rag-poc/tests/`）与三层离线/在线评测外，通过正式服务号 + 白名单（静态 `SUPPORT_AUTO_REPLY_ALLOWLIST` 与口令动态入组）开展受控真机测试，非白名单读者保持全流程 `shadow` 记录。

## 4. 关键演进与决策记录

跨部门协作：有工作台权限的馆员在私信与聊天历史中共享承办部门和工单状态，避免重复跟进。工单编号、内部记录、办理权限和工单通知仍限承办部门及管理员。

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
| 2026-12-11 | **已实现，待最后验证，未部署**：Schema 升至 16，含 13 张读者业务历史表；增加部门归属、工单范围与原子转派/退回；加入校区标记、现场事项同单续接和基于动态检索证据的服务台联系方式直答。旧数据库账号可由管理员显式分配部门；环境变量共用馆员账号须先创建独立馆员账号；管理员保留全局访问。最终发布状态待复核后更新。 | [circulation-and-campus-design.md](docs/circulation-and-campus-design.md)、[librarian-guide.md](docs/librarian-guide.md)、[dashboard.md](docs/dashboard.md)、[architecture.md](docs/architecture.md) |

- **校区常识**：用 `BASE.md` 帮助模型理解本部、新校区、口语与错别字，不把读者的不同写法逐一列成关键词。图书预约两校区通用，不追问校区。只有公开资料和标准答复能作为业务答案的依据。
- **现场问题识别**：先匹配馆员批准的自学习整句精确词，未命中时由 AI 结合语境判断。不再用场所和冷热等词的组合硬判。只学现场处置意图，不学读者校区，不自动批准。校区明确就直接登记，不明才追问。

- **后台渐进披露**：列表先显示一行识别信息；正文、附件、诊断和逐条操作放入展开详情。新增和配置用按钮打开弹窗；搜索、筛选和无需填写的快捷操作留在页面上。
- **馆员反馈的真实署名**：原「代录 / 测试提交」只会创建管理员本人署名的正式反馈，并不能代馆员提交。管理员界面移除此入口，处理和历史查询不变。

## 参考资料

- [微信消息与事件推送介绍](https://developers.weixin.qq.com/doc/subscription/guide/dev/push/)
- [微信接收事件推送](https://developers.weixin.qq.com/doc/subscription/guide/product/message/Receiving_event_pushes.html)
- [微信发送客服消息 API](https://developers.weixin.qq.com/doc/service/api/customer/message/api_sendcustommessage)

2026-12-15 起，普通提问默认静默 5 秒后合并分诊，首条起最多等待 15 秒。工单关联阈值降至 0.5，减少分开发送书名和问题时的上下文丢失。

2026-12-15，读者私信、收发图片和回调记录改为永久保存，只有管理员手动清空历史记录时才删除。升级和恢复旧备份时，仍在库中的记录也按新规则保存。微信的 48 小时回复限制、对话上下文范围和运行日志保留期不变。
