from __future__ import annotations

from dataclasses import replace as dataclass_replace
import json
import os
from pathlib import Path
from .assets_migration import resolve_active_corpus_dirs
from .filter_rules import (
    FilterRuleCatalog,
    render_filter_rule_markdown,
)
from .policies import (
    PolicyCatalog,
    render_policy_markdown,
)
from .preset_workflow import deterministic_preset_guardrails
from .presets import PresetCatalog
from .prompts import render_prompt_markdown
from .shared import atomic_write_text
from .templates import render_template_markdown
from .dashboard_rag_constants import (
    _DANGEROUS_HTML_RE,
    _MD_LINK_RE,
    _UNSAFE_AUTOLINK_RE,
)
from .dashboard_rag_inventory import (
    _filter_supported_kwargs,
)
from .dashboard_rag_preset_validation import (
    PresetMarkdownValidation,
    validate_preset_markdown,
)
from .dashboard_rag_staged_validation import (
    StagedMarkdownValidation,
    _read_editor_markdown,
    validate_staged_markdown,
)

def _is_safe_corpus_filename(filename: str) -> bool:
    clean = str(filename or "").strip()
    if (
        not clean
        or "/" in clean
        or "\\" in clean
        or ".." in clean
        or clean.startswith(".")
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in clean)
        or not clean.lower().endswith(".md")
    ):
        return False
    stem = clean[:-3]
    return stem.startswith(("0.", "9.")) and bool(stem[2:].strip())
def read_corpus_markdown_file(
    corpus_dir: Path,
    dynamic_corpus_dir: Path | None,
    filename: str,
) -> tuple[str, str, bool] | None:
    """Safely read a `0.*.md` or `9.*.md` corpus document from active corpus directories."""
    clean_name = str(filename or "").strip()
    if not _is_safe_corpus_filename(clean_name):
        return None
    eff_corpus_dir, eff_dynamic_corpus_dir = resolve_active_corpus_dirs(
        Path(corpus_dir),
        dynamic_corpus_dir,
    )
    corpus_seeded = dynamic_corpus_dir is not None and eff_dynamic_corpus_dir is None

    candidates: list[tuple[Path, bool]] = []
    if eff_dynamic_corpus_dir is not None:
        candidates.append((Path(eff_dynamic_corpus_dir), True))
    candidates.append((Path(eff_corpus_dir), corpus_seeded))

    for directory, is_dyn in candidates:
        if not directory.is_dir():
            continue
        root = directory.resolve()
        raw_target = root / clean_name
        if raw_target.is_symlink():
            continue
        try:
            resolved = raw_target.resolve()
        except OSError:
            continue
        if resolved.parent != root or not resolved.is_file():
            continue
        try:
            content = _read_editor_markdown(resolved)
        except (OSError, UnicodeDecodeError):
            return None
        return resolved.name, content, is_dyn
    return None
def validate_corpus_markdown(
    raw_markdown: str,
    *,
    filename: str = "",
    prefix: str = "",
) -> StagedMarkdownValidation:
    """Validate `0.` / `9.` corpus Markdown (frontmatter, body, dangerous HTML, safe filename)."""
    base = validate_staged_markdown(raw_markdown, filename=filename)
    errors = list(base.errors)
    warnings = list(base.warnings)

    clean_name = str(filename or "").strip()
    clean_prefix = str(prefix or "").strip()
    if clean_prefix in {"0", "0."}:
        norm_prefix = "0."
    elif clean_prefix in {"9", "9."}:
        norm_prefix = "9."
    else:
        norm_prefix = ""

    if clean_name:
        if not _is_safe_corpus_filename(clean_name):
            errors.append("文件名不合法，须以 0. 或 9. 开头、以 .md 结尾且不含路径分隔符。")
        elif norm_prefix and not clean_name.startswith(norm_prefix):
            errors.append(f"文件名（{clean_name}）须以所选前缀 {norm_prefix} 开头。")

    normalized = base.normalized_markdown
    if _DANGEROUS_HTML_RE.search(normalized):
        errors.append("文档包含禁止的原始 HTML 标签（script / iframe / style / object / embed）。")
    if _UNSAFE_AUTOLINK_RE.search(normalized):
        errors.append("文档包含不安全的链接协议（禁止 javascript: / data: / vbscript:）。")
    for link_match in _MD_LINK_RE.finditer(normalized):
        target = link_match.group(3).strip().strip("<>").strip()
        lower_target = "".join(ch for ch in target.lower() if ord(ch) > 0x20)
        if lower_target.startswith(("javascript:", "data:", "vbscript:")):
            errors.append("文档包含不安全的 Markdown 链接协议（禁止 javascript: / data: / vbscript:）。")
            break

    return dataclass_replace(
        base,
        ok=len(errors) == 0,
        errors=tuple(errors),
        warnings=tuple(warnings),
    )
def default_corpus_starter_markdown(
    prefix: str,
    *,
    default_source_url: str = "https://www.lib.stu.edu.cn/",
) -> str:
    clean = "9." if str(prefix or "").strip().startswith("9") else "0."
    if clean == "9.":
        return (
            "---\n"
            'title: "新背景参考资料"\n'
            'source: ""\n'
            "---\n\n"
            "## 背景概述\n\n"
            "请在此填写供馆员查阅的背景参考资料（9.* 文档不会进入向量检索）。\n"
        )
    safe_url = str(default_source_url or "").strip() or "https://www.lib.stu.edu.cn/"
    return (
        "---\n"
        'title: "新向量检索文档"\n'
        f"source: {json.dumps(safe_url, ensure_ascii=False)}\n"
        "---\n\n"
        "## 业务说明\n\n"
        "请在此编写规范的图书馆业务说明，保存后将自动触发后台向量索引重建与热重载。\n"
    )
