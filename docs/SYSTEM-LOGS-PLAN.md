# 运行日志页与四级日志体系方案

日期：2026-12-01 · 路由：`/dashboard/admin/logs`（管理员专属）

## 1. 目标与四级日志语义

为自建客服后端提供集中式、结构化、可检索且默认脱敏的运行日志页（`/dashboard/admin/logs`），严格区分四个日志等级：

| 等级 | 定位 | 典型记录内容 |
|---|---|---|
| `info` | **重要信息流** | 完整追踪消息与业务流向（带 `flow_stage` 流转标注）：微信入站接收 → Filter 分类去向（提问/紧急/反馈/灰度/过滤）→ 合批/抢占/晋升 → Tier 1a 别名命中 / Tier 1b 决策分流 → Tier 2 RAG 检索答复 → 工单创建/追问/重开/结案 → 自动回复或馆员直复出站/影子留存；以及模型主备切换成功、知识库分流与索引热重载、模板发布、鉴权登录、定期清理。 |
| `debug` | **所有详细信息** | 细粒度执行上下文与中间态（展开 JSON 详情查看）：去重判定、合批窗口与抢占参数、Tier 1a 未命中细节、Tier 1b 各题置信度与活跃工单上下文、Tier 2 检索召回块（文档名/小节/相似度/过阈标记）与合成参数、模型槽位单次调用耗时与候选链、白名单门控细节、健康探活正常心跳、维护任务空跑。 |
| `warning` | **所有警告** | 可恢复降级、重试、拦截与异常业务态：单候选模型失败重试、决策模型超时降级 Tier 2、Tier 2 失败/不可用降级人工兜底、澄清生成回退默认话术、微信出站 API 返回非 0 `errcode` 拒收、云托管头校验拒绝、登录失败与限流、陈旧处理中批次恢复、依赖服务监控 `degraded`、预设审核拦截。 |
| `error` | **严重错误** | 链路中断与不可自动恢复故障：模型槽位全部候选耗尽失败、Triage/Commit 阶段崩溃升级兜底或兜底建单失败、微信发送凭据缺失或传输崩溃、向量索引重建/热加载失败、暂存清单 `manifest.json` 损坏、核心依赖监控 `down`、调度循环异常、未捕获的 HTTP 500 服务端异常。 |

## 2. 存储、留存与并发设计

- **SQLite WAL 持久化（`SCHEMA_VERSION = 7`）**：在 `SupportStore` 新增 `system_logs` 表，记录 `level`、`component`、`event`、`flow_stage`、`summary`、`detail_json` 及关联字段 `seq`、`batch_id`、`case_id`、`reply_id`、`trace_id`、`duration_ms`、`created_at_epoch`、`created_at_utc`，并建立时间、等级、模块及 `seq/batch_id/case_id` 索引。
- **统一日志中心（`support_backend/runtime_logs.py`）**：
  - 提供线程安全、防重入的 `RuntimeLogHub` 与 `log_debug / log_info / log_warning / log_error` 接口，同步写入 SQLite（WAL 下单次写入约 <0.2ms，确保异常不丢日志且便于实时查看），无数据库连接时回退至有界内存环形缓冲（500 条）。
  - 提供 `RuntimeLogHandler(logging.Handler)` 挂载至 `uvicorn.error` 与 `support_backend` logger，自动捕获既有标准库日志与第三方异常，并通过 `_runtime_log_recorded` 标记避免重复写入。
- **自动留存清理（防磁盘膨胀）**：
  - 默认普通日志保留 `7` 天（`SUPPORT_LOG_RETENTION_DAYS=7`），`debug` 详情日志保留 `3` 天（`SUPPORT_LOG_DEBUG_RETENTION_DAYS=3`），总条数上限 `50000`（`SUPPORT_LOG_MAX_ROWS=50000`）。
  - 接入 `SupportPipeline.purge_expired_now()` 随定期维护自动清理，同时在日志页提供受 CSRF 与确认弹窗保护的手动清理入口（清理过期日志 / 清空 DEBUG 日志）。

## 3. 脱敏与安全约束

- 延续项目隐私红线：日志**永不落盘明文 OpenID、读者私信正文、API Key、AppSecret、Access Token、Bearer Token、Session Cookie 或密码**。
- `runtime_logs.py` 内置递归字段与文本脱敏器：敏感键名自动替换为 `[REDACTED]`，误传入的 `reader_id` / `from_user` / `openid` 自动转为不可逆短哈希 `r#<8位sha256>`，外部 URL 自动剥离 query string，超长字段自动截断。
- 路由 `/dashboard/admin/logs`、`/dashboard/admin/logs/feed`、`/dashboard/admin/logs/export`、`/dashboard/admin/logs/purge` 均强制管理员鉴权（`require_admin=True`）、HTTPS 公开源校验、`Cache-Control: no-store` 与严格 SHA-256 CSP 哈希脚本策略。

## 4. 阅览室前端交互

- 延续「阅览室（Reading Room）」视觉体系与纯 CSS 变量（兼容白天/黑夜/系统三态主题）。
- 顶部 5 张可点击等级概览卡（全部 / INFO / DEBUG / WARNING / ERROR）+ 目录式下划线等级切换标签。
- 支持按模块、时间范围（1h / 6h / 24h / 7d / 全部）、关键词检索，以及点击任意日志行内的 `seq #` / `batch #` / `case #` 标签一键串联追踪单条消息全链路信息流。
- 每条日志通过原生 `<details>` 折叠展示完整结构化 JSON 详情，渐进增强脚本提供 5 秒可开关实时增量刷新、一键全部展开/收起及 `/` 快捷键聚焦搜索框。
- **日志导出（`/dashboard/admin/logs/export`）**：操作栏新增「导出日志」下拉菜单（以及链路追踪横幅内「导出链路」快捷入口），按当前筛选条件（等级、模块、时间窗、关键词、追踪 ID、排序，不受分页限制，单次上限 10,000 条）一键导出 **JSONL**（结构化完整详情）、**CSV**（UTF-8 BOM 适配 Excel + 防公式注入转义）或 **TXT**（单行易读纯文本），附安全 ASCII `Content-Disposition` 文件名、`X-Export-Count` / `X-Export-Truncated` 响应头与事后 `logs.exported` 审计日志，拒绝 `Sec-Fetch-Site: cross-site` 跨站触发。
