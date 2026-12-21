"""Asynchronous merge / immediate-preemption scheduler, Filter actions, and recovery pipeline."""

from __future__ import annotations

import asyncio
from collections import defaultdict, deque
from collections.abc import AsyncIterator, Iterable, Mapping, Sequence
from concurrent.futures import Future
import contextlib
from contextvars import copy_context
from functools import partial, wraps
import inspect
import json
import logging
import sqlite3
import threading
from typing import Any, Awaitable, Callable, TypeVar

from .campus import campus_reply
from .db import (
    DEFAULT_LOG_DEBUG_RETENTION_SECONDS,
    DEFAULT_LOG_MAX_ROWS,
    DEFAULT_LOG_RETENTION_SECONDS,
    BatchSnapshot,
    FlushOutcome,
    IngestResult,
    SupportStore,
    TriageTargetUnavailable,
)
from .filters import (
    DEFAULT_GRAY_ENROLL_KEYWORD,
    _ACTIVE_INCIDENT_OR_QUESTION_RE,
    EMERGENCY_CONTACT_REPLY,
    FEEDBACK_RECEIVED_REPLY,
    GRAY_ENROLL_ADDED_REPLY,
    GRAY_ENROLL_REMOVED_REPLY,
    GREETING_REPLY,
    classify_message,
    default_same_case_matcher,
    HUMAN_HANDOFF_REPLY,
)
from .media import MediaValidationError, finish_pending_uploads, validate_image_bytes
from .responder import WaitForSupplement
from .runtime_logs import (
    format_exception_detail,
    log_debug,
    log_error,
    log_info,
    log_warning,
    mask_reader_id,
)
from .shared import safe_token, wechat_delivery_reason

SendTextFn = Callable[[str, str], dict[str, Any]]
FetchMediaFn = Callable[[str, str], bytes]
SendImageFn = Callable[[str, bytes, str, str], dict[str, Any]]
BatchFlushedHook = Callable[[FlushOutcome], Awaitable[Any] | Any]
CommitHandlerHook = Callable[[FlushOutcome, Any], Awaitable[None] | None]
OnPurgeHook = Callable[[], Awaitable[Any] | Any]
_T = TypeVar("_T")
_RecoveryWork = deque[tuple[tuple[str, str], tuple[list[sqlite3.Row], list[FlushOutcome]]]]

_LOGGER = logging.getLogger("uvicorn.error")
DEFAULT_MAX_CONCURRENT_TRIAGE = 4
_INBOUND_REPLY_TEMPLATES = {
    "emergency": EMERGENCY_CONTACT_REPLY,
    "feedback": FEEDBACK_RECEIVED_REPLY,
    "greeting": GREETING_REPLY,
    "gray_enroll_added": GRAY_ENROLL_ADDED_REPLY,
    "gray_enroll_removed": GRAY_ENROLL_REMOVED_REPLY,
}


