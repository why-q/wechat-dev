"""Asynchronous merge / immediate-preemption scheduler, Filter actions, and recovery pipeline."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
import inspect
import logging
import sqlite3
from typing import Any, Awaitable, Callable

from .db import FlushOutcome, IngestResult, SupportStore
from .filters import (
    DEFAULT_GRAY_ENROLL_KEYWORD,
    EMERGENCY_CONTACT_REPLY,
    FEEDBACK_RECEIVED_REPLY,
    GRAY_ENROLL_ADDED_REPLY,
    GRAY_ENROLL_ALREADY_REPLY,
    classify_message,
)
from .shared import safe_errmsg as _safe_errmsg, safe_token

SendTextFn = Callable[[str, str], dict[str, Any]]
BatchFlushedHook = Callable[[FlushOutcome], Awaitable[Any] | Any]
CommitHandlerHook = Callable[[FlushOutcome, Any], Awaitable[None] | None]
OnPurgeHook = Callable[[], Awaitable[Any] | Any]

_LOGGER = logging.getLogger("uvicorn.error")


def _safe_token(value: str) -> str:
    return safe_token(value, allow_colon=True)


class SupportPipeline:
    """Coordinates Filter, debounce/immediate message dispatch, recovery, and async replies."""

    def __init__(
        self,
        store: SupportStore,
        *,
        send_text_fn: SendTextFn | None = None,
        auto_reply_enabled: bool = False,
        auto_reply_allowlist: Iterable[str] | None = None,
        gray_enroll_keyword: str = DEFAULT_GRAY_ENROLL_KEYWORD,
        triage_fn: BatchFlushedHook | None = None,
        commit_handler: CommitHandlerHook | None = None,
        on_batch_flushed: BatchFlushedHook | None = None,
        on_purge: OnPurgeHook | None = None,
        purge_interval_seconds: float = 3600.0,
        poll_interval_seconds: float = 0.25,
        stale_recovery_interval_seconds: float = 30.0,
        stale_processing_grace_seconds: float = 5.0,
    ) -> None:
        self.store = store
        self.send_text_fn = send_text_fn
        self.auto_reply_enabled = auto_reply_enabled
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
        self.purge_interval_seconds = float(purge_interval_seconds)
        self.poll_interval_seconds = max(0.01, float(poll_interval_seconds))
        self.stale_recovery_interval_seconds = max(0.0, float(stale_recovery_interval_seconds))
        self.stale_processing_grace_seconds = max(0.0, float(stale_processing_grace_seconds))

        self._loop: asyncio.AbstractEventLoop | None = None
        self._wakeup: asyncio.Event | None = None
        self._stop_requested = False
        self._scheduler_task: asyncio.Task[None] | None = None
        self._flush_lock: asyncio.Lock | None = None
        self._active_tasks: dict[int, tuple[int, asyncio.Task[None]]] = {}
        self._draining_tasks: set[asyncio.Task[None]] = set()
        self._last_purge_epoch: float = 0.0
        self._last_stale_recovery_epoch: float = 0.0

    async def purge_expired_now(self) -> int:
        """Purge expired inbound events, expired sessions, and auto-close stale `replied` cases."""
        deleted = await asyncio.to_thread(self.store.purge_expired_events)
        auto_closed = await asyncio.to_thread(self.store.auto_close_stale_replied_cases)
        expired_sessions = 0
        purge_sessions = getattr(self.store, "purge_expired_sessions", None)
        if callable(purge_sessions):
            try:
                expired_sessions = int(await asyncio.to_thread(purge_sessions) or 0)
            except Exception as exc:
                _LOGGER.warning("Support expired session purge failed: reason=%s", type(exc).__name__)
        if self.on_purge is not None:
            try:
                hook_result = self.on_purge()
                if inspect.isawaitable(hook_result):
                    await hook_result
            except Exception as exc:
                _LOGGER.warning("Support on_purge hook failed: reason=%s", type(exc).__name__)
        if deleted > 0 or auto_closed > 0 or expired_sessions > 0:
            _LOGGER.info(
                "Support maintenance finished: deleted_events=%d auto_closed_replied=%d expired_sessions=%d",
                deleted,
                auto_closed,
                expired_sessions,
            )
        return deleted

    async def start(self) -> list[FlushOutcome]:
        """Start background scheduler and recover overdue debounce or interrupted immediate batches."""
        self._loop = asyncio.get_running_loop()
        self._wakeup = asyncio.Event()
        self._flush_lock = asyncio.Lock()
        self._stop_requested = False

        recovered_flushed: list[FlushOutcome] = []
        if self.commit_handler is not None:
            uncommitted = await asyncio.to_thread(
                self.store.recover_uncommitted_flushed_batches
            )
            for outcome in uncommitted:
                if self._stop_requested:
                    break
                recovered_flushed.append(outcome)
                await self._dispatch_flushed_outcome(outcome, run_triage=True)

        recovered_open = await self.flush_due_now()
        try:
            await self.purge_expired_now()
        except Exception as exc:
            _LOGGER.warning("Support startup expiry purge failed: reason=%s", type(exc).__name__)
        now_epoch = self.store.now()
        self._last_purge_epoch = now_epoch
        self._last_stale_recovery_epoch = now_epoch
        self._scheduler_task = self._loop.create_task(self._scheduler_loop(), name="support-merge-scheduler")

        pending_immediate = await asyncio.to_thread(self.store.recover_immediate_batches)
        for batch in pending_immediate:
            self._spawn_immediate_task(batch.batch_id, batch.generation)

        next_deadline = self.store.next_open_deadline()
        _LOGGER.info(
            "Support pipeline started: merge_enabled=%s max_preempts=%d recovered_flushed=%d recovered_open=%d recovered_immediate=%d pending_open_deadline=%s auto_reply=%s gray_enroll=%s",
            str(self.store.merge_enabled).lower(),
            self.store.max_preempts,
            len(recovered_flushed),
            len(recovered_open),
            len(pending_immediate),
            f"{next_deadline:.3f}" if next_deadline is not None else "-",
            str(self.auto_reply_enabled).lower(),
            str(bool(self.gray_enroll_keyword)).lower(),
        )
        return [*recovered_flushed, *recovered_open]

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

        if tasks_to_drain:
            remaining = max(0.0, deadline - loop.time())
            done, pending = await asyncio.wait(tasks_to_drain, timeout=remaining)
            if done:
                await asyncio.gather(*done, return_exceptions=True)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

        self._scheduler_task = None
        self._active_tasks.clear()
        self._draining_tasks.clear()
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

    def ingest_sync(self, payload: dict[str, Any], *, client_ip: str = "") -> IngestResult:
        """Synchronously classify and commit one inbound payload to SQLite."""
        msg_type = payload.get("msg_type") if isinstance(payload.get("msg_type"), str) else ""
        content = payload.get("content") if isinstance(payload.get("content"), str) else ""
        event = payload.get("event") if isinstance(payload.get("event"), str) else ""
        decision = classify_message(
            msg_type=msg_type,
            content=content,
            event=event,
            gray_enroll_keyword=self.gray_enroll_keyword,
        )
        result = self.store.ingest_event(payload, decision, client_ip=client_ip)
        _LOGGER.info(
            "Support ingest persisted: seq=%d duplicate=%s category=%s reason=%s batch_id=%s count=%s gen=%s",
            result.seq,
            str(result.duplicate).lower(),
            result.filter_decision.category,
            _safe_token(result.filter_decision.reason) or "-",
            result.batch.batch_id if result.batch is not None else "-",
            result.batch.message_count if result.batch is not None else "-",
            result.batch.generation if result.batch is not None else "-",
        )
        return result

    async def process_ingest_side_effects(self, result: IngestResult, payload: dict[str, Any]) -> None:
        """Execute post-commit actions: contact/feedback replies, pre-flushes, or merge/preempt."""
        for pre in result.pre_flushed:
            await self._dispatch_flushed_outcome(pre, run_triage=True)

        if result.duplicate:
            return

        category = result.filter_decision.category
        account_id = payload.get("to_user") if isinstance(payload.get("to_user"), str) else "default"
        reader_id = payload.get("from_user") if isinstance(payload.get("from_user"), str) else ""

        if category == "emergency" and reader_id:
            await self._deliver_reply(
                account_id=account_id,
                reader_id=reader_id,
                trigger_kind="emergency",
                trigger_ref_id=result.staff_case_id,
                content=EMERGENCY_CONTACT_REPLY,
            )
        elif category == "feedback" and reader_id:
            await self._deliver_reply(
                account_id=account_id,
                reader_id=reader_id,
                trigger_kind="feedback",
                trigger_ref_id=result.feedback_id,
                content=FEEDBACK_RECEIVED_REPLY,
            )
        elif category == "gray_enroll" and reader_id:
            already_static = reader_id in self.auto_reply_allowlist
            newly_added = bool(result.allowlist_enrolled) and not already_static
            _LOGGER.info(
                "Support gray allowlist processed: seq=%d newly_added=%s",
                result.seq,
                str(newly_added).lower(),
            )
            await self._deliver_reply(
                account_id=account_id,
                reader_id=reader_id,
                trigger_kind="gray_enroll",
                trigger_ref_id=result.seq,
                content=GRAY_ENROLL_ADDED_REPLY if newly_added else GRAY_ENROLL_ALREADY_REPLY,
            )
        elif category == "question" and result.batch is not None:
            if result.batch.status == "open":
                self.notify_scheduler()
            elif result.batch.status == "processing":
                if (
                    result.preempted_batch_id is not None
                    and result.preempted_batch_id != result.batch.batch_id
                ):
                    self._cancel_batch_task(result.preempted_batch_id)
                self._spawn_immediate_task(result.batch.batch_id, result.batch.generation)

    async def flush_due_now(self) -> list[FlushOutcome]:
        """Flush all open debounce batches whose deadline has arrived and run downstream hooks."""
        if self._flush_lock is None:
            self._flush_lock = asyncio.Lock()
        async with self._flush_lock:
            if self._stop_requested:
                return []
            cutoff = self.store.now()
            outcomes: list[FlushOutcome] = []
            while not self._stop_requested:
                batch_outcomes = await asyncio.to_thread(
                    self.store.flush_due_batches,
                    now_epoch=cutoff,
                    limit=1,
                )
                if not batch_outcomes:
                    break
                for outcome in batch_outcomes:
                    outcomes.append(outcome)
                    await self._dispatch_flushed_outcome(outcome, run_triage=True)
                    if self._stop_requested:
                        return outcomes
            return outcomes

    async def wait_for_idle(self, timeout: float = 5.0) -> None:
        """Await any currently running or draining immediate generation tasks (for testing/shutdown)."""
        deadline = asyncio.get_running_loop().time() + timeout
        while self._active_tasks or self._draining_tasks:
            tasks = {task for _, task in self._active_tasks.values()} | set(self._draining_tasks)
            remaining = max(0.0, deadline - asyncio.get_running_loop().time())
            if remaining == 0.0:
                raise asyncio.TimeoutError("Timed out waiting for immediate tasks")
            await asyncio.wait(tasks, timeout=remaining)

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
            if not task.done():
                self._track_draining_task(task)
                task.cancel()

    def _spawn_immediate_task(self, batch_id: int, expected_generation: int) -> None:
        if self._loop is None or self._loop.is_closed() or self._stop_requested:
            return
        existing = self._active_tasks.get(batch_id)
        if existing is not None:
            current_gen, existing_task = existing
            if expected_generation < current_gen:
                _LOGGER.info(
                    "Support skipping stale immediate spawn: batch_id=%d stale_gen=%d current_gen=%d",
                    batch_id,
                    expected_generation,
                    current_gen,
                )
                return
            if expected_generation == current_gen and not existing_task.done():
                return
            if not existing_task.done():
                self._track_draining_task(existing_task)
                existing_task.cancel()
        task = self._loop.create_task(
            self._run_immediate_task(batch_id, expected_generation),
            name=f"support-immediate-{batch_id}-g{expected_generation}",
        )
        self._active_tasks[batch_id] = (expected_generation, task)

    async def recover_stale_processing_now(self, *, min_age_seconds: float | None = None) -> int:
        """Respawn tasks for `processing` batches (or orphaned `queued` batches) with no active task."""
        if self._stop_requested or self._loop is None or self._loop.is_closed():
            return 0
        grace = (
            self.stale_processing_grace_seconds
            if min_age_seconds is None
            else max(0.0, float(min_age_seconds))
        )
        pending = await asyncio.to_thread(self.store.recover_immediate_batches)
        now_epoch = self.store.now()
        respawned = 0
        for batch in pending:
            existing = self._active_tasks.get(batch.batch_id)
            if existing is not None:
                current_gen, task = existing
                if current_gen >= batch.generation and not task.done():
                    continue
            age = now_epoch - batch.last_received_at_epoch
            if grace > 0.0 and age < grace:
                continue
            _LOGGER.warning(
                "Support recovering stale processing batch: batch_id=%d gen=%d age_s=%.1f",
                batch.batch_id,
                batch.generation,
                age,
            )
            self._spawn_immediate_task(batch.batch_id, batch.generation)
            respawned += 1
        return respawned

    async def _call_store_with_sqlite_retry(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        try:
            return await asyncio.to_thread(fn, *args, **kwargs)
        except sqlite3.OperationalError:
            if self._stop_requested:
                raise
            await asyncio.sleep(0.05)
            return await asyncio.to_thread(fn, *args, **kwargs)

    async def _run_triage(self, outcome: FlushOutcome) -> Any:
        if outcome.route_stage == "ready_for_triage" and self.triage_fn is not None:
            res = self.triage_fn(outcome)
            if inspect.isawaitable(res):
                return await res
            return res
        return None

    async def _escalate_failed_batch(self, outcome: FlushOutcome) -> None:
        """Last-resort staff escalation when triage or commit fails so no reader message is silently dropped."""
        if outcome.route_stage != "ready_for_triage" or not outcome.batch.reader_id:
            return
        create_case = getattr(self.store, "create_staff_case", None)
        if not callable(create_case):
            return
        try:
            get_batch = getattr(self.store, "get_batch", None)
            if callable(get_batch):
                latest = await asyncio.to_thread(get_batch, outcome.batch.batch_id)
                if latest is not None and latest.staff_case_id is not None:
                    return
            merged_text = (outcome.batch.merged_text or "").strip()
            summary = merged_text[:120] or "自动分流异常待人工核查"
            source_seq = outcome.event_seqs[-1] if outcome.event_seqs else None
            await asyncio.to_thread(
                create_case,
                account_id=outcome.batch.account_id,
                reader_id=outcome.batch.reader_id,
                summary=summary,
                latest_message=merged_text or summary,
                source_batch_id=outcome.batch.batch_id,
                source_event_seq=source_seq,
                case_kind="staff_todo",
            )
        except Exception as exc:
            _LOGGER.warning(
                "Support failed-batch escalation failed: batch_id=%d reason=%s",
                outcome.batch.batch_id,
                type(exc).__name__,
            )

    async def _run_immediate_task(self, batch_id: int, expected_generation: int) -> None:
        try:
            prepared = await self._call_store_with_sqlite_retry(
                self.store.prepare_immediate_generation, batch_id, expected_generation
            )
            if prepared is None:
                return

            triage_result: Any = None
            triage_failed = False
            try:
                triage_result = await self._run_triage(prepared)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                triage_failed = True
                _LOGGER.warning(
                    "Support immediate triage failed: batch_id=%d gen=%d reason=%s",
                    batch_id,
                    expected_generation,
                    type(exc).__name__,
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
                _LOGGER.info(
                    "Support stale generation discarded before commit: batch_id=%d gen=%d",
                    batch_id,
                    expected_generation,
                )
                return

            try:
                await self._dispatch_flushed_outcome(
                    committed,
                    run_triage=False,
                    triage_result=triage_result,
                    triage_failed=triage_failed,
                )
            finally:
                if promoted is not None:
                    self._spawn_immediate_task(promoted.batch_id, promoted.generation)
        except asyncio.CancelledError:
            _LOGGER.info(
                "Support in-flight generation preempted: batch_id=%d gen=%d",
                batch_id,
                expected_generation,
            )
            raise
        except Exception as exc:
            _LOGGER.warning(
                "Support immediate task failed: batch_id=%d gen=%d reason=%s",
                batch_id,
                expected_generation,
                type(exc).__name__,
            )
        finally:
            tracked = self._active_tasks.get(batch_id)
            if tracked is not None and tracked[0] == expected_generation:
                self._active_tasks.pop(batch_id, None)

    async def _scheduler_loop(self) -> None:
        assert self._wakeup is not None
        backoff = min(1.0, self.poll_interval_seconds)
        while not self._stop_requested:
            flush_failed = False
            made_progress = False
            try:
                outcomes = await self.flush_due_now()
                made_progress = bool(outcomes)
            except Exception as exc:
                flush_failed = True
                _LOGGER.warning("Support scheduler flush failed: reason=%s", type(exc).__name__)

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
                    _LOGGER.warning("Support scheduler expiry purge failed: reason=%s", type(exc).__name__)
                self._last_purge_epoch = self.store.now()
                now_epoch = self._last_purge_epoch

            if self._stop_requested:
                break

            now_epoch = self.store.now()
            if (
                self.stale_recovery_interval_seconds > 0
                and now_epoch - self._last_stale_recovery_epoch >= self.stale_recovery_interval_seconds
            ):
                try:
                    await self.recover_stale_processing_now()
                except Exception as exc:
                    _LOGGER.warning(
                        "Support scheduler stale processing recovery failed: reason=%s",
                        type(exc).__name__,
                    )
                self._last_stale_recovery_epoch = self.store.now()
                now_epoch = self._last_stale_recovery_epoch

            if self._stop_requested:
                break

            deadline_failed = False
            next_deadline: float | None = None
            try:
                next_deadline = await asyncio.to_thread(self.store.next_open_deadline)
            except Exception as exc:
                deadline_failed = True
                _LOGGER.warning("Support scheduler deadline check failed: reason=%s", type(exc).__name__)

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

    async def _dispatch_flushed_outcome(
        self,
        outcome: FlushOutcome,
        *,
        run_triage: bool,
        triage_result: Any = None,
        triage_failed: bool = False,
    ) -> None:
        _LOGGER.info(
            "Support batch flushed: batch_id=%d count=%d gen=%d preempts=%d route=%s case_id=%s reason=%s",
            outcome.batch.batch_id,
            outcome.batch.message_count,
            outcome.batch.generation,
            outcome.batch.preempt_count,
            outcome.route_stage,
            outcome.staff_case_id if outcome.staff_case_id is not None else "-",
            _safe_token(outcome.same_case_reason) or "-",
        )
        if run_triage:
            try:
                triage_result = await self._run_triage(outcome)
            except Exception as exc:
                triage_failed = True
                _LOGGER.warning(
                    "Support batch triage failed: batch_id=%d reason=%s",
                    outcome.batch.batch_id,
                    type(exc).__name__,
                )
        commit_failed = False
        if self.commit_handler is not None:
            try:
                commit_res = self.commit_handler(outcome, triage_result)
                if inspect.isawaitable(commit_res):
                    await commit_res
            except Exception as exc:
                commit_failed = True
                _LOGGER.warning(
                    "Support batch commit handler failed: batch_id=%d reason=%s",
                    outcome.batch.batch_id,
                    type(exc).__name__,
                )
        if triage_failed or commit_failed:
            await self._escalate_failed_batch(outcome)
        if self.on_batch_flushed is not None:
            try:
                hook_result = self.on_batch_flushed(outcome)
                if inspect.isawaitable(hook_result):
                    await hook_result
            except Exception as exc:
                _LOGGER.warning(
                    "Support batch post-flush hook failed: batch_id=%d reason=%s",
                    outcome.batch.batch_id,
                    type(exc).__name__,
                )

    async def deliver_reply(
        self,
        *,
        account_id: str,
        reader_id: str,
        trigger_kind: str,
        trigger_ref_id: int | None,
        content: str,
    ) -> int:
        return await self._deliver_reply(
            account_id=account_id,
            reader_id=reader_id,
            trigger_kind=trigger_kind,
            trigger_ref_id=trigger_ref_id,
            content=content,
        )

    async def deliver_staff_reply(
        self,
        *,
        account_id: str,
        reader_id: str,
        trigger_ref_id: int | None,
        content: str,
        operator_username: str = "",
        trigger_kind: str = "staff_dashboard_reply",
    ) -> dict[str, Any]:
        """Send an explicit librarian reply directly via custom/send, bypassing auto-reply allowlist gating."""
        if self.send_text_fn is None:
            reply_id = self.store.record_outbound_reply(
                account_id=account_id,
                reader_id=reader_id,
                trigger_kind=trigger_kind,
                trigger_ref_id=trigger_ref_id,
                content=content,
                delivery_mode="direct_https",
                status="failed",
                errmsg="send_client_unavailable",
                operator_username=operator_username,
            )
            return {
                "ok": False,
                "reply_id": reply_id,
                "errcode": None,
                "errmsg": "send_client_unavailable",
            }
        try:
            result = await asyncio.to_thread(self.send_text_fn, reader_id, content)
        except Exception as exc:
            reply_id = self.store.record_outbound_reply(
                account_id=account_id,
                reader_id=reader_id,
                trigger_kind=trigger_kind,
                trigger_ref_id=trigger_ref_id,
                content=content,
                delivery_mode="direct_https",
                status="failed",
                errmsg=type(exc).__name__,
                operator_username=operator_username,
            )
            _LOGGER.warning(
                "Staff dashboard reply failed: reply_id=%d ref_id=%s reason=%s",
                reply_id,
                trigger_ref_id if trigger_ref_id is not None else "-",
                type(exc).__name__,
            )
            return {
                "ok": False,
                "reply_id": reply_id,
                "errcode": None,
                "errmsg": type(exc).__name__,
            }

        ok = bool(result.get("ok"))
        errcode = result.get("errcode") if type(result.get("errcode")) is int else None
        errmsg = _safe_errmsg(result.get("errmsg"))
        duration_ms = result.get("duration_ms") if type(result.get("duration_ms")) is int else None
        delivery_mode = result.get("mode") if isinstance(result.get("mode"), str) else "direct_https"
        reply_id = self.store.record_outbound_reply(
            account_id=account_id,
            reader_id=reader_id,
            trigger_kind=trigger_kind,
            trigger_ref_id=trigger_ref_id,
            content=content,
            delivery_mode=delivery_mode,
            status="sent" if ok else "failed",
            errcode=errcode,
            errmsg=errmsg,
            duration_ms=duration_ms,
            operator_username=operator_username,
        )
        _LOGGER.info(
            "Staff dashboard reply finished: reply_id=%d ref_id=%s ok=%s errcode=%s duration_ms=%s",
            reply_id,
            trigger_ref_id if trigger_ref_id is not None else "-",
            str(ok).lower(),
            errcode if errcode is not None else "-",
            duration_ms if duration_ms is not None else "-",
        )
        return {
            "ok": ok,
            "reply_id": reply_id,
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
    ) -> int:
        shadow_reason: str | None = None
        if not self.auto_reply_enabled or self.send_text_fn is None:
            shadow_reason = "disabled"
        elif (
            self.auto_reply_allowlist or self.gray_enroll_keyword
        ) and reader_id not in self.auto_reply_allowlist:
            in_dynamic = await asyncio.to_thread(
                self.store.is_allowlisted, account_id, reader_id
            )
            if not in_dynamic:
                shadow_reason = "not_in_allowlist"

        if shadow_reason is not None:
            reply_id = self.store.record_outbound_reply(
                account_id=account_id,
                reader_id=reader_id,
                trigger_kind=trigger_kind,
                trigger_ref_id=trigger_ref_id,
                content=content,
                delivery_mode="shadow",
                status="shadow",
            )
            _LOGGER.info(
                "Support reply recorded in shadow mode: reply_id=%d trigger=%s ref_id=%s reason=%s",
                reply_id,
                trigger_kind,
                trigger_ref_id if trigger_ref_id is not None else "-",
                shadow_reason,
            )
            return reply_id

        try:
            result = await asyncio.to_thread(self.send_text_fn, reader_id, content)
        except Exception as exc:
            reply_id = self.store.record_outbound_reply(
                account_id=account_id,
                reader_id=reader_id,
                trigger_kind=trigger_kind,
                trigger_ref_id=trigger_ref_id,
                content=content,
                delivery_mode="direct_https",
                status="failed",
                errmsg=type(exc).__name__,
            )
            _LOGGER.warning(
                "Support reply failed: reply_id=%d trigger=%s reason=%s",
                reply_id,
                trigger_kind,
                type(exc).__name__,
            )
            return reply_id

        ok = bool(result.get("ok"))
        errcode = result.get("errcode") if type(result.get("errcode")) is int else None
        errmsg = _safe_errmsg(result.get("errmsg"))
        duration_ms = result.get("duration_ms") if type(result.get("duration_ms")) is int else None
        delivery_mode = result.get("mode") if isinstance(result.get("mode"), str) else "direct_https"
        reply_id = self.store.record_outbound_reply(
            account_id=account_id,
            reader_id=reader_id,
            trigger_kind=trigger_kind,
            trigger_ref_id=trigger_ref_id,
            content=content,
            delivery_mode=delivery_mode,
            status="sent" if ok else "failed",
            errcode=errcode,
            errmsg=errmsg,
            duration_ms=duration_ms,
        )
        _LOGGER.info(
            "Support reply finished: reply_id=%d trigger=%s ok=%s errcode=%s duration_ms=%s",
            reply_id,
            trigger_kind,
            str(ok).lower(),
            errcode if errcode is not None else "-",
            duration_ms if duration_ms is not None else "-",
        )
        return reply_id
