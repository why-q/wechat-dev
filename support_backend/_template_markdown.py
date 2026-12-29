"""Static data and helpers for templates."""

from __future__ import annotations

from collections.abc import Iterable
import json
from .shared import FRONTMATTER_RE
from ._template_specs import (
    MAX_TEMPLATE_FILE_BYTES,
    REQUIRED_SYSTEM_TEMPLATE_IDS,
    TemplateMarkdownValidation,
    _DANGEROUS_HTML_TAG_RE,
    _TEMPLATE_ID_RE,
    template_body_byte_limit,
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
    if stripped[0] in {"[", "{"}:
        raise ValueError("unsupported inline collection syntax in frontmatter")
    return stripped

def _fallback_parse_yaml_mapping(raw_yaml: str) -> dict[str, object]:
    """Minimal safe parser for flat YAML frontmatter when PyYAML is unavailable."""
    parsed: dict[str, object] = {}
    for raw_line in raw_yaml.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if ":" not in raw_line:
            raise ValueError(f"invalid YAML mapping line: {stripped[:40]}")
        key, value = raw_line.split(":", 1)
        clean_key = key.strip()
        if not clean_key:
            raise ValueError("empty YAML mapping key")
        parsed[clean_key] = _fallback_parse_scalar(value)
    return parsed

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

def render_template_markdown(
    *,
    template_id: str,
    title: str,
    body: str,
    slot: str = "custom",
    required: bool = False,
    enabled: bool = True,
    description: str = "",
) -> str:
    """Render a fixed-reply template Markdown file with JSON-quoted YAML frontmatter."""
    clean_id = str(template_id).strip()
    clean_title = str(title).strip()
    is_system = clean_id in REQUIRED_SYSTEM_TEMPLATE_IDS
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
        "---",
    ]
    frontmatter = "\n".join(lines)
    if clean_body:
        return f"{frontmatter}\n{clean_body}\n"
    return f"{frontmatter}\n"

