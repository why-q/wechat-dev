"""Step 7 M3a: Pure server-rendered Admin Model & Fallback Configuration page.

Renders the `/dashboard/admin/models` `<main>` fragment using Reading Room OKLCH
tokens from `dashboard.css`, strict HTML escaping on every untrusted field,
zero inline JS event handlers, zero plaintext API key disclosure, and responsive
layout down to 375px mobile without horizontal overflow.
"""

from __future__ import annotations

from collections.abc import Mapping
import json
import math
from typing import Any
from urllib.parse import quote

from .dashboard_controls import action_dialog, compact_item
from .model_config import (
    CANONICAL_SLOTS,
    ModelConfig,
    ModelsConfig,
    ProviderConfig,
    SLOT_ALLOWED_CAPABILITIES,
    SLOT_LABELS,
    SLOT_RAG_EMBEDDING,
    SLOT_TIER1_DECISION,
    SlotConfig,
    mask_api_key,
)
from .shared import escape_html, render_notice_html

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


MODELS_EXTRA_CSS: str = """
/* ============================================================
   Admin Model & Fallback Config (.models-*)
   Reading Room OKLCH tokens only — Day/Night/System compatible
   ============================================================ */
.models-page {
  display: flex;
  flex-direction: column;
  gap: 16px;
  min-width: 0;
  max-width: 100%;
}

.models-page code {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 12px;
  overflow-wrap: anywhere;
  word-break: break-word;
}

.models-page-head {
  margin-bottom: 0;
}

.models-meta-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.models-meta-chip {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  padding: 3px 9px;
  border-radius: var(--radius-small);
  border: 1px solid var(--rule);
  background: var(--surface-tint);
  color: var(--muted);
  font-size: 12px;
  line-height: 1.4;
  max-width: 100%;
}

.models-meta-chip code {
  color: var(--ink);
}

/* Teal badge variant harmonized with Reading Room tokens */
.badge.models-badge-teal {
  background: var(--teal-soft);
  color: var(--teal);
  border: 1px solid var(--teal-border);
}

/* Probe Result Card */
.models-probe-card {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 14px 18px;
  border-radius: var(--radius-medium);
  border: 1px solid var(--rule);
  border-left-width: 3px;
  background: var(--surface);
  min-width: 0;
}

.models-probe-card--ok {
  border-color: var(--green-border);
  border-left-color: var(--green);
  background: var(--green-soft);
  color: var(--green-ink);
}

.models-probe-card--error {
  border-color: var(--rust-border);
  border-left-color: var(--rust);
  background: var(--rust-soft);
  color: var(--rust-ink);
}

.models-probe-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 12px;
}

.models-probe-identity {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.models-probe-title {
  margin: 0;
  font-size: 14.5px;
  font-weight: 650;
  color: var(--ink);
}

.models-probe-card--ok .models-probe-title {
  color: var(--green-ink);
}

.models-probe-card--error .models-probe-title {
  color: var(--rust-ink);
}

.models-probe-duration {
  font-size: 12px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}

.models-probe-message {
  margin: 0;
  font-size: 13px;
  line-height: 1.5;
  overflow-wrap: anywhere;
}

.models-probe-preview {
  margin: 0;
  padding: 8px 12px;
  border-radius: var(--radius-small);
  border: 1px solid var(--rule);
  background: var(--surface);
  color: var(--body-ink);
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 12px;
  line-height: 1.5;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  word-break: break-word;
}

/* Section 1: Business Slots */
.models-slots-form {
  display: flex;
  flex-direction: column;
  gap: 14px;
  min-width: 0;
}

.models-slot-summary {
  display: grid;
  gap: 3px;
  padding: 8px;
  overflow-wrap: anywhere;
  font-size: 13px;
  line-height: 1.5;
}

.models-slot-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 6px 10px;
}

.models-slot-summary span,
.models-slot-key {
  color: var(--muted);
}

.models-slot-caps {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px;
}

.models-slot-note {
  margin: 0;
  padding: 7px 10px;
  border-radius: var(--radius-small);
  border: 1px solid var(--teal-border);
  border-left: 3px solid var(--teal);
  background: var(--teal-soft);
  color: var(--teal);
  font-size: 12px;
  line-height: 1.45;
  overflow-wrap: anywhere;
}

.models-slot-note--warn {
  border-color: var(--ochre-border);
  border-left-color: var(--ochre);
  background: var(--ochre-soft);
  color: var(--ochre-ink);
}

.models-slot-selects {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 10px;
  min-width: 0;
}

.models-field {
  display: flex;
  flex-direction: column;
  gap: 5px;
  min-width: 0;
  color: var(--body-ink);
  font-size: 12.5px;
  font-weight: 550;
}

.models-field .form-control {
  min-width: 0;
  max-width: 100%;
}

.models-field-hint {
  font-size: 11.5px;
  font-weight: 400;
  color: var(--muted);
  line-height: 1.4;
  overflow-wrap: anywhere;
}

.models-form-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: flex-end;
  gap: 10px;
  padding-top: 4px;
}



.models-cell-stack {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
}

.models-badge-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px;
}

.models-url {
  display: inline-block;
  max-width: 260px;
  overflow-wrap: anywhere;
  word-break: break-word;
  color: var(--body-ink);
}

.models-url-compact {
  display: inline-block;
  max-width: 240px;
  font-size: 11.5px;
  overflow-wrap: anywhere;
  word-break: break-word;
  color: var(--muted);
}

.models-inline-link {
  color: var(--teal);
  font-size: 11.5px;
  font-weight: 600;
  text-decoration: none;
}

.models-inline-link:hover {
  text-decoration: underline;
}

.models-inline-provider {
  display: flex;
  flex-direction: column;
  gap: 12px;
  margin: 0;
  padding: 12px 14px;
  border: 1px dashed var(--rule-strong);
  border-radius: var(--radius-small);
  background: var(--surface);
  min-width: 0;
}

.models-inline-provider > legend {
  padding: 0 6px;
  color: var(--ink);
  font-size: 12.5px;
  font-weight: 600;
}

.models-entry-list > li {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  align-items: start;
  gap: 6px;
  border-bottom: 1px solid var(--rule);
}

.models-entry-list .compact-item {
  border-bottom: 0;
}

.models-actions {
  display: flex;
  gap: 2px;
  margin-top: 3px;
}

.models-actions > .button,
.models-inline-form > .button {
  width: 32px;
  min-height: 32px;
  height: 32px;
  padding: 0;
  border: 0;
  background: transparent;
}

.models-slot-summary + .models-actions {
  align-self: center;
  margin-top: 0;
}

.models-inline-form {
  display: inline-flex;
  margin: 0;
}


.models-confirm-form {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  margin: 0;
}


.models-editor-form {
  display: flex;
  flex-direction: column;
  gap: 14px;
  padding: 16px;
  min-width: 0;
}

.models-editor-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
  min-width: 0;
}

.models-editor-grid--wide {
  grid-template-columns: repeat(2, minmax(0, 1fr));
}

.models-checkbox-group {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
}

.models-checkbox-title {
  color: var(--body-ink);
  font-size: 12.5px;
  font-weight: 550;
}

.models-chip-row {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.models-check-chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 5px 10px;
  border-radius: var(--radius-small);
  border: 1px solid var(--rule-strong);
  background: var(--surface);
  color: var(--body-ink);
  font-size: 12.5px;
  font-weight: 500;
  cursor: pointer;
}

.models-check-chip input {
  margin: 0;
}

.models-editor-footer {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px 14px;
  padding-top: 6px;
  border-top: 1px solid var(--rule);
}

.models-entry-list {
  list-style: none;
  margin: 0;
  padding: 0;
}

.models-entry-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 220px), 1fr));
  gap: 12px 20px;
  margin: 0;
}

.models-entry-grid > div {
  min-width: 0;
}

.models-entry-grid dt {
  color: var(--muted);
  font-size: 11.5px;
  font-weight: 550;
}

.models-entry-grid dd {
  min-width: 0;
  margin: 3px 0 0;
  overflow-wrap: anywhere;
  color: var(--body-ink);
  font-size: 13px;
}

.models-empty-state {
  margin: 0;
  padding: 14px 16px;
  border-radius: var(--radius-small);
  border: 1px dashed var(--rule-strong);
  background: var(--surface-tint);
  color: var(--muted);
  font-size: 13px;
}

@media (max-width: 960px) {
  .models-slot-selects {
    grid-template-columns: minmax(0, 1fr);
  }
  .models-editor-grid,
  .models-editor-grid--wide {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

@media (max-width: 640px) {
  .models-editor-grid,
  .models-editor-grid--wide {
    grid-template-columns: minmax(0, 1fr);
  }
  .models-form-actions,
  .models-editor-footer {
    justify-content: stretch;
  }
  .models-form-actions .button,
  .models-editor-footer .button {
    width: 100%;
  }
}
"""


