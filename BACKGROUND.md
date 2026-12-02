# 图书馆 AI 客服：项目背景与现状

## 1. 工作背景与业务目标

本人在汕头大学图书馆负责数字化建设相关工作，具体职责目前就是负责 AI 应用方面的开发。本项目为微信服务号智能客服。

本项目起因是图书馆读者咨询与投诉较多，部分源于未充分了解图书馆规章。前期已梳理近一个月公众号脱敏私信样本 [data/Questions.md](data/Questions.md)（共 86 条，覆盖规则咨询、续借/预约/空间等业务求助、系统故障、现场投诉及紧急情况等），线上运行阶段也已在自建服务器 SQLite 中按 `Filter` 分类与待办状态留存可量化记录（第 4 步补齐 Dashboard 汇总展示与评测导出）。目前已落地两段式自动客服主体（第 1~3 步：微信云托管极简转发 + 自建服务器 Filter / SQLite / 即时抢占与合批 / Tier 1 别名与 `/v1/systemone` 决策 / Tier 2 仅 `0.` 语料 RAG 引用 / `Feedback` 与 `Emergency` / `Fallback` 馆员待办创建、追加与 API 结案），正在测试白名单范围内真机运行；第 4 步人机协同 Dashboard 界面与离线评测导出待接续完善。

| 渠道 | 已知情况 | 本次范围 |
|---|---|---|
| 客服投诉 | 存在独立渠道，系统及接入方式尚未说明 | 业务目标之一，尚未开展技术核实 |
| 校长邮箱投诉 | 图书馆无访问权限 | 暂不作为本次重点 |
| 公众号投诉或咨询 | 读者在公众号聊天框发私信，工作人员通过微信公众平台自带后台处理 | 已通过云托管 2 变量转发至自建服务器 `wechat-relay.service` 处理，并通过白名单灰度直连 `custom/send` |

注意：公众号入口暂时不含文章底部评论，不使用第三方客服。

## 2. 数据范围

答案以图书馆公开文档为依据，包括图书馆主页和公众号文章等。早期 PoC 基线使用 4 份资料（对应已移除的旧 `rag-poc/index/`）；当前生产语料按前缀三分法管理共 11 份 Markdown 文档（`rag-poc/corpus/`）：
- `1.*.md`（3 份：`图书续借`、`图书预约`、`开馆时间`）：仅作 Tier 1 固定答案与 YAML 别名精确匹配，不入向量库。
- `0.*.md`（5 份：`咨询台`、`常见问题`、`服务项目`、`联系我们`、`规章制度`）：唯一进入 Tier 2 向量库（`rag-poc/index_v2/`，67 个带 `source` 与完整 `header_path` 的块）。
- `9.*.md`（3 份：`学科馆员`、`本馆简介`、`机构设置`）：背景资料，不纳入自动客服检索。

服务范围限通用问题和公开自助指引，个人业务情况由馆员核实处理（目前 `0.` 语料对部分新业务如“静音舱/座位预约”尚有覆盖缺口，已由真实测试触发兜底并待第 4 步前补全）。

仍需区分两类诉求：

- 咨询规定：公开文档可能足以回答。
- 投诉处理、对规定有异议、需要工作人员采取行动：即使文档有规定，也不能据此判定投诉已解决，需要生成馆员待办转人工。

公众号收发消息涉及 OpenID 和消息正文，当前在自有服务器受限 SQLite 中为 `inbound_events` 设置 7 天过期字段 `expires_at_epoch`，日志严格脱敏不落盘正文与 OpenID。

## 3. 开发环境

在自建服务器进行开发并使用 GitHub（`master -> origin/main`）进行版本管理。微信云托管仅同步 [app.py](app.py) 作为 `2` 变量极简消息转发器（`WECHAT_FORWARD_URL`、`WECHAT_FORWARD_TOKEN`）；所有业务代码与模型/微信运行配置集中放在自有服务器的 `wechat-relay.service`、Nginx（`wechat-dev.997881.xyz`）与 `/etc/wechat-relay.env`（`0600`）。

## 4. 测试环境

除本地自动化单元测试外（`tests/` 与 `rag-poc/tests/`），使用正式微信公众号与自建服务器 `SUPPORT_AUTO_REPLY_ENABLED=true` + `SUPPORT_AUTO_REPLY_ALLOWLIST` 进行受控真机测试（仅白名单 OpenID 真实收到 `custom/send` 回复，其余读者保持全流程 `shadow` 模式记录，链路经多次实机验证正常）。

## 5. 历史记录

### 2026-11-25 · `getMsgList` 接口测试及提案

试图使用微信的 `getMsgList` 接口来获取用户的询问，无果。因为这个接口只会提取到已经被回复的消息。如果没有回复用户（通过后台或者其他任何方式），则消息不会被捕获。

初步测试方案：公开、现行的图书馆资料作为检索语料。先手工标注问题，冻结离线评估集，再通过微信云托管 `/wechat` 回调前向采集待审核问题。读者原文在受限环境短期保存，获准的脱敏改写经人工标注后进入评估集。建议使用 Baserow 审核，或先用本地表格起步，评估使用带版本的导出文件。[RAG 数据集与测试方案](docs/RAG-DATASET-TEST-PLAN.md)

客服设计提案：先按读者诉求选择已审核标准答案、一次澄清、人工入口或紧急指引。RAG 用新版语料进行离线对照，达到质量与覆盖门槛后按主题试点。通过运营看板跟踪答复、人工处理与知识缺口，馆员审核后将失败样本和修订内容纳入回归测试。提案含样本分析和首批待审答案。 [图书馆智能客服设计](docs/DESIGN.md)

### 2026-11-26 · 客服流程讨论

