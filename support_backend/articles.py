"""WeChat Official Account article cleaner and Markdown archive store.

Converts WeChat HTML article payloads (from ``freepublish/batchget`` or
``material/batchget_material``) into clean, text-only Markdown files with YAML
frontmatter in an isolated directory for future RAG ingestion.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import errno
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import stat
import threading
from typing import Any
from uuid import uuid4

from bs4 import BeautifulSoup, Comment, NavigableString, Tag
from html_to_markdown import ConversionOptions, InlineDataMedia, convert as html_to_md_convert
import yaml

from .knowledge import _open_corpus_directory
from .shared import _append_rotating_jsonl, atomic_write_text

_LOGGER = logging.getLogger(__name__)


UTC_PLUS_8 = timezone(timedelta(hours=8))

MAX_STAGED_ARCHIVE_FILES = 2_000
MAX_STAGED_ARCHIVE_BYTES = 128 * 1024 * 1024

MANIFEST_STATE_STAGED = "staged"
MANIFEST_STATE_EDITED = "edited"
MANIFEST_STATE_PROMOTED = "promoted"
MANIFEST_STATE_DELETED = "deleted"
_TOMBSTONE_STATES = frozenset({MANIFEST_STATE_DELETED, MANIFEST_STATE_PROMOTED})
_VALID_MANIFEST_STATES = frozenset(
    {
        MANIFEST_STATE_STAGED,
        MANIFEST_STATE_EDITED,
        MANIFEST_STATE_PROMOTED,
        MANIFEST_STATE_DELETED,
    }
)


class ArticleArchiveError(RuntimeError):
    """Raised when the article archive manifest is corrupt or unreadable."""

_NOISE_TAGS = frozenset(
    {
        "script",
        "style",
        "noscript",
        "template",
        "iframe",
        "object",
        "embed",
        "svg",
        "canvas",
        "img",
        "picture",
        "figure",
        "figcaption",
        "video",
        "audio",
        "source",
        "track",
        "map",
        "area",
        "mpvoice",
        "mp-common-mpaudio",
        "mp-common-videosnap",
        "mp-common-profile",
        "mp-miniprogram",
        "qqmusic",
        "wx-open-launch-weapp",
        "wx-open-subscribe",
    }
)

_WECHAT_CHROME_LINES = frozenset(
    {
        "预览时标签不可点",
        "继续滑动看下一个",
        "向上滑动看下一个",
        "轻触阅读原文",
        "点击蓝字关注我们",
    }
)
_WECHAT_CHROME_PATTERNS = (
    re.compile(r"^[\-—–~·•*\s]*END[\-—–~·•*\s]*$", re.IGNORECASE),
    re.compile(r"^扫码(?:查看|关注|识别|进入|访问|了解|获取|阅读)[^。！？!?]{0,16}$"),
    re.compile(r"^扫描(?:上方|下方|图中)?二维码[^。！？!?]{0,20}$"),
    re.compile(r"^长按(?:识别|扫描)?二维码[^。！？!?]{0,20}$"),
)

_HIDDEN_STYLE_RE = re.compile(
    r"(?:display\s*:\s*none|visibility\s*:\s*hidden)",
    re.IGNORECASE,
)
_FONT_SIZE_NUM_RE = re.compile(r"^(\d+(?:\.\d+)?|\.\d+)\s*([a-z%]*)$")
_CSS_IMPORTANT_RE = re.compile(r"!\s*important\b", re.IGNORECASE)
_RELATIVE_FONT_UNITS = frozenset({"em", "%", "ex", "ch", "lh"})
_INHERIT_FONT_KEYWORDS = frozenset({"inherit", "unset", "smaller", "larger"})
_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]")
_MD_IMAGE_RE = re.compile(r"!\[[^\]\n\[]*\]\([^)\n(]*\)")
_EMPTY_MD_LINK_RE = re.compile(r"\[\s*\]\([^)\n(]*\)")
_EMPTY_EMPHASIS_LINE_RE = re.compile(r"^[*_~\s]+$")
_ESCAPED_ORDERED_LIST_RE = re.compile(r"^(\s*\d+)\\\.(\s+)")
_ADJACENT_BOLD_RE = re.compile(r"(?<!\*)\*\*\*\*(?!\*)")
_SPLIT_BOLD_SPACE_RE = re.compile(r"(?<!\*)\*\*([ \t]+)\*\*(?!\*)")
_NUMBERED_SECTION_RE = re.compile(
    r"^(?:[一二三四五六七八九十]+[、.．]|（[一二三四五六七八九十]+）|\([一二三四五六七八九十]+\))\s*\S+"
)
_MULTI_BLANK_LINES_RE = re.compile(r"\n{3,}")
_SAFE_SLUG_STRIP_RE = re.compile(r"[^\w\u4e00-\u9fff\-]+")
_COLLAPSE_DASH_RE = re.compile(r"[-_]{2,}")

_CONVERSION_OPTIONS = ConversionOptions(
    heading_style="atx",
    skip_images=True,
    inline_data_media=InlineDataMedia.DROP_ELEMENT,
    hidden_content="drop",
    whitespace_mode="normalized",
    code_block_style="backticks",
    br_in_tables=True,
    extract_metadata=False,
)


def _format_utc8_iso(timestamp: int | None) -> str:
    if timestamp is None or timestamp <= 0:
        return ""
    try:
        return datetime.fromtimestamp(timestamp, tz=UTC_PLUS_8).isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return ""


def _date_prefix_from_timestamp(timestamp: int | None) -> str:
    if timestamp is None or timestamp <= 0:
        return "undated"
    try:
        return datetime.fromtimestamp(timestamp, tz=UTC_PLUS_8).strftime("%Y-%m-%d")
    except (OverflowError, OSError, ValueError):
        return "undated"


def _now_utc8_iso() -> str:
    return datetime.now(UTC_PLUS_8).isoformat(timespec="seconds")


def _clean_inline_text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = _ZERO_WIDTH_RE.sub("", value).replace("\xa0", " ")
    return " ".join(cleaned.split()).strip()


def _normalize_article_url(value: object) -> str:
    cleaned = _clean_inline_text(value)
    if cleaned.startswith("http://mp.weixin.qq.com/"):
        return "https://" + cleaned[len("http://") :]
    return cleaned


def _coerce_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.isascii() and stripped.isdigit() and len(stripped) <= 20:
            return int(stripped)
    return default


@dataclass(frozen=True)
class RawWeChatArticle:
    """Normalized representation of a single WeChat Official Account article."""

    article_id: str
    article_index: int
    title: str
    author: str
    digest: str
    content_html: str
    url: str
    update_timestamp: int
    origin_source: str = "freepublish"
    is_deleted: bool = False

    @property
    def doc_key(self) -> str:
        if self.article_id:
            return f"{self.origin_source}:{self.article_id}:{self.article_index}"
        fallback_seed = f"{self.url}\n{self.title}\n{self.update_timestamp}"
        digest = hashlib.sha256(fallback_seed.encode("utf-8")).hexdigest()[:16]
        return f"{self.origin_source}:hash-{digest}:{self.article_index}"


@dataclass(frozen=True)
class CleanedArticle:
    """Cleaned Markdown article ready to be written to disk."""

    doc_key: str
    article_id: str
    article_index: int
    title: str
    source: str
    author: str
    digest: str
    update_time: str
    update_timestamp: int
    origin_source: str
    content_sha256: str
    empty_content: bool
    fetched_at: str
    body_markdown: str
    markdown_text: str


@dataclass(frozen=True)
class ArticleIngestSummary:
    """Aggregate statistics returned after ingesting a batch of articles."""

    created: int
    updated: int
    unchanged: int
    skipped: int
    total_stored: int
    articles_dir: str
    processed: list[dict[str, Any]]


def normalize_wechat_article_items(
    payload: dict[str, Any],
    *,
    default_origin_source: str = "freepublish",
) -> list[RawWeChatArticle]:
    """Extract normalized article records from raw WeChat or flat batch payloads.

    Supports two payload shapes:
    1. ``{"items": [...]}`` matching WeChat ``freepublish/batchget`` or
       ``material/batchget_material`` items (each with ``content.news_item``).
    2. ``{"articles": [...]}`` containing already-flattened article objects.
    """
    raw_origin = payload.get("origin_source") or payload.get("source")
    origin_source = (
        raw_origin.strip().lower()
        if isinstance(raw_origin, str) and raw_origin.strip()
        else default_origin_source
    )
    results: list[RawWeChatArticle] = []

    raw_items = payload.get("items")
    if isinstance(raw_items, list):
        for entry in raw_items:
            if not isinstance(entry, dict):
                continue
            article_id = _clean_inline_text(
                entry.get("article_id") or entry.get("media_id") or ""
            )
            update_ts = _coerce_int(entry.get("update_time"), 0)
            content_obj = entry.get("content")
            news_items = (
                content_obj.get("news_item")
                if isinstance(content_obj, dict)
                else entry.get("news_item")
            )
            if not isinstance(news_items, list):
                continue
            for idx, news in enumerate(news_items):
                if not isinstance(news, dict):
                    continue
                results.append(
                    RawWeChatArticle(
                        article_id=article_id,
                        article_index=idx,
                        title=_clean_inline_text(news.get("title")),
                        author=_clean_inline_text(news.get("author")),
                        digest=_clean_inline_text(news.get("digest")),
                        content_html=news.get("content") if isinstance(news.get("content"), str) else "",
                        url=_normalize_article_url(news.get("url") or news.get("content_source_url")),
                        update_timestamp=_coerce_int(news.get("update_time"), update_ts),
                        origin_source=origin_source,
                        is_deleted=bool(news.get("is_deleted", False)),
                    )
                )

    flat_articles = payload.get("articles")
    if isinstance(flat_articles, list):
        for entry in flat_articles:
            if not isinstance(entry, dict):
                continue
            entry_origin = _clean_inline_text(entry.get("origin_source")) or origin_source
            results.append(
                RawWeChatArticle(
                    article_id=_clean_inline_text(
                        entry.get("article_id") or entry.get("media_id") or ""
                    ),
                    article_index=_coerce_int(entry.get("article_index"), 0),
                    title=_clean_inline_text(entry.get("title")),
                    author=_clean_inline_text(entry.get("author")),
                    digest=_clean_inline_text(entry.get("digest")),
                    content_html=(
                        entry.get("content")
                        if isinstance(entry.get("content"), str)
                        else (
                            entry.get("content_html")
                            if isinstance(entry.get("content_html"), str)
                            else ""
                        )
                    ),
                    url=_normalize_article_url(
                        entry.get("url") or entry.get("source") or entry.get("content_source_url")
                    ),
                    update_timestamp=_coerce_int(
                        entry.get("update_timestamp", entry.get("update_time")), 0
                    ),
                    origin_source=entry_origin,
                    is_deleted=bool(entry.get("is_deleted", False)),
                )
            )

    return results


def _is_hidden_tag(tag: Tag) -> bool:
    if tag.has_attr("hidden"):
        return True
    style = tag.get("style")
    if isinstance(style, str) and _HIDDEN_STYLE_RE.search(style):
        return True
    return False


def _inline_font_size_state(style: object) -> str | None:
    """Classify an inline ``style`` attribute's ``font-size`` as ``zero``, ``positive``, ``inherit``, or ``None``."""
    if not isinstance(style, str) or "font-size" not in style.lower():
        return None
    chosen_val: str | None = None
    chosen_important = False
    for declaration in style.split(";"):
        if ":" not in declaration:
            continue
        prop, raw_val = declaration.split(":", 1)
        if prop.strip().lower() != "font-size":
            continue
        val_clean = raw_val.strip().lower()
        if not val_clean:
            continue
        stripped_val, important_hits = _CSS_IMPORTANT_RE.subn("", val_clean)
        is_important = important_hits > 0
        val_clean = stripped_val.strip()
        if not val_clean:
            continue
        if is_important or not chosen_important:
            chosen_val = val_clean
            chosen_important = is_important
    if chosen_val is None:
        return None
    if chosen_val in _INHERIT_FONT_KEYWORDS:
        return "inherit"
    num_match = _FONT_SIZE_NUM_RE.match(chosen_val)
    if num_match is not None:
        num = float(num_match.group(1))
        unit = num_match.group(2)
        if num == 0.0:
            return "zero"
        if unit in _RELATIVE_FONT_UNITS:
            return "inherit"
        return "positive"
    return "positive"


