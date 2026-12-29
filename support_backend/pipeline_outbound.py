from __future__ import annotations

import asyncio
from functools import partial
from typing import Any
from .runtime_logs import (
    format_exception_detail,
    log_debug,
    log_error,
    log_info,
    log_warning,
    mask_reader_id,
)
from .shared import wechat_delivery_reason
from .pipeline_support import (
    _LOGGER,
    _guard_staff_send,
)

class PipelineOutboundMixin:
    """Outbound methods for SupportPipeline."""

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
