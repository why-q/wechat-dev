from __future__ import annotations

import asyncio
from collections import (
    defaultdict,
    deque,
)
from collections.abc import Mapping
import inspect
import sqlite3
from typing import (
    Any,
    Callable,
)
from .db import FlushOutcome
from .runtime_logs import (
    format_exception_detail,
    log_debug,
    log_info,
    log_warning,
)
from .pipeline_support import (
    _LOGGER,
    _T,
)

class PipelineMaintenanceMixin:
    """Maintenance methods for SupportPipeline."""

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
