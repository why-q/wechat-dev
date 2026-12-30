from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import quote
from .dashboard_controls import (
    action_dialog,
    compact_item,
)
from support_backend.model_config import (
    CANONICAL_SLOTS,
    ModelsConfig,
    ProviderConfig,
    mask_api_key,
)
from .dashboard_controls import render_notice_html
from .dashboard_models_common import (
    MODELS_BASE_PATH,
    _EDIT_ICON,
    _PROTOCOL_OPTIONS,
)
from .dashboard_models_controls import (
    _esc,
    _format_number,
    _protocol_badge,
    _render_notice,
    _render_page_header,
    _render_probe_result_card,
    _render_slots_section,
)
from .dashboard_models_models import (
    _entry_actions,
    _render_models_section,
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