_esc = escape_html


def _encode_query_value(value: str) -> str:
    return _esc(quote(str(value or "").strip(), safe=""))


_render_notice = render_notice_html


def _protocol_label(protocol: str) -> str:
    clean = str(protocol or "").strip().lower()
    return _PROTOCOL_LABELS.get(clean, clean or "未知协议")


def _protocol_badge(protocol: str) -> str:
    clean = str(protocol or "").strip().lower()
    if clean == "systemone":
        return '<span class="badge ochre">SystemOne</span>'
    if clean == "openai_chat":
        return '<span class="badge models-badge-teal">OpenAI 兼容</span>'
    if clean == "openai_responses":
        return '<span class="badge good">OpenAI Responses</span>'
    return f'<span class="badge muted">{_esc(clean or "未知")}</span>'


def _capability_badge(cap: str) -> str:
    clean = str(cap or "").strip().lower()
    if clean == "chat":
        return '<span class="badge good">chat</span>'
    if clean == "decision":
        return '<span class="badge ochre">decision</span>'
    if clean == "embedding":
        return '<span class="badge models-badge-teal">embedding</span>'
    return f'<span class="badge muted">{_esc(clean)}</span>'


def _effort_badge(effort: str) -> str:
    clean = str(effort or "default").strip().lower()
    if clean in {"high", "medium"}:
        return f'<span class="badge ochre">{_esc(clean)}</span>'
    if clean == "low":
        return f'<span class="badge models-badge-teal">{_esc(clean)}</span>'
    if clean == "none":
        return f'<span class="badge muted">{_esc(clean)}</span>'
    return f'<span class="badge good">{_esc(clean)}</span>'


def _format_number(value: float | None) -> str:
    if value is None or isinstance(value, bool):
        return ""
    try:
        num = float(value)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(num):
        return ""
    if num.is_integer():
        return str(int(num))
    return f"{num:g}"


def _render_page_header(
    config: ModelsConfig,
    *,
    config_path: str,
    current_username: str,
) -> str:
    is_file_source = str(config.source or "").strip().lower() == "file"
    source_badge = (
        '<span class="badge good">已落盘 models.json</span>'
        if is_file_source
        else '<span class="badge ochre">沿用环境变量 · 保存后生成配置文件</span>'
    )
    meta_chips: list[str] = [source_badge]
    clean_path = str(config_path or "").strip()
    if clean_path:
        meta_chips.append(
            f'<span class="models-meta-chip">配置路径 <code>{_esc(clean_path)}</code></span>'
        )
    clean_user = str(current_username or "").strip() or "admin"
    meta_chips.append(
        f'<span class="models-meta-chip">当前操作人 <code>{_esc(clean_user)}</code></span>'
    )
    return (
        '<section class="page-head page-head--compact models-page-head" aria-labelledby="models-page-title">'
        '<div class="page-title-group">'
        '<h1 id="models-page-title">模型配置</h1>'
        "</div>"
        '<div class="page-meta models-meta-bar">'
        f'{"".join(meta_chips)}'
        "</div>"
        "</section>"
    )


