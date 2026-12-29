"""Dynamic Markdown policy catalog, validator, typed config builders, and atomic persistence."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlparse

from .filter_rules import validate_filter_regex
from .shared import FRONTMATTER_RE, atomic_write_text

from ._policy_specs import (
    ArticleCleaningConfig,
    LearnedGuardrailsConfig,
    MAX_POLICY_FILE_BYTES,
    PolicyDocument,
    PolicyLoadError,
    PolicyMarkdownValidation,
    PresetRedactionGuardrailsConfig,
    REQUIRED_SYSTEM_POLICY_IDS,
    SYSTEM_POLICY_MAP,
    SYSTEM_POLICY_SPECS,
    SiteBrandingConfig,
    SystemPolicySpec,
    _CITATION_PLACEHOLDER_RE,
    _CORE_METADATA_KEYS,
    _DANGEROUS_HTML_TAG_RE,
    _EMAIL_MATCH_RE,
    _POLICY_ID_RE,
    _PUBLIC_URL_RE,
)
from ._policy_config import (
    _compile_article_cleaning,
    _compile_learned_guardrails,
    _compile_preset_redaction,
    _compile_site_branding,
    _dedupe_preserve_order,
    _emit_yaml_field,
    _fallback_parse_scalar,
    _fallback_parse_yaml_mapping,
    _normalize_config_for_compare,
    _normalize_newlines,
    _parse_frontmatter_yaml,
    _parse_regex_list,
    _parse_required_single_line_str,
    _parse_str_list,
    _parse_yaml_bool,
    _parse_yaml_int,
    _validate_article_cleaning_config,
    _validate_custom_policy_config,
    _validate_learned_guardrails_config,
    _validate_preset_redaction_config,
    _validate_site_branding_config,
)
from ._policy_markdown import (
    render_policy_markdown,
    validate_policy_markdown,
)

try:
    import yaml as _yaml
except ModuleNotFoundError:  # pragma: no cover - fallback when PyYAML is unavailable
    _yaml = None


def _build_system_fallback_doc(spec: SystemPolicySpec) -> PolicyDocument:
    default_cfg = _normalize_config_for_compare(spec.default_config)
    raw_markdown = render_policy_markdown(
        policy_id=spec.policy_id,
        title=spec.title,
        slot=spec.slot,
        required=True,
        enabled=True,
        description=spec.description,
        config=default_cfg,
        notes=spec.default_notes,
    )
    return PolicyDocument(
        policy_id=spec.policy_id,
        title=spec.title,
        slot=spec.slot,
        required=True,
        enabled=True,
        description=spec.description,
        config=default_cfg,
        notes=spec.default_notes,
        source_path=None,
        is_custom=False,
        is_modified_from_default=False,
        raw_markdown=raw_markdown,
    )


class PolicyCatalog:
    """In-memory catalog of system and custom policy Markdown documents."""

    def __init__(
        self,
        policies: Sequence[PolicyDocument],
        *,
        load_errors: Sequence[PolicyLoadError] = (),
    ) -> None:
        system_by_id: dict[str, PolicyDocument] = {}
        custom_docs: list[PolicyDocument] = []
        seen_ids: set[str] = set()

        for doc in policies:
            if doc.policy_id in seen_ids:
                continue
            seen_ids.add(doc.policy_id)
            if doc.policy_id in REQUIRED_SYSTEM_POLICY_IDS:
                system_by_id[doc.policy_id] = doc
            else:
                custom_docs.append(doc)

        for spec in SYSTEM_POLICY_SPECS:
            if spec.policy_id not in system_by_id:
                system_by_id[spec.policy_id] = _build_system_fallback_doc(spec)

        ordered_system = [system_by_id[spec.policy_id] for spec in SYSTEM_POLICY_SPECS]
        ordered_custom = sorted(custom_docs, key=lambda doc: (doc.title, doc.policy_id))

        self._system_policies: tuple[PolicyDocument, ...] = tuple(ordered_system)
        self._custom_policies: tuple[PolicyDocument, ...] = tuple(ordered_custom)
        self._policies: tuple[PolicyDocument, ...] = self._system_policies + self._custom_policies
        self._by_id: dict[str, PolicyDocument] = {doc.policy_id: doc for doc in self._policies}
        self._load_errors: tuple[PolicyLoadError, ...] = tuple(load_errors)

        self._learned_guardrails = _compile_learned_guardrails(
            self._by_id["learned_guardrails"].config
        )
        self._preset_and_redaction_guardrails = _compile_preset_redaction(
            self._by_id["preset_and_redaction_guardrails"].config
        )
        self._article_cleaning_rules = _compile_article_cleaning(
            self._by_id["article_cleaning_rules"].config
        )
        self._site_branding = _compile_site_branding(
            self._by_id["site_branding"].config
        )

    @classmethod
    def default(cls) -> "PolicyCatalog":
        """Build the canonical default PolicyCatalog in memory without reading disk."""
        return cls([_build_system_fallback_doc(spec) for spec in SYSTEM_POLICY_SPECS], load_errors=())

    @classmethod
    def from_dir(cls, policies_dir: Path | None) -> "PolicyCatalog":
        """Load policies from `policies_dir`, isolating bad files and guaranteeing all 4 system slots."""
        if policies_dir is None:
            return cls.default()

        dir_path = Path(policies_dir)
        if not dir_path.exists():
            return cls.default()

        if not dir_path.is_dir():
            return cls(
                [_build_system_fallback_doc(spec) for spec in SYSTEM_POLICY_SPECS],
                load_errors=(
                    PolicyLoadError(
                        filename=dir_path.name,
                        error="策略配置路径不是有效目录，已自动回退至内置默认配置",
                    ),
                ),
            )

        loaded_by_id: dict[str, PolicyDocument] = {}
        seen_ids: set[str] = set()
        load_errors: list[PolicyLoadError] = []
        errored_filenames: set[str] = set()
        errored_policy_ids: set[str] = set()

        for md_path in sorted(dir_path.glob("*.md")):
            if md_path.is_dir():
                continue
            try:
                raw_text = md_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                load_errors.append(
                    PolicyLoadError(
                        filename=md_path.name,
                        error=f"读取策略文件失败：{exc}",
                    )
                )
                errored_filenames.add(md_path.name)
                continue

            validation = validate_policy_markdown(
                raw_text,
                existing_ids=seen_ids,
                allow_overwrite=False,
            )
            if not validation.ok:
                load_errors.append(
                    PolicyLoadError(
                        filename=md_path.name,
                        error="；".join(validation.errors) or "策略校验失败",
                    )
                )
                errored_filenames.add(md_path.name)
                if validation.policy_id:
                    errored_policy_ids.add(validation.policy_id)
                continue

            seen_ids.add(validation.policy_id)
            is_custom = validation.policy_id not in REQUIRED_SYSTEM_POLICY_IDS
            norm_cfg = _normalize_config_for_compare(validation.config)
            is_modified = False
            if not is_custom:
                default_norm = _normalize_config_for_compare(
                    SYSTEM_POLICY_MAP[validation.policy_id].default_config
                )
                is_modified = norm_cfg != default_norm

            loaded_by_id[validation.policy_id] = PolicyDocument(
                policy_id=validation.policy_id,
                title=validation.title,
                slot=validation.slot,
                required=validation.required,
                enabled=validation.enabled,
                description=validation.description,
                config=norm_cfg,
                notes=validation.notes,
                source_path=md_path,
                is_custom=is_custom,
                is_modified_from_default=is_modified,
                raw_markdown=raw_text,
            )

        final_docs: list[PolicyDocument] = []
        for spec in SYSTEM_POLICY_SPECS:
            loaded = loaded_by_id.get(spec.policy_id)
            if loaded is not None and loaded.enabled:
                final_docs.append(loaded)
                continue
            final_docs.append(_build_system_fallback_doc(spec))
            expected_filename = f"{spec.policy_id}.md"
            if (
                expected_filename not in errored_filenames
                and spec.policy_id not in errored_policy_ids
            ):
                load_errors.append(
                    PolicyLoadError(
                        filename=expected_filename,
                        error="缺少系统必需策略文件，已自动回退至内置默认配置",
                    )
                )

        for policy_id, doc in loaded_by_id.items():
            if policy_id not in REQUIRED_SYSTEM_POLICY_IDS:
                final_docs.append(doc)

        return cls(final_docs, load_errors=load_errors)

    @property
    def policies(self) -> tuple[PolicyDocument, ...]:
        return self._policies

    @property
    def system_policies(self) -> tuple[PolicyDocument, ...]:
        return self._system_policies

    @property
    def custom_policies(self) -> tuple[PolicyDocument, ...]:
        return self._custom_policies

    @property
    def load_errors(self) -> tuple[PolicyLoadError, ...]:
        return self._load_errors

    @property
    def learned_guardrails(self) -> LearnedGuardrailsConfig:
        return self._learned_guardrails

    @property
    def preset_and_redaction_guardrails(self) -> PresetRedactionGuardrailsConfig:
        return self._preset_and_redaction_guardrails

    @property
    def article_cleaning_rules(self) -> ArticleCleaningConfig:
        return self._article_cleaning_rules

    @property
    def site_branding(self) -> SiteBrandingConfig:
        return self._site_branding

    def get(self, policy_id: str) -> PolicyDocument | None:
        clean_id = str(policy_id or "").strip().lower()
        return self._by_id.get(clean_id)

    def is_overridden(self, policy_id: str) -> bool:
        """Return True when a system policy's active config differs from its built-in default."""
        clean_id = str(policy_id or "").strip().lower()
        doc = self._by_id.get(clean_id)
        if doc is None:
            return False
        return doc.is_modified_from_default

    def with_draft_override(self, doc: PolicyDocument) -> "PolicyCatalog":
        """Return a new catalog with `doc` added or replacing the same `policy_id`."""
        merged = [existing for existing in self._policies if existing.policy_id != doc.policy_id]
        merged.append(doc)
        return PolicyCatalog(merged, load_errors=self._load_errors)


