from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
import re
from .assets_migration import resolve_active_presets_dirs
from .policies import PolicyCatalog
from .preset_workflow import preset_pii_and_oneoff_guardrails
from .presets import (
    PresetCatalog,
    PresetDocument,
    _fallback_parse_yaml_mapping,
    normalize_alias_text,
    render_preset_markdown,
)
from .shared import FRONTMATTER_RE
from .dashboard_rag_constants import (
    MAX_PRESET_FILE_BYTES,
    _DANGEROUS_HTML_RE,
    _FENCE_LINE_RE,
    _HEADING_NO_SPACE_RE,
    _HEADING_TOO_DEEP_RE,
    _MAX_PRESET_WECHAT_BYTES,
    _MD_LINK_RE,
    _PRESET_ID_RE,
    _TABLE_SEP_CELL_RE,
    _THEMATIC_BREAK_ASTERISK_RE,
    _UNSAFE_AUTOLINK_RE,
    _yaml,
)
from .dashboard_rag_inventory import (
    _load_presets_safely,
)

@dataclass(frozen=True)
class PresetMarkdownValidation:
    """Deterministic format validation result for an edited `1.` fixed-answer preset card."""

    ok: bool
    errors: tuple[str, ...]
    warnings: tuple[str, ...]
    preset_id: str
    title: str
    aliases: tuple[str, ...]
    applicability: str
    body: str
    char_count: int
    body_bytes: int
    byte_size: int
def _strip_inline_code_and_check_backticks(line: str) -> tuple[str, bool]:
    """Strip balanced CommonMark inline code spans on a line and report unclosed backticks."""
    out: list[str] = []
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if ch == "\\" and i + 1 < n and line[i + 1] == "`":
            out.append("  ")
            i += 2
            continue
        if ch == "`":
            run = 1
            while i + run < n and line[i + run] == "`":
                run += 1
            j = i + run
            found_close = -1
            while j < n:
                if line[j] == "`":
                    close_run = 1
                    while j + close_run < n and line[j + close_run] == "`":
                        close_run += 1
                    if close_run == run:
                        found_close = j + close_run
                        break
                    j += close_run
                else:
                    j += 1
            if found_close == -1:
                return "".join(out), True
            out.append(" ")
            i = found_close
            continue
        out.append(ch)
        i += 1
    return "".join(out), False
def _split_markdown_table_cells(line: str, *, allow_single: bool = False) -> list[str] | None:
    stripped = line.strip()
    if "|" not in stripped:
        return None
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|") and not stripped.endswith("\\|"):
        stripped = stripped[:-1]
    cells = re.split(r"(?<!\\)\|", stripped)
    if not allow_single and len(cells) < 2:
        return None
    return [cell.strip() for cell in cells]
def _is_table_separator_row(cells: Sequence[str]) -> bool:
    return bool(cells) and all(bool(_TABLE_SEP_CELL_RE.match(cell)) for cell in cells)
def read_preset_markdown_by_id(
    corpus_dir: Path | None,
    dynamic_presets_dir: Path | None,
    preset_id: str,
) -> tuple[PresetDocument, str, PresetCatalog] | None:
    """Safely load a `1.` preset card and its current raw Markdown by `preset_id`."""
    clean_id = str(preset_id or "").strip()
    if not clean_id or not _PRESET_ID_RE.match(clean_id):
        return None
    eff_static, eff_dynamic = resolve_active_presets_dirs(corpus_dir, dynamic_presets_dir)
    catalog, _ = _load_presets_safely(eff_static, eff_dynamic)
    preset = catalog.get_by_id(clean_id)
    if preset is None:
        return None
    raw_text = ""
    if preset.source_path is not None and preset.source_path.is_file():
        try:
            raw_text = preset.source_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            raw_text = ""
    if not raw_text:
        raw_text = render_preset_markdown(
            preset_id=preset.preset_id,
            title=preset.title,
            aliases=preset.aliases,
            applicability=preset.applicability,
            body=preset.body,
        )
    return preset, raw_text, catalog
