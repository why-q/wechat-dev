# 服务监控与结构化运行日志

## 1. 内置服务与 API 监控（`/dashboard/admin/monitor`）

监控逻辑：[monitor.py](../support_backend/monitor.py)。工作台页面：[dashboard_monitor.py](../frontend/dashboard_monitor.py)。

- **权限**：管理员全权限（可手动探活/深度验证）；拥有 `view_workbench` 权限的馆员可只读查看状态页与 `/dashboard/admin/monitor/status`。
- **监控对象（仅 8 项内置依赖，不开放自定义 URL 以防 SSRF）**：
  - **外部 API**：`wechat_api`（微信 Token + `get_api_domain_ip`）、`decision_api`（Tier 1b 决策）、`rag_llm_api`（Tier 2 对话）、`rag_embedding_api`（Tier 2 向量）、`cloud_hosting`（云端心跳、最近转发和可选的公网 `/healthz`）。
  - **本地组件**：`sqlite_store`（连接/可写/`PRAGMA quick_check`）、`rag_index`（运行时 `index_v2`、预设就绪度与动态 Markdown 资产加载异常 `asset_load_errors`）、`relay_pipeline`（调度协程、积压批次与近 24h 发信失败）。
- **状态与轮询**：探活结果分为 `ok` / `degraded` / `down` / `unconfigured`。已配置服务尚未全部返回结果时，总览不会显示全部正常。后台默认每 `300s`（`SUPPORT_MONITOR_INTERVAL_SECONDS`）执行轻量探活，历史存入 `service_health_checks` 表并默认留存 `14` 天（`SUPPORT_MONITOR_RETENTION_DAYS`）。
- **24h 探活可用率**按次数计算。已配置服务的定时和手动探活都计入，正常和降级都算可用，未配置的样本不计入。该指标不能换算为在线时长。
- **覆盖边界**：`GET /healthz` 仅返回 `ok`，不验证消息从微信入站、分诊到 `custom/send` 出站的全链路。依赖探活通过也不等于端到端验收。
- **深度验证与通知**：管理员可对支持深度验证的 AI 服务单独或批量发起真实请求（兼容 `openai_chat`、`openai_responses` 与 `systemone`）。服务进入 `down` 且探活未标记有备用覆盖时，故障持续期间通过 `/dashboard/notifications/poll` 提供一次浏览器告警。`degraded` 不触发此类宕机通知。

### 云托管转发

云托管公网入口可保持关闭。配置了转发地址和令牌的云端进程启动后，立即向转发目标同源的 `POST /relay/heartbeat` 发送空正文请求，此后每分钟发送一次。请求使用转发 Bearer Token；中继保存心跳后返回 204。Nginx 模板已包含该路由。若从不支持心跳的版本升级，请先更新中继和 Nginx，再发布云端版本。

每次采样时，最近 180 秒有心跳或最近 300 秒有云端转发，均视为近期可达。配置 `WECHAT_CLOUD_HOSTING_URL` 后，页面还显示公网探测结果。明确返回 `423 GATEWAY_ROUTE_DISABLED` 时，近期可达显示正常，尚未收到心跳且近期无转发显示降级。其他公网错误在近期可达时显示降级。已收到过心跳后，两项均过期便判为 `down`，即使公网返回 200。请检查实例是否缩容至零、转发令牌和中继路由。状态在下次定时或手动探测时更新。

### 容量预警与离线归档

数据库和中继日志分别检查所在磁盘。可用空间少于 512 MiB、无法读取磁盘余量，或文件达到在线备份单项上限的 90% 时，对应探活显示降级并记录告警。数据库单项上限为 256 MiB，中继日志为 64 MiB。在线恢复上传请求最多 64 MiB，ZIP 文件需给 multipart 表单留出空间。预警不会删除历史数据。

**当前生产主机**：在维护窗口从仓库根目录执行 `sudo ./backup-wechat-relay.sh`。脚本会短暂停止中继，复制运行目录后立即启动服务。请勿在此期间更新配置或部署代码。需安装 `age`、`zstd` 和 Python 3，并在 `/dev/shm` 预留至少两份运行资料的空间。

