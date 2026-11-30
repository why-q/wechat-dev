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

- `providers[]`：`id`、`name`、`protocol`（`openai_chat` | `systemone`）、`base_url`、`api_key`、`default_timeout_seconds`、`enabled`。
- `models[]`：`id`、`name`、`provider_id`、`model_name`、`capabilities`（`chat` / `decision` / `embedding`）、`reasoning_effort`（`default` | `none` | `low` | `medium` | `high`）、`reasoning_style`（`openai_reasoning_effort` | `deepseek_thinking` | `none`）、`timeout_seconds`、`temperature`、`enabled`。
- `slots`（每槽含 `primary` + `fallbacks[]`）：
  - `tier1_decision`（支持 `systemone` + `openai_chat` 混合回退链）
  - `tier2_rag_chat`（Tier 2 资料合成与澄清生成）
  - `preset_workflow`（`1.` 模板自动草稿与 AI 双审）
  - `eval_judge`（评测 `--judge` 语义裁判）
  - `rag_embedding`（向量检索，仅限主模型或同 `model_name` 镜像线路）

## 3. 分阶段并行交付

- **M1**：`support_backend/model_config.py` + `support_backend/llm_client.py` + `tests/test_model_config_and_router.py`（配置核心、env 派生、官方 `openai` SDK 路由、跨协议决策回退与单测）。
- **M2（worktree 并行）**：将 `knowledge.py`、`responder.py`、`preset_workflow.py`、`eval_runner.py`、`eval_workspace.py`、`monitor.py` 与 `relay_receiver.py` 接入热重载 `ModelRegistry` / `UnifiedModelRouter`。
- **M3（worktree 并行）**：构建 `support_backend/dashboard_models.py` + `tests/test_dashboard_models.py`，挂载 `/dashboard/admin/models*` 路由与 `wechat-relay.service` 环境变量并上线验收。
