from __future__ import annotations

from collections.abc import Mapping
import json
import math
from typing import Any
from urllib.parse import quote
from .dashboard_controls import action_dialog
from support_backend.model_config import (
    CANONICAL_SLOTS,
    ModelConfig,
    ModelsConfig,
    ProviderConfig,
    SLOT_ALLOWED_CAPABILITIES,
    SLOT_LABELS,
    SLOT_RAG_EMBEDDING,
    SLOT_TIER1_DECISION,
    SlotConfig,
)
from support_backend.shared import escape_html
from .dashboard_controls import render_notice_html
from .dashboard_models_common import (
    MODELS_BASE_PATH,
    _EDIT_ICON,
    _PROTOCOL_LABELS,
)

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