def _render_probe_result_card(probe_result: Mapping[str, Any] | None) -> str:
    if not isinstance(probe_result, Mapping) or not probe_result:
        return ""
    ok = bool(probe_result.get("ok"))
    card_cls = "models-probe-card models-probe-card--ok" if ok else "models-probe-card models-probe-card--error"
    status_badge = (
        '<span class="badge good">连通成功</span>'
        if ok
        else '<span class="badge urgent">连通失败</span>'
    )
    model_id = str(probe_result.get("model_id") or "").strip()
    model_name = str(probe_result.get("model_name") or "").strip()
    protocol = str(probe_result.get("protocol") or "").strip()
    message = str(probe_result.get("message") or "").strip()
    preview = str(probe_result.get("preview") or "").strip()
    duration_raw = probe_result.get("duration_ms")
    duration_html = ""
    if duration_raw is not None and not isinstance(duration_raw, bool) and str(duration_raw).strip() != "":
        try:
            dur_num = float(duration_raw)
        except (TypeError, ValueError):
            dur_text = f"{duration_raw} ms"
        else:
            dur_text = f"{int(round(dur_num))} ms" if math.isfinite(dur_num) else "—"
        duration_html = f'<span class="models-probe-duration">耗时 {_esc(dur_text)}</span>'

    identity_parts: list[str] = [status_badge]
    if model_id:
        identity_parts.append(f'<strong class="models-probe-title"><code>{_esc(model_id)}</code></strong>')
    if model_name:
        identity_parts.append(f'<span class="models-meta-chip">模型 <code>{_esc(model_name)}</code></span>')
    if protocol:
        identity_parts.append(_protocol_badge(protocol))

    msg_html = f'<p class="models-probe-message">{_esc(message)}</p>' if message else ""
    preview_html = (
        f'<pre class="models-probe-preview">{_esc(preview)}</pre>'
        if preview
        else ""
    )
    role = "status" if ok else "alert"
    dur_label = ""
    if duration_raw is not None and not isinstance(duration_raw, bool) and str(duration_raw).strip() != "":
        dur_label = f"耗时 {dur_text}"
    summary_bits = [bit for bit in (model_id, f"模型 {model_name}" if model_name else "", dur_label) if bit]
    modal_title = "模型连通测试成功" if ok else "模型连通测试失败"
    modal_msg = message or ("目标模型 API 连通正常。" if ok else "目标模型 API 连通失败，请检查密钥、地址或网络状态。")
    modal_details: list[str] = []
    if summary_bits:
        modal_details.append(" · ".join(summary_bits))
    if preview:
        modal_details.append(f"返回预览：{preview[:220]}")
    details_attr = (
        f' data-feedback-details="{_esc(json.dumps(modal_details, ensure_ascii=False))}"'
        if modal_details
        else ""
    )
    return (
        f'<section class="{card_cls}" role="{role}" aria-label="模型连通测试结果" '
        'data-feedback-modal="1" data-feedback-keep="1" '
        f'data-feedback-kind="{"success" if ok else "error"}" '
        f'data-feedback-title="{_esc(modal_title)}" '
        f'data-feedback-message="{_esc(modal_msg)}"'
        f"{details_attr}>"
        '<div class="models-probe-head">'
        f'<div class="models-probe-identity">{"".join(identity_parts)}</div>'
        f"{duration_html}"
        "</div>"
        f"{msg_html}"
        f"{preview_html}"
        "</section>"
    )


def _render_slot_select(
    *,
    field_name: str,
    label: str,
    selected_id: str,
    compatible_models: list[ModelConfig],
    provider_map: dict[str, ProviderConfig],
    empty_label: str,
) -> str:
    options: list[str] = [f'<option value="">{_esc(empty_label)}</option>']
    seen_ids: set[str] = set()
    for model in compatible_models:
        seen_ids.add(model.id)
        prov = provider_map.get(model.provider_id)
        disabled_suffix = ""
        if not model.enabled or (prov is not None and not prov.enabled):
            disabled_suffix = " · 已停用"
        opt_label = f"{model.name} ({model.model_name} · {model.reasoning_effort}{disabled_suffix})"
        selected_attr = " selected" if model.id == selected_id else ""
        options.append(
            f'<option value="{_esc(model.id)}"{selected_attr}>{_esc(opt_label)}</option>'
        )
    if selected_id and selected_id not in seen_ids:
        options.append(
            f'<option value="{_esc(selected_id)}" selected>{_esc(selected_id)}（当前不在兼容列表）</option>'
        )
    return (
        f'<label class="models-field">{_esc(label)}'
        f'<select class="form-control" name="{_esc(field_name)}">'
        f'{"".join(options)}'
        "</select>"
        "</label>"
    )


