from __future__ import annotations

import asyncio
import inspect
import logging
import threading
from typing import Any, Callable

from .db import FlushOutcome
from .knowledge_config import _is_explicit_file_config_active
from .llm_client import UnifiedModelRouter
from .model_config import PROTOCOL_SYSTEMONE, SLOT_PRESET_WORKFLOW
from .preset_workflow import make_preset_llm_fn, maybe_scan_preset_draft
from .presets import normalize_alias_text
from .runtime_logs import log_debug, log_info, log_warning, mask_reader_id, write_log_async
from .shared import MAX_CUSTOMER_MESSAGE_BYTES, truncate_utf8
from .responder_support import (
    DeliverReplyFn,
    TriagePlan,
    _LOGGER,
    _MAX_CONCURRENT_PRESET_SCANS,
    _MAX_PENDING_PRESET_SCANS,
)

class ResponderCommitMixin:
    """ResponderCommit responsibilities for SupportResponder."""

    async def apply_committed_plan(
        self,
        outcome: FlushOutcome,
        plan: TriagePlan | None,
        *,
        deliver_reply_fn: DeliverReplyFn,
    ) -> None:
        """Commit current triage effects together, then deliver any durable reply intent."""
        source_event_seq = outcome.event_seqs[-1] if outcome.event_seqs else None
        if plan is None:
            if outcome.route_stage != "ready_for_triage":
                return
            merged_text = (outcome.batch.merged_text or "").strip()
            await write_log_async(
                log_warning,
                "responder",
                "triage.plan_missing",
                f"提交阶段缺失分诊计划（batch #{outcome.batch.batch_id}），自动降级人工兜底",
                flow_stage="提交阶段 → 缺失计划转兜底",
                seq=source_event_seq,
                batch_id=outcome.batch.batch_id,
                store=self.store,
                also_stdlib=False,
            )
            await write_log_async(
                _LOGGER.warning,
                "Support triage plan missing on commit, escalating to staff fallback: batch_id=%d",
                outcome.batch.batch_id,
                extra={"_runtime_log_recorded": True},
            )
            plan = self._fallback_plan(
                stage_path="tier2_error_fallback",
                trigger_kind="fallback_tier2_error",
                clarified_already=False,
                combined_question=merged_text,
                decision_route="error",
                decision_preset_id="",
                decision_confidence=None,
                decision_duration_ms=None,
                create_staff_todo=True,
            )

        account_id = outcome.batch.account_id
        reader_id = outcome.batch.reader_id
        batch_id = outcome.batch.batch_id
        expected_epoch = outcome.batch.maintenance_epoch
        if expected_epoch is None:
            expected_epoch = self.store.maintenance_epoch

        def format_reply(text: str) -> str:
            if plan.stage_path not in {"tier2_short", "tier2_long"} or not text:
                return text
            footer = "\n\n" + self.get_builtin_reply("ai_disclosure")
            return truncate_utf8(text, MAX_CUSTOMER_MESSAGE_BYTES - len(footer.encode("utf-8"))) + footer

        reply_preview = format_reply(plan.reply_text)
        delivery_pipeline = getattr(deliver_reply_fn, "__self__", None)
        shadow_reason_fn = getattr(delivery_pipeline, "auto_reply_shadow_reason", None)
        persist_outbound = bool(reply_preview and reader_id and callable(shadow_reason_fn))
        shadow_reasons: dict[str, str | None] = {}
        if persist_outbound:
            for trigger_kind in dict.fromkeys((plan.trigger_kind, "staff_case_reopened")):
                shadow_reasons[trigger_kind] = await shadow_reason_fn(
                    account_id=account_id, reader_id=reader_id, trigger_kind=trigger_kind,
                )

        committed = await asyncio.to_thread(
            self.store.commit_triage_plan,
            outcome=outcome,
            plan=plan,
            expected_maintenance_epoch=expected_epoch,
            stage_path=plan.stage_path,
            reply_preview=reply_preview,
            closed_reopen_window_seconds=self.closed_reopen_window_seconds,
            persist_outbound=persist_outbound,
            shadow_reasons=shadow_reasons,
        )
        if committed is None:
            # A stale or handled source is terminal; target loss propagates to the dispatcher.
            return

        created_case_id = committed["case_id"]
        created_feedback_id = committed["feedback_id"]
        reopened_existing = committed["reopened_existing"]
        ack_close_skipped = committed["ack_close_skipped"]
        stage_to_record = committed["stage_path"]
        delivery_trigger_kind = committed["delivery_trigger_kind"]
        trigger_ref_id = committed["trigger_ref_id"]
        run_id = committed["run_id"]
        outbound_reply = committed["reply_preview"]

        if plan.close_case_on_ack and not ack_close_skipped and created_case_id is not None:
            await write_log_async(
                log_info,
                "case",
                "case.transition",
                f"工单 #{created_case_id} 因读者确认致谢自动结案",
                flow_stage="工单流转 → 致谢自动结案",
                seq=source_event_seq,
                batch_id=batch_id,
                case_id=created_case_id,
                detail={"action": "auto_close_on_ack", "stage_path": plan.stage_path},
                store=self.store,
            )
        elif plan.append_to_staff_case and plan.target_staff_case_id is not None and reader_id:
            await write_log_async(
                log_info,
                "case",
                "case.transition",
                f"工单 #{created_case_id} 已{'重开并' if reopened_existing else ''}追加读者追问",
                flow_stage="工单流转 → 追问重开工单" if reopened_existing else "工单流转 → 追加追问记录",
                seq=source_event_seq,
                batch_id=batch_id,
                case_id=created_case_id,
                detail={
                    "action": "reopen_followup" if reopened_existing else "append_followup",
                    "stage_path": plan.stage_path,
                },
                store=self.store,
            )
        elif plan.create_staff_todo and reader_id and created_case_id is not None:
            await write_log_async(
                log_info,
                "case",
                "case.transition",
                (
                    f"匹配近期已结案工单 #{created_case_id} 并重开跟进"
                    if reopened_existing else
                    f"创建人工工单 #{created_case_id}（kind={plan.staff_case_kind}）"
                ),
                flow_stage=(
                    "工单流转 → 重开近期结案工单" if reopened_existing else
                    "工单流转 → 创建紧急工单" if plan.staff_case_kind == "emergency" else
                    "工单流转 → 创建馆员待办"
                ),
                seq=source_event_seq,
                batch_id=batch_id,
                case_id=created_case_id,
                detail={
                    "action": "reopen_closed" if reopened_existing else "created",
                    "case_kind": plan.staff_case_kind,
                    "stage_path": plan.stage_path,
                },
                store=self.store,
            )
        if created_feedback_id is not None:
            await write_log_async(
                log_info,
                "responder",
                "feedback.recorded",
                f"智能分诊识别为意见反馈并登记（feedback #{created_feedback_id}）",
                flow_stage="智能分诊 → 意见反馈登记",
                seq=source_event_seq,
                batch_id=batch_id,
                detail={"feedback_id": created_feedback_id, "stage_path": plan.stage_path},
                store=self.store,
            )

        if plan.learned_rule_id is not None:
            try:
                await asyncio.to_thread(self.store.record_learned_rule_hit, plan.learned_rule_id)
            except Exception:
                pass
        elif self.auto_learn_enabled and plan.decision_protocol == PROTOCOL_SYSTEMONE:
            try:
                await asyncio.to_thread(self._maybe_capture_learned_rule, outcome, plan, source_event_seq)
            except Exception as exc:
                if _LOGGER.isEnabledFor(logging.DEBUG):
                    await write_log_async(
                        _LOGGER.debug, "Learned rule capture skipped due to error: %s", type(exc).__name__,
                    )

        await write_log_async(
            log_debug,
            "responder",
            "triage.committed",
            f"分诊结果已提交落库（batch #{batch_id}，stage={stage_to_record}）",
            seq=source_event_seq,
            batch_id=batch_id,
            case_id=created_case_id,
            detail={
                "stage_path": stage_to_record,
                "decision_route": plan.decision_route,
                "preset_id": plan.preset_id,
                "clarified_already": plan.clarified_already,
                "reply_len": len(outbound_reply),
                "reopened_existing": reopened_existing,
            },
            store=self.store,
        )

        if committed["outbound_status"] == "shadow":
            await write_log_async(
                log_info,
                "outbound",
                "outbound.shadow",
                f"自动回复影子模式留存（reply #{committed['reply_id']}，trigger={delivery_trigger_kind}，reason={committed['shadow_reason'] or 'shadow'}）",
                flow_stage="自动回复 → 影子模式留存",
                seq=source_event_seq,
                batch_id=batch_id,
                case_id=created_case_id,
                reply_id=committed["reply_id"],
                detail={
                    "trigger_kind": delivery_trigger_kind,
                    "trigger_ref_id": trigger_ref_id,
                    "shadow_reason": committed["shadow_reason"] or "shadow",
                    "reply_len": len(outbound_reply),
                    "reader_hash": mask_reader_id(reader_id),
                },
                store=self.store,
                also_stdlib=False,
            )

        if outbound_reply and reader_id and committed["outbound_status"] != "shadow":
            deliver_kwargs: dict[str, Any] = {
                "account_id": account_id,
                "reader_id": reader_id,
                "trigger_kind": delivery_trigger_kind,
                "trigger_ref_id": trigger_ref_id,
                "content": outbound_reply,
            }
            try:
                deliver_params = inspect.signature(deliver_reply_fn).parameters
            except (TypeError, ValueError):
                deliver_params = {}
            if "batch_id" in deliver_params:
                deliver_kwargs["batch_id"] = batch_id
            if "case_id" in deliver_params:
                deliver_kwargs["case_id"] = created_case_id
            if "seq" in deliver_params:
                deliver_kwargs["seq"] = source_event_seq
            if committed["outbound_status"] == "pending" and "outbox_run_id" in deliver_params:
                deliver_kwargs["outbox_run_id"] = run_id
            if "outbox_run_id" not in deliver_kwargs:
                latest_batch = await asyncio.to_thread(self.store.get_batch, batch_id)
                if (latest_batch is None or latest_batch.generation != outcome.batch.generation
                        or latest_batch.route_stage == "staff_case_appended"):
                    return
                if source_event_seq is not None and delivery_trigger_kind not in ("emergency", "feedback") and (
                    await asyncio.to_thread(
                        self.store.session_has_human_case, account_id, reader_id, source_event_seq,
                        exclude_case_id=created_case_id,
                    )
                ):
                    return
            await deliver_reply_fn(**deliver_kwargs)

        if self.rag_preset_scan_enabled and plan.stage_path in {"tier2_short", "tier2_long"} and outbound_reply:
            await self._schedule_rag_preset_scan(
                question=plan.combined_question,
                reply_text=plan.reply_text,
                source_event_seq=source_event_seq,
            )

    def _get_preset_scan_semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._preset_scan_sem is None or self._preset_scan_sem_loop is not loop:
            self._preset_scan_sem = asyncio.Semaphore(_MAX_CONCURRENT_PRESET_SCANS)
            self._preset_scan_sem_loop = loop
        return self._preset_scan_sem

    async def _schedule_rag_preset_scan(
        self,
        *,
        question: str,
        reply_text: str,
        source_event_seq: int | None,
    ) -> None:
        preset_llm_fn = self._resolve_preset_scan_llm_fn()
        if preset_llm_fn is None:
            return
        loop = asyncio.get_running_loop()
        stale = {
            task
            for task in self._preset_scan_tasks
            if task.done() or task.get_loop() is not loop
        }
        if stale:
            self._preset_scan_tasks.difference_update(stale)
        if len(self._preset_scan_tasks) >= _MAX_PENDING_PRESET_SCANS:
            if _LOGGER.isEnabledFor(logging.DEBUG):
                await write_log_async(
                    _LOGGER.debug,
                    "RAG preset scan skipped: pending queue full (%d)",
                    len(self._preset_scan_tasks),
                )
            return
        with self._preset_lock:
            catalog = self.preset_catalog
        sem = self._get_preset_scan_semaphore()
        question_key = normalize_alias_text(question)

        async def _run_scan() -> None:
            cancel_event = threading.Event()
            try:
                async with sem:
                    await asyncio.to_thread(
                        maybe_scan_preset_draft,
                        store=self.store,
                        catalog=catalog,
                        question=question,
                        staff_reply=reply_text,
                        created_by="rag_auto",
                        source_event_seq=source_event_seq,
                        source_question_key=question_key,
                        note_suffix="｜来源：RAG 自动命中",
                        llm_fn=preset_llm_fn,
                        cancel_event=cancel_event,
                        prompt_catalog=self.get_prompt_catalog(),
                        policy_catalog=self.get_policy_catalog(),
                    )
            except asyncio.CancelledError:
                cancel_event.set()
                raise
            except Exception as exc:
                if _LOGGER.isEnabledFor(logging.DEBUG):
                    await write_log_async(
                        _LOGGER.debug, "RAG preset scan skipped due to error: %s", type(exc).__name__,
                    )

        task = loop.create_task(_run_scan(), name="support-rag-preset-scan")
        self._preset_scan_tasks.add(task)
        task.add_done_callback(self._preset_scan_tasks.discard)

    async def stop_background_tasks(self, *, timeout: float = 0.0) -> None:
        """Drain tracked background preset-scan tasks within `timeout`, then cancel pending."""
        running_loop = asyncio.get_running_loop()
        stale = {
            task
            for task in self._preset_scan_tasks
            if task.done() or task.get_loop() is not running_loop
        }
        if stale:
            self._preset_scan_tasks.difference_update(stale)
        tasks = set(self._preset_scan_tasks)
        if not tasks:
            return
        wait_seconds = max(0.0, float(timeout))
        if wait_seconds > 0.0:
            done, pending = await asyncio.wait(tasks, timeout=wait_seconds)
            if done:
                await asyncio.gather(*done, return_exceptions=True)
        else:
            pending = tasks
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._preset_scan_tasks.difference_update(tasks)

    def _resolve_preset_scan_llm_fn(self) -> Callable[[str, str], dict[str, Any]] | None:
        """Return a `preset_workflow`-slot JSON caller when the router exposes one, else None."""
        router = self.model_router
        if not isinstance(router, UnifiedModelRouter):
            return None
        if router.is_slot_ready(SLOT_PRESET_WORKFLOW) or _is_explicit_file_config_active(router):
            return make_preset_llm_fn(router)
        return None