def _extract_policy_id_from_raw(raw_markdown: str) -> str | None:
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


def _extract_policy_id_from_file(md_path: Path) -> str | None:
    try:
        if md_path.stat().st_size > MAX_POLICY_FILE_BYTES:
            return None
        raw = md_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    return _extract_policy_id_from_raw(raw)


def _list_existing_policy_ids(policies_dir: Path) -> set[str]:
    dir_path = Path(policies_dir)
    if not dir_path.is_dir():
        return set()
    ids: set[str] = set()
    for md_path in sorted(dir_path.glob("*.md")):
        if md_path.is_dir():
            continue
        found_id = _extract_policy_id_from_file(md_path)
        if found_id:
            ids.add(found_id)
    return ids


def _remove_stale_policy_files(directory: Path, policy_id: str, keep_path: Path) -> None:
    keep_resolved = keep_path.resolve()
    for existing in sorted(directory.glob("*.md")):
        if existing.is_dir() or existing.resolve() == keep_resolved:
            continue
        if _extract_policy_id_from_file(existing) == policy_id:
            existing.unlink(missing_ok=True)


def snapshot_policy_files(policies_dir: Path, policy_id: str) -> dict[Path, str]:
    """Capture existing policy Markdown files owned by `policy_id` for atomic rollback."""
    dir_path = Path(policies_dir)
    clean_id = str(policy_id).strip()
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
        if _extract_policy_id_from_raw(raw) == clean_id or existing.name == canonical_name:
            snapshot[existing] = raw
    return snapshot


