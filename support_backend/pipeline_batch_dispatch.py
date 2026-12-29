from __future__ import annotations

import asyncio
import inspect
from typing import Any
from .db import (
    FlushOutcome,
    TriageTargetUnavailable,
)
from .responder import WaitForSupplement
from .runtime_logs import (
    format_exception_detail,
    log_debug,
    log_error,
    log_info,
    log_warning,
)
from .pipeline_support import (
    _LOGGER,
    _RecoveryWork,
    _safe_token,
)

class PipelineBatchDispatchMixin:
    """Batch dispatch methods for SupportPipeline."""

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
