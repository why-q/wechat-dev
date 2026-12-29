from __future__ import annotations

import os

"""Admin RAG document catalog, Markdown upload/staging, and Reading Room SSR renderer.

Inspects all knowledge layers without invoking embedding/LLM APIs:
- Tier 2 (`0.*.md`) corpus docs + real indexed chunk cards from ``index_v2/docstore.json``
- Tier 1 (`1.*.md`) fixed-answer preset cards (static repo + runtime dynamic presets)
- Background (`9.*.md`) reference documents
- Staged/uploaded `.md` documents in ``SUPPORT_ARTICLES_DIR`` (isolated from live RAG index)
"""

from collections.abc import Callable
from dataclasses import replace as dataclass_replace
import hashlib
import json
from pathlib import Path
from .articles import (
    ArticleArchiveStore,
    MANIFEST_STATE_STAGED,
    _StagedArchiveBudget,
    _TOMBSTONE_STATES,
    _backup_archive_file,
    _remove_archive_file,
    _restore_archive_file,
)
from .assets_migration import resolve_active_presets_dirs
from .policies import PolicyCatalog
from .presets import (
    PresetCatalog,
    PresetDocument,
    restore_dynamic_preset_files,
    snapshot_dynamic_preset_files,
    split_frontmatter,
    write_dynamic_preset,
)
from .shared import (
    atomic_write_text,
    render_notice_html,
)
from .dashboard_rag_constants import (
    _LOGGER,
    _yaml,
    _YAML_ERRORS,
    _FILE_PARSE_ERRORS,
    _FENCE_LINE_RE,
    _HEADING_NO_SPACE_RE,
    _HEADING_TOO_DEEP_RE,
    _THEMATIC_BREAK_ASTERISK_RE,
    _INLINE_MD_IMAGE_RE,
    _MD_LINK_RE,
    _UNSAFE_AUTOLINK_RE,
    _DANGEROUS_HTML_RE,
    _PRESET_ID_RE,
    _TABLE_SEP_CELL_RE,
    _FM_EMPTY_CONTENT_TRUE_RE,
    MAX_PRESET_FILE_BYTES,
    _MAX_PRESET_WECHAT_BYTES,
    UTC_PLUS_8,
    VALID_RAG_TABS,
    VALID_UPLOAD_LAYERS,
    VALID_EXPORT_SCOPES,
    _PROMPT_CLASSIFY_KEYS,
    _POLICY_CLASSIFY_KEYS,
    HIGH_RISK_FILTER_CATEGORIES,
    MAX_UPLOAD_FILE_BYTES,
    MAX_UPLOAD_BATCH_FILES,
    _STAGED_ARCHIVE_FULL,
    MAX_ZIP_IMPORT_FILES,
    MAX_ZIP_IMPORT_TOTAL_BYTES,
    _MAX_ZIP_IMPORT_DIRECTORY_BYTES,
    _MAX_ZIP_IMPORT_ENTRIES,
    _ZIP_DIRECTORY_HEADER,
    _FILTER_CATEGORY_META,
    _ORIGIN_LABELS,
)
from .dashboard_rag_scripts import (
    RAG_DRAWER_SCRIPT,
)
from .dashboard_rag_styles import (
    RAG_DOCS_EXTRA_CSS,
)
from .dashboard_rag_types import (
    RagChunkCard,
    RagTier2Doc,
    RagPresetCard,
    RagBackgroundDoc,
    RagStagedDoc,
    RagDocumentInventory,
)
from .dashboard_rag_inventory import (
    _esc,
    _filter_supported_kwargs,
    _safe_http_url,
    _format_mtime_utc8,
    _read_live_index_chunks,
    _preview_chunks_for_markdown,
    _describe_file_parse_error,
    _safe_mtime,
    _has_real_staged_body,
    _clear_empty_content_frontmatter,
    _preset_doc_to_card,
    _load_presets_safely,
    load_rag_document_inventory,
)
from .dashboard_rag_uploads import (
    _safe_raw_upload_filename,
    save_uploaded_markdown_files,
    delete_staged_markdown_files,
    mark_staged_files_promoted,
    delete_staged_markdown_file,
)
from .dashboard_rag_staged_validation import (
    StagedMarkdownValidation,
    _resolve_staged_file,
    MarkdownEditConflictError,
    markdown_edit_revision,
    _read_editor_markdown,
    read_staged_markdown_file,
    _stringify_meta_scalar,
    validate_staged_markdown,
)
from .dashboard_rag_preset_validation import (
    PresetMarkdownValidation,
    _strip_inline_code_and_check_backticks,
    _split_markdown_table_cells,
    _is_table_separator_row,
    read_preset_markdown_by_id,
    validate_preset_markdown,
)
from .dashboard_rag_corpus import (
    _is_safe_corpus_filename,
    read_corpus_markdown_file,
    validate_corpus_markdown,
    default_corpus_starter_markdown,
    validate_preset_for_create_or_import,
    default_preset_starter_markdown,
    default_template_starter_markdown,
    default_filter_rule_starter_markdown,
    default_prompt_starter_markdown,
    default_policy_starter_markdown,
    ensure_filters_dir_initialized,
)
from .dashboard_rag_filter_eval import (
    FilterEvalUnavailable,
    run_filter_eval_regression,
)
from .dashboard_rag_archive import (
    _ZipDirectoryTooLarge,
    _preflight_zip_directory,
    _read_bounded_zip_entry,
    unpack_asset_upload_entries,
    classify_markdown_asset_layer,
    build_assets_export_zip,
)
from .dashboard_rag_view_helpers import (
    _LINK_ICON_SVG,
    _render_source_link_icon,
    _render_notice,
    _rag_icon,
    _ICONS,
    _menu_trigger,
    _render_rag_row,
    _render_create_action,
    _render_rag_editor_page,
    _render_previews,
    _render_chunk_cards,
    _matches_query,
    _render_filter_test_result_inner,
    _render_filter_tester_panel,
    _summarize_policy_doc,
)
from .dashboard_rag_admin_page import (
    render_admin_rag_page,
)
from .dashboard_rag_content_editors import (
    render_corpus_markdown_editor_page,
    render_template_markdown_editor_page,
)
from .dashboard_rag_policy_editors import (
    render_filter_rule_editor_page,
    _render_asset_validation_box,
    render_prompt_markdown_editor_page,
    render_policy_markdown_editor_page,
)
from .dashboard_rag_editor_support import (
    _render_markdown_edit_conflict,
    _render_asset_save_error,
)