- `Feedback` 指读者主动提出的非紧急建议，直接展示在 Dashboard。`Emergency` 现阶段向读者提供联系方式，值班通知渠道待补充。
- 自动问答无法给出可靠答复时使用 `Fallback` 模板。读者的预约一直报错、系统无法解答时，先回复 `Fallback` 模板，再生成馆员待办。
- 引用地址取 `0.xxx` 文档的 frontmatter `source`。《规章制度》的地址由项目负责人更新。建索引时先提取 URL、剥离 YAML，再切分正文。每个检索块保存 `source` 和包含当前小节标题的完整 `header_path`。长答复先给简短结论，再附「具体请参考 [LINK] 下的 xxx 节。」链接和小节来自实际支撑结论的资料。
- Tier 1 对合并后的普通问题做归一化与整句别名匹配，未命中时由 Jev 判断诉求，并根据 `1.` 固定答案的正文和适用条件判断能否覆盖完整问题。命中适用答案时直返正文。缺少适用答案的公开咨询和通用排障进入 Tier 2，向量索引仅收录文件名以 `0.` 开头的原始资料，引用来自支撑结论的小节。
- `Build Database` 有两条路径。一条补充评测问题集，另一条收集工作人员反馈。
- 微信云托管接收公众号消息并转发到自有服务器。后端业务处理、Dashboard 和 Database 均在自有服务器运行。
- 馆员在微信公众号后台回复读者。自有服务器的 Dashboard 展示待办和处理结果，并支持记录结果。Dashboard 直接回复和自有服务器回发微信链路待确认。
- 同一未结事项的后续消息追加到已有待办，由接手的馆员通过微信公众号后台回复并在 Dashboard 结案。公众号后台人工回复独立于服务号客服 API 发送额度。若后续 Dashboard 通过客服 API 发信，其消息与自动回复一起计入额度。

### 2026-11-26 · 云托管转发测试管道

- 第一步实现云托管到自有服务器的转发测试管道：`app.py` 新增 `WECHAT_FORWARD_URL`、`WECHAT_FORWARD_TOKEN`、`WECHAT_FORWARD_TIMEOUT_SECONDS`（默认 3.0s，上限 4.5s）和 `WECHAT_FORWARD_FAIL_OPEN`（默认 true），在 `CheckContainerPath` 之外的所有 `/wechat` 回调中同步转发（先于 `WECHAT_AUTO_REPLY_ENABLED` 提前返回，避免试测阶段依赖 RAG/LLM 凭据或触发错误自动回复）。
- 自有服务器侧新增独立接收端 `relay_receiver.py`，强制要求 `RELAY_AUTH_TOKEN` Bearer 鉴权，提供 `/healthz`、`/relay/wechat` 与 `/relay/events`，并将收到的消息及 `x-wx-*` 头以 `0600` 权限持久化到 JSONL（默认 `data/relay-events.jsonl`，已加入 `.gitignore`）。具体操作见 [Step 1 云托管转发管道](docs/STEP1-CLOUD-FORWARD-PIPELINE.md)。
- 首次实测确认云托管公网转发成功：事件与文本消息均以 JSON 送达，携带 `x-wx-appid`、`x-wx-env`、`x-wx-openid`、`x-wx-region`、`x-wx-service`、`x-wx-source`（实测值为 `other`），且 `event` 类型无 `MsgId`。
- 下一步在 `app.py` 增加可选云头校验（`WECHAT_CLOUD_EXPECTED_SOURCE` / `ENV` / `APPID`）与 `errmsg` 安全日志，在 `relay_receiver.py` 新增直连 `custom/send` 测试接口 `/relay/send-test` 及受控云调用回发测试钩子，并配套 `wechat-relay.service` 与 Nginx HTTPS（`wechat-dev.llink.cyou`）配置以完成出站手机送达验收。
- **2026-11-26 双向闭环实测通过**：已确认「手机私信 -> 微信云托管 -> HTTPS 自有服务器（`wechat-relay.service`）-> 自有服务器直连 `custom/send` -> 手机真实收到回复」全链路跑通；后续消息处理与回发可全部驻留自有服务器。同时观测到公众号日常会产生大量 `msg_type="event"`（如自定义菜单 `Event="VIEW"`，无 `Content` 和 `MsgId`），需在下一步的 `Filter` 中按 [图书馆智能客服设计](docs/DESIGN.md) 过滤。

### 2026-11-26 · 第二步：Filter、SQLite 与消息合并管道

- **自有服务器核心存储与分流落地**：新增 `support_backend/`（`db.py`、`filters.py`、`pipeline.py`），在自有服务器使用 Python 标准库 SQLite WAL（`0600` 权限，systemd 默认路径 `/var/lib/private/wechat-relay/library-support.db`）持久化入站事件、`merge_batches`、`batch_messages`、`feedback_records`、`staff_cases` 与 `outbound_replies`。
- **Filter 与护栏**：覆盖 `unsupported`（含菜单 `event:VIEW`、媒体及纯 URL 文本）、`invalid`（空白、纯标点/表情及孤立寒暄）、`emergency`（物理被困/安防医疗关键词并排除 `储物柜/账号被锁` 误报，立刻回报 [联系我们](rag-poc/corpus/0.%20联系我们.md) 热线）、`feedback`（非紧急建议记入看板并回执，不拦截 `推荐购买新书` 荐购咨询或现场投诉），其余有效文本进入 `question` 合并窗口。
- **3s 静默 / 10s 上限合并与重启恢复**：按 `(account_id, reader_id)` 建唯一 `open` 批次并基于服务端接收时间计时；按 `(account_id, MsgId)` 去重且重复投递不重置计时；服务重启自动立即冲刷已逾期批次并按剩余秒数续调未到期批次；冲刷后检查 `Same Unresolved Staff Case?` 决定追加已有 `staff_todo` 待办或进入后续分诊。
- **安全影子默认模式**：`wechat-relay.service` 默认配置 `SUPPORT_AUTO_REPLY_ENABLED=false`（将回复写入 `outbound_replies(status='shadow')`，暂不主动对外发送），并已重启实测捕获线上真实 `event:VIEW` 推送且保持 `49` 项单测全通过；详细设计与新增 `/relay/support/*` 接口见 [Step 2 文档](docs/STEP2-FILTER-AND-MERGE-PIPELINE.md)。
- **2026-11-26 · 实测消息分布与立即抢占模式切换为默认**：项目负责人指出在现有 80 余名读者留言样本中仅 2 名发出多条连续消息（且均不超过 3 条）；强制对全部读者等待 3 秒会在多数单条提问上引入无谓延迟。据此已将系统与 `wechat-relay.service` 默认值切换为 `SUPPORT_MERGE_ENABLED=false`（立即启动 + 未提交前新消息追加并取消重跑），`SUPPORT_MERGE_ENABLED=true` 保留作可选 3s/10s 合并回退；配合 `SUPPORT_IMMEDIATE_MAX_PREEMPTS=2`（对应最多 3 条连续输入，超限锁批并入 `queued` 接力）与 `generation` 提交屏障防止双发与过期写入，并兼容迁移线上既有 SQLite 数据库（`SCHEMA_VERSION=2`）。
- **2026-11-26 · Tier 1 决策模型选型（`decision-model-preview`）**：确认国内/可用中转已提供兼容 `/v1/systemone` 协议的 `decision-model-preview` 模型，原生支持 `choice`、`noul`、`score` 多题单次调用并返回各选项概率与置信度（仅按输入 token 计费；`base_url` 填站点根地址不带 `/v1`）。第 3 步 Tier 1 路由将直接对接 `POST {base_url}/v1/systemone` 一次同时判定下一步分流与 `1.` 固定答案匹配，保留 `2s` 超时降级到 Tier 2 `0.` 语料 RAG。

