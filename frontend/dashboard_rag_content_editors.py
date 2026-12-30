from __future__ import annotations

from .dashboard_controls import action_dialog
from support_backend.templates import (
    TemplateDocument,
    TemplateMarkdownValidation,
    template_body_byte_limit,
)
from support_backend.dashboard_rag_constants import (
    VALID_RAG_TABS,
)
from support_backend.dashboard_rag_corpus import (
    default_corpus_starter_markdown,
)
from .dashboard_rag_editor_support import (
    _render_asset_save_error,
    _render_markdown_edit_conflict,
)
from support_backend.dashboard_rag_inventory import (
    _esc,
)
from support_backend.dashboard_rag_staged_validation import (
    StagedMarkdownValidation,
)
from .dashboard_rag_view_helpers import (
    _render_chunk_cards,
    _render_rag_editor_page,
)

def render_corpus_markdown_editor_page(
    *,
    filename: str = "",
    prefix: str = "0",
    markdown_content: str,
    return_tab: str = "tier2",
    validation: StagedMarkdownValidation | None = None,
    attempted_save: bool = False,
    create_mode: bool = False,
    default_source_url: str = "",
    revision: str = "",
    edit_conflict: bool = False,
) -> str:
    """Render admin editor for creating or editing a `0.` (Tier 2) or `9.` (Background) corpus doc."""
    is_create = bool(create_mode or not filename)
    norm_prefix = "9" if str(prefix or "").strip().startswith("9") or filename.startswith("9.") else "0"
    if is_create and not markdown_content.strip():
        markdown_content = default_corpus_starter_markdown(
            norm_prefix,
            default_source_url=default_source_url or "https://www.lib.stu.edu.cn/",
        )
    default_tab = "background" if norm_prefix == "9" else "tier2"
    safe_tab = return_tab if return_tab in VALID_RAG_TABS else default_tab
    back_href = f"/dashboard/admin/rag?tab={_esc(safe_tab)}"
    is_tier2 = norm_prefix == "0"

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
                f"正文：{validation.char_count:,} 字",
                f"大小：{validation.byte_size:,} 字节",
            ]
            if is_tier2:
                meta_bits.insert(1, f"模拟切块：{len(validation.preview_chunks)} 块")
            validation_html = (
                '<div class="rag-val-box rag-val-box--ok" role="status">'
                '<p class="rag-val-title">格式校验通过，确认无误后可点击保存</p>'
                f'<p class="panel-note">{_esc(" · ".join(meta_bits))}</p>'
                f"{warnings_html}"
                "</div>"
            )
        else:
            err_items = "".join(f"<li>{_esc(err)}</li>" for err in validation.errors)
            heading = "格式校验未通过，未保存更改" if attempted_save else "格式校验未通过"
            validation_html = (
                '<div class="rag-val-box rag-val-box--error" role="alert">'
                f'<p class="rag-val-title">{_esc(heading)}</p>'
                f'<ul class="rag-val-list">{err_items}</ul>'
                f"{warnings_html}"
                "</div>"
            )

    submit_action = "create" if is_create else "save"
    pending_attrs = (
        ' data-pending-immediate="1" data-pending-title="正在保存文档并重建向量索引" '
        'data-pending-desc="正在写入 0.* 语料并触发后台向量索引重建与热重载，请稍候…"'
        if is_tier2
        else ""
    )
    save_label = (
        ("确认新建并重建索引" if is_tier2 else "确认新建背景资料")
        if is_create
        else ("确认保存并重建索引" if is_tier2 else "确认保存背景资料")
    )
    if validation is not None and validation.ok:
        action_buttons = (
            f'<button class="button button--primary" type="submit" name="action" value="{submit_action}"{pending_attrs}>{save_label}</button>'
            '<button class="button button--secondary" type="submit" name="action" value="validate">重新校验格式</button>'
            f'<a class="button button--ghost" href="{back_href}">取消返回</a>'
        )
    else:
        action_buttons = (
            '<button class="button button--primary" type="submit" name="action" value="validate">校验格式</button>'
            f'<button class="button button--secondary" type="submit" name="action" value="{submit_action}"{pending_attrs}>{save_label}</button>'
            f'<a class="button button--ghost" href="{back_href}">取消返回</a>'
        )

    if edit_conflict:
        validation_html, action_buttons = _render_markdown_edit_conflict(filename, safe_tab, "corpus")

    create_fields_html = ""
    if is_create:
        sel0 = " selected" if norm_prefix == "0" else ""
        sel9 = " selected" if norm_prefix == "9" else ""
        create_fields_html = (
            '<div class="rag-editor-meta-row">'
            '<label class="rag-editor-field">文档类型前缀'
            '<select name="prefix" aria-label="语料前缀">'
            f'<option value="0"{sel0}>0. 向量检索语料（保存后自动重建索引）</option>'
            f'<option value="9"{sel9}>9. 背景参考资料（不入向量库）</option>'
            "</select>"
            "</label>"
            '<label class="rag-editor-field">自定义文件名（选填，留空则由前缀 + 标题自动生成）'
            f'<input type="text" name="filename" value="{_esc(filename)}" placeholder="例如：0. 馆际互借指南.md">'
            "</label>"
            "</div>"
        )
    else:
        create_fields_html = (
            f'<input type="hidden" name="prefix" value="{_esc(norm_prefix)}">'
            f'<input type="hidden" name="filename" value="{_esc(filename)}">'
            f'<input type="hidden" name="revision" value="{_esc(revision)}">'
        )

    preview_section = ""
    if is_tier2 and validation is not None and validation.preview_chunks:
        preview_section = (
            '<section class="panel panel--span-12" aria-labelledby="rag-corpus-preview-title">'
            '<div class="panel-head">'
            "<div>"
            f'<h2 id="rag-corpus-preview-title">模拟切块预览（{len(validation.preview_chunks)} 张）</h2>'
            '<p class="panel-note">基于当前编辑内容实时模拟分块，保存后将触发后台向量索引重建。</p>'
            "</div>"
            "</div>"
            f"{_render_chunk_cards(validation.preview_chunks)}"
            "</section>"
        )

    heading = (
        ("新建 0. 向量检索文档" if is_tier2 else "新建 9. 背景参考资料")
        if is_create
        else f"编辑语料文档：{filename}"
    )
    textarea_id = f"rag-corpus-md-editor-{norm_prefix}" if is_create else "rag-corpus-md-editor"
    editor_panel = (
        '<div class="panel panel--span-12">'
        '<div class="rag-editor-head">'
        f'<a class="rag-editor-back" href="{back_href}">← 返回知识与规则库</a>'
        + (f'<code class="rag-file-code" title="{_esc(filename)}">{_esc(filename)}</code>' if filename else "")
        + "</div>"
        '<div class="panel-head">'
        "<div>"
        '<p class="panel-note">首行须为 YAML Frontmatter（<code>--- ... ---</code>）且含非空 <code>title</code>；正文非空、禁止危险 HTML 标签；保存 <code>0.*</code> 文档后自动重建并热重载线上向量索引。</p>'
        "</div>"
        "</div>"
        f"{validation_html}"
        '<form method="post" action="/dashboard/admin/rag/corpus/edit">'
        f'<input type="hidden" name="mode" value="{"create" if is_create else "edit"}">'
        f'<input type="hidden" name="tab" value="{_esc(safe_tab)}">'
        f"{create_fields_html}"
        f'<textarea id="{textarea_id}" class="rag-editor-textarea" name="markdown_content" rows="24" spellcheck="false" required aria-label="语料 Markdown 内容">{_esc(markdown_content)}</textarea>'
        f'<div class="rag-editor-actions">{action_buttons}</div>'
        "</form>"
        "</div>"
    )
    return _render_rag_editor_page(editor_panel + preview_section, title=heading, back_href=back_href)