def restore_policy_files(
    policies_dir: Path,
    policy_id: str,
    snapshot: Mapping[Path, str],
    written_path: Path | None = None,
    *,
    file_mode: int = 0o600,
    dir_mode: int = 0o700,
) -> None:
    """Restore policy Markdown files owned by `policy_id` back to `snapshot`."""
    dir_path = Path(policies_dir)
    clean_id = str(policy_id).strip()
    snapshot_resolved = {Path(p).resolve() for p in snapshot}
    if written_path is not None and Path(written_path).resolve() not in snapshot_resolved:
        Path(written_path).unlink(missing_ok=True)
    if clean_id and dir_path.is_dir():
        for existing in sorted(dir_path.glob("*.md")):
            if existing.is_dir() or existing.resolve() in snapshot_resolved:
                continue
            if _extract_policy_id_from_file(existing) == clean_id:
                existing.unlink(missing_ok=True)
    for path, content in snapshot.items():
        atomic_write_text(Path(path), content, mode=file_mode, dir_mode=dir_mode)


def _atomic_persist_policy_markdown(
    policies_dir: Path,
    *,
    policy_id: str,
    raw_markdown: str,
    expected_config: Mapping[str, Any],
    file_mode: int = 0o600,
    dir_mode: int = 0o700,
) -> tuple[PolicyMarkdownValidation, Path]:
    dir_path = Path(policies_dir)
    existed = dir_path.exists()
    dir_path.mkdir(mode=dir_mode, parents=True, exist_ok=True)
    if not existed:
        try:
            os.chmod(dir_path, dir_mode)
        except OSError:
            pass

    snapshot = snapshot_policy_files(dir_path, policy_id)
    target_path = dir_path / f"{policy_id}.md"
    content = raw_markdown if raw_markdown.endswith("\n") else f"{raw_markdown}\n"
    atomic_write_text(target_path, content, mode=file_mode, dir_mode=dir_mode)

    try:
        re_read = target_path.read_text(encoding="utf-8")
        re_check = validate_policy_markdown(
            re_read,
            expected_policy_id=policy_id,
            allow_overwrite=True,
        )
        if (
            not re_check.ok
            or re_check.policy_id != policy_id
            or _normalize_config_for_compare(re_check.config)
            != _normalize_config_for_compare(expected_config)
        ):
            raise ValueError(
                f"Written policy failed verification ({target_path}): {'；'.join(re_check.errors)}"
            )
    except Exception:
        restore_policy_files(
            dir_path,
            policy_id,
            snapshot,
            target_path,
            file_mode=file_mode,
            dir_mode=dir_mode,
        )
        raise

    _remove_stale_policy_files(dir_path, policy_id, target_path)
    return re_check, target_path