def _render_slots_section(
    config: ModelsConfig,
    provider_map: dict[str, ProviderConfig],
    *,
    edit_slot: str = "",
    notice: str = "",
    notice_kind: str = "info",
) -> str:
    rows: list[str] = []
    model_names = {model.id: model.name for model in config.models}
    for slot_name in CANONICAL_SLOTS:
        allowed_caps = SLOT_ALLOWED_CAPABILITIES[slot_name]
        compatible_models = [
            model
            for model in config.models
            if any(cap in allowed_caps for cap in model.capabilities)
        ]
        slot_cfg = config.slots.get(slot_name, SlotConfig())
        primary_id = slot_cfg.primary
        fb1_id = slot_cfg.fallbacks[0] if len(slot_cfg.fallbacks) > 0 else ""
        fb2_id = slot_cfg.fallbacks[1] if len(slot_cfg.fallbacks) > 1 else ""

        cap_badges = "".join(_capability_badge(cap) for cap in sorted(allowed_caps))
        note_html = ""
        if slot_name == SLOT_TIER1_DECISION:
            note_html = (
                '<p class="models-slot-note">'
                "支持主选 SystemOne，回退选普通 OpenAI Chat / Responses 模型实现跨协议 JSON 决策兜底"
                "</p>"
            )
        elif slot_name == SLOT_RAG_EMBEDDING:
            note_html = (
                '<p class="models-slot-note models-slot-note--warn">'
                "更换不同 Embedding 模型名后必须重建 <code>rag-poc/index_v2</code>；"
                "仅支持同 <code>model_name</code> 多线路镜像回退"
                "</p>"
            )

        empty_primary = "（未配置主模型）" if compatible_models else "（暂无兼容模型）"
        empty_fb = "（无回退）"
        selects_html = (
            _render_slot_select(
                field_name=f"slot_{slot_name}_primary",
                label="主模型",
                selected_id=primary_id,
                compatible_models=compatible_models,
                provider_map=provider_map,
                empty_label=empty_primary,
            )
            + _render_slot_select(
                field_name=f"slot_{slot_name}_fallback1",
                label="回退模型 1",
                selected_id=fb1_id,
                compatible_models=compatible_models,
                provider_map=provider_map,
                empty_label=empty_fb,
            )
            + _render_slot_select(
                field_name=f"slot_{slot_name}_fallback2",
                label="回退模型 2",
                selected_id=fb2_id,
                compatible_models=compatible_models,
                provider_map=provider_map,
                empty_label=empty_fb,
            )
        )

        slot_title = SLOT_LABELS.get(slot_name, slot_name)
        primary_summary = model_names.get(primary_id, primary_id) or "未配置"
        fallback_summary = " → ".join(
            model_names.get(model_id, model_id) for model_id in slot_cfg.fallbacks
        ) or "无"
        editing = slot_name == edit_slot
        form_body = (
            (render_notice_html(notice, notice_kind) if editing else "")
            + f'<form class="models-slots-form" method="post" action="{MODELS_BASE_PATH}/slots">'
            '<div class="models-slot-head">'
            f'<code class="models-slot-key">{_esc(slot_name)}</code>'
            f'<div class="models-slot-caps">{cap_badges}</div>'
            "</div>"
            f"{note_html}"
            f'<div class="models-slot-selects">{selects_html}</div>'
            '<div class="models-form-actions">'
            '<button class="button" type="submit">保存路由并热生效</button>'
            "</div></form>"
        )
        editor = action_dialog(
            f"slot-editor-{slot_name}", f"编辑业务路由：{slot_title}", form_body,
            opened=editing, icon_svg=_EDIT_ICON,
        )
        rows.append(
            f'<li id="route-{slot_name}"><div class="models-slot-summary">'
            f'<strong>{_esc(slot_title)}</strong>'
            f'<span>主模型：{_esc(primary_summary)} · 回退：{_esc(fallback_summary)}</span>'
            f'</div><div class="models-actions">{editor}</div></li>'
        )

    return (
        '<section class="panel panel--span-12 models-section" id="slots-section" aria-labelledby="models-slots-title">'
        '<div class="panel-head">'
        "<div>"
        '<h2 id="models-slots-title">业务模型路由</h2>'
        "</div>"
        '<div class="panel-head-actions">'
        f'<span class="period-chip">共 {len(CANONICAL_SLOTS)} 个业务槽位</span>'
        "</div>"
        "</div>"
        f'<ul class="models-entry-list">{"".join(rows)}</ul>'
        "</section>"
    )


