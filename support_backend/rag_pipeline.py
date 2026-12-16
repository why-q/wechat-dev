"""Automated RAG document routing, runtime corpus overlay, and async index hot-reload pipeline.

Promotes staged Markdown documents from ``SUPPORT_ARTICLES_DIR`` into:
- ``tier2``: writes ``0. <title>.md`` to ``SUPPORT_DYNAMIC_CORPUS_DIR`` and triggers
  coalesced background vector index rebuild + live ``Tier2KnowledgeResponder`` hot-reload.
- ``preset``: converts document via ``generate_preset_proposal`` into a ``1.`` draft in
  ``preset_drafts`` for dual AI+admin review on ``/dashboard/presets``.
- ``background``: writes ``9. <title>.md`` to ``SUPPORT_DYNAMIC_CORPUS_DIR`` (no rebuild).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import errno
import fcntl
import hashlib
import inspect
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
import threading
import time
from typing import Any

import yaml

from .articles import (
    ArticleArchiveError,
    ArticleArchiveStore,
    _COLLAPSE_DASH_RE,
    _SAFE_SLUG_STRIP_RE,
    _normalize_article_url,
)
from .asset_restore import (
    acknowledge_corpus_index_mutation,
    acknowledge_corpus_index_rebuild,
    corpus_index_mutation_request,
    fsync_asset_directory,
    pending_corpus_index_mutation,
    pending_corpus_index_rebuild,
)
from .assets_migration import resolve_active_corpus_dirs
from .dashboard_rag import (
    MarkdownEditConflictError,
    _has_real_staged_body,
    markdown_edit_revision,
    mark_staged_files_promoted,
    read_corpus_markdown_file,
)
from .db import SupportStore
from .knowledge import (
    KnowledgeError,
    _INDEX_RESTORE_GENERATION_FILE,
    _open_corpus_directory,
    _open_corpus_file,
    build_tier2_index,
    tier2_index_restore_generation,
)
from .preset_workflow import generate_preset_proposal
from .presets import PresetCatalog, split_frontmatter
from .runtime_logs import format_exception_detail, log_error, log_info
from .shared import _append_rotating_jsonl, atomic_write_text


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
    with _open_corpus_directory(root) as directory_fd:
        fcntl.flock(directory_fd, fcntl.LOCK_EX)
        if index_mutation and db_path is not None:
            with corpus_index_mutation_request(db_path):
                yield
        else:
            yield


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


class RagPromotionManager:
    """Coordinates staged document promotion, dynamic corpus overlay, and async index hot-reload."""

    def __init__(
        self,
        *,
        corpus_dir: Path,
        dynamic_corpus_dir: Path,
        runtime_index_dir: Path,
        staged_dir: Path,
        build_index_fn: BuildIndexFn | None = None,
        reload_index_fn: ReloadIndexFn | None = None,
        model_router: Any = None,
        db_path: Path | None = None,
    ) -> None:
        self.corpus_dir = Path(corpus_dir)
        self.dynamic_corpus_dir = Path(dynamic_corpus_dir)
        self.runtime_index_dir = Path(runtime_index_dir)
        self.staged_dir = Path(staged_dir)
        self._build_index_fn = build_index_fn or build_tier2_index
        self._uses_default_builder = build_index_fn is None
        self._reload_index_fn = reload_index_fn
        self._model_router = model_router
        self.db_path = Path(db_path) if db_path is not None else None
        self._lock = threading.Lock()
        self._status = IndexRebuildStatus()
        self._running = False
        self._pending_rerun = False
        self._pending_reason = ""
        self._worker_thread: threading.Thread | None = None

    def _resolve_model_router(self) -> Any:
        if self._model_router is not None:
            return self._model_router
        owner = getattr(self._reload_index_fn, "__self__", None)
        return getattr(owner, "model_router", None)

    def get_rebuild_status(self) -> IndexRebuildStatus:
        with self._lock:
            return self._status

    def wait_for_idle(self, timeout: float = 10.0) -> IndexRebuildStatus:
        """Wait for any in-flight background rebuild thread (primarily for tests)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                thread = self._worker_thread
                running = self._running
            if not running or thread is None:
                break
            thread.join(timeout=0.1)
        return self.get_rebuild_status()

    def _run_rebuild_loop(self, initial_reason: str) -> None:
        reason = initial_reason
        started_mono = time.monotonic()
        started_iso = _now_utc8_iso()
        completed_cleanly = False
        try:
            while True:
                started_mono = time.monotonic()
                started_iso = _now_utc8_iso()
                with self._lock:
                    self._status = IndexRebuildStatus(
                        state="running",
                        started_at=started_iso,
                        trigger_reason=reason,
                        pending_rerun=self._pending_rerun,
                    )
                log_info(
                    "rag",
                    "rag.rebuild_start",
                    f"启动 Tier 2 向量索引重建（reason={reason}）",
                    flow_stage="知识库 → 启动向量索引重建",
                    detail={"reason": reason},
                )
                try:
                    eff_corpus_dir, eff_dynamic_dir = resolve_active_corpus_dirs(
                        self.corpus_dir,
                        self.dynamic_corpus_dir,
                    )
                    build_kwargs: dict[str, Any] = {
                        "corpus_dir": eff_corpus_dir,
                        "index_dir": self.runtime_index_dir,
                        "dynamic_corpus_dir": eff_dynamic_dir,
                    }
                    restore_generation = (
                        pending_corpus_index_rebuild(self.db_path) if self.db_path is not None else None
                    )
                    mutation_request = (
                        pending_corpus_index_mutation(
                            self.db_path,
                            published_generation=tier2_index_restore_generation(self.runtime_index_dir) or 0,
                        )
                        if self.db_path is not None
                        else None
                    )
                    try:
                        sig = inspect.signature(self._build_index_fn)
                    except (TypeError, ValueError):
                        sig = None
                    accepts_kwargs = sig is not None and any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                    )
                    accepts_restore_generation = self._uses_default_builder or (
                        sig is not None and (
                            "restore_generation" in sig.parameters or accepts_kwargs
                        )
                    )
                    if restore_generation is not None and accepts_restore_generation:
                        build_kwargs["restore_generation"] = restore_generation
                    router = self._resolve_model_router()
                    if router is not None and sig is not None and (
                        "model_router" in sig.parameters or accepts_kwargs
                    ):
                        build_kwargs["model_router"] = router
                    if self._uses_default_builder:
                        build_kwargs["reload_index_fn"] = self._reload_index_fn
                    doc_count, chunk_count = self._build_index_fn(**build_kwargs)
                    if not self._uses_default_builder and self._reload_index_fn is not None:
                        reloaded = self._reload_index_fn(self.runtime_index_dir)
                        if reloaded is False:
                            raise KnowledgeError(
                                "index_reload_failed",
                                "向量索引已重建，但热加载到在线检索器失败，请检查索引目录与 Embedding 配置",
                            )
                        if restore_generation is not None:
                            atomic_write_text(
                                self.runtime_index_dir / _INDEX_RESTORE_GENERATION_FILE,
                                f"{restore_generation}\n",
                            )
                            fsync_asset_directory(self.runtime_index_dir)
                    if self.db_path is not None and self._reload_index_fn is not None:
                        if (
                            restore_generation is not None
                            and tier2_index_restore_generation(self.runtime_index_dir) == restore_generation
                        ):
                            acknowledge_corpus_index_rebuild(self.db_path, restore_generation)
                        if mutation_request is not None:
                            acknowledge_corpus_index_mutation(self.db_path, mutation_request)
                    duration_ms = round((time.monotonic() - started_mono) * 1000)
                    finished_iso = _now_utc8_iso()
                    log_info(
                        "rag",
                        "rag.rebuild_ok",
                        f"Tier 2 向量索引重建并热重载完成（docs={doc_count}，chunks={chunk_count}）",
                        flow_stage="知识库 → 索引热重载完成",
                        duration_ms=duration_ms,
                        detail={"reason": reason, "doc_count": doc_count, "chunk_count": chunk_count},
                        also_stdlib=False,
                    )
                    _LOGGER.info(
                        "Tier 2 vector index rebuilt and hot-reloaded: reason=%s docs=%d chunks=%d duration_ms=%d",
                        reason,
                        doc_count,
                        chunk_count,
                        duration_ms,
                        extra={"_runtime_log_recorded": True},
                    )
                    with self._lock:
                        rerun = self._pending_rerun
                        next_reason = self._pending_reason or "coalesced_update"
                        self._pending_rerun = False
                        self._pending_reason = ""
                        if not rerun:
                            self._running = False
                            self._worker_thread = None
                            self._status = IndexRebuildStatus(
                                state="succeeded",
                                started_at=started_iso,
                                finished_at=finished_iso,
                                duration_ms=duration_ms,
                                doc_count=doc_count,
                                chunk_count=chunk_count,
                                trigger_reason=reason,
                                pending_rerun=False,
                            )
                            completed_cleanly = True
                            return
                        reason = next_reason
                except Exception as exc:
                    duration_ms = round((time.monotonic() - started_mono) * 1000)
                    finished_iso = _now_utc8_iso()
                    safe_error = (
                        exc.message
                        if isinstance(exc, KnowledgeError)
                        else f"{type(exc).__name__}: 索引重建失败，请检查日志与 Embedding 配置"
                    )
                    log_error(
                        "rag",
                        "rag.rebuild_failed",
                        f"Tier 2 向量索引重建失败（reason={reason}：{type(exc).__name__}）",
                        flow_stage="知识库 → 索引重建失败",
                        duration_ms=duration_ms,
                        detail={**format_exception_detail(exc), "reason": reason},
                        also_stdlib=False,
                    )
                    _LOGGER.warning(
                        "Tier 2 vector index rebuild failed: reason=%s error_type=%s duration_ms=%d",
                        reason,
                        type(exc).__name__,
                        duration_ms,
                        extra={"_runtime_log_recorded": True},
                    )
                    with self._lock:
                        rerun = self._pending_rerun
                        next_reason = self._pending_reason or "coalesced_retry"
                        self._pending_rerun = False
                        self._pending_reason = ""
                        if not rerun:
                            self._running = False
                            self._worker_thread = None
                            self._status = IndexRebuildStatus(
                                state="failed",
                                started_at=started_iso,
                                finished_at=finished_iso,
                                duration_ms=duration_ms,
                                trigger_reason=reason,
                                error_message=safe_error,
                                pending_rerun=False,
                            )
                            completed_cleanly = True
                            return
                        reason = next_reason
        finally:
            if not completed_cleanly:
                with self._lock:
                    self._running = False
                    self._worker_thread = None
                    self._pending_rerun = False
                    self._pending_reason = ""
                    if self._status.state == "running":
                        self._status = IndexRebuildStatus(
                            state="failed",
                            started_at=self._status.started_at or started_iso,
                            finished_at=_now_utc8_iso(),
                            duration_ms=round((time.monotonic() - started_mono) * 1000),
                            trigger_reason=self._status.trigger_reason or reason,
                            error_message="后台索引重建任务异常中断",
                            pending_rerun=False,
                        )

    def resume_pending_index_rebuild(
        self, *, reason: str = "history_restore_recovery",
    ) -> IndexRebuildStatus | None:
        """Acknowledge a matching published index or retry its durable rebuild request."""
        if self.db_path is None:
            return None
        generation = pending_corpus_index_rebuild(self.db_path)
        mutation_request = pending_corpus_index_mutation(
            self.db_path,
            published_generation=tier2_index_restore_generation(self.runtime_index_dir) or 0,
        )
        if generation is None and mutation_request is None:
            return None
        if (
            mutation_request is None
            and generation is not None
            and tier2_index_restore_generation(self.runtime_index_dir) == generation
            and self._reload_index_fn is not None
        ):
            try:
                if self._reload_index_fn(self.runtime_index_dir) is not False:
                    if acknowledge_corpus_index_rebuild(self.db_path, generation):
                        with self._lock:
                            self._status = IndexRebuildStatus(
                                state="succeeded", finished_at=_now_utc8_iso(),
                                trigger_reason=reason,
                            )
                        return self.get_rebuild_status()
            except Exception:
                pass
        return self.trigger_index_rebuild(reason=reason)

    def trigger_index_rebuild(
        self,
        *,
        reason: str = "manual",
        synchronous: bool = False,
    ) -> IndexRebuildStatus:
        """Schedule a coalesced background vector index rebuild and live hot-reload."""
        with self._lock:
            if self._running:
                self._pending_rerun = True
                self._pending_reason = reason
                self._status = IndexRebuildStatus(
                    state=self._status.state,
                    started_at=self._status.started_at,
                    finished_at=self._status.finished_at,
                    duration_ms=self._status.duration_ms,
                    doc_count=self._status.doc_count,
                    chunk_count=self._status.chunk_count,
                    trigger_reason=self._status.trigger_reason,
                    error_message=self._status.error_message,
                    pending_rerun=True,
                )
                return self._status
            started_iso = _now_utc8_iso()
            self._running = True
            self._pending_rerun = False
            self._pending_reason = ""
            self._status = IndexRebuildStatus(
                state="running",
                started_at=started_iso,
                trigger_reason=reason,
                pending_rerun=False,
            )
            if not synchronous:
                worker = threading.Thread(
                    target=self._run_rebuild_loop,
                    args=(reason,),
                    name="rag-index-rebuild",
                    daemon=True,
                )
                self._worker_thread = worker
                try:
                    worker.start()
                except BaseException:
                    self._running = False
                    self._worker_thread = None
                    self._pending_rerun = False
                    self._pending_reason = ""
                    self._status = IndexRebuildStatus(
                        state="failed",
                        started_at=started_iso,
                        finished_at=_now_utc8_iso(),
                        trigger_reason=reason,
                        error_message="后台索引重建线程启动失败",
                        pending_rerun=False,
                    )
                    raise
                return self._status

        self._run_rebuild_loop(reason)
        return self.get_rebuild_status()

    def _validate_staged_file(self, filename: str) -> Path | None:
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
        root = self.staged_dir.resolve()
        target = (root / clean_name).resolve()
        if target.parent != root or not target.is_file():
            return None
        return target

    def promote_staged_files(
        self,
        filenames: Sequence[str],
        *,
        target: str,
        actor: str,
        store: SupportStore | None = None,
        preset_catalog: PresetCatalog | None = None,
        preset_llm_fn: PresetLlmFn | None = None,
        synchronous_rebuild: bool = False,
    ) -> PromotionOutcome:
        """Promote one or more staged `.md` files into `tier2`, `preset`, or `background`."""
        clean_target = str(target or "").strip().lower()
        if clean_target not in VALID_PROMOTE_TARGETS:
            return PromotionOutcome(
                ok=False,
                target=clean_target,
                promoted_count=0,
                skipped_count=len(filenames),
                target_files=(),
                draft_ids=(),
                rebuild_triggered=False,
                errors=("无效的分流目标，仅支持 tier2 / preset / background",),
            )
        if clean_target == "preset" and store is None:
            return PromotionOutcome(
                ok=False,
                target=clean_target,
                promoted_count=0,
                skipped_count=len(filenames),
                target_files=(),
                draft_ids=(),
                rebuild_triggered=False,
                errors=("数据库未就绪，无法创建 1. 固定答案草稿",),
            )

        archive_store = ArticleArchiveStore(self.staged_dir)
        manifest_path = self.staged_dir / "manifest.json"
        if manifest_path.is_file():
            try:
                archive_store.load_manifest()
            except ArticleArchiveError as exc:
                log_error(
                    "rag",
                    "rag.manifest_corrupt",
                    "暂存目录 manifest.json 损坏或无法读取，已中止分流",
                    flow_stage="知识库 → 清单文件损坏",
                    detail={**format_exception_detail(exc), "target": clean_target},
                    store=store,
                    also_stdlib=False,
                )
                _LOGGER.error(
                    "Staged manifest pre-flight check failed: %s",
                    exc,
                    extra={"_runtime_log_recorded": True},
                )
                return PromotionOutcome(
                    ok=False,
                    target=clean_target,
                    promoted_count=0,
                    skipped_count=len(filenames),
                    target_files=(),
                    draft_ids=(),
                    rebuild_triggered=False,
                    errors=("暂存目录 manifest.json 损坏或无法读取，已中止分流，请先修复 manifest.json",),
                )

        promoted_staged_names: list[str] = []
        promoted_snapshots: dict[str, str] = {}
        target_files: list[str] = []
        draft_ids: list[int] = []
        errors: list[str] = []
        seen: set[str] = set()
        audit_path = self.dynamic_corpus_dir / "promotion-log.jsonl"

        for raw_name in filenames:
            clean_name = str(raw_name or "").strip()
            if not clean_name or clean_name in seen:
                continue
            seen.add(clean_name)
            staged_file = self._validate_staged_file(clean_name)
            if staged_file is None:
                errors.append(f"文件不存在或路径非法：{clean_name}")
                continue
            try:
                raw_text = staged_file.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                errors.append(f"读取或解码失败：{clean_name}")
                continue

            try:
                fm, body = split_frontmatter(raw_text)
            except yaml.YAMLError:
                errors.append(f"Frontmatter YAML 解析失败：{clean_name}")
                continue

            title = str(fm.get("title") or staged_file.stem).strip() or staged_file.stem
            clean_body = body.strip()
            if not _has_real_staged_body(clean_body, title):
                errors.append(f"空正文/纯图文档无法分流：{clean_name}")
                continue
            source_url = _normalize_article_url(fm.get("source"))
            author = str(fm.get("author") or "").strip()
            published = str(fm.get("published") or fm.get("update_time") or "").strip()
            if len(published) > 10 and "T" in published:
                published = published[:10]

            if clean_target in {"tier2", "background"}:
                prefix = "0." if clean_target == "tier2" else "9."
                body_digest = hashlib.sha256(clean_body.encode("utf-8")).hexdigest()
                dest_name = safe_promoted_filename(prefix, title, seed=source_url or clean_name)
                dest_name = f"{dest_name[:-3]}-{body_digest}.md"
                dest_path = self.dynamic_corpus_dir / dest_name
                try:
                    rendered = _render_promoted_markdown(
                        title=title,
                        source_url=source_url,
                        body=clean_body,
                        author=author,
                        published=published,
                        actor=actor,
                        promoted_from=clean_name,
                    )
                    dest_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    with archive_store.locked():
                        current_file = self._validate_staged_file(clean_name)
                        if current_file is None or markdown_edit_revision(
                            current_file.read_text(encoding="utf-8")
                        ) != markdown_edit_revision(raw_text):
                            errors.append(f"暂存文件已更新，保留新版待分流：{clean_name}")
                            continue
                        with _lock_corpus_writes(
                            dest_path.parent.resolve(),
                            db_path=self.db_path,
                            index_mutation=clean_target == "tier2",
                        ):
                            _atomic_create_new_text(dest_path, rendered, mode=0o600, dir_mode=0o700)
                except (yaml.YAMLError, UnicodeDecodeError, OSError) as exc:
                    errors.append(f"写入目标目录失败：{clean_name}（{type(exc).__name__}）")
                    continue
                target_files.append(dest_name)
                promoted_staged_names.append(clean_name)
                promoted_snapshots[clean_name] = markdown_edit_revision(raw_text)
                try:
                    _append_audit_jsonl(
                        audit_path,
                        {
                            "ts": _now_utc8_iso(),
                            "action": "promote",
                            "target": clean_target,
                            "actor": actor,
                            "from_staged": clean_name,
                            "to_file": dest_name,
                            "title": title,
                        },
                    )
                except OSError as exc:
                    _LOGGER.warning("Promotion audit append failed: file=%s reason=%s", dest_name, type(exc).__name__)
            elif clean_target == "preset":
                assert store is not None
                catalog = preset_catalog if preset_catalog is not None else PresetCatalog([])
                excerpt = clean_body[:_PRESET_BODY_MAX_CHARS]
                try:
                    proposal = generate_preset_proposal(
                        question=title,
                        staff_reply=excerpt,
                        catalog=catalog,
                        llm_fn=preset_llm_fn,
                    )
                    created = store.create_preset_draft(
                        source_question=f"[文档分流] {title}",
                        staff_reply=excerpt,
                        mode=proposal.mode,
                        target_preset_id=proposal.target_preset_id,
                        preset_id=proposal.preset_id,
                        title=proposal.title or title,
                        aliases=proposal.aliases or (title,),
                        applicability=proposal.applicability,
                        body=proposal.body or excerpt,
                        ai_generation_note=proposal.note or f"由暂存文档 {clean_name} 自动分流生成",
                        created_by=actor,
                    )
                except (sqlite3.Error, ValueError, OSError, yaml.YAMLError, UnicodeDecodeError) as exc:
                    errors.append(f"生成模板草稿失败：{clean_name}（{type(exc).__name__}）")
                    continue
                draft_id = int(created.get("draft_id") or created.get("id") or 0)
                draft_ids.append(draft_id)
                promoted_staged_names.append(clean_name)
                promoted_snapshots[clean_name] = markdown_edit_revision(raw_text)
                try:
                    _append_audit_jsonl(
                        audit_path,
                        {
                            "ts": _now_utc8_iso(),
                            "action": "promote",
                            "target": "preset",
                            "actor": actor,
                            "from_staged": clean_name,
                            "draft_id": draft_id,
                            "title": title,
                        },
                    )
                except OSError as exc:
                    _LOGGER.warning("Promotion audit append failed: draft_id=%d reason=%s", draft_id, type(exc).__name__)

        if promoted_staged_names:
            unchanged_names: list[str] = []
            with archive_store.locked():
                for name in promoted_staged_names:
                    current_file = self._validate_staged_file(name)
                    if current_file is None:
                        errors.append(f"暂存文件已变化，保留现状：{name}")
                        continue
                    try:
                        current_text = current_file.read_text(encoding="utf-8")
                    except (OSError, UnicodeDecodeError):
                        errors.append(f"暂存文件无法复核，保留现状：{name}")
                        continue
                    if markdown_edit_revision(current_text) != promoted_snapshots[name]:
                        errors.append(f"暂存文件已更新，保留新版待分流：{name}")
                        continue
                    unchanged_names.append(name)
                if unchanged_names:
                    mark_staged_files_promoted(self.staged_dir, unchanged_names)

        rebuild_triggered = False
        if clean_target == "tier2" and promoted_staged_names:
            self.trigger_index_rebuild(
                reason=f"promote:{len(promoted_staged_names)}_docs",
                synchronous=synchronous_rebuild,
            )
            rebuild_triggered = True

        skipped = max(0, len(seen) - len(promoted_staged_names))
        if promoted_staged_names:
            log_info(
                "rag",
                "rag.promoted",
                f"暂存文档分流完成：target={clean_target}，成功 {len(promoted_staged_names)} 篇，跳过 {skipped} 篇",
                flow_stage="知识库 → 暂存文档分流",
                detail={
                    "target": clean_target,
                    "actor": actor,
                    "promoted_count": len(promoted_staged_names),
                    "skipped_count": skipped,
                    "target_files": target_files,
                    "draft_ids": draft_ids,
                    "rebuild_triggered": rebuild_triggered,
                },
                store=store,
            )
        return PromotionOutcome(
            ok=len(promoted_staged_names) > 0,
            target=clean_target,
            promoted_count=len(promoted_staged_names),
            skipped_count=skipped,
            target_files=tuple(target_files),
            draft_ids=tuple(draft_ids),
            rebuild_triggered=rebuild_triggered,
            errors=tuple(errors),
        )

    def import_corpus_documents(
        self,
        documents: Sequence[tuple[str, str]],
        *,
        before_create: Callable[[], bool] | None = None,
    ) -> tuple[Path, ...] | None:
        """Create new corpus documents after an optional pre-write callback, without replacing assets."""
        if not documents:
            return ()

        prepared: list[tuple[str, str]] = []
        seen: set[str] = set()
        for filename, raw_markdown in documents:
            clean_name = _validate_corpus_filename(filename)
            if clean_name in seen:
                raise FileExistsError(f"批量导入包含重复语料文件：{clean_name}")
            seen.add(clean_name)
            prepared.append((clean_name, _validate_corpus_markdown(raw_markdown)))

        existed = self.dynamic_corpus_dir.exists()
        self.dynamic_corpus_dir.mkdir(parents=True, exist_ok=True)
        if not existed:
            try:
                os.chmod(self.dynamic_corpus_dir, 0o700)
            except OSError:
                pass

        root = self.dynamic_corpus_dir.resolve()
        _, overlay = resolve_active_corpus_dirs(self.corpus_dir, self.dynamic_corpus_dir)
        static_corpus_active = overlay is not None
        targets = [(name, root / name, content) for name, content in prepared]
        with _lock_corpus_writes(
            root,
            db_path=self.db_path,
            index_mutation=any(name.startswith("0.") for name, _, _ in targets),
        ):
            for name, target, _ in targets:
                if target.is_symlink() or target.exists():
                    raise FileExistsError(f"语料文档已存在：{name}")
                if target.resolve().parent != root:
                    raise ValueError(f"非法语料文件路径：{name}")
                static_target = self.corpus_dir / name
                if static_corpus_active and (static_target.is_symlink() or static_target.exists()):
                    raise FileExistsError(f"静态语料文档已存在：{name}")

            if before_create is not None and not before_create():
                return None

            created: list[Path] = []
            try:
                for _, target, content in targets:
                    _atomic_create_new_text(target, content, mode=0o600, dir_mode=0o700)
                    created.append(target)
            except BaseException:
                for target in created:
                    try:
                        target.unlink(missing_ok=True)
                    except OSError:
                        _LOGGER.exception("Corpus batch import rollback failed: file=%s", target.name)
                raise
        return tuple(created)

    def write_corpus_document(
        self,
        filename: str,
        raw_markdown: str,
        *,
        actor: str,
        synchronous_rebuild: bool = False,
        expected_revision: str | None = None,
    ) -> tuple[Path, bool]:
        """Atomically write a corpus document, checking the editor snapshot when provided."""
        clean_name = _validate_corpus_filename(filename)
        content = _validate_corpus_markdown(raw_markdown)

        existed = self.dynamic_corpus_dir.exists()
        self.dynamic_corpus_dir.mkdir(parents=True, exist_ok=True)
        if not existed:
            try:
                os.chmod(self.dynamic_corpus_dir, 0o700)
            except OSError:
                pass

        root = self.dynamic_corpus_dir.resolve()
        target = root / clean_name
        with _lock_corpus_writes(root, db_path=self.db_path, index_mutation=clean_name.startswith("0.")):
            if target.is_symlink():
                raise ValueError(f"禁止写入符号链接文件：{clean_name}")
            if target.resolve().parent != root:
                raise ValueError(f"非法语料文件路径：{clean_name}")

            if expected_revision is not None:
                current = read_corpus_markdown_file(self.corpus_dir, self.dynamic_corpus_dir, clean_name)
                if current is None or markdown_edit_revision(current[1], is_dynamic=current[2]) != expected_revision:
                    raise MarkdownEditConflictError
                if not current[2]:
                    try:
                        _atomic_create_new_text(target, content, mode=0o600, dir_mode=0o700)
                    except FileExistsError as exc:
                        raise MarkdownEditConflictError from exc
                else:
                    atomic_write_text(target, content, mode=0o600, dir_mode=0o700)
            else:
                atomic_write_text(target, content, mode=0o600, dir_mode=0o700)
        try:
            _append_audit_jsonl(
                self.dynamic_corpus_dir / "promotion-log.jsonl",
                {
                    "ts": _now_utc8_iso(),
                    "action": "write_corpus_doc",
                    "actor": actor,
                    "file": clean_name,
                },
            )
        except OSError as exc:
            _LOGGER.warning(
                "Corpus write audit append failed: file=%s reason=%s",
                clean_name,
                type(exc).__name__,
            )

        rebuild_triggered = False
        if clean_name.startswith("0."):
            self.trigger_index_rebuild(
                reason=f"write:{clean_name}",
                synchronous=synchronous_rebuild,
            )
            rebuild_triggered = True
        return target, rebuild_triggered

    def create_corpus_document(
        self,
        *,
        prefix: str,
        title: str,
        raw_markdown: str,
        actor: str,
        filename: str | None = None,
        synchronous_rebuild: bool = False,
    ) -> tuple[Path, bool]:
        """Create a brand-new `0.*.md` or `9.*.md` file in `dynamic_corpus_dir` without overwriting."""
        clean_prefix = _normalize_corpus_prefix(prefix)
        clean_title = str(title or "").strip()
        if filename is not None and str(filename).strip():
            clean_name = _validate_corpus_filename(filename)
            if not clean_name.startswith(clean_prefix):
                raise ValueError(f"文件名 {clean_name!r} 与前缀 {clean_prefix!r} 不一致")
        else:
            if not clean_title:
                raise ValueError("创建语料文档时 title 或 filename 不能为空")
            clean_name = _build_created_corpus_filename(clean_prefix, clean_title)

        content = _validate_corpus_markdown(raw_markdown)

        existed = self.dynamic_corpus_dir.exists()
        self.dynamic_corpus_dir.mkdir(parents=True, exist_ok=True)
        if not existed:
            try:
                os.chmod(self.dynamic_corpus_dir, 0o700)
            except OSError:
                pass

        root = self.dynamic_corpus_dir.resolve()
        target = root / clean_name
        with _lock_corpus_writes(root, db_path=self.db_path, index_mutation=clean_name.startswith("0.")):
            if target.is_symlink() or target.exists():
                raise FileExistsError(f"语料文档已存在：{clean_name}")
            if target.resolve().parent != root:
                raise ValueError(f"非法语料文件路径：{clean_name}")
            _atomic_create_new_text(target, content, mode=0o600, dir_mode=0o700)
        try:
            _append_audit_jsonl(
                self.dynamic_corpus_dir / "promotion-log.jsonl",
                {
                    "ts": _now_utc8_iso(),
                    "action": "create_corpus_doc",
                    "actor": actor,
                    "file": clean_name,
                    "prefix": clean_prefix,
                    "title": clean_title,
                },
            )
        except OSError as exc:
            _LOGGER.warning(
                "Corpus create audit append failed: file=%s reason=%s",
                clean_name,
                type(exc).__name__,
            )

        rebuild_triggered = False
        if clean_name.startswith("0."):
            self.trigger_index_rebuild(
                reason=f"create:{clean_name}",
                synchronous=synchronous_rebuild,
            )
            rebuild_triggered = True
        return target, rebuild_triggered

    def delete_dynamic_corpus_file(
        self,
        filename: str,
        *,
        actor: str,
        synchronous_rebuild: bool = False,
    ) -> tuple[bool, bool]:
        """Safely delete a runtime-promoted `0.*.md` or `9.*.md` from `dynamic_corpus_dir`."""
        deleted_count, rebuild_triggered = self.delete_dynamic_corpus_files(
            (filename,),
            actor=actor,
            synchronous_rebuild=synchronous_rebuild,
        )
        return deleted_count > 0, rebuild_triggered

    def delete_dynamic_corpus_files(
        self,
        filenames: Sequence[str],
        *,
        actor: str,
        synchronous_rebuild: bool = False,
    ) -> tuple[int, bool]:
        """Safely batch-delete runtime-promoted `0.*.md` / `9.*.md` files with coalesced rebuild."""
        if not self.dynamic_corpus_dir.is_dir():
            return 0, False
        root = self.dynamic_corpus_dir.resolve()
        deleted_files: list[str] = []
        deleted_tier2 = 0
        seen: set[str] = set()

        for raw_name in filenames:
            clean_name = str(raw_name or "").strip()
            if (
                not clean_name
                or clean_name in seen
                or "/" in clean_name
                or "\\" in clean_name
                or ".." in clean_name
                or clean_name.startswith(".")
                or not clean_name.lower().endswith(".md")
                or not (clean_name.startswith("0.") or clean_name.startswith("9."))
            ):
                continue
            seen.add(clean_name)
            raw_target = root / clean_name
            if raw_target.is_symlink():
                continue
            target = raw_target.resolve()
            if target.parent != root or not target.is_file():
                continue
            try:
                with _lock_corpus_writes(
                    root,
                    db_path=self.db_path,
                    index_mutation=clean_name.startswith("0."),
                ):
                    target.unlink()
            except OSError:
                continue
            deleted_files.append(clean_name)
            if clean_name.startswith("0."):
                deleted_tier2 += 1
            try:
                _append_audit_jsonl(
                    self.dynamic_corpus_dir / "promotion-log.jsonl",
                    {
                        "ts": _now_utc8_iso(),
                        "action": "delete_dynamic_corpus",
                        "actor": actor,
                        "file": clean_name,
                    },
                )
            except OSError as exc:
                _LOGGER.warning(
                    "Dynamic corpus delete audit append failed: file=%s reason=%s",
                    clean_name,
                    type(exc).__name__,
                )

        rebuild_triggered = False
        if deleted_tier2 > 0:
            reason = (
                f"delete:{deleted_files[0]}"
                if len(deleted_files) == 1
                else f"delete_batch:{deleted_tier2}_docs"
            )
            self.trigger_index_rebuild(
                reason=reason,
                synchronous=synchronous_rebuild,
            )
            rebuild_triggered = True
        return len(deleted_files), rebuild_triggered

    def move_corpus_file(
        self,
        filename: str,
        *,
        target: str,
        actor: str,
        store: SupportStore | None = None,
        synchronous_rebuild: bool = False,
    ) -> CorpusMoveOutcome:
        """Atomically move one `0.` or `9.` corpus file between `tier2` and `background`."""
        return self.move_corpus_files(
            (filename,),
            target=target,
            actor=actor,
            store=store,
            synchronous_rebuild=synchronous_rebuild,
        )

    def move_corpus_files(
        self,
        filenames: Sequence[str],
        *,
        target: str,
        actor: str,
        store: SupportStore | None = None,
        synchronous_rebuild: bool = False,
    ) -> CorpusMoveOutcome:
        """Atomically move one or more `0.` / `9.` corpus files between `tier2` and `background`."""
        clean_target = str(target or "").strip().lower()
        deduped: list[str] = []
        seen: set[str] = set()
        for raw_name in filenames:
            clean_name = str(raw_name or "").strip()
            if not clean_name or clean_name in seen:
                continue
            seen.add(clean_name)
            deduped.append(clean_name)

        if clean_target not in VALID_CORPUS_MOVE_TARGETS:
            return CorpusMoveOutcome(
                ok=False,
                target=clean_target,
                moved_count=0,
                skipped_count=len(deduped),
                conflict_count=0,
                invalid_count=len(deduped),
                moved_files=(),
                rebuild_triggered=False,
                errors=("无效的语料转移目标，仅支持 tier2 / background",),
            )

        if not self.dynamic_corpus_dir.is_dir():
            return CorpusMoveOutcome(
                ok=False,
                target=clean_target,
                moved_count=0,
                skipped_count=len(deduped),
                conflict_count=0,
                invalid_count=0,
                moved_files=(),
                rebuild_triggered=False,
                errors=("动态语料目录不存在，无法转移文档",),
            )

        dest_prefix = "0." if clean_target == "tier2" else "9."
        src_prefix = "9." if clean_target == "tier2" else "0."
        root = self.dynamic_corpus_dir.resolve()
        _, overlay = resolve_active_corpus_dirs(self.corpus_dir, self.dynamic_corpus_dir)
        corpus_seeded = overlay is None
        audit_path = self.dynamic_corpus_dir / "promotion-log.jsonl"

        moved_files: list[tuple[str, str]] = []
        errors: list[str] = []
        conflict_count = 0
        invalid_count = 0

        for clean_name in deduped:
            try:
                _validate_corpus_filename(clean_name)
            except ValueError as exc:
                invalid_count += 1
                errors.append(str(exc))
                continue

            if not clean_name.startswith(src_prefix):
                invalid_count += 1
                errors.append(f"文档前缀与目标方向不匹配：{clean_name}")
                continue

            raw_src = root / clean_name
            if raw_src.is_symlink():
                invalid_count += 1
                errors.append(f"禁止转移符号链接文件：{clean_name}")
                continue
            src_path = raw_src.resolve()
            if src_path.parent != root or not src_path.is_file():
                errors.append(f"语料文件不存在或路径非法：{clean_name}")
                continue

            try:
                dest_name = _validate_corpus_filename(f"{dest_prefix}{clean_name[2:]}")
            except ValueError as exc:
                invalid_count += 1
                errors.append(str(exc))
                continue

            raw_dest = root / dest_name
            if raw_dest.is_symlink() or raw_dest.exists():
                conflict_count += 1
                errors.append(f"目标文件已存在：{dest_name}")
                continue
            if raw_dest.resolve().parent != root:
                invalid_count += 1
                errors.append(f"非法目标路径：{dest_name}")
                continue

            if not corpus_seeded:
                static_dest = self.corpus_dir / dest_name
                if static_dest.is_symlink() or static_dest.exists():
                    conflict_count += 1
                    errors.append(f"静态基线目录已存在同名文件：{dest_name}")
                    continue

            if clean_target == "tier2":
                try:
                    raw_text = src_path.read_text(encoding="utf-8")
                    _validate_corpus_markdown(raw_text)
                except (OSError, UnicodeDecodeError, ValueError) as exc:
                    invalid_count += 1
                    errors.append(f"文档内容未通过校验，无法转入向量检索：{clean_name}（{exc}）")
                    continue

            with _lock_corpus_writes(
                root,
                db_path=self.db_path,
                index_mutation=src_prefix == "0." or dest_prefix == "0.",
            ):
                try:
                    os.link(src_path, raw_dest)
                except FileExistsError:
                    conflict_count += 1
                    errors.append(f"目标文件已存在：{dest_name}")
                    continue
                except OSError as exc:
                    if exc.errno in (errno.EXDEV, errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP):
                        if raw_dest.is_symlink() or raw_dest.exists():
                            conflict_count += 1
                            errors.append(f"目标文件已存在：{dest_name}")
                            continue
                        try:
                            os.replace(src_path, raw_dest)
                        except OSError as rep_exc:
                            errors.append(f"转移失败：{clean_name}（{type(rep_exc).__name__}）")
                            continue
                    else:
                        errors.append(f"转移失败：{clean_name}（{type(exc).__name__}）")
                        continue
                else:
                    try:
                        src_path.unlink()
                    except OSError as exc:
                        raw_dest.unlink(missing_ok=True)
                        errors.append(f"移除源文件失败，已回滚：{clean_name}（{type(exc).__name__}）")
                        continue

            moved_files.append((clean_name, dest_name))
            try:
                _append_audit_jsonl(
                    audit_path,
                    {
                        "ts": _now_utc8_iso(),
                        "action": "move_corpus_layer",
                        "target": clean_target,
                        "actor": actor,
                        "from_file": clean_name,
                        "to_file": dest_name,
                    },
                )
            except OSError as exc:
                _LOGGER.warning(
                    "Corpus move audit append failed: from=%s to=%s reason=%s",
                    clean_name,
                    dest_name,
                    type(exc).__name__,
                )

        rebuild_triggered = False
        if moved_files:
            reason = (
                f"move:{moved_files[0][0]}->{moved_files[0][1]}"
                if len(moved_files) == 1
                else f"move_batch:{clean_target}:{len(moved_files)}_docs"
            )
            self.trigger_index_rebuild(
                reason=reason,
                synchronous=synchronous_rebuild,
            )
            rebuild_triggered = True
            log_info(
                "rag",
                "corpus.moved",
                f"语料分层转移完成：target={clean_target}，成功 {len(moved_files)} 篇，跳过 {max(0, len(deduped) - len(moved_files))} 篇",
                flow_stage="知识库 → 语料分层转移",
                detail={
                    "target": clean_target,
                    "actor": actor,
                    "moved_count": len(moved_files),
                    "skipped_count": max(0, len(deduped) - len(moved_files)),
                    "moved_files": [{"from": s, "to": d} for s, d in moved_files],
                    "rebuild_triggered": rebuild_triggered,
                },
                store=store,
            )

        return CorpusMoveOutcome(
            ok=len(moved_files) > 0,
            target=clean_target,
            moved_count=len(moved_files),
            skipped_count=max(0, len(deduped) - len(moved_files)),
            conflict_count=conflict_count,
            invalid_count=invalid_count,
            moved_files=tuple(moved_files),
            rebuild_triggered=rebuild_triggered,
            errors=tuple(errors),
        )