- [备份脚本](../backup-wechat-relay.sh)适用于当前 systemd 布局。它归档 `/var/lib/private/wechat-relay` 全部内容（含两份数据库、附件、回调日志、模型配置、知识库和运行索引）、仓库基线索引、中继环境文件、服务单元及主站 Nginx 配置。不包含 TLS 私钥、云平台配置或源码，另行保管这些资料。
- 看到 `Verified backup` 才表示解密试还原、文件比对、数据库完整性和外键检查均通过。将 `/var/backups/wechat-relay/<编号>/` 中的 `production.tar.zst.age` 和 `SHA256SUMS` 复制到受控的异机存储。将 `/etc/wechat-relay-backup-keys/<编号>.agekey` 单独存入密钥保管库。**丢失对应私钥就无法解密**。脚本不会上传或删除历史备份。
- 试还原时，在隔离主机的备份目录运行 `sha256sum -c SHA256SUMS`。确认通过后，在 Bash 中执行 `set -o pipefail`，再运行 `age -d -i "$KEY" production.tar.zst.age | zstd -dc | tar -xpf - -C "$DEST"`。`KEY` 指向对应私钥，`DEST` 必须是新建的、仅管理员可读的空目录，不要直接解压到生产目录。

其他部署请先核对服务挂载和外置目录。若路径不同，请停服后将完整状态目录及外置媒体、数据库、日志和配置一同归档，保留文件权限。不要单独截断中继日志或删除数据库文件。

超过在线恢复上限时，使用停服时复制的完整目录归档。恢复前停止中继并另存当前整套目录。先在隔离环境核验归档校验和与 SQLite 的 `PRAGMA integrity_check` 结果，确认是 `ok`。按归档时的路径、属主和权限恢复同一时点的数据库、日志、索引、媒体与配置。不要混用不同时间的目录。先阻断对外发信，核对待发记录与实际回执，避免重发；验证入站、工单与附件后再恢复流量。若核验失败，停服并换回原目录。

## 2. 四级结构化运行日志（`/dashboard/admin/logs`）

日志记录：[runtime_logs.py](../support_backend/runtime_logs.py)。工作台页面：[dashboard_logs.py](../frontend/dashboard_logs.py)，仅管理员可访问。

### 日志分级语义

| 等级 | 定位 | 典型记录 |
|---|---|---|
| `info` | 重要信息流 | 带 `flow_stage` 标注的消息全链路、模型主备接管、索引与资产热重载、模板发布、公告与反馈操作（`announcements.*` / `staff_feedback.*`）、改密与历史维护（`auth.password_changed` / `history.*`） |
| `debug` | 详细上下文 | 去重判定、合批参数、Tier 1b 各题置信度、Tier 2 召回块与相似度、槽位耗时、探活心跳 |
| `warning` | 可恢复告警 | 单候选失败重试、超时降级、微信非 0 `errcode`、云托管头拒收、登录/提交限流、依赖 `degraded`、预设审核拦截 |
| `error` | 严重故障 | 槽位候选耗尽、Triage/Commit 崩溃、索引重建或资产加载失败、`manifest.json` 损坏、依赖 `down`、未捕获 HTTP 500 |

### 存储、脱敏与检索导出

- **存储与清理**：写入 SQLite `system_logs` 表（同步落盘防丢日志，无库时退回 500 条内存环形缓冲），并桥接 `uvicorn.error` 与 `support_backend` 标准库 logger。默认留存普通日志 `7` 天（`SUPPORT_LOG_RETENTION_DAYS`）、`debug` 日志 `3` 天（`SUPPORT_LOG_DEBUG_RETENTION_DAYS`）、总上限 `50,000` 条（`SUPPORT_LOG_MAX_ROWS`），随 `SupportPipeline.purge_expired_now()` 自动清理。
- **隐私脱敏**：运行日志不写入明文 OpenID、私信正文、密钥、Token、Cookie 或 URL 查询参数。日志中的读者标识字段使用不可逆短哈希 `r#<8hex>`。
- **微信错误**：发送和探活失败时，日志和新存储的记录只保留整数 `errcode` 与本地生成的原因。微信原始 `errmsg` 可能带有读者标识或请求编号，因此不记录。运行日志页面、实时刷新和导出会过滤可识别的旧微信错误文本。旧数据库和备份中的原始记录仍按原有策略留存。
- **检索与导出**：支持按等级、模块、时间窗、关键词筛选，点击 `seq`/`batch`/`case` 一键串联追踪整条消息链路，支持 5 秒可开关实时增量刷新（`/dashboard/admin/logs/feed`）及受 CSRF 保护的清理（`/dashboard/admin/logs/purge`）。操作栏与链路追踪横幅均支持按当前筛选条件导出 **JSONL / CSV（UTF-8 BOM + 防公式注入）/ TXT**（`/dashboard/admin/logs/export`，单次上限 10,000 条）。
