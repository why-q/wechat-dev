# 系统架构与消息处理链路

系统采用**「微信云托管极简转发 + 自建服务器全栈处理」**两段式架构：

- **微信云托管（`app.py`）**：仅接收 `/wechat` 回调并在 5 秒窗口内同步转发至自建后端，不运行模型、不存读者数据。同 `MsgId` 转发失败第 1–2 次返回 `502` 触发微信重试，第 3 次对文本消息下发静态维护与人工电话提示并返回 `200`。
- **自建服务器（`relay_receiver.py` + `support_backend/`）**：运行于 `wechat-relay.service`（Nginx HTTPS 域名 `wechat-dev.997881.xyz`），承载前置过滤、调度合批、分层问答、工单流转、直连 `custom/send` 回发与 Web 管理后台。

## 整体流程

```mermaid
flowchart TD
    A([收到消息或事件]) --> B{前置过滤 filters.py}
    B -->|unsupported / invalid| IGN([仅入库审计])
    B -->|gray_enroll| ENR[写入动态白名单并回执]
    B -->|greeting| GRT[零延迟直返问候语]
    B -->|emergency| EMG[建 emergency 工单 + 热线回复]
    B -->|feedback| FB[写 feedback_records + 回执]
    B -->|question| SCH[即时抢占 / 可选防抖合批]

    SCH --> T1A{"Tier 1a：1.* 别名精确匹配"}
    T1A -->|命中| M[直返固定答案]
    T1A -->|未命中| T1B{"Tier 1b：决策模型路由<br/>含活跃工单续接判定"}
    T1B -->|same_case_followup| APP([追加工单或重开 72h 内已结工单])
    T1B -->|same_case_ack| ACK([自动结案 / 静默确认])
    T1B -->|feedback 且置信度达标| FB
    T1B -->|greeting / vague_complaint / unknown 且置信度达标| DIRECT[直返对应引导语，不建单]
    T1B -->|emergency 且置信度达标| EMG
    T1B -->|preset 命中且双置信度达标| M
    T1B -->|staff_action / emergency 或 clarify 低置信降级| FBK[先建 staff_todo + 兜底模板]
    T1B -->|public_qa 无预设 / 低置信直返 / 超时降级| T2{"Tier 2：0.* 向量检索 RAG"}

    T2 -->|充分依据| LEN{"字数 > 220?"}
    LEN -->|否| M
    LEN -->|是| LONG[简短结论 + 来源 URL 与小节标题]
    T2 -->|emergency| EMG
    T2 -->|需澄清且未达上限| CLR[追问一次，状态保留 30 分钟]
    T2 -->|无依据 / 异常 / 澄清超限| FBK
```

## 1. 前置过滤（`filters.py` + `filter_rules.py`）

结构化协议检查（非文本、空文本、纯 URL、表情/标点剥离、环境变量灰度口令）保留于 `filters.py`，业务词集与正则规则由 `SUPPORT_FILTERS_DIR`（`/var/lib/private/wechat-relay/filters/*.md`）经 `FilterRuleCatalog` 编译为线程安全不可变快照并支持零停机热重载；所有系统固定回复文案由 `SUPPORT_TEMPLATES_DIR`（`/var/lib/private/wechat-relay/templates/*.md`）经 `TemplateCatalog` 提供；LLM 决策/RAG/模板审核/评测提示词由 `SUPPORT_PROMPTS_DIR`（`/var/lib/private/wechat-relay/prompts/*.md`）经 `PromptCatalog` 提供；自学习/脱敏/清洗/站点品牌策略由 `SUPPORT_POLICIES_DIR`（`/var/lib/private/wechat-relay/policies/*.md`）经 `PolicyCatalog` 提供（必需槽位损坏时均自动回退内置默认并在健康监控告警）。按优先级判定 7 类消息：

| 分类 | 触发条件 | 动作 |
|---|---|---|
| `unsupported` | 非文本（`event:VIEW`、图片、语音等）或孤立链接（纯 URL / `MsgType=link`）；图片按方案 A 静默入收件箱并待关联，孤立链接在 `SUPPORT_CONTEXT_MEDIA_WINDOW_SECONDS`（默认 `180s`）内可与后续文字自动关联，已有活跃批次/澄清/工单时直接并入 | 仅入库审计 / 上下文关联 |
| `invalid` | 空白、纯标点/Emoji（含变体选择符与 ZWJ）、微信表情包等不支持占位文本（`[收到不支持的消息类型，暂无法显示]` / `【…】`）、测试词 | 仅入库审计（不触发模板/AI/工单） |
| `greeting` | 孤立问候（`你好`、`在吗`、`hi` 等） | 零延迟直返 `GREETING_REPLY`，不建单 |
| `gray_enroll` | 整句匹配服务端环境变量 `SUPPORT_GRAY_ENROLL_KEYWORD`（未设默认关闭） | 原子写入 `auto_reply_allowlist` 并回执 |
| `emergency` | 无歧义硬正则（火情、爆管、急救、人身被困，排除找书/储物柜/校园卡等） | 建 `emergency` 工单并立即回复热线 |
| `feedback` | 非紧急建议或表扬（不拦截荐购咨询与现场投诉） | 写 `feedback_records` 并回执 |
| `question` | 其余有效文本 | 进入问答调度管道 |

