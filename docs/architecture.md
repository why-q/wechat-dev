# 系统架构与消息处理链路

系统采用**「微信云托管极简转发 + 自建服务器全栈处理」**两段式架构：

- **微信云托管（`app.py`）**：仅接收 `/wechat` 回调并在 5 秒窗口内同步转发至自建后端，不运行模型、不持久化读者数据。只有收到 3 次明确拒收回执，且同一 `MsgId` 没有仍在进行的转发请求，才尝试发送静态维护与人工电话提示（仅文本消息，可通过 `WECHAT_MAINTENANCE_FALLBACK_REPLY` 覆盖）。微信确认发送成功后返回 `200`。明确拒收时返回 `502`，后续回调可重新转发。发送超时或结果未知时返回 `502`，不会重复发送维护提示。
  - 转发超时、连接中断、`5xx`、无效或含糊回执均视为结果未知，默认返回 `502`。启用 `WECHAT_FORWARD_FAIL_OPEN=true` 时按配置返回 `200`，但不另发维护回复。同一 `MsgId` 曾有未知结果时，后续明确拒收也不再触发维护回复。缺少有效 `MsgId` 时不计数、不发维护回复。
  - 状态仅存在单个进程内存，最多 500 条，不跨重启或副本共享。在途状态不会被淘汰。容量用满时，未知、已接收或已发维护的记录在最后一次请求结束 5 分钟后可被回收，明确拒收计数也可能被淘汰。若 500 条均不可安全淘汰，新 `MsgId` 不计数。
- **自建服务器（`relay_receiver.py`、`support_backend/`、`frontend/`）**：仓库中的 `wechat-relay.service` 与 Nginx 配置样例指向 `wechat-dev.997881.xyz`。后端承载前置过滤、调度合批、分层问答、工单流转、直连 `custom/send` 回发和工作台路由，`frontend/` 提供工作台服务端渲染与界面资源。

### 旧单机应急回切

旧服务的调试看板 `/` 和 `/messages` 只允许本机直连。域名反代或代理头会使请求返回 404。远程转发必须使用 HTTPS 直达最终接收地址，不能依靠重定向。

回滚到旧单机服务时，使用与回调代码同版本的 [wechat-dev-test.service](../wechat-dev-test.service)。该服务将 [frontend/local/](../frontend/local/) 只读挂载到 `/srv/wechat-dev-test/frontend/local/`，本机看板需要其中的 HTML、CSS 和 JavaScript，不依赖馆员工作台。

本机看板显示「送达状态未确认」时，微信可能已收到发送请求。请先核对微信后台，避免重复发送。`/messages` 对应的 `reply_status` 为 `unknown`。

`wechat-dev-test.service` 使用 `WECHAT_LOCAL_REPLY_STATE_DIR` 指定的服务状态目录。启用本地问答且关闭转发和云推送时，旧服务先把待回复文本写入 `local-replies.sqlite3`，再确认微信回调。进程运行期间，发送前失败的任务会以 1 秒为起点逐次翻倍重试，间隔最多 60 秒；退避等待时，新入队消息仍可唤醒消费者并优先处理。进程重启后，尚未开始发送的任务会重新进入处理队列。系统在请求微信发送前领取任务并清除问题原文和收件人。请求开始后若进程退出或送达状态未知，任务不会自动重发，需先核对微信后台。去重记录在启动和处理任务时清理，保留最近 24 小时内最多 4096 条。

`restart-wechat-dev-test.sh` 只重启本机 8000 端口的旧服务，不会切换微信流量。`rag=disabled` 表示本地问答已关闭，`rag=initialized` 表示本次已加载问答模块。初始化失败或未找到本次启动结果时，脚本会报错。

切换前保存公众号当前接入设置，确认旧服务采用签名回调、已关闭转发、已开启本地自动回复并成功加载索引。用专用测试账号验证 HTTPS `/wechat` 的签名校验与实际回复，再将公众号消息接入切换到该地址。云托管的 `/relay/wechat` 使用不同的请求格式，不能直接转到旧服务。恢复时先验证中继收发，再恢复原接入设置，用测试账号确认仅收到一条回复。

## 整体流程

