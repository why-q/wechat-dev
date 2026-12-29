"""Case continuity operations for the SQLite support store."""

from __future__ import annotations

import sqlite3
from typing import Any
from .filters import case_topic_scorer
from .schema import StaffCaseSnapshot, utc_iso as _utc_iso
from .db_common import DEFAULT_AUTO_CLOSE_REPLIED_SECONDS, DEFAULT_CLOSED_REOPEN_WINDOW_SECONDS
from .db_inbox_sql import _STAFF_REPLY_CASE_SQL


class CaseContinuity:
    def _recent_campus_case_locked(
        self, account_id: str, reader_id: str, now_epoch: float, window_seconds: float,
        *, before_seq: int | None = None,
    ) -> sqlite3.Row | None:
        row = self._conn.execute(
            """SELECT * FROM staff_cases
               WHERE account_id = ? AND reader_id = ? AND status IN ('open', 'replied')
                 AND updated_at_epoch >= ? AND updated_at_epoch <= ?
               ORDER BY updated_at_epoch DESC, case_id DESC LIMIT 1""",
            (account_id or "default", reader_id, now_epoch - window_seconds, now_epoch),
        ).fetchone()
        if row is None or not row["needs_campus"]:
            return None
        if before_seq is not None:
            previous = self._conn.execute(
                """SELECT staff_case_id FROM inbound_events
                   WHERE account_id = ? AND reader_id = ? AND seq < ? AND event = ''
                     AND received_at_epoch >= ?
                   ORDER BY seq DESC LIMIT 1""",
                (account_id or "default", reader_id, before_seq, row["created_at_epoch"]),
            ).fetchone()
            if previous is not None and previous["staff_case_id"] != row["case_id"]:
                return None
        return row

    def get_recent_campus_case(
        self, account_id: str, reader_id: str, *, now_epoch: float | None = None,
        window_seconds: float = 1800,
    ) -> dict[str, Any] | None:
        """Return the latest relevant case, including an already specified campus."""
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            row = self._recent_campus_case_locked(account_id, reader_id, now_val, window_seconds)
            return self._row_to_case(row).to_dict() if row is not None else None

    def _pending_campus_case_locked(
        self, account_id: str, reader_id: str, now_epoch: float, first_seq: int,
    ) -> sqlite3.Row | None:
        row = self._recent_campus_case_locked(account_id, reader_id, now_epoch, 1800)
        if row is None or row["campus"] is not None:
            return None
        previous = self._conn.execute(
            """SELECT staff_case_id, ignored_at_epoch FROM inbound_events
               WHERE account_id = ? AND reader_id = ? AND seq < ? AND event = ''
               ORDER BY seq DESC LIMIT 1""",
            (account_id, reader_id, first_seq),
        ).fetchone()
        if previous is None or previous["staff_case_id"] != row["case_id"] or previous["ignored_at_epoch"] is not None:
            return None
        return row

    def get_pending_campus_case(self, account_id: str, reader_id: str, *, batch_id: int) -> dict[str, Any] | None:
        """Return the pending campus case immediately preceding the reader's batch."""
        account_id = account_id or "default"
        with self._lock:
            first_seq = self._conn.execute(
                """SELECT MIN(ie.seq) FROM merge_batches AS b
                   JOIN inbound_events AS ie ON ie.batch_id = b.batch_id
                   WHERE b.batch_id = ? AND b.account_id = ? AND b.reader_id = ?
                     AND ie.account_id = b.account_id AND ie.reader_id = b.reader_id""",
                (batch_id, account_id, reader_id),
            ).fetchone()[0]
            if first_seq is None:
                return None
            row = self._pending_campus_case_locked(account_id, reader_id, self._clock(), first_seq)
            return self._row_to_case(row).to_dict() if row is not None else None

    def _committed_campus_followup_locked(
        self, case_id: int, *, account_id: str, reader_id: str, batch_id: int,
        source_event_seq: int | None, expected_generation: int, now_epoch: float,
    ) -> tuple[sqlite3.Row | None, bool]:
        batch = self._conn.execute(
            """SELECT account_id, reader_id, status, generation, route_stage, staff_case_id, message_count
               FROM merge_batches WHERE batch_id = ?""",
            (batch_id,),
        ).fetchone()
        if (
            batch is None or batch["account_id"] != account_id or batch["reader_id"] != reader_id
            or batch["status"] != "flushed" or batch["generation"] != expected_generation
        ):
            return None, False
        already_appended = batch["route_stage"] == "staff_case_appended" and batch["staff_case_id"] == case_id
        if not already_appended and (batch["route_stage"] != "ready_for_triage" or batch["staff_case_id"] is not None):
            return None, False
        events = self._conn.execute(
            """SELECT ie.seq, ie.account_id, ie.reader_id, ie.staff_case_id, ie.ignored_at_epoch,
                      ie.feedback_id, ie.expires_at_epoch, ie.filter_reason, bm.batch_id AS message_batch_id
               FROM inbound_events AS ie
               LEFT JOIN batch_messages AS bm ON bm.event_seq = ie.seq
               WHERE ie.batch_id = ? ORDER BY ie.seq""",
            (batch_id,),
        ).fetchall()
        if (
            not events or len(events) != batch["message_count"]
            or (source_event_seq is not None and not any(event["seq"] == source_event_seq for event in events))
        ):
            return None, False
        expected_case = case_id if already_appended else None
        for event in events:
            if (
                event["account_id"] != account_id or event["reader_id"] != reader_id
                or event["message_batch_id"] != batch_id or event["staff_case_id"] != expected_case
                or event["ignored_at_epoch"] is not None or event["feedback_id"] is not None
                or (event["expires_at_epoch"] is not None and event["expires_at_epoch"] <= now_epoch)
                or (already_appended and event["filter_reason"] != "campus_followup")
            ):
                return None, False
        if already_appended:
            return self._recent_campus_case_locked(account_id, reader_id, now_epoch, 1800), True
        return self._pending_campus_case_locked(account_id, reader_id, now_epoch, events[0]["seq"]), False

    def mark_campus_question_sent(self, case_id: int, *, now_epoch: float | None = None) -> bool:
        """Record a campus question only after the caller confirms live delivery."""
        with self._lock, self._conn:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            cursor = self._conn.execute(
                """UPDATE staff_cases SET campus_asked_at_epoch = ?
                   WHERE case_id = ? AND needs_campus = 1 AND campus IS NULL
                     AND campus_asked_at_epoch IS NULL AND status IN ('open', 'replied')""",
                (now_val, case_id),
            )
            return cursor.rowcount == 1

    def append_campus_followup(
        self, case_id: int, *, account_id: str, reader_id: str, merged_text: str,
        campus: str | None, source_batch_id: int | None = None, source_event_seq: int | None = None,
        expected_generation: int | None = None, now_epoch: float | None = None,
    ) -> StaffCaseSnapshot | None:
        """Attach a reader's campus followup to its original case atomically."""
        if campus not in (None, "sangpushan", "east_coast") or not merged_text.strip():
            return None
        if (expected_generation is None and campus is None) or (expected_generation is not None and source_batch_id is None):
            return None
        account_id = account_id or "default"
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            already_appended = False
            if expected_generation is not None and source_batch_id is not None:
                row, already_appended = self._committed_campus_followup_locked(
                    case_id, account_id=account_id, reader_id=reader_id, batch_id=source_batch_id,
                    source_event_seq=source_event_seq, expected_generation=expected_generation, now_epoch=now_val,
                )
            else:
                row = self._recent_campus_case_locked(account_id, reader_id, now_val, 1800)
            if row is None or row["case_id"] != case_id:
                return None
            if already_appended:
                return self._row_to_case(row)
            if expected_generation is None and source_batch_id is not None:
                batch = self._conn.execute(
                    "SELECT account_id, reader_id, staff_case_id FROM merge_batches WHERE batch_id = ?",
                    (source_batch_id,),
                ).fetchone()
                if (batch is None or batch["account_id"] != account_id or batch["reader_id"] != reader_id
                    or batch["staff_case_id"] not in (None, case_id)):
                    return None
            if expected_generation is None and source_event_seq is not None:
                event = self._conn.execute(
                    "SELECT account_id, reader_id, batch_id, staff_case_id FROM inbound_events WHERE seq = ?",
                    (source_event_seq,),
                ).fetchone()
                if (event is None or event["account_id"] != account_id or event["reader_id"] != reader_id
                    or event["staff_case_id"] not in (None, case_id)
                    or (source_batch_id is not None and event["batch_id"] != source_batch_id)):
                    return None
                if event["staff_case_id"] == case_id:
                    return self._row_to_case(row)
            self._append_followup_to_staff_case_locked(
                case_id, merged_text=merged_text, source_batch_id=source_batch_id,
                source_event_seq=source_event_seq, now_epoch=now_val, now_utc=_utc_iso(now_val),
            )
            if expected_generation is not None:
                self._conn.execute(
                    "UPDATE inbound_events SET filter_reason = 'campus_followup' WHERE batch_id = ?",
                    (source_batch_id,),
                )
            if campus is not None:
                self._conn.execute("UPDATE staff_cases SET campus = ? WHERE case_id = ?", (campus, case_id))
            updated = self._conn.execute("SELECT * FROM staff_cases WHERE case_id = ?", (case_id,)).fetchone()
            return self._row_to_case(updated)

    _CONFIRMED_STAFF_REPLIES_SQL = f"""
        SELECT c.case_id, o.content, o.created_at_epoch, o.reply_id, o.msg_type
        FROM staff_cases AS c
        JOIN outbound_replies AS o ON o.account_id = c.account_id AND o.reader_id = c.reader_id
        WHERE {_STAFF_REPLY_CASE_SQL} = c.case_id AND o.status = 'sent'
    """
    _CONFIRMED_STAFF_TEXT_SQL = f"""
        SELECT * FROM ({_CONFIRMED_STAFF_REPLIES_SQL})
        WHERE msg_type = 'text' AND TRIM(content) <> ''
    """

    def get_latest_confirmed_staff_reply(self, case_id: int) -> str:
        """Return the case's latest confirmed text reply to the reader, if any."""
        with self._lock:
            row = self._conn.execute(
                f"""
                SELECT content FROM ({self._CONFIRMED_STAFF_TEXT_SQL}) WHERE case_id = ?
                ORDER BY created_at_epoch DESC, reply_id DESC LIMIT 1
                """,
                (case_id,),
            ).fetchone()
            return str(row["content"]).strip() if row is not None else ""

    def _awaiting_handoff_detail_locked(self, case_id: int) -> bool:
        """Only explicit handoffs with no reader input beyond handoff commands await a topic."""
        return self._conn.execute(
            """SELECT 1 FROM staff_cases sc
               JOIN inbound_events request ON request.seq = sc.source_event_seq
               WHERE sc.case_id = ? AND sc.case_kind = 'staff_todo' AND sc.status IN ('open', 'replied')
                 AND sc.source_batch_id IS NULL AND request.staff_case_id = sc.case_id
                 AND request.account_id = sc.account_id AND request.reader_id = sc.reader_id
                 AND request.filter_category = 'human_request' AND request.filter_reason = 'explicit_human_request'
                 AND request.ignored_at_epoch IS NULL
                 AND NOT EXISTS (
                     SELECT 1 FROM staff_case_messages m LEFT JOIN inbound_events ie ON ie.seq = m.event_seq
                     WHERE m.case_id = sc.case_id AND m.sender_role = 'reader'
                       AND (m.batch_id IS NOT NULL OR ie.filter_category IS NOT 'human_request')
                 )""",
            (case_id,),
        ).fetchone() is not None

    def get_latest_active_staff_case(
        self,
        account_id: str,
        reader_id: str,
        *,
        replied_window_seconds: float = DEFAULT_AUTO_CLOSE_REPLIED_SECONDS,
        closed_window_seconds: float = DEFAULT_CLOSED_REOPEN_WINDOW_SECONDS,
        open_window_seconds: float | None = None,
        now_epoch: float | None = None,
        recent_messages_limit: int = 6,
        question: str = "",
        session_case_id: int | None = None,
    ) -> dict[str, Any] | None:
        """Return the active case, favoring clear topic overlap when routing a reader question."""
        if not reader_id:
            return None
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            acct = account_id or "default"
            status_clauses: list[str] = []
            params: list[Any] = [acct, reader_id, bool(question)]
            if open_window_seconds is not None and open_window_seconds > 0:
                status_clauses.append("(status = 'open' AND updated_at_epoch >= ?)")
                params.append(now_val - float(open_window_seconds))
            else:
                status_clauses.append("status = 'open'")
            if question:
                status_clauses.append("status = 'replied'")
            elif replied_window_seconds > 0:
                status_clauses.append("(status = 'replied' AND updated_at_epoch >= ?)")
                params.append(now_val - float(replied_window_seconds))
            if closed_window_seconds > 0:
                status_clauses.append("(status = 'closed' AND updated_at_epoch >= ?)")
                params.append(now_val - float(closed_window_seconds))
            params.append(session_case_id)
            rows = self._conn.execute(
                f"""
                SELECT * FROM staff_cases
                WHERE account_id = ? AND reader_id = ? AND (? OR case_kind = 'staff_todo')
                  AND ({' OR '.join(status_clauses)})
                ORDER BY CASE WHEN case_id = ? THEN -1 WHEN status = 'open' THEN 0
                              WHEN status = 'replied' THEN 1 ELSE 2 END,
                         updated_at_epoch DESC, case_id DESC
                {'' if question else 'LIMIT 1'}
                """,
                params,
            )
            row = rows.fetchone()
            if row is None:
                return None
            # The first detail defines the new handoff's topic, even if an old ticket overlaps.
            awaiting_detail = (
                row["case_id"] == session_case_id and row["source_batch_id"] is None
                and self._awaiting_handoff_detail_locked(session_case_id)
            )
            best_score = 1
            matched_topic = False
            if question and not awaiting_detail and (score := case_topic_scorer(question, rule_catalog=self._get_filter_rule_catalog())):
                candidate = row
                while candidate is not None:
                    overlap, repeated = score(candidate["summary"], candidate["latest_message"], candidate["needs_campus"])
                    # Repetition helps rank the current thread, never the fallback match threshold.
                    rank = overlap
                    if (repeated and candidate["case_id"] == session_case_id
                            and candidate["case_kind"] == "staff_todo" and not candidate["needs_campus"]):
                        rank += 1
                    if rank > best_score:
                        row, best_score = candidate, rank
                        matched_topic = overlap >= 2
                    candidate = rows.fetchone()
            case_id = int(row["case_id"])
            case_dict = self._row_to_case(row).to_dict()
            if question:
                case_dict["matched_topic"] = matched_topic
                case_dict["awaiting_handoff_detail"] = awaiting_detail
            msg_limit = max(0, min(int(recent_messages_limit), 50))
            msg_rows = self._case_messages_for_triage_locked(case_id, msg_limit) if msg_limit > 0 else []
            recent_messages = [
                {
                    "role": str(m["sender_role"] or "reader"),
                    "content": str(m["content"] or "").strip(),
                }
                for m in reversed(msg_rows)
                if str(m["content"] or "").strip()
            ]
            case_dict["recent_messages"] = recent_messages
            case_dict["recent_messages_text"] = " ".join(m["content"] for m in recent_messages)
            return case_dict

    def _append_followup_to_staff_case_locked(
        self,
        case_id: int,
        *,
        merged_text: str,
        source_batch_id: int | None = None,
        source_event_seq: int | None = None,
        now_epoch: float,
        now_utc: str,
    ) -> StaffCaseSnapshot | None:
        body = (merged_text or "").strip()
        if not body or self._conn.execute(
            "SELECT 1 FROM staff_cases WHERE case_id = ?", (case_id,)
        ).fetchone() is None:
            return None
        self._conn.execute(
            """
            UPDATE staff_cases
            SET status = 'open', closed_at_utc = NULL, closed_by = '', resolution_note = '',
                latest_message = ?, updated_at_epoch = ?, updated_at_utc = ?
            WHERE case_id = ?
            """,
            (body, now_epoch, now_utc, case_id),
        )
        self._conn.execute(
            """
            INSERT INTO staff_case_messages(
                case_id, batch_id, event_seq, sender_role, content, created_at_epoch, created_at_utc
            ) VALUES (?, ?, ?, 'reader', ?, ?, ?)
            """,
            (case_id, source_batch_id, source_event_seq, body, now_epoch, now_utc),
        )
        if source_batch_id is not None:
            self._conn.execute(
                "UPDATE merge_batches SET route_stage = 'staff_case_appended', staff_case_id = ? WHERE batch_id = ?",
                (case_id, source_batch_id),
            )
            self._conn.execute(
                "UPDATE inbound_events SET staff_case_id = ? WHERE batch_id = ?",
                (case_id, source_batch_id),
            )
            self._attach_batch_context_to_case_locked(case_id, source_batch_id, now_epoch, now_utc)
        elif source_event_seq is not None:
            self._conn.execute(
                "UPDATE inbound_events SET staff_case_id = ? WHERE seq = ?",
                (case_id, source_event_seq),
            )
        row = self._conn.execute("SELECT * FROM staff_cases WHERE case_id = ?", (case_id,)).fetchone()
        return self._row_to_case(row) if row is not None else None

    def append_followup_to_staff_case(
        self,
        case_id: int,
        *,
        merged_text: str,
        source_batch_id: int | None = None,
        source_event_seq: int | None = None,
        now_epoch: float | None = None,
    ) -> StaffCaseSnapshot | None:
        """Append a reader follow-up to an existing case and flip it back to `open`."""
        if not (merged_text or "").strip():
            return None
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            with self._conn:
                return self._append_followup_to_staff_case_locked(
                    case_id,
                    merged_text=merged_text,
                    source_batch_id=source_batch_id,
                    source_event_seq=source_event_seq,
                    now_epoch=now_val,
                    now_utc=_utc_iso(now_val),
                )

    def close_replied_staff_case_on_ack(
        self,
        case_id: int,
        *,
        ack_text: str,
        source_batch_id: int | None = None,
        source_event_seq: int | None = None,
        now_epoch: float | None = None,
    ) -> StaffCaseSnapshot | None:
        """Auto-close an active non-emergency case after decision-model confirms natural-language reader ack."""
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            now_utc = _utc_iso(now_val)
            row = self._conn.execute(
                """SELECT case_id, resolution_note FROM staff_cases WHERE case_id = ?
                   AND status IN ('open', 'replied') AND case_kind <> 'emergency'
                   AND NOT (needs_campus = 1 AND campus IS NULL)""",
                (case_id,),
            ).fetchone()
            if row is None:
                return None
            existing_note = str(row["resolution_note"] or "").strip()
            final_note = existing_note or "读者已确认问题解决，系统自动结案"
            body = (ack_text or "").strip()
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE staff_cases
                    SET status = 'closed',
                        closed_at_utc = ?,
                        closed_by = 'auto:reader_ack',
                        updated_at_epoch = ?,
                        updated_at_utc = ?,
                        resolution_note = ?
                    WHERE case_id = ? AND status IN ('open', 'replied')
                      AND case_kind <> 'emergency' AND NOT (needs_campus = 1 AND campus IS NULL)
                    """,
                    (now_utc, now_val, now_utc, final_note, case_id),
                )
                if body:
                    self._conn.execute(
                        """
                        INSERT INTO staff_case_messages(
                            case_id, batch_id, event_seq, sender_role, content, created_at_epoch, created_at_utc
                        ) VALUES (?, ?, ?, 'reader', ?, ?, ?)
                        """,
                        (case_id, source_batch_id, source_event_seq, body, now_val, now_utc),
                    )
                if source_batch_id is not None:
                    self._conn.execute(
                        "UPDATE merge_batches SET staff_case_id = ? WHERE batch_id = ?",
                        (case_id, source_batch_id),
                    )
                    self._conn.execute(
                        "UPDATE inbound_events SET staff_case_id = ? WHERE batch_id = ?",
                        (case_id, source_batch_id),
                    )
                if source_event_seq is not None:
                    self._conn.execute(
                        "UPDATE inbound_events SET staff_case_id = ? WHERE seq = ?",
                        (case_id, source_event_seq),
                    )
            updated = self._conn.execute("SELECT * FROM staff_cases WHERE case_id = ?", (case_id,)).fetchone()
            return self._row_to_case(updated) if updated is not None else None
