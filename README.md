# 汕头大学图书馆公众号 AI 客服系统

这是汕头大学图书馆微信公众号/服务号的 AI 自动客服、工单协同与运维评测系统，采用**「微信云托管极简转发 + 自建服务器全栈处理」**两段式架构：

- **微信云托管入口（[app.py](app.py) / [Dockerfile](Dockerfile)）**：只接收微信 `/wechat` 推送（含 `CheckContainerPath` 探测），把消息通过 HTTPS 同步转发到自建后端，不跑大模型也不存读者数据。
- **自建服务器全栈（[relay_receiver.py](relay_receiver.py) + [support_backend/](support_backend/)）**：仓库中的 `wechat-relay.service` 与 Nginx 配置样例指向 `wechat-dev.997881.xyz`，由该服务代码承载前置过滤、SQLite WAL（`SCHEMA_VERSION=24`）、即时抢占/防抖调度、Tier 1 别名/自学习词库/多协议决策路由、Tier 2 仅 `0.*` 公开语料 RAG 引用、直连微信 `custom/send` 回发，以及含 RBAC、多图直复、模板双审、6 类动态 Markdown 资产库、模型热配、分层评测、服务监控、四级日志、分流航图、公告板与馆员问题反馈的后台。

> [!NOTE]
> 旧单机回滚服务（`wechat-dev-test.service`）与离线 PoC CLI（[rag-poc/README.md](rag-poc/README.md)）仅保留作应急回滚与参考，不参与日常流量。

## 核心架构

```mermaid
flowchart LR
    U(["读者公众号私信"]) --> WX["微信云托管 /wechat · app.py"]
    WX -->|"HTTPS POST + Bearer Token"| NG["Nginx · wechat-dev.997881.xyz"]
    NG -->|"127.0.0.1:8090"| RL["relay_receiver.py"]
    RL --> FLT["前置过滤 · 8 类分流"]
    FLT -->|"unsupported / invalid"| IGN(["仅入库审计 / 上下文关联"])
    FLT -->|gray_enroll| ENR["切换白名单 + 回执"]
    FLT -->|greeting| GRT["直接生成问候，不走 AI 分诊"]
    FLT -->|emergency| EMG["写 emergency 工单 + 热线回复"]
    FLT -->|feedback| FB["写 feedback_records + 回执"]
    FLT -->|human_request| HR["直接登记 staff_todo；新请求回执一次"]
    FLT -->|question| T1["即时分诊 / 可选防抖 → Tier 1a 别名和自学习 → Tier 1b 决策和工单续接"]
    T1 -->|固定答案或直返路由| DIRECT["固定答案、问候、反馈或引导"]
    T1 -->|公开咨询无预设等| T2["Tier 2 0.* 向量检索 RAG 和出处核对"]
    T1 & T2 -->|需补充且未追问| CLR["同一问题最多追问一次"]
    T1 & T2 -->|"需人工 / 无依据 / 已追问仍不明确"| FBK["先建 staff_todo + 兜底模板"]
    ENR & GRT & EMG & FB & HR & DIRECT & T2 & CLR & FBK --> OUT["按出站规则尝试 custom/send 或留影子草稿"]
    OUT <--> DASH["HTTPS 管理后台 /dashboard/*"]
```

## 目录结构