def save_edited_staged_markdown_file(
    staged_dir: Path,
    filename: str,
    raw_markdown: str,
    *,
    expected_revision: str | None = None,
) -> tuple[bool, StagedMarkdownValidation | None]:
    """Validate format strictly first, then atomically save and mark edited under archive lock."""
    target = _resolve_staged_file(staged_dir, filename)
    if target is None:
        return False, None

    validation = validate_staged_markdown(raw_markdown, filename=target.name)
    if not validation.ok:
        return False, validation

    final_markdown, fm_updated = _clear_empty_content_frontmatter(
        validation.normalized_markdown,
        title=validation.title,
    )
    if fm_updated:
        validation = dataclass_replace(
            validation,
            normalized_markdown=final_markdown,
            byte_size=len(final_markdown.encode("utf-8")),
        )

    fm_after, body_after = split_frontmatter(final_markdown)
    has_real_body = _has_real_staged_body(body_after, validation.title)
    is_empty = not has_real_body and bool(fm_after.get("empty_content", not bool(body_after.strip())))
    root = Path(staged_dir).resolve()
    store = ArticleArchiveStore(root)
    with store.locked():
        manifest = store.load_manifest()
        locked_target = _resolve_staged_file(staged_dir, target.name)
        if locked_target is None:
            return False, None
        for entry in manifest.values():
            if not isinstance(entry, dict) or entry.get("filename") != locked_target.name:
                continue
            entry_state = str(entry.get("state") or MANIFEST_STATE_STAGED).strip().lower()
            if entry_state in _TOMBSTONE_STATES:
                return False, None
        if expected_revision is not None:
            try:
                current = _read_editor_markdown(locked_target)
            except (OSError, UnicodeDecodeError) as exc:
                raise MarkdownEditConflictError from exc
            if markdown_edit_revision(current) != expected_revision:
                raise MarkdownEditConflictError
        if not _StagedArchiveBudget(root).reserve(locked_target.name, validation.byte_size):
            return False, dataclass_replace(validation, ok=False, errors=(_STAGED_ARCHIVE_FULL,))
        content_sha256 = hashlib.sha256(final_markdown.encode("utf-8")).hexdigest()
        backup = _backup_archive_file(locked_target)
        try:
            atomic_write_text(locked_target, final_markdown, mode=0o600)
        except BaseException:
            _remove_archive_file(backup)
            raise
        try:
            store.mark_file_edited(
                locked_target.name,
                title=validation.title,
                source=validation.source,
                author=validation.author,
                published=validation.published,
                content_sha256=content_sha256,
                empty_content=is_empty,
                char_count=validation.char_count,
            )
        except BaseException:
            _restore_archive_file(backup, locked_target)
            raise
        _remove_archive_file(backup)
    return True, validation