```mermaid
flowchart TD
    A([收到消息或事件]) --> B{前置过滤 filters.py}
    B -->|unsupported / invalid| IGN([仅入库审计])
    B -->|gray_enroll| ENR[切换灰度名单状态并回执（含静态名单）]
    B -->|greeting| GRT[直接生成问候语]
    B -->|emergency| EMG[建 emergency 工单 + 热线回复]
    B -->|feedback| FB[写 feedback_records + 回执]
    B -->|human_request| HR[直接登记 staff_todo，不进入 AI 分诊]
    B -->|question| SCH[即时抢占 / 可选防抖合批]

    SCH --> T1A{"Tier 1a：1.* 别名 / 自学习词库"}
    T1A -->|命中| M[直返固定答案]
    T1A -->|未命中| T1B{"Tier 1b：决策模型路由<br/>含活跃工单续接判定"}
    T1B -->|same_case_followup| APP([追加工单或重开 72h 内已结工单])
    T1B -->|same_case_ack| ACK([自动结案 / 静默确认])
    T1B -->|feedback 且置信度达标| FB
    T1B -->|greeting / vague_complaint / unknown 且置信度达标| DIRECT[直返对应引导语，不建单]
    T1B -->|emergency 且置信度达标| EMG
    T1B -->|preset 命中且双置信度达标| M
    T1B -->|staff_action / 紧急或澄清置信度不足 / 已追问仍不明确| FBK[先建 staff_todo + 兜底模板]
    T1B -->|clarify 达标且未追问| CLR[同一问题只追问一次]
    T1B -->|public_qa 无预设 / 低置信直返 / 超时降级| T2{"Tier 2：0.* 向量检索 RAG"}

    T2 -->|充分依据| LEN{"字数 > 220?"}
    LEN -->|否| M
    LEN -->|是| LONG[简短结论 + 来源 URL 与小节标题]
    T2 -->|emergency| EMG
    T2 -->|需澄清且未追问| CLR
    T2 -->|无依据 / 异常 / 澄清超限| FBK
```

现场处置事项先进入流通部工单。确需校区但读者未说明时只追问一次；读者补充校区或楼层后更新原工单并保留对话，不新建工单或自动改派。新事项不继承旧事项的校区。校区标签不决定队列或访问权限。

`BASE.md` 提供馆内常识，帮助分诊和公开咨询理解校区简称与口语，不作为公开引用。图书预约等两校区通用的问题直接回答，不追问校区。现场问题需要地点时，读者用简称或带错字的说法补充校区，系统结合待确认工单判断。只说明楼层的，保留补充内容，校区仍待确认。读者明确另问其他业务，不沿用原单地点。

服务台联系方式只处理明确的窄范围问题：从动态公开检索结果中提取联系方式，所需校区均有且各自只有一条无歧义证据时，按读者指定校区回答或并列回答两校区；证据缺失或冲突时不猜号码，转人工。其他问题继续走通用 RAG。

工作台由流通部从工单转派给其他部门，保留原编号和对话。未建单的私信先转人工建单。其他部门只能处理本部门承办工单，并将原单退回流通部，不得横转。工单转派不改变 `open`、`replied`、`closed`、`ignored` 状态。

## 1. 前置过滤与动态规则目录（`filters.py` + `filter_rules.py`）

结构化协议检查（非文本、空文本、纯 URL、表情/标点剥离、环境变量灰度口令）保留在 `filters.py`；业务词集、正则与文案统一托管于 `/var/lib/private/wechat-relay/` 下的可写 Markdown 根目录，支持零停机热重载（必需槽位损坏时自动回退内置默认并在健康监控告警）：

- **过滤规则**（`SUPPORT_FILTERS_DIR` / `FilterRuleCatalog`）：8 组内置前置过滤与续接兜底规则 + 自定义规则。
- **固定模板**（`SUPPORT_TEMPLATES_DIR` / `TemplateCatalog`）：10 个系统必需模板（含 AI 答复提示）+ 自定义模板。
- **LLM 提示词**（`SUPPORT_PROMPTS_DIR` / `PromptCatalog`）：8 个系统必需提示词（决策、RAG、澄清、模板生成/自审/双审、评测裁判）+ 自定义提示词。
- **业务策略**（`SUPPORT_POLICIES_DIR` / `PolicyCatalog`）：4 类系统策略（自学习准入护栏、脱敏与公有联络保留、文章清洗、站点品牌与长文出处格式）+ 自定义策略。

