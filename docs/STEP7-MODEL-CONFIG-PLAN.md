# Step 7：多提供商模型配置文件、主备回退链、推理强度与前端管理面板方案

> 日期：2026-11-30  
> 状态：已实现并验证（Implemented & Verified）

## 1. 目标与边界

- **建设目标**：
  1. 将零散的环境变量单模型配置升级为后端受限配置文件 `/var/lib/private/wechat-relay/models.json`（权限 `0600`，环境变量 `SUPPORT_MODELS_CONFIG_PATH` 可覆盖），支持配置多个提供商、多个模型、推理强度（`reasoning_effort`）及按业务场景组合主备回退链，并支持前端热修改、免重启生效。
  2. 统一 Chat 模型底层调用为已安装的官方 **`openai` Python SDK（`v3.49.0`）**，支持有序主备故障转移与 `reasoning_effort` / `deepseek_thinking` 推理强度参数适配（遇 `400/422` 不支持时自动剥离参数降级重试一次）。
  3. **Tier 1b 决策路由跨协议回退**：当主选 `/v1/systemone`（`decision-model-preview`）超时或返回 `5xx` 时，自动回退到配置的普通 `openai_chat` 模型，以严格结构化 JSON 完成 `route`、`preset_id` 与 `case_relation` 联合决策。
  4. 在管理员后台新增 `/dashboard/admin/models`（侧边栏「模型配置」），提供提供商管理、模型与推理强度管理、5 大业务槽位主备组合及单模型一键连通测试。
- **兼容性与安全边界**：
  - 当 `models.json` 尚不存在时，启动期自动从现有 `/etc/wechat-relay.env`（`SUPPORT_DECISION_*`、`RAG_LLM_*`、`RAG_EMBEDDING_*`）派生默认配置，零迁移成本。
  - 前端与接口永不明文回显 `api_key`（仅展示掩码 `sk-••••abcd`），编辑提供商时留空 API Key 保留原值。
  - `rag_embedding` 槽位严禁跨不同 `model_name` 做运行时回退（保护 `rag-poc/index_v2` 向量空间一致性），界面切换 Embedding 模型时强提醒重建索引。

## 2. 配置文件结构（`models.json`, `schema_version = 1`）

- `providers[]`：`id`、`name`、`protocol`（`openai_chat` | `openai_responses` | `systemone`）、`base_url`、`api_key`、`default_timeout_seconds`、`max_concurrency`、`enabled`。
- `models[]`：`id`、`name`、`provider_id`、`model_name`、`capabilities`（`chat` / `decision` / `embedding`）、`reasoning_effort`（`default` | `none` | `low` | `medium` | `high`）、`reasoning_style`（`openai_reasoning_effort` | `deepseek_thinking` | `none`）、`timeout_seconds`、`temperature`、`enabled`。
- `slots`（每槽含 `primary` + `fallbacks[]`）：
  - `tier1_decision`（支持 `systemone` + `openai_chat` + `openai_responses` 混合回退链）
  - `tier2_rag_chat`（Tier 2 资料合成与澄清生成）
  - `preset_workflow`（`1.` 模板自动草稿与 AI 双审）
  - `eval_judge`（评测 `--judge` 语义裁判）
  - `rag_embedding`（向量检索，仅限主模型或同 `model_name` 镜像线路）

## 3. 分阶段并行交付

- **M1**：`support_backend/model_config.py` + `support_backend/llm_client.py` + `tests/test_model_config_and_router.py`（配置核心、env 派生、官方 `openai` SDK 路由、跨协议决策回退与单测）。
- **M2（worktree 并行）**：将 `knowledge.py`、`responder.py`、`preset_workflow.py`、`eval_runner.py`、`eval_workspace.py`、`monitor.py` 与 `relay_receiver.py` 接入热重载 `ModelRegistry` / `UnifiedModelRouter`。
- **M3（worktree 并行）**：构建 `support_backend/dashboard_models.py` + `tests/test_dashboard_models.py`，挂载 `/dashboard/admin/models*` 路由与 `wechat-relay.service` 环境变量并上线验收。

## 4. 后续增强（2026-12-01）

- **页面自定义提供商、Base URL 与 API Key 体验升级**：
  - 将 `/dashboard/admin/models` 调整为「1. 提供商池（API 端点与密钥）→ 2. 模型池与推理强度 → 3. 业务槽位主备组合」，当仍处于环境变量初始派生状态（`source="env_fallback"`）时自动展开新增自定义提供商表单。
  - 修复纯 HTML `<details>` 下「新增自定义提供商 / 新增模型 / 取消编辑切换新建」按钮仅跳 `#anchor` 不展开表单的问题（新增 `?new_provider=1`、`?new_model=1` 服务端展开参数）。
  - 支持新增提供商与模型时留空 ID 自动生成合法唯一 slug（`generate_safe_id`），模型表单内新增「`+ 自定义新提供商`」内联选项与原子接口 `ModelRegistry.upsert_model_with_custom_provider`，可在模型页一步填写自定义提供商名称、协议、Base URL 与 API Key 并受限落盘（`0600`），同时保留跨域名/协议改配需重输密钥的防泄漏校验并给出中文提示。

## 5. 后续增强（2026-12-02）

- **自定义提供商接入协议支持 OpenAI Responses API（`openai_responses`）**：
  - [model_config.py](../support_backend/model_config.py) 扩展 `VALID_PROTOCOLS` 与 `CHAT_COMPATIBLE_PROTOCOLS` 支持 `openai_responses`，复用既有的 SSRF/私钥防泄漏与改协议重输 Key 护栏。
  - [llm_client.py](../support_backend/llm_client.py) 新增 `_default_openai_responses_caller`（官方 `openai` SDK `client.responses.create`），直接以 `EasyInputMessageParam` 列表传递 `system`/`developer`/`user` 至 `input`（确保 `json_object` 校验可见提示词中的 `json`）、转换 `reasoning.effort` 与 `text.format={"type": "json_object"}`、复用 [model_config.py](../support_backend/model_config.py) `normalize_openai_base_url` 去重末尾 `/responses`、先防空遍历 `output` 跳过 `reasoning` 与 `content: null` 再兜底读 `output_text`、并沿用 `400/422` 渐进参数降级（含自动剥离 `temperature`），打通全槽位对话、跨协议 `tier1_decision` 决策回退、共享端点 `embedding` 与单模型连通测试。
  - [knowledge.py](../support_backend/knowledge.py) 与 [monitor.py](../support_backend/monitor.py) 同步适配 `openai_responses`（监控深探调用 `POST .../responses`、`max_output_tokens=16` 且不传 `temperature` 并校验 `output`/`status`）；[dashboard_models.py](../support_backend/dashboard_models.py) 在「提供商池」与「新增模型内联自定义提供商」两处下拉框均开放 `OpenAI Responses (openai_responses)` 并支持协议徽标与编辑回显。
- **环境模板去模型化与 `build-index --models-config`**：
  - [deploy/wechat-relay.env.example](../deploy/wechat-relay.env.example) 移除模型端点/密钥变量，默认初始化不带模型配置、由管理员在 `/dashboard/admin/models` 录入并落盘 `models.json`；保留代码层兼容入口。
  - `python -m support_backend build-index`（[knowledge.py](../support_backend/knowledge.py)）新增 `--models-config` 读取最新 `models.json`（复用 [shared.py](../support_backend/shared.py) `load_env_map`），同时保留 `--env-file` 环境变量入口并在两参均未传时自动探测 `SUPPORT_MODELS_CONFIG_PATH`。
