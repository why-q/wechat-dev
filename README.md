# 汕头大学图书馆公众号 AI 客服系统

系统接收图书馆公众号私信，优先用固定答案或公开馆藏服务资料回答常见问题。需要人工处理的咨询转为工单，馆员可在工作台回复读者、转派和结案。

[馆员使用指南](docs/librarian-guide.md) · [管理员指南](docs/dashboard.md) · [部署配置](#环境变量与部署) · [版本发布](https://github.com/why-q/wechat-dev/releases)

## 本机试用

安装 Python 3.11 或更高版本和 [uv](https://docs.astral.sh/uv/)，在项目根目录执行：

```bash
uv run --project rag-poc --locked python docs/dashboard-demo/serve.py
```

打开 `http://127.0.0.1:8765/`，用 `desk`（流通部）、`tech`（技术部）或 `admin`（管理员）登录。本机演示密码均为 `demo1234`。演示站使用虚构数据，不向微信发消息，不调用外部模型。按 `Ctrl+C` 停止，重启后恢复示例。请勿导入真实读者资料或密钥。

## 核心架构

- **微信云托管**：[app.py](app.py) 在转发模式下接收 `/wechat` 推送，通过 HTTPS 转交自建服务器。云端不做模型推理。
- **自建服务器**：[relay_receiver.py](relay_receiver.py) 和 [support_backend/](support_backend/) 负责分诊、存储、检索、微信回发和工作台接口，[frontend/](frontend/) 负责渲染馆员工作台。只有 `0.*` 公开资料参与向量检索，`1.*` 用于固定答案，`9.*` 作为背景资料。
- **备用工具**：[旧单机服务](wechat-dev-test.service) 仅供回滚，[离线 PoC](rag-poc/README.md) 仅供参考。部署自建服务时仍需使用 `rag-poc/` 的依赖和种子语料。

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
| [support_backend/](support_backend/) | 核心业务模块：存储（`schema.py`/`db.py`）、过滤与调度（`filters.py`/`pipeline.py`）、问答与检索（`presets.py`/`decision_client.py`/`knowledge.py`/`responder.py`）、自学习与多模态（`learned_rules.py`/`media.py`）、动态 Markdown 资产迁移与热加载（`assets_migration.py`/`templates.py`/`filter_rules.py`/`prompts.py`/`policies.py`/`articles.py`/`obsidian_cleaner.py`/`rag_pipeline.py`）、模型路由、评测、监控日志、通知，以及工作台路由和业务接口 |
| [frontend/](frontend/) | 工作台 SSR 渲染器、页面模板、样式、字体、图像和脚本。工作台资源仅通过指定静态路由提供。[frontend/local/](frontend/local/) 仅供本机消息看板使用；云镜像只打包该目录的 HTML、CSS、JS 三个前端文件，不含工作台。 |
| [rag-poc/](rag-poc/) | [种子语料](rag-poc/corpus/)、中继与云托管共用的依赖锁文件 `uv.lock`、离线 PoC CLI |
| [data/](data/) | [脱敏问题样本](data/Questions.md)、[启动资产](data/seed-assets/)（过滤规则、策略、提示词、馆内常识、模板）和 [68 道只读基线题](data/seed-assets/eval/cases.jsonl)。评测报告在运行时生成。 |
| [deploy/](deploy/) | Nginx 反代配置（[nginx-wechat-dev-test.conf](deploy/nginx-wechat-dev-test.conf)）与环境变量模板（[wechat-relay.env.example](deploy/wechat-relay.env.example)） |
| [docs/](docs/) | 馆员指南、技术文档和[演示工具](docs/dashboard-demo/)。演示站与正式工作台共用 [frontend/](frontend/) 和 [support_backend/](support_backend/)。 |
| [tests/](tests/) | 回调、中继、工作台和演示站测试。离线问答模块的测试另见 [rag-poc/tests/](rag-poc/tests/)。 |

## 环境变量与部署

### 1. 微信云托管

从仓库根目录使用 [Dockerfile](Dockerfile) 构建镜像。[构建白名单](.dockerignore) 包含回调入口及 `cloud_*.py` 辅助模块、本机消息看板的 `frontend/local/index.html`、`frontend/local/dashboard.css` 和 `frontend/local/dashboard.js`、依赖清单与锁文件、离线问答模块和 Markdown 种子语料。不要把整个工作台打进云镜像。请在云托管控制台配置密钥，不要将密钥写入镜像。

升级前先限制 `/wechat` 只接受微信托管网关的流量，关闭容器公网直连。来源请求头只能用于筛选，不能证明身份。若入口对公网开放，请配置 `WECHAT_TOKEN` 使用签名回调。设置了该令牌时，服务始终校验签名。

受信网关采用端口 `8080`、路径 `/wechat` 和 JSON 消息格式。无签名推送需显式启用，原有两项转发配置需补上第三项，否则服务会拒绝启动。

```ini
WECHAT_FORWARD_URL=https://wechat-dev.997881.xyz/relay/wechat
WECHAT_FORWARD_TOKEN=<与服务器 RELAY_INGEST_TOKEN 一致>
WECHAT_CLOUD_PUSH_ENABLED=true
```

未配置公众号凭据时，云托管推送模式的维护回复默认使用[微信开放接口服务](https://developers.weixin.qq.com/miniprogram/dev/wxcloudservice/wxcloudrun/src/guide/weixin/open.html)。请先在云托管控制台启用该服务、配置所需接口权限并重新构建服务版本。该模式按微信要求使用 HTTP 访问容器内代理，可通过响应头 `x-openapi-seqid` 核实链路。不要在普通公网主机启用此模式。带公众号凭据的直连调用使用 HTTPS。

### 2. 自建服务器（`/etc/wechat-relay.env`，权限 `0600`）

在项目根目录执行 `uv sync --project rag-poc --locked`，为中继服务安装锁定的依赖。部署前将配置样例中的域名、证书路径和项目目录替换为实际值。升级已有服务前先[备份完整状态目录](docs/observability.md#容量预警与离线归档)。

新部署分别生成 `RELAY_INGEST_TOKEN` 和 `RELAY_ADMIN_TOKEN`。前者只接收回调，后者能读取读者消息和执行管理操作。旧部署迁移时，先在中继设置独立管理令牌并更新管理客户端，再切换回调令牌，最后移除共享的 `RELAY_AUTH_TOKEN`。

[wechat-relay.service](wechat-relay.service) 使用 `DynamicUser=yes` 和只读挂载，并将完整 `frontend/` 只读挂载到 `/srv/wechat-relay/frontend/`；运行数据、SQLite 库及可写 Markdown 资产目录放在 `/var/lib/private/wechat-relay/`。前端资源仍只通过工作台列明的 CSS、字体和图片路由提供，不把 `frontend/` 目录公开为静态根目录。完整模板见 [deploy/wechat-relay.env.example](deploy/wechat-relay.env.example)。服务配置文件使用固定的 `BindReadOnlyPaths` 路径，部署到其他项目副本前需按服务器目录核对。切换前须准备同版本的完整代码和 unit；回退时同时恢复匹配的代码与 unit，避免混用。实际 `/etc/wechat-relay.env` 与云托管控制台配置不在仓库中，本节描述仓库配置，不证明线上当前状态：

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

# 在开发机的项目根目录运行两套测试与离线确定性评测
# 先安装锁定依赖，并确保 PATH 中有 node，否则部分前端脚本测试会跳过
uv sync --project rag-poc --locked
rag-poc/.venv/bin/python -m unittest discover -s tests -v
PYTHONPATH=rag-poc rag-poc/.venv/bin/python -m unittest discover -s rag-poc/tests
rag-poc/.venv/bin/python -m support_backend eval --layer deterministic --split all
```

浏览器回归使用 Python Playwright 和对应版本的完整 Chromium（无头运行，单独的 headless shell 不支持本测试所需的通知授权）。先在开发环境准备依赖（也可预置缓存），再从仓库根目录离线运行：

```bash
uv run --project rag-poc --frozen --with playwright==1.66.0 playwright install chromium --no-shell
uv run --offline --project rag-poc --frozen --with playwright==1.66.0 python -m unittest discover -s tests -p 'test_dashboard_browser.py' -v
```

常规 `unittest discover` 在当前 Python 环境有 Playwright 时也会运行这两项，未装 Python 包时跳过。测试用临时演示库和回环端口检查手机、电脑视口，回复只存入演示库，不代表真机、微信或系统通知送达。

## 文档索引

- [全馆推广邮件](docs/staff-mail.md) · [分流与答复复用速览](docs/staff-mail.png) · [带图邮件草稿](docs/staff-mail.eml)
- [馆员工作台使用指南](docs/librarian-guide.md) · [馆员录屏脚本](docs/librarian-video-scripts.md)：接单、多图回复、跨部门交接、模板投稿和反馈
- [系统架构与消息处理链路](docs/architecture.md)：转发、Filter、调度合批、工单续接、Tier 1/2 RAG、自学习词库、多模态边界与 SQLite 表结构
- [管理后台、权限体系与前端规范](docs/dashboard.md) · [界面偏好](docs/ui-preferences.md)：账号权限、工单流转、通知、备份恢复与界面规范
- [知识与规则资产库、文章清洗与索引热重载](docs/knowledge-assets.md)：6 类可写运行时 Markdown 资产、9 页签资产库、Obsidian 清洗与文章归档
- [模型配置、协议路由与并发控制](docs/model-config.md)：`models.json`、`openai_chat`/`openai_responses`/`systemone` 路由与限流退避
- [全链路分层评测与样本回流](docs/evaluation.md)：三层评测引擎、仓库 68 题只读基线及数量可变的运行期题库、`/dashboard/eval` 与只读脱敏导出
- [服务监控与结构化运行日志](docs/observability.md)：8 项内置依赖监控与四级脱敏日志检索/导出
- [待办与暂缓事项清单](docs/backlog.md)：语料补齐、值班出站告警、阈值校准等后续计划
- [项目背景与演进记录](BACKGROUND.md)、[离线 PoC 参考](rag-poc/README.md)
