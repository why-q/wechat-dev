"""Dynamic Markdown catalog, validator, and atomic disk persistence for fixed reply templates."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re

from .shared import FRONTMATTER_RE, atomic_write_text

from ._template_specs import (
    MAX_AI_DISCLOSURE_BODY_BYTES,
    MAX_TEMPLATE_BODY_BYTES,
    MAX_TEMPLATE_FILE_BYTES,
    REQUIRED_SYSTEM_TEMPLATE_IDS,
    SYSTEM_TEMPLATE_MAP,
    SYSTEM_TEMPLATE_SPECS,
    SystemTemplateSpec,
    TemplateDocument,
    TemplateLoadError,
    TemplateMarkdownValidation,
    _DANGEROUS_HTML_TAG_RE,
    _TEMPLATE_ID_RE,
    template_body_byte_limit,
)
from ._template_markdown import (
    _fallback_parse_scalar,
    _fallback_parse_yaml_mapping,
    _normalize_newlines,
    _parse_frontmatter_yaml,
    _parse_yaml_bool,
    render_template_markdown,
    validate_template_markdown,
)

try:
    import yaml as _yaml
except ModuleNotFoundError:  # pragma: no cover - root venv without PyYAML
    _yaml = None


def _build_system_fallback_doc(
    spec: SystemTemplateSpec,
    *,
    fallback_overrides: Mapping[str, str] | None = None,
) -> TemplateDocument:
    effective_body = spec.default_body
    if fallback_overrides is not None:
        raw_override = fallback_overrides.get(spec.template_id)
        if isinstance(raw_override, str):
            clean_override = _normalize_newlines(raw_override).strip()
            if clean_override and (
                spec.template_id != "ai_disclosure"
                or len(clean_override.encode("utf-8")) <= template_body_byte_limit(spec.template_id)
            ):
                effective_body = clean_override
    raw_markdown = render_template_markdown(
        template_id=spec.template_id,
        title=spec.title,
        body=effective_body,
        slot=spec.slot,
        required=True,
        enabled=True,
        description=spec.description,
    )
    return TemplateDocument(
        template_id=spec.template_id,
        title=spec.title,
        slot=spec.slot,
        required=True,
        enabled=True,
        body=effective_body,
        description=spec.description,
        source_path=None,
        is_custom=False,
        is_modified_from_default=(effective_body != spec.default_body),
        raw_markdown=raw_markdown,
    )


class TemplateCatalog:
    """In-memory catalog of system and custom fixed-reply Markdown templates."""

    def __init__(
        self,
        templates: Sequence[TemplateDocument],
        *,
        load_errors: Sequence[TemplateLoadError] = (),
    ) -> None:
        system_by_id: dict[str, TemplateDocument] = {}
        custom_docs: list[TemplateDocument] = []
        seen_ids: set[str] = set()

        for doc in templates:
            if doc.template_id in seen_ids:
                continue
            seen_ids.add(doc.template_id)
            if doc.template_id in REQUIRED_SYSTEM_TEMPLATE_IDS:
                system_by_id[doc.template_id] = doc
            else:
                custom_docs.append(doc)

        ordered_system = [
            system_by_id[spec.template_id]
            for spec in SYSTEM_TEMPLATE_SPECS
            if spec.template_id in system_by_id
        ]
        ordered_custom = sorted(custom_docs, key=lambda doc: (doc.title, doc.template_id))

        self._system_templates: tuple[TemplateDocument, ...] = tuple(ordered_system)
        self._custom_templates: tuple[TemplateDocument, ...] = tuple(ordered_custom)
        self._templates: tuple[TemplateDocument, ...] = self._system_templates + self._custom_templates
        self._by_id: dict[str, TemplateDocument] = {
            doc.template_id: doc for doc in self._templates
        }
        self._load_errors: tuple[TemplateLoadError, ...] = tuple(load_errors)

    @classmethod
    def from_dir(
        cls,
        templates_dir: Path | None,
        *,
        fallback_overrides: Mapping[str, str] | None = None,
    ) -> "TemplateCatalog":
        """Load templates from disk, isolating bad files and providing all system slots."""
        if templates_dir is None:
            defaults = [
                _build_system_fallback_doc(spec, fallback_overrides=fallback_overrides)
                for spec in SYSTEM_TEMPLATE_SPECS
            ]
            return cls(defaults, load_errors=())

        dir_path = Path(templates_dir)
        if not dir_path.exists():
            defaults = [
                _build_system_fallback_doc(spec, fallback_overrides=fallback_overrides)
                for spec in SYSTEM_TEMPLATE_SPECS
            ]
            return cls(defaults, load_errors=())

        if not dir_path.is_dir():
            defaults = [
                _build_system_fallback_doc(spec, fallback_overrides=fallback_overrides)
                for spec in SYSTEM_TEMPLATE_SPECS
            ]
            return cls(
                defaults,
                load_errors=(
                    TemplateLoadError(
                        filename=dir_path.name,
                        error="固定模板路径不是有效目录，已自动回退至内置默认文案",
                    ),
                ),
            )

        loaded_by_id: dict[str, TemplateDocument] = {}
        seen_ids: set[str] = set()
        load_errors: list[TemplateLoadError] = []
        errored_filenames: set[str] = set()
        errored_template_ids: set[str] = set()

        for md_path in sorted(dir_path.glob("*.md")):
            if md_path.is_dir():
                continue
            try:
                raw_text = md_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                load_errors.append(
                    TemplateLoadError(
                        filename=md_path.name,
                        error=f"读取模板文件失败：{exc}",
                    )
                )
                errored_filenames.add(md_path.name)
                continue

            validation = validate_template_markdown(
                raw_text,
                existing_ids=seen_ids,
                allow_overwrite=False,
            )
            if not validation.ok:
                load_errors.append(
                    TemplateLoadError(
                        filename=md_path.name,
                        error="；".join(validation.errors) or "模板校验失败",
                    )
                )
                errored_filenames.add(md_path.name)
                if validation.template_id:
                    errored_template_ids.add(validation.template_id)
                continue

            # Older installations may still contain retired system receipts.
            if validation.template_id == validation.slot and validation.slot in {"gray_enroll_already", "reopened_case_followup"}:
                continue

            seen_ids.add(validation.template_id)
            is_custom = validation.template_id not in REQUIRED_SYSTEM_TEMPLATE_IDS
            is_modified = (
                not is_custom
                and validation.body != SYSTEM_TEMPLATE_MAP[validation.template_id].default_body
            )
            loaded_by_id[validation.template_id] = TemplateDocument(
                template_id=validation.template_id,
                title=validation.title,
                slot=validation.slot,
                required=validation.required,
                enabled=validation.enabled,
                body=validation.body,
                description=validation.description,
                source_path=md_path,
                is_custom=is_custom,
                is_modified_from_default=is_modified,
                raw_markdown=raw_text,
            )

        final_docs: list[TemplateDocument] = []
        for spec in SYSTEM_TEMPLATE_SPECS:
            loaded = loaded_by_id.get(spec.template_id)
            if loaded is not None and loaded.enabled and loaded.body:
                final_docs.append(loaded)
                continue
            final_docs.append(
                _build_system_fallback_doc(spec, fallback_overrides=fallback_overrides)
            )
            expected_filename = f"{spec.template_id}.md"
            # Older seeded catalogs predate this slot; editing persists its fallback normally.
            if (
                expected_filename not in errored_filenames
                and spec.template_id not in {"ai_disclosure", "gray_enroll_removed"}
                and spec.template_id not in errored_template_ids
            ):
                load_errors.append(
                    TemplateLoadError(
                        filename=expected_filename,
                        error="缺少系统必需固定模板文件，已自动回退至内置默认文案",
                    )
                )

        for template_id, doc in loaded_by_id.items():
            if template_id not in REQUIRED_SYSTEM_TEMPLATE_IDS:
                final_docs.append(doc)

        return cls(final_docs, load_errors=load_errors)

    @property
    def templates(self) -> tuple[TemplateDocument, ...]:
        return self._templates

    @property
    def system_templates(self) -> tuple[TemplateDocument, ...]:
        return self._system_templates

    @property
    def custom_templates(self) -> tuple[TemplateDocument, ...]:
        return self._custom_templates

    @property
    def load_errors(self) -> tuple[TemplateLoadError, ...]:
        return self._load_errors

    def get(self, template_id: str) -> TemplateDocument | None:
        clean_id = str(template_id or "").strip().lower()
        return self._by_id.get(clean_id)

    def get_reply(self, template_id: str) -> str:
        """Return active reply text for `template_id`, falling back to built-in default for system slots."""
        clean_id = str(template_id or "").strip().lower()
        doc = self._by_id.get(clean_id)
        if doc is not None and doc.enabled and doc.body:
            return doc.body
        spec = SYSTEM_TEMPLATE_MAP.get(clean_id)
        if spec is not None:
            return spec.default_body
        return ""

    def is_overridden(self, template_id: str) -> bool:
        """Return True when a system template's active body differs from its built-in default."""
        clean_id = str(template_id or "").strip().lower()
        doc = self._by_id.get(clean_id)
        if doc is None:
            return False
        return doc.is_modified_from_default