def export_dynamic_corpus(dynamic_corpus_dir: Path, target_corpus_dir: Path) -> list[Path]:
    """Copy runtime-promoted `0.*.md` and `9.*.md` documents into the Git corpus directory."""
    src_dir = Path(dynamic_corpus_dir)
    dst_dir = Path(target_corpus_dir)
    exported: list[Path] = []
    with ExitStack() as stack:
        try:
            src_dir_fd = stack.enter_context(_open_corpus_directory(src_dir))
        except (FileNotFoundError, NotADirectoryError):
            return []
        dst_dir_fd = stack.enter_context(_open_corpus_directory(dst_dir, create=True))
        with os.scandir(src_dir_fd) as entries:
            names = sorted(
                entry.name
                for entry in entries
                if entry.name.startswith(("0.", "9."))
                and entry.name.lower().endswith(".md")
                and entry.is_file(follow_symlinks=False)
            )
        for name in names:
            src_fd = _open_corpus_file(src_dir_fd, name)
            if src_fd is None:
                continue
            with os.fdopen(src_fd, "rb") as source:
                dst_fd = _open_corpus_file(dst_dir_fd, name, os.O_WRONLY | os.O_CREAT, 0o644)
                if dst_fd is None:
                    continue
                with os.fdopen(dst_fd, "wb") as target:
                    if os.path.samestat(os.fstat(src_fd), os.fstat(dst_fd)):
                        raise shutil.SameFileError(src_dir / name, dst_dir / name)
                    target.truncate(0)
                    shutil.copyfileobj(source, target)
            exported.append(dst_dir / name)
    return exported
