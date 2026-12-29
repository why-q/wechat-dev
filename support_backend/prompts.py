"""Dynamic Markdown catalog, validator, and atomic disk persistence for system/custom LLM prompts."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
import copy
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
from typing import Any

from .shared import FRONTMATTER_RE, atomic_write_text

from ._prompt_specs import (
    BASE_CONTEXT_FILENAME,
    MAX_PROMPT_BODY_CHARS,
    MAX_PROMPT_FILE_BYTES,
    PromptDocument,
    PromptLoadError,
    PromptMarkdownValidation,
    REQUIRED_SYSTEM_PROMPT_IDS,
    SYSTEM_PROMPT_MAP,
    SYSTEM_PROMPT_SPECS,
    SystemPromptSpec,
    TIER1_CASE_RELATION_KEYS,
    TIER1_ROUTE_CRITERIA_KEYS,
    _CORE_FRONTMATTER_KEYS,
    _DANGEROUS_HTML_TAG_RE,
    _PLACEHOLDER_RE,
    _PROMPT_ID_RE,
    _TIER1_EMIT_ROUTE_KEYS,
    render_prompt_placeholders,
)
from ._prompt_markdown import (
    _contains_dangerous_html,
    _extract_extra_meta,
    _fallback_parse_scalar,
    _fallback_parse_yaml_mapping,
    _normalize_newlines,
    _parse_frontmatter_yaml,
    _parse_yaml_bool,
    _render_yaml_value,
    _validate_system_prompt_constraints,
    render_prompt_markdown,
    validate_prompt_markdown,
)

try:
    import yaml as _yaml
except ModuleNotFoundError:  # pragma: no cover - root venv without PyYAML
    _yaml = None


_DEFAULT_BASE_CONTEXT_PATH = (
    Path(__file__).resolve().parents[1] / "data" / "seed-assets" / "prompts" / BASE_CONTEXT_FILENAME
)


def _is_system_doc_modified(
    spec: SystemPromptSpec,
    *,
    body: str,
    extra_meta: Mapping[str, Any],
) -> bool:
    if body != spec.default_body:
        return True
    for key, default_val in spec.default_extra_meta.items():
        if key not in extra_meta:
            if key == "extra_ctx_template":
                continue
            return True
        if extra_meta[key] != default_val:
            return True
    for key in extra_meta:
        if key not in spec.default_extra_meta:
            return True
    return False


def _build_system_fallback_doc(spec: SystemPromptSpec) -> PromptDocument:
    extra_meta = copy.deepcopy(dict(spec.default_extra_meta))
    raw_markdown = render_prompt_markdown(
        prompt_id=spec.prompt_id,
        title=spec.title,
        body=spec.default_body,
        slot=spec.slot,
        required=True,
        enabled=True,
        description=spec.description,
        extra_meta=extra_meta,
    )
    return PromptDocument(
        prompt_id=spec.prompt_id,
        title=spec.title,
        slot=spec.slot,
        required=True,
        enabled=True,
        body=spec.default_body,
        description=spec.description,
        extra_meta=extra_meta,
        source_path=None,
        is_custom=False,
        is_modified_from_default=False,
        raw_markdown=raw_markdown,
    )


def _read_preset_fields(preset: Any) -> tuple[str, str, str]:
    if isinstance(preset, Mapping):
        return (
            str(preset.get("preset_id") or ""),
            str(preset.get("title") or ""),
            str(preset.get("applicability") or ""),
        )
    return (
        str(getattr(preset, "preset_id", "") or ""),
        str(getattr(preset, "title", "") or ""),
        str(getattr(preset, "applicability", "") or ""),
    )


class PromptCatalog:
    """In-memory catalog of system and custom LLM prompts and shared background."""

    def __init__(
        self,
        prompts: Sequence[PromptDocument],
        *,
        load_errors: Sequence[PromptLoadError] = (),
        base_context: str = "",
    ) -> None:
        if not base_context:
            try:
                base_context = _DEFAULT_BASE_CONTEXT_PATH.read_text(encoding="utf-8-sig").strip()
            except (OSError, UnicodeDecodeError) as exc:
                load_errors = (*load_errors, PromptLoadError(BASE_CONTEXT_FILENAME, f"读取默认背景文件失败：{exc}"))
        self._base_context = base_context

        system_by_id: dict[str, PromptDocument] = {}
        custom_docs: list[PromptDocument] = []
        seen_ids: set[str] = set()

        for doc in prompts:
            if doc.prompt_id in seen_ids:
                continue
            seen_ids.add(doc.prompt_id)
            if doc.prompt_id in REQUIRED_SYSTEM_PROMPT_IDS:
                system_by_id[doc.prompt_id] = doc
            else:
                custom_docs.append(doc)

        ordered_system = [
            system_by_id[spec.prompt_id]
            for spec in SYSTEM_PROMPT_SPECS
            if spec.prompt_id in system_by_id
        ]
        ordered_custom = sorted(custom_docs, key=lambda doc: (doc.title, doc.prompt_id))

        self._system_prompts: tuple[PromptDocument, ...] = tuple(ordered_system)
        self._custom_prompts: tuple[PromptDocument, ...] = tuple(ordered_custom)
        self._prompts: tuple[PromptDocument, ...] = self._system_prompts + self._custom_prompts
        self._by_id: dict[str, PromptDocument] = {
            doc.prompt_id: doc for doc in self._prompts
        }
        self._load_errors: tuple[PromptLoadError, ...] = tuple(load_errors)

    @classmethod
    def from_dir(cls, prompts_dir: Path | None) -> "PromptCatalog":
        """Load prompts from `prompts_dir`, isolating bad files and guaranteeing all 8 system slots."""
        if prompts_dir is None:
            return cls(
                [_build_system_fallback_doc(spec) for spec in SYSTEM_PROMPT_SPECS],
                load_errors=(),
            )

        dir_path = Path(prompts_dir)
        if not dir_path.exists():
            return cls(
                [_build_system_fallback_doc(spec) for spec in SYSTEM_PROMPT_SPECS],
                load_errors=(),
            )

        if not dir_path.is_dir():
            return cls(
                [_build_system_fallback_doc(spec) for spec in SYSTEM_PROMPT_SPECS],
                load_errors=(
                    PromptLoadError(
                        filename=dir_path.name,
                        error="提示词路径不是有效目录，已自动回退至内置默认提示词",
                    ),
                ),
            )

        loaded_by_id: dict[str, PromptDocument] = {}
        seen_ids: set[str] = set()
        load_errors: list[PromptLoadError] = []
        errored_filenames: set[str] = set()
        errored_prompt_ids: set[str] = set()
        base_context = ""

        for md_path in sorted(dir_path.glob("*.md")):
            if md_path.is_dir():
                continue
            try:
                raw_text = md_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                load_errors.append(
                    PromptLoadError(
                        filename=md_path.name,
                        error=f"读取提示词文件失败：{exc}",
                    )
                )
                errored_filenames.add(md_path.name)
                continue

            if md_path.name == BASE_CONTEXT_FILENAME:
                base_context = raw_text.lstrip("\ufeff").strip()
                if not base_context or len(base_context) > MAX_PROMPT_BODY_CHARS:
                    load_errors.append(PromptLoadError(md_path.name, "背景文件为空或过长，已回退至默认背景"))
                    base_context = ""
                continue

            validation = validate_prompt_markdown(
                raw_text,
                existing_ids=seen_ids,
                allow_overwrite=False,
            )
            if not validation.ok:
                load_errors.append(
                    PromptLoadError(
                        filename=md_path.name,
                        error="；".join(validation.errors) or "提示词校验失败",
                    )
                )
                errored_filenames.add(md_path.name)
                if validation.prompt_id:
                    errored_prompt_ids.add(validation.prompt_id)
                continue

            seen_ids.add(validation.prompt_id)
            is_custom = validation.prompt_id not in REQUIRED_SYSTEM_PROMPT_IDS
            is_modified = (
                not is_custom
                and _is_system_doc_modified(
                    SYSTEM_PROMPT_MAP[validation.prompt_id],
                    body=validation.body,
                    extra_meta=validation.extra_meta,
                )
            )
            loaded_by_id[validation.prompt_id] = PromptDocument(
                prompt_id=validation.prompt_id,
                title=validation.title,
                slot=validation.slot,
                required=validation.required,
                enabled=validation.enabled,
                body=validation.body,
                description=validation.description,
                extra_meta=copy.deepcopy(validation.extra_meta),
                source_path=md_path,
                is_custom=is_custom,
                is_modified_from_default=is_modified,
                raw_markdown=raw_text,
            )

        final_docs: list[PromptDocument] = []
        for spec in SYSTEM_PROMPT_SPECS:
            loaded = loaded_by_id.get(spec.prompt_id)
            if loaded is not None and loaded.enabled and loaded.body:
                final_docs.append(loaded)
                continue
            final_docs.append(_build_system_fallback_doc(spec))
            expected_filename = f"{spec.prompt_id}.md"
            if (
                expected_filename not in errored_filenames
                and spec.prompt_id not in errored_prompt_ids
            ):
                load_errors.append(
                    PromptLoadError(
                        filename=expected_filename,
                        error="缺少系统必需提示词文件，已自动回退至内置默认提示词",
                    )
                )

        for prompt_id, doc in loaded_by_id.items():
            if prompt_id not in REQUIRED_SYSTEM_PROMPT_IDS:
                final_docs.append(doc)

        return cls(final_docs, load_errors=load_errors, base_context=base_context)

    @property
    def base_context(self) -> str:
        """Shared Markdown background for interpreting reader questions."""
        return self._base_context

    @property
    def prompts(self) -> tuple[PromptDocument, ...]:
        return self._prompts

    @property
    def system_prompts(self) -> tuple[PromptDocument, ...]:
        return self._system_prompts

    @property
    def custom_prompts(self) -> tuple[PromptDocument, ...]:
        return self._custom_prompts

    @property
    def load_errors(self) -> tuple[PromptLoadError, ...]:
        return self._load_errors

    def get(self, prompt_id: str) -> PromptDocument | None:
        clean_id = str(prompt_id or "").strip().lower()
        return self._by_id.get(clean_id)

    def get_prompt_text(self, prompt_id: str) -> str:
        """Return active prompt body for `prompt_id`, falling back to built-in default for system slots."""
        clean_id = str(prompt_id or "").strip().lower()
        doc = self._by_id.get(clean_id)
        if doc is not None and doc.enabled and doc.body:
            return doc.body
        spec = SYSTEM_PROMPT_MAP.get(clean_id)
        if spec is not None:
            return spec.default_body
        return ""

    def is_overridden(self, prompt_id: str) -> bool:
        """Return True when a system prompt differs from its built-in default."""
        clean_id = str(prompt_id or "").strip().lower()
        doc = self._by_id.get(clean_id)
        if doc is None:
            return False
        return doc.is_modified_from_default

    def render_tier1_decision_questions(
        self,
        *,
        presets: Sequence[Any],
        has_active_case: bool,
        has_clarification_history: bool = False,
    ) -> dict[str, dict[str, Any]]:
        """Render Tier 1b decision `questions` dict matching `responder._call_decision_model`."""
        default_meta = SYSTEM_PROMPT_MAP["tier1_decision"].default_extra_meta
        doc = self.get("tier1_decision")
        meta = doc.extra_meta if (doc is not None and doc.enabled) else default_meta

        raw_route_criteria = meta.get("route_criteria")
        if not isinstance(raw_route_criteria, Mapping):
            raw_route_criteria = default_meta["route_criteria"]
        default_route_criteria = default_meta["route_criteria"]

        route_criteria: dict[str, str] = {}
        for key in _TIER1_EMIT_ROUTE_KEYS:
            raw_val = raw_route_criteria.get(key)
            legacy_routes = {
                "staff_action": "明确需要馆员后台核查个人账号/借阅/扣费记录、退费免罚、处置现场占座噪音投诉或人工干预。",
                "vague_complaint": "读者在抱怨、吐槽或表达不满情绪，但内容过于笼统缺少具体建议、地点、业务对象或报错细节（如「SB网络」「系统真垃圾」「空调太热」「太差了」），暂无法定位具体问题；若已提出具体改进建议或期许则选 feedback，若已说明具体占座/噪音/扣费/故障并要求处理则选 staff_action。",
            }
            if raw_val == legacy_routes.get(key):
                raw_val = default_route_criteria[key]
            if isinstance(raw_val, str) and raw_val.strip():
                route_criteria[key] = raw_val
            else:
                route_criteria[key] = str(default_route_criteria[key])
        if has_clarification_history:
            followup = raw_route_criteria.get("clarify_already") or default_route_criteria["clarify_already"]
            route_criteria["clarify"] += f" 仅当本轮与历史追问属于同一问题时，另适用：{followup}"

        preset_item_template = meta.get("preset_item_template")
        if not isinstance(preset_item_template, str) or not preset_item_template.strip():
            preset_item_template = str(default_meta["preset_item_template"])

        preset_none_criteria = meta.get("preset_none_criteria")
        if not isinstance(preset_none_criteria, str) or not preset_none_criteria.strip():
            preset_none_criteria = str(default_meta["preset_none_criteria"])

        preset_criteria: dict[str, str] = {}
        for preset in presets:
            preset_id, title, applicability = _read_preset_fields(preset)
            preset_criteria[preset_id] = render_prompt_placeholders(
                preset_item_template,
                {"title": title, "applicability": applicability},
            )
        preset_criteria["none"] = preset_none_criteria

        route_instructions = meta.get("route_instructions")
        if not isinstance(route_instructions, str) or not route_instructions.strip():
            route_instructions = str(default_meta["route_instructions"])

        preset_instructions = meta.get("preset_instructions")
        if not isinstance(preset_instructions, str) or not preset_instructions.strip():
            preset_instructions = str(default_meta["preset_instructions"])

        questions: dict[str, dict[str, Any]] = {
            "route": {
                "type": "choice",
                "instructions": route_instructions,
                "criteria": route_criteria,
            },
            "preset_id": {
                "type": "choice",
                "instructions": preset_instructions,
                "criteria": preset_criteria,
            },
        }
        if has_active_case:
            case_instructions = meta.get("case_relation_instructions")
            if not isinstance(case_instructions, str) or not case_instructions.strip():
                case_instructions = str(default_meta["case_relation_instructions"])

            raw_case_criteria = meta.get("case_relation_criteria")
            if not isinstance(raw_case_criteria, Mapping):
                raw_case_criteria = default_meta["case_relation_criteria"]
            default_case_criteria = default_meta["case_relation_criteria"]
            case_criteria = {
                key: (
                    str(raw_case_criteria[key])
                    if isinstance(raw_case_criteria.get(key), str)
                    and str(raw_case_criteria.get(key)).strip()
                    else str(default_case_criteria[key])
                )
                for key in TIER1_CASE_RELATION_KEYS
            }
            questions["case_relation"] = {
                "type": "choice",
                "instructions": case_instructions,
                "criteria": case_criteria,
            }
        return questions

    def render_tier1_chat_wrapper(self, schema_lines: str) -> str:
        """Render the OpenAI Chat JSON wrapper system prompt matching `_build_chat_decision_prompts`."""
        template = self.get_prompt_text("tier1_decision_chat_wrapper")
        return render_prompt_placeholders(template, {"schema_lines": schema_lines})

    def render_tier2_synthesis(
        self,
        *,
        question: str,
        clarification_context: str,
        context_text: str,
        source_count: int,
        allow_clarify: bool,
    ) -> str:
        """Render Tier 2 synthesis with shared background and numbered public sources."""
        default_meta = SYSTEM_PROMPT_MAP["tier2_rag_synthesis"].default_extra_meta
        doc = self.get("tier2_rag_synthesis")
        meta = doc.extra_meta if (doc is not None and doc.enabled) else default_meta

        clarify_allowed = meta.get("clarify_allowed_rule")
        if clarify_allowed == "- If the sources show different rules (e.g. campus/role differences) and the reader hasn't specified which applies, set outcome='need_clarify' and ask one short specific question in clarify_question.":
            clarify_allowed = default_meta["clarify_allowed_rule"]
        if not isinstance(clarify_allowed, str) or not clarify_allowed.strip():
            clarify_allowed = str(default_meta["clarify_allowed_rule"])

        clarify_exhausted = meta.get("clarify_exhausted_rule")
        if clarify_exhausted == "- Clarification was ALREADY attempted once. Do NOT choose 'need_clarify'. Either give a complete conditional answer covering both cases if supported, or choose 'staff_action'/'unsupported'.":
            clarify_exhausted = default_meta["clarify_exhausted_rule"]
        if not isinstance(clarify_exhausted, str) or not clarify_exhausted.strip():
            clarify_exhausted = str(default_meta["clarify_exhausted_rule"])

        extra_ctx_tpl = meta.get("extra_ctx_template")
        if not isinstance(extra_ctx_tpl, str) or not extra_ctx_tpl:
            extra_ctx_tpl = str(default_meta["extra_ctx_template"])

        clarify_rule = clarify_allowed if allow_clarify else clarify_exhausted
        extra_ctx = (
            render_prompt_placeholders(
                extra_ctx_tpl,
                {"clarification_context": clarification_context},
            )
            if clarification_context
            else ""
        )
        template = self.get_prompt_text("tier2_rag_synthesis")
        rendered = render_prompt_placeholders(
            template,
            {
                "source_count": str(source_count),
                "context_text": context_text,
                "question": question,
                "extra_ctx": extra_ctx,
                "clarify_rule": clarify_rule,
            },
        )
        if not self.base_context:
            return rendered
        return (
            "Use the campus background below only to interpret campus wording and decide whether campus matters. "
            "Use context to resolve a likely campus name typo when the intended campus is clear. "
            "Ask about campus only if it changes the answer. "
            "Do not cite the background or use it as evidence. Ground the complete answer in the numbered Sources.\n\n"
            f"<campus_background>\n{self.base_context}\n</campus_background>\n\n"
            f"{rendered}"
        )


def _extract_prompt_id_from_raw(raw_markdown: str) -> str | None:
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


def _extract_prompt_id_from_file(md_path: Path) -> str | None:
    try:
        raw = md_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    return _extract_prompt_id_from_raw(raw)


def _list_existing_prompt_ids(prompts_dir: Path) -> set[str]:
    dir_path = Path(prompts_dir)
    if not dir_path.is_dir():
        return set()
    ids: set[str] = set()
    for md_path in sorted(dir_path.glob("*.md")):
        if md_path.is_dir():
            continue
        found_id = _extract_prompt_id_from_file(md_path)
        if found_id:
            ids.add(found_id)
    return ids


def _remove_stale_prompt_files(directory: Path, prompt_id: str, keep_path: Path) -> None:
    keep_resolved = keep_path.resolve()
    for existing in sorted(directory.glob("*.md")):
        if existing.is_dir() or existing.resolve() == keep_resolved:
            continue
        if _extract_prompt_id_from_file(existing) == prompt_id:
            existing.unlink(missing_ok=True)


def snapshot_prompt_files(prompts_dir: Path, prompt_id: str) -> dict[Path, str]:
    """Capture existing prompt Markdown files owned by `prompt_id` for atomic rollback."""
    dir_path = Path(prompts_dir)
    clean_id = str(prompt_id).strip()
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
        if _extract_prompt_id_from_raw(raw) == clean_id or existing.name == canonical_name:
            snapshot[existing] = raw
    return snapshot


def restore_prompt_files(
    prompts_dir: Path,
    prompt_id: str,
    snapshot: Mapping[Path, str],
    written_path: Path | None = None,
    *,
    file_mode: int = 0o600,
    dir_mode: int = 0o700,
) -> None:
    """Restore prompt Markdown files owned by `prompt_id` back to `snapshot`."""
    dir_path = Path(prompts_dir)
    clean_id = str(prompt_id).strip()
    snapshot_resolved = {Path(p).resolve() for p in snapshot}
    if written_path is not None and Path(written_path).resolve() not in snapshot_resolved:
        Path(written_path).unlink(missing_ok=True)
    if clean_id and dir_path.is_dir():
        for existing in sorted(dir_path.glob("*.md")):
            if existing.is_dir() or existing.resolve() in snapshot_resolved:
                continue
            if _extract_prompt_id_from_file(existing) == clean_id:
                existing.unlink(missing_ok=True)
    for path, content in snapshot.items():
        atomic_write_text(Path(path), content, mode=file_mode, dir_mode=dir_mode)


def write_prompt_file(
    prompts_dir: Path,
    *,
    prompt_id: str,
    title: str,
    body: str,
    slot: str | None = None,
    required: bool | None = None,
    enabled: bool = True,
    description: str = "",
    extra_meta: Mapping[str, Any] | None = None,
    file_mode: int = 0o600,
    dir_mode: int = 0o700,
) -> Path:
    """Atomically write `<prompt_id>.md`, verify re-parse integrity, and clean stale files."""
    clean_id = str(prompt_id).strip()
    is_system = clean_id in REQUIRED_SYSTEM_PROMPT_IDS
    effective_slot = (
        clean_id
        if is_system
        else (str(slot).strip() if slot is not None and str(slot).strip() else "custom")
    )
    effective_required = True if is_system else False

    rendered = render_prompt_markdown(
        prompt_id=clean_id,
        title=title,
        body=body,
        slot=effective_slot,
        required=effective_required,
        enabled=enabled,
        description=description,
        extra_meta=extra_meta,
    )
    pre_check = validate_prompt_markdown(
        rendered,
        expected_prompt_id=clean_id,
        allow_overwrite=True,
    )
    if not pre_check.ok:
        raise ValueError("；".join(pre_check.errors) or "提示词校验失败")

    dir_path = Path(prompts_dir)
    existed = dir_path.exists()
    dir_path.mkdir(mode=dir_mode, parents=True, exist_ok=True)
    if not existed:
        try:
            os.chmod(dir_path, dir_mode)
        except OSError:
            pass

    snapshot = snapshot_prompt_files(dir_path, clean_id)
    target_path = dir_path / f"{clean_id}.md"
    atomic_write_text(target_path, rendered, mode=file_mode, dir_mode=dir_mode)

    try:
        re_read = target_path.read_text(encoding="utf-8")
        re_check = validate_prompt_markdown(
            re_read,
            expected_prompt_id=clean_id,
            allow_overwrite=True,
        )
        if (
            not re_check.ok
            or re_check.prompt_id != clean_id
            or re_check.body != pre_check.body
            or re_check.extra_meta != pre_check.extra_meta
        ):
            raise ValueError(
                f"Written prompt failed verification ({target_path}): {'；'.join(re_check.errors)}"
            )
    except Exception:
        restore_prompt_files(
            dir_path,
            clean_id,
            snapshot,
            target_path,
            file_mode=file_mode,
            dir_mode=dir_mode,
        )
        raise

    _remove_stale_prompt_files(dir_path, clean_id, target_path)
    return target_path


def save_prompt_markdown(
    prompts_dir: Path,
    raw_markdown: str,
    *,
    expected_prompt_id: str | None = None,
    allow_overwrite: bool = False,
    file_mode: int = 0o600,
    dir_mode: int = 0o700,
) -> tuple[bool, PromptMarkdownValidation, Path | None]:
    """Validate and atomically persist raw prompt Markdown to `prompts_dir`."""
    dir_path = Path(prompts_dir)
    existing_ids = _list_existing_prompt_ids(dir_path)
    validation = validate_prompt_markdown(
        raw_markdown,
        expected_prompt_id=expected_prompt_id,
        existing_ids=existing_ids,
        allow_overwrite=allow_overwrite,
    )
    if not validation.ok:
        return False, validation, None

    written_path = write_prompt_file(
        dir_path,
        prompt_id=validation.prompt_id,
        title=validation.title,
        body=validation.body,
        slot=validation.slot,
        required=validation.required,
        enabled=validation.enabled,
        description=validation.description,
        extra_meta=validation.extra_meta,
        file_mode=file_mode,
        dir_mode=dir_mode,
    )
    return True, validation, written_path


def delete_prompt_file(prompts_dir: Path, prompt_id: str) -> tuple[bool, str]:
    """Delete a custom prompt file; strictly refuses deleting required system prompts."""
    clean_id = str(prompt_id or "").strip()
    if not clean_id:
        return False, "invalid_prompt_id"
    if clean_id.lower() in REQUIRED_SYSTEM_PROMPT_IDS:
        return False, "system_prompt_protected"
    if not _PROMPT_ID_RE.match(clean_id):
        return False, "invalid_prompt_id"

    dir_path = Path(prompts_dir)
    if not dir_path.is_dir():
        return False, "not_found"

    matched_paths: list[Path] = []
    for md_path in sorted(dir_path.glob("*.md")):
        if md_path.is_dir():
            continue
        extracted_id = _extract_prompt_id_from_file(md_path)
        if extracted_id == clean_id:
            matched_paths.append(md_path)
        elif md_path.name == f"{clean_id}.md" and extracted_id is None:
            matched_paths.append(md_path)

    if not matched_paths:
        return False, "not_found"

    for path in matched_paths:
        path.unlink(missing_ok=True)
    return True, "deleted"


def reset_system_prompt_to_default(
    prompts_dir: Path,
    prompt_id: str,
    *,
    file_mode: int = 0o600,
    dir_mode: int = 0o700,
) -> Path:
    """Restore a required system prompt on disk to its canonical built-in default."""
    clean_id = str(prompt_id or "").strip().lower()
    spec = SYSTEM_PROMPT_MAP.get(clean_id)
    if spec is None:
        raise ValueError(f"Unknown system prompt id: {prompt_id}")
    return write_prompt_file(
        prompts_dir,
        prompt_id=spec.prompt_id,
        title=spec.title,
        body=spec.default_body,
        slot=spec.slot,
        required=True,
        enabled=True,
        description=spec.description,
        extra_meta=copy.deepcopy(dict(spec.default_extra_meta)),
        file_mode=file_mode,
        dir_mode=dir_mode,
    )