def _extract_template_id_from_raw(raw_markdown: str) -> str | None:
    normalized = _normalize_newlines(raw_markdown.lstrip("\ufeff"))
    match = FRONTMATTER_RE.match(normalized)
    if match is None:
        return None
    raw_yaml = match.group(1) or ""
    if not raw_yaml.strip():
        return None
    try:
        meta = _parse_frontmatter_yaml(raw_yaml)
    except ValueError:
        return None
    raw_id = meta.get("id")
    if isinstance(raw_id, str) and raw_id.strip():
        return raw_id.strip()
    return None


def _extract_template_id_from_file(md_path: Path) -> str | None:
    try:
        raw = md_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    return _extract_template_id_from_raw(raw)


def _list_existing_template_ids(templates_dir: Path) -> set[str]:
    dir_path = Path(templates_dir)
    if not dir_path.is_dir():
        return set()
    ids: set[str] = set()
    for md_path in sorted(dir_path.glob("*.md")):
        if md_path.is_dir():
            continue
        found_id = _extract_template_id_from_file(md_path)
        if found_id:
            ids.add(found_id)
    return ids


def _remove_stale_template_files(directory: Path, template_id: str, keep_path: Path) -> None:
    keep_resolved = keep_path.resolve()
    for existing in sorted(directory.glob("*.md")):
        if existing.is_dir() or existing.resolve() == keep_resolved:
            continue
        if _extract_template_id_from_file(existing) == template_id:
            existing.unlink(missing_ok=True)


