"""Static data and helpers for policies."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import json
from typing import Any
from .shared import FRONTMATTER_RE
from ._policy_config import (
    _emit_yaml_field,
    _normalize_newlines,
    _parse_frontmatter_yaml,
    _parse_yaml_bool,
    _validate_article_cleaning_config,
    _validate_custom_policy_config,
    _validate_learned_guardrails_config,
    _validate_preset_redaction_config,
    _validate_site_branding_config,
)
from ._policy_specs import (
    MAX_POLICY_FILE_BYTES,
    PolicyMarkdownValidation,
    REQUIRED_SYSTEM_POLICY_IDS,
    SYSTEM_POLICY_MAP,
    _CORE_METADATA_KEYS,
    _DANGEROUS_HTML_TAG_RE,
    _POLICY_ID_RE,
)

def render_policy_markdown(
    *,
    policy_id: str,
    title: str,
    slot: str = "custom",
    required: bool = False,
    enabled: bool = True,
    description: str = "",
    config: Mapping[str, Any] | None = None,
    notes: str = "",
) -> str:
    """Render a policy Markdown file with JSON-quoted YAML frontmatter."""
    clean_id = str(policy_id).strip()
    clean_title = str(title).strip()
    is_system = clean_id in REQUIRED_SYSTEM_POLICY_IDS
    if is_system:
        clean_slot = clean_id
        effective_required = True
    else:
        clean_slot = str(slot).strip() or "custom"
        effective_required = bool(required)
    effective_enabled = bool(enabled)
    clean_description = str(description).strip()
    clean_notes = _normalize_newlines(str(notes)).strip()

    lines: list[str] = [
        "---",
        f"id: {json.dumps(clean_id, ensure_ascii=False)}",
        f"title: {json.dumps(clean_title, ensure_ascii=False)}",
        f"slot: {json.dumps(clean_slot, ensure_ascii=False)}",
        f"required: {'true' if effective_required else 'false'}",
        f"enabled: {'true' if effective_enabled else 'false'}",
        f"description: {json.dumps(clean_description, ensure_ascii=False)}",
    ]

    cfg_map = dict(config or {})
    if is_system:
        spec = SYSTEM_POLICY_MAP[clean_id]
        emitted_keys: set[str] = set()
        for key in spec.default_config:
            if key in cfg_map:
                _emit_yaml_field(lines, key, cfg_map[key])
                emitted_keys.add(key)
            else:
                _emit_yaml_field(lines, key, spec.default_config[key])
                emitted_keys.add(key)
        for key, val in cfg_map.items():
            if key not in emitted_keys and key not in _CORE_METADATA_KEYS:
                _emit_yaml_field(lines, key, val)
    else:
        for key, val in cfg_map.items():
            if key not in _CORE_METADATA_KEYS:
                _emit_yaml_field(lines, key, val)

    lines.append("---")
    frontmatter = "\n".join(lines)
    if clean_notes:
        return f"{frontmatter}\n\n{clean_notes}\n"
    return f"{frontmatter}\n"

def validate_policy_markdown(
    raw_markdown: str,
    *,
    expected_policy_id: str | None = None,
    existing_ids: Iterable[str] = (),
    allow_overwrite: bool = False,
) -> PolicyMarkdownValidation:
    """Validate raw Markdown for a required system or optional custom policy document."""
    if not isinstance(raw_markdown, str) or not raw_markdown.strip():
        return PolicyMarkdownValidation(
            ok=False,
            policy_id="",
            title="",
            slot="custom",
            required=False,
            enabled=True,
            description="",
            config={},
            notes="",
            errors=("策略 Markdown 内容不能为空",),
            warnings=(),
        )

    raw_bytes = len(raw_markdown.encode("utf-8"))
    if raw_bytes > MAX_POLICY_FILE_BYTES:
        return PolicyMarkdownValidation(
            ok=False,
            policy_id="",
            title="",
            slot="custom",
            required=False,
            enabled=True,
            description="",
            config={},
            notes="",
            errors=(f"策略文件过大（当前 {raw_bytes} 字节，上限 {MAX_POLICY_FILE_BYTES} 字节）",),
            warnings=(),
        )

    errors: list[str] = []
    warnings: list[str] = []

    if _DANGEROUS_HTML_TAG_RE.search(raw_markdown) is not None:
        errors.append("策略内容包含不安全的 HTML 标签（禁止 script/iframe/style/object/embed）")

    normalized = _normalize_newlines(raw_markdown.lstrip("\ufeff"))
    match = FRONTMATTER_RE.match(normalized)
    if match is None:
        if normalized.startswith("---"):
            errors.append("YAML Frontmatter 缺少有效的结束分隔符（---）")
        else:
            errors.append("缺少 YAML Frontmatter（需在文件开头以 --- 包裹头部元数据）")
        return PolicyMarkdownValidation(
            ok=False,
            policy_id="",
            title="",
            slot="custom",
            required=False,
            enabled=True,
            description="",
            config={},
            notes=normalized.strip(),
            errors=tuple(errors),
            warnings=tuple(warnings),
        )

    raw_yaml = match.group(1) or ""
    notes = normalized[match.end() :].strip()

    if not raw_yaml.strip():
        errors.append("YAML Frontmatter 不能为空")
        return PolicyMarkdownValidation(
            ok=False,
            policy_id="",
            title="",
            slot="custom",
            required=False,
            enabled=True,
            description="",
            config={},
            notes=notes,
            errors=tuple(errors),
            warnings=tuple(warnings),
        )

    try:
        meta = _parse_frontmatter_yaml(raw_yaml)
    except ValueError as exc:
        errors.append(str(exc))
        return PolicyMarkdownValidation(
            ok=False,
            policy_id="",
            title="",
            slot="custom",
            required=False,
            enabled=True,
            description="",
            config={},
            notes=notes,
            errors=tuple(errors),
            warnings=tuple(warnings),
        )

    raw_id = meta.get("id")
    policy_id = ""
    if not isinstance(raw_id, str) or not raw_id.strip():
        errors.append("YAML Frontmatter 缺少有效的 id 字段")
    else:
        policy_id = raw_id.strip()
        if not _POLICY_ID_RE.match(policy_id):
            errors.append(
                "策略 id 格式无效（仅允许 2–48 位小写字母、数字、下划线或连字符，且需以字母或数字开头）"
            )

    if expected_policy_id is not None:
        expected_clean = str(expected_policy_id).strip()
        if expected_clean and policy_id and policy_id != expected_clean:
            errors.append(f"策略 id（{policy_id}）与目标策略 id（{expected_clean}）不一致")

    existing_set = {str(item).strip() for item in existing_ids if str(item).strip()}
    if policy_id and not allow_overwrite and policy_id in existing_set:
        errors.append(f"策略 id 已存在：{policy_id}")

    raw_title = meta.get("title")
    title = ""
    if not isinstance(raw_title, str) or not raw_title.strip():
        errors.append("YAML Frontmatter 缺少有效的 title 字段")
    elif "\n" in raw_title or "\r" in raw_title:
        errors.append("策略标题 title 不允许包含换行符")
    else:
        title = raw_title.strip()
        if len(title) > 120:
            errors.append("策略标题 title 过长（上限 120 字符）")

    raw_description = meta.get("description")
    description = ""
    if raw_description is None:
        description = ""
    elif isinstance(raw_description, str):
        description = raw_description.strip()
        if len(description) > 500:
            errors.append("策略说明 description 过长（上限 500 字符）")
    else:
        errors.append("YAML Frontmatter 字段 description 必须为字符串")

    is_system = policy_id in REQUIRED_SYSTEM_POLICY_IDS
    enabled = _parse_yaml_bool(
        meta.get("enabled"),
        default=True,
        field_name="enabled",
        errors=errors,
    )
    raw_required = meta.get("required")
    parsed_required = _parse_yaml_bool(
        raw_required,
        default=is_system,
        field_name="required",
        errors=errors,
    )

    raw_slot = meta.get("slot")
    parsed_slot = ""
    if raw_slot is None:
        parsed_slot = ""
    elif isinstance(raw_slot, str):
        parsed_slot = raw_slot.strip()
    else:
        errors.append("YAML Frontmatter 字段 slot 必须为字符串")

    if is_system:
        slot = policy_id
        required = True
        if parsed_slot and parsed_slot != policy_id:
            warnings.append(f"系统策略 slot 已强制归位为 {policy_id}")
        if raw_required is not None and not parsed_required:
            warnings.append("系统必需策略已强制标记为 required: true")
        if not enabled:
            errors.append("系统必需策略不可停用")
    else:
        required = False
        if raw_required is not None and parsed_required:
            warnings.append("自定义策略不可标记为系统必需，已自动设为 required: false")
        if not parsed_slot:
            slot = "custom"
        elif parsed_slot in REQUIRED_SYSTEM_POLICY_IDS:
            errors.append(f"自定义策略不可占用系统必需槽位：{parsed_slot}")
            slot = "custom"
        else:
            slot = parsed_slot

    config: dict[str, Any] = {}
    if policy_id == "learned_guardrails":
        config = _validate_learned_guardrails_config(meta, errors)
    elif policy_id == "preset_and_redaction_guardrails":
        config = _validate_preset_redaction_config(meta, errors)
    elif policy_id == "article_cleaning_rules":
        config = _validate_article_cleaning_config(meta, errors)
    elif policy_id == "site_branding":
        config = _validate_site_branding_config(meta, errors)
    else:
        config = _validate_custom_policy_config(meta, errors)

    return PolicyMarkdownValidation(
        ok=not errors,
        policy_id=policy_id,
        title=title,
        slot=slot,
        required=required,
        enabled=enabled,
        description=description,
        config=config,
        notes=notes,
        errors=tuple(errors),
        warnings=tuple(warnings),
    )
