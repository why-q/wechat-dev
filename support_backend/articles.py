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

from ._article_content import (
    ArticleArchiveError,
    ArticleIngestSummary,
    CleanedArticle,
    RawWeChatArticle,
    UTC_PLUS_8,
    _ADJACENT_BOLD_RE,
    _COLLAPSE_DASH_RE,
    _CONVERSION_OPTIONS,
    _CSS_IMPORTANT_RE,
    _DEFAULT_EXCLUDED_PSEUDO_HEADINGS,
    _EMPTY_EMPHASIS_LINE_RE,
    _EMPTY_MD_LINK_RE,
    _ESCAPED_ORDERED_LIST_RE,
    _FONT_SIZE_NUM_RE,
    _HIDDEN_STYLE_RE,
    _INHERIT_FONT_KEYWORDS,
    _MD_IMAGE_RE,
    _MULTI_BLANK_LINES_RE,
    _NOISE_TAGS,
    _NUMBERED_SECTION_RE,
    _RELATIVE_FONT_UNITS,
    _SAFE_SLUG_STRIP_RE,
    _SPLIT_BOLD_SPACE_RE,
    _WECHAT_CHROME_LINES,
    _WECHAT_CHROME_PATTERNS,
    _ZERO_WIDTH_RE,
    _clean_inline_text,
    _coerce_int,
    _date_prefix_from_timestamp,
    _extract_whole_line_bold,
    _format_utc8_iso,
    _inline_font_size_state,
    _is_hidden_tag,
    _is_promotable_pseudo_heading,
    _is_wechat_chrome_text,
    _merge_adjacent_bold_tags,
    _normalize_article_url,
    _normalize_title_compare,
    _now_utc8_iso,
    _preprocess_wechat_html,
    _strip_zero_font_size_content,
    clean_wechat_html_to_markdown,
    normalize_wechat_article_items,
    render_article_markdown,
    safe_article_filename,
)

_LOGGER = logging.getLogger(__name__)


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
