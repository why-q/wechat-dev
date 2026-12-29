"""Tier 2 source corpus parsing and answer formatting."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import errno
import math
import os
from pathlib import Path
import re
import stat
import unicodedata
from typing import Any, Iterator, Sequence

from .campus import campus_from_text
from .presets import split_frontmatter
from .shared import extract_json_object

DEFAULT_CHUNK_SIZE = 512
DEFAULT_CHUNK_OVERLAP = 80
DEFAULT_TOP_K = 4
DEFAULT_MIN_SCORE = 0.2
DEFAULT_LONG_ANSWER_CHARS = 220
DEFAULT_RAG_TIMEOUT_SECONDS = 25.0
_HEADING_LINE_RE = re.compile(r"^#{1,6}[ \t]+(.+?)[ \t]*$")
_MARKDOWN_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_RAW_URL_RE = re.compile(r"(?:https?://|www\.)[A-Za-z0-9._~:/?#\[\]@!$&'+,;=%-]+", re.IGNORECASE)
class KnowledgeError(RuntimeError):
    """Safe domain error for Tier 2 indexing or RAG querying without leaking credentials."""

    def __init__(self, code: str, message: str, *, detail_code: str = "") -> None:
        self.code = code
        self.message = message
        self.detail_code = (detail_code or "").strip()
        super().__init__(f"[{self.full_code}] {message}")

    @property
    def full_code(self) -> str:
        if self.detail_code and self.detail_code != self.code:
            return f"{self.code}:{self.detail_code}"
        return self.code
@dataclass(frozen=True, slots=True)
class ChunkPreview:
    """Plain-Python representation of a `0.` corpus chunk with citation metadata."""

    text: str
    doc_title: str
    file_name: str
    source_url: str
    header_path: str
    section_title: str

    def metadata_dict(self) -> dict[str, str]:
        return {
            "doc_title": self.doc_title,
            "file_name": self.file_name,
            "source": self.source_url,
            "header_path": self.header_path,
            "section_title": self.section_title,
        }
@dataclass(frozen=True, slots=True)
class Tier2Result:
    """Structured result emitted by Tier 2 public-source search."""

    outcome: str  # answered | need_clarify | staff_action | unsupported
    reply_text: str = ""
    short_conclusion: str = ""
    is_long_formatted: bool = False
    source_url: str = ""
    section_title: str = ""
    header_path: str = ""
    clarify_question: str = ""
    staff_reason: str = ""
    source_file_name: str | None = None
_CONTACT_QUESTION_RE = re.compile(
    r"^(?:请问|想问|想知道)?(?:图书馆)?"
    r"(?:(?:桑浦山|东海岸)(?:校区|馆区)?|(?:两|两个)校区)?(?:图书馆)?(?:的)?"
    r"服务台(?:的)?(?:电话|联系电话|联系方式|联系号码|号码)"
    r"(?:分别)?(?:是多少|是什么|有吗|多少|怎么查)?[？?。！!]*$"
)
_CONTACT_LINE_RE = re.compile(
    r"^\s*[-*]?\s*服务台\((桑浦山|东海岸)(?:校区|馆区)?\)电话\s*[:：]\s*"
    r"(\+?\d[\d \-]{5,}\d)\s*$"
)
def is_campus_contact_question(text: str) -> bool:
    normalized = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))
    return bool(_CONTACT_QUESTION_RE.fullmatch(normalized))
def _campus_contact_answer(question: str, selected: Sequence[Any]) -> Tier2Result:
    requested = campus_from_text(question)
    needed = ("桑浦山",) if requested == "sangpushan" else ("东海岸",) if requested == "east_coast" else ("桑浦山", "东海岸")
    numbers: dict[str, dict[str, str]] = {campus: {} for campus in needed}
    for item in selected:
        node = getattr(item, "node", item)
        for line in unicodedata.normalize("NFKC", node.get_content()).splitlines():
            match = _CONTACT_LINE_RE.fullmatch(line)
            if match and match.group(1) in numbers:
                number = match.group(2).strip()
                key = re.sub(r"[ -]", "", number)
                numbers[match.group(1)][key] = number
    if any(len(numbers[campus]) != 1 for campus in needed):
        return Tier2Result(outcome="unsupported")
    answer = "\n".join(f"{campus}校区服务台：{next(iter(numbers[campus].values()))}" for campus in needed)
    return Tier2Result(outcome="answered", reply_text=answer, short_conclusion=answer)
def strip_model_urls(text: str) -> str:
    cleaned = _MARKDOWN_LINK_RE.sub(r"\1", text)
    return _RAW_URL_RE.sub("[链接已核对省略]", cleaned).strip()
@contextmanager
def _open_corpus_directory(path: Path, *, create: bool = False) -> Iterator[int]:
    """Pin a directory without following symlinks in any path component."""
    root, *parts = path.absolute().parts
    directory_flags = os.O_DIRECTORY | os.O_NOFOLLOW
    traverse_flags = directory_flags | getattr(os, "O_PATH", os.O_RDONLY)
    fd = os.open(root, traverse_flags if parts else directory_flags)
    try:
        for index, part in enumerate(parts):
            flags = traverse_flags if index < len(parts) - 1 else directory_flags
            try:
                child_fd = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, dir_fd=fd)
                except FileExistsError:
                    pass
                child_fd = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child_fd
        yield fd
    finally:
        os.close(fd)
def _open_corpus_file(
    directory_fd: int, name: str, flags: int = os.O_RDONLY, mode: int = 0o644,
) -> int | None:
    # Nonblocking open avoids hanging if a regular file was replaced with a FIFO.
    try:
        fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, mode, dir_fd=directory_fd)
    except OSError as exc:
        if exc.errno in {errno.ENOENT, errno.ELOOP}:
            return None
        raise
    if stat.S_ISREG(os.fstat(fd).st_mode):
        return fd
    os.close(fd)
    return None
def list_tier2_source_files(
    corpus_dir: Path,
    dynamic_corpus_dir: Path | None = None,
) -> list[Path]:
    """Return strictly `0.`-prefixed Markdown/text files across static + optional dynamic corpus dirs."""
    corpus_path = Path(corpus_dir)
    dyn_path = Path(dynamic_corpus_dir) if dynamic_corpus_dir is not None else None
    by_name: dict[str, Path] = {}
    seen_dirs: set[tuple[int, int]] = set()
    for directory in (corpus_path, dyn_path):
        if directory is None:
            continue
        try:
            with _open_corpus_directory(directory) as directory_fd:
                info = os.fstat(directory_fd)
                identity = (info.st_dev, info.st_ino)
                if identity in seen_dirs:
                    continue
                seen_dirs.add(identity)
                with os.scandir(directory_fd) as entries:
                    for entry in entries:
                        path = directory / entry.name
                        if (
                            not path.name.startswith("0.")
                            or path.suffix.lower() not in {".md", ".txt"}
                        ):
                            continue
                        if entry.is_symlink():
                            raise KnowledgeError(
                                "corpus_symlink", f"Tier 2 语料不能是符号链接：{path}"
                            )
                        if entry.is_file(follow_symlinks=False):
                            by_name[path.name] = path
        except (FileNotFoundError, NotADirectoryError):
            continue
    if not by_name:
        if not seen_dirs:
            raise KnowledgeError("corpus_missing", f"语料目录不存在：{corpus_path}")
        raise KnowledgeError("corpus_empty", f"语料目录中没有 `0.` 开头的公开资料：{corpus_path}")
    return [by_name[name] for name in sorted(by_name)]
def _complete_header_path(ancestor_path: str, current_heading: str) -> str:
    base = ancestor_path.strip() or "/"
    if not base.startswith("/"):
        base = "/" + base
    if not base.endswith("/"):
        base = base + "/"
    if not current_heading:
        return base
    return f"{base}{current_heading}/"
def _extract_heading_and_path(section_text: str, ancestor_path: str, fallback_title: str) -> tuple[str, str]:
    first_line = section_text.lstrip().splitlines()[0] if section_text.strip() else ""
    match = _HEADING_LINE_RE.match(first_line)
    if match is not None:
        current = match.group(1).strip()
        return current, _complete_header_path(ancestor_path, current)
    clean_fallback = fallback_title.strip() or "正文"
    return clean_fallback, _complete_header_path(ancestor_path, "")
def _split_paragraphs_bounded(text: str, max_chars: int = 1200, overlap_chars: int = 150) -> list[str]:
    """Fallback paragraph splitter matching `\n\n` boundaries when LlamaIndex is unavailable."""
    paragraphs = [p.strip() for p in re.split(r"\n[ \t]*\n+", text.strip()) if p.strip()]
    if not paragraphs:
        return []
    chunks: list[str] = []
    current = ""
    for para in paragraphs:
        candidate = f"{current}\n\n{para}" if current else para
        if len(candidate) <= max_chars:
            current = candidate
            continue
        if current:
            chunks.append(current)
            tail = current[-overlap_chars:].strip() if overlap_chars > 0 and len(current) > overlap_chars else ""
            current = f"{tail}\n\n{para}".strip() if tail and len(para) < max_chars else para
        else:
            current = para
        while len(current) > max_chars:
            chunks.append(current[:max_chars])
            step = max(1, max_chars - overlap_chars)
            current = current[step:].strip()
    if current:
        chunks.append(current)
    return chunks
def _chunk_sections_pure_python(body: str, *, doc_title: str, file_name: str, source_url: str) -> list[ChunkPreview]:
    """Fallback Markdown heading + paragraph chunker matching design semantics without LlamaIndex."""
    sections: list[tuple[str, str]] = []
    stack: list[tuple[int, str]] = []
    current_ancestor = "/"
    buffer: list[str] = []

    def flush() -> None:
        joined = "\n".join(buffer).strip()
        if joined:
            sections.append((current_ancestor, joined))

    for line in body.splitlines():
        m = re.match(r"^(#{1,6})[ \t]+(.+?)[ \t]*$", line)
        if m is not None:
            flush()
            buffer.clear()
            level = len(m.group(1))
            title = m.group(2).strip()
            while stack and stack[-1][0] >= level:
                stack.pop()
            current_ancestor = "/" + "/".join(t for _, t in stack) + ("/" if stack else "")
            stack.append((level, title))
            buffer.append(line)
        else:
            buffer.append(line)
    flush()

    previews: list[ChunkPreview] = []
    for ancestor, section_text in sections:
        sec_title, full_path = _extract_heading_and_path(section_text, ancestor, doc_title)
        for piece in _split_paragraphs_bounded(section_text):
            previews.append(
                ChunkPreview(
                    text=piece,
                    doc_title=doc_title,
                    file_name=file_name,
                    source_url=source_url,
                    header_path=full_path,
                    section_title=sec_title,
                )
            )
    return previews
def build_chunks_from_corpus(
    corpus_dir: Path,
    *,
    dynamic_corpus_dir: Path | None = None,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    chunk_overlap: int = DEFAULT_CHUNK_OVERLAP,
    require_llamaindex: bool = False,
) -> list[ChunkPreview]:
    """Parse ONLY `0.` corpus docs: extract YAML `source`, strip frontmatter, split by section & `\n\n`."""
    files = list_tier2_source_files(corpus_dir, dynamic_corpus_dir=dynamic_corpus_dir)

    try:
        from llama_index.core import Document
        from llama_index.core.node_parser import MarkdownNodeParser, SentenceSplitter

        from .knowledge_config import _prepare_nltk_data_cache

        _prepare_nltk_data_cache()
        md_parser = MarkdownNodeParser()
        para_splitter = SentenceSplitter(
            paragraph_separator="\n\n",
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
        )
        has_llamaindex = True
    except ModuleNotFoundError:
        if require_llamaindex:
            raise KnowledgeError(
                "llamaindex_missing",
                "缺少 llama_index 依赖；请使用 rag-poc/.venv 环境运行 Tier 2 RAG。",
            ) from None
        has_llamaindex = False

    all_chunks: list[ChunkPreview] = []
    for file_path in files:
        try:
            with _open_corpus_directory(file_path.parent) as directory_fd:
                fd = _open_corpus_file(directory_fd, file_path.name)
                if fd is None:
                    continue
                with os.fdopen(fd, encoding="utf-8") as source:
                    raw = source.read()
        except (FileNotFoundError, NotADirectoryError):
            continue
        meta, body = split_frontmatter(raw)
        if not body:
            continue
        source_url = str(meta.get("source") or "").strip()
        raw_title = str(meta.get("title") or "").strip()
        doc_title = raw_title or file_path.stem.removeprefix("0.").strip() or file_path.stem

        if not has_llamaindex:
            all_chunks.extend(
                _chunk_sections_pure_python(
                    body, doc_title=doc_title, file_name=file_path.name, source_url=source_url
                )
            )
            continue

        doc = Document(text=body, metadata={"file_name": file_path.name, "doc_title": doc_title})
        section_nodes = md_parser.get_nodes_from_documents([doc])
        for section_node in section_nodes:
            section_text = section_node.get_content().strip()
            if not section_text:
                continue
            ancestor = str(section_node.metadata.get("header_path") or "/")
            sec_title, full_path = _extract_heading_and_path(section_text, ancestor, doc_title)
            sub_docs = [
                Document(
                    text=section_text,
                    metadata={
                        "doc_title": doc_title,
                        "file_name": file_path.name,
                        "source": source_url,
                        "header_path": full_path,
                        "section_title": sec_title,
                    },
                )
            ]
            split_nodes = para_splitter.get_nodes_from_documents(sub_docs, show_progress=False)
            for piece_node in split_nodes:
                piece_text = piece_node.get_content().strip()
                if not piece_text:
                    continue
                all_chunks.append(
                    ChunkPreview(
                        text=piece_text,
                        doc_title=doc_title,
                        file_name=file_path.name,
                        source_url=source_url,
                        header_path=full_path,
                        section_title=sec_title,
                    )
                )
    return all_chunks
_CITATION_PLACEHOLDER_RE = re.compile(r"\{source_url\}|\{section_title\}")
def format_grounded_answer(
    *,
    answer: str,
    short_conclusion: str,
    source_url: str,
    section_title: str,
    long_threshold: int = DEFAULT_LONG_ANSWER_CHARS,
    site_branding: Any = None,
    long_citation_with_section: str = "",
    long_citation_url_only: str = "",
) -> tuple[str, bool]:
    """Apply short/long length rule with exact citation footer from metadata."""
    clean_answer = strip_model_urls(answer)
    clean_short = strip_model_urls(short_conclusion) or clean_answer
    if len(clean_answer) <= long_threshold:
        return clean_answer, False

    clean_url = str(source_url or "").strip()
    clean_section = str(section_title or "").strip()
    if not clean_url:
        return clean_short, True

    if site_branding is not None and callable(getattr(site_branding, "format_long_citation", None)):
        footer = str(site_branding.format_long_citation(clean_url, clean_section) or "").strip()
        if footer:
            return f"{clean_short}\n\n{footer}", True
        return clean_short, True

    if clean_section:
        if isinstance(long_citation_with_section, str) and long_citation_with_section.strip():
            replacements = {
                "{source_url}": clean_url,
                "{section_title}": clean_section,
            }
            footer = _CITATION_PLACEHOLDER_RE.sub(
                lambda m: replacements[m.group(0)],
                long_citation_with_section.strip(),
            )
            return f"{clean_short}\n\n{footer}", True
        footer = f"具体请参考 {clean_url} 下的「{clean_section}」节。"
        return f"{clean_short}\n\n{footer}", True

    if isinstance(long_citation_url_only, str) and long_citation_url_only.strip():
        footer = long_citation_url_only.strip().replace("{source_url}", clean_url)
        return f"{clean_short}\n\n{footer}", True
    return f"{clean_short}\n\n具体请参考 {clean_url} 。", True
def _extract_json_object(raw_text: str) -> dict[str, Any]:
    return extract_json_object(raw_text)
def _coerce_finite_score(raw_score: object) -> float | None:
    if raw_score is None or isinstance(raw_score, bool):
        return None
    try:
        val = float(raw_score)
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) else None
def _is_real_index(obj: Any) -> bool:
    """Return True only for a real LlamaIndex BaseIndex (never MagicMock or test stubs)."""
    if obj is None:
        return False
    try:
        from llama_index.core.indices.base import BaseIndex
    except ModuleNotFoundError:
        return False
    return isinstance(obj, BaseIndex)