def render_template_markdown_editor_page(
    *,
    template: TemplateDocument | None = None,
    markdown_content: str,
    return_tab: str = "templates",
    validation: TemplateMarkdownValidation | None = None,
    attempted_save: bool = False,
    create_mode: bool = False,
    asset_id: str = "",
    revision: str = "",
    edit_conflict: bool = False,
    save_error: bool = False,
) -> str:
    """Render admin editor for a system or custom fixed-reply template (`templates/*.md`)."""
    is_create = create_mode or (template is None and not asset_id)
    safe_tab = return_tab if return_tab in VALID_RAG_TABS else "templates"
    back_href = f"/dashboard/admin/rag?tab={_esc(safe_tab)}"
    tpl_id = "" if is_create else (template.template_id if template is not None else asset_id)
    is_system = not is_create and template is not None and not template.is_custom
    body_limit = template_body_byte_limit(tpl_id)

    validation_html = ""
    if validation is not None:
        warnings_html = ""
        if validation.warnings:
            warn_items = "".join(f"<li>{_esc(w)}</li>" for w in validation.warnings)
            warnings_html = (
                '<div class="rag-val-warn-block">'
                "<strong>提示（不阻塞保存）：</strong>"
                f'<ul class="rag-val-list">{warn_items}</ul>'
                "</div>"
            )
        if validation.ok:
            meta_bits = [
                f"ID：{validation.template_id}",
                f"标题：{validation.title}",
                f"槽位：{validation.slot}",
                f"正文大小：{validation.body_utf8_bytes:,} / {body_limit} UTF-8 B",
            ]
            validation_html = (
                '<div class="rag-val-box rag-val-box--ok" role="status">'
                '<p class="rag-val-title">固定模板校验通过，确认无误后可点击保存</p>'
                f'<p class="panel-note">{_esc(" · ".join(meta_bits))}</p>'
                f"{warnings_html}"
                "</div>"
            )
        else:
            err_items = "".join(f"<li>{_esc(err)}</li>" for err in validation.errors)
            heading = "固定模板校验未通过，未保存更改" if attempted_save else "固定模板校验未通过"
            validation_html = (
                '<div class="rag-val-box rag-val-box--error" role="alert">'
                f'<p class="rag-val-title">{_esc(heading)}</p>'
                f'<ul class="rag-val-list">{err_items}</ul>'
                f"{warnings_html}"
                "</div>"
            )

    submit_action = "create" if is_create else "save"
    save_label = "确认新建并热重载" if is_create else "确认保存并热重载"
    if validation is not None and validation.ok:
        action_buttons = (
            f'<button class="button button--primary" type="submit" name="action" value="{submit_action}">{save_label}</button>'
            '<button class="button button--secondary" type="submit" name="action" value="validate">重新校验</button>'
            f'<a class="button button--ghost" href="{back_href}">取消返回</a>'
        )
    else:
        action_buttons = (
            '<button class="button button--primary" type="submit" name="action" value="validate">校验模板</button>'
            f'<button class="button button--secondary" type="submit" name="action" value="{submit_action}">校验并保存</button>'
            f'<a class="button button--ghost" href="{back_href}">取消返回</a>'
        )

    if edit_conflict:
        validation_html, action_buttons = _render_markdown_edit_conflict(
            tpl_id, safe_tab, "templates", id_field="template_id"
        )
    elif save_error:
        validation_html = _render_asset_save_error()

    reset_block = ""
    if not edit_conflict and is_system and template is not None and template.is_modified_from_default:
        reset_block = action_dialog(
            "rag-editor-template-reset", "恢复系统默认文案",
            '<form method="post" action="/dashboard/admin/rag/templates/edit">'
            f'<input type="hidden" name="template_id" value="{_esc(tpl_id)}">'
            f'<input type="hidden" name="tab" value="{_esc(safe_tab)}">'
            '<button class="button" type="submit" name="action" value="reset">确认恢复默认</button>'
            "</form>",
        )

    role_badge = (
        '<span class="rag-tier-tag rag-tier-tag--template">系统必选槽位（受保护，不可删除）</span>'
        if is_system
        else '<span class="rag-tier-tag rag-tier-tag--preset">自定义固定模板（不会自动发送）</span>'
    )
    title = template.title if template is not None else tpl_id
    heading = "新建自定义固定模板" if is_create else f"编辑固定模板：{title}"
    editor_panel = (
        '<div class="panel panel--span-12">'
        '<div class="rag-editor-head">'
        f'<a class="rag-editor-back" href="{back_href}">← 返回固定回复模板</a>'
        f"{role_badge}"
        + (f'<code class="rag-file-code" title="{_esc(tpl_id)}">{_esc(tpl_id)}</code>' if tpl_id else "")
        + f"{reset_block}"
        + "</div>"
        '<div class="panel-head">'
        "<div>"
        f'<p class="panel-note">首行须为 YAML Frontmatter（包含 <code>id</code>、<code>title</code>、<code>slot</code>、<code>enabled</code>）；正文须非空、禁止危险 HTML 标签且不超过 {body_limit} UTF-8 字节。</p>'
        "</div>"
        "</div>"
        f"{validation_html}"
        '<form method="post" action="/dashboard/admin/rag/templates/edit">'
        f'<input type="hidden" name="mode" value="{"create" if is_create else "edit"}">'
        f'<input type="hidden" name="template_id" value="{_esc(tpl_id)}">'
        f'<input type="hidden" name="tab" value="{_esc(safe_tab)}">'
        f'<input type="hidden" name="revision" value="{_esc(revision)}">'
        f'<textarea id="rag-template-md-editor" class="rag-editor-textarea" name="markdown_content" rows="20" spellcheck="false" required aria-label="固定模板 Markdown 内容">{_esc(markdown_content)}</textarea>'
        f'<div class="rag-editor-actions">{action_buttons}</div>'
        "</form>"
        "</div>"
    )
    return _render_rag_editor_page(editor_panel, title=heading, back_href=back_href)
