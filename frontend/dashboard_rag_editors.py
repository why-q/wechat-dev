"""Staged Markdown and preset editor pages."""

from __future__ import annotations

import json
from pathlib import Path

from support_backend.dashboard_rag_constants import VALID_RAG_TABS, _FILE_PARSE_ERRORS, _STAGED_ARCHIVE_FULL
from support_backend.dashboard_rag_inventory import _describe_file_parse_error, _esc, _preview_chunks_for_markdown
from support_backend.dashboard_rag_preset_validation import PresetMarkdownValidation
from support_backend.dashboard_rag_staged_validation import StagedMarkdownValidation
from support_backend.presets import PresetDocument, split_frontmatter

from .dashboard_controls import render_notice_html
from .dashboard_rag_editor_support import _render_asset_save_error, _render_markdown_edit_conflict
from .dashboard_rag_view_helpers import _render_chunk_cards, _render_rag_editor_page


def render_staged_markdown_editor_page(
    *,
    filename: str,
    markdown_content: str,
    return_tab: str = "staged",
    validation: StagedMarkdownValidation | None = None,
    attempted_save: bool = False,
    revision: str = "",
    edit_conflict: bool = False,
) -> str:
    """Render admin editor for a staged `.md` document with format validation before save."""
    safe_tab = return_tab if return_tab in VALID_RAG_TABS else "staged"
    back_href = f"/dashboard/admin/rag?tab={_esc(safe_tab)}"

    validation_html = ""
    if validation is not None:
        warnings_html = ""
        if validation.warnings:
            warn_items = "".join(f"<li>{_esc(w)}</li>" for w in validation.warnings)
            warnings_html = (
                '<div class="rag-val-warn-block">'
                "<strong>格式建议（不阻塞保存）：</strong>"
                f'<ul class="rag-val-list">{warn_items}</ul>'
                "</div>"
            )
        if validation.ok:
            meta_bits = [
                f"标题：{validation.title}",
                f"模拟切块：{len(validation.preview_chunks)} 块",
                f"正文：{validation.char_count:,} 字",
                f"大小：{validation.byte_size:,} 字节",
            ]
            if validation.published:
                meta_bits.append(f"发布日期：{validation.published}")
            if validation.source:
                meta_bits.append("已配置原文链接")
            modal_details = [f"建议：{w}" for w in validation.warnings]
            details_attr = (
                f' data-feedback-details="{_esc(json.dumps(modal_details, ensure_ascii=False))}"'
                if modal_details
                else ""
            )
            validation_html = (
                '<div class="rag-val-box rag-val-box--ok" role="status" '
                'data-feedback-modal="1" data-feedback-keep="1" data-feedback-kind="success" '
                'data-feedback-title="格式校验通过" '
                f'data-feedback-message="{_esc("格式校验通过，确认无误后可点击「确认保存」（" + " · ".join(meta_bits) + "）")}"'
                f"{details_attr}>"
                '<p class="rag-val-title">格式校验通过，确认无误后可点击“确认保存”</p>'
                f'<p class="panel-note">{_esc(" · ".join(meta_bits))}</p>'
                f"{warnings_html}"
                "</div>"
            )
        else:
            err_items = "".join(f"<li>{_esc(err)}</li>" for err in validation.errors)
            heading = "格式校验未通过，未保存更改" if attempted_save else "格式校验未通过"
            if _STAGED_ARCHIVE_FULL in validation.errors:
                heading = "暂存目录已满，未保存更改"
            modal_details = list(validation.errors) + [f"建议：{w}" for w in validation.warnings]
            details_attr = (
                f' data-feedback-details="{_esc(json.dumps(modal_details, ensure_ascii=False))}"'
                if modal_details
                else ""
            )
            validation_html = (
                '<div class="rag-val-box rag-val-box--error" role="alert" '
                'data-feedback-modal="1" data-feedback-keep="1" data-feedback-kind="error" '
                f'data-feedback-title="{_esc(heading)}" '
                'data-feedback-message="请根据以下校验错误修改 Markdown 内容后重试。"'
                f"{details_attr}>"
                f'<p class="rag-val-title">{_esc(heading)}</p>'
                f'<ul class="rag-val-list">{err_items}</ul>'
                f"{warnings_html}"
                "</div>"
            )

    if validation is not None and validation.ok:
        action_buttons = (
            '<button class="button button--primary" type="submit" name="action" value="save">确认保存</button>'
            '<button class="button button--secondary" type="submit" name="action" value="validate">重新校验格式</button>'
            f'<a class="button button--ghost" href="{back_href}">取消返回</a>'
        )
    else:
        action_buttons = (
            '<button class="button button--primary" type="submit" name="action" value="validate">校验格式</button>'
            '<button class="button button--secondary" type="submit" name="action" value="save">校验并保存</button>'
            f'<a class="button button--ghost" href="{back_href}">取消返回</a>'
        )

    preview_chunks = validation.preview_chunks if validation is not None else ()
    if edit_conflict:
        validation_html, action_buttons = _render_markdown_edit_conflict(filename, safe_tab, "staged")
    elif validation is None and not attempted_save:
        try:
            meta, body = split_frontmatter(markdown_content)
            preview_chunks = _preview_chunks_for_markdown(
                body,
                doc_title=str(meta.get("title") or Path(filename).stem),
                file_name=filename,
                source_url=str(meta.get("source") or ""),
            )
        except _FILE_PARSE_ERRORS as exc:
            validation_html = render_notice_html(_describe_file_parse_error(exc), "error")

    preview_section = ""
    if preview_chunks:
        preview_section = (
            '<section class="panel panel--span-12" aria-labelledby="rag-editor-preview-title">'
            '<div class="panel-head">'
            "<div>"
            f'<h2 id="rag-editor-preview-title">模拟切块预览（{len(preview_chunks)} 张）</h2>'
            '<p class="panel-note">基于当前编辑器内容实时模拟切分，保存前可确认章节与分块效果。</p>'
            "</div>"
            "</div>"
            f"{_render_chunk_cards(preview_chunks)}"
            "</section>"
        )

    editor_panel = (
        '<div class="panel panel--span-12">'
        '<div class="rag-editor-head">'
        f'<a class="rag-editor-back" href="{back_href}">← 返回 RAG 文档库</a>'
        f'<code class="rag-file-code" title="{_esc(filename)}">{_esc(filename)}</code>'
        "</div>"
        '<div class="panel-head">'
        "<div>"
        '<p class="panel-note">保存前强制校验：首行须为 YAML Frontmatter（<code>--- ... ---</code>）且含非空 <code>title</code>；<code>source</code> 若填写须为合法 http/https 链接；正文非空、代码块围栏闭合且总大小 ≤ 512 KiB。</p>'
        "</div>"
        "</div>"
        f"{validation_html}"
        '<form method="post" action="/dashboard/admin/rag/staged/edit">'
        f'<input type="hidden" name="filename" value="{_esc(filename)}">'
        f'<input type="hidden" name="tab" value="{_esc(safe_tab)}">'
        f'<input type="hidden" name="revision" value="{_esc(revision)}">'
        f'<textarea id="rag-md-editor" class="rag-editor-textarea" name="markdown_content" rows="24" spellcheck="false" required aria-label="Markdown 正文内容">{_esc(markdown_content)}</textarea>'
        f'<div class="rag-editor-actions">{action_buttons}</div>'
        "</form>"
        "</div>"
    )
    return _render_rag_editor_page(editor_panel + preview_section, title="编辑暂存 Markdown", back_href=back_href)
