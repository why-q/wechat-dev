"""Coalesced asynchronous Tier 2 index rebuild workflow."""

from __future__ import annotations

import inspect
import threading
import time
from typing import Any

from .asset_restore import (
    acknowledge_corpus_index_mutation,
    acknowledge_corpus_index_rebuild,
    fsync_asset_directory,
    pending_corpus_index_mutation,
    pending_corpus_index_rebuild,
)
from .assets_migration import resolve_active_corpus_dirs
from .knowledge_corpus import KnowledgeError
from .knowledge_index import _INDEX_RESTORE_GENERATION_FILE, tier2_index_restore_generation
from .rag_pipeline_support import IndexRebuildStatus, _LOGGER, _now_utc8_iso
from .runtime_logs import format_exception_detail, log_error, log_info
from .shared import atomic_write_text


class _RagPromotionRebuildMixin:
    """Methods that schedule, resume, and publish background index rebuilds."""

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
        """Resume a pending rebuild or reuse an index published before a crash."""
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