| 路径 | 职责 |
|---|---|
| [app.py](app.py) | 微信云托管转发入口（含 3 次明确拒收后的静态维护提示） |
| [relay_receiver.py](relay_receiver.py) | 自建服务器 FastAPI 主服务：Token 鉴权、`x-wx-*` 校验、原始回调日志（`relay-events.jsonl`，`0600`，默认保留 30 天）与 `/relay/*` 接口 |
| [support_backend/](support_backend/) | 核心业务模块：存储（`schema.py`/`db.py`）、过滤与调度（`filters.py`/`pipeline.py`）、问答与检索（`presets.py`/`decision_client.py`/`knowledge.py`/`responder.py`）、自学习与多模态（`learned_rules.py`/`media.py`）、动态 Markdown 资产迁移与热加载（`assets_migration.py`/`templates.py`/`filter_rules.py`/`prompts.py`/`policies.py`/`articles.py`/`obsidian_cleaner.py`/`rag_pipeline.py`）、模型路由（`model_config.py`/`llm_client.py`）、评测（`eval_*.py`）、监控日志与通知（`monitor.py`/`runtime_logs.py`/`notifications.py`）与后台页面（`dashboard*.py`） |
| [rag-poc/](rag-poc/) | 只读初始种子语料（`corpus/`：`0.*` 5 份、`1.*` 3 份、`9.*` 3 份）、`uv.lock` 虚拟环境与离线 PoC CLI |
| [data/](data/) | 脱敏真实样本（[Questions.md](data/Questions.md)）、评测报告目录（`eval/reports/`）与启动种子资产（`seed-assets/`：31 份 Markdown 文件，包括 8 条过滤规则、4 项策略、8 个系统提示词、`BASE.md` 和 10 个模板；`eval/cases.jsonl` 含 68 道只读基线题） |
| [deploy/](deploy/) | Nginx 反代配置（[nginx-wechat-dev-test.conf](deploy/nginx-wechat-dev-test.conf)）与环境变量模板（[wechat-relay.env.example](deploy/wechat-relay.env.example)） |
| [docs/](docs/) | 馆员指南、技术文档和[演示资源](docs/dashboard-demo/)。查看当前界面请用[隔离演示站](docs/dashboard.md#本机截图演示站)，静态 HTML 只保留历史快照。后台仍使用其中的样式和字体。 |

## 环境变量与部署

### 1. 微信云托管

升级前先限制 `/wechat` 只接受微信托管网关的流量，关闭容器公网直连。来源请求头只能用于筛选，不能证明身份。若入口对公网开放，请配置 `WECHAT_TOKEN` 使用签名回调。设置了该令牌时，服务始终校验签名。

受信网关采用端口 `8080`、路径 `/wechat` 和 JSON 消息格式。无签名推送需显式启用，原有两项转发配置需补上第三项，否则服务会拒绝启动。

```ini
WECHAT_FORWARD_URL=https://wechat-dev.997881.xyz/relay/wechat
WECHAT_FORWARD_TOKEN=<与服务器 RELAY_INGEST_TOKEN 一致>
WECHAT_CLOUD_PUSH_ENABLED=true
```

未配置公众号凭据时，云托管推送模式的维护回复默认使用[微信开放接口服务](https://developers.weixin.qq.com/miniprogram/dev/wxcloudservice/wxcloudrun/src/guide/weixin/open.html)。请先在云托管控制台启用该服务、配置所需接口权限并重新构建服务版本。该模式按微信要求使用 HTTP 访问容器内代理，可通过响应头 `x-openapi-seqid` 核实链路。不要在普通公网主机启用此模式。带公众号凭据的直连调用使用 HTTPS。

### 2. 自建服务器（`/etc/wechat-relay.env`，权限 `0600`）

新部署分别生成 `RELAY_INGEST_TOKEN` 和 `RELAY_ADMIN_TOKEN`。前者只接收回调，后者能读取读者消息和执行管理操作。旧部署迁移时，先在中继设置独立管理令牌并更新管理客户端，再切换回调令牌，最后移除共享的 `RELAY_AUTH_TOKEN`。

[wechat-relay.service](wechat-relay.service) 使用 `DynamicUser=yes` 和只读挂载；运行数据、SQLite 库及可写 Markdown 资产目录放在 `/var/lib/private/wechat-relay/`。完整模板见 [deploy/wechat-relay.env.example](deploy/wechat-relay.env.example)。服务配置文件使用固定的 `BindReadOnlyPaths` 路径，部署到其他项目副本前需按服务器目录核对。实际 `/etc/wechat-relay.env` 与云托管控制台配置不在仓库中，本节描述仓库配置，不证明线上当前状态：

| 分组 | 关键配置 |
|---|---|
| 转发鉴权与云来源校验 | `RELAY_INGEST_TOKEN` / `RELAY_ADMIN_TOKEN`（未拆分时回退 `RELAY_AUTH_TOKEN`）、`WECHAT_CLOUD_EXPECTED_SOURCE` / `ENV` / `APPID` |
| 微信直连回发 | `WECHAT_APP_ID`、`WECHAT_APP_SECRET` |
| AI 模型与路由 | 统一在 `/dashboard/admin/models` 录入并落盘至 `models.json`（`0600`），冷启动无需在 `.env` 配模型密钥 |
| 调度、灰度、续聊与学习 | `SUPPORT_AUTO_REPLY_ENABLED`、`SUPPORT_AUTO_REPLY_ALLOWLIST`、`SUPPORT_GRAY_ENROLL_KEYWORD`、`SUPPORT_MERGE_ENABLED`（默认 `false`，立即分诊；发送前收到补充就重新处理。显式设为 `true` 则保留旧防抖模式）、`SUPPORT_MAX_CONCURRENT_TRIAGE`（默认 `4`）、`SUPPORT_CLOSED_REOPEN_WINDOW_SECONDS`（默认 `259200`）、`SUPPORT_CONTEXT_MEDIA_WINDOW_SECONDS`（默认 `180`）、`SUPPORT_AUTO_LEARN_ENABLED`（默认 `true`）、`SUPPORT_RAG_PRESET_SCAN_ENABLED`（默认 `false`） |
| 后台认证与公网源 | `SUPPORT_DASHBOARD_ADMIN_PASSWORD`、`SUPPORT_DASHBOARD_LIBRARIAN_PASSWORD`、`SUPPORT_DASHBOARD_PUBLIC_ORIGIN`、`SUPPORT_DASHBOARD_SSO_ENABLED`（汕大单点登录，默认关闭，需[导入名单或绑定账号](docs/dashboard.md#汕大单点登录)） |
| 监控与日志留存 | `RELAY_LOG_RETENTION_DAYS`（原始回调，默认 `30`）、`SUPPORT_MONITOR_INTERVAL_SECONDS`（`300`）、`SUPPORT_MONITOR_RETENTION_DAYS`（`14`）、`SUPPORT_LOG_RETENTION_DAYS`（`7`）、`SUPPORT_LOG_DEBUG_RETENTION_DAYS`（`3`） |

`SUPPORT_AUTO_REPLY_SHADOW_LEVEL` 可选：

- 留空：沿用现有自动回复与灰度规则。
- `full`：自动回复只留影子草稿，不发送。无效值也按 `full` 处理。
- `templates`：灰度名单内的读者可收到全部自动回复，包括 RAG 答复和追问。名单外只自动发送明确命中、无需追问的固定答案，RAG 答复、追问和兜底只留草稿。

`templates` 仍需开启 `SUPPORT_AUTO_REPLY_ENABLED`，并遵守发送额度。修改后需重启中继服务。馆员手动回复不受级别限制。

## 核心路由一览

- **管理后台（`/dashboard/*`，仅 HTTPS + Session Cookie / Basic Auth + 同源 `Origin` 校验）**：
  - `/dashboard/login`、`/dashboard/account/password`：登录与本地数据库账号自助改密；名单账号使用汕大单点登录，未分配部门的账号先到 `/dashboard/account/department` 选择部门
  - `/dashboard/librarian`、`/dashboard/media/{attachment_id}`：馆员工作台（紧急置顶、四态工单、部门工单转派及校区标签、48h 图文直复、影子采用、私信纠偏、意见反馈导出 `/dashboard/feedback/export`）与鉴权看图
  - `/dashboard/admin`、`/dashboard/flow`：管理员总览、运营图表、动态白名单、历史备份/恢复/清空与分诊审计纠偏。拥有工作台查看权限的馆员和管理员均可查看分流航图。
  - `/dashboard/presets`（含 `/dashboard/admin/learned-rules`）、`/dashboard/admin/users`：`1.*` 模板 AI 双审与自学习词库管理、独立馆员账号与细粒度权限
  - `/dashboard/admin/rag`、`/dashboard/admin/models`：9 页签「知识与规则」动态 Markdown 资产库与热重载、多提供商模型与槽位主备配置
  - `/dashboard/eval`、`/dashboard/admin/monitor`、`/dashboard/admin/logs`：分层评测工作台、内置依赖健康监控（馆员只读可见）、四级结构化运行日志与导出
  - `/dashboard/announcements`、`/dashboard/staff-feedback`、`/dashboard/notifications/poll`：管理员公告板与馆员登录/每日浮窗、馆员多模态/录屏问题反馈协同、脱敏增量轮询
- **转发与运维接口（`/relay/*`，Bearer Token 鉴权；`GET /healthz` 公开探活，不验证微信实际收发）**：
  - 回调令牌：`POST /relay/wechat`、`POST /relay/heartbeat`（只记录心跳，不携带读者消息，成功返回 `204`）。下列运维接口使用管理令牌：
  - `GET /relay/events`、`POST /relay/send-test`
  - `GET /relay/support/{overview,events,batches,feedbacks,cases,replies,triage-runs,allowlist,presets}`
    - 工单按更新时间和编号倒序返回。读取下一页时保持 `status` 不变，把上页的 `next_cursor` 传给 `cursor`。`next_cursor` 为 `null` 时已到末页。翻页期间更新的工单可能移到前页。
  - `POST /relay/support/{cases,cases/{id}/close,allowlist/remove,allowlist/clear,flush-due,purge-expired}`
  - `GET /relay/articles`（需管理令牌，查看已归档文章）

## 日常运维与测试

线上更新 `0.*` 资料后，在管理后台的知识库页面点「立即重建向量索引」，查看完成状态和索引块数。服务会使用当前生效的语料并热加载 `SUPPORT_RUNTIME_INDEX_DIR`。启动时若该目录有 `docstore.json`，优先加载运行时索引；没有该文件时才选用 `SUPPORT_INDEX_DIR` 指定的基线。重建下方的仓库基线不会替换已有的运行时索引。

原始回调按中继接收时间默认保留 30 天。可在 `/etc/wechat-relay.env` 将 `RELAY_LOG_RETENTION_DAYS` 设为正整数并重启服务。中继在启动、每小时维护及恢复备份中的回调日志时清理过期记录。缺少有效接收时间的旧记录会继续保留。待写入业务库的回调在写入完成后才清理。读者消息、工单等业务历史沿用业务库的保留规则。

请监测状态目录的磁盘余量和日志大小。在线备份及恢复支持的原始回调日志大小上限为 64 MiB。日志超过上限时，请先停服并离线备份完整状态目录，妥善保管其中的读者数据。

后台在线备份用于恢复读者业务历史，不是整套服务的备份。咨询图片和知识、规则及评测题库须分别勾选；下载后还应核对清单及所需文件。在线备份不包含账号、会话、模型配置和馆员内部反馈。整机迁移或需要完整备份时，按[离线归档流程](docs/observability.md#容量预警与离线归档)停服备份。

```bash
# 仅重建仓库中的离线基线（自动读取 models.json，也支持 --env-file rag-poc/.env）
rag-poc/.venv/bin/python -m support_backend build-index \
  --corpus rag-poc/corpus \
  --index-dir rag-poc/index_v2 \
  --models-config /var/lib/private/wechat-relay/models.json

# 运行时 Markdown 资产迁移（支持 --help 查看全部子命令）
rag-poc/.venv/bin/python -m support_backend migrate-assets --dry-run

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

- [馆员工作台使用指南](docs/librarian-guide.md) · [馆员录屏脚本](docs/librarian-video-scripts.md)：接单、多图回复、跨部门交接、模板投稿和反馈
- [系统架构与消息处理链路](docs/architecture.md)：转发、Filter、调度合批、工单续接、Tier 1/2 RAG、自学习词库、多模态边界与 SQLite 表结构
- [管理后台、权限体系与前端规范](docs/dashboard.md) · [界面偏好](docs/ui-preferences.md)：账号权限、工单流转、通知、备份恢复与界面规范
- [知识与规则资产库、文章清洗与索引热重载](docs/knowledge-assets.md)：6 类可写运行时 Markdown 资产、9 页签资产库、Obsidian 清洗与文章归档
- [模型配置、协议路由与并发控制](docs/model-config.md)：`models.json`、`openai_chat`/`openai_responses`/`systemone` 路由与限流退避
- [全链路分层评测与样本回流](docs/evaluation.md)：三层评测引擎、仓库 68 题只读基线及数量可变的运行期题库、`/dashboard/eval` 与只读脱敏导出
- [服务监控与结构化运行日志](docs/observability.md)：8 项内置依赖监控与四级脱敏日志检索/导出
- [待办与暂缓事项清单](docs/backlog.md)：语料补齐、值班出站告警、阈值校准等后续计划
- [项目背景与演进记录](BACKGROUND.md)、[离线 PoC 参考](rag-poc/README.md)
- 本地进度和历史材料位于主工作区的 `.history/`，不随仓库克隆。当前进度记在 `.history/PROGRESS.jsonl`，旧动作流水归档为 `.history/PROGRESS.legacy.jsonl`。
