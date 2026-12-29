"""Triage operations for the SQLite support store."""

from __future__ import annotations

from dataclasses import replace
import json
from typing import Any
from .schema import FlushOutcome, utc_iso as _utc_iso
from .db_common import _UNCOMMITTED_FLUSH_SQL, TriageTargetUnavailable


class TriageRuns:
    def record_triage_run(
        self,
        *,
        batch_id: int,
        account_id: str,
        reader_id: str,
        generation: int,
        clarified_already: bool,
        stage_path: str,
        decision_route: str = "",
        decision_preset_id: str = "",
        decision_confidence: float | None = None,
        decision_duration_ms: int | None = None,
        preset_id: str = "",
        source_url: str = "",
        section_title: str = "",
        reply_preview: str = "",
        staff_case_id: int | None = None,
        learned_rule_id: int | None = None,
        now_epoch: float | None = None,
        outbound: tuple[str, int | None, int | None] | None = None,
        expected_maintenance_epoch: int | None = None,
    ) -> int:
        with self._lock:
            if expected_maintenance_epoch is not None and self._maintenance_epoch != expected_maintenance_epoch:
                return 0
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            now_utc = _utc_iso(now_val)
            with self._conn:
                cursor = self._conn.execute(
                    """
                    INSERT INTO triage_runs(
                        batch_id, account_id, reader_id, generation, clarified_already,
                        stage_path, decision_route, decision_preset_id, decision_confidence,
                        decision_duration_ms, preset_id, source_url, section_title,
                        reply_preview, staff_case_id, learned_rule_id, created_at_epoch, created_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        batch_id,
                        account_id or "default",
                        reader_id,
                        generation,
                        1 if clarified_already else 0,
                        stage_path,
                        decision_route,
                        decision_preset_id,
                        decision_confidence,
                        decision_duration_ms,
                        preset_id,
                        source_url,
                        section_title,
                        reply_preview,
                        staff_case_id,
                        learned_rule_id,
                        now_val,
                        now_utc,
                    ),
                )
                run_id = int(cursor.lastrowid)
                if outbound is not None:
                    batch = self._conn.execute(
                        """
                        SELECT account_id, reader_id, status, generation FROM merge_batches
                        WHERE batch_id = ?
                        """, (batch_id,),
                    ).fetchone()
                    if (batch is None or batch["account_id"] != (account_id or "default")
                        or batch["reader_id"] != reader_id or batch["status"] != "flushed"
                        or int(batch["generation"]) != int(generation)):
                        raise ValueError("stale_triage_generation")
                    trigger_kind, trigger_ref_id, event_seq = outbound
                    case = self._outbound_case_context_locked(account_id, reader_id, staff_case_id)
                    self._conn.execute(
                        """
                        INSERT INTO outbound_replies(
                            account_id, reader_id, trigger_kind, trigger_ref_id, content,
                            delivery_mode, status, created_at_epoch, created_at_utc,
                            outbox_run_id, outbox_event_seq, outbox_epoch, outbox_case_context
                        ) VALUES (?, ?, ?, ?, ?, 'direct_https', 'pending', ?, ?, ?, ?, ?, ?)
                        """,
                        (account_id or "default", reader_id, trigger_kind, trigger_ref_id, reply_preview,
                         now_val, now_utc, run_id, event_seq, self._maintenance_epoch,
                         json.dumps(tuple(case)) if case is not None else ""),
                    )
                return run_id

    def is_current_triage_source(
        self, outcome: FlushOutcome, expected_maintenance_epoch: int | None, *, now_epoch: float | None = None,
    ) -> bool:
        """Check that the precise batch generation and its events still await triage."""
        batch = outcome.batch
        if not outcome.event_seqs:
            return False
        account_id = batch.account_id or "default"
        with self._lock:
            if expected_maintenance_epoch is not None and self._maintenance_epoch != expected_maintenance_epoch:
                return False
            if self._conn.execute(
                f"""SELECT 1 FROM merge_batches AS mb
                    WHERE batch_id = ? AND account_id = ? AND reader_id = ? AND generation = ?
                      AND {_UNCOMMITTED_FLUSH_SQL}""",
                (batch.batch_id, account_id, batch.reader_id, batch.generation),
            ).fetchone() is None:
                return False
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            current_events = self._conn.execute(
                """SELECT ie.seq, ie.batch_id, ie.account_id, ie.reader_id, ie.staff_case_id,
                          ie.feedback_id, ie.ignored_at_epoch, ie.expires_at_epoch
                   FROM batch_messages AS bm JOIN inbound_events AS ie ON ie.seq = bm.event_seq
                   WHERE bm.batch_id = ? ORDER BY ie.seq""",
                (batch.batch_id,),
            ).fetchall()
            return tuple(int(event["seq"]) for event in current_events) == outcome.event_seqs and not any(
                event["batch_id"] != batch.batch_id or event["account_id"] != account_id
                or event["reader_id"] != batch.reader_id or event["staff_case_id"] is not None
                or event["feedback_id"] is not None or event["ignored_at_epoch"] is not None
                or (event["expires_at_epoch"] is not None and event["expires_at_epoch"] <= now_val)
                for event in current_events
            )

    def commit_triage_plan(
        self,
        *,
        outcome: FlushOutcome,
        plan: Any,
        expected_maintenance_epoch: int | None,
        stage_path: str,
        reply_preview: str,
        closed_reopen_window_seconds: float,
        persist_outbound: bool,
        shadow_reasons: dict[str, str | None],
        now_epoch: float | None = None,
    ) -> dict[str, Any] | None:
        """Commit one triage plan and its audit/outbox only for its live source generation."""
        batch_id = outcome.batch.batch_id
        account_id = outcome.batch.account_id or "default"
        reader_id = outcome.batch.reader_id
        generation = outcome.batch.generation
        event_seqs = outcome.event_seqs
        source_event_seq = event_seqs[-1] if event_seqs else None
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            if not self.is_current_triage_source(outcome, expected_maintenance_epoch, now_epoch=now_val):
                return None

            if plan.target_staff_case_id is not None and self._conn.execute(
                """SELECT 1 FROM staff_cases WHERE case_id = ? AND account_id = ? AND reader_id = ?
                   AND status IN ('open', 'replied', 'closed')""",
                (plan.target_staff_case_id, account_id, reader_id),
            ).fetchone() is None:
                if plan.append_to_staff_case or plan.campus_issue:
                    raise TriageTargetUnavailable(plan.target_staff_case_id)
                return None
            if reply_preview and plan.trigger_kind not in ("emergency", "feedback") and (
                self._session_human_case_locked(account_id, reader_id, source_event_seq, now_epoch=now_val) is not None
            ):
                reply_preview = ""
                plan = replace(plan, reply_text="", allow_closed_case_reopen=False)
                if (plan.trigger_kind != "greeting" and not plan.campus_issue
                        and plan.target_staff_case_id is None and not plan.create_staff_todo):
                    stage_path = "decision_staff"
                    plan = replace(plan, stage_path=stage_path, trigger_kind="fallback_staff", create_staff_todo=True)

            now_utc = _utc_iso(now_val)
            created_case_id = outcome.staff_case_id
            created_feedback_id: int | None = None
            reopened_existing = False
            ack_close_skipped = False
            if plan.append_to_staff_case and plan.target_staff_case_id is not None and reader_id:
                if plan.staff_summary:
                    # A competing batch or a case transition invalidates a first-detail plan.
                    current = self._session_human_case_locked(account_id, reader_id, source_event_seq, now_epoch=now_val)
                    if (current is None or current["case_id"] != plan.target_staff_case_id
                            or not self._awaiting_handoff_detail_locked(plan.target_staff_case_id)):
                        raise TriageTargetUnavailable(plan.target_staff_case_id)
                    self._conn.execute(
                        "UPDATE staff_cases SET summary = ?, needs_campus = ?, campus = ? WHERE case_id = ?",
                        (plan.staff_summary, plan.campus_issue, plan.campus, plan.target_staff_case_id),
                    )
                appended = self._append_followup_to_staff_case_locked(
                    plan.target_staff_case_id, merged_text=plan.combined_question,
                    source_batch_id=batch_id, source_event_seq=source_event_seq,
                    now_epoch=now_val, now_utc=now_utc,
                )
                created_case_id = appended.case_id if appended is not None else plan.target_staff_case_id
                reopened_existing = bool(plan.reply_text)
            elif plan.campus_issue and plan.target_staff_case_id is not None and reader_id:
                case, already_appended = self._committed_campus_followup_locked(
                    plan.target_staff_case_id, account_id=account_id, reader_id=reader_id,
                    batch_id=batch_id, source_event_seq=source_event_seq,
                    expected_generation=generation, now_epoch=now_val,
                )
                if case is None:
                    return None
                if not already_appended:
                    self._append_followup_to_staff_case_locked(
                        plan.target_staff_case_id, merged_text=plan.combined_question,
                        source_batch_id=batch_id, source_event_seq=source_event_seq,
                        now_epoch=now_val, now_utc=now_utc,
                    )
                    if plan.campus is not None:
                        self._conn.execute(
                            "UPDATE staff_cases SET campus = ? WHERE case_id = ?",
                            (plan.campus, plan.target_staff_case_id),
                        )
                created_case_id = plan.target_staff_case_id
            elif plan.campus_issue and reader_id:
                if plan.campus not in (None, "sangpushan", "east_coast"):
                    raise ValueError("invalid campus case")
                created_case_id = self._create_staff_case_locked(
                    account_id=account_id, reader_id=reader_id,
                    summary=plan.combined_question[:120], latest_message=plan.combined_question,
                    source_batch_id=batch_id, source_event_seq=source_event_seq,
                    now_val=now_val, now_utc=now_utc,
                )
                self._conn.execute(
                    "UPDATE staff_cases SET campus = ?, needs_campus = 1 WHERE case_id = ?",
                    (plan.campus, created_case_id),
                )
            elif plan.close_case_on_ack and plan.target_staff_case_id is not None and reader_id:
                case = self._conn.execute(
                    """SELECT resolution_note FROM staff_cases WHERE case_id = ?
                       AND status IN ('open', 'replied') AND case_kind <> 'emergency'
                       AND NOT (needs_campus = 1 AND campus IS NULL)""",
                    (plan.target_staff_case_id,),
                ).fetchone()
                if case is None:
                    ack_close_skipped = True
                    created_case_id = plan.target_staff_case_id
                else:
                    self._conn.execute(
                        """UPDATE staff_cases SET status = 'closed', closed_at_utc = ?,
                               closed_by = 'auto:reader_ack', updated_at_epoch = ?, updated_at_utc = ?,
                               resolution_note = ? WHERE case_id = ? AND status IN ('open', 'replied')
                               AND case_kind <> 'emergency' AND NOT (needs_campus = 1 AND campus IS NULL)""",
                        (now_utc, now_val, now_utc,
                         str(case["resolution_note"] or '').strip() or "读者已确认问题解决，系统自动结案",
                         plan.target_staff_case_id),
                    )
                    if plan.combined_question.strip():
                        self._conn.execute(
                            """INSERT INTO staff_case_messages(
                                   case_id, batch_id, event_seq, sender_role, content,
                                   created_at_epoch, created_at_utc
                               ) VALUES (?, ?, ?, 'reader', ?, ?, ?)""",
                            (plan.target_staff_case_id, batch_id, source_event_seq,
                             plan.combined_question.strip(), now_val, now_utc),
                        )
                    self._conn.execute(
                        "UPDATE merge_batches SET staff_case_id = ? WHERE batch_id = ?",
                        (plan.target_staff_case_id, batch_id),
                    )
                    self._conn.execute(
                        "UPDATE inbound_events SET staff_case_id = ? WHERE batch_id = ?",
                        (plan.target_staff_case_id, batch_id),
                    )
                    created_case_id = plan.target_staff_case_id
            elif plan.create_staff_todo and reader_id:
                reopened = None
                if plan.staff_case_kind == "staff_todo" and plan.allow_closed_case_reopen:
                    match_text = (outcome.batch.merged_text or "").strip() or plan.combined_question
                    matched = self._find_recent_closed_case_locked(
                        account_id=account_id, reader_id=reader_id,
                        merged_text=match_text, reopen_window_seconds=closed_reopen_window_seconds,
                        now_epoch=now_val,
                    )
                    if matched is not None:
                        reopened = self._append_followup_to_staff_case_locked(
                            matched[0], merged_text=plan.combined_question,
                            source_batch_id=batch_id, source_event_seq=source_event_seq,
                            now_epoch=now_val, now_utc=now_utc,
                        )
                if reopened is not None:
                    created_case_id = reopened.case_id
                    reopened_existing = True
                else:
                    created_case_id = self._create_staff_case_locked(
                        account_id=account_id, reader_id=reader_id,
                        summary=plan.staff_summary or plan.combined_question[:120],
                        latest_message=plan.combined_question, source_batch_id=batch_id,
                        source_event_seq=source_event_seq, case_kind=plan.staff_case_kind,
                        now_val=now_val, now_utc=now_utc,
                    )
            elif plan.target_staff_case_id is not None:
                created_case_id = plan.target_staff_case_id

            if plan.record_feedback and reader_id:
                created_feedback_id = self._create_feedback_record_locked(
                    account_id=account_id, reader_id=reader_id, content=plan.combined_question,
                    event_seq=source_event_seq, event_seqs=event_seqs,
                    now_epoch=now_val, now_utc=now_utc,
                )

            recorded_stage = (
                "decision_case_ack_not_closed" if ack_close_skipped else
                "reopened_closed_case_followup" if reopened_existing and plan.create_staff_todo
                and plan.stage_path != "reopened_closed_case_followup" else stage_path
            )
            effective_reply_preview = "" if ack_close_skipped or reopened_existing else reply_preview
            cursor = self._conn.execute(
                """INSERT INTO triage_runs(
                       batch_id, account_id, reader_id, generation, clarified_already,
                       stage_path, decision_route, decision_preset_id, decision_confidence,
                       decision_duration_ms, preset_id, source_url, section_title,
                       reply_preview, staff_case_id, learned_rule_id, created_at_epoch, created_at_utc
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (batch_id, account_id, reader_id, generation, int(bool(plan.clarified_already)), recorded_stage,
                 plan.decision_route, plan.decision_preset_id, plan.decision_confidence,
                 plan.decision_duration_ms, plan.preset_id, plan.source_url, plan.section_title,
                 effective_reply_preview, created_case_id, plan.learned_rule_id, now_val, now_utc),
            )
            run_id = int(cursor.lastrowid)
            delivery_trigger_kind = "staff_case_reopened" if reopened_existing else plan.trigger_kind
            trigger_ref_id = created_feedback_id or created_case_id or batch_id
            outbound_status: str | None = None
            reply_id: int | None = None
            effective_shadow_reason = shadow_reasons.get(delivery_trigger_kind)
            if persist_outbound and effective_reply_preview:
                if effective_shadow_reason is None:
                    quota = self._reader_reply_quota_locked(account_id, reader_id, now_epoch=now_val)
                    if not quota["can_reply"]:
                        effective_shadow_reason = str(quota["blocked_reason"] or "quota_exhausted")
                outbound_status = "shadow" if effective_shadow_reason is not None else "pending"
                current_case = self._outbound_case_context_locked(account_id, reader_id, created_case_id)
                result = self._conn.execute(
                    """INSERT INTO outbound_replies(
                           account_id, reader_id, trigger_kind, trigger_ref_id, content,
                           delivery_mode, status, created_at_epoch, created_at_utc,
                           outbox_run_id, outbox_event_seq, outbox_epoch, outbox_case_context
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (account_id, reader_id, delivery_trigger_kind, trigger_ref_id, effective_reply_preview,
                     "shadow" if outbound_status == "shadow" else "direct_https", outbound_status,
                     now_val, now_utc, run_id, source_event_seq, self._maintenance_epoch,
                     json.dumps(tuple(current_case)) if current_case is not None else ""),
                )
                reply_id = int(result.lastrowid)
            return {
                "run_id": run_id, "case_id": created_case_id, "feedback_id": created_feedback_id,
                "reopened_existing": reopened_existing, "ack_close_skipped": ack_close_skipped,
                "reply_preview": effective_reply_preview,
                "stage_path": recorded_stage, "delivery_trigger_kind": delivery_trigger_kind,
                "trigger_ref_id": trigger_ref_id, "outbound_status": outbound_status,
                "reply_id": reply_id, "shadow_reason": effective_shadow_reason,
            }

    def list_triage_runs(self, *, limit: int = 20) -> list[dict[str, Any]]:
        bounded = max(1, min(limit, 200))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT run_id, batch_id, account_id, reader_id, generation, clarified_already,
                       stage_path, decision_route, decision_preset_id, decision_confidence,
                       decision_duration_ms, preset_id, source_url, section_title,
                       reply_preview, staff_case_id, learned_rule_id, created_at_utc
                FROM triage_runs
                ORDER BY run_id DESC
                LIMIT ?
                """,
                (bounded,),
            ).fetchall()
            return [dict(row) for row in rows]

    def get_triage_run(self, run_id: int) -> dict[str, Any] | None:
        """Fetch a single triage run with merged reader_text and audit feedback (no reader_id)."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT tr.run_id, tr.batch_id, tr.clarified_already, tr.stage_path, tr.decision_route,
                       tr.decision_preset_id, tr.decision_confidence, tr.decision_duration_ms,
                       tr.preset_id, tr.source_url, tr.section_title, tr.reply_preview,
                       tr.staff_case_id, tr.created_at_epoch, tr.created_at_utc, o.outbox_event_seq
                FROM triage_runs AS tr
                LEFT JOIN outbound_replies AS o ON o.outbox_run_id = tr.run_id
                    AND o.status = 'cancelled' AND o.errmsg = 'superseded_by_inbound'
                WHERE tr.run_id = ?
                """,
                (int(run_id),),
            ).fetchone()
            if row is None:
                return None
            bid = int(row["batch_id"])
            through_seq = row["outbox_event_seq"]
            scope = (bid, through_seq, through_seq)
            msg_rows = self._conn.execute(
                """SELECT text_content FROM batch_messages WHERE batch_id = ? AND (? IS NULL OR event_seq <= ?)
                   ORDER BY received_at_epoch ASC, event_seq ASC""",
                scope,
            ).fetchall()
            reader_text = "\n".join(
                str(m["text_content"] or "").strip() for m in msg_rows if str(m["text_content"] or "").strip()
            )
            if not reader_text and through_seq is None:
                mb_row = self._conn.execute(
                    "SELECT merged_text FROM merge_batches WHERE batch_id = ?",
                    (bid,),
                ).fetchone()
                if mb_row is not None and mb_row["merged_text"]:
                    reader_text = str(mb_row["merged_text"]).strip()
            fb_link_row = self._conn.execute(
                """
                SELECT MIN(bm.event_seq) AS min_seq,
                       MAX(ie.feedback_id) AS max_fb_id
                FROM batch_messages AS bm
                LEFT JOIN inbound_events AS ie ON ie.seq = bm.event_seq
                WHERE bm.batch_id = ? AND (? IS NULL OR bm.event_seq <= ?)
                """,
                scope,
            ).fetchone()
            source_seq = (
                int(fb_link_row["min_seq"])
                if fb_link_row is not None and fb_link_row["min_seq"] is not None
                else None
            )
            linked_fb_id = (
                int(fb_link_row["max_fb_id"])
                if fb_link_row is not None and fb_link_row["max_fb_id"] is not None
                else None
            )
            if source_seq is None or linked_fb_id is None:
                ie_link_row = self._conn.execute(
                    """
                    SELECT MIN(seq) AS min_seq,
                           MAX(feedback_id) AS max_fb_id
                    FROM inbound_events
                    WHERE batch_id = ? AND (? IS NULL OR seq <= ?)
                    """,
                    scope,
                ).fetchone()
                if ie_link_row is not None:
                    if source_seq is None and ie_link_row["min_seq"] is not None:
                        source_seq = int(ie_link_row["min_seq"])
                    if linked_fb_id is None and ie_link_row["max_fb_id"] is not None:
                        linked_fb_id = int(ie_link_row["max_fb_id"])
            fb_row = self._conn.execute(
                """
                SELECT expected_route, note, operator_username, updated_at_utc
                FROM triage_feedback
                WHERE run_id = ?
                """,
                (int(run_id),),
            ).fetchone()
            fb = (
                {
                    "expected_route": str(fb_row["expected_route"] or ""),
                    "note": str(fb_row["note"] or ""),
                    "operator_username": str(fb_row["operator_username"] or ""),
                    "updated_at_utc": str(fb_row["updated_at_utc"] or ""),
                }
                if fb_row is not None
                else None
            )
            return {
                "run_id": int(row["run_id"]),
                "batch_id": bid,
                "stage_path": str(row["stage_path"] or ""),
                "decision_route": str(row["decision_route"] or ""),
                "decision_preset_id": str(row["decision_preset_id"] or ""),
                "decision_confidence": row["decision_confidence"],
                "decision_duration_ms": row["decision_duration_ms"],
                "preset_id": str(row["preset_id"] or ""),
                "source_url": str(row["source_url"] or ""),
                "section_title": str(row["section_title"] or ""),
                "reply_preview": str(row["reply_preview"] or ""),
                "reader_text": reader_text,
                "clarified_already": bool(row["clarified_already"]),
                "staff_case_id": int(row["staff_case_id"]) if row["staff_case_id"] is not None else None,
                "source_seq": source_seq,
                "feedback_id": linked_fb_id,
                "created_at_utc": str(row["created_at_utc"] or ""),
                "audit_feedback": fb,
            }