def _strip_zero_font_size_content(root: Tag) -> None:
    """Strip text nodes and empty subtrees under effective CSS ``font-size: 0``.

    Preserves containers (e.g. Xiumi ``<section style="font-size: 0">``) whose
    descendants reset ``font-size`` to a positive value.
    """
    stack: list[tuple[Tag, bool, bool]] = [(root, False, False)]
    strip_style_nodes: list[Tag] = []
    while stack:
        node, effective_zero, visited = stack.pop()
        if visited:
            if (
                effective_zero
                and node is not root
                and node.parent is not None
                and not node.get_text(strip=True)
            ):
                node.decompose()
            continue

        stack.append((node, effective_zero, True))
        for child in reversed(list(node.contents)):
            if isinstance(child, NavigableString):
                if effective_zero and not isinstance(child, Comment):
                    child.extract()
            elif isinstance(child, Tag):
                fs_state = _inline_font_size_state(child.get("style"))
                if fs_state == "zero":
                    child_zero = True
                    strip_style_nodes.append(child)
                elif fs_state == "positive":
                    child_zero = False
                    strip_style_nodes.append(child)
                else:
                    child_zero = effective_zero
                stack.append((child, child_zero, False))

    for node in strip_style_nodes:
        if node.parent is not None:
            node.attrs.pop("style", None)


