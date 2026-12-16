"""Cleaner and CLI for Obsidian Web Clipper Markdown exports of WeChat articles.

Normalizes Obsidian Web Clipper frontmatter, backfills ``author`` and
``published`` from WeChat bylines, removes images/editorial credits/UI chrome,
repairs Clipper escape artifacts (e.g. ``\\_`` in emails), and promotes clear
WeChat section headers to ``##`` headings ready for future RAG chunking.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date, datetime
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Any

import yaml

from .articles import (
    _ADJACENT_BOLD_RE,
    _COLLAPSE_DASH_RE,
    _EMPTY_EMPHASIS_LINE_RE,
    _EMPTY_MD_LINK_RE,
    _ESCAPED_ORDERED_LIST_RE,
    _MD_IMAGE_RE,
    _MULTI_BLANK_LINES_RE,
    _SAFE_SLUG_STRIP_RE,
    _SPLIT_BOLD_SPACE_RE,
    _ZERO_WIDTH_RE,
    _extract_whole_line_bold,
    _is_promotable_pseudo_heading,
    _is_wechat_chrome_text,
    _normalize_article_url,
    _normalize_title_compare,
)
from .policies import PolicyCatalog
from .shared import FRONTMATTER_RE, atomic_write_text, load_env_map

# Obsidian Web Clipper WeChat byline: "汕头大学图书馆 *Nov 12, 2026, 2:57 PM*"
_WECHAT_BYLINE_EN_RE = re.compile(
    r"^(?P<author>[^*\n]{1,40}?)\s+\*(?P<dt>[A-Z][a-z]{2,8}\s+\d{1,2},\s+\d{4}(?:,\s+\d{1,2}:\d{2}\s*[AP]M)?)\*\s*$"
)
_WECHAT_BYLINE_ISO_RE = re.compile(
    r"^(?P<author>[^*\n]{1,40}?)\s+\*(?P<dt>\d{4}[-/.]\d{1,2}[-/.]\d{1,2}(?:\s+\d{1,2}:\d{2})?)\*\s*$"
)
_CN_DATE_RE = re.compile(r"^(?P<y>20\d{2})年(?P<m>\d{1,2})月(?P<d>\d{1,2})日$")

# Broken Clipper escapes inside emails/identifiers/URLs: o\_refslib@stu.edu.cn
_ESCAPED_UNDERSCORE_TOKEN_RE = re.compile(r"(?<=[\w./-])\\_(?=[\w./-])")
_BOLD_COLON_SPACE_RE = re.compile(r"\*\*\s+([：:])")
_CJK_INTER_SPACE_RE = re.compile(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])")

# Editorial credits footer & Clipper chrome
_KNOWN_CREDIT_ROLES = frozenset(
    {
        "文案",
        "排版",
        "编辑",
        "责编",
        "美编",
        "摄影",
        "图源",
        "图片",
        "素材",
        "来源",
        "审校",
        "校对",
        "初审",
        "复审",
        "终审",
        "审核",
        "供稿",
        "撰稿",
        "统筹",
        "监制",
    }
)
_EDITORIAL_CREDIT_RE = re.compile(
    r"^(?P<role>文案|排版|编辑|责编|美编|摄影|图源|图片|素材|来源|审校|校对|初审|复审|终审|审核|供稿|撰稿|统筹|监制)\s*(?P<sep>[|｜:：])\s*(?P<value>.*)$"
)
_CUSTOM_CREDIT_SPLIT_RE = re.compile(r"^(?P<role>[^|｜:：\s]{1,16})\s*(?P<sep>[|｜:：])\s*(?P<value>.*)$")
_UNAMBIGUOUS_CREDIT_ROLES = frozenset(
    {
        "文案",
        "排版",
        "责编",
        "美编",
        "摄影",
        "图源",
        "审校",
        "校对",
        "初审",
        "复审",
        "终审",
        "供稿",
        "撰稿",
        "统筹",
        "监制",
    }
)
_CLIPPER_CHROME_PATTERNS = (
    re.compile(r"^Read\s+more\.?$", re.IGNORECASE),
    re.compile(r"^阅读原文$"),
    re.compile(r"^点击[“\"']?阅读原文[”\"']?.*$"),
    re.compile(r"^汕头大学图书馆宗旨$"),
)

# Split bold step number like "**01**" followed by "**平台登录**"
_STEP_NUMBER_RE = re.compile(r"^(?:0?\d{1,2}|[一二三四五六七八九十]+)$")
# Bold heading with parenthetical suffix: only drop purely casual filler like "（超简单！）"
_BOLD_HEADING_WITH_PAREN_RE = re.compile(r"^\*\*([^*]{2,18})\*\*\s*[（(]([^）)]{1,24})[）)]$")
_CASUAL_PAREN_FILLER_RE = re.compile(
    r"^(?:超简单|很简单|超方便|必看|重点|福利|速看|干货|划重点|太棒了|快来看看|快收藏|免费参加|免费参与|名额有限|限时福利)[!！~～]*$"
)
# Plain standalone short section labels immediately preceding a list
_PLAIN_LIST_HEADINGS = frozenset(
    {"温馨提示", "注意事项", "相关要求", "活动亮点", "参与方式", "预约方式", "签到规则", "联系方式"}
)
_LIST_LINE_RE = re.compile(r"^(?:[-*+]\s+|\d+[.、]\s*)")


@dataclass(frozen=True)
class CleanedObsidianArticle:
    """Result of cleaning one Obsidian Web Clipper Markdown file."""

    title: str
    source: str
    author: str
    published: str
    description: str
    content_sha256: str
    empty_content: bool
    body_markdown: str
    markdown_text: str
    removed_images: int
    removed_chrome_lines: int


class _NoAliasSafeLoader(yaml.SafeLoader):
    """YAML SafeLoader that rejects alias expansion to prevent alias/cycle DoS."""

    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.AliasEvent):
            raise yaml.YAMLError("YAML aliases are not allowed in frontmatter")
        return super().compose_node(parent, index)

    def construct_yaml_timestamp(self, node: yaml.Node) -> date | str:
        if isinstance(node, yaml.ScalarNode) and not self.timestamp_regexp.match(node.value):
            return node.value
        try:
            return super().construct_yaml_timestamp(node)
        except ValueError:
            return self.construct_scalar(node)


_NoAliasSafeLoader.add_constructor(
    "tag:yaml.org,2002:timestamp", _NoAliasSafeLoader.construct_yaml_timestamp
)


def _stringify_yaml_scalar(
    value: object,
    seen: set[int] | None = None,
    depth: int = 0,
) -> str:
    if value is None or depth >= 16:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, list):
        if seen is None:
            seen = set()
        obj_id = id(value)
        if obj_id in seen:
            return ""
        seen.add(obj_id)
        parts = [_stringify_yaml_scalar(item, seen=seen, depth=depth + 1) for item in value]
        return ", ".join(p for p in parts if p)
    return " ".join(_ZERO_WIDTH_RE.sub("", str(value)).replace("\xa0", " ").split()).strip()


def _parse_cn_date(raw: str) -> str:
    match = _CN_DATE_RE.fullmatch(raw)
    if not match:
        return ""
    year, month, day = map(int, match.groups())
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return ""


def _parse_en_or_iso_date(raw: str) -> str:
    cleaned = raw.strip()
    try:
        return datetime.fromisoformat(cleaned).date().isoformat()
    except ValueError:
        pass
    for fmt in (
        "%b %d, %Y, %I:%M %p",
        "%B %d, %Y, %I:%M %p",
        "%b %d, %Y",
        "%B %d, %Y",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
        "%Y/%m/%d %H:%M",
        "%Y/%m/%d",
        "%Y.%m.%d",
    ):
        try:
            return datetime.strptime(cleaned, fmt).date().isoformat()
        except ValueError:
            continue
    return ""


def _parse_frontmatter_date(value: object) -> str:
    if isinstance(value, date):
        return _stringify_yaml_scalar(value)
    if isinstance(value, str):
        text = _stringify_yaml_scalar(value)
        if text:
            parsed = _parse_cn_date(text) or _parse_en_or_iso_date(text)
            # Keep valid ISO timestamps stable for existing archive fingerprints.
            return text if parsed and text.startswith(parsed) else parsed
    return ""


def _split_obsidian_frontmatter(raw_md: str) -> tuple[dict[str, Any], str]:
    normalized = raw_md.lstrip("\ufeff")
    match = FRONTMATTER_RE.match(normalized)
    if not match:
        return {}, normalized
    fm_text = match.group(1) or ""
    body = normalized[match.end() :]
    try:
        parsed = yaml.load(fm_text, Loader=_NoAliasSafeLoader)
    except yaml.YAMLError:
        parsed = {}
    return (parsed if isinstance(parsed, dict) else {}), body


def _parse_editorial_credit(
    line: str,
    *,
    allowed_roles: frozenset[str] | None = None,
) -> tuple[str, str, str] | None:
    """Parse a short WeChat editorial credit line (rejecting prose sentences)."""
    plain = line.strip().strip("*_~` ")
    match = _EDITORIAL_CREDIT_RE.match(plain)
    if match is None and allowed_roles is not None:
        custom_match = _CUSTOM_CREDIT_SPLIT_RE.match(plain)
        if custom_match is not None and custom_match.group("role") in allowed_roles:
            match = custom_match
    if match is None:
        return None
    role = match.group("role")
    sep = match.group("sep")
    value = match.group("value").strip()
    if len(value) > 30 or any(ch in value for ch in "。！？!?"):
        return None
    return role, sep, value


def _is_clipper_chrome(line: str, *, cleaning_cfg: Any = None) -> bool:
    stripped = line.strip()
    if not stripped:
        return False
    if _is_wechat_chrome_text(stripped):
        return True
    plain = stripped.strip("*_~` ")
    if cleaning_cfg is not None:
        return bool(cleaning_cfg.is_chrome_line(plain))
    return any(pattern.match(plain) for pattern in _CLIPPER_CHROME_PATTERNS)


def _matches_title_or_prefixed_title(line: str, target_title: str) -> bool:
    if not target_title:
        return False
    norm = _normalize_title_compare(line)
    if norm == target_title:
        return True
    # Handle prefixed headings like "## 通知 | 图书馆开放24小时阅览区"
    raw = re.sub(r"^#{1,6}\s+", "", line.strip()).strip("*_~` ")
    for sep in ("|", "｜"):
        if sep in raw:
            suffix = raw.split(sep, 1)[1]
            if _normalize_title_compare(suffix) == target_title:
                return True
    return False


def clean_obsidian_clipper_markdown(
    raw_md: str,
    *,
    fallback_title: str = "",
    policy_catalog: Any = None,
) -> CleanedObsidianArticle:
    """Clean an Obsidian Web Clipper Markdown file exported from WeChat."""
    cleaning_cfg = policy_catalog.article_cleaning_rules if policy_catalog is not None else None
    unambiguous_credit_roles = (
        cleaning_cfg.unambiguous_credit_roles
        if cleaning_cfg is not None
        else _UNAMBIGUOUS_CREDIT_ROLES
    )
    plain_list_headings = (
        cleaning_cfg.plain_list_headings
        if cleaning_cfg is not None
        else _PLAIN_LIST_HEADINGS
    )
    excluded_headings = (
        cleaning_cfg.excluded_pseudo_headings
        if cleaning_cfg is not None
        else None
    )

    fm, raw_body = _split_obsidian_frontmatter(raw_md)

    title = _stringify_yaml_scalar(fm.get("title")) or _stringify_yaml_scalar(fallback_title)
    source = _normalize_article_url(fm.get("source"))
    author = _stringify_yaml_scalar(fm.get("author"))
    published = _parse_frontmatter_date(fm.get("published"))
    created = _parse_frontmatter_date(fm.get("created"))
    description = _stringify_yaml_scalar(fm.get("description"))

    text = raw_body.replace("\r\n", "\n").replace("\r", "\n")
    text = _ZERO_WIDTH_RE.sub("", text).replace("\xa0", " ")

    text, removed_images = _MD_IMAGE_RE.subn("", text)
    text = _EMPTY_MD_LINK_RE.sub("", text)

    lines = [line.rstrip() for line in text.split("\n")]

    # Pass 1: extract WeChat byline (author + publish date) near the top and strip noise lines.
    non_empty_seen = 0
    seen_byline = False
    seen_body = False
    removed_chrome_lines = 0
    cleaned_lines: list[str] = []
    for line in lines:
        line = _ADJACENT_BOLD_RE.sub("", line)
        line = _SPLIT_BOLD_SPACE_RE.sub(r"\1", line)
        line = _ESCAPED_ORDERED_LIST_RE.sub(r"\1.\2", line)
        line = _ESCAPED_UNDERSCORE_TOKEN_RE.sub("_", line)
        line = _BOLD_COLON_SPACE_RE.sub(r"**\1", line)
        stripped = line.strip()
        if not stripped:
            cleaned_lines.append("")
            continue

        non_empty_seen += 1
        if non_empty_seen <= 3:
            byline_match = _WECHAT_BYLINE_EN_RE.match(stripped) or _WECHAT_BYLINE_ISO_RE.match(stripped)
            if byline_match:
                if not author:
                    author = byline_match.group("author").strip()
                parsed_dt = _parse_en_or_iso_date(byline_match.group("dt"))
                if parsed_dt and not published:
                    published = parsed_dt
                seen_byline = True
                seen_body = False
                removed_chrome_lines += 1
                continue

        if _is_clipper_chrome(stripped, cleaning_cfg=cleaning_cfg):
            removed_chrome_lines += 1
            continue
        if _EMPTY_EMPHASIS_LINE_RE.match(stripped) and stripped not in {"---", "***", "___"}:
            removed_chrome_lines += 1
            continue
        if seen_byline and not seen_body:
            header_credit = _parse_editorial_credit(
                stripped,
                allowed_roles=unambiguous_credit_roles,
            )
            if header_credit is not None:
                role, sep, _ = header_credit
                if sep in {"|", "｜"} or role in unambiguous_credit_roles:
                    removed_chrome_lines += 1
                    continue
        seen_body = True
        cleaned_lines.append(line)

    # Pass 1b: strip editorial credit lines only from the trailing footer block so
    # body lines starting with "审核："/"来源：" etc. are never destructively dropped.
    trailing_credits: list[tuple[int, str, str]] = []
    for rev_idx in range(len(cleaned_lines) - 1, -1, -1):
        stripped = cleaned_lines[rev_idx].strip()
        if not stripped:
            continue
        credit = _parse_editorial_credit(stripped, allowed_roles=unambiguous_credit_roles)
        if credit is None:
            break
        role, sep, _ = credit
        trailing_credits.append((rev_idx, role, sep))
    if trailing_credits and any(
        sep in {"|", "｜"} or role in unambiguous_credit_roles
        for _, role, sep in trailing_credits
    ):
        for rev_idx, _, _ in trailing_credits:
            cleaned_lines[rev_idx] = ""
            removed_chrome_lines += 1

    # Pass 2: drop duplicate or prefixed leading title across first 1-2 non-empty lines.
    target_title = _normalize_title_compare(title)
    if target_title:
        non_empty_indices = [idx for idx, line in enumerate(cleaned_lines) if line.strip()]
        if non_empty_indices:
            first_idx = non_empty_indices[0]
            if _matches_title_or_prefixed_title(cleaned_lines[first_idx], target_title):
                cleaned_lines[first_idx] = ""
            elif len(non_empty_indices) >= 2:
                second_idx = non_empty_indices[1]
                combined = _normalize_title_compare(cleaned_lines[first_idx]) + _normalize_title_compare(
                    cleaned_lines[second_idx]
                )
                if combined == target_title:
                    cleaned_lines[first_idx] = ""
                    cleaned_lines[second_idx] = ""

    # Fallback: infer published date from trailing Chinese signature date (e.g. "2026年11月12日").
    if not published:
        tail_non_empty = [line.strip() for line in cleaned_lines if line.strip()][-4:]
        for tail_line in reversed(tail_non_empty):
            published = _parse_cn_date(tail_line)
            if published:
                break

    # Detect template-wide bold
    non_empty_lines = [line for line in cleaned_lines if line.strip()]
    whole_bold_count = sum(1 for line in non_empty_lines if _extract_whole_line_bold(line) is not None)
    global_bold = len(non_empty_lines) >= 6 and (whole_bold_count / len(non_empty_lines)) >= 0.65

    # Pass 3: merge split bold step headers & promote section headings for MarkdownNodeParser.
    final_lines: list[str] = []
    seen_h2 = False
    idx = 0
    total_lines = len(cleaned_lines)
    while idx < total_lines:
        line = cleaned_lines[idx]
        stripped = line.strip()
        if not stripped:
            final_lines.append("")
            idx += 1
            continue

        if stripped.startswith("## "):
            seen_h2 = True

        # Find next non-empty line index
        next_idx = idx + 1
        while next_idx < total_lines and not cleaned_lines[next_idx].strip():
            next_idx += 1
        next_line = cleaned_lines[next_idx].strip() if next_idx < total_lines else ""

        # Case A: "**01**" followed by "**平台登录**" -> "### 01 平台登录" (under H2) or "## 01 平台登录"
        inner_bold = _extract_whole_line_bold(stripped)
        if inner_bold is not None and _STEP_NUMBER_RE.match(inner_bold) and next_line:
            next_bold = _extract_whole_line_bold(next_line)
            if next_bold and 2 <= len(next_bold) <= 20 and not any(ch in next_bold for ch in "。？！?!；;"):
                merged_label = _CJK_INTER_SPACE_RE.sub("", next_bold)
                prefix = "###" if seen_h2 else "##"
                final_lines.append(f"{prefix} {inner_bold} {merged_label}")
                if not seen_h2:
                    seen_h2 = True
                idx = next_idx + 1
                continue

        # Case B: "**参与方式** （超简单！）" -> "## 参与方式" (only drop casual filler;
        # preserve genuine parenthetical library rules like "（工作日 8:00-22:00）").
        paren_match = _BOLD_HEADING_WITH_PAREN_RE.match(stripped)
        if paren_match and next_line:
            heading_text = _CJK_INTER_SPACE_RE.sub("", paren_match.group(1).strip())
            paren_text = paren_match.group(2).strip()
            is_casual_filler = (
                cleaning_cfg.is_casual_paren_filler(paren_text)
                if cleaning_cfg is not None
                else (_CASUAL_PAREN_FILLER_RE.match(paren_text) is not None)
            )
            if (
                is_casual_filler
                and _is_promotable_pseudo_heading(
                    heading_text,
                    global_bold=global_bold,
                    excluded_pseudo_headings=excluded_headings,
                )
            ):
                final_lines.append(f"## {heading_text}")
                seen_h2 = True
                idx += 1
                continue

        # Case C: standalone whole-line bold heading or long bold paragraph
        if inner_bold is not None:
            compact_inner = _CJK_INTER_SPACE_RE.sub("", inner_bold)
            if next_line and _is_promotable_pseudo_heading(
                compact_inner,
                global_bold=global_bold,
                excluded_pseudo_headings=excluded_headings,
            ):
                final_lines.append(f"## {compact_inner}")
                seen_h2 = True
                idx += 1
                continue
            if global_bold or len(inner_bold) > 50:
                final_lines.append(inner_bold)
                idx += 1
                continue

        # Case D: plain standalone section label right before a list (e.g. "温馨提示\n\n- ...")
        if stripped in plain_list_headings and next_line and _LIST_LINE_RE.match(next_line):
            final_lines.append(f"## {stripped}")
            seen_h2 = True
            idx += 1
            continue

        final_lines.append(line)
        idx += 1

    body_markdown = _MULTI_BLANK_LINES_RE.sub("\n\n", "\n".join(final_lines)).strip()
    empty_content = not bool(body_markdown)
    resolved_title = title or "未命名文章"
    resolved_published = published or created

    fingerprint_payload = json.dumps(
        {
            "title": resolved_title,
            "source": source,
            "author": author,
            "published": resolved_published,
            "description": description,
            "body_markdown": body_markdown,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    content_sha256 = hashlib.sha256(fingerprint_payload.encode("utf-8")).hexdigest()

    frontmatter_data: dict[str, Any] = {
        "title": resolved_title,
        "source": source,
        "author": author,
        "published": resolved_published,
        "description": description,
        "origin_source": "obsidian_clipper",
        "content_sha256": content_sha256,
        "empty_content": empty_content,
    }
    frontmatter_yaml = yaml.safe_dump(
        frontmatter_data,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    ).strip()

    if body_markdown:
        markdown_text = f"---\n{frontmatter_yaml}\n---\n\n# {resolved_title}\n\n{body_markdown}\n"
    else:
        markdown_text = f"---\n{frontmatter_yaml}\n---\n\n# {resolved_title}\n"

    return CleanedObsidianArticle(
        title=resolved_title,
        source=source,
        author=author,
        published=resolved_published,
        description=description,
        content_sha256=content_sha256,
        empty_content=empty_content,
        body_markdown=body_markdown,
        markdown_text=markdown_text,
        removed_images=removed_images,
        removed_chrome_lines=removed_chrome_lines,
    )


def safe_obsidian_output_filename(
    article: CleanedObsidianArticle,
    *,
    include_content_hash: bool = False,
) -> str:
    """Build a deterministic, traversal-safe output filename for a cleaned article."""
    date_prefix = article.published[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", article.published) else "undated"
    seed = article.source or article.content_sha256
    key_hash = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8]
    slug = _SAFE_SLUG_STRIP_RE.sub("-", article.title).strip("-_")
    slug = _COLLAPSE_DASH_RE.sub("-", slug)[:48].rstrip("-_") or "article"
    stem = f"{date_prefix}_{key_hash}_{slug}"
    if include_content_hash:
        stem += f"_{article.content_sha256[:16]}"
    return f"{stem}.md"


def clean_obsidian_path(
    input_path: Path,
    output_dir: Path,
    *,
    keep_name: bool = False,
    dry_run: bool = False,
    policy_catalog: Any = None,
) -> list[dict[str, Any]]:
    """Clean a single Obsidian Markdown file or all ``*.md`` files in a directory."""
    source_path = Path(input_path)
    if source_path.is_file():
        files = [source_path]
    elif source_path.is_dir():
        files = sorted(
            p for p in source_path.glob("*.md") if p.is_file() and not p.name.startswith(".")
        )
    else:
        raise FileNotFoundError(f"input path does not exist: {source_path}")

    results: list[dict[str, Any]] = []
    for md_file in files:
        raw_text = md_file.read_text(encoding="utf-8")
        cleaned = clean_obsidian_clipper_markdown(
            raw_text,
            fallback_title=md_file.stem,
            policy_catalog=policy_catalog,
        )
        if keep_name:
            out_name = md_file.name
        else:
            out_name = safe_obsidian_output_filename(cleaned, include_content_hash=True)
        out_path = Path(output_dir) / out_name
        if not dry_run:
            atomic_write_text(out_path, cleaned.markdown_text, mode=0o644, dir_mode=0o755)
        results.append(
            {
                "input": str(md_file),
                "output": str(out_path),
                "title": cleaned.title,
                "author": cleaned.author,
                "published": cleaned.published,
                "source": cleaned.source,
                "char_count": len(cleaned.body_markdown),
                "empty_content": cleaned.empty_content,
                "removed_images": cleaned.removed_images,
                "removed_chrome_lines": cleaned.removed_chrome_lines,
                "dry_run": dry_run,
            }
        )
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Clean Obsidian Web Clipper WeChat Markdown files for RAG."
    )
    parser.add_argument("input", help="Path to a .md file or directory of .md files")
    parser.add_argument(
        "--out",
        required=True,
        help="Output directory for cleaned Markdown files",
    )
    parser.add_argument(
        "--keep-name",
        action="store_true",
        help="Keep original filenames instead of date_hash_title.md",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Analyze and print summary without writing files",
    )
    parser.add_argument(
        "--policies-dir",
        type=Path,
        help="Runtime policy directory (default: SUPPORT_POLICIES_DIR or policies beside the configured DB/log)",
    )
    parser.add_argument("--env-file", type=Path, help="Optional .env file for policy settings")
    args = parser.parse_args(argv)
    try:
        env_map = load_env_map(args.env_file)
    except (OSError, UnicodeError) as exc:
        parser.error(str(exc))
    policies_dir = args.policies_dir
    if policies_dir is not None and not policies_dir.is_dir():
        parser.error(f"--policies-dir is not a directory: {policies_dir}")
    if policies_dir is None:
        policies_raw = env_map.get("SUPPORT_POLICIES_DIR", "").strip()
        runtime_file = env_map.get("SUPPORT_DB_PATH", "").strip() or env_map.get("RELAY_LOG_PATH", "").strip()
        if policies_raw:
            policies_dir = Path(policies_raw)
        elif runtime_file:
            policies_dir = Path(runtime_file).parent / "policies"
    results = clean_obsidian_path(
        Path(args.input),
        Path(args.out),
        keep_name=args.keep_name,
        dry_run=args.dry_run,
        policy_catalog=PolicyCatalog.from_dir(policies_dir) if policies_dir is not None else None,
    )
    print(json.dumps({"count": len(results), "files": results}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