def _render_model_editor(
    config: ModelsConfig,
    *,
    editing_model: ModelConfig | None,
    force_open: bool,
    notice: str = "",
    notice_kind: str = "info",
) -> str:
    is_editing = editing_model is not None

    mid = editing_model.id if is_editing else ""
    name = editing_model.name if is_editing else ""
    provider_id = editing_model.provider_id if is_editing else ""
    model_name = editing_model.model_name if is_editing else ""
    selected_caps = set(editing_model.capabilities) if is_editing else {"chat"}
    effort = editing_model.reasoning_effort if is_editing else "default"
    style = editing_model.reasoning_style if is_editing else "openai_reasoning_effort"
    timeout_val = _format_number(editing_model.timeout_seconds) if is_editing else ""
    temp_val = _format_number(editing_model.temperature) if is_editing else ""
    enabled = editing_model.enabled if is_editing else True

    summary_title = (
        f"编辑模型：{editing_model.name} ({editing_model.id})"
        if is_editing
        else "新增模型配置"
    )

    provider_options: list[str] = []
    seen_provs: set[str] = set()
    for prov in config.providers:
        seen_provs.add(prov.id)
        sel = " selected" if prov.id == provider_id else ""
        opt_text = f"{prov.name} ({prov.base_url} · {_protocol_label(prov.protocol)})"
        provider_options.append(f'<option value="{_esc(prov.id)}"{sel}>{_esc(opt_text)}</option>')
    if provider_id and provider_id not in seen_provs:
        provider_options.append(
            f'<option value="{_esc(provider_id)}" selected>{_esc(provider_id)}（未找到）</option>'
        )
    custom_selected = " selected" if (not config.providers and not provider_id) else ""
    provider_options.append(
        f'<option value="{_esc(CUSTOM_PROVIDER_SENTINEL)}"{custom_selected}>'
        "+ 自定义新提供商（填写下方名称、Base URL 与 API Key）"
        "</option>"
    )

    cap_chips: list[str] = []
    for cap_val, cap_label in _CAPABILITY_OPTIONS:
        checked = " checked" if cap_val in selected_caps else ""
        cap_chips.append(
            '<label class="models-check-chip">'
            f'<input type="checkbox" name="cap" value="{_esc(cap_val)}"{checked}>'
            f"<span>{_esc(cap_label)}</span>"
            "</label>"
        )

    effort_opts = "".join(
        f'<option value="{_esc(val)}"{" selected" if val == effort else ""}>{_esc(lbl)}</option>'
        for val, lbl in _REASONING_EFFORT_OPTIONS
    )
    style_opts = "".join(
        f'<option value="{_esc(val)}"{" selected" if val == style else ""}>{_esc(lbl)}</option>'
        for val, lbl in _REASONING_STYLE_OPTIONS
    )
    custom_protocol_opts = "".join(
        f'<option value="{_esc(val)}"{" selected" if val == "openai_chat" else ""}>{_esc(lbl)}</option>'
        for val, lbl in _PROTOCOL_OPTIONS
    )
    enabled_checked = " checked" if enabled else ""
    cancel_link = (
        f'<a class="button button--quiet button--xs" href="{MODELS_BASE_PATH}?new_model=1#model-editor">取消编辑并切换为新建</a>'
        if is_editing
        else ""
    )
    submit_label = "更新模型配置" if is_editing else "保存模型配置"

    form_body = (
        render_notice_html(notice, notice_kind)
        + f'<form class="models-editor-form" method="post" action="{MODELS_BASE_PATH}/model/save">'
        + (f'<input type="hidden" name="edit_id" value="{_esc(editing_model.id)}">' if is_editing else "")
        + '<div class="models-editor-grid">'
        '<label class="models-field">显示名称'
        f'<input class="form-control" name="name" value="{_esc(name)}" required '
        'maxlength="120" autocomplete="off" placeholder="如 DeepSeek V3.2 主线路">'
        "</label>"
        '<label class="models-field">上游模型名 (model_name)'
        f'<input class="form-control" name="model_name" value="{_esc(model_name)}" required '
        'maxlength="128" autocomplete="off" placeholder="如 deepseek-chat / gpt-4.1-mini">'
        "</label>"
        '<label class="models-field">所属提供商'
        '<select class="form-control" name="provider_id" required>'
        f'{"".join(provider_options)}'
        "</select>"
        '<span class="models-field-hint">可选已有提供商，或选「+ 自定义新提供商」在下方直接填写 Base URL 与 Key</span>'
        "</label>"
        '<label class="models-field">模型 ID（选填）'
        f'<input class="form-control" name="id" value="{_esc(mid)}" '
        'pattern="[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}" maxlength="64" autocomplete="off" '
        'placeholder="留空按模型名自动生成">'
        '<span class="models-field-hint">唯一标识；留空自动生成，保持原 ID 保存即原地更新</span>'
        "</label>"
        '<label class="models-field">推理强度 (reasoning_effort)'
        '<select class="form-control" name="reasoning_effort">'
        f"{effort_opts}"
        "</select>"
        "</label>"
        '<label class="models-field">推理协议风格 (reasoning_style)'
        '<select class="form-control" name="reasoning_style">'
        f"{style_opts}"
        "</select>"
        "</label>"
        '<label class="models-field">单次超时秒数（选填）'
        f'<input class="form-control" type="number" name="timeout_seconds" value="{_esc(timeout_val)}" '
        'min="0.5" max="300" step="0.5" placeholder="留空继承提供商默认超时">'
        "</label>"
        '<label class="models-field">采样温度 temperature（选填）'
        f'<input class="form-control" type="number" name="temperature" value="{_esc(temp_val)}" '
        'min="0" max="2" step="0.05" placeholder="留空使用调用场景默认值">'
        "</label>"
        '<div class="models-checkbox-group">'
        '<span class="models-checkbox-title">启用状态</span>'
        '<div class="models-chip-row">'
        '<label class="models-check-chip">'
        f'<input type="checkbox" name="enabled" value="1"{enabled_checked}>'
        "<span>启用此模型参与槽位调度</span>"
        "</label>"
        "</div>"
        "</div>"
        "</div>"
        '<fieldset class="models-inline-provider">'
        "<legend>自定义新提供商（当上方选择「+ 自定义新提供商」时填写，保存模型时一并创建）</legend>"
        '<div class="models-editor-grid">'
        '<label class="models-field">自定义提供商名称'
        '<input class="form-control" name="custom_provider_name" maxlength="120" autocomplete="off" '
        'placeholder="如 OpenRouter / 硅基流动 / 自建网关">'
        "</label>"
        '<label class="models-field">接入协议'
        '<select class="form-control" name="custom_provider_protocol">'
        f"{custom_protocol_opts}"
        "</select>"
        "</label>"
        '<label class="models-field">提供商 ID（选填）'
        '<input class="form-control" name="custom_provider_id" '
        'pattern="[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}" maxlength="64" autocomplete="off" '
        'placeholder="留空自动生成">'
        "</label>"
        "</div>"
        '<div class="models-editor-grid">'
        '<label class="models-field">自定义 Base URL'
        '<input class="form-control" type="url" name="custom_provider_base_url" autocomplete="off" '
        'placeholder="https://api.example.com/v1">'
        "</label>"
        '<label class="models-field">自定义 API Key'
        '<input class="form-control" type="password" name="custom_provider_api_key" '
        'autocomplete="new-password" placeholder="输入上游 API Key（如 sk-...）">'
        "</label>"
        '<label class="models-field">提供商默认超时秒数（选填）'
        '<input class="form-control" type="number" name="custom_provider_timeout_seconds" '
        'min="0.5" max="300" step="0.5" placeholder="留空默认 20s / SystemOne 3s">'
        "</label>"
        '<label class="models-field">提供商最大并发数（选填）'
        '<input class="form-control" type="number" name="custom_provider_max_concurrency" '
        'min="1" max="64" step="1" placeholder="留空默认 2；易 429 中转建议填 1">'
        "</label>"
        "</div>"
        "</fieldset>"
        '<div class="models-checkbox-group">'
        '<span class="models-checkbox-title">模型能力标签（至少勾选一项）</span>'
        f'<div class="models-chip-row">{"".join(cap_chips)}</div>'
        "</div>"
        '<div class="models-editor-footer">'
        f"<div>{cancel_link}</div>"
        f'<button class="button" type="submit">{_esc(submit_label)}</button>'
        "</div>"
        "</form>"
    )
    return action_dialog(
        "model-editor",
        summary_title if is_editing else "新增模型",
        form_body,
        title=summary_title,
        opened=force_open or is_editing,
        icon_svg=_EDIT_ICON if is_editing else "",
    )