_DEFAULT_EXCLUDED_PSEUDO_HEADINGS = frozenset({"图书馆", "汕头大学图书馆"})


def _is_wechat_chrome_text(text: str, *, cleaning_cfg: Any = None) -> bool:
    normalized = text.strip().strip("*_~` ")
    if not normalized:
        return False
    if normalized in _WECHAT_CHROME_LINES:
        return True
    if any(pattern.match(normalized) for pattern in _WECHAT_CHROME_PATTERNS):
        return True
    if cleaning_cfg is not None and cleaning_cfg.is_chrome_line(normalized):
        return True
    return False


def _merge_adjacent_bold_tags(soup: BeautifulSoup) -> None:
    """Merge consecutive <strong>/<b> siblings so converters do not emit '****'."""
    bold_names = {"strong", "b"}
    for tag in list(soup.find_all(bold_names)):
        if tag.parent is None:
            continue
        while True:
            nxt = tag.next_sibling
            whitespace_nodes: list[NavigableString] = []
            while isinstance(nxt, NavigableString) and not str(nxt).strip():
                whitespace_nodes.append(nxt)
                nxt = nxt.next_sibling
            if not isinstance(nxt, Tag) or (nxt.name or "").lower() not in bold_names:
                break
            for ws in whitespace_nodes:
                tag.append(ws.extract())
            for child in list(nxt.contents):
                tag.append(child.extract())
            nxt.decompose()


def _preprocess_wechat_html(html: str, *, cleaning_cfg: Any = None) -> str:
    if not html or not html.strip():
        return ""
    soup = BeautifulSoup(html, "html.parser")

    for comment in soup.find_all(string=lambda text: isinstance(text, Comment)):
        comment.extract()

    for tag in list(soup.find_all(True)):
        if tag.parent is None:
            continue
        name = (tag.name or "").lower()
        if name in _NOISE_TAGS or _is_hidden_tag(tag):
            tag.decompose()

    _strip_zero_font_size_content(soup)

    # Clean zero-width characters and non-breaking spaces in text nodes.
    for text_node in list(soup.find_all(string=True)):
        if text_node.parent is None:
            continue
        raw = str(text_node)
        cleaned = _ZERO_WIDTH_RE.sub("", raw).replace("\xa0", " ")
        if cleaned != raw:
            text_node.replace_with(cleaned)

    _merge_adjacent_bold_tags(soup)

    # Remove unambiguous WeChat UI chrome leaf nodes and empty anchors.
    for tag in list(soup.find_all(True)):
        if tag.parent is None:
            continue
        name = (tag.name or "").lower()
        text = " ".join(tag.get_text(" ", strip=True).split())
        if name == "a" and not text:
            tag.decompose()
            continue
        if _is_wechat_chrome_text(text, cleaning_cfg=cleaning_cfg) and not tag.find(["table", "ul", "ol"]):
            tag.decompose()

    # Shift body headings down by 1 if <h1> appears, keeping H1 reserved for article title.
    if soup.find("h1") is not None:
        for level in range(5, 0, -1):
            for heading in soup.find_all(f"h{level}"):
                heading.name = f"h{level + 1}"

    return str(soup)