def snapshot_template_files(templates_dir: Path, template_id: str) -> dict[Path, str]:
    """Capture existing template Markdown files owned by `template_id` for atomic rollback."""
    dir_path = Path(templates_dir)
    clean_id = str(template_id).strip()
    snapshot: dict[Path, str] = {}
    if not clean_id or not dir_path.is_dir():
        return snapshot
    canonical_name = f"{clean_id}.md"
    for existing in sorted(dir_path.glob("*.md")):
        if existing.is_dir():
            continue
        try:
            raw = existing.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if _extract_template_id_from_raw(raw) == clean_id or existing.name == canonical_name:
            snapshot[existing] = raw
    return snapshot


def restore_template_files(
    templates_dir: Path,
    template_id: str,
    snapshot: Mapping[Path, str],
    written_path: Path | None = None,
    *,
    file_mode: int = 0o600,
    dir_mode: int = 0o700,
) -> None:
    """Restore template Markdown files owned by `template_id` back to `snapshot`."""
    dir_path = Path(templates_dir)
    clean_id = str(template_id).strip()
    snapshot_resolved = {Path(p).resolve() for p in snapshot}
    if written_path is not None and Path(written_path).resolve() not in snapshot_resolved:
        Path(written_path).unlink(missing_ok=True)
    if clean_id and dir_path.is_dir():
        for existing in sorted(dir_path.glob("*.md")):
            if existing.is_dir() or existing.resolve() in snapshot_resolved:
                continue
            if _extract_template_id_from_file(existing) == clean_id:
                existing.unlink(missing_ok=True)
    for path, content in snapshot.items():
        atomic_write_text(Path(path), content, mode=file_mode, dir_mode=dir_mode)