class _ReaderReplyLockPool:
    """Event-loop-scoped per-reader async locks with refcount cleanup."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._entries: dict[tuple[int, str, str], tuple[asyncio.Lock, int]] = {}
        self._owners: dict[tuple[int, str, str], asyncio.Task[Any] | None] = {}
        self._deferred: dict[tuple[int, str, str], Future[None]] = {}

    def defer_release(self, account_id: str, reader_id: str, completion: Future[None]) -> None:
        key = (id(asyncio.get_running_loop()), account_id, reader_id)
        with self._guard:
            if self._owners.get(key) is asyncio.current_task():
                self._deferred[key] = completion

    def _release_entry(self, key: tuple[int, str, str], lock: asyncio.Lock) -> None:
        with self._guard:
            current = self._entries.get(key)
            if current is not None and current[0] is lock:
                if current[1] <= 1:
                    self._entries.pop(key, None)
                else:
                    self._entries[key] = (lock, current[1] - 1)
            lock.release()

    @contextlib.asynccontextmanager
    async def acquire(self, account_id: str, reader_id: str):
        key = (id(asyncio.get_running_loop()), account_id, reader_id)
        task = asyncio.current_task()
        with self._guard:
            reentrant = self._owners.get(key) is task and key in self._owners
        if reentrant:
            yield
            return
        with self._guard:
            entry = self._entries.get(key)
            if entry is None:
                lock = asyncio.Lock()
                self._entries[key] = (lock, 1)
            else:
                lock, count = entry
                self._entries[key] = (lock, count + 1)
        acquired = False
        try:
            await lock.acquire()
            acquired = True
            with self._guard:
                self._owners[key] = task
            try:
                yield
            finally:
                with self._guard:
                    self._owners.pop(key, None)
                    deferred = self._deferred.pop(key, None)
                if deferred is not None:
                    deferred.add_done_callback(lambda _result: self._release_entry(key, lock))
                else:
                    self._release_entry(key, lock)
        finally:
            if not acquired:
                with self._guard:
                    current = self._entries.get(key)
                    if current is not None and current[0] is lock:
                        if current[1] <= 1:
                            self._entries.pop(key, None)
                        else:
                            self._entries[key] = (lock, current[1] - 1)


def _safe_token(value: str) -> str:
    return safe_token(value, allow_colon=True)


def _guard_staff_send(deliver):
    @wraps(deliver)
    async def guarded(
        self: SupportPipeline, *, account_id: str, reader_id: str,
        expected_maintenance_epoch: int | None = None, **kwargs: Any,
    ) -> dict[str, Any]:
        async with self.staff_reply_context(account_id, reader_id, expected_maintenance_epoch) as epoch:
            if epoch is None:
                return {
                    "ok": False, "status": "failed", "reply_id": None, "attachment_id": None,
                    "errcode": None, "errmsg": "stale_reply_context",
                }
            return await deliver(
                self, account_id=account_id, reader_id=reader_id,
                expected_maintenance_epoch=epoch, **kwargs,
            )

    return guarded


class SupportPipeline:
    """Coordinates Filter, debounce/immediate message dispatch, recovery, and async replies."""

    def __init__(
        self,
        store: SupportStore,
        *,
        send_text_fn: SendTextFn | None = None,
        fetch_media_fn: FetchMediaFn | None = None,
        send_image_fn: SendImageFn | None = None,
        auto_reply_enabled: bool = False,
        auto_reply_shadow_level: str = "",
        auto_reply_allowlist: Iterable[str] | None = None,
        gray_enroll_keyword: str = DEFAULT_GRAY_ENROLL_KEYWORD,
        triage_fn: BatchFlushedHook | None = None,
        commit_handler: CommitHandlerHook | None = None,
        on_batch_flushed: BatchFlushedHook | None = None,
        on_purge: OnPurgeHook | None = None,
        responder: Any = None,
        purge_interval_seconds: float = 3600.0,
        poll_interval_seconds: float = 0.25,
        stale_recovery_interval_seconds: float = 30.0,
        stale_processing_grace_seconds: float = 5.0,
        max_concurrent_triage: int = DEFAULT_MAX_CONCURRENT_TRIAGE,
        log_retention_seconds: float = DEFAULT_LOG_RETENTION_SECONDS,
        log_debug_retention_seconds: float = DEFAULT_LOG_DEBUG_RETENTION_SECONDS,
        log_max_rows: int = DEFAULT_LOG_MAX_ROWS,
    ) -> None:
        self.store = store
        self.reader_reply_locks = _ReaderReplyLockPool()
        self._staff_send_guard = threading.Lock()
        self._history_maintenance_active = False
        self._history_maintenance_lock: asyncio.Lock | None = None
        self._debounced_dispatches: dict[asyncio.Future[None], tuple[str, str]] = {}
        self._scheduled_debounces: dict[asyncio.Task[None], tuple[str, str]] = {}
        self._staff_send_epochs: dict[
            tuple[asyncio.Task[Any] | None, str, str], tuple[int, Future[None]]
        ] = {}
        self._pending_staff_sends: dict[Future[None], asyncio.Future[Any] | None] = {}
        # Serialize context reads through commit without blocking staff replies during model calls.
        self._batch_locks = _ReaderReplyLockPool()
        self.send_text_fn = send_text_fn
        self.fetch_media_fn = fetch_media_fn
        self.send_image_fn = send_image_fn
        self.auto_reply_enabled = auto_reply_enabled
        self.auto_reply_shadow_level = auto_reply_shadow_level.strip().lower()
        if self.auto_reply_shadow_level not in {"", "full", "templates"}:
            _LOGGER.warning("Invalid SUPPORT_AUTO_REPLY_SHADOW_LEVEL; using full shadow")
            self.auto_reply_shadow_level = "full"
        self.auto_reply_allowlist: frozenset[str] = (
            frozenset(item.strip() for item in auto_reply_allowlist if isinstance(item, str) and item.strip())
            if auto_reply_allowlist is not None
            else frozenset()
        )
        self.gray_enroll_keyword = gray_enroll_keyword.strip() if isinstance(gray_enroll_keyword, str) else ""
        self.triage_fn = triage_fn
        self.commit_handler = commit_handler
        self.on_batch_flushed = on_batch_flushed
        self.on_purge = on_purge
        self.responder = responder if responder is not None else getattr(triage_fn, "__self__", None)
        def allow_fallback_explanation(text: str, summary: str) -> bool:
            if getattr(self.responder, "has_decision_router", False) or not _ACTIVE_INCIDENT_OR_QUESTION_RE.search(text):
                return True
            same_case, _ = default_same_case_matcher(
                text, {"summary": summary}, now_epoch=self.store.now(), continuation_window_seconds=0,
                rule_catalog=self.responder.get_filter_rule_catalog()
                if self.responder is not None and hasattr(self.responder, "get_filter_rule_catalog") else None,
            )
            return same_case

        # Leave free-form explanations to semantic routing when available.
        self.store.set_campus_reply_parser(
            lambda text, existing, summary: campus_reply(
                text, existing, summary,
                allow_explanation=not getattr(self.responder, "has_decision_router", False),
                explanation_allowed=allow_fallback_explanation,
            )
        )
        self.purge_interval_seconds = float(purge_interval_seconds)
        self.poll_interval_seconds = max(0.01, float(poll_interval_seconds))
        self.stale_recovery_interval_seconds = max(0.0, float(stale_recovery_interval_seconds))
        self.stale_processing_grace_seconds = max(0.0, float(stale_processing_grace_seconds))
        self.max_concurrent_triage = max(1, int(max_concurrent_triage))
        self.log_retention_seconds = max(60.0, float(log_retention_seconds))
        self.log_debug_retention_seconds = max(60.0, float(log_debug_retention_seconds))
        self.log_max_rows = max(100, int(log_max_rows))

        self._loop: asyncio.AbstractEventLoop | None = None
        self._wakeup: asyncio.Event | None = None
        self._stop_requested = False
        self._scheduler_task: asyncio.Task[None] | None = None
        self._startup_recovery_done: asyncio.Future[None] | None = None
        self._startup_recovery_readers: dict[tuple[str, str], asyncio.Future[None] | None] = {}
        self._flush_lock: asyncio.Lock | None = None
        self._triage_sem: asyncio.Semaphore | None = None
        self._triage_sem_loop: asyncio.AbstractEventLoop | None = None
        self._active_tasks: dict[int, tuple[int, asyncio.Task[None]]] = {}
        self._immediate_tasks: set[asyncio.Task[None]] = set()
        # Only a cursor stays in memory when there are more eligible batches than slots.
        self._immediate_backlog: tuple[int, int, float | None] | None = None  # epoch, first ID, age cutoff
        self._draining_tasks: set[asyncio.Task[None]] = set()
        # One worker keeps image bytes and executor submissions bounded; SQLite holds the backlog.
        self._media_tasks: set[asyncio.Task[None]] = set()
        self._media_io: asyncio.Future[bool] | None = None
        self._media_pending_epoch: int | None = None
        self._media_paused = False
        self._pending_promoted_batches: set[int] = set()
        self._last_purge_epoch: float = 0.0
        self._last_stale_recovery_epoch: float = 0.0

    async def purge_expired_now(self) -> int:
        """Purge expired inbound events, sessions, system logs, and auto-close stale `replied` cases."""
        deleted = await asyncio.to_thread(self.store.purge_expired_events)
        auto_closed = await asyncio.to_thread(self.store.auto_close_stale_replied_cases)
        expired_sessions = 0
        purge_sessions = getattr(self.store, "purge_expired_sessions", None)
        if callable(purge_sessions):
            try:
                expired_sessions = int(await asyncio.to_thread(purge_sessions) or 0)
            except Exception as exc:
                log_warning(
                    "system",
                    "maintenance.session_purge_failed",
                    f"清理过期会话失败：{type(exc).__name__}",
                    flow_stage="定期维护 → 会话清理异常",
                    detail=format_exception_detail(exc),
                    store=self.store,
                    also_stdlib=False,
                )
                _LOGGER.warning(
                    "Support expired session purge failed: reason=%s",
                    type(exc).__name__,
                    extra={"_runtime_log_recorded": True},
                )
        purged_logs = 0
        purge_logs = getattr(self.store, "purge_expired_system_logs", None)
        if callable(purge_logs):
            try:
                purged_logs = int(
                    await asyncio.to_thread(
                        purge_logs,
                        retention_seconds=self.log_retention_seconds,
                        debug_retention_seconds=self.log_debug_retention_seconds,
                        max_rows=self.log_max_rows,
                    )
                    or 0
                )
            except Exception as exc:
                log_warning(
                    "system",
                    "maintenance.log_purge_failed",
                    f"清理过期运行日志失败：{type(exc).__name__}",
                    flow_stage="定期维护 → 日志清理异常",
                    detail=format_exception_detail(exc),
                    store=self.store,
                    also_stdlib=False,
                )
                _LOGGER.warning(
                    "Support expired system log purge failed: reason=%s",
                    type(exc).__name__,
                    extra={"_runtime_log_recorded": True},
                )
        if self.on_purge is not None:
            try:
                hook_result = self.on_purge()
                if inspect.isawaitable(hook_result):
                    await hook_result
            except Exception as exc:
                log_warning(
                    "system",
                    "maintenance.on_purge_failed",
                    f"维护清理回调异常：{type(exc).__name__}",
                    flow_stage="定期维护 → 回调异常",
                    detail=format_exception_detail(exc),
                    store=self.store,
                    also_stdlib=False,
                )
                _LOGGER.warning(
                    "Support on_purge hook failed: reason=%s",
                    type(exc).__name__,
                    extra={"_runtime_log_recorded": True},
                )
        if deleted > 0 or auto_closed > 0 or expired_sessions > 0 or purged_logs > 0:
            log_info(
                "system",
                "maintenance.purged",
                f"定期维护清理完成（events={deleted}，replied_closed={auto_closed}，sessions={expired_sessions}，logs={purged_logs}）",
                flow_stage="定期维护 → 过期数据清理",
                detail={
                    "deleted_events": deleted,
                    "auto_closed_replied": auto_closed,
                    "expired_sessions": expired_sessions,
                    "purged_logs": purged_logs,
                },
                store=self.store,
                also_stdlib=False,
            )
            _LOGGER.info(
                "Support maintenance finished: deleted_events=%d auto_closed_replied=%d expired_sessions=%d",
                deleted,
                auto_closed,
                expired_sessions,
                extra={"_runtime_log_recorded": True},
            )
        else:
            log_debug(
                "system",
                "maintenance.noop",
                "定期维护巡检完成，无待清理过期记录",
                store=self.store,
            )
        return deleted

    async def _cancel_inflight_tasks_locked(self) -> None:
        running_loop = asyncio.get_running_loop()
        deadline = running_loop.time() + 2.0
        timed_out: set[asyncio.Task[None]] = set()
        for _ in range(16):
            tasks_to_cancel: set[asyncio.Task[None]] = set()
            for _, task in self._active_tasks.values():
                if not task.done() and task.get_loop() is running_loop and task not in timed_out:
                    tasks_to_cancel.add(task)
            for task in self._draining_tasks:
                if not task.done() and task.get_loop() is running_loop and task not in timed_out:
                    tasks_to_cancel.add(task)
            for task in self._media_tasks:
                if not task.done() and task.get_loop() is running_loop and task not in timed_out:
                    tasks_to_cancel.add(task)
            if not tasks_to_cancel:
                break
            for task in tasks_to_cancel:
                task.cancel()
            remaining = max(0.0, deadline - running_loop.time())
            done, pending = await asyncio.wait(tasks_to_cancel, timeout=remaining)
            if done:
                await asyncio.gather(*done, return_exceptions=True)
                self._media_tasks.difference_update(done)
            for task in pending:
                self._track_draining_task(task)
                timed_out.add(task)
        for _, task in list(self._active_tasks.values()):
            if not task.done() and task.get_loop() is running_loop:
                task.cancel()
                self._track_draining_task(task)
        self._active_tasks.clear()
        self._immediate_backlog = None
        self._pending_promoted_batches.clear()
        stop_bg = getattr(self.responder, "stop_background_tasks", None)
        if callable(stop_bg):
            bg_res = stop_bg(timeout=0.0)
            if inspect.isawaitable(bg_res):
                await bg_res

    async def _run_history_maintenance(self, operation: Callable[[], _T]) -> _T:
        if self._flush_lock is None:
            self._flush_lock = asyncio.Lock()
        if self._history_maintenance_lock is None:
            self._history_maintenance_lock = asyncio.Lock()
        async with self._history_maintenance_lock:
            with self._staff_send_guard:
                self._history_maintenance_active = True
            self._media_paused = True
            epoch = self.store.maintenance_epoch
            try:
                async with self._flush_lock:
                    await self._cancel_inflight_tasks_locked()
                while self._debounced_dispatches:
                    await asyncio.gather(*(asyncio.shield(finished) for finished in self._debounced_dispatches))
                while True:
                    with self._staff_send_guard:
                        pending_sends = tuple(self._pending_staff_sends)
                    if not pending_sends:
                        break
                    await asyncio.wait([asyncio.wrap_future(send) for send in pending_sends])
                async with self._flush_lock:
                    worker = asyncio.create_task(asyncio.to_thread(operation))
                    try:
                        return await asyncio.shield(worker)
                    except asyncio.CancelledError:
                        # Retain maintenance and backup files until the worker finishes, even on repeated cancellation.
                        while not worker.done():
                            try:
                                await asyncio.wait((worker,))
                            except asyncio.CancelledError:
                                continue
                        worker.result()
                        raise
            finally:
                with self._staff_send_guard:
                    self._history_maintenance_active = False
                current_epoch = self.store.maintenance_epoch
                if self._loop is not None and current_epoch == epoch:
                    self._media_pending_epoch = epoch
                elif self._media_pending_epoch != current_epoch:
                    self._media_pending_epoch = None
                self._media_paused = False
                self._start_inbound_media_worker()
                self._defer_immediate_batches(epoch=current_epoch)
                self.notify_scheduler()

    async def clear_operational_history(self) -> dict[str, int]:
        """Cancel in-flight batch tasks and atomically clear all operational history tables."""
        return await self._run_history_maintenance(self.store.clear_operational_history)

    async def restore_from_sqlite(
        self,
        source_path: str | Any,
        *,
        include_config: bool = False,
        media_files: Mapping[str, bytes] | None = None,
        sync_media: bool = False,
        media_stats: dict[str, int] | None = None,
    ) -> dict[str, int]:
        """Cancel in-flight batch/media tasks and atomically restore history (and optional config/media) from backup."""
        def _restore() -> dict[str, int]:
            restored = self.store.restore_from_sqlite(
                source_path,
                include_config=include_config,
                media_files=media_files,
                sync_media=sync_media,
                media_stats=media_stats,
            )
            if include_config:
                self._reload_restored_configuration()
            return restored

        return await self._run_history_maintenance(_restore)

    def _reload_restored_configuration(self) -> None:
        if self.responder is None:
            return
        templates = (
            "reload_templates" if callable(getattr(self.responder, "reload_templates", None))
            else "reload_builtin_templates"
        )
        for name in (
            "reload_learned_rules", templates, "reload_filter_rules",
            "reload_prompts", "reload_policies", "reload_presets",
        ):
            reload_fn = getattr(self.responder, name, None)
            if callable(reload_fn):
                try:
                    reload_fn()
                except Exception as exc:
                    _LOGGER.warning("Post-restore %s failed: reason=%s", name, type(exc).__name__)

    async def start(self, *, wait_for_recovery: bool = True) -> list[FlushOutcome]:
        """Start the scheduler and optionally wait for the initial batch and reply recovery."""
        self._loop = asyncio.get_running_loop()
        self._wakeup = asyncio.Event()
        self._flush_lock = asyncio.Lock()
        self._stop_requested = False

        epoch, pending_replies = await asyncio.to_thread(self.store.recover_pending_outbound_replies)
        recovered_flushed = (
            await asyncio.to_thread(self.store.recover_uncommitted_flushed_batches)
            if self.commit_handler is not None else []
        )
        by_reader: defaultdict[tuple[str, str], tuple[list[sqlite3.Row], list[FlushOutcome]]] = defaultdict(
            lambda: ([], []),
        )
        for row in pending_replies:
            by_reader[row["account_id"], row["reader_id"]][0].append(row)
        for outcome in recovered_flushed:
            batch = outcome.batch
            by_reader[batch.account_id, batch.reader_id][1].append(outcome)
        recovery = deque(by_reader.items())
        recovered_open = []
        if wait_for_recovery:
            recovered_open = await self._drain_due_batches(recovery=recovery, recovery_epoch=epoch)
        else:
            self._startup_recovery_done = self._loop.create_future()
            self._startup_recovery_readers = dict.fromkeys(by_reader)
        if self._stop_requested:
            return [*recovered_flushed, *recovered_open] if wait_for_recovery else []
        try:
            await self.purge_expired_now()
        except Exception as exc:
            log_warning(
                "system",
                "maintenance.startup_purge_failed",
                f"启动阶段过期数据清理失败：{type(exc).__name__}",
                flow_stage="系统启动 → 清理异常",
                detail=format_exception_detail(exc),
                store=self.store,
                also_stdlib=False,
            )
            _LOGGER.warning(
                "Support startup expiry purge failed: reason=%s",
                type(exc).__name__,
                extra={"_runtime_log_recorded": True},
            )
        now_epoch = self.store.now()
        self._last_purge_epoch = now_epoch
        self._last_stale_recovery_epoch = now_epoch
        self._start_recovery_readers(recovery, epoch)
        self._defer_immediate_batches(epoch=self.store.maintenance_epoch)
        recovered_immediate, _ = await self._refill_immediate_tasks()
        self._scheduler_task = self._loop.create_task(
            self._scheduler_loop(recovery, epoch), name="support-merge-scheduler",
        )

        epoch, pending_replies = await asyncio.to_thread(self.store.recover_pending_inbound_work)
        self._notify_inbound_media(epoch)
        if pending_replies:
            recovery = self._loop.create_task(
                self._recover_pending_inbound_replies(pending_replies, epoch),
                name="support-inbound-recovery",
            )
            self._track_draining_task(recovery)

        next_deadline = self.store.next_open_deadline()
        log_info(
            "pipeline",
            "pipeline.started",
            f"消息合批调度管道已启动（mode={'debounce' if self.store.merge_enabled else 'immediate'}，恢复批次={len(recovered_flushed) + len(recovered_open) + recovered_immediate}）",
            flow_stage="系统启动 → 调度管道就绪",
            detail={
                "merge_enabled": self.store.merge_enabled,
                "max_preempts": self.store.max_preempts,
                "recovered_flushed": len(recovered_flushed),
                "recovered_open": len(recovered_open),
                "recovered_immediate": recovered_immediate,
                "auto_reply": self.auto_reply_enabled,
                "gray_enroll": bool(self.gray_enroll_keyword),
            },
            store=self.store,
            also_stdlib=False,
        )
        _LOGGER.info(
            "Support pipeline started: merge_enabled=%s max_preempts=%s recovered_flushed=%d recovered_open=%d recovered_immediate=%d pending_open_deadline=%s auto_reply=%s gray_enroll=%s",
            str(self.store.merge_enabled).lower(),
            self.store.max_preempts,
            len(recovered_flushed),
            len(recovered_open),
            recovered_immediate,
            f"{next_deadline:.3f}" if next_deadline is not None else "-",
            str(self.auto_reply_enabled).lower(),
            str(bool(self.gray_enroll_keyword)).lower(),
            extra={"_runtime_log_recorded": True},
        )
        return [*recovered_flushed, *recovered_open] if wait_for_recovery else []

    async def stop(self, *, drain_timeout_seconds: float = 5.0) -> None:
        """Stop timers, briefly drain scheduler and in-flight tasks within timeout, and cancel pending."""
        self._stop_requested = True
        if self._wakeup is not None:
            self._wakeup.set()

        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, float(drain_timeout_seconds))

        tasks_to_drain: set[asyncio.Task[None]] = set()
        if self._scheduler_task is not None:
            tasks_to_drain.add(self._scheduler_task)
        for _, task in self._active_tasks.values():
            tasks_to_drain.add(task)
        tasks_to_drain.update(self._draining_tasks)
        tasks_to_drain.update(self._immediate_tasks)
        tasks_to_drain.update(self._scheduled_debounces)
        for task in self._media_tasks:
            if not task.done() and task.get_loop() is loop:
                tasks_to_drain.add(task)

        if tasks_to_drain:
            remaining = max(0.0, deadline - loop.time())
            done, pending = await asyncio.wait(tasks_to_drain, timeout=remaining)
            if done:
                await asyncio.gather(*done, return_exceptions=True)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

        stop_bg = getattr(self.responder, "stop_background_tasks", None)
        if callable(stop_bg):
            remaining = max(0.0, deadline - loop.time())
            bg_res = stop_bg(timeout=remaining)
            if inspect.isawaitable(bg_res):
                await bg_res

        self._scheduler_task = None
        if self._startup_recovery_done is not None:
            self._startup_recovery_done.set_result(None)
            self._startup_recovery_done = None
        self._scheduled_debounces.clear()
        for waiting in self._startup_recovery_readers.values():
            if waiting is not None:
                waiting.set_result(None)
        self._startup_recovery_readers.clear()
        self._active_tasks.clear()
        self._immediate_tasks.clear()
        self._immediate_backlog = None
        self._draining_tasks.clear()
        self._media_tasks.clear()
        self._media_pending_epoch = None
        self._pending_promoted_batches.clear()
        self._wakeup = None
        self._loop = None

    def notify_scheduler(self) -> None:
        """Wake the merge scheduler on its running event loop when a deadline may have changed."""
        if self._loop is None or self._wakeup is None or self._loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self._loop:
            self._wakeup.set()
        else:
            self._loop.call_soon_threadsafe(self._wakeup.set)

    def _resolve_template_reply(self, template_id: str, fallback_const: str) -> str:
        """Resolve a fixed reply template from responder's dynamic catalog, falling back safely."""
        if self.responder is not None and hasattr(self.responder, "get_builtin_reply"):
            try:
                resolved = self.responder.get_builtin_reply(template_id)
                if isinstance(resolved, str) and resolved:
                    return resolved
            except Exception:
                pass
        return fallback_const

    def ingest_sync(
        self,
        payload: dict[str, Any],
        *,
        client_ip: str = "",
        received_at_epoch: float | None = None,
        relay_id: str = "",
    ) -> IngestResult:
        """Synchronously classify and commit one inbound payload to SQLite."""
        msg_type = payload.get("msg_type") if isinstance(payload.get("msg_type"), str) else ""
        content = payload.get("content") if isinstance(payload.get("content"), str) else ""
        event = payload.get("event") if isinstance(payload.get("event"), str) else ""
        reader_id = payload.get("from_user") if isinstance(payload.get("from_user"), str) else ""
        extra_greetings: frozenset[str] = frozenset()
        extra_invalids: frozenset[str] = frozenset()
        if self.responder is not None and hasattr(self.responder, "get_learned_filter_tokens"):
            try:
                extra_greetings, extra_invalids = self.responder.get_learned_filter_tokens()
            except Exception:
                extra_greetings, extra_invalids = frozenset(), frozenset()
        rule_catalog: Any = None
        if self.responder is not None and hasattr(self.responder, "get_filter_rule_catalog"):
            try:
                rule_catalog = self.responder.get_filter_rule_catalog()
            except Exception:
                rule_catalog = None
        decision = classify_message(
            msg_type=msg_type,
            content=content,
            event=event,
            gray_enroll_keyword=self.gray_enroll_keyword,
            extra_greeting_tokens=extra_greetings,
            extra_invalid_tokens=extra_invalids,
            rule_catalog=rule_catalog,
        )
        result = self.store.ingest_event(
            payload,
            decision,
            client_ip=client_ip,
            received_at_epoch=received_at_epoch,
            static_member=reader_id.strip() in self.auto_reply_allowlist,
            relay_id=relay_id,
        )
        if (
            not result.duplicate
            and decision.reason in ("learned_greeting", "learned_invalid")
            and self.responder is not None
            and hasattr(self.responder, "match_learned_filter_rule")
        ):
            try:
                matched_id = self.responder.match_learned_filter_rule(decision.category, content)
                if matched_id is not None:
                    self.store.record_learned_rule_hit(matched_id)
            except Exception:
                pass
        safe_reason = _safe_token(result.filter_decision.reason) or "-"
        batch_id = result.batch.batch_id if result.batch is not None else None
        reader_hash = mask_reader_id(reader_id)

        if result.duplicate:
            log_debug(
                "filter",
                "filter.duplicate",
                f"检测到重复消息并跳过处理（seq={result.seq}）",
                flow_stage="入站 → 重复消息去重",
                seq=result.seq,
                batch_id=batch_id,
                case_id=result.staff_case_id,
                detail={
                    "category": result.filter_decision.category,
                    "reason": safe_reason,
                    "reader_hash": reader_hash,
                },
                store=self.store,
            )
        else:
            category = result.filter_decision.category
            if category == "human_request":
                flow_stage = "Filter → 人工请求直通"
                summary = f"读者请求人工跟进并登记工单（case #{result.staff_case_id if result.staff_case_id is not None else '-'}）"
                detail = {
                    "category": category,
                    "reason": safe_reason,
                    "case_id": result.staff_case_id,
                    "reader_hash": reader_hash,
                    "text_len": len(content),
                }
            elif category == "question":
                flow_stage = "Filter → 进入提问队列"
                summary = (
                    f"Filter 判定为提问并入队（batch #{batch_id}，累计 {result.batch.message_count} 条，状态 {result.batch.status}）"
                    if result.batch is not None
                    else f"Filter 判定为提问（seq={result.seq}）"
                )
                detail: dict[str, Any] = {
                    "category": category,
                    "reason": safe_reason,
                    "batch_id": batch_id,
                    "count": result.batch.message_count if result.batch is not None else None,
                    "gen": result.batch.generation if result.batch is not None else None,
                    "batch_status": result.batch.status if result.batch is not None else "",
                    "reader_hash": reader_hash,
                    "text_len": len(content),
                }
            elif category == "emergency":
                flow_stage = "Filter → 紧急求助直通"
                summary = (
                    f"Filter 命中紧急求助规则，已直通创建紧急工单 #{result.staff_case_id}"
                    if result.staff_case_id is not None
                    else f"Filter 命中紧急求助规则（seq={result.seq}）"
                )
                detail = {
                    "category": category,
                    "reason": safe_reason,
                    "case_id": result.staff_case_id,
                    "reader_hash": reader_hash,
                    "text_len": len(content),
                }
            elif category == "feedback":
                flow_stage = "Filter → 意见反馈登记"
                summary = f"Filter 识别为意见反馈并登记（feedback #{result.feedback_id if result.feedback_id is not None else '-'}）"
                detail = {
                    "category": category,
                    "reason": safe_reason,
                    "feedback_id": result.feedback_id,
                    "reader_hash": reader_hash,
                    "text_len": len(content),
                }
            elif category == "greeting":
                flow_stage = "Filter → 问候直返"
                summary = "Filter 识别为问候消息并下发欢迎引导"
                detail = {
                    "category": category,
                    "reason": safe_reason,
                    "reader_hash": reader_hash,
                    "text_len": len(content),
                }
            elif category == "gray_enroll":
                flow_stage = "Filter → 动态灰度名单"
                summary = f"Filter 命中动态灰度入组口令（enrolled={bool(result.allowlist_enrolled)}）"
                detail = {
                    "category": category,
                    "enrolled": bool(result.allowlist_enrolled),
                    "reader_hash": reader_hash,
                }
            else:
                flow_stage = "Filter → 过滤忽略"
                summary = f"Filter 过滤非问答消息（category={category}，reason={safe_reason}）"
                detail = {
                    "category": category,
                    "reason": safe_reason,
                    "msg_type": _safe_token(msg_type) or "unknown",
                    "reader_hash": reader_hash,
                    "text_len": len(content),
                }
            log_info(
                "filter",
                "filter.classified",
                summary,
                flow_stage=flow_stage,
                seq=result.seq,
                batch_id=batch_id,
                case_id=result.staff_case_id,
                detail=detail,
                store=self.store,
                also_stdlib=False,
            )

        log_debug(
            "pipeline",
            "ingest.detail",
            f"入站持久化详情（seq={result.seq}，category={result.filter_decision.category}）",
            seq=result.seq,
            batch_id=batch_id,
            case_id=result.staff_case_id,
            detail={
                "mode": "debounce" if self.store.merge_enabled else "immediate",
                "duplicate": result.duplicate,
                "category": result.filter_decision.category,
                "text_len": len(content),
                "reason": safe_reason,
                "preempted_batch_id": result.preempted_batch_id,
                "queued_behind_batch_id": result.queued_behind_batch_id,
                "quiet_deadline": result.batch.quiet_deadline_epoch if result.batch is not None else None,
                "max_deadline": result.batch.max_deadline_epoch if result.batch is not None else None,
                "reader_hash": reader_hash,
            },
            store=self.store,
        )
        _LOGGER.info(
            "Support ingest persisted: seq=%d duplicate=%s category=%s reason=%s batch_id=%s count=%s gen=%s",
            result.seq,
            str(result.duplicate).lower(),
            result.filter_decision.category,
            safe_reason,
            batch_id if batch_id is not None else "-",
            result.batch.message_count if result.batch is not None else "-",
            result.batch.generation if result.batch is not None else "-",
            extra={"_runtime_log_recorded": True},
        )
        return result

    async def _wait_for_history_epoch(self, epoch: int) -> bool:
        while self._history_maintenance_active:
            lock = self._history_maintenance_lock
            assert lock is not None
            async with lock:
                pass
        return epoch == self.store.maintenance_epoch

    async def process_ingest_side_effects(self, result: IngestResult, payload: dict[str, Any]) -> None:
        """Execute post-commit actions: contact/feedback replies, pre-flushes, or merge/preempt."""
        # The HTTP response may have waited in the queue across a clear or restore.
        if result.duplicate or not await self._wait_for_history_epoch(result.maintenance_epoch):
            return
        for pre in result.pre_flushed:
            reader = (pre.batch.account_id, pre.batch.reader_id)
            if reader in self._startup_recovery_readers:
                recovered = self._startup_recovery_readers[reader]
                if recovered is None:
                    recovered = asyncio.get_running_loop().create_future()
                    self._startup_recovery_readers[reader] = recovered
                await asyncio.shield(recovered)
                if self._stop_requested:
                    return
            await self._dispatch_debounced(pre, expected_maintenance_epoch=result.maintenance_epoch)
            if not await self._wait_for_history_epoch(result.maintenance_epoch):
                return

        category = result.filter_decision.category
        if category == "human_request" and result.preempted_batch_id is not None:
            self._cancel_batch_task(result.preempted_batch_id)
        if result.pending_media_attachment_id is not None:
            if self._loop is not None:
                self._notify_inbound_media(result.maintenance_epoch)
            else:
                await self._download_inbound_media(result.seq, result.maintenance_epoch)
            return
        if result.pending_direct_reply:
            epoch, pending = await asyncio.to_thread(self.store.pending_inbound_replies, result.seq)
            if pending and epoch == result.maintenance_epoch and await self._wait_for_history_epoch(epoch):
                await self._process_pending_inbound_reply(pending[0], epoch)
            if not await self._wait_for_history_epoch(result.maintenance_epoch):
                return

        if category == "question" and result.batch is not None:
            if result.batch.status == "open":
                log_debug(
                    "pipeline",
                    "scheduler.wakeup",
                    f"已唤醒合批调度器等待防抖窗口（batch #{result.batch.batch_id}）",
                    seq=result.seq,
                    batch_id=result.batch.batch_id,
                    detail={"flush_at_epoch": result.batch.flush_at_epoch},
                    store=self.store,
                )
                self.notify_scheduler()
            elif result.batch.status == "processing":
                if (
                    result.preempted_batch_id is not None
                    and result.preempted_batch_id != result.batch.batch_id
                ):
                    log_debug(
                        "pipeline",
                        "immediate.preempt_cancel",
                        f"取消被抢占的在途任务（old_batch #{result.preempted_batch_id} -> batch #{result.batch.batch_id}）",
                        seq=result.seq,
                        batch_id=result.batch.batch_id,
                        detail={"preempted_batch_id": result.preempted_batch_id, "gen": result.batch.generation},
                        store=self.store,
                    )
                    self._cancel_batch_task(result.preempted_batch_id)
                log_debug(
                    "pipeline",
                    "immediate.spawn",
                    f"派发立即分诊任务（batch #{result.batch.batch_id} gen={result.batch.generation}）",
                    seq=result.seq,
                    batch_id=result.batch.batch_id,
                    detail={"gen": result.batch.generation, "preempted_batch_id": result.preempted_batch_id},
                    store=self.store,
                )
                self._spawn_immediate_task(result.batch, epoch=result.maintenance_epoch)
            elif result.batch.status == "queued":
                log_debug(
                    "pipeline",
                    "immediate.queued_overflow",
                    f"批次进入排队队列等待前序完成（batch #{result.batch.batch_id}）",
                    seq=result.seq,
                    batch_id=result.batch.batch_id,
                    detail={"queued_behind_batch_id": result.queued_behind_batch_id},
                    store=self.store,
                )

    async def _recover_pending_inbound_replies(self, pending: list[sqlite3.Row], epoch: int) -> None:
        for work in pending:
            if self._stop_requested or epoch != self.store.maintenance_epoch:
                return
            await self._process_pending_inbound_reply(work, epoch)

    async def _process_pending_inbound_reply(self, work: sqlite3.Row, epoch: int) -> None:
        seq = work["event_seq"]
        kind = work["reply_kind"]
        trigger_kind = kind
        if kind in ("gray_enroll_added", "gray_enroll_removed"):
            trigger_kind = "gray_enroll"
            enrolled = kind == "gray_enroll_added"
            log_info(
                "filter", "gray.allowlist_updated",
                "已加入自动回复白名单" if enrolled else "已退出自动回复白名单",
                flow_stage="灰度口令 → 名单更新", seq=seq,
                detail={"enrolled": enrolled, "reader_hash": mask_reader_id(work["reader_id"])},
                store=self.store, also_stdlib=False,
            )
        ref_id = work["reply_ref_id"]
        await self.deliver_reply(
            account_id=work["account_id"],
            reader_id=work["reader_id"],
            trigger_kind=trigger_kind,
            trigger_ref_id=ref_id,
            content=HUMAN_HANDOFF_REPLY if kind == "fallback_staff" else self._resolve_template_reply(
                kind, _INBOUND_REPLY_TEMPLATES[kind],
            ),
            case_id=ref_id if kind in ("fallback_staff", "emergency") else None,
            seq=seq,
            inbound_epoch=epoch,
        )

    def _notify_inbound_media(self, epoch: int) -> None:
        self._media_pending_epoch = epoch
        self._start_inbound_media_worker()

    def _start_inbound_media_worker(self) -> None:
        epoch = self._media_pending_epoch
        if (
            self._loop is not None and not self._stop_requested and not self._media_paused
            and epoch is not None and not self._media_tasks and self._media_io is None
        ):
            self._start_media_task(epoch)

    def _start_media_task(self, epoch: int, *, event_seq: int | None = None) -> asyncio.Task[None]:
        task = asyncio.create_task(self._drain_inbound_media(epoch, event_seq), name="support-inbound-media")
        self._media_tasks.add(task)
        task.add_done_callback(self._media_task_done)
        return task

    def _media_task_done(self, task: asyncio.Task[None]) -> None:
        self._media_tasks.discard(task)
        self._start_inbound_media_worker()

    async def _drain_inbound_media(self, epoch: int, event_seq: int | None) -> None:
        try:
            if event_seq is not None:
                await self._run_inbound_media_download(epoch, event_seq=event_seq)
                return
            while not self._stop_requested:
                if self._media_pending_epoch == epoch:
                    self._media_pending_epoch = None
                if not await self._run_inbound_media_download(epoch):
                    return
        except sqlite3.Error as exc:
            _LOGGER.warning("Inbound media queue claim failed: reason=%s", type(exc).__name__)

    async def _download_inbound_media(self, event_seq: int, expected_epoch: int) -> None:
        """Run one committed download for a caller without a running scheduler."""
        stop_requested = self._stop_requested
        while self._media_tasks or self._media_io is not None:
            waitables = self._media_tasks if self._media_tasks else (self._media_io,)
            await asyncio.wait(waitables, return_when=asyncio.FIRST_COMPLETED)
            if self._stop_requested != stop_requested or self.store.maintenance_epoch != expected_epoch:
                return
        if self._media_paused:
            return

        task = self._start_media_task(expected_epoch, event_seq=event_seq)
        try:
            await task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise

    async def _run_inbound_media_download(self, epoch: int, *, event_seq: int | None = None) -> bool:
        cancelled = threading.Event()
        self._media_io = asyncio.get_running_loop().run_in_executor(
            None, self._consume_inbound_image, epoch, event_seq, cancelled,
        )
        self._media_io.add_done_callback(self._media_io_done)
        try:
            return await asyncio.shield(self._media_io)
        except asyncio.CancelledError:
            # A failed maintenance transaction keeps this claim. A committed one
            # changes the epoch, so the worker will discard the old image.
            if not self._media_paused or self._stop_requested:
                cancelled.set()
            raise

    def _media_io_done(self, work: asyncio.Future[bool]) -> None:
        self._media_io = None
        if not work.cancelled():
            work.exception()
        self._start_inbound_media_worker()

    def _consume_inbound_image(self, expected_epoch: int, event_seq: int | None, cancelled: threading.Event) -> bool:
        with self.store._lock:
            if cancelled.is_set() or (event_seq is None and self._stop_requested):
                return False
            work = self.store.claim_pending_inbound_image(expected_epoch, event_seq=event_seq)
        if work is None:
            return False
        self._fetch_and_save_inbound_image(work, expected_epoch, cancelled)
        return True

    def _fetch_and_save_inbound_image(self, work: sqlite3.Row, expected_epoch: int, cancelled: threading.Event) -> None:
        attachment_id = work["attachment_id"]
        seq = work["event_seq"]
        wechat_media_id = work["wechat_media_id"]
        pic_url = work["source_url"]
        media_store = self.store.media_store
        fetch_media = self.fetch_media_fn

        try:
            if cancelled.is_set() or self.store.maintenance_epoch != expected_epoch:
                return
            if fetch_media is None or media_store is None:
                self.store.update_media_attachment_fetched(
                    attachment_id,
                    status="failed",
                    error="media_fetch_unavailable",
                    expected_maintenance_epoch=expected_epoch,
                    expected_event_seq=seq,
                    expected_wechat_media_id=wechat_media_id,
                )
                return
            try:
                raw_bytes = fetch_media(wechat_media_id, pic_url)
            except (TimeoutError, ConnectionError):
                # The WeChat client already retries its wrapped transport failures.
                if cancelled.is_set() or self._stop_requested or self.store.maintenance_epoch != expected_epoch:
                    return
                raw_bytes = fetch_media(wechat_media_id, pic_url)

            with self.store._lock:
                if raw_bytes is None or cancelled.is_set() or self.store.maintenance_epoch != expected_epoch:
                    return
                stored = media_store.save_bytes(raw_bytes, pending=True)
                storage_names = (stored.storage_name,)
                try:
                    updated = self.store.update_media_attachment_fetched(
                        attachment_id,
                        status="ready",
                        mime_type=stored.mime_type,
                        byte_size=stored.byte_size,
                        storage_name=stored.storage_name,
                        sha256=stored.sha256,
                        error="",
                        expected_maintenance_epoch=expected_epoch,
                        expected_event_seq=seq,
                        expected_wechat_media_id=wechat_media_id,
                    )
                except Exception:
                    finish_pending_uploads(media_store.root_dir, storage_names, committed=False)
                    raise
                finish_pending_uploads(media_store.root_dir, storage_names, committed=updated)
            if not updated:
                return
            log_info(
                "pipeline",
                "media.inbound_saved",
                f"入站图片已下载并持久化（attachment #{attachment_id}，{stored.mime_type}，{stored.byte_size}B）",
                flow_stage="入站媒体 → 本地持久化",
                seq=seq,
                detail={
                    "attachment_id": attachment_id,
                    "mime_type": stored.mime_type,
                    "byte_size": stored.byte_size,
                    "is_gif": stored.is_gif,
                },
                store=self.store,
                also_stdlib=False,
            )
        except Exception as exc:
            err_code = str(exc) if isinstance(exc, MediaValidationError) else type(exc).__name__
            updated = False
            with self.store._lock:
                if cancelled.is_set() or self.store.maintenance_epoch != expected_epoch:
                    return
                try:
                    updated = self.store.update_media_attachment_fetched(
                        attachment_id,
                        status="failed",
                        error=err_code,
                        expected_maintenance_epoch=expected_epoch,
                        expected_event_seq=seq,
                        expected_wechat_media_id=wechat_media_id,
                    )
                except Exception:
                    pass
            if not updated:
                return
            log_warning(
                "pipeline",
                "media.inbound_failed",
                f"入站图片下载或校验失败（attachment #{attachment_id}：{err_code}）",
                flow_stage="入站媒体 → 下载失败",
                seq=seq,
                detail={
                    **format_exception_detail(exc),
                    "attachment_id": attachment_id,
                },
                store=self.store,
                also_stdlib=False,
            )
            _LOGGER.warning(
                "Inbound media fetch failed: attachment_id=%d seq=%s reason=%s",
                attachment_id,
                seq if seq is not None else "-",
                err_code,
                extra={"_runtime_log_recorded": True},
            )

    async def flush_due_now(self) -> list[FlushOutcome]:
        """Flush open debounce batches due now and wait for their downstream hooks."""
        return await self._drain_due_batches()

    def _busy_debounce_readers(
        self, dispatches: Mapping[asyncio.Task[None], tuple[str, str]],
    ) -> tuple[tuple[str, str], ...]:
        readers = set(self._debounced_dispatches.values())
        readers.update(dispatches.values())
        if dispatches is not self._scheduled_debounces:
            readers.update(self._scheduled_debounces.values())
        return tuple(readers)

    def _background_slots(self) -> int:
        return self.max_concurrent_triage - len(self._scheduled_debounces) - len(self._immediate_tasks)

    async def _start_due_batches(
        self, dispatches: dict[asyncio.Task[None], tuple[str, str]], cutoff: float,
    ) -> list[FlushOutcome]:
        if self._stop_requested or self._history_maintenance_active:
            return []
        if self._flush_lock is None:
            self._flush_lock = asyncio.Lock()
        epoch = self.store.maintenance_epoch
        async with self._flush_lock:
            if self._stop_requested or self._history_maintenance_active or epoch != self.store.maintenance_epoch:
                return []
            if dispatches is self._scheduled_debounces:
                slots = self._background_slots()
            else:
                slots = self.max_concurrent_triage - len(dispatches)
                if self._startup_recovery_done is not None:
                    slots = min(slots, self._background_slots())
            if slots <= 0:
                return []
            outcomes = await asyncio.to_thread(
                self.store.flush_due_batches, now_epoch=cutoff, limit=slots,
                blocked_readers=self._busy_debounce_readers(dispatches),
            )
            if not self._stop_requested:
                for outcome in outcomes:
                    batch = outcome.batch
                    task = asyncio.create_task(self._dispatch_debounced(outcome, expected_maintenance_epoch=epoch))
                    dispatches[task] = (batch.account_id, batch.reader_id)
                    task.add_done_callback(self._wake_after_debounce)
        return outcomes

    def _wake_after_debounce(self, _task: asyncio.Task[None]) -> None:
        self.notify_scheduler()

    def _start_recovery_readers(self, recovery: _RecoveryWork, epoch: int) -> None:
        if not recovery or self._stop_requested or self._history_maintenance_active:
            return
        if epoch != self.store.maintenance_epoch:
            for reader, _ in recovery:
                self._release_startup_reader(reader)
            recovery.clear()
            return
        while recovery and self._background_slots() > 0:
            reader, (pending, flushed) = recovery.popleft()
            task = asyncio.create_task(self._recover_reader_work(pending, flushed, epoch))
            self._scheduled_debounces[task] = reader
            task.add_done_callback(partial(self._startup_reader_done, reader, epoch))

    def _release_startup_reader(self, reader: tuple[str, str]) -> None:
        recovered = self._startup_recovery_readers.pop(reader, None)
        if recovered is not None:
            recovered.set_result(None)

    def _startup_reader_done(self, reader: tuple[str, str], epoch: int, _task: asyncio.Task[None]) -> None:
        if reader in self._startup_recovery_readers:
            self._release_startup_reader(reader)
            if not self._stop_requested and not self._history_maintenance_active and epoch == self.store.maintenance_epoch:
                self._defer_immediate_batches(epoch=epoch)
                return
        self.notify_scheduler()

    async def _drain_due_batches(
        self, *, recovery: _RecoveryWork | None = None, recovery_epoch: int = 0,
    ) -> list[FlushOutcome]:
        cutoff = self.store.now()
        outcomes: list[FlushOutcome] = []
        dispatches = self._scheduled_debounces if recovery is not None else {}
        dispatch_error: BaseException | None = None
        try:
            while True:
                if recovery:
                    await self._wait_for_history_epoch(recovery_epoch)
                    self._start_recovery_readers(recovery, recovery_epoch)
                outcomes.extend(await self._start_due_batches(dispatches, cutoff))
                if not dispatches:
                    if self._stop_requested or self._history_maintenance_active or not self._debounced_dispatches:
                        break
                    active = tuple(self._debounced_dispatches.items())
                    readers_due = await asyncio.to_thread(
                        self.store.due_open_readers, cutoff, tuple({reader for _, reader in active}),
                    )
                    blockers = [finished for finished, reader in active if reader in readers_due]
                    if not blockers:
                        break
                    await asyncio.wait(blockers, return_when=asyncio.FIRST_COMPLETED)
                    continue
                done, _ = await asyncio.wait(dispatches, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    dispatches.pop(task, None)
                    try:
                        task.result()
                    except BaseException as exc:
                        if dispatch_error is None:
                            dispatch_error = exc
            if dispatch_error is not None:
                raise dispatch_error
            return outcomes
        finally:
            for task in dispatches:
                task.cancel()
            if dispatches:
                await asyncio.gather(*dispatches, return_exceptions=True)
                dispatches.clear()

    async def _recover_reader_work(
        self, pending: list[sqlite3.Row], flushed: list[FlushOutcome], epoch: int,
    ) -> None:
        for row in pending:
            if self._stop_requested or not await self._wait_for_history_epoch(epoch):
                return
            if row["trigger_kind"] == "staff_feedback_receipt":
                await self.deliver_pending_feedback_receipt(row["reply_id"], expected_maintenance_epoch=epoch)
                continue
            async with self.reader_reply_locks.acquire(row["account_id"], row["reader_id"]):
                await self._deliver_reply(
                    account_id=row["account_id"], reader_id=row["reader_id"],
                    trigger_kind=row["trigger_kind"], trigger_ref_id=row["trigger_ref_id"],
                    content=row["content"], seq=row["outbox_event_seq"], batch_id=row["batch_id"],
                    case_id=row["staff_case_id"], outbox_run_id=row["outbox_run_id"], recovery_epoch=epoch,
                )
        for outcome in flushed:
            if self._stop_requested:
                return
            await self._dispatch_debounced(outcome, expected_maintenance_epoch=epoch)

    async def wait_for_idle(self, timeout: float = 5.0) -> None:
        """Await startup recovery and active background work (for testing/shutdown)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            tasks = self._immediate_tasks | self._draining_tasks | self._media_tasks
            tasks.update(self._scheduled_debounces)
            if self._startup_recovery_done is not None:
                tasks.add(self._startup_recovery_done)
            has_backlog = self._immediate_backlog is not None and not self._stop_requested
            media_io = self._media_io if self._media_pending_epoch is not None and not self._media_paused else None
            if not tasks and not has_backlog and media_io is None:
                return
            remaining = deadline - loop.time()
            if remaining <= 0.0:
                raise asyncio.TimeoutError("Timed out waiting for immediate tasks")
            if has_backlog and self._background_slots() > 0:
                await asyncio.wait_for(self._refill_immediate_tasks(), timeout=remaining)
                tasks.update(self._immediate_tasks)
            if tasks or media_io is not None:
                await asyncio.wait(
                    tasks if media_io is None else (*tasks, media_io),
                    timeout=max(0.0, deadline - loop.time()), return_when=asyncio.FIRST_COMPLETED,
                )

    def _track_draining_task(self, task: asyncio.Task[None]) -> None:
        if task.done():
            return
        if task not in self._draining_tasks:
            self._draining_tasks.add(task)
            task.add_done_callback(self._draining_tasks.discard)

    def _cancel_batch_task(self, batch_id: int) -> None:
        existing = self._active_tasks.get(batch_id)
        if existing is not None:
            _, task = existing
            if not task.done() and not task.cancelling():
                self._track_draining_task(task)
                task.cancel()

    def _defer_immediate_batches(self, *, epoch: int, first_id: int = 0) -> None:
        backlog = self._immediate_backlog
        if backlog is None or epoch > backlog[0]:
            self._immediate_backlog = (epoch, first_id, None)
        elif epoch == backlog[0]:
            self._immediate_backlog = (epoch, min(first_id, backlog[1]), None)
        self.notify_scheduler()

    def _spawn_immediate_task(self, batch: BatchSnapshot, *, epoch: int, from_backlog: bool = False) -> bool:
        batch_id, expected_generation = batch.batch_id, batch.generation
        if self._loop is None or self._loop.is_closed() or self._stop_requested:
            return False
        if batch_id in self._pending_promoted_batches:
            return False
        existing = self._active_tasks.get(batch_id)
        if existing is not None and not existing[1].done():
            if expected_generation <= existing[0]:
                return False
            self._cancel_batch_task(batch_id)
            self._defer_immediate_batches(epoch=epoch, first_id=batch_id)
            return False
        if (
            not from_backlog
            or (batch.account_id, batch.reader_id) in self._startup_recovery_readers
            or self._background_slots() <= 0
        ):
            self._defer_immediate_batches(epoch=epoch, first_id=batch_id)
            return False
        task = self._loop.create_task(
            self._run_immediate_task(batch),
            name=f"support-immediate-{batch_id}-g{expected_generation}",
        )
        self._active_tasks[batch_id] = (expected_generation, task)
        self._immediate_tasks.add(task)
        task.add_done_callback(lambda done: self._immediate_task_done(batch_id, epoch, done))
        return True

    def _immediate_task_done(self, batch_id: int, epoch: int, task: asyncio.Task[None]) -> None:
        slots_were_full = self._background_slots() <= 0
        self._immediate_tasks.discard(task)
        tracked = self._active_tasks.get(batch_id)
        if tracked is not None and tracked[1] is task:
            del self._active_tasks[batch_id]
        if self._stop_requested:
            return
        # A triage provider may finish normally after catching CancelledError.
        if task.cancelled() or task.cancelling():
            self._defer_immediate_batches(epoch=epoch, first_id=batch_id)
        elif slots_were_full or self._immediate_backlog is not None:
            self.notify_scheduler()

    def _load_immediate_page(
        self, epoch: int, first_id: int, cutoff: float | None, excluded: tuple[int, ...], limit: int,
        *, blocked_readers: tuple[tuple[str, str], ...] = (),
    ) -> list[BatchSnapshot]:
        store = self.store
        placeholders = ", ".join("?" for _ in excluded)
        reader_filter = """
            AND (b.account_id, b.reader_id) NOT IN (
                SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]') FROM json_each(?)
            )
        """ if blocked_readers else ""
        reader_params = (json.dumps(blocked_readers),) if blocked_readers else ()
        with store._lock, store._conn:
            if store.maintenance_epoch != epoch:
                return []
            rows = store._conn.execute(
                f"""
                SELECT b.* FROM merge_batches AS b
                WHERE b.batch_id >= ? AND (? IS NULL OR b.last_received_at_epoch <= ?)
                  AND b.batch_id NOT IN ({placeholders})
                  {reader_filter}
                  AND ((b.status = 'processing' AND b.route_stage NOT IN ('waiting_supplement', 'supplement_timeout')) OR (
                      b.status = 'queued' AND NOT EXISTS (
                          SELECT 1 FROM merge_batches AS active
                          WHERE active.account_id = b.account_id AND active.reader_id = b.reader_id
                            AND active.status IN ('open', 'processing')
                      )
                  ))
                ORDER BY b.batch_id ASC LIMIT ?
                """,
                (first_id, cutoff, cutoff, *excluded, *reader_params, limit),
            ).fetchall()
            for i, row in enumerate(rows):
                if row["status"] == "queued":
                    rows[i] = store._conn.execute(
                        """
                        UPDATE merge_batches SET status = 'processing', generation = 1,
                            preempt_locked = 0, max_deadline_epoch = ?
                        WHERE batch_id = ? AND status = 'queued' RETURNING *
                        """,
                        (store.now() + store.max_wait_seconds, row["batch_id"]),
                    ).fetchone()
            return [store._row_to_batch(row) for row in rows]

    def _load_immediate_work(
        self, epoch: int, backlog: tuple[int, int, float | None] | None, excluded: tuple[int, ...], slots: int,
        blocked_readers: tuple[tuple[str, str], ...],
    ) -> tuple[list[BatchSnapshot], list[BatchSnapshot], float | None]:
        with self.store._lock:
            if epoch != self.store.maintenance_epoch:
                return [], [], None
            due, deadline = self.store.resume_due_supplements(slots, excluded=excluded, blocked_readers=blocked_readers)
            page = []
            if backlog is not None and len(due) < slots:
                _, first_id, cutoff = backlog
                page = self._load_immediate_page(epoch, first_id, cutoff, excluded, slots - len(due),
                                                 blocked_readers=blocked_readers)
            return due, page, deadline

    async def _refill_immediate_tasks(self, *, stale_grace: float | None = None) -> tuple[int, float | None]:
        if self._stop_requested or self._history_maintenance_active or self._flush_lock is None:
            return 0, None
        async with self._flush_lock:
            if self._stop_requested or self._history_maintenance_active:
                return 0, None
            epoch = self.store.maintenance_epoch
            backlog = self._immediate_backlog
            if backlog is not None and backlog[0] != epoch:
                self._immediate_backlog = backlog = None
            if backlog is None and stale_grace is not None:
                cutoff = self.store.now() - stale_grace if stale_grace > 0.0 else None
                self._immediate_backlog = backlog = (epoch, 0, cutoff)
            slots = self._background_slots()
            if slots <= 0:
                return 0, None
            excluded = tuple(self._active_tasks.keys() | self._pending_promoted_batches)
            due, page, deadline = await self._call_store_with_sqlite_retry(
                self._load_immediate_work, epoch, backlog, excluded, slots, tuple(self._startup_recovery_readers),
            )
            if self._stop_requested or self._history_maintenance_active or epoch != self.store.maintenance_epoch:
                return 0, None
            spawned = sum(self._spawn_immediate_task(batch, epoch=epoch, from_backlog=True) for batch in due)
            ordinary_slots = slots - len(due)
            if ordinary_slots and deadline is not None and deadline <= self.store.now():
                self.notify_scheduler()
                return spawned, deadline
            cutoff = None
            if backlog is not None:
                cutoff = backlog[2]
                if ordinary_slots and self._immediate_backlog is backlog:
                    self._immediate_backlog = (
                        (epoch, page[-1].batch_id + 1, cutoff) if len(page) == ordinary_slots else None
                    )
            for batch in page:
                if not self._spawn_immediate_task(batch, epoch=epoch, from_backlog=True):
                    continue
                spawned += 1
                if cutoff is not None:
                    age = self.store.now() - batch.last_received_at_epoch
                    log_warning(
                        "pipeline",
                        "batch.stale_recovered",
                        f"恢复滞留处理中批次（batch #{batch.batch_id} gen={batch.generation} age={age:.1f}s）",
                        flow_stage="队列监控 → 恢复滞留批次",
                        batch_id=batch.batch_id,
                        detail={"gen": batch.generation, "age_s": round(age, 1)},
                        store=self.store,
                    )
            return spawned, deadline

    async def recover_stale_processing_now(self, *, min_age_seconds: float | None = None) -> int:
        """Schedule orphaned batches after their grace period, within available immediate slots."""
        if self._stop_requested or self._loop is None or self._loop.is_closed():
            return 0
        grace = (
            self.stale_processing_grace_seconds
            if min_age_seconds is None
            else max(0.0, float(min_age_seconds))
        )
        spawned, _ = await self._refill_immediate_tasks(stale_grace=grace)
        return spawned

    async def _call_store_with_sqlite_retry(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        try:
            return await asyncio.to_thread(fn, *args, **kwargs)
        except sqlite3.OperationalError:
            if self._stop_requested:
                raise
            await asyncio.sleep(0.05)
            return await asyncio.to_thread(fn, *args, **kwargs)

    def _get_triage_semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._triage_sem is None or self._triage_sem_loop is not loop:
            self._triage_sem = asyncio.Semaphore(self.max_concurrent_triage)
            self._triage_sem_loop = loop
        return self._triage_sem

    async def _run_triage(self, outcome: FlushOutcome, *, retry_epoch: int | None = None) -> Any:
        if outcome.route_stage == "ready_for_triage" and self.triage_fn is not None:
            sem = self._get_triage_semaphore()
            async with sem:
                if retry_epoch is not None and (
                    not await asyncio.to_thread(self.store.is_current_triage_source, outcome, retry_epoch)
                    or self._stop_requested
                ):
                    return None
                if outcome.batch.route_stage == 'supplement_timeout':
                    res = self.triage_fn(outcome, allow_wait=False)
                else:
                    res = self.triage_fn(outcome)
                if inspect.isawaitable(res):
                    return await res
                return res
        return None

    async def _escalate_failed_batch(self, outcome: FlushOutcome, *, expected_epoch: int | None = None) -> None:
        """Last-resort staff escalation when triage or commit fails so no reader message is silently dropped."""
        if outcome.route_stage != "ready_for_triage" or not outcome.batch.reader_id:
            return
        epoch = self.store.maintenance_epoch if expected_epoch is None else expected_epoch
        try:
            merged_text = (outcome.batch.merged_text or "").strip()
            summary = merged_text[:120] or "自动分流异常待人工核查"
            source_seq = outcome.event_seqs[-1] if outcome.event_seqs else None
            created_case = await asyncio.to_thread(
                self.store.create_staff_case,
                account_id=outcome.batch.account_id,
                reader_id=outcome.batch.reader_id,
                summary=summary,
                latest_message=merged_text or summary,
                source_batch_id=outcome.batch.batch_id,
                source_event_seq=source_seq,
                case_kind="staff_todo",
                expected_maintenance_epoch=epoch,
                expected_batch_generation=outcome.batch.generation,
            )
            if created_case is None:
                return
            created_case_id = created_case.case_id
            try:
                from .responder import FALLBACK_TEMPLATE_REPLY

                account_id, reader_id = outcome.batch.account_id, outcome.batch.reader_id
                if source_seq is not None and await asyncio.to_thread(
                    self.store.session_has_human_case, account_id, reader_id, source_seq, exclude_case_id=created_case_id,
                ):
                    return
                kind = "fallback_tier2_error"
                content = self._resolve_template_reply("fallback", FALLBACK_TEMPLATE_REPLY)
                run_id = None
                if outcome.batch.status == "flushed" and not await self.auto_reply_shadow_reason(account_id, reader_id, kind):
                    run_id = await asyncio.to_thread(
                        self.store.record_triage_run, batch_id=outcome.batch.batch_id,
                        account_id=account_id, reader_id=reader_id, generation=outcome.batch.generation,
                        clarified_already=False, stage_path=kind, reply_preview=content,
                        staff_case_id=created_case_id, outbound=(kind, created_case_id, source_seq),
                        expected_maintenance_epoch=epoch,
                    )
                    if not run_id:
                        return
                await self._deliver_reply(
                    account_id=account_id,
                    reader_id=reader_id,
                    trigger_kind=kind,
                    trigger_ref_id=created_case_id,
                    content=content,
                    outbox_run_id=run_id,
                    case_id=created_case_id,
                    batch_id=outcome.batch.batch_id,
                    seq=source_seq,
                )
            except Exception as reply_exc:
                log_warning(
                    "pipeline",
                    "batch.escalation_reply_failed",
                    f"兜底建单后补发提示失败（batch #{outcome.batch.batch_id}：{type(reply_exc).__name__}）",
                    flow_stage="分诊异常 → 兜底补发失败",
                    seq=source_seq,
                    batch_id=outcome.batch.batch_id,
                    case_id=created_case_id,
                    detail=format_exception_detail(reply_exc),
                    store=self.store,
                )
        except Exception as exc:
            log_error(
                "pipeline",
                "batch.escalation_failed",
                f"兜底人工建单失败（batch #{outcome.batch.batch_id}：{type(exc).__name__}）",
                flow_stage="兜底建单 → 执行失败",
                seq=outcome.event_seqs[-1] if outcome.event_seqs else None,
                batch_id=outcome.batch.batch_id,
                detail=format_exception_detail(exc),
                store=self.store,
                also_stdlib=False,
            )
            _LOGGER.warning(
                "Support failed-batch escalation failed: batch_id=%d reason=%s",
                outcome.batch.batch_id,
                type(exc).__name__,
                extra={"_runtime_log_recorded": True},
            )

    async def _run_immediate_task(self, batch: BatchSnapshot) -> None:
        async with self._batch_locks.acquire(batch.account_id, batch.reader_id):
            await self._process_immediate_generation(batch.batch_id, batch.generation)

    async def _process_immediate_generation(self, batch_id: int, expected_generation: int) -> None:
        maintenance_epoch = getattr(self.store, "maintenance_epoch", None)
        try:
            prepared = await self._call_store_with_sqlite_retry(
                self.store.prepare_immediate_generation, batch_id, expected_generation
            )
            if prepared is None:
                return
            current_batch = await asyncio.to_thread(self.store.get_batch, batch_id)
            if current_batch is not None and current_batch.route_stage == "staff_case_appended":
                return

            triage_result: Any = None
            triage_failed = False
            try:
                triage_result = await self._run_triage(prepared)
            except WaitForSupplement:
                await self._call_store_with_sqlite_retry(self.store.wait_for_supplement, prepared.batch)
                self.notify_scheduler()
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                triage_failed = True
                log_error(
                    "pipeline",
                    "batch.triage_failed",
                    f"立即分诊异常，升级人工兜底（batch #{batch_id} gen={expected_generation}：{type(exc).__name__}）",
                    flow_stage="分诊异常 → 升级人工兜底",
                    seq=prepared.event_seqs[-1] if prepared.event_seqs else None,
                    batch_id=batch_id,
                    detail={**format_exception_detail(exc), "gen": expected_generation, "mode": "immediate"},
                    store=self.store,
                    also_stdlib=False,
                )
                _LOGGER.warning(
                    "Support immediate triage failed: batch_id=%d gen=%d reason=%s",
                    batch_id,
                    expected_generation,
                    type(exc).__name__,
                    extra={"_runtime_log_recorded": True},
                )

            committed, promoted = await self._call_store_with_sqlite_retry(
                self.store.commit_batch_generation,
                batch_id,
                expected_generation,
                route_stage=prepared.route_stage,
                staff_case_id=prepared.staff_case_id,
                same_case_reason=prepared.same_case_reason,
            )
            if committed is None:
                log_debug(
                    "pipeline",
                    "batch.stale_discarded",
                    f"陈旧代次在提交前已作废丢弃（batch #{batch_id} gen={expected_generation}）",
                    batch_id=batch_id,
                    detail={"gen": expected_generation},
                    store=self.store,
                )
                _LOGGER.info(
                    "Support stale generation discarded before commit: batch_id=%d gen=%d",
                    batch_id,
                    expected_generation,
                    extra={"_runtime_log_recorded": True},
                )
                return

            if (
                maintenance_epoch is not None
                and getattr(self.store, "maintenance_epoch", None) != maintenance_epoch
            ):
                return

            if promoted is not None:
                self._pending_promoted_batches.add(promoted.batch_id)
            cancelled = False
            try:
                completed = await self._dispatch_flushed_outcome(
                    committed,
                    run_triage=False,
                    triage_result=triage_result,
                    triage_failed=triage_failed,
                )
                if completed and not self.store.merge_enabled and self.store.max_preempts is None:
                    await asyncio.to_thread(self.store.finish_debounce_dispatch, committed.batch, maintenance_epoch)
            except asyncio.CancelledError:
                cancelled = True
                raise
            finally:
                if promoted is not None:
                    self._pending_promoted_batches.discard(promoted.batch_id)
                    if (
                        not cancelled
                        and not self._stop_requested
                        and (
                            maintenance_epoch is None
                            or getattr(self.store, "maintenance_epoch", None) == maintenance_epoch
                        )
                    ):
                        log_info(
                            "pipeline",
                            "batch.queued_promoted",
                            f"排队批次晋升处理（batch #{promoted.batch_id} gen={promoted.generation}）",
                            flow_stage="排队队列 → 晋升处理",
                            batch_id=promoted.batch_id,
                            detail={"previous_batch_id": batch_id, "gen": promoted.generation},
                            store=self.store,
                        )
                        self._spawn_immediate_task(promoted, epoch=maintenance_epoch)
        except asyncio.CancelledError:
            log_info(
                "pipeline",
                "batch.preempted",
                f"在途批次被新消息抢占重跑（batch #{batch_id} gen={expected_generation}）",
                flow_stage="队列 → 新消息抢占重跑",
                batch_id=batch_id,
                detail={"gen": expected_generation},
                store=self.store,
                also_stdlib=False,
            )
            _LOGGER.info(
                "Support in-flight generation preempted: batch_id=%d gen=%d",
                batch_id,
                expected_generation,
                extra={"_runtime_log_recorded": True},
            )
            raise
        except Exception as exc:
            log_error(
                "pipeline",
                "batch.task_failed",
                f"立即处理任务未预期异常（batch #{batch_id} gen={expected_generation}：{type(exc).__name__}）",
                flow_stage="立即任务 → 未预期异常",
                batch_id=batch_id,
                detail={**format_exception_detail(exc), "gen": expected_generation},
                store=self.store,
                also_stdlib=False,
            )
            _LOGGER.warning(
                "Support immediate task failed: batch_id=%d gen=%d reason=%s",
                batch_id,
                expected_generation,
                type(exc).__name__,
                extra={"_runtime_log_recorded": True},
            )

    async def _scheduler_loop(self, recovery: _RecoveryWork, recovery_epoch: int) -> None:
        assert self._wakeup is not None
        backoff = min(1.0, self.poll_interval_seconds)
        while not self._stop_requested:
            flush_failed = False
            made_progress = False
            try:
                for task in tuple(self._scheduled_debounces):
                    if task.done():
                        del self._scheduled_debounces[task]
                        if not task.cancelled():
                            task.result()
                self._start_recovery_readers(recovery, recovery_epoch)
                outcomes = await self._start_due_batches(self._scheduled_debounces, self.store.now())
                made_progress = bool(outcomes)
                if (
                    self._startup_recovery_done is not None and not recovery and not self._scheduled_debounces
                    and not self._history_maintenance_active
                ):
                    self._startup_recovery_done.set_result(None)
                    self._startup_recovery_done = None
            except Exception as exc:
                flush_failed = True
                log_error(
                    "pipeline",
                    "scheduler.flush_failed",
                    f"调度器刷出到期批次失败：{type(exc).__name__}",
                    flow_stage="调度循环 → 刷批异常",
                    detail=format_exception_detail(exc),
                    store=self.store,
                    also_stdlib=False,
                )
                _LOGGER.warning(
                    "Support scheduler flush failed: reason=%s",
                    type(exc).__name__,
                    extra={"_runtime_log_recorded": True},
                )

            if self._stop_requested:
                break

            now_epoch = self.store.now()
            if (
                self.purge_interval_seconds > 0
                and now_epoch - self._last_purge_epoch >= self.purge_interval_seconds
            ):
                try:
                    await self.purge_expired_now()
                except Exception as exc:
                    log_error(
                        "pipeline",
                        "scheduler.purge_failed",
                        f"调度器定期清理异常：{type(exc).__name__}",
                        flow_stage="调度循环 → 清理异常",
                        detail=format_exception_detail(exc),
                        store=self.store,
                        also_stdlib=False,
                    )
                    _LOGGER.warning(
                        "Support scheduler expiry purge failed: reason=%s",
                        type(exc).__name__,
                        extra={"_runtime_log_recorded": True},
                    )
                self._last_purge_epoch = self.store.now()
                now_epoch = self._last_purge_epoch

            if self._stop_requested:
                break

            now_epoch = self.store.now()
            recover_stale = (
                self.stale_recovery_interval_seconds > 0
                and now_epoch - self._last_stale_recovery_epoch >= self.stale_recovery_interval_seconds
            )
            immediate_failed = False
            supplement_deadline: float | None = None
            try:
                spawned, supplement_deadline = await self._refill_immediate_tasks(
                    stale_grace=self.stale_processing_grace_seconds if recover_stale else None,
                )
                made_progress |= spawned > 0
            except Exception as exc:
                immediate_failed = True
                log_error(
                    "pipeline",
                    "scheduler.stale_recovery_failed",
                    f"调度器恢复滞留批次异常：{type(exc).__name__}",
                    flow_stage="调度循环 → 恢复异常",
                    detail=format_exception_detail(exc),
                    store=self.store,
                    also_stdlib=False,
                )
                _LOGGER.warning(
                    "Support scheduler stale processing recovery failed: reason=%s",
                    type(exc).__name__,
                    extra={"_runtime_log_recorded": True},
                )
            if recover_stale:
                self._last_stale_recovery_epoch = self.store.now()

            if self._stop_requested:
                break

            deadline_failed = False
            next_deadline: float | None = None
            try:
                if self._background_slots() > 0 and not self._history_maintenance_active:
                    blocked = self._busy_debounce_readers(self._scheduled_debounces)
                    if blocked:
                        next_deadline = await asyncio.to_thread(self.store._next_eligible_open_deadline, blocked)
                    else:
                        next_deadline = await asyncio.to_thread(self.store.next_open_deadline)
                    if supplement_deadline is not None:
                        next_deadline = supplement_deadline if next_deadline is None else min(next_deadline, supplement_deadline)
            except Exception as exc:
                deadline_failed = True
                log_error(
                    "pipeline",
                    "scheduler.deadline_failed",
                    f"调度器读取下一次截止时间异常：{type(exc).__name__}",
                    flow_stage="调度循环 → 截止检查异常",
                    detail=format_exception_detail(exc),
                    store=self.store,
                    also_stdlib=False,
                )
                _LOGGER.warning(
                    "Support scheduler deadline check failed: reason=%s",
                    type(exc).__name__,
                    extra={"_runtime_log_recorded": True},
                )

            now_epoch = self.store.now()
            delay: float | None = None
            if deadline_failed:
                delay = backoff
            else:
                if next_deadline is not None:
                    delay = max(0.0, next_deadline - now_epoch)
                if self.purge_interval_seconds > 0:
                    next_purge_delay = max(
                        0.0, (self._last_purge_epoch + self.purge_interval_seconds) - now_epoch
                    )
                    delay = next_purge_delay if delay is None else min(delay, next_purge_delay)
                if self.stale_recovery_interval_seconds > 0:
                    next_stale_delay = max(
                        0.0,
                        (self._last_stale_recovery_epoch + self.stale_recovery_interval_seconds)
                        - now_epoch,
                    )
                    delay = next_stale_delay if delay is None else min(delay, next_stale_delay)

            if immediate_failed or flush_failed:
                delay = backoff if delay is None else min(delay, backoff)
            if delay is None:
                await self._wakeup.wait()
                self._wakeup.clear()
                continue

            if delay == 0.0:
                if flush_failed or not made_progress:
                    delay = backoff
                else:
                    await asyncio.sleep(0)
                    continue
            try:
                await asyncio.wait_for(self._wakeup.wait(), timeout=delay)
                self._wakeup.clear()
            except asyncio.TimeoutError:
                pass

    async def _dispatch_debounced(self, outcome: FlushOutcome, *, expected_maintenance_epoch: int) -> None:
        epoch = expected_maintenance_epoch
        if not await self._wait_for_history_epoch(epoch):
            return
        finished = asyncio.get_running_loop().create_future()
        reader = (outcome.batch.account_id, outcome.batch.reader_id)
        self._debounced_dispatches[finished] = reader
        try:
            async with self._batch_locks.acquire(*reader):
                if epoch != self.store.maintenance_epoch:
                    return
                # The next callback can arrive before an earlier batch's callback or scheduler task.
                last_attempted = 0
                while True:
                    page = await asyncio.to_thread(
                        self.store.recover_uncommitted_flushed_batches, through=outcome.batch, limit=1,
                    )
                    if not page:
                        break
                    pending = page[0]
                    batch_id = pending.batch.batch_id
                    if batch_id == last_attempted:
                        return
                    own_batch = batch_id == outcome.batch.batch_id
                    if own_batch and pending.batch.generation == outcome.batch.generation:
                        pending = outcome
                    completed = await self._dispatch_flushed_outcome(pending, run_triage=True)
                    if completed:
                        await asyncio.to_thread(self.store.finish_debounce_dispatch, pending.batch, epoch)
                    if own_batch:
                        return
                    last_attempted = batch_id
                if outcome.route_stage != "ready_for_triage":
                    await self._dispatch_flushed_outcome(outcome, run_triage=True)
        finally:
            del self._debounced_dispatches[finished]
            finished.set_result(None)
            self.notify_scheduler()

    async def _dispatch_flushed_outcome(
        self,
        outcome: FlushOutcome,
        *,
        run_triage: bool,
        triage_result: Any = None,
        triage_failed: bool = False,
    ) -> bool:
        epoch = self.store.maintenance_epoch
        source_seq = outcome.event_seqs[-1] if outcome.event_seqs else None
        safe_reason = _safe_token(outcome.same_case_reason) or "-"
        log_info(
            "pipeline",
            "batch.flushed",
            f"批次提交分诊（batch #{outcome.batch.batch_id}，消息数 {outcome.batch.message_count}，route={outcome.route_stage}）",
            flow_stage="队列 → 提交分诊",
            seq=source_seq,
            batch_id=outcome.batch.batch_id,
            case_id=outcome.staff_case_id,
            detail={
                "count": outcome.batch.message_count,
                "gen": outcome.batch.generation,
                "preempts": outcome.batch.preempt_count,
                "route_stage": outcome.route_stage,
                "same_case_reason": safe_reason,
                "event_seqs": list(outcome.event_seqs),
            },
            store=self.store,
            also_stdlib=False,
        )
        _LOGGER.info(
            "Support batch flushed: batch_id=%d count=%d gen=%d preempts=%d route=%s case_id=%s reason=%s",
            outcome.batch.batch_id,
            outcome.batch.message_count,
            outcome.batch.generation,
            outcome.batch.preempt_count,
            outcome.route_stage,
            outcome.staff_case_id if outcome.staff_case_id is not None else "-",
            safe_reason,
            extra={"_runtime_log_recorded": True},
        )
        current_batch = await asyncio.to_thread(self.store.get_batch, outcome.batch.batch_id)
        handoff_won = current_batch is not None and current_batch.route_stage == "staff_case_appended"
        for attempt in ("initial", "retry", "fallback"):
            if attempt != "initial":
                if self._stop_requested:
                    return False
                triage_result = None  # Use the commit handler's atomic staff fallback without a target.
            if not handoff_won and (attempt == "retry" or (attempt == "initial" and run_triage)):
                try:
                    triage_result = await self._run_triage(outcome, retry_epoch=epoch if attempt == "retry" else None)
                except Exception as exc:
                    triage_failed = True
                    log_error(
                        "pipeline",
                        "batch.triage_failed",
                        f"批次分诊异常，升级人工兜底（batch #{outcome.batch.batch_id}：{type(exc).__name__}）",
                        flow_stage="分诊异常 → 升级人工兜底",
                        seq=source_seq,
                        batch_id=outcome.batch.batch_id,
                        detail={**format_exception_detail(exc), "mode": "debounce"},
                        store=self.store,
                        also_stdlib=False,
                    )
                    _LOGGER.warning(
                        "Support batch triage failed: batch_id=%d reason=%s",
                        outcome.batch.batch_id,
                        type(exc).__name__,
                        extra={"_runtime_log_recorded": True},
                    )
            async with self.staff_reply_context(
                outcome.batch.account_id, outcome.batch.reader_id, epoch,
            ) as admitted_epoch:
                if admitted_epoch is None:
                    return False
                if not handoff_won:
                    current_batch = await asyncio.to_thread(self.store.get_batch, outcome.batch.batch_id)
                    if current_batch is None or current_batch.generation != outcome.batch.generation:
                        return False
                    handoff_won = current_batch.route_stage == "staff_case_appended"
                if epoch != self.store.maintenance_epoch or (attempt != "initial" and self._stop_requested):
                    return False
                commit_failed = False
                if self.commit_handler is not None and not handoff_won:
                    try:
                        commit_res = self.commit_handler(outcome, triage_result)
                        if inspect.isawaitable(commit_res):
                            await commit_res
                    except TriageTargetUnavailable:
                        continue  # Release the send lock before redoing triage.
                    except Exception as exc:
                        commit_failed = True
                        log_error(
                            "pipeline",
                            "batch.commit_failed",
                            f"分诊结果提交异常，升级人工兜底（batch #{outcome.batch.batch_id}：{type(exc).__name__}）",
                            flow_stage="提交异常 → 升级人工兜底",
                            seq=source_seq,
                            batch_id=outcome.batch.batch_id,
                            detail=format_exception_detail(exc),
                            store=self.store,
                            also_stdlib=False,
                        )
                        _LOGGER.warning(
                            "Support batch commit handler failed: batch_id=%d reason=%s",
                            outcome.batch.batch_id,
                            type(exc).__name__,
                            extra={"_runtime_log_recorded": True},
                        )
                if attempt == "retry" and commit_failed:
                    continue
                if attempt == "initial" and (triage_failed or commit_failed) and not handoff_won:
                    await self._escalate_failed_batch(outcome, expected_epoch=epoch)
            break
        else:
            return False
        if self.on_batch_flushed is not None:
            try:
                hook_result = self.on_batch_flushed(outcome)
                if inspect.isawaitable(hook_result):
                    await hook_result
            except Exception as exc:
                log_warning(
                    "pipeline",
                    "batch.post_hook_failed",
                    f"批次后置钩子异常（batch #{outcome.batch.batch_id}：{type(exc).__name__}）",
                    flow_stage="队列 → 后置钩子异常",
                    seq=source_seq,
                    batch_id=outcome.batch.batch_id,
                    detail=format_exception_detail(exc),
                    store=self.store,
                    also_stdlib=False,
                )
                _LOGGER.warning(
                    "Support batch post-flush hook failed: batch_id=%d reason=%s",
                    outcome.batch.batch_id,
                    type(exc).__name__,
                    extra={"_runtime_log_recorded": True},
                )

        return not (triage_failed or commit_failed)

    def _auto_reply_uses_allowlist(self, trigger_kind: str) -> bool:
        if trigger_kind == "gray_enroll":
            return False
        if self.auto_reply_shadow_level == "templates":
            return trigger_kind not in {"preset_exact", "preset_learned", "preset_decision"}
        return bool(self.auto_reply_allowlist or self.gray_enroll_keyword)

    async def auto_reply_shadow_reason(self, account_id: str, reader_id: str, trigger_kind: str) -> str | None:
        if self.auto_reply_shadow_level == "full":
            return "shadow_level"
        if not self.auto_reply_enabled or self.send_text_fn is None:
            return "disabled"
        if self._auto_reply_uses_allowlist(trigger_kind):
            allowed = await asyncio.to_thread(
                self.store.is_allowlisted, account_id, reader_id, static_member=reader_id in self.auto_reply_allowlist
            )
            if not allowed:
                return "shadow_level" if self.auto_reply_shadow_level == "templates" else "not_in_allowlist"
        return None

    async def deliver_reply(
        self,
        *,
        account_id: str,
        reader_id: str,
        trigger_kind: str,
        trigger_ref_id: int | None,
        content: str,
        batch_id: int | None = None,
        case_id: int | None = None,
        seq: int | None = None,
        outbox_run_id: int | None = None,
        inbound_epoch: int | None = None,
    ) -> int:
        async with self.reader_reply_locks.acquire(account_id, reader_id):
            return await self._deliver_reply(
                account_id=account_id,
                reader_id=reader_id,
                trigger_kind=trigger_kind,
                trigger_ref_id=trigger_ref_id,
                content=content,
                batch_id=batch_id,
                case_id=case_id,
                seq=seq,
                outbox_run_id=outbox_run_id,
                inbound_epoch=inbound_epoch,
            )

    def staff_reply_epoch(self) -> int | None:
        """Snapshot history for a new send only when maintenance is idle."""
        with self._staff_send_guard:
            return None if self._history_maintenance_active else self.store.maintenance_epoch

    @contextlib.asynccontextmanager
    async def staff_reply_context(
        self, account_id: str, reader_id: str, expected_epoch: int | None = None,
    ) -> AsyncIterator[int | None]:
        """Hold the reader's send context through delivery and local settlement."""
        key = (asyncio.current_task(), account_id, reader_id)
        with self._staff_send_guard:
            active = self._staff_send_epochs.get(key)
        if active is not None:
            active_epoch, _completion = active
            yield active_epoch if expected_epoch in (None, active_epoch) else None
            return
        epoch = self.staff_reply_epoch()
        if epoch is None or (expected_epoch is not None and expected_epoch != epoch):
            yield None
            return
        async with self.reader_reply_locks.acquire(account_id, reader_id):
            completion = None
            with self._staff_send_guard:
                if not self._history_maintenance_active and self.store.maintenance_epoch == epoch:
                    completion = Future[None]()
                    self._staff_send_epochs[key] = (epoch, completion)
                    self._pending_staff_sends[completion] = None
            if completion is None:
                yield None
                return
            try:
                yield epoch
            finally:
                with self._staff_send_guard:
                    pending = self._pending_staff_sends.get(completion)
                    self._staff_send_epochs.pop(key, None)
                    if pending is None:
                        self._pending_staff_sends.pop(completion, None)
                if pending is not None:
                    self.reader_reply_locks.defer_release(account_id, reader_id, completion)
                elif not completion.done():
                    completion.set_result(None)

    async def run_staff_action_in_thread(
        self, fn: Callable[..., _T], /, *args: Any,
        on_cancelled_finish: Callable[[], object] | None = None, **kwargs: Any,
    ) -> _T:
        call = partial(copy_context().run, fn, *args, **kwargs)
        worker = asyncio.get_running_loop().run_in_executor(None, call)
        task = asyncio.current_task()
        with self._staff_send_guard:
            active_key = next((key for key in self._staff_send_epochs if key[0] is task), None)
            active = self._staff_send_epochs.get(active_key) if active_key is not None else None
            completion = active[1] if active is not None else Future[None]()
            self._pending_staff_sends[completion] = worker
        try:
            result = await asyncio.shield(worker)
        except asyncio.CancelledError:
            # Keep the active reader context until the transport and cancellation settlement finish.
            def finish(result: asyncio.Future[_T]) -> None:
                try:
                    if not result.cancelled():
                        result.exception()
                    # Startup recovery settles interrupted sends after shutdown.
                    if on_cancelled_finish is not None and not self._stop_requested:
                        on_cancelled_finish()
                finally:
                    with self._staff_send_guard:
                        self._pending_staff_sends.pop(completion, None)
                    completion.set_result(None)

            worker.add_done_callback(finish)
            raise
        except BaseException:
            with self._staff_send_guard:
                if active is not None:
                    self._pending_staff_sends[completion] = None
                else:
                    self._pending_staff_sends.pop(completion, None)
                    if not completion.done():
                        completion.set_result(None)
            raise
        else:
            with self._staff_send_guard:
                if completion not in self._pending_staff_sends:
                    return result
                if active is not None:
                    self._pending_staff_sends[completion] = None
                else:
                    self._pending_staff_sends.pop(completion, None)
                    completion.set_result(None)
            return result

    async def deliver_pending_feedback_receipt(
        self, reply_id: int, *, expected_maintenance_epoch: int,
    ) -> dict[str, Any]:
        """Claim and send one durable feedback receipt through the staff direct-reply path."""
        pending = await asyncio.to_thread(self.store.get_feedback_receipt_reply, reply_id)
        if pending is None:
            return {"ok": False, "status": "failed", "reply_id": None, "errmsg": "receipt_not_found"}
        status = str(pending["status"])
        if status != "pending":
            return {
                "ok": status == "sent", "status": status, "reply_id": int(reply_id),
                "errmsg": "" if status == "sent" else str(pending.get("errmsg") or status),
            }
        return await self.deliver_staff_reply(
            account_id=str(pending["account_id"]), reader_id=str(pending["reader_id"]),
            trigger_ref_id=int(pending["trigger_ref_id"]), content=str(pending["content"]),
            operator_username=str(pending["operator_username"] or ""),
            trigger_kind="staff_feedback_receipt", seq=int(pending["outbox_event_seq"]),
            expected_maintenance_epoch=expected_maintenance_epoch, pending_reply_id=int(reply_id),
        )

    @_guard_staff_send
    async def deliver_staff_reply(
        self,
        *,
        account_id: str,
        reader_id: str,
        trigger_ref_id: int | None,
        content: str,
        operator_username: str = "",
        trigger_kind: str = "staff_dashboard_reply",
        seq: int | None = None,
        case_id: int | None = None,
        expected_department: str | None = None,
        expected_maintenance_epoch: int | None = None,
        reader_event_snapshot: int | None = None,
        pending_reply_id: int | None = None,
        batch_seqs: tuple[int, ...] | None = None,
    ) -> dict[str, Any]:
        """Send an explicit librarian reply directly via custom/send, bypassing auto-reply allowlist gating."""
        resolved_case_id = (case_id or trigger_ref_id) if trigger_kind == "staff_case_reply" else None
        resolved_seq = (
            seq
            if type(seq) is int
            else (
                trigger_ref_id
                if trigger_kind == "staff_dashboard_reply" and type(trigger_ref_id) is int
                else None
            )
        )
        reader_hash = mask_reader_id(reader_id)
        epoch = self.store.maintenance_epoch if expected_maintenance_epoch is None else expected_maintenance_epoch
        sender = self.send_text_fn
        if pending_reply_id is None:
            if reader_event_snapshot is None:
                reader_event_snapshot = resolved_seq if trigger_kind == "staff_dashboard_reply" else self.store.latest_reader_event_seq(account_id, reader_id)
            reply_id = self.store.record_outbound_reply(
                account_id=account_id,
                reader_id=reader_id,
                trigger_kind=trigger_kind,
                trigger_ref_id=trigger_ref_id,
                content=content,
                delivery_mode="direct_https",
                status="sending" if sender is not None else "failed",
                errmsg="" if sender is not None else "send_client_unavailable",
                operator_username=operator_username,
                expected_maintenance_epoch=epoch,
                outbox_event_seq=resolved_seq,
                outbox_case_id=resolved_case_id,
                outbox_expected_department=expected_department,
                outbox_clear_ignored_seq=resolved_seq,
                outbox_reader_event_seq=reader_event_snapshot,
                batch_seqs=batch_seqs,
            )
        else:
            claimed = self.store.claim_feedback_receipt(pending_reply_id, epoch)
            if claimed is None:
                current = self.store.get_feedback_receipt_reply(pending_reply_id)
                current_status = str(current["status"]) if current is not None else "failed"
                return {
                    "ok": current_status == "sent", "status": current_status,
                    "reply_id": pending_reply_id if current is not None else None,
                    "errcode": None,
                    "errmsg": "" if current_status == "sent" else str(current.get("errmsg") or current_status) if current else "receipt_not_found",
                }
            reply_id = int(claimed["reply_id"])
            if claimed["status"] != "sending":
                return {
                    "ok": False, "status": str(claimed["status"]), "reply_id": reply_id,
                    "errcode": None, "errmsg": str(claimed.get("errmsg") or claimed["status"]),
                }
            content = str(claimed["content"])
            trigger_ref_id = int(claimed["trigger_ref_id"])
            operator_username = str(claimed["operator_username"] or "")
            resolved_seq = int(claimed["outbox_event_seq"])
        if not reply_id:
            return {"ok": False, "status": "failed", "reply_id": None, "errcode": None, "errmsg": "stale_reply_context"}
        if sender is None:
            if pending_reply_id is not None:
                self.store.finish_outbound_reply(
                    reply_id, status="failed", errmsg="send_client_unavailable", expected_epoch=epoch,
                )
            log_error(
                "outbound",
                "outbound.failed",
                "馆员直复发送失败：微信发送客户端未就绪",
                flow_stage="微信出站 → 发送异常",
                seq=resolved_seq,
                case_id=resolved_case_id,
                reply_id=reply_id,
                detail={
                    "reason": "send_client_unavailable",
                    "trigger_kind": trigger_kind,
                    "operator": operator_username or "-",
                    "reply_len": len(content),
                    "reader_hash": reader_hash,
                },
                store=self.store,
            )
            return {
                "ok": False,
                "status": "failed",
                "reply_id": reply_id,
                "errcode": None,
                "errmsg": "send_client_unavailable",
            }
        try:
            result = await self.run_staff_action_in_thread(sender, reader_id, content)
        except (Exception, asyncio.CancelledError) as exc:
            errmsg = type(exc).__name__
            recorded = self.store.finish_outbound_reply(reply_id, status="unknown", errmsg=errmsg, expected_epoch=epoch)
            if recorded:
                log_error(
                    "outbound",
                    "outbound.failed",
                    f"馆员直复微信送达状态未知：{errmsg}",
                    flow_stage="微信出站 → 送达状态未知",
                    seq=resolved_seq,
                    case_id=resolved_case_id,
                    reply_id=reply_id,
                    detail={
                        **format_exception_detail(exc, include_error_detail=False),
                        "status": "unknown",
                        "trigger_kind": trigger_kind,
                        "operator": operator_username or "-",
                        "reply_len": len(content),
                        "reader_hash": reader_hash,
                    },
                    store=self.store,
                    also_stdlib=False,
                )
                _LOGGER.warning(
                    "Staff dashboard reply unconfirmed: reply_id=%d ref_id=%s reason=%s",
                    reply_id,
                    trigger_ref_id if trigger_ref_id is not None else "-",
                    errmsg,
                    extra={"_runtime_log_recorded": True},
                )
            if isinstance(exc, asyncio.CancelledError):
                raise
            return {
                "ok": False,
                "status": "unknown",
                "reply_id": reply_id if recorded else None,
                "errcode": None,
                "errmsg": errmsg,
            }

        ok = bool(result.get("ok"))
        errcode = result.get("errcode") if type(result.get("errcode")) is int else None
        errmsg = wechat_delivery_reason(ok=ok, errcode=errcode)
        duration_ms = result.get("duration_ms") if type(result.get("duration_ms")) is int else None
        delivery_mode = result.get("mode") if isinstance(result.get("mode"), str) else "direct_https"
        status = "sent" if ok else "failed"
        recorded = self.store.finish_outbound_reply(
            reply_id,
            delivery_mode=delivery_mode,
            status=status,
            errcode=errcode,
            errmsg=errmsg,
            duration_ms=duration_ms,
            expected_epoch=epoch,
            batch_seqs=batch_seqs,
        )
        delivery = {
            "ok": ok,
            "status": status,
            "reply_id": reply_id if recorded else None,
            "errcode": errcode,
            "errmsg": errmsg,
            "duration_ms": duration_ms,
        }
        if not recorded:
            return delivery
        if ok:
            log_info(
                "outbound",
                "outbound.sent",
                f"馆员直复微信出站成功（reply #{reply_id}）",
                flow_stage="馆员直复 → 微信出站成功",
                seq=resolved_seq,
                case_id=resolved_case_id,
                reply_id=reply_id,
                duration_ms=duration_ms,
                detail={
                    "trigger_kind": trigger_kind,
                    "delivery_mode": delivery_mode,
                    "errcode": errcode,
                    "operator": operator_username or "-",
                    "reply_len": len(content),
                    "reader_hash": reader_hash,
                },
                store=self.store,
                also_stdlib=False,
            )
        else:
            log_warning(
                "outbound",
                "outbound.rejected",
                f"馆员直复被微信接口拒收（errcode={errcode if errcode is not None else '-'}）",
                flow_stage="微信出站 → 接口拒收",
                seq=resolved_seq,
                case_id=resolved_case_id,
                reply_id=reply_id,
                duration_ms=duration_ms,
                detail={
                    "errcode": errcode,
                    "reason": errmsg,
                    "trigger_kind": trigger_kind,
                    "delivery_mode": delivery_mode,
                    "operator": operator_username or "-",
                    "reply_len": len(content),
                    "reader_hash": reader_hash,
                },
                store=self.store,
                also_stdlib=False,
            )
        _LOGGER.info(
            "Staff dashboard reply finished: reply_id=%d ref_id=%s ok=%s errcode=%s duration_ms=%s",
            reply_id,
            trigger_ref_id if trigger_ref_id is not None else "-",
            str(ok).lower(),
            errcode if errcode is not None else "-",
            duration_ms if duration_ms is not None else "-",
            extra={"_runtime_log_recorded": True},
        )
        return delivery

    @_guard_staff_send
    async def deliver_staff_image_reply(
        self,
        *,
        account_id: str,
        reader_id: str,
        trigger_ref_id: int | None,
        image_bytes: bytes,
        filename: str = "reply.png",
        operator_username: str = "",
        trigger_kind: str = "staff_dashboard_reply",
        seq: int | None = None,
        case_id: int | None = None,
        expected_department: str | None = None,
        expected_maintenance_epoch: int | None = None,
        reader_event_snapshot: int | None = None,
        batch_seqs: tuple[int, ...] | None = None,
    ) -> dict[str, Any]:
        """Validate, deliver via WeChat custom/send image API, and locally persist a staff image reply."""
        resolved_case_id = (case_id or trigger_ref_id) if trigger_kind == "staff_case_reply" else None
        resolved_seq = (
            seq
            if type(seq) is int
            else (
                trigger_ref_id
                if trigger_kind == "staff_dashboard_reply" and type(trigger_ref_id) is int
                else None
            )
        )
        reader_hash = mask_reader_id(reader_id)
        epoch = self.store.maintenance_epoch if expected_maintenance_epoch is None else expected_maintenance_epoch

        try:
            mime_type, _ext = validate_image_bytes(image_bytes, outbound_wechat_only=True)
        except MediaValidationError as exc:
            return {
                "ok": False,
                "status": "failed",
                "errcode": None,
                "errmsg": str(exc),
                "reply_id": None,
                "attachment_id": None,
            }
        if reader_event_snapshot is None:
            reader_event_snapshot = resolved_seq if trigger_kind == "staff_dashboard_reply" else self.store.latest_reader_event_seq(account_id, reader_id)

        def _record_reply(
            status: str, *, errmsg: str = "", errcode: int | None = None,
            duration_ms: int | None = None, delivery_mode: str = "direct_https",
        ) -> int:
            return self.store.record_outbound_reply(
                account_id=account_id,
                reader_id=reader_id,
                trigger_kind=trigger_kind,
                trigger_ref_id=trigger_ref_id,
                content="[图片回复]",
                delivery_mode=delivery_mode,
                status=status,
                errmsg=errmsg,
                errcode=errcode,
                duration_ms=duration_ms,
                operator_username=operator_username,
                msg_type="image",
                expected_maintenance_epoch=epoch,
                outbox_event_seq=resolved_seq,
                outbox_case_id=resolved_case_id,
                outbox_expected_department=expected_department,
                outbox_clear_ignored_seq=resolved_seq,
                outbox_reader_event_seq=reader_event_snapshot,
                batch_seqs=batch_seqs,
            )

        sender = self.send_image_fn
        if sender is None:
            reply_id = _record_reply("failed", errmsg="send_client_unavailable")
            if reply_id:
                log_error(
                    "outbound",
                    "outbound.failed",
                    "馆员图片回复发送失败：微信图片发送客户端未就绪",
                    flow_stage="微信出站 → 发送异常",
                    seq=resolved_seq,
                    case_id=resolved_case_id,
                    reply_id=reply_id,
                    detail={
                        "reason": "send_client_unavailable",
                        "msg_type": "image",
                        "trigger_kind": trigger_kind,
                        "operator": operator_username or "-",
                        "byte_size": len(image_bytes),
                        "mime_type": mime_type,
                        "reader_hash": reader_hash,
                    },
                    store=self.store,
                )
            return {
                "ok": False,
                "status": "failed",
                "reply_id": reply_id or None,
                "attachment_id": None,
                "errcode": None,
                "errmsg": "send_client_unavailable" if reply_id else "stale_reply_context",
            }

        send_guard = threading.Lock()
        cancelled = False
        reply_id: int | None = None

        def _before_send() -> bool:
            nonlocal reply_id
            with send_guard:
                if cancelled:
                    return False
                reply_id = _record_reply("sending")
                return bool(reply_id)

        try:
            if "before_send" in inspect.signature(sender).parameters:
                result = await self.run_staff_action_in_thread(
                    sender, reader_id, image_bytes, filename, mime_type, before_send=_before_send,
                )
            elif _before_send():
                result = await self.run_staff_action_in_thread(sender, reader_id, image_bytes, filename, mime_type)
            else:
                result = {"ok": False, "errmsg": "stale_reply_context"}
        except (Exception, asyncio.CancelledError) as exc:
            # Cancelling to_thread does not stop an upload already running in the worker.
            with send_guard:
                cancelled = isinstance(exc, asyncio.CancelledError)
            errmsg = type(exc).__name__
            status = "unknown" if reply_id else "failed"
            if reply_id:
                if not self.store.finish_outbound_reply(reply_id, status=status, errmsg=errmsg, expected_epoch=epoch):
                    reply_id = None
            elif reply_id is None:
                reply_id = _record_reply("failed", errmsg=errmsg)
            if reply_id:
                log_error(
                    "outbound",
                    "outbound.failed",
                    f"馆员图片回复微信送达状态未知：{errmsg}" if status == "unknown" else f"馆员图片上传异常：{errmsg}",
                    flow_stage="微信出站 → 送达状态未知" if status == "unknown" else "微信出站 → 发送异常",
                    seq=resolved_seq,
                    case_id=resolved_case_id,
                    reply_id=reply_id,
                    detail={
                        **format_exception_detail(exc, include_error_detail=False),
                        "status": status,
                        "msg_type": "image",
                        "trigger_kind": trigger_kind,
                        "operator": operator_username or "-",
                        "byte_size": len(image_bytes),
                        "mime_type": mime_type,
                        "reader_hash": reader_hash,
                    },
                    store=self.store,
                    also_stdlib=False,
                )
                _LOGGER.warning(
                    "Staff image reply interrupted: reply_id=%d ref_id=%s status=%s reason=%s",
                    reply_id,
                    trigger_ref_id if trigger_ref_id is not None else "-",
                    status,
                    errmsg,
                    extra={"_runtime_log_recorded": True},
                )
            if cancelled:
                raise
            return {
                "ok": False,
                "status": status,
                "reply_id": reply_id or None,
                "attachment_id": None,
                "errcode": None,
                "errmsg": errmsg,
            }

        ok = bool(result.get("ok"))
        errcode = result.get("errcode") if type(result.get("errcode")) is int else None
        errmsg = wechat_delivery_reason(ok=ok, errcode=errcode)
        duration_ms = result.get("duration_ms") if type(result.get("duration_ms")) is int else None
        delivery_mode = result.get("mode") if isinstance(result.get("mode"), str) else "direct_https"
        status = "sent" if ok else "failed"
        if not ok and errcode is None and result.get("errmsg") == "stale_reply_context":
            errmsg = "stale_reply_context"
        media_store = self.store.media_store

        def _finish_image_reply(rep_id: int) -> tuple[int | None, int | None]:
            with self.store._lock:
                if self.store.maintenance_epoch != epoch:
                    return None, None
                image_attachment: dict[str, Any] | None = None
                storage_names: tuple[str, ...] = ()
                if ok and media_store is not None:
                    wechat_media_id = ""
                    for media_key in ("wechat_media_id", "media_id"):
                        raw_media_id = result.get(media_key)
                        if isinstance(raw_media_id, str) and raw_media_id.strip():
                            wechat_media_id = raw_media_id.strip()
                            break
                    try:
                        stored = media_store.save_bytes(image_bytes, outbound_wechat_only=True, pending=True)
                        storage_names = (stored.storage_name,)
                        image_attachment = {
                            "mime_type": stored.mime_type,
                            "byte_size": stored.byte_size,
                            "storage_name": stored.storage_name,
                            "sha256": stored.sha256,
                            "wechat_media_id": wechat_media_id,
                        }
                    except Exception as exc:
                        log_warning(
                            "outbound",
                            "media.outbound_save_failed",
                            f"馆员图片回复已送达微信，但本地留存失败：{type(exc).__name__}",
                            flow_stage="馆员图片回复 → 本地留存异常",
                            seq=resolved_seq,
                            case_id=resolved_case_id,
                            detail=format_exception_detail(exc),
                            store=self.store,
                            also_stdlib=False,
                        )
                recorded = self.store.finish_outbound_reply(
                    rep_id,
                    delivery_mode=delivery_mode,
                    status=status,
                    errcode=errcode,
                    errmsg=errmsg,
                    duration_ms=duration_ms,
                    expected_epoch=epoch,
                    outbound_image=image_attachment,
                    batch_seqs=batch_seqs,
                )
                att_id: int | None = None
                if storage_names:
                    if recorded:
                        row = self.store._conn.execute(
                            "SELECT attachment_id FROM media_attachments WHERE reply_id = ? AND direction = 'outbound'",
                            (rep_id,),
                        ).fetchone()
                        att_id = int(row["attachment_id"]) if row is not None else None
                    finish_pending_uploads(media_store.root_dir, storage_names, committed=recorded)
                return (rep_id, att_id) if recorded else (None, None)

        attachment_id = None
        if reply_id is None:
            reply_id = _record_reply(
                status, errmsg=errmsg, errcode=errcode, duration_ms=duration_ms, delivery_mode=delivery_mode,
            )
        elif reply_id:
            if ok and media_store is not None:
                reply_id, attachment_id = await self.run_staff_action_in_thread(_finish_image_reply, reply_id)
            else:
                reply_id, attachment_id = _finish_image_reply(reply_id)
        delivery = {
            "ok": ok,
            "status": status,
            "reply_id": reply_id or None,
            "attachment_id": attachment_id,
            "errcode": errcode,
            "errmsg": errmsg,
            "duration_ms": duration_ms,
        }
        if not reply_id:
            return delivery
        if ok:
            log_info(
                "outbound",
                "outbound.sent",
                f"馆员图片回复微信出站成功（reply #{reply_id}）",
                flow_stage="馆员直复 → 微信图片出站成功",
                seq=resolved_seq,
                case_id=resolved_case_id,
                reply_id=reply_id,
                duration_ms=duration_ms,
                detail={
                    "msg_type": "image",
                    "attachment_id": attachment_id,
                    "mime_type": mime_type,
                    "byte_size": len(image_bytes),
                    "trigger_kind": trigger_kind,
                    "delivery_mode": delivery_mode,
                    "errcode": errcode,
                    "operator": operator_username or "-",
                    "reader_hash": reader_hash,
                },
                store=self.store,
                also_stdlib=False,
            )
        else:
            log_warning(
                "outbound",
                "outbound.rejected",
                f"馆员图片回复被微信接口拒收（errcode={errcode if errcode is not None else '-'}）",
                flow_stage="微信出站 → 接口拒收",
                seq=resolved_seq,
                case_id=resolved_case_id,
                reply_id=reply_id,
                duration_ms=duration_ms,
                detail={
                    "msg_type": "image",
                    "errcode": errcode,
                    "reason": errmsg,
                    "trigger_kind": trigger_kind,
                    "delivery_mode": delivery_mode,
                    "operator": operator_username or "-",
                    "byte_size": len(image_bytes),
                    "mime_type": mime_type,
                    "reader_hash": reader_hash,
                },
                store=self.store,
                also_stdlib=False,
            )
        _LOGGER.info(
            "Staff image reply finished: reply_id=%d attachment_id=%s ref_id=%s ok=%s errcode=%s duration_ms=%s",
            reply_id,
            attachment_id if attachment_id is not None else "-",
            trigger_ref_id if trigger_ref_id is not None else "-",
            str(ok).lower(),
            errcode if errcode is not None else "-",
            duration_ms if duration_ms is not None else "-",
            extra={"_runtime_log_recorded": True},
        )
        return delivery

    async def deliver_staff_multimodal_reply(
        self,
        *,
        account_id: str,
        reader_id: str,
        trigger_ref_id: int | None,
        text: str = "",
        image_bytes: bytes | None = None,
        image_filename: str = "reply.png",
        images: Sequence[tuple[str, bytes]] | None = None,
        operator_username: str = "",
        trigger_kind: str = "staff_dashboard_reply",
        seq: int | None = None,
        case_id: int | None = None,
        expected_department: str | None = None,
        batch_seqs: tuple[int, ...] | None = None,
        reader_event_snapshot: int | None = None,
    ) -> dict[str, Any]:
        """Deliver an optional staff text message followed by zero or more staff image messages."""
        clean_text = (text or "").strip()
        has_text = bool(clean_text)
        if images is not None:
            image_items = [
                (str(fname or "").strip() or "reply.png", bytes(data))
                for fname, data in images
                if data
            ]
        elif image_bytes is not None:
            image_items = [(image_filename or "reply.png", image_bytes)]
        else:
            image_items = []
        expected_count = (1 if has_text else 0) + len(image_items)
        text_result: dict[str, Any] | None = None
        image_results: list[dict[str, Any]] = []
        errs: list[str] = []
        original_case_status: str | None = None
        sent_count = 0
        unknown_count = 0
        partial_sent = False
        reply_case_id = (case_id or trigger_ref_id) if trigger_kind == "staff_case_reply" else None
        if not expected_count:
            errs.append("empty_reply")
        else:
            if reader_event_snapshot is None:
                reader_event_snapshot = (
                    (seq or trigger_ref_id) if trigger_kind == "staff_dashboard_reply"
                    else self.store.latest_reader_event_seq(account_id, reader_id)
                )
            async with self.staff_reply_context(account_id, reader_id) as epoch:
                if epoch is None:
                    errs.append("stale_reply_context")
                else:
                    if reply_case_id is not None:
                        target = self.store.get_staff_case_target(reply_case_id)
                        if target is not None:
                            original_case_status = str(target.get("status") or "")
                    if has_text:
                        text_result = await self.deliver_staff_reply(
                            account_id=account_id,
                            reader_id=reader_id,
                            trigger_ref_id=trigger_ref_id,
                            content=clean_text,
                            operator_username=operator_username,
                            trigger_kind=trigger_kind,
                            seq=seq,
                            case_id=case_id,
                            expected_department=expected_department,
                            expected_maintenance_epoch=epoch,
                            reader_event_snapshot=reader_event_snapshot,
                            batch_seqs=batch_seqs,
                        )
                    last_result = text_result
                    for img_fname, img_data in image_items:
                        if batch_seqs is not None and last_result and last_result.get("errmsg") == "stale_reply_context":
                            break
                        img_res = await self.deliver_staff_image_reply(
                            account_id=account_id,
                            reader_id=reader_id,
                            trigger_ref_id=trigger_ref_id,
                            image_bytes=img_data,
                            filename=img_fname,
                            operator_username=operator_username,
                            trigger_kind=trigger_kind,
                            seq=seq,
                            case_id=case_id,
                            expected_department=expected_department,
                            expected_maintenance_epoch=epoch,
                            reader_event_snapshot=reader_event_snapshot,
                            batch_seqs=batch_seqs,
                        )
                        image_results.append(img_res)
                        last_result = img_res

                    sent_count = (
                        (1 if (text_result is not None and text_result.get("ok")) else 0)
                        + sum(1 for item in image_results if item.get("ok"))
                    )
                    unknown_count = (
                        (1 if text_result is not None and text_result.get("status") == "unknown" else 0)
                        + sum(1 for item in image_results if item.get("status") == "unknown")
                    )
                    partial_sent = 0 < sent_count < expected_count
                    if (
                        partial_sent
                        and unknown_count == 0
                        and original_case_status == "open"
                        and reply_case_id is not None
                    ):
                        with self.store._lock, self.store._conn:
                            self.store._conn.execute(
                                "UPDATE staff_cases SET status = 'open' WHERE case_id = ? AND status = 'replied'",
                                (reply_case_id,),
                            )

        ok = expected_count > 0 and sent_count == expected_count

        if text_result is not None and not text_result.get("ok"):
            errs.append(str(text_result.get("errmsg") or "text_send_failed"))
        for item in image_results:
            if not item.get("ok"):
                errs.append(str(item.get("errmsg") or "image_send_failed"))
        return {
            "ok": ok,
            "status": "sent" if ok else "unknown" if unknown_count else "failed",
            "partial_sent": partial_sent,
            "sent_count": sent_count,
            "unknown_count": unknown_count,
            "expected_count": expected_count,
            "text_result": text_result,
            "image_result": image_results[0] if image_results else None,
            "image_results": image_results,
            "errmsg": "; ".join(e for e in errs if e),
        }

    @_guard_staff_send
    async def deliver_shadow_reply(
        self,
        *,
        reply_id: int,
        account_id: str,
        reader_id: str,
        trigger_kind: str,
        content: str,
        operator_username: str = "",
        seq: int | None = None,
        batch_id: int | None = None,
        case_id: int | None = None,
        expected_department: str | None = None,
        expected_maintenance_epoch: int | None = None,
        batch_seqs: tuple[int, ...] | None = None,
    ) -> dict[str, Any]:
        """Claim a stored shadow reply before sending it through custom/send."""
        epoch = self.store.maintenance_epoch if expected_maintenance_epoch is None else expected_maintenance_epoch
        reader_hash = mask_reader_id(reader_id)
        send = self.send_text_fn
        if send is None:
            log_error(
                "outbound",
                "outbound.failed",
                f"影子回复确认实发失败（reply #{reply_id}）：微信发送客户端未就绪",
                flow_stage="微信出站 → 发送异常",
                seq=seq,
                batch_id=batch_id,
                case_id=case_id,
                reply_id=reply_id,
                detail={
                    "reason": "send_client_unavailable",
                    "trigger_kind": trigger_kind,
                    "operator": operator_username or "-",
                    "reply_len": len(content),
                    "reader_hash": reader_hash,
                },
                store=self.store,
            )
            return {
                "ok": False,
                "reply_id": reply_id,
                "status": "shadow",
                "errcode": None,
                "errmsg": "send_client_unavailable",
            }
        claimed, status, campus_case_id = self.store.claim_shadow_reply(
            reply_id, expected_epoch=epoch, expected_department=expected_department,
            event_seq=seq, batch_seqs=batch_seqs,
        )
        if not claimed:
            errmsg = "shadow_not_claimed"
            if status == "campus_question_stale":
                errmsg = status
                status = "shadow"
            return {"ok": False, "reply_id": reply_id, "status": status, "errcode": None, "errmsg": errmsg}
        # Keep transfers blocked while a cancelled campus send is still in the transport thread.
        cancelled_finish = (
            partial(self.store.finish_unsent_shadow_reply, reply_id, expected_epoch=epoch, errmsg="delivery_unconfirmed")
            if campus_case_id is not None else None
        )
        try:
            result = await self.run_staff_action_in_thread(send, reader_id, content, on_cancelled_finish=cancelled_finish)
        except asyncio.CancelledError:
            if cancelled_finish is None:
                self.store.finish_unsent_shadow_reply(reply_id, expected_epoch=epoch, errmsg="delivery_unconfirmed")
            raise
        except Exception as exc:
            self.store.finish_unsent_shadow_reply(reply_id, expected_epoch=epoch, errmsg=type(exc).__name__)
            log_error(
                "outbound",
                "outbound.failed",
                f"影子回复确认实发异常（reply #{reply_id}：{type(exc).__name__}）",
                flow_stage="微信出站 → 发送异常",
                seq=seq,
                batch_id=batch_id,
                case_id=case_id,
                reply_id=reply_id,
                detail={
                    **format_exception_detail(exc, include_error_detail=False),
                    "trigger_kind": trigger_kind,
                    "operator": operator_username or "-",
                    "reply_len": len(content),
                    "reader_hash": reader_hash,
                },
                store=self.store,
                also_stdlib=False,
            )
            _LOGGER.warning(
                "Shadow reply delivery failed: reply_id=%d trigger=%s reason=%s",
                reply_id,
                trigger_kind,
                type(exc).__name__,
                extra={"_runtime_log_recorded": True},
            )
            return {
                "ok": False,
                "reply_id": reply_id,
                "status": "unknown",
                "errcode": None,
                "errmsg": type(exc).__name__,
            }

        ok = bool(result.get("ok"))
        errcode = result.get("errcode") if type(result.get("errcode")) is int else None
        errmsg = wechat_delivery_reason(ok=ok, errcode=errcode)
        duration_ms = result.get("duration_ms") if type(result.get("duration_ms")) is int else None
        delivery_mode = result.get("mode") if isinstance(result.get("mode"), str) else "direct_https"
        if ok:
            status = "sent"
            recorded = self.store.mark_shadow_reply_sent(
                reply_id,
                delivery_mode=delivery_mode,
                errcode=errcode,
                errmsg=errmsg,
                duration_ms=duration_ms,
                operator_username=operator_username,
                expected_epoch=epoch,
                campus_case_id=campus_case_id,
                batch_seqs=batch_seqs,
            )
        else:
            rejected = errcode not in (None, 0)
            status = "shadow" if rejected else "unknown"
            recorded = self.store.finish_unsent_shadow_reply(
                reply_id, expected_epoch=epoch, rejected=rejected,
                errcode=errcode, errmsg=errmsg, duration_ms=duration_ms,
            )
        if not recorded:
            return {"ok": False, "reply_id": reply_id, "status": "unknown", "errcode": errcode, "errmsg": "delivery_unconfirmed"}

        if ok:
            log_info(
                "outbound",
                "outbound.shadow_sent",
                f"影子回复已由馆员确认实发（reply #{reply_id}，trigger={trigger_kind}）",
                flow_stage="影子回复 → 馆员确认实发",
                seq=seq,
                batch_id=batch_id,
                case_id=case_id,
                reply_id=reply_id,
                duration_ms=duration_ms,
                detail={
                    "trigger_kind": trigger_kind,
                    "delivery_mode": delivery_mode,
                    "errcode": errcode,
                    "operator": operator_username or "-",
                    "promoted": True,
                    "reply_len": len(content),
                    "reader_hash": reader_hash,
                },
                store=self.store,
                also_stdlib=False,
            )
        else:
            log_warning(
                "outbound",
                "outbound.rejected" if rejected else "outbound.failed",
                f"影子回复确认实发被微信接口拒收（reply #{reply_id}，errcode={errcode}）"
                if rejected else f"影子回复确认实发结果未确认（reply #{reply_id}）",
                flow_stage="微信出站 → 接口拒收" if rejected else "微信出站 → 发送异常",
                seq=seq,
                batch_id=batch_id,
                case_id=case_id,
                reply_id=reply_id,
                duration_ms=duration_ms,
                detail={
                    "errcode": errcode,
                    "reason": errmsg,
                    "trigger_kind": trigger_kind,
                    "delivery_mode": delivery_mode,
                    "operator": operator_username or "-",
                    "reply_len": len(content),
                    "reader_hash": reader_hash,
                },
                store=self.store,
                also_stdlib=False,
            )
        _LOGGER.info(
            "Shadow reply release finished: reply_id=%d trigger=%s ok=%s errcode=%s duration_ms=%s",
            reply_id,
            trigger_kind,
            str(ok).lower(),
            errcode if errcode is not None else "-",
            duration_ms if duration_ms is not None else "-",
            extra={"_runtime_log_recorded": True},
        )
        return {
            "ok": ok,
            "reply_id": reply_id,
            "status": status,
            "errcode": errcode,
            "errmsg": errmsg,
            "duration_ms": duration_ms,
        }

    async def _deliver_reply(
        self,
        *,
        account_id: str,
        reader_id: str,
        trigger_kind: str,
        trigger_ref_id: int | None,
        content: str,
        batch_id: int | None = None,
        case_id: int | None = None,
        seq: int | None = None,
        inbound_epoch: int | None = None,
        outbox_run_id: int | None = None,
        recovery_epoch: int | None = None,
    ) -> int:
        consume_inbound_event_seq = seq if inbound_epoch is not None else None
        epoch = inbound_epoch if inbound_epoch is not None else self.staff_reply_epoch()
        if recovery_epoch is not None:
            epoch = recovery_epoch
        async with self.staff_reply_context(account_id, reader_id, epoch) as admitted_epoch:
            if admitted_epoch is None:
                return 0
            return await self._deliver_reply_with_context(
                account_id=account_id,
                reader_id=reader_id,
                trigger_kind=trigger_kind,
                trigger_ref_id=trigger_ref_id,
                content=content,
                batch_id=batch_id,
                case_id=case_id,
                seq=seq,
                inbound_epoch=admitted_epoch,
                consume_inbound_event_seq=consume_inbound_event_seq,
                outbox_run_id=outbox_run_id,
                recovery_epoch=recovery_epoch,
            )

    async def _deliver_reply_with_context(
        self,
        *,
        account_id: str,
        reader_id: str,
        trigger_kind: str,
        trigger_ref_id: int | None,
        content: str,
        batch_id: int | None = None,
        case_id: int | None = None,
        seq: int | None = None,
        inbound_epoch: int | None = None,
        consume_inbound_event_seq: int | None = None,
        outbox_run_id: int | None = None,
        recovery_epoch: int | None = None,
    ) -> int:
        epoch = self.store.maintenance_epoch if inbound_epoch is None else inbound_epoch
        if recovery_epoch is not None:
            epoch = recovery_epoch
        if outbox_run_id is None and trigger_kind == "campus_clarify" and case_id is not None:
            case = await asyncio.to_thread(self.store.get_recent_campus_case, account_id, reader_id)
            if case is None or case["case_id"] != case_id or case["campus"] is not None or case["campus_asked_at_epoch"] is not None:
                return 0
        shadow_reason = await self.auto_reply_shadow_reason(account_id, reader_id, trigger_kind)
        if shadow_reason is None:
            quota = await asyncio.to_thread(self.store.get_reader_reply_quota, account_id, reader_id)
            if not quota["can_reply"]:
                shadow_reason = quota["blocked_reason"]

        if outbox_run_id is None and batch_id is not None:
            current_batch = await asyncio.to_thread(self.store.get_batch, batch_id)
            if (
                current_batch is not None
                and current_batch.route_stage == "staff_case_appended"
                and not (
                    trigger_kind == "staff_case_reopened"
                    and case_id is not None
                    and current_batch.staff_case_id == case_id
                )
            ):
                return 0

        if (outbox_run_id is None and batch_id is not None and seq is not None
                and trigger_kind not in ('emergency', 'feedback')
                and await asyncio.to_thread(
                    self.store.session_has_human_case, account_id, reader_id, seq,
                    exclude_case_id=case_id if trigger_kind in ('fallback_tier2_error', 'campus_clarify') else None,
                )):
            return 0
        reader_hash = mask_reader_id(reader_id)
        log_debug(
            "outbound",
            "outbound.gate",
            f"自动回复出站门控判定（shadow_reason={shadow_reason or 'allow'}，trigger={trigger_kind}）",
            seq=seq,
            batch_id=batch_id,
            case_id=case_id,
            detail={
                "auto_reply_enabled": self.auto_reply_enabled,
                "shadow_reason": shadow_reason or "",
                "trigger_kind": trigger_kind,
                "trigger_ref_id": trigger_ref_id,
                "reply_len": len(content),
                "reader_hash": reader_hash,
            },
            store=self.store,
        )

        if epoch != self.store.maintenance_epoch:
            return 0

        def should_shadow() -> bool:
            nonlocal shadow_reason
            if self.store.is_allowlisted(account_id, reader_id, static_member=reader_id in self.auto_reply_allowlist):
                return False
            shadow_reason = "not_in_allowlist"
            return True

        recheck = should_shadow if shadow_reason is None and self._auto_reply_uses_allowlist(trigger_kind) else None

        def claim() -> int:
            if outbox_run_id is not None:
                return self.store.claim_triage_reply(
                    outbox_run_id, epoch, recovering=recovery_epoch is not None, shadow=shadow_reason is not None,
                    should_shadow=recheck,
                )
            return self.store.record_outbound_reply(
                account_id=account_id, reader_id=reader_id, trigger_kind=trigger_kind,
                trigger_ref_id=trigger_ref_id, content=content, expected_maintenance_epoch=epoch,
                consume_inbound_event_seq=consume_inbound_event_seq,
                delivery_mode="shadow" if shadow_reason else "direct_https",
                status="shadow" if shadow_reason else "sending", should_shadow=recheck,
            )

        reply_id = 0

        def send_claimed() -> dict[str, Any] | None:
            nonlocal reply_id
            reply_id = claim()
            if not reply_id or shadow_reason is not None:
                return None
            return self.send_text_fn(reader_id, content)

        try:
            result = await self.run_staff_action_in_thread(send_claimed)
            if not reply_id:
                return 0
            if shadow_reason is None and (not isinstance(result, dict) or type(result.get("ok")) is not bool):
                raise ValueError("missing delivery receipt")
        except Exception as exc:
            if not reply_id:
                raise
            if not self.store.finish_outbound_reply(
                reply_id, status="unknown", errmsg=type(exc).__name__, expected_epoch=epoch,
            ):
                return 0
            log_error(
                "outbound",
                "outbound.failed",
                f"自动回复微信发送结果未确认（reply #{reply_id}：{type(exc).__name__}）",
                flow_stage="微信出站 → 发送异常",
                seq=seq,
                batch_id=batch_id,
                case_id=case_id,
                reply_id=reply_id,
                detail={
                    **format_exception_detail(exc, include_error_detail=False),
                    "trigger_kind": trigger_kind,
                    "trigger_ref_id": trigger_ref_id,
                    "reply_len": len(content),
                    "reader_hash": reader_hash,
                },
                store=self.store,
                also_stdlib=False,
            )
            _LOGGER.warning(
                "Support reply failed: reply_id=%d trigger=%s reason=%s",
                reply_id,
                trigger_kind,
                type(exc).__name__,
                extra={"_runtime_log_recorded": True},
            )
            await self._escalate_failed_outbound(
                account_id=account_id,
                reader_id=reader_id,
                trigger_kind=trigger_kind,
                case_id=case_id,
                batch_id=batch_id,
                seq=seq,
                reply_id=reply_id,
                reason=type(exc).__name__,
                reply_content=content,
                expected_epoch=epoch,
            )
            return reply_id

        if epoch != self.store.maintenance_epoch:
            return 0
        if shadow_reason is not None:
            log_info(
                "outbound",
                "outbound.shadow",
                f"自动回复影子模式留存（reply #{reply_id}，trigger={trigger_kind}，reason={shadow_reason}）",
                flow_stage="自动回复 → 影子模式留存",
                seq=seq,
                batch_id=batch_id,
                case_id=case_id,
                reply_id=reply_id,
                detail={
                    "trigger_kind": trigger_kind,
                    "trigger_ref_id": trigger_ref_id,
                    "shadow_reason": shadow_reason,
                    "reply_len": len(content),
                    "reader_hash": reader_hash,
                },
                store=self.store,
                also_stdlib=False,
            )
            _LOGGER.info(
                "Support reply recorded in shadow mode: reply_id=%d trigger=%s ref_id=%s reason=%s",
                reply_id,
                trigger_kind,
                trigger_ref_id if trigger_ref_id is not None else "-",
                shadow_reason,
                extra={"_runtime_log_recorded": True},
            )
            return reply_id

        ok = bool(result.get("ok"))
        errcode = result.get("errcode") if type(result.get("errcode")) is int else None
        errmsg = wechat_delivery_reason(ok=ok, errcode=errcode)
        duration_ms = result.get("duration_ms") if type(result.get("duration_ms")) is int else None
        delivery_mode = result.get("mode") if isinstance(result.get("mode"), str) else "direct_https"
        if not self.store.finish_outbound_reply(
            reply_id, expected_epoch=epoch, delivery_mode=delivery_mode,
            status="sent" if ok else "failed" if errcode is not None else "unknown",
            errcode=errcode, errmsg=errmsg, duration_ms=duration_ms,
            campus_case_id=case_id if trigger_kind == "campus_clarify" else None,
        ):
            return 0
        if ok:
            log_info(
                "outbound",
                "outbound.sent",
                f"自动回复微信出站成功（reply #{reply_id}，trigger={trigger_kind}）",
                flow_stage="自动回复 → 微信出站成功",
                seq=seq,
                batch_id=batch_id,
                case_id=case_id,
                reply_id=reply_id,
                duration_ms=duration_ms,
                detail={
                    "trigger_kind": trigger_kind,
                    "trigger_ref_id": trigger_ref_id,
                    "delivery_mode": delivery_mode,
                    "errcode": errcode,
                    "reply_len": len(content),
                    "reader_hash": reader_hash,
                },
                store=self.store,
                also_stdlib=False,
            )
        else:
            log_warning(
                "outbound",
                "outbound.rejected",
                f"自动回复被微信接口拒收（reply #{reply_id}，errcode={errcode if errcode is not None else '-'}）",
                flow_stage="微信出站 → 接口拒收",
                seq=seq,
                batch_id=batch_id,
                case_id=case_id,
                reply_id=reply_id,
                duration_ms=duration_ms,
                detail={
                    "errcode": errcode,
                    "reason": errmsg,
                    "trigger_kind": trigger_kind,
                    "trigger_ref_id": trigger_ref_id,
                    "delivery_mode": delivery_mode,
                    "reply_len": len(content),
                    "reader_hash": reader_hash,
                },
                store=self.store,
                also_stdlib=False,
            )
        _LOGGER.info(
            "Support reply finished: reply_id=%d trigger=%s ok=%s errcode=%s duration_ms=%s",
            reply_id,
            trigger_kind,
            str(ok).lower(),
            errcode if errcode is not None else "-",
            duration_ms if duration_ms is not None else "-",
            extra={"_runtime_log_recorded": True},
        )
        if not ok:
            await self._escalate_failed_outbound(
                account_id=account_id,
                reader_id=reader_id,
                trigger_kind=trigger_kind,
                case_id=case_id,
                batch_id=batch_id,
                seq=seq,
                reply_id=reply_id,
                reason=f"errcode_{errcode}" if errcode is not None else "rejected",
                reply_content=content,
                expected_epoch=epoch,
            )
        return reply_id

    async def _escalate_failed_outbound(
        self,
        *,
        account_id: str,
        reader_id: str,
        trigger_kind: str,
        case_id: int | None,
        batch_id: int | None,
        seq: int | None,
        reply_id: int,
        reason: str,
        reply_content: str,
        expected_epoch: int,
    ) -> None:
        """Create a staff_todo when an automated reader reply fails to deliver and has no open case."""
        if case_id is not None or not reader_id:
            return
        if trigger_kind in {
            "gray_enroll",
            "greeting",
            "feedback",
            "vague_complaint",
            "fallback_unknown",
            "case_ack_close",
        }:
            return
        create_case = getattr(self.store, "create_staff_case", None)
        if not callable(create_case):
            return
        try:
            reader_text = ""
            if batch_id is not None:
                get_batch = getattr(self.store, "get_batch", None)
                if callable(get_batch):
                    latest = await asyncio.to_thread(get_batch, batch_id)
                    if latest is not None:
                        if latest.staff_case_id is not None:
                            return
                        reader_text = (latest.merged_text or "").strip()
            prefix = f"[自动回复送达失败:{reason}] "
            base_summary = reader_text or reply_content.strip() or f"reply #{reply_id}"
            summary = f"{prefix}{base_summary}"[:120]
            latest_msg = reader_text or f"{prefix}{reply_content.strip()[:200]}"
            await asyncio.to_thread(
                create_case,
                account_id=account_id,
                reader_id=reader_id,
                summary=summary,
                latest_message=latest_msg,
                source_batch_id=batch_id,
                source_event_seq=seq,
                case_kind="staff_todo",
                expected_maintenance_epoch=expected_epoch,
            )
        except Exception as exc:
            log_warning(
                "outbound",
                "outbound.escalation_failed",
                f"出站失败补建待办异常（reply #{reply_id}：{type(exc).__name__}）",
                flow_stage="微信出站 → 补建待办失败",
                seq=seq,
                batch_id=batch_id,
                reply_id=reply_id,
                detail=format_exception_detail(exc),
                store=self.store,
            )
