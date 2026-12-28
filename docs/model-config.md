# 模型配置、协议路由与并发控制

模型端点、密钥、推理强度与业务槽位主备链统一收口至受限配置文件 `/var/lib/private/wechat-relay/models.json`（权限 `0600`，可用 `SUPPORT_MODELS_CONFIG_PATH` 覆盖），由管理员在 `/dashboard/admin/models` 热管理、免重启生效。

> [!NOTE]
> 新部署默认无模型冷启动（`deploy/wechat-relay.env.example` 已移除模型端点与密钥变量），管理员在后台录入后即刻生效；代码层仍保留旧环境变量派生兼容入口。

## 1. 配置文件结构（`models.json`）

提供商和模型的 `enabled` 默认为 `true`。要停用，请写 `false`，不要加引号。热重载遇到无效配置时保留上一次有效配置；已加载的文件被移除后，服务改用旧环境变量派生的配置。

- **`providers[]`**：`id`、`name`、`protocol`（`openai_chat` | `openai_responses` | `systemone`）、`base_url`、`api_key`、`default_timeout_seconds`、`max_concurrency`（默认 `2`，范围 `1..64`）、`enabled`。
- **`models[]`**：`id`、`name`、`provider_id`、`model_name`、`capabilities`（`chat` / `decision` / `embedding`）、`reasoning_effort`（`default` | `none` | `low` | `medium` | `high`）、`reasoning_style`（`openai_reasoning_effort` | `deepseek_thinking` | `none`）、`timeout_seconds`、`temperature`、`enabled`。
- **`slots`**（每个业务槽位配置 `primary` + `fallbacks[]`）：
  - `tier1_decision`：Tier 1b 决策与工单续接（支持 `systemone` + `openai_chat` + `openai_responses` 跨协议混排回退）
  - `tier2_rag_chat`：Tier 2 检索合成与澄清生成
  - `preset_workflow`：`1.*` 模板草稿生成与 AI 双审
  - `eval_judge`：评测 `--judge` 语义裁判
  - `rag_embedding`：向量检索与建库。所有主备候选必须使用同一个 `model_name`；更换向量模型时须重建 `index_v2`。

## 2. 统一调用与故障转移（`llm_client.py` / `model_config.py`）

- **协议支持**：
  - `openai_chat` / `openai_responses`：使用官方 `openai` Python SDK，并规范化端点路径。上游以 `400/422` 拒绝不兼容参数时，改用去掉相应参数的请求重试；若错误指出 `temperature`，优先移除它。
  - `systemone`：对接 `/v1/systemone` 多题 `Choice` 协议。超时或报错时回退至槽位中的 `openai_chat` / `openai_responses` 候选，以结构化 JSON 完成分诊。自学习候选只从成功的 SystemOne 决策采集。
- **单次请求超时**：各候选优先使用模型的 `timeout_seconds`，未设置时使用提供商的 `default_timeout_seconds`。旧环境变量派生的 SystemOne 默认 3 秒，可通过 `SUPPORT_DECISION_TIMEOUT_SECONDS` 配置，派生的 Chat 候选为 25 秒。分诊总耗时还包括排队、备用模型调用、兼容性重试和退避等待。
- **并发闸门与退避重试**：
  - 同一在线实例内，线上客服、后台评测、模板工作流和连通测试按 `(origin, api_key_hash)` 共用并发额度。并发上限取共用额度的已启用提供商中最小的 `max_concurrency`，环境变量 `SUPPORT_LLM_MAX_CONCURRENCY` 为旧配置兜底。
  - 每组额度最多积压 8 个等待请求，按先来先服务的顺序放行。每个候选最多排队 2 秒，若候选请求超时更短，则按较短时间等待。队满或排队超时分别记录 `provider_queue_full` 和 `provider_queue_timeout`。路由直接尝试备用模型，全部候选失败后走业务原有的降级逻辑。
  - 独立运行的 CLI 建库和评测进程各自限流，不与线上实例共享额度。离线任务若使用同一上游及密钥，建议避开线上高峰。
  - 多候选槽位优先切换备用候选。全部候选失败后，对遇到 `429`、`502`、`503` 或 `504` 的候选在锁外退避重试。`Retry-After` 支持秒数和 HTTP 日期，仍受退避上限约束。
  - 单候选槽位遇 `timeout` / 传输异常增加 1 次短退避重试（决策 `0.5s`、对话与向量 `1.0s`）。
- **精准错误码透出**：全链路保留上游原因码（`DecisionClientError.reason_code`、`KnowledgeError.full_code`、`TriagePlan.*_error_code`），供日志与评测诊断区分真实业务兜底与上游异常。
  分诊时，漏答或选项不在题目范围内会触发候选回退。SystemOne 分别记录 `missing_answers`、`invalid_choice`。Chat 和 Responses 可以省略置信度，提供时必须是 0 到 1 之间的有限数值（含两端，允许数字字符串）。决策输出无法解析为 JSON 时记录 `llm_invalid_json`，漏答、选项或置信度无效时记录 `llm_invalid_decision`。

## 3. 安全护栏

- **密钥隔离**：前端与接口仅展示掩码。编辑提供商时，只有端点仍同源（URL 方案、主机、端口相同）且提供商协议未变，留空才会沿用原 `api_key`；否则须重新填写。
- 模型端点在配置和调用时都必须使用 HTTPS。仅 `localhost` 和环回 IP 可以使用 HTTP。主服务与保留的离线 PoC 都不跟随模型请求的重定向。
- 主服务默认拒绝内网、环回地址及其 IDNA 变体。接入私有模型服务或本机模型时可开启 `SUPPORT_ALLOW_PRIVATE_MODEL_URLS=true`。非环回地址仍须使用 HTTPS。
- Responses 请求均发送 `store=false`，包括连通测试和兼容性重试。

## 4. 后台管理与建库命令

- `/dashboard/admin/models` 按「服务提供商 → 模型列表 → 业务模型路由」组织。提供商和模型可新增、编辑和确认删除，模型可单独测试连通性。新增时留空 ID 自动生成；新增模型时也可新建提供商。业务模型路由显示各槽位的主模型和回退顺序，可逐槽位编辑。
- `build-index` 不会自动查找中继默认的 `models.json`。显式传入 `--models-config` 时使用指定文件；若文件缺失则报错。两个参数 `--models-config` 和 `--env-file` 都未传时，才从 `SUPPORT_MODELS_CONFIG_PATH` 自动选取存在的文件。使用 `--env-file` 且要使用模型注册表时，需同时传 `--models-config`：
  ```bash
  rag-poc/.venv/bin/python -m support_backend build-index \
    --corpus rag-poc/corpus \
    --index-dir rag-poc/index_v2 \
    --models-config /var/lib/private/wechat-relay/models.json
  ```
