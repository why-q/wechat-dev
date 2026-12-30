"""Admin RAG document catalog, Markdown upload/staging and file updates.

Inspects all knowledge layers without invoking embedding/LLM APIs:
- Tier 2 (`0.*.md`) corpus docs + real indexed chunk cards from ``index_v2/docstore.json``
- Tier 1 (`1.*.md`) fixed-answer preset cards (static repo + runtime dynamic presets)
- Background (`9.*.md`) reference documents
- Staged/uploaded `.md` documents in ``SUPPORT_ARTICLES_DIR`` (isolated from live RAG index)
"""

from __future__ import annotations

import os

from collections.abc import Callable
from dataclasses import replace as dataclass_replace
import hashlib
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
from .shared import atomic_write_text
from .dashboard_rag_constants import (
    _FILE_PARSE_ERRORS,
    MAX_PRESET_FILE_BYTES,
    UTC_PLUS_8,
    VALID_RAG_TABS,
    VALID_UPLOAD_LAYERS,
    VALID_EXPORT_SCOPES,
    HIGH_RISK_FILTER_CATEGORIES,
    MAX_UPLOAD_FILE_BYTES,
    MAX_UPLOAD_BATCH_FILES,
    _STAGED_ARCHIVE_FULL,
    MAX_ZIP_IMPORT_FILES,
    MAX_ZIP_IMPORT_TOTAL_BYTES,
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
    _has_real_staged_body,
    _clear_empty_content_frontmatter,
    load_rag_document_inventory,
)
from .dashboard_rag_uploads import (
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
    validate_staged_markdown,
)
from .dashboard_rag_preset_validation import (
    PresetMarkdownValidation,
    read_preset_markdown_by_id,
    validate_preset_markdown,
)
from .dashboard_rag_corpus import (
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
    unpack_asset_upload_entries,
    classify_markdown_asset_layer,
    build_assets_export_zip,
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