### 2026-11-26 · 第三步：Tier 1 别名/决策路由、Tier 2 仅 `0.` 检索与澄清/Fallback 闭环

- **Tier 1a 固定答案与归一化**：为 [1. 图书续借.md](rag-poc/corpus/1.%20图书续借.md)、[1. 图书预约.md](rag-poc/corpus/1.%20图书预约.md)、[1. 开馆时间.md](rag-poc/corpus/1.%20开馆时间.md) 补充 `id`、`title`、`aliases`、`applicability` frontmatter；[presets.py](support_backend/presets.py) 实现对称 `NFKC` + 空白折叠 + 去句末标点装饰符匹配与别名冲突校验（`1.` 正文严格保留作固定直返，不进入 Tier 2 向量库）。
- **Tier 1b `/v1/systemone` 路由**：[decision_client.py](support_backend/decision_client.py) 对接 `decision-model-preview`（站点 URL 自动规范拼接 `/v1/systemone`、2s 超时），单次返回 `route` 与 `preset_id`（含 `confidence` 阈值门控）；超时、报错或未配置时按设计直接降级进 Tier 2。
- **Tier 2 仅 `0.` 资料分块与核对引用**：[knowledge.py](support_backend/knowledge.py) 仅收录 `0.` 前缀公开文档，提取 `source` 后剥离 YAML，采用 `MarkdownNodeParser` 生成小节并将当前标题追加到 `header_path` 末尾，超长小节按 `SentenceSplitter(paragraph_separator="\n\n", chunk_size=512, chunk_overlap=80)` 细分；实际建成 `rag-poc/index_v2`（`5` 份 `0.` 文档、`66` 个块，含完整 `source` 与 `header_path` 元数据，`.gitignore` 已忽略生成索引文件）。
- **长短分流、单次澄清上限与待办兜底**：[responder.py](support_backend/responder.py) 配合 `SCHEMA_VERSION=3`（新增 `clarification_states` 与 `triage_runs`）将逻辑严密拆分为「可抢占取消的 `triage`」和「提交屏障后的 `apply_committed_plan`」，长答按「简短结论 + `具体请参考 {URL} 下的「{section_title}」节。`」输出，每个问题最多反问 `1` 次，需要人工跟进时先写 `staff_todo` 再发信；systemd 服务已切至 `rag-poc/.venv`、设置 `HOME=/var/lib/private/wechat-relay` 与 `AF_UNIX` 并隔离 `DynamicUser` NLTK 缓存，线上重启实测 `tier2_ready=true`、`presets=3`。详见 [Step 3 文档](docs/STEP3-TIER1-AND-TIER2-RAG.md)。
- **2026-11-26 · 线上影子闭环校准**：真机实测验证了 `图书续借出问题了`（Tier 1 选 `public_qa+none` 进 Tier 2 追问）、`提示图书已逾期了，还能续借吗`（消耗澄清并引用 `0. 常见问题` 作答）与 `开馆时间？`（精确别名同秒直返）；同时观测到 3 次 `/v1/systemone` 真实调用耗时 `1407–1975 ms` 贴近 `2s` 上限，且常规提问「借来的书快到期了能延期几天呀」被过度澄清。据此把 `SUPPORT_DECISION_TIMEOUT_SECONDS` 默认值按实测校准为 `3.0s`，并收窄 `clarify` 判据仅在核心业务高度歧义时触发。
- **2026-11-26 · 测试白名单实发机制（`SUPPORT_AUTO_REPLY_ALLOWLIST`）**：真机跑通全部分支（含 `Feedback`、`Emergency`、`staff_action` 超时降级、`Same Unresolved Staff Case?` 追加与结案、`/relay/send-test` 手机真实收件 `errcode=0`）后，确认微信同服务号同微信号下 `OpenID` 永久固定，新增 `SUPPORT_AUTO_REPLY_ALLOWLIST` 环境变量：开启 `SUPPORT_AUTO_REPLY_ENABLED=true` 时仅白名单内 `OpenID` 实发微信客服消息，其余读者仍走完整流程并记为 `status='shadow'`。
- **2026-11-27 · 云托管环境变量极简化与服务端配置收敛**：鉴于微信云托管只负责消息转发，调整 [app.py](app.py) 在仅配置 `WECHAT_FORWARD_URL` 且未设置 `WECHAT_TOKEN` 时自动推导纯转发默认值（`WECHAT_CLOUD_PUSH_ENABLED=true`、`WECHAT_AUTO_REPLY_ENABLED=false`、`DASHBOARD_ENABLED=false`），同时将可选的 `WECHAT_CLOUD_EXPECTED_SOURCE/ENV/APPID` 校验下沉到 [relay_receiver.py](relay_receiver.py) 对 `wx_headers` 的检查，并将业务运行环境变量统一收敛到自建服务器 `/etc/wechat-relay.env`（[wechat-relay.service](wechat-relay.service) 单一 `EnvironmentFile`，模板见 [wechat-relay.env.example](deploy/wechat-relay.env.example)），使云托管控制台仅需保留 `WECHAT_FORWARD_URL` 与 `WECHAT_FORWARD_TOKEN` 两项。
- **2026-11-27 · 代码结构整理与全局文档同步**：抽离 [support_backend/schema.py](support_backend/schema.py)（SQLite DDL 与快照数据类）和 [support_backend/shared.py](support_backend/shared.py)（公共环境变量、UTF-8 截断与脱敏工具），消除 [relay_receiver.py](relay_receiver.py)、[pipeline.py](support_backend/pipeline.py)、[responder.py](support_backend/responder.py) 与 [db.py](support_backend/db.py) 间的重复逻辑并将 Tier 2 澄清生成封装回 `Tier2KnowledgeResponder`；同时重写过时的 [README.md](README.md) 并全面对齐各阶段文档与 [BACKGROUND.md](BACKGROUND.md) 现状。
- **2026-11-27 · 私信口令动态灰度白名单（默认关闭、仅 env 配置）**：在第 4 步前新增灰度自助入组机制：仅当服务端 `/etc/wechat-relay.env` 配置非空 `SUPPORT_GRAY_ENROLL_KEYWORD` 时开启（未设置默认关闭，代码、测试与仓库文档均不硬编码口令）。读者私信整句发送配置口令时在 `Filter`（`gray_enroll`）阶段即刻写入 SQLite `auto_reply_allowlist` 表（`SCHEMA_VERSION=4`），不进入问答合批、不触发待办追加也不消耗澄清额度，并实时回传确认消息；`SUPPORT_AUTO_REPLY_ALLOWLIST` 或 `SUPPORT_GRAY_ENROLL_KEYWORD` 任一非空即开启白名单门控（清空静态白名单时仍拦截未入组读者为 `shadow`），同时放行静态白名单与动态入组用户，并配套 `/relay/support/allowlist`、`/relay/support/allowlist/remove` 与 `/relay/support/allowlist/clear` 管理接口。