## 2. 调度合批与提交屏障（`pipeline.py`）

- **去重**：按 `(account_id, MsgId)` 幂等去重；线上分诊受 `SUPPORT_MAX_CONCURRENT_TRIAGE`（默认 `4`）并发限流。
- **即时抢占模式（默认，`SUPPORT_MERGE_ENABLED=false`）**：首条 `question` 立即启动分诊；提交前同读者连发消息且未超 `SUPPORT_IMMEDIATE_MAX_PREEMPTS`（默认 `2`，即单轮最多 3 条）与 `10s` 上限时，追加文本、递增 `generation` 并取消旧任务重跑；通过 `commit_batch_generation` 提交屏障防双发；超限后锁批并将后续消息排入 `queued` 接力。
- **防抖合并模式（可选，`SUPPORT_MERGE_ENABLED=true`）**：`3s` 静默 / `10s` 上限统一到期冲刷。
- **停机与重启恢复**：优雅停机等待在途任务最多 10 秒；重启后自动恢复 `processing`/`queued` 及已 `flushed` 但缺失 `triage_runs` 的批次。

## 3. 三层工单续接与自动问答（`responder.py` / `presets.py` / `knowledge.py`）

### 工单续接（0 额外延迟）
- **第 0 层**：短致谢正则自动结案；Tier 1a `1.*` 精确别名直返，不被旧工单劫持。
- **第 1 层（语义续接）**：读者存在 `open`、24h 内 `replied`（`SUPPORT_REPLIED_CONTINUITY_WINDOW_SECONDS=86400`）或 72h 内 `closed`（`SUPPORT_CLOSED_REOPEN_WINDOW_SECONDS=259200`）工单时，将工单摘要与最近 6 条对话并入同一次 Tier 1b 决策调用，由 `case_relation` 判定 `same_case_followup`（追加/重开）、`same_case_ack`（自动结案或忽略）或 `new_topic`（阈值 `SUPPORT_CASE_RELATION_MIN_CONFIDENCE=0.65`）。
- **第 2 层（降级兜底）**：仅决策模型不可用时退回保守关键词/追问词匹配。

### Tier 1 与 Tier 2 分流
- **Tier 1a（`1.*` 精确别名）**：合并加载静态 `rag-poc/corpus/` 与动态 `/var/lib/private/wechat-relay/presets/`（同 `preset_id` 动态优先）。对问题与 `aliases` 执行对称归一化（`NFKC`、空白折叠、去句末标点、大小写折叠），命中即直返正文。
- **Tier 1b（决策路由）**：主选 `/v1/systemone`，故障时按 `models.json` 自动回退 `openai_chat` / `openai_responses` 结构化 JSON（见 [model-config.md](model-config.md)）。单次判定 `route`（`public_qa` / `clarify` / `staff_action` / `emergency` / `feedback` / `greeting` / `vague_complaint` / `unknown`）、`preset_id` 与 `case_relation`，并对各 AI 路由实施分级 `route_confidence` 门控（备用无置信度模型 `confidence=None` 透传放行）：
  - `public_qa` 命中 `preset_id` 须同时满足 `route >= SUPPORT_ROUTE_PRESET_MIN_CONFIDENCE`（默认 `0.60`）且 `preset >= SUPPORT_PRESET_MIN_CONFIDENCE`（默认 `0.65`）方直返 `1.*` 正文，否则降级 Tier 2；
  - `feedback` 须 `>= SUPPORT_ROUTE_FEEDBACK_MIN_CONFIDENCE`（默认 `0.60`），识别非显式关键词的口语改进建议或表扬并直写 `feedback_records` 与回执，不达标降级 Tier 2；
  - `greeting` / `vague_complaint` / `unknown` 须 `>= SUPPORT_ROUTE_DIRECT_MIN_CONFIDENCE`（默认 `0.65`）方直返对应模板且**不建工单**，低置信度降级 Tier 2；
  - `clarify` 须 `>= SUPPORT_ROUTE_CLARIFY_MIN_CONFIDENCE`（默认 `0.40`），低置信度降级 `staff_action`；
  - `emergency` 须 `>= SUPPORT_ROUTE_EMERGENCY_MIN_CONFIDENCE`（默认 `0.35`）下发热线并建 `emergency` 工单，低置信度降级普通 `staff_todo`（绝不吞掉消息）；`staff_action` 无高阈值拦截，先建 `staff_todo` 再发兜底模板。
  - `triage_runs.decision_confidence` 对非预设路由统一记录 `route_confidence`（修复原记录 `preset_ans.confidence` 的偏差）。