def validate_preset_for_create_or_import(
    raw_markdown: str,
    *,
    catalog: PresetCatalog | None = None,
    allow_existing_id: bool = False,
    policy_catalog: PolicyCatalog | None = None,
) -> PresetMarkdownValidation:
    """Validate a new or directly imported `1.` preset card with deterministic guardrails and 1800 B cap."""
    base = validate_preset_markdown(
        raw_markdown,
        expected_preset_id="",
        catalog=None,
        policy_catalog=policy_catalog,
    )
    errors = list(base.errors)
    warnings = list(base.warnings)

    effective_catalog = catalog if catalog is not None else PresetCatalog([])
    if base.preset_id:
        existing = effective_catalog.get_by_id(base.preset_id)
        if existing is not None and not allow_existing_id:
            mode = "create"
            target_id = ""
        elif existing is not None and allow_existing_id:
            mode = "merge"
            target_id = base.preset_id
        else:
            mode = "create"
            target_id = ""
        guardrail_kwargs = _filter_supported_kwargs(
            deterministic_preset_guardrails,
            {"policy_catalog": policy_catalog},
        )
        guardrail_reasons = deterministic_preset_guardrails(
            mode=mode,
            target_preset_id=target_id,
            preset_id=base.preset_id,
            title=base.title,
            aliases=base.aliases,
            applicability=base.applicability,
            body=base.body,
            catalog=effective_catalog,
            **guardrail_kwargs,
        )
        for reason in guardrail_reasons:
            if reason not in errors:
                errors.append(reason)

    return dataclass_replace(
        base,
        ok=len(errors) == 0,
        errors=tuple(errors),
        warnings=tuple(warnings),
    )
def default_preset_starter_markdown() -> str:
    return (
        "---\n"
        'id: "preset_custom_topic"\n'
        'title: "示例业务咨询"\n'
        "aliases:\n"
        '  - "示例问题"\n'
        'applicability: "仅适用于读者询问该项业务的常规公开规则说明，不适用于个人账号异常排障"\n'
        "---\n"
        "请在此编写标准回复正文（控制在 1800 UTF-8 字节以内，不含个人隐私信息）。\n"
    )
def default_template_starter_markdown() -> str:
    return render_template_markdown(
        template_id="custom_notice",
        title="自定义固定模板",
        slot="custom",
        required=False,
        enabled=True,
        description="用于特定场景的自定义固定回复文案",
        body="您好！请在此填写自定义固定回复正文（控制在 1800 UTF-8 字节以内）。",
    )
def default_filter_rule_starter_markdown() -> str:
    return render_filter_rule_markdown(
        rule_id="custom_filter_rule",
        title="自定义过滤规则",
        category="invalid",
        reason="custom_filter_rule",
        priority=60,
        enabled=True,
        exact_tokens=(),
        patterns=(r"^示例测试词[！!]?$",),
        exclude_patterns=(),
        notes="请在此补充规则用途与维护说明（禁止使用 .* / .+ 或嵌套量词）。",
    )
def default_prompt_starter_markdown() -> str:
    return render_prompt_markdown(
        prompt_id="custom_prompt_helper",
        title="自定义 LLM 提示词",
        slot="custom",
        required=False,
        enabled=True,
        description="用于扩展业务的自定义 LLM 系统提示词",
        body="你是高校图书馆智能客服助手，请严格依据馆内公开规则与事实用简洁中文回答读者问题。",
    )
def default_policy_starter_markdown() -> str:
    return render_policy_markdown(
        policy_id="custom_policy_rule",
        title="自定义策略配置",
        slot="custom",
        required=False,
        enabled=True,
        description="自定义规则与正则配置",
        config={"patterns": [r"^示例匹配词$"]},
        notes="请在此补充自定义策略用途与变更说明（所有 *_patterns 正则均会执行 ReDoS 安全校验）。",
    )
def ensure_filters_dir_initialized(
    filters_dir: Path,
    *,
    seed_assets_dir: Path | None = None,
) -> None:
    """Materialize default filter rules on first write if `filters_dir` has never been created."""
    dir_path = Path(filters_dir)
    if dir_path.exists():
        return
    dir_path.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(dir_path, 0o700)
    except OSError:
        pass

    seed_filters = (Path(seed_assets_dir) / "filters") if seed_assets_dir is not None else None
    copied_any = False
    if seed_filters is not None and seed_filters.is_dir():
        for src in sorted(seed_filters.glob("*.md")):
            if src.is_symlink() or not src.is_file():
                continue
            try:
                content = src.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            atomic_write_text(dir_path / src.name, content, mode=0o600, dir_mode=0o700)
            copied_any = True

    if not copied_any:
        for doc in FilterRuleCatalog.default().rules:
            atomic_write_text(
                dir_path / f"{doc.rule_id}.md",
                doc.raw_markdown or render_filter_rule_markdown(doc),
                mode=0o600,
                dir_mode=0o700,
            )