def _normalize_title_compare(text: str) -> str:
    stripped = text.strip()
    stripped = re.sub(r"^#{1,6}\s+", "", stripped)
    stripped = stripped.strip("*_~`\"'“”《》 ")
    return "".join(stripped.split())


def _extract_whole_line_bold(line: str) -> str | None:
    stripped = line.strip()
    if len(stripped) <= 4 or not (stripped.startswith("**") and stripped.endswith("**")):
        return None
    inner = stripped[2:-2]
    if "**" in inner:
        return None
    return inner.strip()


def _is_promotable_pseudo_heading(
    inner: str,
    *,
    global_bold: bool,
    excluded_pseudo_headings: frozenset[str] | None = None,
) -> bool:
    if not inner or len(inner) > 24:
        return False
    if _NUMBERED_SECTION_RE.match(inner):
        return True
    if global_bold:
        return False
    if len(inner) < 2 or len(inner) > 18:
        return False
    if any(ch in inner for ch in "。？！?!；;，,：:"):
        return False
    lowered = inner.lower()
    if lowered.startswith(("http://", "https://", "isbn")):
        return False
    excluded = (
        excluded_pseudo_headings
        if excluded_pseudo_headings is not None
        else _DEFAULT_EXCLUDED_PSEUDO_HEADINGS
    )
    if inner in excluded:
        return False
    return True


def clean_wechat_html_to_markdown(
    html: str,
    *,
    title: str = "",
    policy_catalog: Any = None,
) -> str:
    """Clean WeChat article HTML and convert it to text-only Markdown."""
    cleaning_cfg = policy_catalog.article_cleaning_rules if policy_catalog is not None else None
    excluded_headings = cleaning_cfg.excluded_pseudo_headings if cleaning_cfg is not None else None
    preprocessed = _preprocess_wechat_html(html, cleaning_cfg=cleaning_cfg)
    if not preprocessed.strip():
        return ""

    result = html_to_md_convert(preprocessed, _CONVERSION_OPTIONS)
    markdown = result.content or ""
    markdown = markdown.replace("\r\n", "\n").replace("\r", "\n")
    markdown = _ZERO_WIDTH_RE.sub("", markdown).replace("\xa0", " ")
    markdown = _MD_IMAGE_RE.sub("", markdown)
    markdown = _EMPTY_MD_LINK_RE.sub("", markdown)

    cleaned_lines: list[str] = []
    for raw_line in markdown.split("\n"):
        line = raw_line.rstrip()
        line = _ADJACENT_BOLD_RE.sub("", line)
        line = _SPLIT_BOLD_SPACE_RE.sub(r"\1", line)
        line = _ESCAPED_ORDERED_LIST_RE.sub(r"\1.\2", line)
        stripped = line.strip()
        if not stripped:
            cleaned_lines.append("")
            continue
        if _is_wechat_chrome_text(stripped, cleaning_cfg=cleaning_cfg):
            continue
        if _EMPTY_EMPHASIS_LINE_RE.match(stripped) and stripped not in {"---", "***", "___"}:
            continue
        cleaned_lines.append(line)

    # Drop duplicate leading title across the first 1 or 2 non-empty lines.
    target_title = _normalize_title_compare(title)
    if target_title:
        non_empty_indices = [idx for idx, line in enumerate(cleaned_lines) if line.strip()]
        if non_empty_indices:
            first_idx = non_empty_indices[0]
            if _normalize_title_compare(cleaned_lines[first_idx]) == target_title:
                cleaned_lines[first_idx] = ""
            elif len(non_empty_indices) >= 2:
                second_idx = non_empty_indices[1]
                combined = _normalize_title_compare(cleaned_lines[first_idx]) + _normalize_title_compare(
                    cleaned_lines[second_idx]
                )
                if combined == target_title:
                    cleaned_lines[first_idx] = ""
                    cleaned_lines[second_idx] = ""

    # Detect template-wide bold articles (e.g. Xiumi/135 templates wrapping most lines in <strong>).
    non_empty_lines = [line for line in cleaned_lines if line.strip()]
    whole_bold_count = sum(1 for line in non_empty_lines if _extract_whole_line_bold(line) is not None)
    global_bold = len(non_empty_lines) >= 6 and (whole_bold_count / len(non_empty_lines)) >= 0.65

    last_content_idx = len(cleaned_lines) - 1
    while last_content_idx >= 0 and not cleaned_lines[last_content_idx].strip():
        last_content_idx -= 1

    final_lines: list[str] = []
    for idx, line in enumerate(cleaned_lines):
        inner = _extract_whole_line_bold(line)
        if inner is not None:
            if idx < last_content_idx and _is_promotable_pseudo_heading(
                inner,
                global_bold=global_bold,
                excluded_pseudo_headings=excluded_headings,
            ):
                final_lines.append(f"## {inner}")
                continue
            if global_bold or len(inner) > 50:
                final_lines.append(inner)
                continue
        final_lines.append(line)

    joined = "\n".join(final_lines)
    joined = _MULTI_BLANK_LINES_RE.sub("\n\n", joined)
    return joined.strip()