def _entry_actions(item: ModelConfig | ProviderConfig, editor: str, probe_form: str = "") -> str:
    kind, label = ("model", "模型") if isinstance(item, ModelConfig) else ("provider", "提供商")
    if not editor:
        edit_href = f"{MODELS_BASE_PATH}?edit_{kind}={_encode_query_value(item.id)}#{kind}-editor"
        edit_label = f"编辑{label}：{_esc(item.name)}"
        editor = (
            f'<a class="button button--quiet" href="{edit_href}" aria-haspopup="dialog" '
            f'aria-label="{edit_label}" title="{edit_label}">{_EDIT_ICON}</a>'
        )
    delete_dialog = action_dialog(
        f"{kind}-delete-{quote(item.id, safe='')}",
        f"删除{label}：{item.name}",
        f'<form class="models-confirm-form" method="post" action="{MODELS_BASE_PATH}/{kind}/delete">'
        f'<input type="hidden" name="{kind}_id" value="{_esc(item.id)}">'
        '<button class="button button--danger button--xs" type="submit">确认删除</button>'
        "</form>",
        danger=True,
        icon_svg=_DELETE_ICON,
    )
    return f'<div class="models-actions">{editor}{probe_form}{delete_dialog}</div>'


def _render_models_section(
    config: ModelsConfig,
    provider_map: dict[str, ProviderConfig],
    *,
    edit_model_id: str,
    open_model_editor: bool = False,
    notice: str = "",
    notice_kind: str = "info",
) -> str:
    clean_edit_id = str(edit_model_id or "").strip()
    editing_model = config.model_map().get(clean_edit_id) if clean_edit_id else None
    editor_html = _render_model_editor(
        config,
        editing_model=editing_model,
        force_open=bool(clean_edit_id or open_model_editor),
        notice=notice if (clean_edit_id or open_model_editor) else "",
        notice_kind=notice_kind,
    )

    if not config.models:
        list_html = (
            '<p class="models-empty-state">'
            "当前尚未配置任何模型。新增模型时，可同时创建自定义提供商。"
            "</p>"
        )
    else:
        rows: list[str] = []
        for model in config.models:
            prov = provider_map.get(model.provider_id)
            if prov is not None:
                prov_edit_href = f"{MODELS_BASE_PATH}?edit_provider={_encode_query_value(prov.id)}#provider-editor"
                prov_html = (
                    '<div class="models-cell-stack">'
                    f"<span>{_esc(prov.name)}</span>"
                    f'<div class="models-badge-row">{_protocol_badge(prov.protocol)}'
                    f'<a class="models-inline-link" href="{prov_edit_href}">编辑端点/Key</a></div>'
                    f'<code class="models-url-compact">{_esc(prov.base_url)}</code>'
                    "</div>"
                )
            else:
                prov_html = f'<span class="badge urgent">{_esc(model.provider_id)}（缺失）</span>'

            caps_html = "".join(_capability_badge(cap) for cap in model.capabilities)
            style_label = _REASONING_STYLE_SHORT.get(model.reasoning_style, model.reasoning_style)
            reasoning_html = (
                '<div class="models-cell-stack">'
                f'<div class="models-badge-row">{_effort_badge(model.reasoning_effort)}</div>'
                f'<span class="models-field-hint"><code>{_esc(style_label)}</code></span>'
                "</div>"
            )
            timeout_text = _format_number(model.timeout_seconds)
            prov_timeout_text = _format_number(prov.default_timeout_seconds) if prov is not None else ""
            timeout_str = f"{timeout_text}s" if timeout_text else (f"继承 {prov_timeout_text}s" if prov_timeout_text else "—")
            temp_text = _format_number(model.temperature)
            status_badges = [
                '<span class="badge good">启用</span>'
                if model.enabled
                else '<span class="badge muted">已停用</span>'
            ]
            if prov is not None and not prov.enabled:
                status_badges.append('<span class="badge ochre">提供商已停用</span>')

            probe_form = (
                f'<form class="models-inline-form" method="post" action="{MODELS_BASE_PATH}/probe" '
                'data-pending-immediate="1" data-pending-title="正在执行模型连通测试" '
                f'data-pending-desc="正在向模型 {_esc(model.name or model.id)} 发起真实 API 探测请求并测量延迟，请稍候…">'
                f'<input type="hidden" name="model_id" value="{_esc(model.id)}">'
                '<button class="button button--quiet" type="submit" title="连通测试" '
                f'aria-label="连通测试：{_esc(model.name or model.id)}">{_PROBE_ICON}</button>'
                "</form>"
            )
            entry_details = (
                '<dl class="models-entry-grid">'
                f'<div><dt>ID</dt><dd><code>{_esc(model.id)}</code></dd></div>'
                f'<div><dt>提供商</dt><dd>{prov_html}</dd></div>'
                f'<div><dt>上游模型名</dt><dd><code>{_esc(model.model_name)}</code></dd></div>'
                f'<div><dt>能力</dt><dd><div class="models-badge-row">{caps_html}</div></dd></div>'
                f'<div><dt>推理配置</dt><dd>{reasoning_html}</dd></div>'
                f'<div><dt>超时</dt><dd>{_esc(timeout_str)}</dd></div>'
                f'<div><dt>采样温度</dt><dd>{_esc(temp_text or "默认")}</dd></div>'
                f'<div><dt>状态</dt><dd><div class="models-badge-row">{"".join(status_badges)}</div></dd></div>'
                "</dl>"
            )
            summary = (
                f'<span><strong>{_esc(model.name)}</strong> · <code>{_esc(model.id)}</code> · '
                f'<code>{_esc(model.model_name)}</code> {"".join(status_badges)}</span>'
            )
            model_key = f"model-{quote(model.id, safe='')}"
            actions = _entry_actions(model, editor_html if model is editing_model else "", probe_form)
            rows.append(f'<li>{compact_item(summary, entry_details, key=model_key)}{actions}</li>')
        list_html = f'<ul class="models-entry-list">{"".join(rows)}</ul>'

    if editing_model:
        editor_html = f'<a class="button button--quiet" href="{MODELS_BASE_PATH}?new_model=1">新增模型</a>'

    return (
        '<section class="panel panel--span-12 models-section" aria-labelledby="models-pool-title">'
        '<div class="panel-head">'
        "<div>"
        '<h2 id="models-pool-title">模型列表</h2>'
        "</div>"
        '<div class="panel-head-actions">'
        f'<span class="period-chip">共 {len(config.models)} 个模型</span>'
        f"{editor_html}"
        "</div>"
        "</div>"
        f"{list_html}"
        "</section>"
    )