### 2026-11-27 · 第四步：实时 Dashboard 与管理员灰度名单

- 自建服务器新增按角色鉴权的服务端渲染 Dashboard：普通馆员与管理员均可访问私信页，管理员独占总览与动态白名单管理；保留私信按未结案显示，影子回复状态不结案、不触发新的写入。
- 管理员可新增或按账户 ID 与 OpenID 精确移除动态自动回复名单；环境变量静态名单只读，列表最多展示最近 200 项，旧项支持手工指定移除。自动实发状态按运行中的 pipeline 展示。
- `/dashboard/` 仅接受配置的 HTTPS origin，表单变更要求同源 `Origin`；Nginx 只对 Dashboard 路径重定向 HTTP，其他既有 HTTP 路由不变。响应禁止缓存且仅发送来源 origin，systemd 只读挂载共享 demo 样式。本次未配置生产凭据或重启服务。
- 2026-11-27 域名切换：因 `llink.cyou` 即将到期，将自建服务域名由 `wechat-dev.llink.cyou` 切换为 `wechat-dev.997881.xyz`（路由与服务配置保持不变，同步更新 Nginx、`SUPPORT_DASHBOARD_PUBLIC_ORIGIN` 与文档；微信云托管控制台 `WECHAT_FORWARD_URL` 需同步更新）。
- 2026-11-28 实时 Dashboard 图表、馆员工单结案与 7 天留存清理：微信云托管 `WECHAT_FORWARD_URL` 已同步切至 `wechat-dev.997881.xyz`；在 [db.py](support_backend/db.py)、[pipeline.py](support_backend/pipeline.py) 与 [relay_receiver.py](relay_receiver.py) 新增 UTC+8 运营聚合查询、FK 安全的 7 天过期入站事件自动清理（启动与周期调度 + `POST /relay/support/purge-expired`）；新增 [dashboard_charts.py](support_backend/dashboard_charts.py) 与 [dashboard_librarian.py](support_backend/dashboard_librarian.py)，将 Demo 紧凑布局、内联 SVG 图表与内联压缩 CSS 接入真实 `/dashboard/admin` 与 `/dashboard/librarian`，补齐紧急置顶横幅、待办工单队列、`POST /dashboard/librarian/cases/{case_id}/close` 备注结案闭环及意见反馈展示（馆员仍通过公众号后台回复读者，紧急出站告警因暂无渠道暂缓）。
- 2026-11-28 第五步设计定稿（独立馆员权限 + 面板直连回复 + `1.` 模板 AI 双审热重载）：升级 `/dashboard/login` Session Cookie 登录与 SQLite 独立馆员账号细粒度 RBAC；开放全部工单（默认只看未结案，支持开关切换全部）及 48h 内私信流直连 `custom/send` 回复（实时展示 48h 窗口与 `x/5` 额度）；采用方案 A 将审核通过的 `1.*.md` 写入 `/var/lib/private/wechat-relay/presets/` 并热重载覆盖静态基线，发布前强制经确定性护栏 + 独立 AI 审核器拦截隐私/个案残留并智能识别同类并入。详见 [Step 5 方案](docs/STEP5-RBAC-REPLY-PRESETS-PLAN.md)。
- 2026-11-28 工单三态流转与后台自动模板扫描：根据真机测试反馈，将馆员面板「发送回复 / 发送并结案」合并为单一「发送回复」按钮，发送成功后工单标记为 `replied`（已处理 · 等待读者），脱离默认待回复队列并在「显示全部」视图标绿展示；若读者在同主题追问则自动翻回 `open` 并延续上下文线程，若读者回复简短致谢/确认（如「谢谢」「好的」「收到」）或超 24 小时无追问则自动结案（`auto:reader_ack` / `auto:timeout`）；移除手动勾选草稿框，改为每次回复后通过后台任务自动调用 AI 扫描评估是否含可复用公共知识并生成待双审 `1.` 草稿。
- 2026-11-28 三层语义工单续接判定（零额外延迟）：移除 [filters.py](support_backend/filters.py) 中「30 分钟内 ≤40 字盲目归入原工单」的时间启发规则，改为在 [relay_receiver.py](relay_receiver.py) 开启 `defer_case_routing_to_triage=True` 后由 [responder.py](support_backend/responder.py) 统一执行三层判定：第 0 层保留短致谢正则自动结案与 Tier 1a `1.` 精确别名直返（不被旧工单拦截）；第 1 层在读者存在 `open` 或 24h 内 `replied` 工单时，将工单摘要与最近 6 条对话并入同一次 `/v1/systemone` 调用并新增 `case_relation` 题（`same_case_followup` / `same_case_ack` / `new_topic`，置信度阈值默认 `0.65`，支持 `SUPPORT_CASE_RELATION_MIN_CONFIDENCE` 与 `SUPPORT_REPLIED_CONTINUITY_WINDOW_SECONDS` 动态调参），避免新问题被误劫持且可识别自然语言完结（「约上了」「找到了」）自动结案；第 2 层仅在决策模型超时或不可用时退回保守关键词/显式追问词匹配。
- 2026-11-29 看板 UI 现代化改版与操作流重构：保持纯服务端渲染与零/极简 JS 严苛 CSP 约束，将顶部横向导航重构为深松石蓝固定侧边栏（`228px`，移动端自动折叠为吸顶导航条）+ 清爽中性灰白工作区；馆员工作台改为动作优先层级——紧急工单置顶且默认展开直复、前 3 条待办默认展开留言与回复框、无回复手动结案收纳进次级折叠项、统计图表下沉至底部可展开抽屉；全站清理冗余 `.eyebrow` 标签并统一按钮/表单/聚焦/滚动条等浏览器表层样式（涉及 [dashboard.py](support_backend/dashboard.py)、[dashboard_librarian.py](support_backend/dashboard_librarian.py)、[dashboard_pages.py](support_backend/dashboard_pages.py) 与 [dashboard.css](docs/dashboard-demo/dashboard.css)）。
- 2026-11-29 管理员总览对齐修复与分诊审计纠偏闭环：修复 `.panel--trend-wide` 导致的图表错位，将运营图表规范为首行 `5:4:3`（近 7 日入站趋势 / 今日分时入站 / 今日回复结果，移除多余脚注）与次行 `4:4:4`（Filter 分类分布 / 问答分流路径 / 队列与异常）等高齐平；重构「最近分诊路由审计」为 6 列居中对齐表格，新增「全部 / 仅看兜底与异常」瞬时筛选及行内展开诊断面板（展示关联 `batch_messages` 读者原话、`reply_preview`、决策路由与置信度明细），并新增 `triage_feedback` 表及 `POST /dashboard/admin/triage/{run_id}/feedback`（误判标注入离线评测集）与 `POST /dashboard/admin/triage/{run_id}/draft-preset`（一键沉淀为 `1.` 标准模板草稿）闭环。
- 2026-11-30 公众号文章同步与纯文本 Markdown 清洗归档：采用「微信云托管拉取 + 自建后端清洗落盘」链路，为后续 RAG 语料补充做准备（暂不入库、暂不支持图片，仅保留文字与表格）。在 [app.py](app.py) 新增鉴权触发接口 `POST /sync/articles`（自动走云调用免鉴权分页拉取 `/cgi-bin/freepublish/batchget`，亦可选 `source="material"` 与 `dry_run` 探查，按批次推至 `{origin}/relay/articles/ingest`）；在自建后端引入 `html-to-markdown`（v3）并新增 [support_backend/articles.py](support_backend/articles.py) 与 [relay_receiver.py](relay_receiver.py) 路由 `POST /relay/articles/ingest`、`GET /relay/articles`，完成 BeautifulSoup 预清洗、纯文本 Markdown 转换、YAML frontmatter 注入、按 `content_sha256` 幂等去重与原子落盘至独立目录 `/var/lib/private/wechat-relay/articles/`（不混入 `rag-poc/corpus/`），同步更新 `wechat-relay.service` 与 Nginx `location ^~ /relay/articles`。详见 [公众号文章同步与清洗文档](docs/WECHAT-ARTICLE-SYNC.md)。
- 2026-11-30 公众号语料采集策略调整为 Obsidian Web Clipper 手动导入 + 后端清洗：实测确认微信官方 `freepublish/batchget` 仅覆盖「仅发布（不群发通知）」文章（共 4 篇）而 `material/batchget_material` 止步于 2021 年旧图文素材（45 篇），且海外自建服务器直爬公开微信网页易触反爬校验；决定**暂停服务端自动爬取公众号文章（现有 `/sync/articles` 与 `/relay/articles/ingest` 保留备用）**，改为使用浏览器端 Obsidian Web Clipper 手动精选剪藏 `.md`，再由新增的 [support_backend/obsidian_cleaner.py](support_backend/obsidian_cleaner.py)（CLI：`python -m support_backend clean-obsidian <input> --out <dir>`）完成首行公众号/发布日期回填 `author`/`published`、去图、修复邮箱 `\_` 转义、合并 `**01**`+`**小节**` 为 `##`/`###` 层次标题、清理文末编审名单与 `Read more` 等标准化清洗。
- 2026-11-30 管理员 RAG 文档库可视化与 `.md` 上传入口：在管理侧边栏新增管理员专属页面 `/dashboard/admin/rag`（[support_backend/dashboard_rag.py](support_backend/dashboard_rag.py) 与 [support_backend/dashboard.py](support_backend/dashboard.py)），延续阅览室视觉体系与零内联脚本严格 CSP，一次性可视化全部 4 层知识资产——`0.` 向量检索文档及其 `index_v2/docstore.json` 实装分块卡片、`1.` 固定答案卡片（含别名与适用条件）、`9.` 背景参考资料与 `SUPPORT_ARTICLES_DIR` 暂存/上传文档（含模拟切块预览），支持分类标签切换、关键词筛选、标准库多文件 `.md` 上传（默认勾选自动执行 Obsidian Web Clipper 清洗并隔离写入暂存区，不直接改动线上向量索引）及安全删除，配套 Nginx `/dashboard/admin/rag/upload` `4m` 上传限额。
- 2026-11-30 暂存文档自动化分流与向量索引热重载管线：沿用方案 A「运行时动态叠加层」架构（新增 `SUPPORT_DYNAMIC_CORPUS_DIR=/var/lib/private/wechat-relay/corpus` 与 `SUPPORT_RUNTIME_INDEX_DIR=/var/lib/private/wechat-relay/index_v2`，不破坏 `ProtectSystem=strict` 与 `rag-poc/corpus` 只读挂载），新增 [support_backend/rag_pipeline.py](support_backend/rag_pipeline.py) 并在 `/dashboard/admin/rag` 提供单篇与批量分流入口——分流至 `0.` 向量检索自动写入动态 `0.*.md`、合并触发后台原子重建向量索引并无停机热重载线上 `Tier2KnowledgeResponder`；分流至 `1.` 固定卡片自动调用 `generate_preset_proposal` 生成待双审 `preset_drafts` 草稿接入 `/dashboard/presets`；分流至 `9.` 背景资料直接归档动态 `9.*.md` 不触发重建；同时支持动态文档安全移除（`0.` 自动重建）、顶部索引管线状态条与手动重建按钮，以及 `python -m support_backend export-corpus` 导出回 Git 语料库。
- 2026-11-30 看板「阅览室」视觉方向定稿：在不改布局、导航与控件的前提下，以暖纸色底、书脊布面绿侧栏 + 烫金品牌印记、系统宋体标题（缺失时回落无衬线，不回落 SimSun）、发丝线面板与目录式下划线标签体现图书馆气质；去除面板阴影与大部分胶囊徽标，工单队列改为分隔线条目，修复横条图数值与百分比粘连等信息清晰度问题。新增 `docs/dashboard-demo/render_snapshots.py` + `shoot.sh` 作为种子数据截图回归手段。详见 [阅览室设计记录](docs/DASHBOARD-READING-ROOM-DESIGN.md)。

