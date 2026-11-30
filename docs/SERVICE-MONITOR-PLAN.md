# 内置服务与 API 运行监控页方案

日期：2026-11-30 · 路由：`/dashboard/admin/monitor`（管理员专属）

## 1. 目标与边界

为自建客服后端增加内置网络服务与核心组件监控页，及时发现外部 API 故障、凭据失效、延迟飙升与本地运行态异常（对应 `docs/FUTURE-BACKLOG.md` 中的健康自检诉求）。

- **监控对象（仅内置项目依赖，不开放自定义 URL 以消除 SSRF 风险）**：
  - **外部 API 与网络服务**
    1. `wechat_api`：微信公众平台 API（复现/复用直连 token 缓存 + `get_api_domain_ip` 轻量校验；深度验证强制刷新 token）
    2. `decision_api`：Tier 1b 决策模型 API（轻量探测 `/v1/models` 连通与模型清单；深度验证调用 `/v1/systemone` 最小 2 选项 `choice`）
    3. `rag_llm_api`：Tier 2 RAG 问答 LLM API（轻量探测 `/models`；深度验证发最小 `chat/completions` `max_tokens=4`）
    4. `rag_embedding_api`：Tier 2 Embedding 向量 API（轻量探测 `/models`；深度验证发最小 `embeddings` 请求校验维度）
    5. `cloud_hosting`：微信云托管转发服务（若配置 `WECHAT_CLOUD_HOSTING_URL`，探测 `GET /healthz`）
  - **本地核心组件与运行态**
    6. `sqlite_store`：SQLite WAL 存储（连接可用性、可写性、库体积、深度模式执行 `PRAGMA quick_check`）
    7. `rag_index`：Tier 2 向量索引与 `1.` 固定预设（`index_v2` 完整度、块数、预设数、`tier2_ready`）
    8. `relay_pipeline`：消息合批与调度管道（调度协程存活、积压批次、自动回复模式、近 24h 投递失败统计）

## 2. 状态语义与探测机制

- **四态模型**：`ok`（正常）、`degraded`（降级/高延迟/仅轻量部分可达）、`down`（不可用/鉴权失败/超时/5xx）、`unconfigured`（未配置，不计入故障告警）。
- **后台定时轮询**：默认每 `300s`（`SUPPORT_MONITOR_INTERVAL_SECONDS`，可配置）执行一轮全量轻量探活，进程启动后延迟 2 秒跑首轮，带并发互斥锁防止惊群。
- **手动触发**：页面支持「立即全部探活（轻量）」、「深度验证全部 AI」、以及单服务卡片的「探活 / 深度验证」按钮，走同源 CSRF 校验的 `POST /dashboard/admin/monitor/probe`（PRG 303 重定向）。
- **历史持久化与清理**：SQLite 新增 `service_health_checks` 表（`SCHEMA_VERSION = 6`），默认保留 14 天（`SUPPORT_MONITOR_RETENTION_DAYS`），定期清理过期记录。
- **脱敏约束**：绝不在 SQLite、日志或 HTML 中输出 API Key、AppSecret、Access Token 或 URL 查询参数；端点地址仅保留脱敏后的 `scheme://host/path`。

## 3. 前端与安全设计

- 延续「阅览室（Reading Room）」视觉体系与白天/黑夜/系统三态主题，纯 CSS 变量驱动。
- 顶部总状态横幅 + 4 项 KPI 卡片（24h 综合在线率、依赖健康数、外部 API 平均延迟、近 24h 线上调用异常数，关联 `triage_runs` 与 `outbound_replies` 真实流量）。
- 每个服务卡片展示：当前状态、延迟、HTTP 状态码、探活模式、近 36 次心跳状态条、内联 SVG 延迟趋势线、单服务探活/深度验证操作与折叠诊断明细。
- 底部展示最近检测/异常记录表，带轻量 SHA-256 CSP 哈希脚本实现「全部 / 仅看异常」瞬时筛选。