def save_edited_preset_markdown(
    *,
    corpus_dir: Path,
    dynamic_presets_dir: Path,
    preset_id: str,
    raw_markdown: str,
    expected_revision: str,
    policy_catalog: PolicyCatalog | None = None,
    reload_presets: Callable[[], object] | None = None,
) -> tuple[bool, PresetMarkdownValidation]:
    """Check the editor snapshot and atomically save while the caller holds the preset lock."""
    loaded = read_preset_markdown_by_id(corpus_dir, dynamic_presets_dir, preset_id)
    if loaded is None:
        raise MarkdownEditConflictError
    preset, current, catalog = loaded
    if markdown_edit_revision(current, is_dynamic=preset.is_dynamic) != expected_revision:
        raise MarkdownEditConflictError
    validation = validate_preset_markdown(
        raw_markdown,
        expected_preset_id=preset.preset_id,
        catalog=catalog,
        policy_catalog=policy_catalog,
    )
    if not validation.ok:
        return False, validation

    snapshot = snapshot_dynamic_preset_files(dynamic_presets_dir, validation.preset_id)
    written_path: Path | None = None
    try:
        written_path = write_dynamic_preset(
            dynamic_presets_dir,
            preset_id=validation.preset_id,
            title=validation.title,
            aliases=validation.aliases,
            applicability=validation.applicability,
            body=validation.body,
        )
        eff_static, eff_dynamic = resolve_active_presets_dirs(corpus_dir, dynamic_presets_dir)
        PresetCatalog.from_corpus_dirs(eff_static, eff_dynamic)
        if reload_presets is not None:
            reload_presets()
    except ValueError:
        try:
            restore_dynamic_preset_files(
                dynamic_presets_dir,
                validation.preset_id,
                snapshot,
                written_path,
            )
        except OSError:
            pass
        return False, dataclass_replace(
            validation,
            ok=False,
            errors=validation.errors
            + ("保存后检测到预设卡片 ID 或触发别名冲突，已自动回滚，请刷新后重试。",),
        )
    except OSError:
        try:
            restore_dynamic_preset_files(
                dynamic_presets_dir,
                validation.preset_id,
                snapshot,
                written_path,
            )
        except OSError:
            pass
        return False, dataclass_replace(
            validation,
            ok=False,
            errors=validation.errors + ("写入或校验动态预设目录时发生磁盘异常，已自动回滚，请稍后重试。",),
        )
    return True, validation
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