- **Tier 2（仅 `0.*` 公开语料 RAG）**：仅收录 `0.` 前缀文档（含静态语料与动态叠加层），提取 `source` 并剥离 YAML，按 `MarkdownNodeParser` + `SentenceSplitter(512, 80)` 分块，默认 `top_k=4`、`min_score=0.2`。
  - 剔除模型生成的裸链，严格依据命中节点元数据核对出处；超过 `220` 字时返回简短结论 + `具体请参考 {source} 下的「{section_title}」节。`
  - 支持 `emergency` 出口（`tier2_emergency`）；每个问题最多澄清 `1` 次（状态有效 30 分钟），超限转人工兜底。
  - 可选模板沉淀：开启 `SUPPORT_RAG_PRESET_SCAN_ENABLED=true` 时，Tier 2 命中回复（`tier2_short` / `tier2_long`）复用馆员回复的沉淀扫描（`maybe_scan_preset_draft`）生成 `1.*` 草稿，按归一化问题去重并标注 `｜来源：RAG 自动命中`；草稿仍走 AI 双审后人工发布。默认关闭。

## 4. Fallback 加固与出站灰度

- **先建单再发信**：所有需人工介入的分支先写 `staff_cases` 再发信；`_escalate_failed_batch` 崩溃建单后会 best-effort 补发 `FALLBACK_TEMPLATE_REPLY`。
- **微信直连重试与补单**：`_WeChatDirectClient.send_text` 与 `send_image`（先 `cgi-bin/media/upload?type=image` 后 `custom/send`）遇瞬态网络/超时重试 1 次（`0.5s`），遇 token 失效（`40001`/`40014`/`42001`）自动刷新重发；`download_media` 拉取入站图片临时素材（`cgi-bin/media/get`，受控白名单回退 `PicUrl`）并以 `0600` 落盘；自动问答出站失败且无关联工单时自动补建 `staff_todo`（不二次发信防循环）。
- **多模态边界（[multimodal-messaging-plan.md](multimodal-messaging-plan.md)）**：不让 AI 理解图片；`SUPPORT_CONTEXT_MEDIA_WINDOW_SECONDS`（默认 `180s`）内先发链接后打字自动将 `Title`/`Description`/`Url` 拼进分诊上下文，先发图后打字则仅在转人工建单/续单时自动把图片挂进工单时间线；已有 `open` 或 24h 内 `replied` 工单时发图/发链接直接追加进工单并将 `replied` 切回 `open`。
- **灰度控制与额度**：`SUPPORT_AUTO_REPLY_ENABLED=true` 且 `SUPPORT_AUTO_REPLY_ALLOWLIST` 或 `SUPPORT_GRAY_ENROLL_KEYWORD` 任一非空时，仅白名单（静态 + 动态入组）实发 `custom/send`，其余读者记为 `outbound_replies(status='shadow')`。微信服务号 48h 内 `custom/send` 限 5 条，单条上限 1800 UTF-8 字节。

## 5. SQLite 存储与留存（`SCHEMA_VERSION = 10`）

默认路径 `/var/lib/private/wechat-relay/library-support.db`（WAL 模式，`0600` 权限）；本地图片附件默认驻留同级 `media/` 目录（可由 `SUPPORT_MEDIA_DIR` 覆写，目录 `0700`、文件 `0600`）：

| 表名 | 职责 |
|---|---|
| `inbound_events` | 全量入站审计、去重、`link_meta_json` / 上下文消费标记与 7 天过期清理基准（`expires_at_epoch`） |
| `media_attachments` | 入站/出站图片附件元数据（MIME、大小、本地文件名、拉取状态与 7 天同步删盘基准） |
| `daily_inbound_stats` | 按日聚合统计，避免 7 天清理导致历史趋势失真 |
| `merge_batches` / `batch_messages` | 活动/排队/已冲刷批次与构成文本 |
| `staff_cases` / `staff_case_messages` | 紧急与待办工单（`open` / `replied` / `closed`）及对话时间线 |
| `feedback_records` | 读者非紧急建议与表扬 |
| `clarification_states` / `triage_runs` / `triage_feedback` | 单次澄清状态、全链路分诊审计与误判标注 |
| `outbound_replies` | 实发（`sent`/`failed`）与影子（`shadow`）审计 |
| `auto_reply_allowlist` | 动态灰度白名单 |
| `dashboard_users` / `dashboard_sessions` | 馆员独立账号、权限位与会话 |
| `preset_drafts` | `1.*` 标准模板草稿与双审记录（带乐观锁） |
| `learned_routing_rules` | 决策分流反馈增强自学习词库（候选池、自动/人工晋升、命中统计与误判熔断） |
| `service_health_checks` | 服务与外部 API 探活历史（默认留存 14 天） |
| `system_logs` | 四级结构化脱敏运行日志（默认留存 7 天 / `debug` 3 天） |
