"""Case routing operations for the SQLite support store."""

from __future__ import annotations

import sqlite3
from typing import Any
from .schema import StaffCaseSnapshot, utc_iso as _utc_iso
from .db_common import INBOX_FILTER_ALL, _canonical_case_kind
from .db_inbox_sql import (
    _EVENT_CASE_LINKS_SQL,
    _INBOX_SESSION_SECONDS,
    _inbox_session_ctes,
    _BATCH_HAS_COMPLETION_RECORD_SQL,
)


class CaseRouting:
    def _case_session_ctes(
        self, account_id: str, reader_id: str, event_seq: int, now_epoch: float,
    ) -> tuple[str, list[Any]]:
        clauses, params = self._retained_inbox_clauses(now_epoch)
        # Build the same timeline as the inbox before excluding ignored work.
        clauses.append("ie.account_id = ? AND ie.reader_id = ?")
        params.extend((account_id or "default", reader_id, event_seq))
        return f"""{_inbox_session_ctes(clauses, INBOX_FILTER_ALL)}, case_session_events AS MATERIALIZED (
            SELECT ie.seq, ie.batch_id, ie.staff_case_id, ie.received_at_epoch
            FROM session_members member JOIN inbound_events ie USING(seq)
            WHERE member.session_seq = (SELECT session_seq FROM session_members WHERE seq = ?)
              AND ie.ignored_at_epoch IS NULL
        )""", params

    def _session_human_case_locked(
        self, account_id: str, reader_id: str, event_seq: int | None, *, now_epoch: float,
        explicit_only: bool = False, replied_only: bool = False, exclude_case_id: int | None = None,
    ) -> sqlite3.Row | None:
        if not reader_id or event_seq is None:
            return None
        ctes, params = self._case_session_ctes(account_id, reader_id, event_seq, now_epoch)
        return self._conn.execute(
            f"""{ctes}
            SELECT sc.case_id, sc.updated_at_epoch, sc.resolution_note, sc.needs_campus, sc.campus
            FROM staff_cases sc
            WHERE sc.account_id = ? AND sc.reader_id = ? AND sc.status IN ('open', 'replied')
              AND sc.case_id IS NOT ? AND (NOT ? OR sc.status = 'replied')
              AND (NOT ? OR EXISTS (
                  SELECT 1 FROM inbound_events request
                  WHERE request.staff_case_id = sc.case_id AND request.filter_category = 'human_request'
                    AND request.filter_reason = 'explicit_human_request'
              ))
              AND (EXISTS (SELECT 1 FROM case_session_events ie WHERE sc.case_id IN ({_EVENT_CASE_LINKS_SQL}))
                  OR (sc.source_event_seq IS NULL AND sc.source_batch_id IS NULL AND NOT EXISTS (
                      SELECT 1 FROM staff_case_messages cm WHERE cm.case_id = sc.case_id
                        AND cm.event_seq IS NOT NULL AND cm.sender_role = 'reader'
                  ) AND sc.created_at_epoch BETWEEN
                      (SELECT MIN(received_at_epoch) - {_INBOX_SESSION_SECONDS} FROM case_session_events)
                      AND (SELECT MAX(received_at_epoch) + {_INBOX_SESSION_SECONDS} FROM case_session_events)))
            ORDER BY sc.updated_at_epoch DESC, sc.case_id DESC LIMIT 1""",
            (*params, account_id or "default", reader_id, exclude_case_id, replied_only, explicit_only),
        ).fetchone()

    def get_session_human_case_id(
        self, account_id: str, reader_id: str, event_seq: int, *, exclude_case_id: int | None = None,
    ) -> int | None:
        """Return the latest unresolved human case in the event's rolling session."""
        with self._lock:
            row = self._session_human_case_locked(
                account_id, reader_id, event_seq, now_epoch=self.now(), exclude_case_id=exclude_case_id,
            )
            return int(row["case_id"]) if row is not None else None

    def session_has_human_case(
        self, account_id: str, reader_id: str, event_seq: int, *, exclude_case_id: int | None = None,
    ) -> bool:
        """Whether a human case is still open or replied for this event's rolling session."""
        return self.get_session_human_case_id(account_id, reader_id, event_seq, exclude_case_id=exclude_case_id) is not None

    def _route_explicit_handoff_locked(
        self,
        *,
        account_id: str,
        reader_id: str,
        seq: int,
        text: str,
        now_epoch: float,
        now_utc: str,
    ) -> tuple[int, int | None, str]:
        active_case = self._session_human_case_locked(account_id, reader_id, seq, now_epoch=now_epoch, explicit_only=True)
        active_case_id = int(active_case["case_id"]) if active_case is not None else None
        ctes, params = self._case_session_ctes(account_id, reader_id, seq, now_epoch)
        pending_rows = self._conn.execute(
            f"""{ctes}
            SELECT batch_id, status, generation
            FROM merge_batches
            WHERE account_id = ? AND reader_id = ? AND staff_case_id IS NULL
              AND batch_id IN (SELECT batch_id FROM case_session_events)
              AND (
                  status IN ('open', 'processing', 'queued')
                  OR (
                      status = 'flushed' AND route_stage = 'ready_for_triage'
                      AND (
                          NOT EXISTS (
                              SELECT 1 FROM triage_runs tr WHERE tr.batch_id = merge_batches.batch_id
                                AND tr.generation = merge_batches.generation
                          ) OR EXISTS (
                              SELECT 1 FROM triage_runs tr JOIN outbound_replies o ON o.outbox_run_id = tr.run_id
                              WHERE tr.batch_id = merge_batches.batch_id AND tr.generation = merge_batches.generation
                                AND o.status = 'pending' AND o.trigger_kind NOT IN ('emergency', 'feedback')
                          )
                      )
                  )
              )
            ORDER BY first_received_at_epoch, batch_id
            """,
            (*params, account_id or "default", reader_id),
        ).fetchall()
        case_id = active_case_id
        pending_start = 0
        preempted_batch_id: int | None = None

        if case_id is None and pending_rows:
            first = pending_rows[0]
            first_batch_id = int(first["batch_id"])
            _, first_text = self._ordered_batch_texts_locked(first_batch_id)
            first_text = first_text or "读者请求人工服务"
            case_id = self._create_staff_case_locked(
                account_id=account_id,
                reader_id=reader_id,
                summary=first_text[:120],
                latest_message=first_text,
                source_batch_id=first_batch_id,
                now_val=now_epoch,
                now_utc=now_utc,
            )
            cursor = self._conn.execute(
                """
                UPDATE merge_batches
                SET status = 'flushed', merged_text = ?, flushed_at_epoch = ?,
                    route_stage = 'staff_case_appended', staff_case_id = ?
                WHERE batch_id = ? AND status = ? AND generation = ?
                """,
                (
                    first_text if first_text != "读者请求人工服务" else "",
                    now_epoch,
                    case_id,
                    first_batch_id,
                    str(first["status"]),
                    int(first["generation"]),
                ),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Pending handoff batch changed during transaction")
            self._conn.execute(
                "UPDATE inbound_events SET staff_case_id = ? WHERE batch_id = ?",
                (case_id, first_batch_id),
            )
            if str(first["status"]) == "processing":
                preempted_batch_id = first_batch_id
            pending_start = 1
        elif case_id is None:
            case_id = self._create_staff_case_locked(
                account_id=account_id,
                reader_id=reader_id,
                summary="读者请求人工服务",
                latest_message=text,
                source_event_seq=seq,
                now_val=now_epoch,
                now_utc=now_utc,
            )

        for pending in pending_rows[pending_start:]:
            batch_id = int(pending["batch_id"])
            event_seqs, merged_text = self._ordered_batch_texts_locked(batch_id)
            committed = self._apply_flush_commit_locked(
                batch_id=batch_id,
                event_seqs=event_seqs,
                merged_text=merged_text,
                route_stage="staff_case_appended",
                matched_case_id=case_id,
                now_epoch=now_epoch,
                expected_status=str(pending["status"]),
                expected_generation=int(pending["generation"]),
            )
            if not committed:
                raise RuntimeError("Pending handoff batch changed during transaction")
            if str(pending["status"]) == "processing":
                preempted_batch_id = batch_id

        if active_case_id is not None or pending_rows:
            self._append_followup_to_staff_case_locked(
                case_id,
                merged_text=text,
                source_event_seq=seq,
                now_epoch=now_epoch,
                now_utc=now_utc,
            )
        return (
            case_id,
            preempted_batch_id,
            "explicit_human_followup" if active_case_id is not None else "explicit_human_request",
        )

    def _create_staff_case_locked(
        self,
        *,
        account_id: str,
        reader_id: str,
        summary: str,
        latest_message: str = "",
        source_batch_id: int | None = None,
        source_event_seq: int | None = None,
        case_kind: str = "staff_todo",
        now_val: float,
        now_utc: str,
    ) -> int:
        body = latest_message or summary
        cursor = self._conn.execute(
            """
            INSERT INTO staff_cases(
                account_id, reader_id, source_batch_id, source_event_seq,
                case_kind, status, summary, latest_message,
                created_at_epoch, created_at_utc, updated_at_epoch, updated_at_utc
            ) VALUES (?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, ?, ?)
            """,
            (
                account_id or "default",
                reader_id,
                source_batch_id,
                source_event_seq,
                _canonical_case_kind(case_kind),
                summary,
                body,
                now_val,
                now_utc,
                now_val,
                now_utc,
            ),
        )
        case_id = int(cursor.lastrowid)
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
            self._attach_batch_context_to_case_locked(
                case_id, source_batch_id, now_val, now_utc
            )
        if source_event_seq is not None:
            self._conn.execute(
                "UPDATE inbound_events SET staff_case_id = ? WHERE seq = ?",
                (case_id, source_event_seq),
            )
        return case_id

    def create_staff_case(
        self,
        *,
        account_id: str,
        reader_id: str,
        summary: str,
        latest_message: str = "",
        source_batch_id: int | None = None,
        source_event_seq: int | None = None,
        case_kind: str = "staff_todo",
        now_epoch: float | None = None,
        expected_maintenance_epoch: int | None = None,
        expected_batch_generation: int | None = None,
    ) -> StaffCaseSnapshot | None:
        """Create an open staff case, optionally only for a batch still awaiting triage."""
        with self._lock:
            if expected_maintenance_epoch is not None and self._maintenance_epoch != expected_maintenance_epoch:
                return None
            with self._conn:
                if expected_batch_generation is not None:
                    self._conn.execute("BEGIN IMMEDIATE")
                now_val = float(self._clock() if now_epoch is None else now_epoch)
                if expected_batch_generation is not None:
                    batch = self._conn.execute(
                        f"""SELECT mb.batch_id, mb.account_id, mb.reader_id, mb.last_received_at_epoch
                            FROM merge_batches AS mb
                            WHERE mb.batch_id = ? AND mb.account_id = ? AND mb.reader_id = ? AND mb.generation = ?
                              AND mb.staff_case_id IS NULL
                              AND ((mb.status = 'flushed' AND mb.route_stage = 'ready_for_triage')
                                   OR (mb.status = 'processing' AND mb.route_stage IN ('pending', 'supplement_timeout')))
                              AND NOT {_BATCH_HAS_COMPLETION_RECORD_SQL}
                              AND EXISTS (SELECT 1 FROM inbound_events WHERE seq = ? AND batch_id = mb.batch_id)
                              AND NOT EXISTS (
                                  SELECT 1 FROM batch_messages AS bm JOIN inbound_events AS ie ON ie.seq = bm.event_seq
                                  WHERE bm.batch_id = mb.batch_id AND (
                                      ie.staff_case_id IS NOT NULL OR ie.feedback_id IS NOT NULL
                                      OR ie.ignored_at_epoch IS NOT NULL OR ie.expires_at_epoch <= ?
                                  )
                              )""",
                        (source_batch_id, account_id or "default", reader_id, expected_batch_generation,
                         source_event_seq, now_val),
                    ).fetchone()
                    if batch is None or self._active_batch_has_confirmed_reply_locked(batch):
                        return None
                case_id = self._create_staff_case_locked(
                    account_id=account_id,
                    reader_id=reader_id,
                    summary=summary,
                    latest_message=latest_message,
                    source_batch_id=source_batch_id,
                    source_event_seq=source_event_seq,
                    case_kind=case_kind,
                    now_val=now_val,
                    now_utc=_utc_iso(now_val),
                )
            row = self._conn.execute("SELECT * FROM staff_cases WHERE case_id = ?", (case_id,)).fetchone()
            assert row is not None
            return self._row_to_case(row)

    def create_campus_case(
        self, *, account_id: str, reader_id: str, summary: str,
        latest_message: str = "", source_batch_id: int | None = None,
        source_event_seq: int | None = None, campus: str | None = None,
        needs_campus: bool = True, expected_generation: int | None = None,
        now_epoch: float | None = None,
    ) -> StaffCaseSnapshot | None:
        """Create and link a campus case only while its source is still available."""
        if campus not in (None, "sangpushan", "east_coast") or not reader_id:
            raise ValueError("invalid campus case")
        account_id = account_id or "default"
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            if source_batch_id is not None:
                batch = self._conn.execute(
                    "SELECT * FROM merge_batches WHERE batch_id = ?", (source_batch_id,)
                ).fetchone()
                if (
                    batch is None or batch["account_id"] != account_id or batch["reader_id"] != reader_id
                    or batch["status"] != "flushed" or batch["route_stage"] != "ready_for_triage"
                    or batch["staff_case_id"] is not None
                    or (expected_generation is not None and batch["generation"] != expected_generation)
                ):
                    return None
            if source_event_seq is not None:
                event = self._conn.execute(
                    "SELECT account_id, reader_id, batch_id, staff_case_id FROM inbound_events WHERE seq = ?",
                    (source_event_seq,),
                ).fetchone()
                if (
                    event is None or event["account_id"] != account_id or event["reader_id"] != reader_id
                    or event["staff_case_id"] is not None
                    or (source_batch_id is not None and event["batch_id"] != source_batch_id)
                ):
                    return None
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            case_id = self._create_staff_case_locked(
                account_id=account_id, reader_id=reader_id, summary=summary,
                latest_message=latest_message, source_batch_id=source_batch_id,
                source_event_seq=source_event_seq, now_val=now_val, now_utc=_utc_iso(now_val),
            )
            self._conn.execute(
                "UPDATE staff_cases SET campus = ?, needs_campus = ? WHERE case_id = ?",
                (campus, int(needs_campus), case_id),
            )
            row = self._conn.execute("SELECT * FROM staff_cases WHERE case_id = ?", (case_id,)).fetchone()
            return self._row_to_case(row)
