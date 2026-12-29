"""Ingest operations for the SQLite support store."""

from __future__ import annotations

import sqlite3
from typing import Any
from .filters import FilterDecision, is_reader_closing_ack
from .media import (
    extract_image_metadata,
    extract_link_metadata,
    format_link_context_text,
    format_link_display_summary,
    parse_link_metadata_json,
    serialize_link_metadata,
)
from .schema import (
    BatchSnapshot,
    FlushOutcome,
    IngestResult,
    coerce_headers_json as _coerce_headers_json,
    coerce_msg_id as _coerce_msg_id,
    coerce_str as _coerce_str,
    utc_iso as _utc_iso,
)
from .db_common import _epoch_to_utc8
from .db_inbox_sql import (
    _EFFECTIVE_HISTORY_SCOPE_SQL,
    _EFFECTIVE_HISTORY_REPLY_SQL,
    _INBOX_SESSION_SECONDS,
    _BATCH_HAS_COMPLETION_RECORD_SQL,
    _MEDIA_BATCH_FINISHED_WITHOUT_CASE_SQL,
)


class InboundEvents:
    def ingest_event(
        self,
        payload: dict[str, Any],
        decision: FilterDecision,
        *,
        client_ip: str = "",
        received_at_epoch: float | None = None,
        static_member: bool = False,
        relay_id: str = "",
    ) -> IngestResult:
        """Persist an inbound event atomically, deduplicate, and route by Filter."""
        account_id = _coerce_str(payload.get("to_user")).strip() or "default"
        reader_id = _coerce_str(payload.get("from_user")).strip()
        msg_type = _coerce_str(payload.get("msg_type")).strip().lower()
        event_name = _coerce_str(payload.get("event")).strip()
        msg_id = _coerce_msg_id(payload.get("msg_id"))
        dedup_key = f"msg:{account_id}:{msg_id}" if msg_id else (f"relay:{relay_id}" if relay_id else None)

        with self._lock:
            now_epoch = float(self._clock() if received_at_epoch is None else received_at_epoch)
            if dedup_key:
                existing = self._conn.execute(
                    """
                    SELECT seq, filter_category, filter_reason, content, batch_id, staff_case_id, feedback_id
                    FROM inbound_events
                    WHERE dedup_key = ?
                    """,
                    (dedup_key,),
                ).fetchone()
                if existing is not None:
                    existing_batch = (
                        self.get_batch(int(existing["batch_id"]))
                        if existing["batch_id"] is not None
                        else None
                    )
                    return IngestResult(
                        duplicate=True,
                        maintenance_epoch=self._maintenance_epoch,
                        seq=int(existing["seq"]),
                        received_at_epoch=now_epoch,
                        filter_decision=FilterDecision(
                            category=str(existing["filter_category"]),
                            reason=str(existing["filter_reason"]),
                            normalized_text=str(existing["content"]),
                        ),
                        batch=existing_batch,
                        feedback_id=int(existing["feedback_id"]) if existing["feedback_id"] is not None else None,
                        staff_case_id=(
                            int(existing["staff_case_id"]) if existing["staff_case_id"] is not None else None
                        ),
                    )

            pre_flushed: list[FlushOutcome] = []
            if decision.category == "question" and reader_id and self.merge_enabled:
                open_row = self._conn.execute(
                    """
                    SELECT * FROM merge_batches
                    WHERE account_id = ? AND reader_id = ? AND status = 'open'
                    """,
                    (account_id, reader_id),
                ).fetchone()
                if open_row is not None and now_epoch >= float(open_row["flush_at_epoch"]):
                    outcome = self._flush_batch_locked(int(open_row["batch_id"]), now_epoch=now_epoch)
                    if outcome is not None:
                        pre_flushed.append(outcome)

            now_utc = _utc_iso(now_epoch)
            expires_at = now_epoch + self.retention_seconds if self.retention_seconds > 0 else None
            content_raw = _coerce_str(payload.get("content"))
            raw_body = _coerce_str(payload.get("raw_body"))
            link_meta = extract_link_metadata(
                msg_type=msg_type,
                content=content_raw,
                raw_body=raw_body,
                payload=payload,
            )
            image_meta = extract_image_metadata(
                msg_type=msg_type,
                raw_body=raw_body,
                payload=payload,
            )
            link_meta_json = serialize_link_metadata(link_meta)
            stored_content = (
                format_link_display_summary(link_meta)
                if msg_type == "link" and not content_raw.strip() and link_meta is not None
                else content_raw
            )

            with self._conn:
                cursor = self._conn.execute(
                    """
                    INSERT INTO inbound_events(
                        dedup_key, transport, received_at_epoch, received_at_utc, create_time,
                        account_id, reader_id, msg_type, event, msg_id, content,
                        filter_category, filter_reason, client_ip, wx_headers_json, raw_body,
                        expires_at_epoch, link_meta_json, context_consumed_at_epoch
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                    """,
                    (
                        dedup_key,
                        _coerce_str(payload.get("transport")),
                        now_epoch,
                        now_utc,
                        _coerce_str(payload.get("create_time")),
                        account_id,
                        reader_id,
                        msg_type,
                        event_name,
                        msg_id or None,
                        stored_content,
                        decision.category,
                        decision.reason,
                        client_ip,
                        _coerce_headers_json(payload.get("wx_headers")),
                        raw_body,
                        expires_at,
                        link_meta_json,
                    ),
                )
                seq = int(cursor.lastrowid)
                if msg_type != "event" and not event_name:
                    day_utc8 = _epoch_to_utc8(now_epoch).strftime("%Y-%m-%d")
                    self._conn.execute(
                        """
                        INSERT INTO daily_inbound_stats(day_utc8, total_count)
                        VALUES (?, 1)
                        ON CONFLICT(day_utc8) DO UPDATE SET total_count = total_count + 1
                        """,
                        (day_utc8,),
                    )

                effective_decision = decision
                batch_snapshot: BatchSnapshot | None = None
                feedback_id: int | None = None
                staff_case_id: int | None = None
                preempted_batch_id: int | None = None
                queued_behind_batch_id: int | None = None
                allowlist_enrolled: bool | None = None
                pending_media_attachment_id: int | None = None
                pending_media_wechat_id = ""
                pending_media_pic_url = ""

                if (
                    decision.category == "invalid"
                    and reader_id
                    and is_reader_closing_ack(content_raw, rule_catalog=self._get_filter_rule_catalog())
                ):
                    closed_ack_id = self._auto_close_replied_case_on_ack_locked(
                        account_id=account_id,
                        reader_id=reader_id,
                        ack_text=content_raw,
                        event_seq=seq,
                        now_epoch=now_epoch,
                    )
                    if closed_ack_id is not None:
                        staff_case_id = closed_ack_id
                        self._conn.execute(
                            "UPDATE inbound_events SET staff_case_id = ? WHERE seq = ?",
                            (staff_case_id, seq),
                        )

                elif (msg_type == "link" or decision.reason == "text_only_url") and link_meta is not None and reader_id:
                    link_ctx = format_link_context_text(link_meta)
                    if link_ctx:
                        active_batch_row = self._conn.execute(
                            """SELECT 1 FROM merge_batches
                               WHERE account_id = ? AND reader_id = ? AND status IN ('open', 'processing')
                                 AND last_received_at_epoch >= ? LIMIT 1""",
                            (account_id, reader_id, now_epoch - _INBOX_SESSION_SECONDS),
                        ).fetchone()
                        case = None if active_batch_row else self._session_human_case_locked(
                            account_id, reader_id, seq, now_epoch=now_epoch,
                        )
                        context_reason = "context_link_batch" if active_batch_row else ""
                        if not context_reason and case is None and self._conn.execute(
                            f"""{_EFFECTIVE_HISTORY_SCOPE_SQL}
                            SELECT 1 FROM history AS h CROSS JOIN outbound_replies AS o
                            LEFT JOIN triage_runs AS tr ON tr.run_id = o.outbox_run_id
                            WHERE o.trigger_kind = 'clarify' AND {_EFFECTIVE_HISTORY_REPLY_SQL}
                            ORDER BY o.created_at_epoch DESC, o.reply_id DESC LIMIT 1""",
                            {
                                "account": account_id, "reader": reader_id, "received": now_epoch,
                                "cutoff": self._effective_history_cutoff(now_epoch, now_epoch),
                                "source": seq, "batch": None, "now": now_epoch,
                            },
                        ).fetchone():
                            context_reason = "context_link_clarify"
                        if context_reason:
                            if self.merge_enabled:
                                batch_id = self._enqueue_debounce_locked(
                                    account_id=account_id, reader_id=reader_id, seq=seq,
                                    text_content=link_ctx, now_epoch=now_epoch,
                                )
                            else:
                                batch_id, preempted_batch_id, queued_behind_batch_id = self._enqueue_immediate_locked(
                                    account_id=account_id, reader_id=reader_id, seq=seq,
                                    text_content=link_ctx, now_epoch=now_epoch,
                                )
                            self._conn.execute(
                                """UPDATE inbound_events SET filter_category = 'question',
                                   filter_reason = ?, context_consumed_at_epoch = ? WHERE seq = ?""",
                                (context_reason, now_epoch, seq),
                            )
                            batch_snapshot = self.get_batch(batch_id)
                            effective_decision = FilterDecision(
                                category="question", reason=context_reason, normalized_text=link_ctx,
                            )
                        if case is not None:
                            case_id = int(case["case_id"])
                            self._attach_inbound_link_to_case_locked(
                                case_id=case_id, event_seq=seq, raw_link_json=link_meta_json,
                                ev_epoch=now_epoch, ev_utc=now_utc, batch_id=None,
                                now_epoch=now_epoch, now_utc=now_utc,
                            )
                            self._conn.execute(
                                """UPDATE staff_cases SET status = 'open', latest_message = ?,
                                   updated_at_epoch = ?, updated_at_utc = ? WHERE case_id = ?""",
                                (link_ctx, now_epoch, now_utc, case_id),
                            )
                            self._conn.execute(
                                "UPDATE inbound_events SET filter_reason = 'context_link_case' WHERE seq = ?",
                                (seq,),
                            )
                            staff_case_id = case_id
                            effective_decision = FilterDecision(
                                category=decision.category, reason="context_link_case", normalized_text=link_ctx,
                            )
                elif msg_type == "image" and reader_id:
                    pending_media_wechat_id = image_meta.media_id if image_meta is not None else ""
                    pending_media_pic_url = image_meta.pic_url if image_meta is not None else ""
                    att_cursor = self._conn.execute(
                        """
                        INSERT INTO media_attachments(
                            direction, account_id, reader_id, event_seq,
                            wechat_media_id, source_url, fetch_status,
                            created_at_epoch, created_at_utc, expires_at_epoch
                        ) VALUES ('inbound', ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
                        """,
                        (
                            account_id,
                            reader_id,
                            seq,
                            pending_media_wechat_id,
                            pending_media_pic_url,
                            now_epoch,
                            now_utc,
                            expires_at,
                        ),
                    )
                    pending_media_attachment_id = int(att_cursor.lastrowid)
                    active_batch = self._find_active_or_intriage_batch_for_media_locked(
                        account_id=account_id,
                        reader_id=reader_id,
                        now_epoch=now_epoch,
                    )
                    active_case = self._session_human_case_locked(account_id, reader_id, seq, now_epoch=now_epoch)
                    if active_batch is not None and (
                        active_case is None or active_batch[1] >= active_case["updated_at_epoch"]
                    ):
                        self._conn.execute(
                            "UPDATE media_attachments SET batch_id = ? WHERE attachment_id = ?",
                            (active_batch[0], pending_media_attachment_id),
                        )
                    elif active_case is not None:
                        active_case_id = int(active_case["case_id"])
                        self._conn.execute(
                            """
                            INSERT INTO staff_case_messages(
                                case_id, event_seq, sender_role, content, attachment_id,
                                created_at_epoch, created_at_utc
                            ) VALUES (?, ?, 'reader', '[图片消息]', ?, ?, ?)
                            """,
                            (active_case_id, seq, pending_media_attachment_id, now_epoch, now_utc),
                        )
                        self._conn.execute(
                            """
                            UPDATE staff_cases
                            SET status = 'open',
                                latest_message = '[图片消息]',
                                updated_at_epoch = ?,
                                updated_at_utc = ?
                            WHERE case_id = ?
                            """,
                            (now_epoch, now_utc, active_case_id),
                        )
                        self._conn.execute(
                            "UPDATE media_attachments SET case_id = ? WHERE attachment_id = ?",
                            (active_case_id, pending_media_attachment_id),
                        )
                        self._conn.execute(
                            """
                            UPDATE inbound_events
                            SET staff_case_id = ?,
                                context_consumed_at_epoch = ?
                            WHERE seq = ?
                            """,
                            (active_case_id, now_epoch, seq),
                        )
                        staff_case_id = active_case_id

                elif decision.category == "human_request" and reader_id:
                    staff_case_id, preempted_batch_id, handoff_reason = self._route_explicit_handoff_locked(
                        account_id=account_id,
                        reader_id=reader_id,
                        seq=seq,
                        text=decision.normalized_text,
                        now_epoch=now_epoch,
                        now_utc=now_utc,
                    )
                    effective_decision = FilterDecision(
                        category="human_request",
                        reason=handoff_reason,
                        normalized_text=decision.normalized_text,
                    )

                elif decision.category == "question" and reader_id and self._campus_reply_parser and (
                    (campus_case := self._recent_campus_case_locked(account_id, reader_id, now_epoch, 1800, before_seq=seq))
                    is not None
                ) and (
                    (campus := self._campus_reply_parser(content_raw, campus_case["campus"], str(campus_case["summary"])))
                    in ("sangpushan", "east_coast")
                ):
                    staff_case_id = int(campus_case["case_id"])
                    self._append_followup_to_staff_case_locked(
                        staff_case_id, merged_text=content_raw, source_event_seq=seq,
                        now_epoch=now_epoch, now_utc=now_utc,
                    )
                    self._conn.execute(
                        "UPDATE staff_cases SET campus = ? WHERE case_id = ?",
                        (campus, staff_case_id),
                    )
                    effective_decision = FilterDecision(
                        category="question", reason="campus_followup",
                        normalized_text=decision.normalized_text,
                    )
                    self._conn.execute(
                        "UPDATE inbound_events SET filter_reason = 'campus_followup' WHERE seq = ?", (seq,)
                    )

                elif decision.category == "question" and reader_id:
                    if is_reader_closing_ack(content_raw, rule_catalog=self._get_filter_rule_catalog()):
                        closed_ack_id = self._auto_close_replied_case_on_ack_locked(
                            account_id=account_id,
                            reader_id=reader_id,
                            ack_text=content_raw,
                            event_seq=seq,
                            now_epoch=now_epoch,
                        )
                        if closed_ack_id is not None:
                            staff_case_id = closed_ack_id
                            self._conn.execute(
                                "UPDATE inbound_events SET staff_case_id = ? WHERE seq = ?",
                                (staff_case_id, seq),
                            )
                    if staff_case_id is None:
                        link_prefix_lines: list[str] = []
                        consumed_ctx_seqs: list[int] = []
                        pending_image_seqs: list[int] = []
                        for ctx_row in self._list_pending_context_events_locked(
                            account_id=account_id,
                            reader_id=reader_id,
                            before_seq=seq,
                            now_epoch=now_epoch,
                        ):
                            ctx_seq = int(ctx_row["seq"])
                            ctx_type = str(ctx_row["msg_type"] or "").strip().lower()
                            ctx_reason = str(ctx_row["filter_reason"] or "").strip()
                            if ctx_type == "image":
                                pending_image_seqs.append(ctx_seq)
                            elif ctx_type == "link" or ctx_reason == "text_only_url":
                                parsed_ctx_meta = parse_link_metadata_json(ctx_row["link_meta_json"])
                                ctx_line = format_link_context_text(
                                    parsed_ctx_meta,
                                    prefix="读者附带链接",
                                )
                                if ctx_line:
                                    link_prefix_lines.append(ctx_line)
                                consumed_ctx_seqs.append(ctx_seq)

                        effective_text = (
                            "\n".join([*link_prefix_lines, decision.normalized_text])
                            if link_prefix_lines
                            else decision.normalized_text
                        )
                        if self.merge_enabled:
                            batch_id = self._enqueue_debounce_locked(
                                account_id=account_id,
                                reader_id=reader_id,
                                seq=seq,
                                text_content=effective_text,
                                now_epoch=now_epoch,
                            )
                        else:
                            batch_id, preempted_batch_id, queued_behind_batch_id = (
                                self._enqueue_immediate_locked(
                                    account_id=account_id,
                                    reader_id=reader_id,
                                    seq=seq,
                                    text_content=effective_text,
                                    now_epoch=now_epoch,
                                )
                            )
                        for ctx_seq in consumed_ctx_seqs:
                            self._conn.execute(
                                """
                                UPDATE inbound_events
                                SET batch_id = ?, context_consumed_at_epoch = ?
                                WHERE seq = ?
                                """,
                                (batch_id, now_epoch, ctx_seq),
                            )
                        reclaim_sql = _MEDIA_BATCH_FINISHED_WITHOUT_CASE_SQL.format(
                            batch_id_expr="media_attachments.batch_id"
                        )
                        for img_seq in pending_image_seqs:
                            self._conn.execute(
                                f"""
                                UPDATE media_attachments
                                SET batch_id = ?
                                WHERE event_seq = ? AND direction = 'inbound' AND case_id IS NULL
                                  AND (batch_id IS NULL OR {reclaim_sql})
                                """,
                                (batch_id, img_seq),
                            )
                        batch_snapshot = self.get_batch(batch_id)

                elif decision.category == "feedback":
                    feedback_id = self._record_feedback_locked(
                        account_id=account_id,
                        reader_id=reader_id,
                        seq=seq,
                        content=decision.normalized_text,
                        now_epoch=now_epoch,
                        now_utc=now_utc,
                    )

                elif decision.category == "emergency":
                    staff_case_id = self._record_emergency_locked(
                        account_id=account_id,
                        reader_id=reader_id,
                        seq=seq,
                        content=decision.normalized_text,
                        now_epoch=now_epoch,
                        now_utc=now_utc,
                    )

                elif decision.category == "gray_enroll" and reader_id:
                    # Toggle inside the MsgId dedup transaction, never on callback retries.
                    key = (account_id, reader_id)
                    if self.is_allowlisted(account_id, reader_id, static_member=static_member):
                        self._conn.execute(
                            "DELETE FROM auto_reply_allowlist WHERE account_id = ? AND reader_id = ?", key
                        )
                        if static_member:
                            self._conn.execute("INSERT INTO static_allowlist_opt_out VALUES (?, ?)", key)
                        allowlist_enrolled = False
                    elif static_member:
                        self._conn.execute(
                            "DELETE FROM static_allowlist_opt_out WHERE account_id = ? AND reader_id = ?", key
                        )
                        allowlist_enrolled = True
                    else:
                        allowlist_enrolled = self._enroll_allowlist_locked(
                            account_id=account_id, reader_id=reader_id, source="keyword",
                            now_epoch=now_epoch, now_utc=now_utc,
                        )

                reply_kind = ""
                reply_ref_id = None
                if reader_id and pending_media_attachment_id is None:
                    category = effective_decision.category
                    if category == "human_request" and effective_decision.reason == "explicit_human_request":
                        reply_kind, reply_ref_id = "fallback_staff", staff_case_id
                    elif category == "emergency":
                        reply_kind, reply_ref_id = category, staff_case_id
                    elif category == "feedback":
                        reply_kind, reply_ref_id = category, feedback_id
                    elif category == "greeting" and self._session_human_case_locked(
                        account_id, reader_id, seq, now_epoch=now_epoch,
                    ) is None:
                        reply_kind, reply_ref_id = category, seq
                    elif category == "gray_enroll":
                        reply_kind = "gray_enroll_added" if allowlist_enrolled else "gray_enroll_removed"
                        reply_ref_id = seq
                if reply_kind or pending_media_attachment_id is not None:
                    self._conn.execute(
                        "INSERT INTO pending_inbound_work VALUES (?, ?, ?, ?)",
                        (seq, reply_kind, reply_ref_id, pending_media_attachment_id),
                    )

            if not self._wal_perms_checked:
                self._enforce_permissions()
            return IngestResult(
                duplicate=False,
                maintenance_epoch=self._maintenance_epoch,
                seq=seq,
                received_at_epoch=now_epoch,
                filter_decision=effective_decision,
                batch=batch_snapshot,
                feedback_id=feedback_id,
                staff_case_id=staff_case_id,
                pre_flushed=tuple(pre_flushed),
                preempted_batch_id=preempted_batch_id,
                queued_behind_batch_id=queued_behind_batch_id,
                allowlist_enrolled=allowlist_enrolled,
                pending_media_attachment_id=pending_media_attachment_id,
                pending_media_wechat_id=pending_media_wechat_id,
                pending_media_pic_url=pending_media_pic_url,
                pending_direct_reply=bool(reply_kind),
            )

    def recover_pending_inbound_work(self) -> tuple[int, list[sqlite3.Row]]:
        """Requeue unfinished downloads and return unstarted direct replies."""
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO pending_inbound_work(event_seq, reply_kind, attachment_id)
                    SELECT event.seq, '', media.attachment_id
                    FROM media_attachments AS media
                    JOIN inbound_events AS event ON event.seq = media.event_seq
                    WHERE media.direction = 'inbound' AND media.fetch_status = 'pending'
                    """
                )
            return self.pending_inbound_replies()

    def pending_inbound_replies(self, event_seq: int | None = None) -> tuple[int, list[sqlite3.Row]]:
        """Return direct replies that have not begun, together with their maintenance epoch."""
        event_filter = "" if event_seq is None else "AND work.event_seq = ?"
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT work.event_seq, work.reply_kind, work.reply_ref_id, event.account_id, event.reader_id
                FROM pending_inbound_work AS work
                JOIN inbound_events AS event ON event.seq = work.event_seq
                WHERE work.attachment_id IS NULL {event_filter}
                ORDER BY work.event_seq
                """,
                () if event_seq is None else (event_seq,),
            ).fetchall()
            return self._maintenance_epoch, rows

    def claim_pending_inbound_image(
        self, expected_epoch: int, *, event_seq: int | None = None,
    ) -> sqlite3.Row | None:
        """Take one eligible image just before downloading; its attachment stays pending until completion."""
        event_filter = "" if event_seq is None else "AND media.event_seq = ?"
        with self._lock, self._conn:
            if self._maintenance_epoch != expected_epoch:
                return None
            claimed = self._conn.execute(
                f"""
                DELETE FROM pending_inbound_work WHERE event_seq = (
                    SELECT media.event_seq
                    FROM media_attachments AS media
                    JOIN pending_inbound_work AS work
                      ON work.event_seq = media.event_seq AND work.attachment_id = media.attachment_id
                    WHERE media.direction = 'inbound' AND media.fetch_status = 'pending' {event_filter}
                    ORDER BY media.event_seq
                    LIMIT 1
                ) RETURNING attachment_id
                """,
                () if event_seq is None else (event_seq,),
            ).fetchone()
            if claimed is None:
                return None
            return self._conn.execute(
                "SELECT event_seq, attachment_id, wechat_media_id, source_url FROM media_attachments WHERE attachment_id = ?",
                (claimed["attachment_id"],),
            ).fetchone()

    def _record_feedback_locked(
        self,
        *,
        account_id: str,
        reader_id: str,
        seq: int,
        content: str,
        now_epoch: float,
        now_utc: str,
    ) -> int:
        fb_cursor = self._conn.execute(
            """
            INSERT INTO feedback_records(
                account_id, reader_id, event_seq, created_at_epoch, created_at_utc, content
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (account_id, reader_id, seq, now_epoch, now_utc, content),
        )
        feedback_id = int(fb_cursor.lastrowid)
        self._conn.execute(
            "UPDATE inbound_events SET feedback_id = ? WHERE seq = ?",
            (feedback_id, seq),
        )
        return feedback_id

    def _record_emergency_locked(
        self,
        *,
        account_id: str,
        reader_id: str,
        seq: int,
        content: str,
        now_epoch: float,
        now_utc: str,
    ) -> int:
        case_cursor = self._conn.execute(
            """
            INSERT INTO staff_cases(
                account_id, reader_id, source_event_seq, case_kind, status,
                summary, latest_message, created_at_epoch, created_at_utc,
                updated_at_epoch, updated_at_utc
            ) VALUES (?, ?, ?, 'emergency', 'open', ?, ?, ?, ?, ?, ?)
            """,
            (
                account_id,
                reader_id,
                seq,
                content[:120],
                content,
                now_epoch,
                now_utc,
                now_epoch,
                now_utc,
            ),
        )
        staff_case_id = int(case_cursor.lastrowid)
        self._conn.execute(
            """
            INSERT INTO staff_case_messages(
                case_id, event_seq, sender_role, content, created_at_epoch, created_at_utc
            ) VALUES (?, ?, 'reader', ?, ?, ?)
            """,
            (staff_case_id, seq, content, now_epoch, now_utc),
        )
        self._conn.execute(
            "UPDATE inbound_events SET staff_case_id = ? WHERE seq = ?",
            (staff_case_id, seq),
        )
        for ctx_row in self._list_pending_context_events_locked(
            account_id=account_id,
            reader_id=reader_id,
            before_seq=seq,
            now_epoch=now_epoch,
            allow_inflight_post_batch_images=True,
        ):
            ctx_seq = int(ctx_row["seq"])
            ctx_type = str(ctx_row["msg_type"] or "").strip().lower()
            ctx_reason = str(ctx_row["filter_reason"] or "").strip()
            if ctx_type == "image":
                ctx_received_epoch = (
                    float(ctx_row["received_at_epoch"])
                    if ctx_row["received_at_epoch"] is not None
                    else now_epoch
                )
                att_rows = self._conn.execute(
                    f"""
                    SELECT ma.attachment_id, ma.event_seq, ma.created_at_epoch, ma.created_at_utc
                    FROM media_attachments AS ma
                    WHERE ma.event_seq = ?
                      AND ma.direction = 'inbound'
                      AND ma.case_id IS NULL
                      AND (
                          ma.batch_id IS NULL
                          OR EXISTS (
                              SELECT 1 FROM merge_batches AS mb
                              WHERE mb.batch_id = ma.batch_id
                                AND mb.staff_case_id IS NULL
                                AND (
                                    (mb.status = 'flushed' AND {_BATCH_HAS_COMPLETION_RECORD_SQL})
                                    OR mb.last_received_at_epoch <= ?
                                )
                          )
                      )
                    ORDER BY ma.attachment_id ASC
                    """,
                    (ctx_seq, ctx_received_epoch),
                ).fetchall()
                for arow in att_rows:
                    self._attach_inbound_image_to_case_locked(
                        case_id=staff_case_id,
                        att_row=arow,
                        batch_id=None,
                        clear_media_batch_id=True,
                        now_epoch=now_epoch,
                        now_utc=now_utc,
                    )
            elif ctx_type == "link" or ctx_reason == "text_only_url":
                self._attach_inbound_link_to_case_locked(
                    case_id=staff_case_id,
                    event_seq=ctx_seq,
                    raw_link_json=str(ctx_row["link_meta_json"] or ""),
                    ev_epoch=ctx_row["received_at_epoch"],
                    ev_utc=str(ctx_row["received_at_utc"] or ""),
                    batch_id=None,
                    now_epoch=now_epoch,
                    now_utc=now_utc,
                )
        return staff_case_id