def _render_provider_editor(
    config: ModelsConfig,
    *,
    editing_provider: ProviderConfig | None,
    force_open: bool,
    notice: str = "",
    notice_kind: str = "info",
) -> str:
    is_editing = editing_provider is not None

    pid = editing_provider.id if is_editing else ""
    name = editing_provider.name if is_editing else ""
    protocol = editing_provider.protocol if is_editing else "openai_chat"
    base_url = editing_provider.base_url if is_editing else ""
    timeout_val = (
        (_format_number(editing_provider.default_timeout_seconds) or "20")
        if is_editing
        else "20"
    )
    max_conc_val = str(editing_provider.max_concurrency) if is_editing else "2"
    enabled = editing_provider.enabled if is_editing else True
    masked_hint = mask_api_key(editing_provider.api_key) if is_editing else ""

    summary_title = (
        f"编辑提供商：{editing_provider.name} ({editing_provider.id})"
        if is_editing
        else "新增自定义提供商（Base URL 与 API Key）"
    )
    protocol_opts = "".join(
        f'<option value="{_esc(val)}"{" selected" if val == protocol else ""}>{_esc(lbl)}</option>'
        for val, lbl in _PROTOCOL_OPTIONS
    )
    key_required_attr = "" if is_editing else " required"
    key_placeholder = (
        "留空保留原密钥；修改 Base URL 域名或协议时需重新填写"
        if is_editing
        else "输入上游 API Key（如 sk-...）"
    )
    key_hint = (
        f'当前已存密钥（已脱敏）：<code>{_esc(masked_hint or "已配置")}</code>；仅改名称/超时/路径时留空保留，修改 Base URL 域名或协议时需重新填写'
        if is_editing
        else "直接在此填写 API Key；仅写入 0600 权限配置文件，页面永不明文回显"
    )
    enabled_checked = " checked" if enabled else ""
    cancel_link = (
        f'<a class="button button--quiet button--xs" href="{MODELS_BASE_PATH}?new_provider=1#provider-editor">取消编辑并切换为新建</a>'
        if is_editing
        else ""
    )
    submit_label = "更新提供商配置" if is_editing else "保存提供商配置"

    form_body = (
        render_notice_html(notice, notice_kind)
        + f'<form class="models-editor-form" method="post" action="{MODELS_BASE_PATH}/provider/save">'
        + (f'<input type="hidden" name="edit_id" value="{_esc(editing_provider.id)}">' if is_editing else "")
        + '<div class="models-editor-grid">'
        '<label class="models-field">提供商名称'
        f'<input class="form-control" name="name" value="{_esc(name)}" required '
        'maxlength="120" autocomplete="off" placeholder="如 DeepSeek 官方 / OpenRouter / 硅基流动 / 自建网关">'
        "</label>"
        '<label class="models-field">接入协议'
        '<select class="form-control" name="protocol">'
        f"{protocol_opts}"
        "</select>"
        "</label>"
        '<label class="models-field">提供商 ID（选填）'
        f'<input class="form-control" name="id" value="{_esc(pid)}" '
        'pattern="[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}" maxlength="64" autocomplete="off" '
        'placeholder="留空按名称或域名自动生成">'
        '<span class="models-field-hint">唯一标识；留空自动生成，保持原 ID 保存即原地更新</span>'
        "</label>"
        "</div>"
        '<div class="models-editor-grid models-editor-grid--wide">'
        '<label class="models-field">API Base URL'
        f'<input class="form-control" type="url" name="base_url" value="{_esc(base_url)}" required '
        'autocomplete="off" placeholder="https://api.example.com/v1">'
        '<span class="models-field-hint">支持任意合法 http(s) 地址，禁止内嵌账号密码或查询参数</span>'
        "</label>"
        '<label class="models-field">API Key'
        '<input class="form-control" type="password" name="api_key" autocomplete="new-password" '
        f'placeholder="{_esc(key_placeholder)}"{key_required_attr}>'
        f'<span class="models-field-hint">{key_hint}</span>'
        "</label>"
        "</div>"
        '<div class="models-editor-grid">'
        '<label class="models-field">默认超时秒数'
        f'<input class="form-control" type="number" name="default_timeout_seconds" value="{_esc(timeout_val)}" '
        'min="0.5" max="300" step="0.5" required>'
        "</label>"
        '<label class="models-field">最大并发数 (max_concurrency)'
        f'<input class="form-control" type="number" name="max_concurrency" value="{_esc(max_conc_val)}" '
        'min="1" max="64" step="1" required>'
        '<span class="models-field-hint">线上客服与离线评测共享该上限，中转易 429 时建议设为 1 或 2</span>'
        "</label>"
        '<div class="models-checkbox-group">'
        '<span class="models-checkbox-title">启用状态</span>'
        '<div class="models-chip-row">'
        '<label class="models-check-chip">'
        f'<input type="checkbox" name="enabled" value="1"{enabled_checked}>'
        "<span>启用此提供商</span>"
        "</label>"
        "</div>"
        "</div>"
        "</div>"
        '<div class="models-editor-footer">'
        f"<div>{cancel_link}</div>"
        f'<button class="button" type="submit">{_esc(submit_label)}</button>'
        "</div>"
        "</form>"
    )
    return action_dialog(
        "provider-editor",
        summary_title if is_editing else "新增自定义提供商",
        form_body,
        title=summary_title,
        opened=force_open or is_editing,
        icon_svg=_EDIT_ICON if is_editing else "",
    )