前置过滤有以下 8 种结果。表格按结果说明，不代表规则执行顺序：

| 分类 | 触发条件 | 动作 |
|---|---|---|
| `unsupported` | 非文本（`event:VIEW`、图片、语音等）或孤立链接（纯 URL / `MsgType=link`）；图片静默入收件箱并待关联，孤立链接在 `SUPPORT_CONTEXT_MEDIA_WINDOW_SECONDS`（默认 `180s`）内自动并入后续文字分诊，已有活跃批次/澄清/工单时直接追加 | 仅入库审计 / 上下文关联 |
| `invalid` | 空白、纯标点/Emoji（含变体选择符与 ZWJ）、微信表情包等不支持占位文本（`[收到不支持的消息类型，暂无法显示]` / `【…】` / 英文变体）、自学习无效短句与测试词 | 仅入库审计（不触发模板/AI/工单） |
| `greeting` | 孤立问候（`你好`、`在吗`、`hi` 等，含自学习问候词） | 未被人工接管时直接回复问候语，不建单 |
| `gray_enroll` | 整句匹配服务端环境变量 `SUPPORT_GRAY_ENROLL_KEYWORD`（未设默认关闭） | 名单外加入、名单内退出；静态名单成员也可退出并重新加入，同一微信消息重试不会重复切换 |
| `emergency` | 无歧义硬正则（火情、爆管、急救、人身被困，排除找书/储物柜/校园卡等） | 建 `emergency` 工单并立即回复热线 |
| `feedback` | 非紧急建议、表扬；发送 `反馈：具体问题` 或 `反馈:具体问题` 时优先登记反馈，即使说明含问句，紧急情况仍优先 | 写入 `feedback_records` 并回执，不进入 AI 分诊 |
| `human_request` | 用户发送「人工」等明确转人工口令 | 直接登记 `staff_todo`，绕过 AI；新显式请求回执一次，同一会话的后续咨询由人工接管，不重复回执。私信时间线包含首次请求前 48 小时内仍保留、且在其他工单最后一条消息之后的同账号同读者记录及其回复。 |
| `question` | 其余有效文本 | 进入问答调度管道 |

## 2. 调度合批与提交屏障（`pipeline.py`）

- **去重**：按 `(account_id, MsgId)` 幂等去重；线上分诊受 `SUPPORT_MAX_CONCURRENT_TRIAGE`（默认 `4`）并发限流。
- **即时抢占模式（默认，`SUPPORT_MERGE_ENABLED=false`）**：普通咨询立即分诊，发送前读者补充问题就合并重判。判断为明显没说完时，等待读者补充 30 秒。补充后立即重判；到期仍未补充的咨询优先使用空出的分诊名额，不再为同一版本等待。已交给微信发送的消息不能撤回。
- 旧部署需检查环境变量。默认不限制抢占次数。显式配置非负的 `SUPPORT_IMMEDIATE_MAX_PREEMPTS` 后，抢占受次数和 `SUPPORT_MAX_WAIT_SECONDS`（默认 15 秒）限制，超限后新消息排队。设为 `0` 则不抢占。
- **防抖合并模式（可选，`SUPPORT_MERGE_ENABLED=true`）**：读者连续发消息时，默认等 5 秒没有新消息再一起处理，从第一条算起最多等 15 秒。不同读者的到期批次可以并行分诊，同一读者的批次按序处理。
- **历史维护与批次操作**：清空或恢复历史会先请求取消可取消的任务，再等待在途防抖派发和已开始的回复发送。私信逐条入库，整批转派、转人工或忽略时按当前批次成员核对，过期操作不会修改资料。单条忽略不丢弃同批剩余问题，未完成的分诊会重判剩余问题。忽略关联紧急工单须明确确认误报。
- **私信回复与工单进度**：私信回复只标记所回复的消息，不改工单状态。馆员可回复撰写时已看到的消息；期间新增的消息不会标记为已回复。从工单发出的回复只更新该工单，不改变其他工单的状态。
- **停机与重启恢复**：中继进入停机流程后，客服管线默认给在途任务 5 秒完成，超时后请求取消。systemd 的服务停止超时为 30 秒。重启后自动恢复 `processing`/`queued` 及已 `flushed` 但缺失 `triage_runs` 的批次。
- **回调日志**：日志旁的私有 SQLite 索引（默认 `.relay-events.jsonl.sqlite3`）保存消息编号、文件位置和待导入的原始回调。保留日志和索引，限制为服务账号读写。启动时补录当前历史代次中已落盘但未导入的回调。清空或恢复历史后，旧代次的回调不再补录。
- **发送回执**：分诊结果与待发内容一起保存。重启时重新核对待发回复的上下文，已过期或已被人工接手的回复会取消。发送中断或回执不明时，先在微信后台核对，系统不会自动重发。恢复历史备份不会重发快照内的待发回复。
- **显式转人工**：原子创建 `staff_todo`，将未完成的提问批次并入工单，取消可取消的在途任务并阻止过期提交；已启动的模型请求可能无法撤回。