def validate_template_markdown(
    raw_markdown: str,
    *,
    expected_template_id: str | None = None,
    existing_ids: Iterable[str] = (),
    allow_overwrite: bool = False,
) -> TemplateMarkdownValidation:
    """Validate raw Markdown for a system or custom fixed-reply template."""
    if not isinstance(raw_markdown, str) or not raw_markdown.strip():
        return TemplateMarkdownValidation(
            ok=False,
            template_id="",
            title="",
            slot="custom",
            required=False,
            enabled=True,
            body="",
            description="",
            errors=("模板 Markdown 内容不能为空",),
            warnings=(),
            body_utf8_bytes=0,
        )

    raw_bytes = len(raw_markdown.encode("utf-8"))
    if raw_bytes > MAX_TEMPLATE_FILE_BYTES:
        return TemplateMarkdownValidation(
            ok=False,
            template_id="",
            title="",
            slot="custom",
            required=False,
            enabled=True,
            body="",
            description="",
            errors=(
                f"模板文件过大（当前 {raw_bytes} 字节，上限 {MAX_TEMPLATE_FILE_BYTES} 字节）",
            ),
            warnings=(),
            body_utf8_bytes=0,
        )

    errors: list[str] = []
    warnings: list[str] = []

    dangerous_found = _DANGEROUS_HTML_TAG_RE.search(raw_markdown) is not None
    if dangerous_found:
        errors.append("模板内容包含不安全的 HTML 标签（禁止 script/iframe/style/object/embed）")

    normalized = _normalize_newlines(raw_markdown.lstrip("\ufeff"))
    match = FRONTMATTER_RE.match(normalized)
    if match is None:
        if normalized.startswith("---"):
            errors.append("YAML Frontmatter 缺少有效的结束分隔符（---）")
        else:
            errors.append("缺少 YAML Frontmatter（需在文件开头以 --- 包裹头部元数据）")
        fallback_body = normalized.strip()
        return TemplateMarkdownValidation(
            ok=False,
            template_id="",
            title="",
            slot="custom",
            required=False,
            enabled=True,
            body=fallback_body,
            description="",
            errors=tuple(errors),
            warnings=tuple(warnings),
            body_utf8_bytes=len(fallback_body.encode("utf-8")),
        )

    raw_yaml = match.group(1) or ""
    body = normalized[match.end() :].strip()
    body_utf8_bytes = len(body.encode("utf-8"))

    if not raw_yaml.strip():
        errors.append("YAML Frontmatter 不能为空")
        return TemplateMarkdownValidation(
            ok=False,
            template_id="",
            title="",
            slot="custom",
            required=False,
            enabled=True,
            body=body,
            description="",
            errors=tuple(errors),
            warnings=tuple(warnings),
            body_utf8_bytes=body_utf8_bytes,
        )

    try:
        meta = _parse_frontmatter_yaml(raw_yaml)
    except ValueError as exc:
        errors.append(str(exc))
        return TemplateMarkdownValidation(
            ok=False,
            template_id="",
            title="",
            slot="custom",
            required=False,
            enabled=True,
            body=body,
            description="",
            errors=tuple(errors),
            warnings=tuple(warnings),
            body_utf8_bytes=body_utf8_bytes,
        )

    raw_id = meta.get("id")
    template_id = ""
    if not isinstance(raw_id, str) or not raw_id.strip():
        errors.append("YAML Frontmatter 缺少有效的 id 字段")
    else:
        template_id = raw_id.strip()
        if not _TEMPLATE_ID_RE.match(template_id):
            errors.append(
                "模板 id 格式无效（仅允许 2–48 位小写字母、数字、下划线或连字符，且需以字母或数字开头）"
            )

    if expected_template_id is not None:
        expected_clean = str(expected_template_id).strip()
        if expected_clean and template_id and template_id != expected_clean:
            errors.append(
                f"模板 id（{template_id}）与目标模板 id（{expected_clean}）不一致"
            )

    existing_set = {str(item).strip() for item in existing_ids if str(item).strip()}
    if template_id and not allow_overwrite and template_id in existing_set:
        errors.append(f"模板 id 已存在：{template_id}")

    raw_title = meta.get("title")
    title = ""
    if not isinstance(raw_title, str) or not raw_title.strip():
        errors.append("YAML Frontmatter 缺少有效的 title 字段")
    else:
        title = raw_title.strip()
        if len(title) > 120:
            errors.append("模板标题 title 过长（上限 120 字符）")

    raw_description = meta.get("description")
    description = ""
    if raw_description is None:
        description = ""
    elif isinstance(raw_description, str):
        description = raw_description.strip()
        if len(description) > 500:
            errors.append("模板说明 description 过长（上限 500 字符）")
    else:
        errors.append("YAML Frontmatter 字段 description 必须为字符串")

    is_system = template_id in REQUIRED_SYSTEM_TEMPLATE_IDS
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
        slot = template_id
        required = True
        if parsed_slot and parsed_slot != template_id:
            warnings.append(f"系统模板 slot 已强制归位为 {template_id}")
        if raw_required is not None and not parsed_required:
            warnings.append("系统必需固定模板已强制标记为 required: true")
        if not enabled:
            errors.append("系统必需固定模板不可停用")
    else:
        required = False
        if raw_required is not None and parsed_required:
            warnings.append("自定义模板不可标记为系统必需，已自动设为 required: false")
        if not parsed_slot:
            slot = "custom"
        elif parsed_slot in REQUIRED_SYSTEM_TEMPLATE_IDS:
            errors.append(f"自定义模板不可占用系统必需槽位：{parsed_slot}")
            slot = "custom"
        else:
            slot = parsed_slot

    if not body:
        errors.append("模板正文不能为空")
    else:
        body_limit = template_body_byte_limit(template_id)
        if body_utf8_bytes > body_limit:
            errors.append(
                f"模板正文超出上限（当前 {body_utf8_bytes} 字节，上限 {body_limit} UTF-8 字节）"
            )

    if not dangerous_found and any(
        _DANGEROUS_HTML_TAG_RE.search(field) is not None
        for field in (title, description, body, slot)
    ):
        errors.append("模板内容包含不安全的 HTML 标签（禁止 script/iframe/style/object/embed）")

    return TemplateMarkdownValidation(
        ok=not errors,
        template_id=template_id,
        title=title,
        slot=slot,
        required=required,
        enabled=enabled,
        body=body,
        description=description,
        errors=tuple(errors),
        warnings=tuple(warnings),
        body_utf8_bytes=body_utf8_bytes,
    )
