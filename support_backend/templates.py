"""Dynamic Markdown catalog, validator, and atomic disk persistence for fixed reply templates."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re

from .shared import FRONTMATTER_RE, atomic_write_text

try:
    import yaml as _yaml
except ModuleNotFoundError:  # pragma: no cover - root venv without PyYAML
    _yaml = None


@dataclass(frozen=True, slots=True)
class SystemTemplateSpec:
    """Canonical specification for one required system fixed-reply template."""

    template_id: str
    title: str
    slot: str
    description: str
    default_body: str


SYSTEM_TEMPLATE_SPECS: tuple[SystemTemplateSpec, ...] = (
    SystemTemplateSpec(
        template_id="greeting",
        title="读者问候",
        slot="greeting",
        description="读者发送孤立问候词或决策模型判定问候时的直返欢迎语",
        default_body=(
            "您好！这里是汕头大学图书馆智能客服，请问有什么可以帮您？"
            "（支持咨询开闭馆时间、图书借还续借预约、电子资源及馆内服务等）"
        ),
    ),
    SystemTemplateSpec(
        template_id="vague_complaint",
        title="模糊抱怨引导",
        slot="vague_complaint",
        description="读者表达笼统不满但缺少具体信息时的引导回复",
        default_body=(
            "非常抱歉给您带来不好的体验！您目前的描述较简略，暂无法定位具体问题。\n"
            "欢迎补充具体情况（如所在校区/楼层、使用设备或报错现象），"
            "直接以「反馈：……」开头发送即可登记至服务台反馈看板，供馆员核查改进；"
            "如需人工核实处理，也可直接说明具体问题。"
        ),
    ),
    SystemTemplateSpec(
        template_id="unknown",
        title="超出服务范围",
        slot="unknown",
        description="问题超出图书馆服务范围时的引导与联系方式回复",
        default_body=(
            "抱歉，我目前仅支持解答汕头大学图书馆相关业务咨询（如开闭馆时间、图书借还续借预约、空间与电子资源使用等）。\n"
            "若您咨询的是馆内业务但暂未被识别，欢迎补充具体问题，或致电人工咨询：\n"
            "• 咨询台：0754-8650 3247（服务时间：8:15–11:45、14:30–17:00，节假日及寒暑假除外）\n"
            "• 桑浦山校区总服务台：0754-8650 2958\n"
            "• 东海岸校区服务台：0754-8650 2999"
        ),
    ),
    SystemTemplateSpec(
        template_id="emergency",
        title="紧急情况值班热线",
        slot="emergency",
        description="命中安全/医疗/人身被困紧急规则或路由时的立即回复热线",
        default_body=(
            "如您遇到紧急情况，请立即联系图书馆值班工作人员：\n"
            "• 桑浦山校区服务台：0754-8650 2958（校园网短号 882958）\n"
            "• 东海岸校区服务台：0754-8650 2999（校园网短号 882999）\n"
            "• 咨询台：0754-8650 3247（校园网短号 883247）\n"
            "• 图书馆办公室：0754-8650 2021（校园网短号 882021）\n"
            "若遇人身安全、医疗或火警等突发情况且服务台暂未接通或处于非开馆时段，"
            "请立即联系学校保卫处或拨打 110 / 119 / 120。"
        ),
    ),
    SystemTemplateSpec(
        template_id="feedback",
        title="意见反馈回执",
        slot="feedback",
        description="读者发送意见建议或表扬并登记反馈看板后的回执",
        default_body=(
            "感谢您的意见与反馈！我们已将您的留言记录到服务台反馈看板，供馆员跟进与改进参考。"
            "如需咨询具体馆藏或借阅问题，欢迎随时继续发送文字消息。"
        ),
    ),
    SystemTemplateSpec(
        template_id="fallback",
        title="人工兜底提示",
        slot="fallback",
        description="转人工待办或模型不可用时发给读者的兜底提示",
        default_body=(
            "抱歉，当前自动客服暂无法准确确认您的具体情况。我们已为您登记至馆员待办队列，"
            "工作人员将在图书馆公众号后台核实后为您回复。\n"
            "如需加急人工咨询，也可致电：\n"
            "• 咨询台：0754-8650 3247（服务时间：8:15–11:45、14:30–17:00，节假日及寒暑假除外）\n"
            "• 桑浦山校区总服务台：0754-8650 2958\n"
            "• 东海岸校区服务台：0754-8650 2999"
        ),
    ),
    SystemTemplateSpec(
        template_id="reopened_case_followup",
        title="工单重开回执",
        slot="reopened_case_followup",
        description="读者在已回复或已结案工单窗口内追问并重开工单时的提示",
        default_body=(
            "已收到您的补充，馆员会继续跟进。"
        ),
    ),
    SystemTemplateSpec(
        template_id="default_clarify",
        title="默认追问话术",
        slot="default_clarify",
        description="需要澄清但模型未生成有效追问句时的默认澄清问题",
        default_body=(
            "为了更准确地解答您的问题，方便补充一下具体情况吗（例如涉及哪个校区、具体业务名称或系统报错提示）？"
        ),
    ),
    SystemTemplateSpec(
        template_id="gray_enroll_added",
        title="灰度入组成功回执",
        slot="gray_enroll_added",
        description="读者首次发送灰度口令加入自动回复白名单时的回执",
        default_body=(
            "已将您加入图书馆 AI 客服自动回复灰度测试白名单！接下来您可以直接发送图书馆相关问题进行测试。"
        ),
    ),
    SystemTemplateSpec(
        template_id="gray_enroll_removed",
        title="退出灰度名单回执",
        slot="gray_enroll_removed",
        description="读者再次发送灰度口令退出自动回复白名单时的回执",
        default_body=(
            "您已退出图书馆 AI 客服自动回复测试白名单。再次发送相同口令即可重新加入。"
        ),
    ),
    SystemTemplateSpec(
        template_id="ai_disclosure",
        title="AI 答复提示",
        slot="ai_disclosure",
        description="附在 AI 答复末尾的提示，不用于固定回复",
        default_body="—— 以上答复由 AI 生成，仅供参考。如有错误或不合逻辑，请发送「反馈：具体问题」，将登记为读者反馈。需人工协助，请发送「人工」。",
    ),
)

SYSTEM_TEMPLATE_MAP: dict[str, SystemTemplateSpec] = {
    spec.template_id: spec for spec in SYSTEM_TEMPLATE_SPECS
}
REQUIRED_SYSTEM_TEMPLATE_IDS: frozenset[str] = frozenset(SYSTEM_TEMPLATE_MAP.keys())

MAX_TEMPLATE_BODY_BYTES = 1800
MAX_AI_DISCLOSURE_BODY_BYTES = 600
MAX_TEMPLATE_FILE_BYTES = 64 * 1024

def template_body_byte_limit(template_id: str) -> int:
    return MAX_AI_DISCLOSURE_BODY_BYTES if template_id == "ai_disclosure" else MAX_TEMPLATE_BODY_BYTES


_TEMPLATE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,47}$")
_DANGEROUS_HTML_TAG_RE = re.compile(
    r"<\s*/?\s*(?:script|iframe|style|object|embed)(?:[\s/>]|$)",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class TemplateDocument:
    """A single fixed-reply template loaded from Markdown or system default fallback."""

    template_id: str
    title: str
    slot: str
    required: bool
    enabled: bool
    body: str
    description: str
    source_path: Path | None
    is_custom: bool
    is_modified_from_default: bool
    raw_markdown: str


@dataclass(frozen=True, slots=True)
class TemplateLoadError:
    """Isolated load/validation error for a single template file on disk."""

    filename: str
    error: str


@dataclass(frozen=True, slots=True)
class TemplateMarkdownValidation:
    """Structured validation outcome for a fixed-reply template Markdown payload."""

    ok: bool
    template_id: str
    title: str
    slot: str
    required: bool
    enabled: bool
    body: str
    description: str
    errors: tuple[str, ...]
    warnings: tuple[str, ...]
    body_utf8_bytes: int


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

            # Older installations still have the receipt from before the keyword toggled membership.
            if validation.template_id == validation.slot == "gray_enroll_already":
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
