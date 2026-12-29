from __future__ import annotations

import asyncio
from typing import Any
from .db import IngestResult
from .filters import classify_message
from .runtime_logs import (
    log_debug,
    log_info,
    mask_reader_id,
)
from .pipeline_support import (
    _LOGGER,
    _safe_token,
)

class PipelineIngestMixin:
    """Ingest methods for SupportPipeline."""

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