def write_policy_file(
    policies_dir: Path,
    *,
    policy_id: str,
    title: str,
    slot: str | None = None,
    required: bool | None = None,
    enabled: bool = True,
    description: str = "",
    config: Mapping[str, Any] | None = None,
    notes: str = "",
    file_mode: int = 0o600,
    dir_mode: int = 0o700,
) -> Path:
    """Atomically write `<policy_id>.md`, verify re-parse integrity, and clean stale files."""
    clean_id = str(policy_id).strip()
    is_system = clean_id in REQUIRED_SYSTEM_POLICY_IDS
    effective_slot = (
        clean_id
        if is_system
        else (str(slot).strip() if slot is not None and str(slot).strip() else "custom")
    )
    effective_required = True if is_system else False

    rendered = render_policy_markdown(
        policy_id=clean_id,
        title=title,
        slot=effective_slot,
        required=effective_required,
        enabled=enabled,
        description=description,
        config=config,
        notes=notes,
    )
    pre_check = validate_policy_markdown(
        rendered,
        expected_policy_id=clean_id,
        allow_overwrite=True,
    )
    if not pre_check.ok:
        raise ValueError("；".join(pre_check.errors) or "策略校验失败")

    _, target_path = _atomic_persist_policy_markdown(
        Path(policies_dir),
        policy_id=clean_id,
        raw_markdown=rendered,
        expected_config=pre_check.config,
        file_mode=file_mode,
        dir_mode=dir_mode,
    )
    return target_path


def save_policy_markdown(
    policies_dir: Path,
    raw_markdown: str,
    *,
    expected_policy_id: str | None = None,
    allow_overwrite: bool = False,
    file_mode: int = 0o600,
    dir_mode: int = 0o700,
) -> tuple[bool, PolicyMarkdownValidation, Path | None]:
    """Validate and atomically persist raw policy Markdown to `policies_dir`."""
    dir_path = Path(policies_dir)
    existing_ids = _list_existing_policy_ids(dir_path)
    validation = validate_policy_markdown(
        raw_markdown,
        expected_policy_id=expected_policy_id,
        existing_ids=existing_ids,
        allow_overwrite=allow_overwrite,
    )
    if not validation.ok:
        return False, validation, None

    verified, written_path = _atomic_persist_policy_markdown(
        dir_path,
        policy_id=validation.policy_id,
        raw_markdown=raw_markdown,
        expected_config=validation.config,
        file_mode=file_mode,
        dir_mode=dir_mode,
    )
    return True, verified, written_path


def delete_policy_file(policies_dir: Path, policy_id: str) -> tuple[bool, str]:
    """Delete a custom policy file; strictly refuses deleting required system policies."""
    clean_id = str(policy_id or "").strip()
    if not clean_id:
        return False, "invalid_policy_id"
    if clean_id.lower() in REQUIRED_SYSTEM_POLICY_IDS:
        return False, "system_policy_protected"
    if not _POLICY_ID_RE.match(clean_id):
        return False, "invalid_policy_id"

    dir_path = Path(policies_dir)
    if not dir_path.is_dir():
        return False, "not_found"

    matched_paths: list[Path] = []
    for md_path in sorted(dir_path.glob("*.md")):
        if md_path.is_dir():
            continue
        extracted_id = _extract_policy_id_from_file(md_path)
        if extracted_id == clean_id:
            matched_paths.append(md_path)
        elif md_path.name == f"{clean_id}.md" and extracted_id is None:
            matched_paths.append(md_path)

    if not matched_paths:
        return False, "not_found"

    for path in matched_paths:
        path.unlink(missing_ok=True)
    return True, "deleted"


def reset_system_policy_to_default(
    policies_dir: Path,
    policy_id: str,
    *,
    file_mode: int = 0o600,
    dir_mode: int = 0o700,
) -> Path:
    """Restore a required system policy on disk to its canonical built-in default."""
    clean_id = str(policy_id or "").strip().lower()
    spec = SYSTEM_POLICY_MAP.get(clean_id)
    if spec is None:
        raise ValueError(f"Unknown system policy id: {policy_id}")
    return write_policy_file(
        policies_dir,
        policy_id=spec.policy_id,
        title=spec.title,
        slot=spec.slot,
        required=True,
        enabled=True,
        description=spec.description,
        config=spec.default_config,
        notes=spec.default_notes,
        file_mode=file_mode,
        dir_mode=dir_mode,
    )
