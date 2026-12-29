from __future__ import annotations

MODELS_BASE_PATH = "/dashboard/admin/models"
CUSTOM_PROVIDER_SENTINEL = "__custom__"
def _icon(path: str) -> str:
    return (
        '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true" '
        'stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">'
        f'<path d="{path}"/></svg>'
    )
_EDIT_ICON = _icon("M2 14l.8-3.6L11.5 1.7l2.8 2.8-8.7 8.7zM9.5 3.7l2.8 2.8")
_PROBE_ICON = _icon("M1 8h3l2-6 4 12 2-6h3")
_DELETE_ICON = _icon("M2 4h12M6 4V2h4v2M3.5 4l.8 10h7.4l.8-10M6.5 7v4M9.5 7v4")
_PROTOCOL_LABELS: dict[str, str] = {
    "openai_chat": "OpenAI 兼容",
    "openai_responses": "OpenAI Responses",
    "systemone": "SystemOne",
}
_PROTOCOL_OPTIONS: tuple[tuple[str, str], ...] = (
    ("openai_chat", "OpenAI 兼容 (openai_chat)"),
    ("openai_responses", "OpenAI Responses (openai_responses)"),
    ("systemone", "SystemOne 决策协议 (systemone)"),
)
_CAPABILITY_OPTIONS: tuple[tuple[str, str], ...] = (
    ("chat", "对话合成 (chat)"),
    ("decision", "路由决策 (decision)"),
    ("embedding", "向量检索 (embedding)"),
)
_REASONING_EFFORT_OPTIONS: tuple[tuple[str, str], ...] = (
    ("default", "default · 遵循服务端默认"),
    ("none", "none · 关闭深度思考"),
    ("low", "low · 低推理强度"),
    ("medium", "medium · 中推理强度"),
    ("high", "high · 高推理强度"),
)
_REASONING_STYLE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("openai_reasoning_effort", "openai_reasoning_effort · OpenAI 标准参数"),
    ("deepseek_thinking", "deepseek_thinking · DeepSeek thinking.type"),
    ("none", "none · 不发送推理参数"),
)
_REASONING_STYLE_SHORT: dict[str, str] = {
    "openai_reasoning_effort": "openai_reasoning_effort",
    "deepseek_thinking": "deepseek_thinking",
    "none": "none",
}