### 2026-11-30 · 第六步：全链路分层评测引擎、只读脱敏导出与 `/dashboard/eval` 评测前端

- **三层评测引擎与 60 题基准集**：新增 [eval_schema.py](support_backend/eval_schema.py)、[eval_runner.py](support_backend/eval_runner.py)、[eval_export.py](support_backend/eval_export.py) 与 [eval_workspace.py](support_backend/eval_workspace.py)，并在 `python -m support_backend` 挂载 `eval`（`deterministic` / `retrieval` / `e2e` 三层）与 `export-eval-candidates`（SQLite `?mode=ro` 只读提取 + OpenID/手机/邮箱/长数字脱敏）。首批冻结 60 题 [eval_cases.v1.jsonl](data/eval/eval_cases.v1.jsonl)（`30 dev` / `30 holdout`，按 `intent_group` 严防泄漏，覆盖 6 类场景及 `corpus_gap` 演进标签、二轮澄清与活跃工单夹具）；强制按 `stage_path` / `decision_route` 将上游超时与模型异常隔离至独立 `infra_error` 桶防止假通过。首轮实测 `deterministic` 60/60 全过，`retrieval`（`dev`）11/11 达成 `Hit@4=100%`、`MRR@4=1.0000`（`p50=509ms`）。
- **管理员评测前端与独立交互 Demo**：新增 [dashboard_eval.py](support_backend/dashboard_eval.py) 并在 [dashboard.py](support_backend/dashboard.py) 接入管理员专属 `/dashboard/eval` 评测工作台（统一阅览室视觉、Session/Basic 管理员鉴权与同源 CSRF），包含「运行评测与历史报告 / 基准题库管理（静态基准 + 运行期覆盖）/ 单题沙盒试跑（零生产写入、不发微信）/ 线上失败样本只读脱敏回流」4 个页签；同步生成独立单文件交互演示页 [eval.html](docs/dashboard-demo/eval.html) 与 `wechat-relay.service` 只读挂载配置。详见 [Step 6 评测方案](docs/STEP6-EVALUATION-PLAN.md)。

