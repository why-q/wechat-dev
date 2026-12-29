"""Static data and helpers for prompts."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import copy
from dataclasses import field
import json
from typing import Any
from .shared import FRONTMATTER_RE
from ._prompt_specs import (
    MAX_PROMPT_BODY_CHARS,
    MAX_PROMPT_FILE_BYTES,
    PromptMarkdownValidation,
    REQUIRED_SYSTEM_PROMPT_IDS,
    TIER1_CASE_RELATION_KEYS,
    TIER1_ROUTE_CRITERIA_KEYS,
    _CORE_FRONTMATTER_KEYS,
    _DANGEROUS_HTML_TAG_RE,
    _PROMPT_ID_RE,
)
try:
    import yaml as _yaml
except ModuleNotFoundError:  # pragma: no cover - fallback when PyYAML is unavailable
    _yaml = None

def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")

def _fallback_parse_scalar(raw_val: str) -> object:
    stripped = raw_val.strip()
    if not stripped:
        return ""
    if stripped[0] == '"':
        if len(stripped) < 2 or stripped[-1] != '"':
            raise ValueError("unclosed double-quoted YAML scalar")
        try:
            decoded = json.loads(stripped)
        except ValueError as exc:
            raise ValueError(f"invalid double-quoted YAML scalar: {exc}") from exc
        if not isinstance(decoded, str):
            raise ValueError("quoted scalar did not decode to string")
        return decoded
    if stripped[0] == "'":
        if len(stripped) < 2 or stripped[-1] != "'":
            raise ValueError("unclosed single-quoted YAML scalar")
        return stripped[1:-1].replace("''", "'")
    lower = stripped.lower()
    if lower == "true":
        return True
    if lower == "false":
        return False
    if lower in {"null", "~"}:
        return None
    if stripped == "{}":
        return {}
    if stripped[0] in {"[", "{"}:
        try:
            return json.loads(stripped)
        except ValueError as exc:
            raise ValueError(f"unsupported inline collection syntax in frontmatter: {exc}") from exc
    return stripped

def _fallback_parse_yaml_mapping(raw_yaml: str) -> dict[str, object]:
    """Minimal safe parser for nested YAML mappings when PyYAML is unavailable."""
    root: dict[str, object] = {}
    stack: list[tuple[int, dict[str, object]]] = [(-1, root)]

    for raw_line in raw_yaml.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        if ":" not in raw_line:
            raise ValueError(f"invalid YAML mapping line: {stripped[:40]}")
        key, value = raw_line.split(":", 1)
        clean_key = key.strip()
        if not clean_key:
            raise ValueError("empty YAML mapping key")

        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        current = stack[-1][1]

        if not value.strip():
            child: dict[str, object] = {}
            current[clean_key] = child
            stack.append((indent, child))
        else:
            current[clean_key] = _fallback_parse_scalar(value)
    return root

def _parse_frontmatter_yaml(raw_yaml: str) -> dict[str, object]:
    if _yaml is not None:
        try:
            parsed = _yaml.safe_load(raw_yaml)
        except Exception as exc:
            raise ValueError(f"YAML Frontmatter 解析失败：{exc}") from exc
    else:  # pragma: no cover - fallback when PyYAML is not installed
        try:
            parsed = _fallback_parse_yaml_mapping(raw_yaml)
        except ValueError as exc:
            raise ValueError(f"YAML Frontmatter 解析失败：{exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("YAML Frontmatter 必须为键值对映射")
    return {str(k): v for k, v in parsed.items()}

def _parse_yaml_bool(
    value: object,
    *,
    default: bool,
    field_name: str,
    errors: list[str],
) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in {"true", "yes", "on", "1"}:
            return True
        if low in {"false", "no", "off", "0"}:
            return False
    errors.append(f"YAML Frontmatter 字段 {field_name} 必须为布尔值（true/false）")
    return default

def _contains_dangerous_html(value: object) -> bool:
    if isinstance(value, str):
        return _DANGEROUS_HTML_TAG_RE.search(value) is not None
    if isinstance(value, Mapping):
        return any(
            _contains_dangerous_html(k) or _contains_dangerous_html(v)
            for k, v in value.items()
        )
    if isinstance(value, (list, tuple)):
        return any(_contains_dangerous_html(item) for item in value)
    return False

def _render_yaml_value(key: str, value: object, indent: str = "") -> list[str]:
    if isinstance(value, Mapping):
        if not value:
            return [f"{indent}{key}: {{}}"]
        lines = [f"{indent}{key}:"]
        for sub_key, sub_val in value.items():
            lines.extend(_render_yaml_value(str(sub_key), sub_val, indent=indent + "  "))
        return lines
    if isinstance(value, bool):
        return [f"{indent}{key}: {'true' if value else 'false'}"]
    if value is None:
        return [f"{indent}{key}: null"]
    if isinstance(value, (int, float)):
        return [f"{indent}{key}: {value}"]
    if isinstance(value, (list, tuple)):
        return [f"{indent}{key}: {json.dumps(list(value), ensure_ascii=False)}"]
    return [f"{indent}{key}: {json.dumps(str(value), ensure_ascii=False)}"]

def _extract_extra_meta(meta: Mapping[str, Any]) -> dict[str, Any]:
    extra: dict[str, Any] = {}
    for key, val in meta.items():
        clean_key = str(key)
        if clean_key in _CORE_FRONTMATTER_KEYS:
            continue
        extra[clean_key] = copy.deepcopy(val)
    return extra

def render_prompt_markdown(
    *,
    prompt_id: str,
    title: str,
    body: str,
    slot: str = "custom",
    required: bool = False,
    enabled: bool = True,
    description: str = "",
    extra_meta: Mapping[str, Any] | None = None,
) -> str:
    """Render a prompt Markdown file with JSON-quoted YAML frontmatter (and nested YAML dicts)."""
    clean_id = str(prompt_id).strip()
    clean_title = str(title).strip()
    is_system = clean_id in REQUIRED_SYSTEM_PROMPT_IDS
    if is_system:
        clean_slot = clean_id
        effective_required = True
    else:
        clean_slot = str(slot).strip() or "custom"
        effective_required = bool(required)
    effective_enabled = bool(enabled)
    clean_description = str(description).strip()
    clean_body = _normalize_newlines(str(body)).strip()

    lines = [
        "---",
        f"id: {json.dumps(clean_id, ensure_ascii=False)}",
        f"title: {json.dumps(clean_title, ensure_ascii=False)}",
        f"slot: {json.dumps(clean_slot, ensure_ascii=False)}",
        f"required: {'true' if effective_required else 'false'}",
        f"enabled: {'true' if effective_enabled else 'false'}",
        f"description: {json.dumps(clean_description, ensure_ascii=False)}",
    ]
    if extra_meta:
        for key, val in extra_meta.items():
            clean_key = str(key).strip()
            if not clean_key or clean_key in _CORE_FRONTMATTER_KEYS:
                continue
            lines.extend(_render_yaml_value(clean_key, val))
    lines.append("---")
    frontmatter = "\n".join(lines)
    if clean_body:
        return f"{frontmatter}\n{clean_body}\n"
    return f"{frontmatter}\n"

def _validate_system_prompt_constraints(
    *,
    prompt_id: str,
    body: str,
    extra_meta: Mapping[str, Any],
    errors: list[str],
) -> None:
    if prompt_id == "tier1_decision_chat_wrapper":
        if "{schema_lines}" not in body:
            errors.append("提示词 tier1_decision_chat_wrapper 正文必须包含占位符 {schema_lines}")
        return

    if prompt_id == "tier2_rag_synthesis":
        required_body_tokens = (
            "{source_count}",
            "{context_text}",
            "{question}",
            "{extra_ctx}",
            "{clarify_rule}",
        )
        missing_tokens = [tok for tok in required_body_tokens if tok not in body]
        if missing_tokens:
            errors.append(
                "提示词 tier2_rag_synthesis 正文缺少必需占位符：" + "、".join(missing_tokens)
            )
        for rule_field in ("clarify_allowed_rule", "clarify_exhausted_rule"):
            raw_rule = extra_meta.get(rule_field)
            if not isinstance(raw_rule, str) or not raw_rule.strip():
                errors.append(f"YAML Frontmatter 缺少有效的非空字符串字段 {rule_field}")
        if "extra_ctx_template" in extra_meta and extra_meta["extra_ctx_template"] is not None:
            raw_tpl = extra_meta["extra_ctx_template"]
            if not isinstance(raw_tpl, str):
                errors.append("YAML Frontmatter 字段 extra_ctx_template 必须为字符串")
            elif raw_tpl and "{clarification_context}" not in raw_tpl:
                errors.append(
                    "YAML Frontmatter 字段 extra_ctx_template 必须包含占位符 {clarification_context}"
                )
        return

    if prompt_id == "tier1_decision":
        for text_field in (
            "route_instructions",
            "preset_instructions",
            "preset_none_criteria",
            "case_relation_instructions",
        ):
            raw_val = extra_meta.get(text_field)
            if not isinstance(raw_val, str) or not raw_val.strip():
                errors.append(f"YAML Frontmatter 缺少有效的非空字符串字段 {text_field}")

        preset_item_tpl = extra_meta.get("preset_item_template")
        if not isinstance(preset_item_tpl, str) or not preset_item_tpl.strip():
            errors.append("YAML Frontmatter 缺少有效的非空字符串字段 preset_item_template")
        else:
            missing_preset_tokens = [
                tok for tok in ("{title}", "{applicability}") if tok not in preset_item_tpl
            ]
            if missing_preset_tokens:
                errors.append(
                    "YAML Frontmatter 字段 preset_item_template 缺少必需占位符："
                    + "、".join(missing_preset_tokens)
                )

        route_criteria = extra_meta.get("route_criteria")
        if not isinstance(route_criteria, Mapping):
            errors.append("YAML Frontmatter 字段 route_criteria 必须为映射对象")
        else:
            missing_or_empty_route = [
                key
                for key in TIER1_ROUTE_CRITERIA_KEYS
                if not isinstance(route_criteria.get(key), str)
                or not str(route_criteria.get(key)).strip()
            ]
            if missing_or_empty_route:
                errors.append(
                    "route_criteria 缺少以下必需非空键：" + "、".join(missing_or_empty_route)
                )

        case_criteria = extra_meta.get("case_relation_criteria")
        if not isinstance(case_criteria, Mapping):
            errors.append("YAML Frontmatter 字段 case_relation_criteria 必须为映射对象")
        else:
            missing_or_empty_case = [
                key
                for key in TIER1_CASE_RELATION_KEYS
                if not isinstance(case_criteria.get(key), str)
                or not str(case_criteria.get(key)).strip()
            ]
            if missing_or_empty_case:
                errors.append(
                    "case_relation_criteria 缺少以下必需非空键：" + "、".join(missing_or_empty_case)
                )

def validate_prompt_markdown(
    raw_markdown: str,
    *,
    expected_prompt_id: str | None = None,
    existing_ids: Iterable[str] = (),
    allow_overwrite: bool = False,
) -> PromptMarkdownValidation:
    """Validate raw Markdown for a system or custom LLM prompt."""
    if not isinstance(raw_markdown, str) or not raw_markdown.strip():
        return PromptMarkdownValidation(
            ok=False,
            prompt_id="",
            title="",
            slot="custom",
            required=False,
            enabled=True,
            body="",
            description="",
            extra_meta={},
            errors=("提示词 Markdown 内容不能为空",),
            warnings=(),
            body_chars=0,
        )

    raw_bytes = len(raw_markdown.encode("utf-8"))
    if raw_bytes > MAX_PROMPT_FILE_BYTES:
        return PromptMarkdownValidation(
            ok=False,
            prompt_id="",
            title="",
            slot="custom",
            required=False,
            enabled=True,
            body="",
            description="",
            extra_meta={},
            errors=(
                f"提示词文件过大（当前 {raw_bytes} 字节，上限 {MAX_PROMPT_FILE_BYTES} 字节）",
            ),
            warnings=(),
            body_chars=0,
        )

    errors: list[str] = []
    warnings: list[str] = []

    dangerous_found = _DANGEROUS_HTML_TAG_RE.search(raw_markdown) is not None
    if dangerous_found:
        errors.append("提示词内容包含不安全的 HTML 标签（禁止 script/iframe/style/object/embed）")

    normalized = _normalize_newlines(raw_markdown.lstrip("\ufeff"))
    match = FRONTMATTER_RE.match(normalized)
    if match is None:
        if normalized.startswith("---"):
            errors.append("YAML Frontmatter 缺少有效的结束分隔符（---）")
        else:
            errors.append("缺少 YAML Frontmatter（需在文件开头以 --- 包裹头部元数据）")
        fallback_body = normalized.strip()
        return PromptMarkdownValidation(
            ok=False,
            prompt_id="",
            title="",
            slot="custom",
            required=False,
            enabled=True,
            body=fallback_body,
            description="",
            extra_meta={},
            errors=tuple(errors),
            warnings=tuple(warnings),
            body_chars=len(fallback_body),
        )

    raw_yaml = match.group(1) or ""
    body = normalized[match.end() :].strip()
    body_chars = len(body)

    if not raw_yaml.strip():
        errors.append("YAML Frontmatter 不能为空")
        return PromptMarkdownValidation(
            ok=False,
            prompt_id="",
            title="",
            slot="custom",
            required=False,
            enabled=True,
            body=body,
            description="",
            extra_meta={},
            errors=tuple(errors),
            warnings=tuple(warnings),
            body_chars=body_chars,
        )

    try:
        meta = _parse_frontmatter_yaml(raw_yaml)
    except ValueError as exc:
        errors.append(str(exc))
        return PromptMarkdownValidation(
            ok=False,
            prompt_id="",
            title="",
            slot="custom",
            required=False,
            enabled=True,
            body=body,
            description="",
            extra_meta={},
            errors=tuple(errors),
            warnings=tuple(warnings),
            body_chars=body_chars,
        )

    raw_id = meta.get("id")
    prompt_id = ""
    if not isinstance(raw_id, str) or not raw_id.strip():
        errors.append("YAML Frontmatter 缺少有效的 id 字段")
    else:
        prompt_id = raw_id.strip()
        if not _PROMPT_ID_RE.match(prompt_id):
            errors.append(
                "提示词 id 格式无效（仅允许 2–48 位小写字母、数字、下划线或连字符，且需以字母或数字开头）"
            )

    if expected_prompt_id is not None:
        expected_clean = str(expected_prompt_id).strip()
        if expected_clean and prompt_id and prompt_id != expected_clean:
            errors.append(
                f"提示词 id（{prompt_id}）与目标提示词 id（{expected_clean}）不一致"
            )

    existing_set = {str(item).strip() for item in existing_ids if str(item).strip()}
    if prompt_id and not allow_overwrite and prompt_id in existing_set:
        errors.append(f"提示词 id 已存在：{prompt_id}")

    raw_title = meta.get("title")
    title = ""
    if not isinstance(raw_title, str) or not raw_title.strip():
        errors.append("YAML Frontmatter 缺少有效的 title 字段")
    else:
        title = raw_title.strip()
        if len(title) > 120:
            errors.append("提示词标题 title 过长（上限 120 字符）")

    raw_description = meta.get("description")
    description = ""
    if raw_description is None:
        description = ""
    elif isinstance(raw_description, str):
        description = raw_description.strip()
        if len(description) > 500:
            errors.append("提示词说明 description 过长（上限 500 字符）")
    else:
        errors.append("YAML Frontmatter 字段 description 必须为字符串")

    is_system = prompt_id in REQUIRED_SYSTEM_PROMPT_IDS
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
        slot = prompt_id
        required = True
        if parsed_slot and parsed_slot != prompt_id:
            warnings.append(f"系统提示词 slot 已强制归位为 {prompt_id}")
        if raw_required is not None and not parsed_required:
            warnings.append("系统必需提示词已强制标记为 required: true")
        if not enabled:
            errors.append("系统必需提示词不可停用")
    else:
        required = False
        if raw_required is not None and parsed_required:
            warnings.append("自定义提示词不可标记为系统必需，已自动设为 required: false")
        if not parsed_slot:
            slot = "custom"
        elif parsed_slot in REQUIRED_SYSTEM_PROMPT_IDS:
            errors.append(f"自定义提示词不可占用系统必需槽位：{parsed_slot}")
            slot = "custom"
        else:
            slot = parsed_slot

    if not body:
        errors.append("提示词正文不能为空")
    elif body_chars > MAX_PROMPT_BODY_CHARS:
        errors.append(
            f"提示词正文过长（当前 {body_chars} 字符，上限 {MAX_PROMPT_BODY_CHARS} 字符）"
        )

    extra_meta = _extract_extra_meta(meta)

    if is_system:
        _validate_system_prompt_constraints(
            prompt_id=prompt_id,
            body=body,
            extra_meta=extra_meta,
            errors=errors,
        )

    if not dangerous_found and (
        any(_contains_dangerous_html(value) for value in (title, description, body, slot))
        or _contains_dangerous_html(extra_meta)
    ):
        errors.append("提示词内容包含不安全的 HTML 标签（禁止 script/iframe/style/object/embed）")

    return PromptMarkdownValidation(
        ok=not errors,
        prompt_id=prompt_id,
        title=title,
        slot=slot,
        required=required,
        enabled=enabled,
        body=body,
        description=description,
        extra_meta=extra_meta,
        errors=tuple(errors),
        warnings=tuple(warnings),
        body_chars=body_chars,
    )