def validate_preset_markdown(
    raw_markdown: str,
    *,
    expected_preset_id: str,
    catalog: PresetCatalog | None = None,
    policy_catalog: PolicyCatalog | None = None,
) -> PresetMarkdownValidation:
    """Strictly validate YAML frontmatter, preset schema, alias uniqueness, and Markdown syntax."""
    normalized = str(raw_markdown or "").lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    errors: list[str] = []
    warnings: list[str] = []

    if "\x00" in normalized:
        errors.append("文档包含非法空字符（NUL）。")
    if not normalized.strip():
        errors.append("卡片内容不能为空。")

    encoded_bytes = normalized.encode("utf-8")
    byte_size = len(encoded_bytes)
    if byte_size > MAX_PRESET_FILE_BYTES:
        errors.append(f"卡片文件超过 64 KiB 大小上限（当前 {byte_size:,} 字节）。")

    preset_id = ""
    title = ""
    aliases: list[str] = []
    applicability = ""
    body = ""

    if normalized.strip():
        first_line = normalized.split("\n", 1)[0].strip()
        if first_line != "---":
            errors.append("缺少 YAML Frontmatter 头部（文档首行须以 --- 开头并包含 id、title、aliases 字段）。")
            body = normalized.strip()
        else:
            fm_match = FRONTMATTER_RE.match(normalized)
            if fm_match is None:
                errors.append("YAML Frontmatter 缺少结束分隔线 ---。")
                body = ""
            else:
                raw_yaml = fm_match.group(1) or ""
                body = normalized[fm_match.end() :].strip()
                parsed_yaml: object = None
                yaml_ok = True
                if _yaml is not None:
                    try:
                        parsed_yaml = _yaml.safe_load(raw_yaml)
                    except _yaml.YAMLError as exc:
                        yaml_ok = False
                        mark = getattr(exc, "problem_mark", None)
                        if mark is not None:
                            errors.append(
                                f"YAML Frontmatter 语法错误（第 {mark.line + 2} 行第 {mark.column + 1} 列）。"
                            )
                        else:
                            errors.append("YAML Frontmatter 语法错误，请检查键值与缩进格式。")
                else:
                    parsed_yaml = _fallback_parse_yaml_mapping(raw_yaml)

                if yaml_ok:
                    if not isinstance(parsed_yaml, dict):
                        errors.append("YAML Frontmatter 必须是键值对映射（key: value）。")
                    else:
                        raw_id = parsed_yaml.get("id")
                        preset_id = str(raw_id).strip() if isinstance(raw_id, str) else ""
                        if not preset_id:
                            errors.append("YAML Frontmatter 缺少必填的字符串字段 id。")
                        elif not _PRESET_ID_RE.match(preset_id):
                            errors.append("Frontmatter 中的 id 格式非法（仅允许 3–64 位字母、数字、下划线或连字符）。")
                        elif expected_preset_id and preset_id != expected_preset_id:
                            errors.append(
                                f"Frontmatter 中的 id（{preset_id}）须与当前卡片 ID（{expected_preset_id}）保持一致，不允许篡改卡片 ID。"
                            )

                        raw_title = parsed_yaml.get("title")
                        if not isinstance(raw_title, str) or not raw_title.strip():
                            errors.append("YAML Frontmatter 缺少非空字符串字段 title。")
                        else:
                            title = raw_title.strip()
                            if "\n" in title:
                                errors.append("Frontmatter 中的 title 必须为单行文本。")
                            elif len(title) < 2 or len(title) > 80:
                                errors.append("Frontmatter 中的 title 长度需在 2–80 个字符之间。")

                        raw_aliases = parsed_yaml.get("aliases")
                        if raw_aliases is None:
                            errors.append("YAML Frontmatter 缺少 aliases 列表字段（至少写为 aliases: []）。")
                        elif not isinstance(raw_aliases, list):
                            errors.append("Frontmatter 中的 aliases 字段必须是 YAML 列表。")
                        else:
                            other_alias_owner: dict[str, PresetDocument] = {}
                            if catalog is not None:
                                for existing in catalog.presets:
                                    if existing.preset_id == expected_preset_id:
                                        continue
                                    for ex_alias in existing.aliases:
                                        norm_ex = normalize_alias_text(ex_alias)
                                        if norm_ex:
                                            other_alias_owner[norm_ex] = existing

                            seen_norm: set[str] = set()
                            invalid_alias_found = False
                            for item in raw_aliases:
                                if isinstance(item, bool) or not isinstance(item, (str, int, float)):
                                    invalid_alias_found = True
                                    continue
                                text = str(item).strip()
                                if not text or "\n" in text:
                                    invalid_alias_found = True
                                    continue
                                norm_key = normalize_alias_text(text)
                                if not norm_key:
                                    invalid_alias_found = True
                                    continue
                                if norm_key in seen_norm:
                                    warnings.append(f"aliases 中存在归一化重复项「{text}」，保存时将自动去重。")
                                    continue
                                collision = other_alias_owner.get(norm_key)
                                if collision is not None:
                                    errors.append(
                                        f"触发别名「{text}」与另一张卡片「{collision.title}」（{collision.preset_id}）冲突，请修改。"
                                    )
                                    continue
                                seen_norm.add(norm_key)
                                aliases.append(text)
                            if invalid_alias_found:
                                errors.append("Frontmatter 中的 aliases 列表包含空白、换行或非字符串条目。")
                            if not aliases and not invalid_alias_found:
                                warnings.append("aliases 为空：卡片无法通过精确别名直返，仅能依靠决策路由匹配。")

                        raw_app = parsed_yaml.get("applicability")
                        if raw_app is None:
                            applicability = ""
                            warnings.append("未填写 applicability 适用边界说明，建议补充以防决策路由误触发。")
                        elif not isinstance(raw_app, str):
                            errors.append("Frontmatter 中的 applicability 字段必须是字符串。")
                        else:
                            applicability = " ".join(raw_app.split())
                            if not applicability:
                                warnings.append("applicability 适用边界为空，建议补充。")

    if normalized.strip() and len(body.strip()) < 2:
        errors.append("Markdown 正文为空或过短（至少 2 个字符），请补充完整回复内容。")

    if body:
        body_lines = body.splitlines()
        open_fence_char = ""
        open_fence_len = 0
        open_fence_line = 0
        heading_no_space_lines: list[int] = []
        heading_too_deep_lines: list[int] = []
        unclosed_backtick_lines: list[int] = []
        unbalanced_bold_lines: list[int] = []
        broken_link_lines: list[int] = []
        unsafe_link_lines: list[int] = []
        dangerous_html_lines: list[int] = []
        table_mismatch_lines: list[int] = []
        image_count = 0

        non_fence_lines: list[tuple[int, str]] = []
        for idx, line in enumerate(body_lines, start=1):
            fence_match = _FENCE_LINE_RE.match(line)
            if fence_match is not None:
                marker = fence_match.group(1)
                rest = fence_match.group(2).strip()
                if not open_fence_char:
                    open_fence_char = marker[0]
                    open_fence_len = len(marker)
                    open_fence_line = idx
                    continue
                if marker[0] == open_fence_char and len(marker) >= open_fence_len and not rest:
                    open_fence_char = ""
                    open_fence_len = 0
                    open_fence_line = 0
                    continue
            if open_fence_char:
                continue

            non_fence_lines.append((idx, line))

            if _HEADING_TOO_DEEP_RE.match(line):
                heading_too_deep_lines.append(idx)
            elif _HEADING_NO_SPACE_RE.match(line):
                heading_no_space_lines.append(idx)

            stripped_line, has_unclosed_bt = _strip_inline_code_and_check_backticks(line)
            if has_unclosed_bt:
                unclosed_backtick_lines.append(idx)

            if _DANGEROUS_HTML_RE.search(stripped_line):
                dangerous_html_lines.append(idx)

            # Check unbalanced bold (`**`) outside inline code, escaped asterisks, and `***` rules.
            if not _THEMATIC_BREAK_ASTERISK_RE.match(stripped_line):
                bold_probe = stripped_line.replace("\\*", "  ")
                if bold_probe.count("**") % 2 != 0:
                    unbalanced_bold_lines.append(idx)

            if _UNSAFE_AUTOLINK_RE.search(stripped_line):
                if idx not in unsafe_link_lines:
                    unsafe_link_lines.append(idx)

            for link_match in _MD_LINK_RE.finditer(stripped_line):
                is_img = bool(link_match.group(1))
                target = link_match.group(3).strip()
                if is_img:
                    image_count += 1
                if not target:
                    broken_link_lines.append(idx)
                else:
                    unwrapped = target.strip("<>").strip()
                    lower_target = "".join(ch for ch in unwrapped.lower() if ord(ch) > 0x20)
                    if lower_target.startswith(("javascript:", "data:", "vbscript:")):
                        if idx not in unsafe_link_lines:
                            unsafe_link_lines.append(idx)

        # Validate Markdown pipe-table column alignment across consecutive table blocks.
        i = 0
        while i + 1 < len(non_fence_lines):
            line_no, raw_line = non_fence_lines[i]
            next_no, next_line = non_fence_lines[i + 1]
            if next_no == line_no + 1:
                header_cells = _split_markdown_table_cells(raw_line)
                sep_cells = _split_markdown_table_cells(next_line)
                if header_cells is not None and sep_cells is not None and _is_table_separator_row(sep_cells):
                    expected_cols = len(header_cells)
                    if len(sep_cells) != expected_cols:
                        table_mismatch_lines.append(next_no)
                    j = i + 2
                    prev_no = next_no
                    while j < len(non_fence_lines) and non_fence_lines[j][0] == prev_no + 1:
                        row_no, row_line = non_fence_lines[j]
                        row_cells = _split_markdown_table_cells(row_line, allow_single=True)
                        if row_cells is None:
                            break
                        if len(row_cells) != expected_cols:
                            table_mismatch_lines.append(row_no)
                        prev_no = row_no
                        j += 1
                    i = j
                    continue
            i += 1

        def _fmt_lines(lines: Sequence[int]) -> str:
            shown = "、".join(str(n) for n in lines[:3])
            return f"{shown} 等" if len(lines) > 3 else shown

        if open_fence_char:
            errors.append(
                f"正文第 {open_fence_line} 行开始的代码块围栏（{open_fence_char * open_fence_len}）未闭合。"
            )
        if heading_too_deep_lines:
            errors.append(
                f"正文第 {_fmt_lines(heading_too_deep_lines)} 行标题层级超过 6 级（Markdown 仅支持 # 到 ######）。"
            )
        if heading_no_space_lines:
            errors.append(
                f"正文第 {_fmt_lines(heading_no_space_lines)} 行标题符号“#”后缺少空格，不符合标准 Markdown 标题语法。"
            )
        if unclosed_backtick_lines:
            errors.append(
                f"正文第 {_fmt_lines(unclosed_backtick_lines)} 行存在未闭合的行内代码反引号（`）。"
            )
        if unbalanced_bold_lines:
            errors.append(
                f"正文第 {_fmt_lines(unbalanced_bold_lines)} 行存在未闭合的加粗标记（**）。"
            )
        if broken_link_lines:
            errors.append(
                f"正文第 {_fmt_lines(broken_link_lines)} 行存在空目标的 Markdown 链接/图片语法（[]()）。"
            )
        if unsafe_link_lines:
            errors.append(
                f"正文第 {_fmt_lines(unsafe_link_lines)} 行包含不安全的链接协议（禁止 javascript: 或 data:）。"
            )
        if dangerous_html_lines:
            errors.append(
                f"正文第 {_fmt_lines(dangerous_html_lines)} 行包含禁止的原始 HTML 标签（如 <script>/<iframe>/<style>）。"
            )
        if table_mismatch_lines:
            errors.append(
                f"正文第 {_fmt_lines(table_mismatch_lines)} 行 Markdown 表格列数与表头不一致。"
            )
        if image_count > 0:
            warnings.append(
                f"正文包含 {image_count} 处 Markdown 图片语法，微信客服纯文本回复不会展示图片。"
            )

    body_bytes = len(body.encode("utf-8"))
    if body and body_bytes > _MAX_PRESET_WECHAT_BYTES:
        errors.append(
            f"回复正文超出微信客服单条消息上限（当前 {body_bytes:,} 字节，上限 {_MAX_PRESET_WECHAT_BYTES} UTF-8 字节）。"
        )

    if normalized.strip():
        guardrail_reasons = preset_pii_and_oneoff_guardrails(
            title=title,
            aliases=aliases,
            applicability=applicability,
            body=body,
            policy_catalog=policy_catalog,
        )
        for reason in guardrail_reasons:
            if reason not in errors:
                errors.append(reason)

    final_markdown = normalized if normalized.endswith("\n") else (normalized + "\n")
    return PresetMarkdownValidation(
        ok=len(errors) == 0,
        errors=tuple(errors),
        warnings=tuple(warnings),
        preset_id=preset_id or expected_preset_id,
        title=title,
        aliases=tuple(aliases),
        applicability=applicability,
        body=body,
        char_count=len(body),
        body_bytes=body_bytes,
        byte_size=len(final_markdown.encode("utf-8")),
    )