## 3. 工单续接、分层问答与自学习词库

### 工单续接（`responder.py`）
- **会话接管**：同一会话有待办或等待读者的人工工单时，普通咨询不再自动答复。读者先请求人工、再说明问题时，首批问题补入当前人工工单，作为工单主题。首次追问起，业务主题相同时优先用当前工单判断是否续接，不因旧单的提问措辞更相似而改选旧单。明确追问另一件事仍可续接对应旧单。两校区通用的咨询也可续接原单；另问无关问题则单独建单。紧急求助仍优先处理。全部结案或忽略后恢复自动回复。超过 24 小时无有效交流的新会话也恢复，若续接旧单则再次接管。
- **消息理解**：普通分诊可参考过去 24 小时的有效读者留言和成功回复，不限制轮数。已忽略内容、草稿和发送失败或未确认的回复不作历史依据。工单私有上下文只用于对应事项，不作为公共知识。
- **第 1 层（语义续接）**：分诊可参考待办、等待读者和 72 小时内已结案的工单。当前会话外、超过续接窗口（默认 24 小时）的工单只用于识别明确追问。若模型判定本轮是独立的公共咨询，旧单又没有明确的话题匹配，则优先回答本轮，不续接旧单。紧急工单不因读者致谢自动结案。已忽略的工单与私信不参与续接。
- **第 2 层（降级兜底）**：仅决策模型不可用时退回保守关键词/追问词匹配。

工单续接使用对应工单的读者留言和已确认发出的馆员回复；会话历史还包含已成功发送的智能客服答复。内部结案说明和转派理由不发送给模型，工单重开后也不例外。

### 部门账号与读者数据范围

部门归属独立于管理员、馆员角色和操作权限。导入名单时，新账号默认获得 `view_workbench`、`reply_reader`、`close_case`、`draft_preset` 四项权限，不获得 `review_preset`。名单账号只用汕大单点登录；首次登录时，未分配部门的馆员须先选择部门，有工作台查看权限才可进入工作台。`other` 与其他普通部门使用相同权限规则。管理员可调整或撤销权限；撤销全部权限后，名单账号进入待授权页。重复导入仅补充新邮箱，不重置已有账号。

`view_workbench` 允许查看全部读者私信、历史、附件和意见反馈，也能打开分流航图。`reply_reader` 允许在私信里回复，包括已转派的对话；只有当前承办部门及管理员可以更改关联工单。新工单默认归流通部，校区只标记事项。工单详情、内部备注、流转和通知按当前承办部门隔离，管理员保留全局权限。有 `draft_preset` 的馆员可生成草稿，公共模板不按部门隔离。旧数据库账号的部门由管理员在账号页分配；环境变量共用馆员账号如需承办工单，须由管理员创建并分配独立账号。

