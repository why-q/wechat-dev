"""Shared helpers and data types for corpus promotion and rebuild workflows."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import logging
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import Any

import yaml

from .articles import _COLLAPSE_DASH_RE, _SAFE_SLUG_STRIP_RE
from .asset_restore import corpus_index_mutation_request
from .knowledge_corpus import _open_corpus_directory
from .presets import split_frontmatter
from .shared import _append_rotating_jsonl

UTC_PLUS_8 = timezone(timedelta(hours=8))

_LOGGER = logging.getLogger("uvicorn.error")

VALID_PROMOTE_TARGETS = frozenset({"tier2", "preset", "background"})

VALID_CORPUS_MOVE_TARGETS = frozenset({"tier2", "background"})

_PRESET_BODY_MAX_CHARS = 3000

_UNSAFE_CORPUS_TITLE_RE = re.compile(r'[/\\:*?"<>|\x00-\x1f\x7f]+')

BuildIndexFn = Callable[..., tuple[int, int]]

ReloadIndexFn = Callable[[Path], bool]

PresetLlmFn = Callable[[str, str], dict[str, Any]]

def _now_utc8_iso() -> str:
    return datetime.now(UTC_PLUS_8).isoformat(timespec="seconds")

@contextmanager
def _lock_corpus_writes(
    root: Path, *, db_path: Path | None = None, index_mutation: bool = False,
) -> Iterator[None]:
    absolute = Path(os.path.abspath(root))
    if root.resolve() != absolute:
        raise OSError("unsafe_asset_path")
    root = absolute
    # A sibling file keeps the lock stable when an initially absent corpus is created or rolled back.
    name = hashlib.sha256(os.fsencode(root.name)).hexdigest()
    with _open_corpus_directory(root.parent, create=True) as parent_fd:
        fd = os.open(
            f".corpus-write-{name}.lock",
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=parent_fd,
        )
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("unsafe_corpus_lock")
            fcntl.flock(fd, fcntl.LOCK_EX)
            if index_mutation and db_path is not None:
                with corpus_index_mutation_request(db_path):
                    yield
            else:
                yield
        finally:
            os.close(fd)

def _append_audit_jsonl(path: Path, record: dict[str, Any]) -> None:
    with _open_corpus_directory(path.parent, create=True) as directory_fd:
        _append_rotating_jsonl(directory_fd, path.name, record)

def safe_promoted_filename(prefix: str, title: str, *, seed: str = "") -> str:
    """Build a deterministic, traversal-safe `0. ...md` or `9. ...md` filename."""
    clean_prefix = "0." if prefix.startswith("0") else "9."
    clean_title = re.sub(r"^(?:0|1|9)\.\s*", "", str(title or "").strip())
    slug = _SAFE_SLUG_STRIP_RE.sub("-", clean_title).strip("-_")
    slug = _COLLAPSE_DASH_RE.sub("-", slug)[:44].rstrip("-_") or "doc"
    short_hash = hashlib.sha256(f"{clean_prefix}:{clean_title}:{seed}".encode("utf-8")).hexdigest()[:6]
    return f"{clean_prefix} {slug}-{short_hash}.md"

def _normalize_corpus_prefix(prefix: str) -> str:
    clean = str(prefix or "").strip()
    if clean in {"0", "0."}:
        return "0."
    if clean in {"9", "9."}:
        return "9."
    raise ValueError(f"仅支持 0. 或 9. 前缀：{prefix!r}")

def _validate_corpus_filename(filename: str) -> str:
    clean_name = str(filename or "").strip()
    if (
        not clean_name
        or "/" in clean_name
        or "\\" in clean_name
        or ".." in clean_name
        or clean_name.startswith(".")
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in clean_name)
        or not clean_name.lower().endswith(".md")
    ):
        raise ValueError(f"非法语料文件名：{filename!r}")
    stem = clean_name[:-3]
    if not stem.startswith(("0.", "9.")) or not stem[2:].strip():
        raise ValueError(f"语料文件名必须以 `0.` 或 `9.` 开头并包含标题：{filename!r}")
    return clean_name

def _build_created_corpus_filename(prefix: str, title: str) -> str:
    clean_prefix = _normalize_corpus_prefix(prefix)
    stripped = re.sub(r"^(?:0|1|9)\.\s*", "", str(title or "").strip())
    sanitized = stripped.replace("..", "")
    sanitized = _UNSAFE_CORPUS_TITLE_RE.sub(" ", sanitized)
    sanitized = " ".join(sanitized.split()).strip(" .")
    if len(sanitized) > 60:
        sanitized = sanitized[:60].rstrip(" .")
    if sanitized:
        return _validate_corpus_filename(f"{clean_prefix} {sanitized}.md")
    return _validate_corpus_filename(safe_promoted_filename(clean_prefix, str(title or "")))

def _validate_corpus_markdown(raw_markdown: str) -> str:
    if not isinstance(raw_markdown, str):
        raise ValueError("Markdown 内容必须为字符串")
    normalized = raw_markdown.lstrip("\ufeff")
    if not normalized.strip():
        raise ValueError("Markdown 内容不能为空")
    try:
        _, body = split_frontmatter(normalized)
    except yaml.YAMLError as exc:
        raise ValueError(f"Frontmatter YAML 解析失败：{exc}") from None
    if not body.strip():
        raise ValueError("Markdown 正文不能为空")
    return normalized if normalized.endswith("\n") else (normalized + "\n")

def _atomic_create_new_text(
    target: Path,
    content: str,
    *,
    mode: int = 0o600,
    dir_mode: int = 0o700,
) -> Path:
    """Atomically create a new UTF-8 file without overwriting an existing path."""
    parent = target.parent
    parent_existed = parent.exists()
    parent.mkdir(parents=True, exist_ok=True)
    if not parent_existed:
        try:
            os.chmod(parent, dir_mode)
        except OSError:
            pass
    if target.is_symlink() or target.exists():
        raise FileExistsError(f"目标文件已存在：{target.name}")

    fd, tmp_name = tempfile.mkstemp(
        dir=str(parent),
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    file_obj = None
    try:
        try:
            os.fchmod(fd, mode)
        except OSError:
            pass
        file_obj = os.fdopen(fd, "w", encoding="utf-8")
        fd = -1
        file_obj.write(content)
        file_obj.flush()
        os.fsync(file_obj.fileno())
        file_obj.close()
        file_obj = None
        try:
            os.link(tmp_path, target)
        except FileExistsError:
            raise FileExistsError(f"目标文件已存在：{target.name}") from None
        except OSError:
            if target.is_symlink() or target.exists():
                raise FileExistsError(f"目标文件已存在：{target.name}") from None
            os.replace(tmp_path, target)
        else:
            tmp_path.unlink(missing_ok=True)
    except BaseException:
        if file_obj is not None:
            try:
                file_obj.close()
            except OSError:
                pass
        elif fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        tmp_path.unlink(missing_ok=True)
        raise
    return target

def _render_promoted_markdown(
    *,
    title: str,
    source_url: str,
    body: str,
    author: str = "",
    published: str = "",
    actor: str = "",
    promoted_from: str = "",
) -> str:
    fm_data: dict[str, Any] = {
        "title": title,
        "source": source_url,
    }
    if author:
        fm_data["author"] = author
    if published:
        fm_data["published"] = published
    fm_data["promoted_at"] = _now_utc8_iso()
    if actor:
        fm_data["promoted_by"] = actor
    if promoted_from:
        fm_data["promoted_from"] = promoted_from

    fm_yaml = yaml.safe_dump(
        fm_data,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    ).strip()
    clean_body = body.strip()
    return f"---\n{fm_yaml}\n---\n\n{clean_body}\n"

@dataclass(frozen=True)
class PromotionOutcome:
    """Result summary of promoting one or more staged Markdown documents."""

    ok: bool
    target: str
    promoted_count: int
    skipped_count: int
    target_files: tuple[str, ...]
    draft_ids: tuple[int, ...]
    rebuild_triggered: bool
    errors: tuple[str, ...]

@dataclass(frozen=True)
class CorpusMoveOutcome:
    """Result summary of moving one or more `0.` / `9.` corpus files between layers."""

    ok: bool
    target: str
    moved_count: int
    skipped_count: int
    conflict_count: int
    invalid_count: int
    moved_files: tuple[tuple[str, str], ...]
    rebuild_triggered: bool
    errors: tuple[str, ...]

@dataclass(frozen=True)
class IndexRebuildStatus:
    """Snapshot of the background Tier 2 vector index rebuild worker."""

    state: str = "idle"  # idle | running | succeeded | failed
    started_at: str = ""
    finished_at: str = ""
    duration_ms: int = 0
    doc_count: int = 0
    chunk_count: int = 0
    trigger_reason: str = ""
    error_message: str = ""
    pending_rerun: bool = False