def render_preset_markdown_editor_page(
    *,
    preset: PresetDocument | None = None,
    markdown_content: str,
    return_tab: str = "presets",
    validation: PresetMarkdownValidation | None = None,
    attempted_save: bool = False,
    create_mode: bool = False,
    asset_id: str = "",
    revision: str = "",
    edit_conflict: bool = False,
    save_error: bool = False,
) -> str:
    """Render admin editor for creating or editing a `1.` fixed-answer preset card."""
    is_create = create_mode or (preset is None and not asset_id)
    safe_tab = return_tab if return_tab in VALID_RAG_TABS else "presets"
    back_href = f"/dashboard/admin/rag?tab={_esc(safe_tab)}"
    if is_create:
        file_name = "新建 1.*.md"
        source_label = "确定性校验通过后直接写入动态预设并热重载"
        heading_title = "新建标准答案卡片（1.*）"
        preset_id_val = ""
    elif preset is not None:
        file_name = preset.source_path.name if preset.source_path is not None else f"1. {preset.title}.md"
        source_label = "动态热更" if preset.is_dynamic else "内置静态（保存后将以动态覆盖热重载）"
        heading_title = f"编辑固定答案卡片：{preset.title}"
        preset_id_val = preset.preset_id
    else:
        file_name = preset_id_val = asset_id
        source_label = ""
        heading_title = "编辑固定答案卡片"

    validation_html = ""
    if validation is not None:
        warnings_html = ""
        if validation.warnings:
            warn_items = "".join(f"<li>{_esc(w)}</li>" for w in validation.warnings)
            warnings_html = (
                '<div class="rag-val-warn-block">'
                "<strong>格式建议（不阻塞保存）：</strong>"
                f'<ul class="rag-val-list">{warn_items}</ul>'
                "</div>"
            )
        if validation.ok:
            meta_bits = [
                f"ID：{validation.preset_id}",
                f"标题：{validation.title}",
                f"触发别名：{len(validation.aliases)} 个",
                f"正文：{validation.char_count:,} 字（{validation.body_bytes:,} B）",
                f"文件大小：{validation.byte_size:,} 字节",
            ]
            alias_preview = ""
            if validation.aliases:
                chips = "".join(
                    f'<span class="rag-alias-chip">{_esc(alias)}</span>' for alias in validation.aliases
                )
                alias_preview = f'<div class="rag-alias-row" aria-label="校验通过的触发别名">{chips}</div>'
            modal_details = [f"建议：{w}" for w in validation.warnings]
            details_attr = (
                f' data-feedback-details="{_esc(json.dumps(modal_details, ensure_ascii=False))}"'
                if modal_details
                else ""
            )
            validation_html = (
                '<div class="rag-val-box rag-val-box--ok" role="status" '
                'data-feedback-modal="1" data-feedback-keep="1" data-feedback-kind="success" '
                'data-feedback-title="Markdown 校验通过" '
                f'data-feedback-message="{_esc("Markdown 与 Frontmatter 校验通过，确认无误后可点击「确认保存」（" + " · ".join(meta_bits) + "）")}"'
                f"{details_attr}>"
                '<p class="rag-val-title">Markdown 与 Frontmatter 校验通过，确认无误后可点击“确认保存”</p>'
                f'<p class="panel-note">{_esc(" · ".join(meta_bits))}</p>'
                f"{alias_preview}"
                f"{warnings_html}"
                "</div>"
            )
        else:
            err_items = "".join(f"<li>{_esc(err)}</li>" for err in validation.errors)
            heading = "Markdown 格式校验未通过，未保存更改" if attempted_save else "Markdown 格式校验未通过"
            modal_details = list(validation.errors) + [f"建议：{w}" for w in validation.warnings]
            details_attr = (
                f' data-feedback-details="{_esc(json.dumps(modal_details, ensure_ascii=False))}"'
                if modal_details
                else ""
            )
            validation_html = (
                '<div class="rag-val-box rag-val-box--error" role="alert" '
                'data-feedback-modal="1" data-feedback-keep="1" data-feedback-kind="error" '
                f'data-feedback-title="{_esc(heading)}" '
                'data-feedback-message="请根据以下校验错误修改固定答案卡片内容后重试。"'
                f"{details_attr}>"
                f'<p class="rag-val-title">{_esc(heading)}</p>'
                f'<ul class="rag-val-list">{err_items}</ul>'
                f"{warnings_html}"
                "</div>"
            )

    submit_action = "create" if is_create else "save"
    submit_primary_label = "确认新建并热重载" if is_create else "确认保存并热重载"
    submit_secondary_label = "校验并新建" if is_create else "校验并保存"
    if validation is not None and validation.ok:
        action_buttons = (
            f'<button class="button button--primary" type="submit" name="action" value="{submit_action}">{submit_primary_label}</button>'
            '<button class="button button--secondary" type="submit" name="action" value="validate">重新校验格式</button>'
            f'<a class="button button--ghost" href="{back_href}">取消返回</a>'
        )
    else:
        action_buttons = (
            '<button class="button button--primary" type="submit" name="action" value="validate">校验格式</button>'
            f'<button class="button button--secondary" type="submit" name="action" value="{submit_action}">{submit_secondary_label}</button>'
            f'<a class="button button--ghost" href="{back_href}">取消返回</a>'
        )

    if edit_conflict:
        validation_html, action_buttons = _render_markdown_edit_conflict(
            preset_id_val, safe_tab, "presets", id_field="preset_id"
        )
    elif save_error:
        validation_html = _render_asset_save_error()

    id_badge = (
        f'<code class="rag-file-code" title="{_esc(preset_id_val)}">{_esc(preset_id_val)}</code>'
        if preset_id_val
        else ""
    )
    editor_panel = (
        '<div class="panel panel--span-12">'
        '<div class="rag-editor-head">'
        f'<a class="rag-editor-back" href="{back_href}">← 返回固定答案卡片</a>'
        f"{id_badge}"
        f'<code class="rag-file-code" title="{_esc(file_name)}">{_esc(file_name)}</code>'
        f'<span class="rag-tab-count">{_esc(source_label)}</span>'
        "</div>"
        '<div class="panel-head">'
        "<div>"
        '<p class="panel-note">保存前强制校验：首行须为 YAML Frontmatter（<code>--- ... ---</code>），包含合法 <code>id</code>、单行 <code>title</code>、无冲突且非单字的 <code>aliases</code> 列表与清晰 <code>applicability</code>；保存时同步执行隐私脱敏（含一次性个案措辞）与 1800 UTF-8 字节上限检查。</p>'
        "</div>"
        "</div>"
        f"{validation_html}"
        '<form method="post" action="/dashboard/admin/rag/presets/edit">'
        f'<input type="hidden" name="mode" value="{"create" if is_create else "edit"}">'
        f'<input type="hidden" name="preset_id" value="{_esc(preset_id_val)}">'
        f'<input type="hidden" name="tab" value="{_esc(safe_tab)}">'
        f'<input type="hidden" name="revision" value="{_esc(revision)}">'
        f'<textarea id="rag-preset-md-editor" class="rag-editor-textarea" name="markdown_content" rows="24" spellcheck="false" required aria-label="固定答案卡片 Markdown 内容">{_esc(markdown_content)}</textarea>'
        f'<div class="rag-editor-actions">{action_buttons}</div>'
        "</form>"
        "</div>"
    )
    return _render_rag_editor_page(editor_panel, title=heading_title, back_href=back_href)
