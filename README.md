# 汕头大学图书馆公众号 AI 客服系统

本项目为汕头大学图书馆微信公众号/服务号 AI 自动客服、工单协同与运维评测系统，采用**「微信云托管极简转发 + 自建服务器全栈处理」**两段式架构：

- **微信云托管入口（[app.py](app.py) / [Dockerfile](Dockerfile)）**：仅负责接收微信 `/wechat` 推送（含 `CheckContainerPath` 探测），以最小 `2` 项环境变量同步转发至自建后端，不运行大模型也不存储读者数据。
- **自建服务器全栈（[relay_receiver.py](relay_receiver.py) + [support_backend/](support_backend/)）**：运行于 `wechat-relay.service`（Nginx HTTPS 域名 `wechat-dev.997881.xyz`），承载前置过滤、SQLite WAL（`SCHEMA_VERSION=7`）、即时抢占/防抖调度、Tier 1 别名与多协议决策路由、Tier 2 仅 `0.*` 公开语料 RAG 引用、直连微信 `custom/send` 回发，以及含 RBAC、工单直复、模板双审、RAG 文档库、模型热配、评测工作台、服务监控与四级日志的完整后台。

> [!NOTE]
> 旧单机回滚服务（`wechat-dev-test.service`）与离线 PoC CLI（[rag-poc/README.md](rag-poc/README.md)）仅保留作应急回滚与参考，不参与日常流量。

## 核心架构

```mermaid
flowchart LR
    U(["读者公众号私信"]) --> WX["微信云托管 /wechat · app.py"]
    WX -->|"HTTPS POST + Bearer Token"| NG["Nginx · wechat-dev.997881.xyz"]
    NG -->|"127.0.0.1:8090"| RL["relay_receiver.py"]
    RL --> FLT["前置过滤 · 7 类分流"]
    FLT -->|"unsupported / invalid"| IGN(["仅入库审计"])
    FLT -->|greeting| GRT["零延迟直返问候"]
    FLT -->|emergency| EMG["写 emergency 工单 + 热线回复"]
    FLT -->|feedback| FB["写 feedback_records + 回执"]
    FLT -->|question| T1["调度合批 -> Tier 1a 1.* 别名 -> Tier 1b 决策/工单续接"]
    T1 -->|未直接命中| T2["Tier 2 0.* 向量检索 RAG & 可核对引用"]
    T1 & T2 -->|"需人工 / 无依据 / 2次澄清"| FBK["先建 staff_todo + 兜底模板"]
    GRT & EMG & FB & T1 & T2 & FBK --> OUT["custom/send 实发或 shadow 审计"]
    OUT <--> DASH["HTTPS 管理后台 /dashboard/*"]
```

## 目录结构

| 路径 | 职责 |
|---|---|
| [app.py](app.py) | 微信云托管极简转发入口（含连续 3 次转发失败静态维护兜底与备用 `/sync/articles`） |
| [relay_receiver.py](relay_receiver.py) | 自建服务器 FastAPI 主服务：Token 鉴权、`x-wx-*` 校验、7 天回调事件日志（`relay-events.jsonl`，`0600`）与 `/relay/*` 接口 |
| [support_backend/](support_backend/) | 核心业务模块：SQLite 存储（`schema.py`/`db.py`）、过滤与调度（`filters.py`/`pipeline.py`）、问答与检索（`presets.py`/`decision_client.py`/`knowledge.py`/`responder.py`）、模型路由（`model_config.py`/`llm_client.py`）、评测（`eval_*.py`）、语料清洗与热重载（`articles.py`/`obsidian_cleaner.py`/`rag_pipeline.py`）、监控与日志（`monitor.py`/`runtime_logs.py`）、通知（`notifications.py`）与后台页面（`dashboard*.py`） |
| [rag-poc/](rag-poc/) | 静态基线语料（`corpus/`：`0.*` 5 份、`1.*` 3 份、`9.*` 3 份）、`uv.lock` 虚拟环境与离线 PoC CLI |
| [data/](data/) | 脱敏真实样本（[Questions.md](data/Questions.md)）、60 题版本化评测集（[eval/eval_cases.v1.jsonl](data/eval/eval_cases.v1.jsonl)） |
| [deploy/](deploy/) | Nginx 反代配置（[nginx-wechat-dev-test.conf](deploy/nginx-wechat-dev-test.conf)）与环境变量模板（[wechat-relay.env.example](deploy/wechat-relay.env.example)） |
| [docs/](docs/) | 精简主题文档与后台共享样式/字体（[dashboard-demo/](docs/dashboard-demo/)） |

## 环境变量与部署

### 1. 微信云托管（仅 2 项）

绑定仓库分支 `main`、端口 `8080`、路径 `/wechat`、消息格式 JSON 后，只需配置：

```ini
WECHAT_FORWARD_URL=https://wechat-dev.997881.xyz/relay/wechat
WECHAT_FORWARD_TOKEN=<与服务器 RELAY_INGEST_TOKEN 或 RELAY_AUTH_TOKEN 一致>
```

### 2. 自建服务器（`/etc/wechat-relay.env`，权限 `0600`）

[wechat-relay.service](wechat-relay.service) 使用 `DynamicUser=yes` 与只读挂载，运行态数据落在 `/var/lib/private/wechat-relay/`。完整模板见 [deploy/wechat-relay.env.example](deploy/wechat-relay.env.example)：

