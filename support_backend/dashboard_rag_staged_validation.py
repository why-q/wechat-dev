from __future__ import annotations

from .dashboard_rag_types import RagChunkCard

from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
from .presets import _fallback_parse_yaml_mapping
from .shared import FRONTMATTER_RE
from .dashboard_rag_constants import (
    MAX_UPLOAD_FILE_BYTES,
    _FENCE_LINE_RE,
    _HEADING_NO_SPACE_RE,
    _INLINE_MD_IMAGE_RE,
    _yaml,
)
from .dashboard_rag_inventory import (
    _preview_chunks_for_markdown,
    _safe_http_url,
)

@dataclass(frozen=True)
class StagedMarkdownValidation:
    """Deterministic format validation result for an edited staged Markdown document."""

    ok: bool
    errors: tuple[str, ...]
    warnings: tuple[str, ...]
    title: str
    source: str
    author: str
    published: str
    char_count: int
    byte_size: int
    preview_chunks: tuple[RagChunkCard, ...]
    normalized_markdown: str
def _resolve_staged_file(staged_dir: Path, filename: str) -> Path | None:
    root = Path(staged_dir).resolve()
    if not root.is_dir():
        return None
    clean_name = str(filename or "").strip()
    if (
        not clean_name
        or "/" in clean_name
        or "\\" in clean_name
        or ".." in clean_name
        or clean_name.startswith(".")
        or not clean_name.lower().endswith(".md")
    ):
        return None
    target = root / clean_name
    if target.is_symlink() or not target.is_file():
        return None
    return target
class MarkdownEditConflictError(ValueError):
    """The saved document no longer matches the editor's snapshot."""
def markdown_edit_revision(content: str, *, is_dynamic: bool = False) -> str:
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    return f"dynamic:{digest}" if is_dynamic else digest
def _read_editor_markdown(path: Path) -> str:
    with path.open(encoding="utf-8", newline="") as stream:
        return stream.read()
def read_staged_markdown_file(staged_dir: Path, filename: str) -> tuple[str, str] | None:
    """Safely read a single staged `.md` file inside `staged_dir`."""
    target = _resolve_staged_file(staged_dir, filename)
    if target is None:
        return None
    try:
        content = _read_editor_markdown(target)
    except (OSError, UnicodeDecodeError):
        return None
    return target.name, content
def _stringify_meta_scalar(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        return ", ".join(_stringify_meta_scalar(item) for item in value if _stringify_meta_scalar(item))
    return str(value).strip()
def validate_staged_markdown(raw_markdown: str, *, filename: str = "") -> StagedMarkdownValidation:
    """Validate YAML frontmatter, Markdown syntax, size limits, and RAG chunkability."""
    normalized = str(raw_markdown or "").lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    errors: list[str] = []
    warnings: list[str] = []

    if "\x00" in normalized:
        errors.append("文档包含非法空字符（NUL）。")
    if not normalized.strip():
        errors.append("文档内容不能为空。")

    encoded_bytes = normalized.encode("utf-8")
    byte_size = len(encoded_bytes)
    if byte_size > MAX_UPLOAD_FILE_BYTES:
        errors.append(f"文档超过 512 KiB 大小上限（当前 {byte_size:,} 字节）。")

    meta: dict[str, object] = {}
    body = ""
    title = ""
    source = ""
    author = ""
    published = ""

    if normalized.strip():
        first_line = normalized.split("\n", 1)[0].strip()
        if first_line != "---":
            errors.append("缺少 YAML Frontmatter 头部（文档首行须以 --- 开头并包含 title 字段）。")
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
                        meta = parsed_yaml
                        title = _stringify_meta_scalar(meta.get("title"))
                        if not title:
                            errors.append("YAML Frontmatter 缺少非空的 title 字段。")
                        raw_source = _stringify_meta_scalar(meta.get("source"))
                        if raw_source:
                            safe_src = _safe_http_url(raw_source)
                            if not safe_src:
                                errors.append("Frontmatter 中的 source 字段不是合法的 http/https 链接。")
                            else:
                                source = safe_src
                        else:
                            warnings.append("未配置 source 原文链接（如需在问答引用中附带原文链接建议补充）。")

                        raw_aliases = meta.get("aliases")
                        if raw_aliases is not None:
                            if not isinstance(raw_aliases, list) or not all(
                                isinstance(item, (str, int, float)) and str(item).strip()
                                for item in raw_aliases
                            ):
                                errors.append("Frontmatter 中的 aliases 字段必须是非空字符串列表。")

                        author = _stringify_meta_scalar(meta.get("author"))
                        published = _stringify_meta_scalar(meta.get("published") or meta.get("created"))

    if normalized.strip() and not body:
        errors.append("Markdown 正文为空，请补充有效文本内容后再保存。")

    if body:
        open_fence_char = ""
        open_fence_len = 0
        open_fence_line = 0
        heading_no_space_lines: list[int] = []
        image_count = 0

        for idx, line in enumerate(body.splitlines(), start=1):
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

            if _HEADING_NO_SPACE_RE.match(line):
                heading_no_space_lines.append(idx)
            image_count += len(_INLINE_MD_IMAGE_RE.findall(line))

        if open_fence_char:
            errors.append(
                f"正文第 {open_fence_line} 行开始的代码块围栏（{open_fence_char * open_fence_len}）未闭合。"
            )
        if heading_no_space_lines:
            shown = "、".join(str(n) for n in heading_no_space_lines[:3])
            suffix = " 等" if len(heading_no_space_lines) > 3 else ""
            warnings.append(
                f"正文第 {shown}{suffix} 行标题符号“#”后缺少空格，可能无法识别为标准 Markdown 标题。"
            )
        if image_count > 0:
            warnings.append(
                f"正文包含 {image_count} 处 Markdown 图片语法，纯文本 RAG 检索不会读取图片内容。"
            )
        if len(body) > 300 and not re.search(r"^#{1,3}\s+\S", body, re.MULTILINE):
            warnings.append("正文超过 300 字但未包含 Markdown 标题（如 ## 章节名），可能影响分块粒度。")

    preview_chunks: tuple[RagChunkCard, ...] = ()
    if body:
        try:
            preview_chunks = _preview_chunks_for_markdown(
                body,
                doc_title=title or Path(filename or "staged.md").stem,
                file_name=filename or "staged.md",
                source_url=source,
            )
        except Exception:
            errors.append("RAG 模拟切块失败，请检查 Markdown 结构。")
        else:
            if not preview_chunks:
                errors.append("未能生成有效的 RAG 模拟切块，请检查正文结构。")

    final_markdown = normalized if normalized.endswith("\n") else (normalized + "\n")
    return StagedMarkdownValidation(
        ok=len(errors) == 0,
        errors=tuple(errors),
        warnings=tuple(warnings),
        title=title,
        source=source,
        author=author,
        published=published,
        char_count=len(body),
        byte_size=len(final_markdown.encode("utf-8")),
        preview_chunks=preview_chunks,
        normalized_markdown=final_markdown,
    )