def _render_providers_section(
    config: ModelsConfig,
    *,
    edit_provider_id: str,
    open_provider_editor: bool = False,
    notice: str = "",
    notice_kind: str = "info",
) -> str:
    clean_edit_id = str(edit_provider_id or "").strip()
    editing_provider = config.provider_map().get(clean_edit_id) if clean_edit_id else None
    editor_html = _render_provider_editor(
        config,
        editing_provider=editing_provider,
        force_open=bool(clean_edit_id or open_provider_editor),
        notice=notice if (clean_edit_id or open_provider_editor) else "",
        notice_kind=notice_kind,
    )

    if not config.providers:
        list_html = (
            '<p class="models-empty-state">'
            "当前尚未配置任何提供商。请使用「新增自定义提供商」按钮填写 Base URL 与 API Key。"
            "</p>"
        )
    else:
        rows: list[str] = []
        for prov in config.providers:
            masked_key = mask_api_key(prov.api_key) or "未配置"
            status_badge = (
                '<span class="badge good">启用</span>'
                if prov.enabled
                else '<span class="badge muted">已停用</span>'
            )
            prov_timeout_fmt = _format_number(prov.default_timeout_seconds)
            prov_timeout_str = f"{prov_timeout_fmt}s" if prov_timeout_fmt else "—"
            entry_details = (
                '<dl class="models-entry-grid">'
                f'<div><dt>ID</dt><dd><code>{_esc(prov.id)}</code></dd></div>'
                f'<div><dt>接入协议</dt><dd>{_protocol_badge(prov.protocol)}</dd></div>'
                f'<div><dt>Base URL</dt><dd><code class="models-url">{_esc(prov.base_url)}</code></dd></div>'
                f'<div><dt>API Key</dt><dd><code>{_esc(masked_key)}</code></dd></div>'
                f'<div><dt>默认超时</dt><dd>{_esc(prov_timeout_str)}</dd></div>'
                f'<div><dt>最大并发</dt><dd>{prov.max_concurrency}</dd></div>'
                f'<div><dt>状态</dt><dd>{status_badge}</dd></div>'
                "</dl>"
            )
            summary = (
                f'<span><strong>{_esc(prov.name)}</strong> · <code>{_esc(prov.id)}</code> · '
                f'{_protocol_badge(prov.protocol)} {status_badge}</span>'
            )
            prov_key = f"provider-{quote(prov.id, safe='')}"
            actions = _entry_actions(prov, editor_html if prov is editing_provider else "")
            rows.append(f'<li>{compact_item(summary, entry_details, key=prov_key)}{actions}</li>')
        list_html = f'<ul class="models-entry-list">{"".join(rows)}</ul>'

    if editing_provider:
        editor_html = f'<a class="button button--quiet" href="{MODELS_BASE_PATH}?new_provider=1">新增自定义提供商</a>'

    return (
        '<section class="panel panel--span-12 models-section" aria-labelledby="models-providers-title">'
        '<div class="panel-head">'
        "<div>"
        '<h2 id="models-providers-title">服务提供商</h2>'
        "</div>"
        '<div class="panel-head-actions">'
        f'<span class="period-chip">共 {len(config.providers)} 个提供商</span>'
        f"{editor_html}"
        "</div>"
        "</div>"
        f"{list_html}"
        "</section>"
    )


def render_models_config_page(
    config: ModelsConfig,
    config_path: str = "",
    probe_result: Mapping[str, Any] | None = None,
    edit_provider_id: str = "",
    edit_model_id: str = "",
    open_provider_editor: bool = False,
    open_model_editor: bool = False,
    edit_slot: str = "",
    notice: str = "",
    notice_kind: str = "info",
    current_username: str = "admin",
) -> str:
    """Render pure server-rendered HTML `<main>` fragment for `/dashboard/admin/models`."""
    provider_map = config.provider_map()
    header_html = _render_page_header(
        config,
        config_path=config_path,
        current_username=current_username,
    )
    dialog_open = bool(
        str(edit_provider_id or "").strip()
        or str(edit_model_id or "").strip()
        or open_provider_editor
        or open_model_editor
        or edit_slot in CANONICAL_SLOTS
    )
    notice_html = "" if (notice and dialog_open) else _render_notice(notice, notice_kind)
    probe_html = _render_probe_result_card(probe_result)
    providers_html = _render_providers_section(
        config,
        edit_provider_id=edit_provider_id,
        open_provider_editor=open_provider_editor,
        notice=notice if (edit_provider_id or open_provider_editor) else "",
        notice_kind=notice_kind,
    )
    models_html = _render_models_section(
        config,
        provider_map,
        edit_model_id=edit_model_id,
        open_model_editor=open_model_editor,
        notice=notice if (edit_model_id or open_model_editor) else "",
        notice_kind=notice_kind,
    )
    slots_html = _render_slots_section(
        config,
        provider_map,
        edit_slot=edit_slot,
        notice=notice,
        notice_kind=notice_kind,
    )

    return (
        '<div class="models-page">'
        f"{header_html}"
        f"{notice_html}"
        f"{probe_html}"
        '<div class="dashboard-grid">'
        f"{providers_html}"
        f"{models_html}"
        f"{slots_html}"
        "</div>"
        "</div>"
    )