### 2026-11-30 · 第七步：多提供商模型配置文件、主备回退链、推理强度与前端配置面板

- **后端受限配置与官方 OpenAI SDK 统一路由**：新增 [model_config.py](support_backend/model_config.py) 与 [llm_client.py](support_backend/llm_client.py)，将模型配置收敛至服务器受限目录 `/var/lib/private/wechat-relay/models.json`（`0600` 原子写入、`SUPPORT_MODELS_CONFIG_PATH` 可覆盖；文件未建前自动从 `/etc/wechat-relay.env` 派生）。支持多提供商（`openai_chat` / `systemone`）、多模型、推理强度（`reasoning_effort`: `default/none/low/medium/high`，兼容 `openai_reasoning_effort` 与 `deepseek_thinking` 并在遇 `400/422` 时自动降级重试）及 5 大业务槽位（`tier1_decision`、`tier2_rag_chat`、`preset_workflow`、`eval_judge`、`rag_embedding`）主备有序回退链；`rag_embedding` 严格禁止跨不同 `model_name` 运行时回退以保护 `index_v2` 向量空间。
- **Tier 1b 跨协议回退与全链路热重载**：当主选 `/v1/systemone`（`decision-model-preview`）超时或返回 502 时，自动回退至配置的普通 OpenAI Chat 模型以结构化 JSON 完成 `route` / `preset_id` / `case_relation` 路由判定；[knowledge.py](support_backend/knowledge.py)（RAG 合成与澄清改走统一 `openai` SDK，保留 LlamaIndex 向量检索）、[responder.py](support_backend/responder.py)、[preset_workflow.py](support_backend/preset_workflow.py)、[eval_runner.py](support_backend/eval_runner.py)、[eval_workspace.py](support_backend/eval_workspace.py)、[monitor.py](support_backend/monitor.py) 与 [relay_receiver.py](relay_receiver.py) 均已接入热重载 `ModelRegistry` / `UnifiedModelRouter`。
- **管理员模型配置前端**：新增 [dashboard_models.py](support_backend/dashboard_models.py) 并在 [dashboard.py](support_backend/dashboard.py) 挂载 `/dashboard/admin/models`（侧边栏「模型配置」，仅管理员可见，密钥仅掩码展示、留空编辑保留原值），支持提供商管理、模型与推理强度管理、槽位主备组合热生效与单模型一键连通测试。详见 [Step 7 模型配置方案](docs/STEP7-MODEL-CONFIG-PLAN.md)。
- **2026-11-30 · 内置 API 与服务运行监控页（`/dashboard/admin/monitor`）**：新增 `service_health_checks` 表（`SCHEMA_VERSION = 6`）、探测与定时轮询引擎 [monitor.py](support_backend/monitor.py) 与阅览室风格渲染器 [dashboard_monitor.py](support_backend/dashboard_monitor.py)，仅监控 8 项内置项目依赖（微信公众平台 API、Tier 1b 决策模型、Tier 2 RAG LLM、Tier 2 Embedding、微信云托管、SQLite WAL、Tier 2 向量索引与预设、消息合批调度管道）以消除自定义 URL SSRF 风险；后台默认每 5 分钟执行低成本轻量探活并保留 14 天历史，页面支持 24h 在线率与延迟趋势图、心跳状态条、近 24h 线上调用异常联动，以及按需手动触发单服务或全部 AI 的「深度验证」（真实最小推理请求）。详见 [内置服务监控方案](docs/SERVICE-MONITOR-PLAN.md)。
- **2026-11-30 · 浏览器桌面通知与人工回复实时提醒**：新增 [notifications.py](support_backend/notifications.py)、`SupportStore.poll_manual_reply_notifications` 与受权限保护的脱敏增量轮询接口 `GET /dashboard/notifications/poll`（严禁返回 OpenID / `account_id`，按 `staff_case_messages.item_id` 游标增量拉取仍在 `open` 状态的读者私信，自动归类「紧急事项 / 智能客服兜底 / 需人工跟进 / 读者追问 / 待人工回复」并排除自动结案致谢）；在全部已登录工作台侧边栏挂载浏览器通知开关与手动测试按钮（检测 `Notification` API 与安全上下文，不支持或被拦截时优雅降级为页内非阻塞提醒与实时待办角标，通过 `localStorage` + `tag` 实现多标签去重，点击直达 `/dashboard/librarian?view=cases#case-{id}` 并自动展开对应工单），保持严格 SHA-256 CSP 合规。详见 [浏览器通知设计](docs/BROWSER-NOTIFICATIONS.md)。
- **2026-12-01 · 全仓审计安全与稳定性集中修复 + 独立 Review 回归清零**：基于全仓代码审计与后续独立 4 路 `ponytail-review`，分三轮独立 `git worktree` 并行完成全部修复并全量合入：
  - **紧急求助重构**：[filters.py](support_backend/filters.py) 精简为极简无歧义离线硬正则（真火情/爆管/医疗急救/人身被困，排除找书/储物柜/校园卡等日常场景），并在 [responder.py](support_backend/responder.py) Tier 1b Decision Model 同次请求中新增 `route="emergency"` 语义路由（0 额外延迟，命中即发紧急联系方式并建 `emergency` 工单）。
  - **72 小时已结案工单语义续聊**：将已结案工单重开与续聊窗口由 2 小时扩至 **72 小时（`SUPPORT_CLOSED_REOPEN_WINDOW_SECONDS=259200`）**，[db.py](support_backend/db.py) `get_latest_active_staff_case` 按 `open -> 近 24h replied -> 近 72h closed` 向 Decision Model 透传上下文（由模型语义判 `same_case_followup` 才重开、`same_case_ack` 静默忽略、`new_topic` 走正常问答），并为 `default_same_case_matcher` 兜底显式透传对应窗口。
  - **安全、并发与存储加固**：[shared.py](support_backend/shared.py) 统一防 IDNA 绕过的 SSRF 校验、保护已存在父目录权限的原子写、等长替换 JSON 解析与嵌套 `<think>` 剥离；[support_backend/__init__.py](support_backend/__init__.py) 切至 PEP 562 懒加载；[Dockerfile](Dockerfile) 切非 root `USER app` 并监听 `8080`；[db.py](support_backend/db.py) 补齐 `daily_inbound_stats` 老库一次性回填与按日取 max、PBKDF2 锁外二次校验 `password_hash` 与最新角色、12 个缺失索引、收件箱跨读者与多轮工单隔离、单调递增 `preset_drafts` 乐观锁；[dashboard.py](support_backend/dashboard.py) 加模板发布 `asyncio.Lock`、6 个 RAG POST 路由捕获 `ArticleArchiveError`、改密校验 `valid_password`、清旧 `/dashboard` `page_size` Cookie、修单段微进度条 100% 回归、LRU 按 `ip`/`ip_user` 限流、多标签通知游标防倒退与 `queueDirty` 刷新；[rag_pipeline.py](support_backend/rag_pipeline.py) 改用 `mark_staged_files_promoted` 墓碑与预检 `manifest.json`；[decision_client.py](support_backend/decision_client.py)/[monitor.py](support_backend/monitor.py)/[model_config.py](support_backend/model_config.py) 补齐响应体上限、解码容错与 `--env-file` `allow_private` 透传。详见 [2026-12-01 审计修复计划](docs/AUDIT-REMEDIATION-2026-12-01.md)。