### Tier 1 与 Tier 2 分流（`presets.py` / `knowledge.py`）
- 启动时若部分种子文件迁移失败，服务继续运行。系统日志 `assets.migration_failed` 会列出失败类别、数量及前 10 个文件名。修复源文件或目录权限后重启，服务会重试未完成的类别。
- **运行时单一可写根目录**：首次启动从 `rag-poc/corpus/` 初始化语料和固定答案，从 `data/seed-assets/` 初始化模板、过滤规则、提示词、策略和评测题库。已初始化的类别记入 `.seed-state.json`，不再从种子自动补回已删除的内容。部署模板把可写资料放在 `/var/lib/private/wechat-relay/`：`1.*` 固定答案读取 `SUPPORT_DYNAMIC_PRESETS_DIR`（`presets/`），`0.*`/`9.*` 语料读取 `SUPPORT_DYNAMIC_CORPUS_DIR`（`corpus/`）。相应类别尚未初始化时，加载器同时考虑只读种子目录与已有的运行时文件。
- **Tier 1a（精确别名与自学习直返）**：对问题与 `aliases` 执行对称归一化（`NFKC`、空白折叠、去句末标点、大小写折叠），按优先级匹配手工 `1.*.md` `aliases`（`exact_alias`）→ 已生效自学习精确词（`learned_exact`）→ 已审核锚定正则（`learned_regex`）。
- **Tier 1b（决策路由）**：按 `models.json` 中 `tier1_decision` 槽位的主备顺序调用，可混排 `/v1/systemone`、`openai_chat` 和 `openai_responses`（见 [model-config.md](model-config.md)）。一次请求判定路由、预设，以及有候选工单时的续接关系。按路由检查置信度；Chat 和 Responses 可省略置信度，省略时不按阈值拒绝：
  - `public_qa` 命中 `preset_id` 须同时满足 `route >= SUPPORT_ROUTE_PRESET_MIN_CONFIDENCE`（`0.60`）且 `preset >= SUPPORT_PRESET_MIN_CONFIDENCE`（`0.65`），否则降级 Tier 2；
  - `feedback` 须 `>= SUPPORT_ROUTE_FEEDBACK_MIN_CONFIDENCE`（`0.60`），识别非显式关键词的口语改进建议或表扬并入 `feedback_records` 与回执，否则降级 Tier 2；
  - `greeting` / `vague_complaint` / `unknown` 须 `>= SUPPORT_ROUTE_DIRECT_MIN_CONFIDENCE`（`0.65`）方直返模板且不建工单，否则降级 Tier 2；
  - `clarify` 须 `>= SUPPORT_ROUTE_CLARIFY_MIN_CONFIDENCE`（`0.40`），低置信度降级 `staff_action`；
  - `emergency` 须 `>= SUPPORT_ROUTE_EMERGENCY_MIN_CONFIDENCE`（`0.35`）下发热线并建 `emergency` 工单，低置信度降级普通 `staff_todo`；`staff_action` 先建 `staff_todo` 再发兜底模板。
  - 分诊审计的 `triage_runs.decision_confidence` 随分支记录对应置信度，例如预设匹配、路由或工单关系置信度。
- **Tier 2（仅 `0.*` 公开语料 RAG）**：仅收录 `0.` 前缀文档，提取 `source` 并剥离 YAML，按 `MarkdownNodeParser` + `SentenceSplitter(512, 80)` 分块，默认 `top_k=4`、`min_score=0.2`。剔除模型裸链，严格依据命中节点元数据核对出处；超 `220` 字时返回简短结论 + 按站点策略格式化的来源与小节标题。支持 `emergency` 出口（`tier2_emergency`）；根据过去 24 小时内成功发出的追问判断是否已澄清。同一问题追问后仍不明确就转人工，新问题独立处理。开启 `SUPPORT_RAG_PRESET_SCAN_ENABLED=true`（默认关闭）时，Tier 2 命中回复可复用 `maybe_scan_preset_draft` 生成待双审 `1.*` 草稿。
- **AI 答复提示**：仅 Tier 2 答复附加，可在「知识与规则 → 固定模板」编辑；提示正文上限 600 UTF-8 字节，整条消息上限 1800 字节。旧运行目录缺少此模板时使用内置文案，首次保存后持久化。

