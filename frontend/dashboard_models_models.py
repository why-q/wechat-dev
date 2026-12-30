from __future__ import annotations

from urllib.parse import quote
from .dashboard_controls import (
    action_dialog,
    compact_item,
)
from support_backend.model_config import (
    ModelConfig,
    ModelsConfig,
    ProviderConfig,
)
from .dashboard_controls import render_notice_html
from .dashboard_models_common import (
    CUSTOM_PROVIDER_SENTINEL,
    MODELS_BASE_PATH,
    _CAPABILITY_OPTIONS,
    _DELETE_ICON,
    _EDIT_ICON,
    _PROBE_ICON,
    _PROTOCOL_OPTIONS,
    _REASONING_EFFORT_OPTIONS,
    _REASONING_STYLE_OPTIONS,
    _REASONING_STYLE_SHORT,
)
from .dashboard_models_controls import (
    _capability_badge,
    _effort_badge,
    _encode_query_value,
    _esc,
    _format_number,
    _protocol_badge,
    _protocol_label,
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