- **2026-12-01 · 管理员运行日志页（`/dashboard/admin/logs`）与四级结构化日志体系**：新增 `system_logs` 表（`SCHEMA_VERSION = 7`，默认保留 7 天 / `debug` 保留 3 天 / 上限 50,000 条并接入 `SupportPipeline.purge_expired_now` 定期清理）、统一脱敏日志中心与标准库桥接 [runtime_logs.py](support_backend/runtime_logs.py)（严禁落盘密钥/Token/URL query/原文与明文 OpenID，OpenID 自动转不可逆短哈希 `r#<8hex>`）及阅览室风格日志页 [dashboard_logs.py](support_backend/dashboard_logs.py)。全链路覆盖四级日志：`info` 记录带 `flow_stage` 流转标注的所有重要信息流（入站 → Filter → 队列/抢占 → Tier 1a/1b 决策 → Tier 2 RAG → 工单流转 → 微信出站/影子留存，以及模型主备接管、索引热重载、模板发布与后台鉴权）、`debug` 记录细粒度参数与召回详情、`warning` 记录降级/重试/拒收/限流告警、`error` 记录候选耗尽/链路崩溃/索引失败/依赖不可用及未捕获 HTTP 500 严重错误；支持四级筛选、模块/时间/关键词检索、点击 `seq`/`batch`/`case` 一键串联追踪完整信息流、5 秒可开关实时增量刷新（`/dashboard/admin/logs/feed`）及受 CSRF 保护的过期/`debug` 清理（`/dashboard/admin/logs/purge`），同步重建宋体子集至 820 字。详见 [运行日志页方案](docs/SYSTEM-LOGS-PLAN.md)。
- **2026-12-01 · 智能客服与评测全链路并发限流、瞬态退避等待与精准上游错误码透出**：针对全量评测及多读者并发易触发中转 `429` 限流且诊断仅显示笼统 `decision_route=error`/`tier2_error_fallback` 的痛点，在 [model_config.py](support_backend/model_config.py) 为 `ProviderConfig` 新增热重载 `max_concurrency`（默认 `2`，范围 `1..64`，`/dashboard/admin/models` 可视化配置，环境变量 `SUPPORT_LLM_MAX_CONCURRENCY` 兜底）；在 [llm_client.py](support_backend/llm_client.py) 落地按 `(origin, api_key_hash)` 共享的 `_DynamicConcurrencyGate`（线上客服、评测、模板工作流共享并发闸门）与先故障切换、全链瞬态失败（`http_429`/`502`/`503`/`504`）后锁外退避重试（尊重 `Retry-After` 并受上限保护，记录 `llm.backoff_wait`）；在 [pipeline.py](support_backend/pipeline.py) 与 [relay_receiver.py](relay_receiver.py) 新增线上分诊并发上限 `SUPPORT_MAX_CONCURRENT_TRIAGE`（默认 `4`）；全链路打通精准上游错误码（`DecisionClientError.reason_code`、`KnowledgeError.detail_code`/`full_code`、`TriagePlan.decision_error_code`/`tier2_error_code`、`eval_schema.grade_case_outcome` 与 `/dashboard/eval` 诊断徽标及沙盒轨），并将评测默认并发降至 `1`（网页端开放 `concurrency=1/2/4` 与 `retry_errors=0/1/2` 含指数退避等待，CLI 补充 `--delay`）。
- **2026-12-02 · 自定义提供商接入协议支持 OpenAI Responses API（`openai_responses`）**：在 [model_config.py](support_backend/model_config.py)、[llm_client.py](support_backend/llm_client.py)、[knowledge.py](support_backend/knowledge.py)、[monitor.py](support_backend/monitor.py) 与 [dashboard_models.py](support_backend/dashboard_models.py) 完整打通 `openai_responses` 协议；提供商池与模型内联自定义提供商下拉均支持选择 `OpenAI Responses (openai_responses)`，底层通过官方 `openai` SDK `client.responses.create` 将 `system`/`user` 原样传入 `input`（兼容 `text.format={"type": "json_object"}` 关键词校验）、映射 `reasoning.effort`、共享 `normalize_openai_base_url` 规范化结尾 `/responses` 路径、防空遍历 `output` 规避 SDK `output_text` 空值 `TypeError`、`400/422` 渐进参数降级（自动剥离推理模型不支持的 `temperature`）及全槽位/跨协议决策回退与服务监控深度探活。
- **2026-12-02 · 模型配置收口至 `models.json` 与 `build-index --models-config`**：从 [deploy/wechat-relay.env.example](deploy/wechat-relay.env.example) 移除模型端点/密钥环境变量，确立默认无模型冷启动 + 管理员 `/dashboard/admin/models` 后台录入并热激活的单一事实源；同时在 [knowledge.py](support_backend/knowledge.py) 的 `build-index` CLI 新增 `--models-config` 参数读取最新 `models.json`（保留 `--env-file` 入口，两参均缺省时自动探测 `SUPPORT_MODELS_CONFIG_PATH`），并抽离公共 `load_env_map` 至 [shared.py](support_backend/shared.py)。
- **2026-12-02 · 拆分 `greeting` 问候与 `vague_complaint` 模糊抱怨引导路由**：在 [filters.py](support_backend/filters.py) 将常见孤立问候（`你好`/`您好`/`在吗`/`hi`/`hello`/`哈喽` 等）从 `invalid` 拆分为 `greeting`（[pipeline.py](support_backend/pipeline.py) 零延迟直返 `GREETING_REPLY`，不建单）；在 [responder.py](support_backend/responder.py) Tier 1b 决策路由新增 `greeting`（兜底问候变体，直返 `GREETING_REPLY`）与 `vague_complaint`（识别如「SB网络」等笼统情绪宣泄，安抚并引导以「反馈：……」提交具体情况或补充细节，`VAGUE_COMPLAINT_REPLY`，不建单），同步联动 [db.py](support_backend/db.py)、[dashboard_inbox.py](support_backend/dashboard_inbox.py)、[dashboard_charts.py](support_backend/dashboard_charts.py) 与 [eval_schema.py](support_backend/eval_schema.py)。
- **2026-12-02 · 五处 Fallback 链路加固（出站重试补单 / Tier 2 紧急出口 / 单模型超时重试 / 云托管三败兜底 / 崩溃建单补发）**：① [relay_receiver.py](relay_receiver.py) `_WeChatDirectClient.send_text` 对瞬态网络/超时增补 `0.5s` 短退避重试 1 次，[pipeline.py](support_backend/pipeline.py) `_deliver_reply` 在自动问答出站失败且无关联工单时自动补建 `staff_todo`（不二次发信防循环）；② [knowledge.py](support_backend/knowledge.py) 与 [responder.py](support_backend/responder.py) 为 Tier 2 RAG 新增 `emergency` 出口（`tier2_emergency` 下发 `EMERGENCY_CONTACT_REPLY` 并建 `emergency` 工单，同步 [db.py](support_backend/db.py) 与 [eval_schema.py](support_backend/eval_schema.py)）；③ [llm_client.py](support_backend/llm_client.py) 在单候选槽位遇 `timeout` / `transport_*` 时增加 1 次短退避重试（决策 `0.5s` / 对话与向量 `1.0s`），多候选槽位仍优先切换不额外拖延；④ [app.py](app.py) 记录同 `MsgId` 转发失败次数，第 1–2 次返 `502` 触发微信重推，第 3 次对文本消息下发静态维护与人工电话提示并返 `200`；⑤ [pipeline.py](support_backend/pipeline.py) `_escalate_failed_batch` 建单后 best-effort 补发 `FALLBACK_TEMPLATE_REPLY`。

## Reference

- [消息与事件推送介绍](https://developers.weixin.qq.com/doc/subscription/guide/dev/push/)
- [接收事件推送](https://developers.weixin.qq.com/doc/subscription/guide/product/message/Receiving_event_pushes.html)
- [获取聊天记录](https://developers.weixin.qq.com/doc/subscription/api/customer/message/api_getmsglist)