| 分组 | 关键配置 |
|---|---|
| 转发鉴权与云来源校验 | `RELAY_INGEST_TOKEN` / `RELAY_ADMIN_TOKEN`（未拆分时回退 `RELAY_AUTH_TOKEN`）、`WECHAT_CLOUD_EXPECTED_SOURCE` / `ENV` / `APPID` |
| 微信直连回发 | `WECHAT_APP_ID`、`WECHAT_APP_SECRET` |
| AI 模型与路由 | 统一在 `/dashboard/admin/models` 录入并落盘至 `models.json`（`0600`），冷启动无需在 `.env` 配置模型密钥 |
| 调度、灰度与续聊 | `SUPPORT_AUTO_REPLY_ENABLED`、`SUPPORT_AUTO_REPLY_ALLOWLIST`、`SUPPORT_GRAY_ENROLL_KEYWORD`、`SUPPORT_MERGE_ENABLED`（默认 `false`）、`SUPPORT_MAX_CONCURRENT_TRIAGE`（默认 `4`）、`SUPPORT_CLOSED_REOPEN_WINDOW_SECONDS`（默认 `259200`） |
| 后台认证与公网源 | `SUPPORT_DASHBOARD_ADMIN_PASSWORD`、`SUPPORT_DASHBOARD_LIBRARIAN_PASSWORD`、`SUPPORT_DASHBOARD_PUBLIC_ORIGIN` |
| 监控与日志留存 | `SUPPORT_MONITOR_INTERVAL_SECONDS`（`300`）、`SUPPORT_MONITOR_RETENTION_DAYS`（`14`）、`SUPPORT_LOG_RETENTION_DAYS`（`7`）、`SUPPORT_LOG_DEBUG_RETENTION_DAYS`（`3`） |

## 核心路由一览

- **管理后台（`/dashboard/*`，仅 HTTPS + Session Cookie / Basic Auth + 同源 `Origin` 校验）**：
  - `/dashboard/login`：登录与会话管理
  - `/dashboard/librarian`：馆员工作台（紧急置顶、待办/全部工单三态流转、48h 直连回复、私信补答与反馈）
  - `/dashboard/admin`：管理员总览、运营图表、动态白名单与分诊审计纠偏
  - `/dashboard/presets` & `/dashboard/users`：`1.*` 标准模板 AI 双审热重载、独立馆员账号与细粒度权限管理
  - `/dashboard/admin/rag` & `/dashboard/admin/models`：四层 RAG 文档库可视化/上传分流热重载、多提供商模型与槽位主备配置
  - `/dashboard/eval` & `/dashboard/admin/monitor` & `/dashboard/admin/logs`：分层评测工作台、内置依赖健康监控（馆员只读可见）、四级结构化运行日志与导出
  - `/dashboard/notifications/poll`：脱敏增量轮询（人工待回复 + 服务宕机无备选告警）
- **转发与运维接口（`/relay/*`，Bearer Token 鉴权；`GET /healthz` 公开探活）**：
  - `POST /relay/wechat`、`GET /relay/events`、`POST /relay/send-test`
  - `GET /relay/support/{overview,events,batches,feedbacks,cases,replies,triage-runs,allowlist,presets}`
  - `POST /relay/support/{cases,cases/{id}/close,allowlist/remove,allowlist/clear,flush-due,purge-expired}`
  - `POST /relay/articles/ingest`、`GET /relay/articles`

## 日常运维与测试

```bash
# 重建 0.* 向量索引（自动读取 models.json，也支持 --env-file rag-poc/.env）
rag-poc/.venv/bin/python -m support_backend build-index \
  --corpus rag-poc/corpus \
  --index-dir rag-poc/index_v2 \
  --models-config /var/lib/private/wechat-relay/models.json

# 重启服务并检查健康状态
sudo systemctl restart wechat-relay.service
curl -fsS -H "Authorization: Bearer $RELAY_ADMIN_TOKEN" \
  "https://wechat-dev.997881.xyz/relay/support/overview"

# 运行全量单元测试与离线确定性评测
rag-poc/.venv/bin/python -m unittest discover -s tests -v
PYTHONPATH=rag-poc rag-poc/.venv/bin/python -m unittest discover -s rag-poc/tests
rag-poc/.venv/bin/python -m support_backend eval --layer deterministic --split all
```

## 文档索引

- [系统架构与消息处理链路](docs/architecture.md) — 转发、Filter、调度合批、工单续接、Tier 1/2 RAG、Fallback 与 SQLite 表结构
- [管理后台、权限体系与前端规范](docs/dashboard.md) — RBAC、直连回复、模板双审热重载、浏览器通知与阅览室视觉/字体规范
- [模型配置、协议路由与并发控制](docs/model-config.md) — `models.json`、`openai_chat`/`openai_responses`/`systemone` 路由与限流退避
- [全链路分层评测与样本回流](docs/evaluation.md) — 三层评测引擎、60 题基准集、`/dashboard/eval` 与只读脱敏导出
- [服务监控与结构化运行日志](docs/observability.md) — 8 项内置依赖监控与四级脱敏日志检索/导出
- [语料管理、公众号文章清洗与索引热重载](docs/knowledge-sync.md) — 语料三分法、`/dashboard/admin/rag`、Obsidian 清洗与备用同步链路
- [待办与暂缓事项清单](docs/backlog.md) — 语料补齐、值班出站告警、阈值校准等后续计划
- [项目背景与演进记录](BACKGROUND.md)、[动作流水日志](PROGRESS.jsonl)、[离线 PoC 参考](rag-poc/README.md)