def write_template_file(
    templates_dir: Path,
    *,
    template_id: str,
    title: str,
    body: str,
    slot: str | None = None,
    required: bool | None = None,
    enabled: bool = True,
    description: str = "",
    file_mode: int = 0o600,
    dir_mode: int = 0o700,
) -> Path:
    """Atomically write `<template_id>.md`, verify re-parse integrity, and clean stale files."""
    clean_id = str(template_id).strip()
    is_system = clean_id in REQUIRED_SYSTEM_TEMPLATE_IDS
    effective_slot = (
        clean_id
        if is_system
        else (str(slot).strip() if slot is not None and str(slot).strip() else "custom")
    )
    effective_required = True if is_system else False

    rendered = render_template_markdown(
        template_id=clean_id,
        title=title,
        body=body,
        slot=effective_slot,
        required=effective_required,
        enabled=enabled,
        description=description,
    )
    pre_check = validate_template_markdown(
        rendered,
        expected_template_id=clean_id,
        allow_overwrite=True,
    )
    if not pre_check.ok:
        raise ValueError("；".join(pre_check.errors) or "模板校验失败")

    dir_path = Path(templates_dir)
    existed = dir_path.exists()
    dir_path.mkdir(mode=dir_mode, parents=True, exist_ok=True)
    if not existed:
        try:
            os.chmod(dir_path, dir_mode)
        except OSError:
            pass

    snapshot = snapshot_template_files(dir_path, clean_id)
    target_path = dir_path / f"{clean_id}.md"
    atomic_write_text(target_path, rendered, mode=file_mode, dir_mode=dir_mode)

    try:
        re_read = target_path.read_text(encoding="utf-8")
        re_check = validate_template_markdown(
            re_read,
            expected_template_id=clean_id,
            allow_overwrite=True,
        )
        if not re_check.ok or re_check.template_id != clean_id or re_check.body != pre_check.body:
            raise ValueError(
                f"Written template failed verification ({target_path}): {'；'.join(re_check.errors)}"
            )
    except Exception:
        restore_template_files(
            dir_path,
            clean_id,
            snapshot,
            target_path,
            file_mode=file_mode,
            dir_mode=dir_mode,
        )
        raise

    _remove_stale_template_files(dir_path, clean_id, target_path)
    return target_path


def save_template_markdown(
    templates_dir: Path,
    raw_markdown: str,
    *,
    expected_template_id: str | None = None,
    allow_overwrite: bool = False,
    file_mode: int = 0o600,
    dir_mode: int = 0o700,
) -> tuple[bool, TemplateMarkdownValidation, Path | None]:
    """Validate and atomically persist raw template Markdown to `templates_dir`."""
    dir_path = Path(templates_dir)
    existing_ids = _list_existing_template_ids(dir_path)
    validation = validate_template_markdown(
        raw_markdown,
        expected_template_id=expected_template_id,
        existing_ids=existing_ids,
        allow_overwrite=allow_overwrite,
    )
    if not validation.ok:
        return False, validation, None

    written_path = write_template_file(
        dir_path,
        template_id=validation.template_id,
        title=validation.title,
        body=validation.body,
        slot=validation.slot,
        required=validation.required,
        enabled=validation.enabled,
        description=validation.description,
        file_mode=file_mode,
        dir_mode=dir_mode,
    )
    return True, validation, written_path


def delete_template_file(templates_dir: Path, template_id: str) -> tuple[bool, str]:
    """Delete a custom template file; strictly refuses deleting required system templates."""
    clean_id = str(template_id or "").strip()
    if not clean_id:
        return False, "invalid_template_id"
    if clean_id.lower() in REQUIRED_SYSTEM_TEMPLATE_IDS:
        return False, "system_template_protected"
    if not _TEMPLATE_ID_RE.match(clean_id):
        return False, "invalid_template_id"

    dir_path = Path(templates_dir)
    if not dir_path.is_dir():
        return False, "not_found"

    matched_paths: list[Path] = []
    for md_path in sorted(dir_path.glob("*.md")):
        if md_path.is_dir():
            continue
        extracted_id = _extract_template_id_from_file(md_path)
        if extracted_id == clean_id:
            matched_paths.append(md_path)
        elif md_path.name == f"{clean_id}.md" and extracted_id is None:
            matched_paths.append(md_path)

    if not matched_paths:
        return False, "not_found"

    for path in matched_paths:
        path.unlink(missing_ok=True)
    return True, "deleted"


def reset_system_template_to_default(
    templates_dir: Path,
    template_id: str,
    *,
    file_mode: int = 0o600,
    dir_mode: int = 0o700,
) -> Path:
    """Restore a required system template on disk to its canonical built-in default."""
    clean_id = str(template_id or "").strip().lower()
    spec = SYSTEM_TEMPLATE_MAP.get(clean_id)
    if spec is None:
        raise ValueError(f"Unknown system template id: {template_id}")
    return write_template_file(
        templates_dir,
        template_id=spec.template_id,
        title=spec.title,
        body=spec.default_body,
        slot=spec.slot,
        required=True,
        enabled=True,
        description=spec.description,
        file_mode=file_mode,
        dir_mode=dir_mode,
    )