### 自学习词库闭环（`learned_rules.py`）
- **覆盖目标**：覆盖无工单固定分流目标 `preset`、`greeting`、`vague_complaint`、`unknown` 与 `invalid`。紧急事件和普通人工核查不自动学习。
- **上下文限制**：有对话历史时，只有模型高置信度确认本轮可以独立理解，才允许采集。依赖前文的追问不作为全局触发词。
- **现场处置**：只匹配审核通过的整句精确词。没有匹配时由 AI 判断，不再按冷热、设备和场所词语的组合判定。AI 可提交未指定校区的短句作为候选，必须人工批准，不按读者数量自动生效。校区补充和正在续接的工单不作为新词来源。
- **捕获与晋升**：仅单条消息、非澄清轮、无活跃工单且决策来自 `systemone` 时捕获（候选下限 `0.65`）。开启 `SUPPORT_AUTO_LEARN_ENABLED`（默认 `true`）后，精确词需要至少 `SUPPORT_LEARN_AUTO_MIN_READERS`（默认 `2`）位独立读者各自达到高置信度（`SUPPORT_LEARN_AUTO_MIN_CONFIDENCE=0.92`，预设路由 `>=0.90`）才能自动生效。读者按加盐哈希去重。低置信度样本和旧库中无法核实置信度的样本仍计入人工审核统计，不计入自动晋升人数。
- **安全护栏与熔断**：精确词要求归一化后 `2–18` 字，拦截换行、URL、`《》`、`>=5` 位数字、邮箱及策略定义的个人/安全/报错词，并检查别名与 `denylisted`/`revoked` 冲突；锚定正则（`^...$`、`<=120` 字、防 ReDoS/未受保护通配符）仅限人工批准且需通过确定性评测回归门控。在后台分诊审计对自学习命中标误判时，自动置为 `revoked` + `denylisted` 并立即热卸载。

## 4. Fallback 加固、多模态边界与出站灰度

- **先建单再发信**：需人工介入的分支先写 `staff_cases` 再发信；`_escalate_failed_batch` 崩溃建单后 best-effort 补发兜底模板。
- **微信直连重试与补单**：`_WeChatDirectClient.send_text` 与 `send_image` 的 `custom/send` 仅对明确拒绝的 token 错误（`40001`/`40014`/`42001`）刷新令牌并重试；超时等结果不确定时不重发。图片 `media/upload` 仍在瞬态网络错误或超时后重试 1 次（`0.5s`）。自动问答出站失败且无关联工单时自动补建 `staff_todo`（不二次发送原回复，避免循环）。
- **多模态边界（`media.py`，AI 不接触图片）**：
  - 微信云托管无需改动：`raw_body` 完整转发，后端直接解析 XML/JSON 中的 `link`（`Title`/`Description`/`Url`，仅放行 `http(s)`，不抓取外网正文）与 `image`（`MediaId`/`PicUrl`）。
  - 表情包以 `MsgType=text` 固定占位文本（`[收到不支持的消息类型，暂无法显示]` / `【…】` / 英文变体）送达，前置归为 `invalid` 静默入库。
  - 真实 `image` 消息异步从 `cgi-bin/media/get` 拉取（失败时仅对微信官方图床白名单 `PicUrl` 回退），校验 JPEG/PNG/GIF/WebP 魔数（上限 10 MB），以扁平 UUID 存于 `SUPPORT_MEDIA_DIR`（默认同级 `media/`，目录 `0700`、文件 `0600`）。
  - 待下载图片随消息入库，按到达顺序逐张处理。重启后继续下载未完成的图片。历史维护失败时，已领取的图片仍能保存。清空或恢复成功后，旧下载结果会被丢弃。
  - 在 `SUPPORT_CONTEXT_MEDIA_WINDOW_SECONDS`（默认 `180s`）内先发链接后打字自动将链接摘要拼入分诊上下文；先发图后打字则仅在转人工建单/续单时自动挂入工单时间线；已有 `open` 或 24h 内 `replied` 工单时发图/发链接直接追加并将 `replied` 切回 `open`。
- **测试名单口令**：向同一服务号发送口令，名单外加入，名单内退出，再发可重新加入。每条新消息切换一次，微信重试同一消息不会重复切换。静态名单也可退出，重启后仍生效。退出回执不受名单限制，退出后按名单外规则处理。馆员仍可手动回复。
- **灰度控制与额度**：未设置影子级别时，`SUPPORT_AUTO_REPLY_ENABLED=true` 且 `SUPPORT_AUTO_REPLY_ALLOWLIST` 或 `SUPPORT_GRAY_ENROLL_KEYWORD` 任一非空，仅白名单（静态 + 动态入组）实发 `custom/send`，其余读者记为 `outbound_replies(status='shadow')`。微信服务号 48h 内 `custom/send` 限 5 条，单条上限 1800 UTF-8 字节。
  - 自动回复与馆员回复共用最近一次读者消息开启的额度。额度耗尽或窗口关闭时，新的自动回复只保留为参考草稿。
