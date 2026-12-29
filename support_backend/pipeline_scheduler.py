from __future__ import annotations

import asyncio
from collections.abc import Mapping
from functools import partial
import inspect
import json
import sqlite3
from typing import (
    Any,
    Callable,
)
from .db import (
    BatchSnapshot,
    FlushOutcome,
)
from .runtime_logs import (
    format_exception_detail,
    log_error,
    log_warning,
)
from .pipeline_support import (
    _LOGGER,
    _RecoveryWork,
)

class PipelineSchedulerMixin:
    """Scheduler methods for SupportPipeline."""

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