def render_article_markdown(
    article: RawWeChatArticle,
    *,
    fetched_at: str | None = None,
    policy_catalog: Any = None,
) -> CleanedArticle:
    """Clean an article and render its full Markdown document with YAML frontmatter."""
    body_markdown = clean_wechat_html_to_markdown(
        article.content_html,
        title=article.title,
        policy_catalog=policy_catalog,
    )
    empty_content = not bool(body_markdown.strip())
    title = article.title or article.article_id or "未命名文章"
    update_time = _format_utc8_iso(article.update_timestamp)
    fetched_iso = fetched_at or _now_utc8_iso()

    fingerprint_payload = json.dumps(
        {
            "title": title,
            "source": article.url,
            "author": article.author,
            "digest": article.digest,
            "update_timestamp": article.update_timestamp,
            "body_markdown": body_markdown,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    content_sha256 = hashlib.sha256(fingerprint_payload.encode("utf-8")).hexdigest()

    frontmatter_data: dict[str, Any] = {
        "title": title,
        "source": article.url,
        "article_id": article.article_id,
        "article_index": article.article_index,
        "author": article.author,
        "digest": article.digest,
        "update_time": update_time,
        "update_timestamp": article.update_timestamp,
        "origin_source": article.origin_source,
        "content_sha256": content_sha256,
        "empty_content": empty_content,
        "fetched_at": fetched_iso,
    }
    frontmatter_yaml = yaml.safe_dump(
        frontmatter_data,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    ).strip()

    if body_markdown:
        markdown_text = f"---\n{frontmatter_yaml}\n---\n\n# {title}\n\n{body_markdown}\n"
    else:
        markdown_text = f"---\n{frontmatter_yaml}\n---\n\n# {title}\n"

    return CleanedArticle(
        doc_key=article.doc_key,
        article_id=article.article_id,
        article_index=article.article_index,
        title=title,
        source=article.url,
        author=article.author,
        digest=article.digest,
        update_time=update_time,
        update_timestamp=article.update_timestamp,
        origin_source=article.origin_source,
        content_sha256=content_sha256,
        empty_content=empty_content,
        fetched_at=fetched_iso,
        body_markdown=body_markdown,
        markdown_text=markdown_text,
    )


def safe_article_filename(article: CleanedArticle) -> str:
    """Build a deterministic, traversal-safe Markdown filename for an article."""
    date_prefix = _date_prefix_from_timestamp(article.update_timestamp)
    key_hash = hashlib.sha256(article.doc_key.encode("utf-8")).hexdigest()[:10]
    slug = _SAFE_SLUG_STRIP_RE.sub("-", article.title).strip("-_")
    slug = _COLLAPSE_DASH_RE.sub("-", slug)
    if not slug:
        slug = "article"
    slug = slug[:48].rstrip("-_") or "article"
    return f"{date_prefix}_{key_hash}_{slug}.md"


_ARCHIVE_LOCKS_GUARD = threading.Lock()
_ARCHIVE_LOCKS: dict[Path, threading.RLock] = {}
_ARCHIVE_LOCK_FDS = threading.local()


def get_article_archive_lock(root_dir: Path) -> threading.RLock:
    """Return the process-wide reentrant lock for a resolved article archive directory."""
    key = Path(root_dir).resolve()
    with _ARCHIVE_LOCKS_GUARD:
        lock = _ARCHIVE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _ARCHIVE_LOCKS[key] = lock
        return lock


def _staged_markdown_stats(root_dir: Path) -> Iterator[tuple[str, os.stat_result]]:
    with os.scandir(root_dir) as entries:
        for entry in entries:
            if entry.name.startswith(".") or not entry.name.lower().endswith(".md"):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode):
                yield entry.name, info


class _StagedArchiveBudget:
    """Track the staged files and bytes reserved within one archive write lock."""

    def __init__(self, root_dir: Path) -> None:
        self.sizes = {name: info.st_size for name, info in _staged_markdown_stats(root_dir)}
        self.total_bytes = sum(self.sizes.values())

    def reserve(self, filename: str, size: int, *, obsolete: str = "") -> bool:
        count = len(self.sizes)
        next_count = count + (filename not in self.sizes) - (obsolete in self.sizes)
        next_bytes = self.total_bytes + size - self.sizes.get(filename, 0) - self.sizes.get(obsolete, 0)
        # Keep legacy archives intact, but do not let an already over-limit dimension grow.
        if (
            next_count > max(MAX_STAGED_ARCHIVE_FILES, count)
            or next_bytes > max(MAX_STAGED_ARCHIVE_BYTES, self.total_bytes)
        ):
            return False
        self.sizes.pop(obsolete, None)
        self.sizes[filename] = size
        self.total_bytes = next_bytes
        return True


def _active_manifest_count(entries: dict[str, dict[str, Any]]) -> int:
    return sum(
        1
        for item in entries.values()
        if str(item.get("state") or MANIFEST_STATE_STAGED).strip().lower() not in _TOMBSTONE_STATES
    )


def _remove_archive_file(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        _LOGGER.warning("Failed to clean up archive file at %s", path, exc_info=True)


def _backup_archive_file(path: Path) -> Path:
    backup_path = path.with_name(f".ingest-{uuid4().hex}.bak")
    try:
        # The atomic replace leaves the old inode available for rollback without copying it.
        os.link(path, backup_path, follow_symlinks=False)
    except OSError as exc:
        if exc.errno not in (errno.EXDEV, errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP):
            raise
        try:
            shutil.copy2(path, backup_path, follow_symlinks=False)
        except BaseException:
            _remove_archive_file(backup_path)
            raise
    return backup_path


def _restore_archive_file(backup_path: Path, target_path: Path) -> None:
    try:
        backup_path.replace(target_path)
    except OSError:
        _LOGGER.exception("Failed to restore archive file at %s (backup: %s)", target_path, backup_path)


class ArticleArchiveStore:
    """Persistent, idempotent Markdown archive for synced WeChat articles."""

    def __init__(
        self,
        root_dir: Path,
        *,
        policy_catalog_getter: Callable[[], Any] | None = None,
    ) -> None:
        self.root_dir = Path(root_dir)
        self.manifest_path = self.root_dir / "manifest.json"
        self.runs_log_path = self.root_dir / "sync-runs.jsonl"
        self._policy_catalog_getter = policy_catalog_getter
        self._lock = get_article_archive_lock(self.root_dir)
        self._ensure_dir()

    def set_policy_catalog_getter(self, getter: Callable[[], Any] | None) -> None:
        """Attach or refresh the live PolicyCatalog getter for HTML article cleaning."""
        with self._lock:
            self._policy_catalog_getter = getter

    @contextmanager
    def locked(self) -> Iterator[int]:
        """Lock the archive directory across threads and processes; yield its file descriptor."""
        with self._lock:
            fds = _ARCHIVE_LOCK_FDS.__dict__.setdefault("fds", {})
            if self._lock in fds:
                yield fds[self._lock]
                return
            with _open_corpus_directory(self.root_dir.resolve()) as directory_fd:
                fcntl.flock(directory_fd, fcntl.LOCK_EX)
                fds[self._lock] = directory_fd
                try:
                    yield directory_fd
                finally:
                    del fds[self._lock]

    def _ensure_dir(self) -> None:
        self.root_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.root_dir, 0o700)
        except OSError:
            pass

    def _load_manifest_unlocked(self) -> dict[str, dict[str, Any]]:
        if not self.manifest_path.is_file():
            return {}
        try:
            raw = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            _LOGGER.error("Corrupt or unreadable article manifest at %s: %s", self.manifest_path, exc)
            raise ArticleArchiveError(
                f"corrupt or unreadable article manifest at {self.manifest_path}: {exc}"
            ) from exc
        entries = raw.get("articles") if isinstance(raw, dict) else None
        if not isinstance(entries, dict):
            _LOGGER.error("Invalid article manifest structure at %s", self.manifest_path)
            raise ArticleArchiveError(
                f"invalid article manifest structure at {self.manifest_path}"
            )
        return {
            str(key): dict(val)
            for key, val in entries.items()
            if isinstance(key, str) and isinstance(val, dict)
        }

    def _save_manifest_unlocked(self, entries: dict[str, dict[str, Any]]) -> None:
        payload = {
            "schema_version": 1,
            "updated_at": _now_utc8_iso(),
            "count": _active_manifest_count(entries),
            "articles": entries,
        }
        atomic_write_text(
            self.manifest_path,
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            mode=0o600,
        )

    def load_manifest(self) -> dict[str, dict[str, Any]]:
        """Return a shallow copy of the manifest entries under the archive lock."""
        with self._lock:
            return self._load_manifest_unlocked()

    def upsert_staged_entries(self, new_entries: dict[str, dict[str, Any]]) -> None:
        """Atomically merge uploaded/staged entries into ``manifest.json`` under the archive lock."""
        if not new_entries:
            return
        with self.locked():
            self._ensure_dir()
            manifest = self._load_manifest_unlocked()
            for doc_key, entry in new_entries.items():
                if not isinstance(doc_key, str) or not isinstance(entry, dict):
                    continue
                record = dict(entry)
                state = str(record.get("state") or MANIFEST_STATE_STAGED).strip().lower()
                record["state"] = state if state in _VALID_MANIFEST_STATES else MANIFEST_STATE_STAGED
                manifest[doc_key] = record
            self._save_manifest_unlocked(manifest)

    def mark_files_state(self, filenames: Sequence[str], *, state: str) -> int:
        """Transition manifest entries matching ``filenames`` to ``state`` (tombstone or status)."""
        clean_state = str(state or "").strip().lower()
        if clean_state not in _VALID_MANIFEST_STATES:
            raise ValueError(f"unsupported manifest state: {state!r}")
        target_names = {
            Path(str(name)).name
            for name in filenames
            if isinstance(name, str) and name.strip()
        }
        if not target_names:
            return 0
        now_iso = _now_utc8_iso()
        with self.locked():
            if not self.manifest_path.is_file():
                return 0
            manifest = self._load_manifest_unlocked()
            changed = 0
            for entry in manifest.values():
                if entry.get("filename") in target_names:
                    entry["state"] = clean_state
                    entry["updated_at"] = now_iso
                    if clean_state == MANIFEST_STATE_DELETED:
                        entry["deleted_at"] = now_iso
                    elif clean_state == MANIFEST_STATE_PROMOTED:
                        entry["promoted_at"] = now_iso
                    changed += 1
            if changed:
                self._save_manifest_unlocked(manifest)
            return changed

    def mark_file_deleted(self, filename: str) -> bool:
        """Write a ``deleted`` tombstone in ``manifest.json`` for ``filename`` under lock."""
        return self.mark_files_state((filename,), state=MANIFEST_STATE_DELETED) > 0

    def mark_files_deleted(self, filenames: Sequence[str]) -> int:
        """Write ``deleted`` tombstones in ``manifest.json`` for ``filenames`` under lock."""
        return self.mark_files_state(filenames, state=MANIFEST_STATE_DELETED)

    def mark_file_promoted(self, filename: str) -> bool:
        """Write a ``promoted`` tombstone in ``manifest.json`` for ``filename`` under lock."""
        return self.mark_files_state((filename,), state=MANIFEST_STATE_PROMOTED) > 0

    def mark_files_promoted(self, filenames: Sequence[str]) -> int:
        """Write ``promoted`` tombstones in ``manifest.json`` for ``filenames`` under lock."""
        return self.mark_files_state(filenames, state=MANIFEST_STATE_PROMOTED)

    def mark_file_edited(
        self,
        filename: str,
        *,
        title: str,
        source: str,
        author: str,
        published: str,
        content_sha256: str,
        empty_content: bool,
        char_count: int,
    ) -> dict[str, Any]:
        """Record a manual dashboard edit in ``manifest.json`` under lock so sync preserves it."""
        clean_name = Path(str(filename)).name
        now_iso = _now_utc8_iso()
        with self.locked():
            self._ensure_dir()
            manifest = self._load_manifest_unlocked()
            matched_key: str | None = None
            existing_meta: dict[str, Any] = {}
            for key, val in manifest.items():
                if val.get("filename") == clean_name:
                    state = str(val.get("state") or MANIFEST_STATE_STAGED).strip().lower()
                    if state not in _TOMBSTONE_STATES:
                        matched_key = key
                        existing_meta = dict(val)
                        break
                    if matched_key is None:
                        matched_key = key
                        existing_meta = dict(val)

            doc_key = matched_key or f"local_file:{clean_name}"
            origin_source = str(existing_meta.get("origin_source") or "local_file")
            updated_entry: dict[str, Any] = {
                **existing_meta,
                "doc_key": doc_key,
                "title": title,
                "source": source,
                "author": author,
                "published": published,
                "origin_source": origin_source,
                "content_sha256": content_sha256,
                "empty_content": bool(empty_content),
                "char_count": int(char_count),
                "filename": clean_name,
                "fetched_at": str(existing_meta.get("fetched_at") or now_iso),
                "updated_at": now_iso,
                "edited_at": now_iso,
                "state": MANIFEST_STATE_EDITED,
            }
            manifest[doc_key] = updated_entry
            self._save_manifest_unlocked(manifest)
            return dict(updated_entry)

    def ingest_articles(
        self,
        articles: list[RawWeChatArticle],
        *,
        sync_run_id: str | None = None,
    ) -> ArticleIngestSummary:
        """Clean and atomically persist articles with manifest deduplication."""
        fetched_at = _now_utc8_iso()
        with self.locked() as directory_fd, ExitStack() as rollback:
            manifest = self._load_manifest_unlocked()
            filename_refs = Counter(
                name for entry in manifest.values() if isinstance(name := entry.get("filename"), str)
            )

            created = 0
            updated = 0
            unchanged = 0
            skipped = 0
            processed: list[dict[str, Any]] = []
            seen_in_batch: set[str] = set()
            cleanup_paths: list[Path] = []
            budget = None

            for raw_article in articles:
                if raw_article.is_deleted:
                    skipped += 1
                    processed.append(
                        {
                            "doc_key": raw_article.doc_key,
                            "title": raw_article.title,
                            "status": "skipped_deleted",
                        }
                    )
                    continue
                if not raw_article.title and not raw_article.content_html.strip():
                    skipped += 1
                    processed.append(
                        {
                            "doc_key": raw_article.doc_key,
                            "title": "",
                            "status": "skipped_empty",
                        }
                    )
                    continue
                if raw_article.doc_key in seen_in_batch:
                    skipped += 1
                    processed.append(
                        {
                            "doc_key": raw_article.doc_key,
                            "title": raw_article.title,
                            "status": "skipped_duplicate_in_batch",
                        }
                    )
                    continue
                seen_in_batch.add(raw_article.doc_key)

                existing = manifest.get(raw_article.doc_key)
                if existing is not None:
                    existing_state = str(existing.get("state") or MANIFEST_STATE_STAGED).strip().lower()
                    if existing_state == MANIFEST_STATE_DELETED:
                        skipped += 1
                        processed.append(
                            {
                                "doc_key": raw_article.doc_key,
                                "title": raw_article.title or str(existing.get("title") or ""),
                                "filename": str(existing.get("filename") or ""),
                                "status": "skipped_deleted",
                            }
                        )
                        continue
                    if existing_state == MANIFEST_STATE_EDITED:
                        skipped += 1
                        processed.append(
                            {
                                "doc_key": raw_article.doc_key,
                                "title": str(existing.get("title") or raw_article.title),
                                "filename": str(existing.get("filename") or ""),
                                "status": "skipped_edited",
                            }
                        )
                        continue

                policy_getter = getattr(self, "_policy_catalog_getter", None)
                active_policy_catalog = policy_getter() if callable(policy_getter) else None
                cleaned = render_article_markdown(
                    raw_article,
                    fetched_at=fetched_at,
                    policy_catalog=active_policy_catalog,
                )
                filename = safe_article_filename(cleaned)
                target_path = self.root_dir / filename

                if (
                    existing is not None
                    and str(existing.get("state") or "").strip().lower() == MANIFEST_STATE_PROMOTED
                    and existing.get("content_sha256") == cleaned.content_sha256
                ):
                    skipped += 1
                    processed.append(
                        {
                            "doc_key": cleaned.doc_key,
                            "title": cleaned.title,
                            "filename": str(existing.get("filename") or filename),
                            "status": "skipped_promoted",
                        }
                    )
                    continue

                if (
                    existing is not None
                    and existing.get("content_sha256") == cleaned.content_sha256
                    and existing.get("filename") == filename
                    and target_path.is_file()
                ):
                    unchanged += 1
                    processed.append(
                        {
                            "doc_key": cleaned.doc_key,
                            "title": cleaned.title,
                            "filename": filename,
                            "empty_content": cleaned.empty_content,
                            "status": "unchanged",
                        }
                    )
                    continue

                if budget is None:
                    budget = _StagedArchiveBudget(self.root_dir)
                previous_filename = existing.get("filename") if existing is not None else None
                obsolete = (
                    previous_filename
                    if isinstance(previous_filename, str)
                    and previous_filename != filename
                    and filename_refs[previous_filename] == 1
                    and previous_filename in budget.sizes
                    else ""
                )
                if not budget.reserve(filename, len(cleaned.markdown_text.encode("utf-8")), obsolete=obsolete):
                    skipped += 1
                    processed.append(
                        {
                            "doc_key": cleaned.doc_key,
                            "title": cleaned.title,
                            "filename": filename,
                            "status": "skipped_archive_limit",
                        }
                    )
                    continue

                backup_path = None
                if target_path.exists() or target_path.is_symlink():
                    backup_path = _backup_archive_file(target_path)
                try:
                    atomic_write_text(target_path, cleaned.markdown_text, mode=0o600)
                except BaseException:
                    if backup_path is not None:
                        _remove_archive_file(backup_path)
                    raise

                if backup_path is None:
                    rollback.callback(_remove_archive_file, target_path)
                else:
                    rollback.callback(_restore_archive_file, backup_path, target_path)
                    cleanup_paths.append(backup_path)
                if obsolete:
                    old_path = self.root_dir / obsolete
                    old_backup = old_path.rename(self.root_dir / f".ingest-{uuid4().hex}.bak")
                    rollback.callback(_restore_archive_file, old_backup, old_path)
                    cleanup_paths.append(old_backup)
                if isinstance(previous_filename, str):
                    filename_refs[previous_filename] -= 1
                filename_refs[filename] += 1
                if existing is not None:
                    updated += 1
                    status = "updated"
                else:
                    created += 1
                    status = "created"

                manifest[cleaned.doc_key] = {
                    "doc_key": cleaned.doc_key,
                    "article_id": cleaned.article_id,
                    "article_index": cleaned.article_index,
                    "title": cleaned.title,
                    "source": cleaned.source,
                    "author": cleaned.author,
                    "digest": cleaned.digest,
                    "update_time": cleaned.update_time,
                    "update_timestamp": cleaned.update_timestamp,
                    "origin_source": cleaned.origin_source,
                    "content_sha256": cleaned.content_sha256,
                    "empty_content": cleaned.empty_content,
                    "char_count": len(cleaned.body_markdown),
                    "filename": filename,
                    "fetched_at": cleaned.fetched_at,
                    "state": MANIFEST_STATE_STAGED,
                }
                processed.append(
                    {
                        "doc_key": cleaned.doc_key,
                        "title": cleaned.title,
                        "filename": filename,
                        "empty_content": cleaned.empty_content,
                        "char_count": len(cleaned.body_markdown),
                        "status": status,
                    }
                )

            if created or updated or not self.manifest_path.is_file():
                self._save_manifest_unlocked(manifest)
            rollback.pop_all()

            for path in cleanup_paths:
                _remove_archive_file(path)

            active_total = _active_manifest_count(manifest)
            _append_rotating_jsonl(
                directory_fd,
                self.runs_log_path.name,
                {
                    "ts": fetched_at,
                    "sync_run_id": sync_run_id or "",
                    "received": len(articles),
                    "created": created,
                    "updated": updated,
                    "unchanged": unchanged,
                    "skipped": skipped,
                    "total_stored": active_total,
                },
                already_locked=True,
            )

            return ArticleIngestSummary(
                created=created,
                updated=updated,
                unchanged=unchanged,
                skipped=skipped,
                total_stored=active_total,
                articles_dir=str(self.root_dir),
                processed=processed,
            )

    def list_articles(
        self,
        *,
        limit: int = 50,
        include_empty: bool = True,
        include_tombstones: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            manifest = self._load_manifest_unlocked()
        all_items = [
            item
            for item in manifest.values()
            if include_tombstones
            or str(item.get("state") or MANIFEST_STATE_STAGED).strip().lower() not in _TOMBSTONE_STATES
        ]
        all_items.sort(
            key=lambda item: (
                int(item.get("update_timestamp") or 0),
                str(item.get("fetched_at") or ""),
                str(item.get("doc_key") or ""),
            ),
            reverse=True,
        )
        non_empty_count = sum(1 for item in all_items if not item.get("empty_content"))
        empty_count = len(all_items) - non_empty_count
        filtered = (
            all_items
            if include_empty
            else [item for item in all_items if not item.get("empty_content")]
        )
        return {
            "total_count": len(all_items),
            "non_empty_count": non_empty_count,
            "empty_count": empty_count,
            "articles_dir": str(self.root_dir),
            "count": len(filtered[:limit]),
            "articles": filtered[:limit],
        }