- **影子级别**：`SUPPORT_AUTO_REPLY_SHADOW_LEVEL` 留空沿用现有规则。`full` 不自动发送；`templates` 向灰度名单内的读者正常发送各类自动回复，名单外只自动发送无需追问的固定答案。名单外的 RAG 答复与追问只留草稿，追问不进入等待状态。重启恢复待发回复时也按当前级别和名单检查。

## 5. SQLite 存储与留存（`SCHEMA_VERSION = 24`）

默认路径 `/var/lib/private/wechat-relay/library-support.db`（WAL 模式，`0600` 权限）；媒体附件分存同级 `media/`（`SUPPORT_MEDIA_DIR`）与 `staff-feedback-media/`（`SUPPORT_STAFF_FEEDBACK_MEDIA_DIR`），目录 `0700`、文件 `0600`。`staff_cases` 保存承办部门、可选校区及待确认状态；部门归属不由校区推断：

| 分组 / 留存策略 | 表名 | 职责 |
|---|---|---|
| **读者业务历史**（`OPERATIONAL_HISTORY_TABLES`，共 12 张，支持管理员手动清空及备份还原） | `inbound_events` | 全量入站审计、去重、`link_meta_json`、上下文消费标记与忽略标记。私信永久保存 |
| | `media_attachments` | 收发图片的元数据和本地文件随私信永久保存 |
| | `daily_inbound_stats` | 按日聚合统计 |
| | `merge_batches` / `batch_messages` | 活动/排队/已冲刷批次与构成文本 |
| | `staff_cases` / `staff_case_messages` | 紧急与待办工单（`open`/`replied`/`closed`/`ignored`）、承办部门、可选校区与图文/链接时间线 |
| | `staff_case_transfers` | 部门转派与退回记录，含前后部门、操作人、内部理由和时间 |
| | `feedback_records` | 读者非紧急建议与表扬 |
| | `triage_runs` / `triage_feedback` | 全链路分诊审计与误判标注 |
| | `outbound_replies` | 待发、发送中、成功、失败、结果未确认、已取消和参考草稿 |
| **当前待办** | `pending_inbound_work` | 待处理回执和图片下载，随入站消息清理，不打包进后台在线备份 |
| **可恢复配置**（`RESTORABLE_CONFIG_TABLES`，共 8 张；清空历史保留，支持恢复可选同步） | `auto_reply_allowlist` / `static_allowlist_opt_out` | 动态灰度白名单与退出静态名单的记录 |
| | `preset_drafts` | `1.*` 标准模板草稿、双审记录、乐观锁与 `revision_note` |
| | `learned_routing_rules` | 决策分流自学习词库（候选、晋升、命中统计与熔断） |
| | `builtin_template_overrides` | 历史内置模板覆写表（已迁移至 `templates/*.md`） |
| | `announcements` / `announcement_reads` / `announcement_version_reads` | 公告内容、发布序号、各账号连续已读位置与提前看过的置顶公告版本 |
| **系统与独立协同**（共 7 张；不作为读者历史表清空或替换） | `schema_meta` | Schema 版本、历史维护代次与公告单调序号等全局元数据。清空或恢复会推进维护代次；恢复配置时公告序号不会回退 |
| | `dashboard_users` / `dashboard_sessions` | 馆员独立账号、校内邮箱名单、汕大账号绑定、部门归属、权限与会话；新名单账号导入时获得四项默认权限 |
| | `service_health_checks` | 服务与外部 API 探活历史（默认留存 14 天） |
| | `system_logs` | 四级结构化脱敏运行日志（默认留存 7 天 / `debug` 3 天） |
| | `staff_feedback_items` / `staff_feedback_attachments` | 馆员向管理员内部反馈工单与图片/视频/录屏/文档附件 |
