"""Batch dispatch operations for the SQLite support store."""

from __future__ import annotations

import json
import sqlite3
from typing import Any
from .filters import default_same_case_matcher
from .schema import (
    BatchSnapshot,
    FlushOutcome,
    default_same_case_adapter as _default_same_case_adapter,
    utc_iso as _utc_iso,
)
from .db_common import WECHAT_INTERACTION_WINDOW_SECONDS, _UNCOMMITTED_FLUSH_SQL


class BatchDispatch:
    def _case_messages_for_triage_locked(self, case_id: int, limit: int = 6) -> list[sqlite3.Row]:
        # Case-only staff entries can be private notes, even after reopening.
        return self._conn.execute(
            f"""
            SELECT m.sender_role, m.content, m.created_at_epoch, m.item_id
            FROM staff_case_messages m LEFT JOIN inbound_events ie ON ie.seq = m.event_seq
            WHERE m.case_id = ? AND m.sender_role = 'reader' AND ie.ignored_at_epoch IS NULL
            UNION ALL
            SELECT 'staff', content, created_at_epoch, reply_id
            FROM ({self._CONFIRMED_STAFF_REPLIES_SQL})
            WHERE case_id = ?
            ORDER BY created_at_epoch DESC, sender_role DESC, item_id DESC
            LIMIT ?
            """,
            (case_id, case_id, limit),
        ).fetchall()

    def _auto_close_replied_case_on_ack_locked(
        self,
        *,
        account_id: str,
        reader_id: str,
        ack_text: str,
        event_seq: int,
        now_epoch: float,
    ) -> int | None:
        """Close the current session's latest `replied` case on a reader acknowledgment."""
        row = self._session_human_case_locked(
            account_id, reader_id, event_seq, now_epoch=now_epoch, replied_only=True,
        )
        if row is None or (row["needs_campus"] and row["campus"] is None):
            return None
        case_id = int(row["case_id"])
        now_utc = _utc_iso(now_epoch)
        existing_note = str(row["resolution_note"] or "").strip()
        final_note = existing_note or "读者已确认收到回复，系统自动结案"
        cursor = self._conn.execute(
            """
            UPDATE staff_cases
            SET status = 'closed',
                closed_at_utc = ?,
                closed_by = 'auto:reader_ack',
                updated_at_epoch = ?,
                updated_at_utc = ?,
                resolution_note = ?
            WHERE case_id = ? AND case_kind <> 'emergency'
            """,
            (now_utc, now_epoch, now_utc, final_note, case_id),
        )
        if not cursor.rowcount:
            return None
        if ack_text.strip():
            self._conn.execute(
                """
                INSERT INTO staff_case_messages(
                    case_id, event_seq, sender_role, content, created_at_epoch, created_at_utc
                ) VALUES (?, ?, 'reader', ?, ?, ?)
                """,
                (case_id, event_seq, ack_text.strip(), now_epoch, now_utc),
            )
        return case_id

    def _compute_batch_route_locked(
        self,
        *,
        batch_id: int,
        account_id: str,
        reader_id: str,
        now_epoch: float,
    ) -> tuple[tuple[int, ...], str, str, int | None, str]:
        event_seqs, merged_text = self._ordered_batch_texts_locked(batch_id)
        if self.defer_case_routing_to_triage:
            return event_seqs, merged_text, "ready_for_triage", None, "deferred_to_triage"
        session_case = self._session_human_case_locked(
            account_id, reader_id, event_seqs[-1] if event_seqs else None, now_epoch=now_epoch,
        )
        session_case_id = session_case["case_id"] if session_case is not None else None
        case = self.get_latest_active_staff_case(
            account_id, reader_id, question=merged_text, session_case_id=session_case_id,
            closed_window_seconds=0, now_epoch=now_epoch,
        )
        if case is None:
            return event_seqs, merged_text, "ready_for_triage", None, "no_open_case"
        if case.get("awaiting_handoff_detail"):
            return event_seqs, merged_text, "staff_case_appended", int(case["case_id"]), "handoff_detail"
        if self._same_case_matcher is _default_same_case_adapter:
            is_same, reason = default_same_case_matcher(
                merged_text, case, now_epoch=now_epoch, continuation_window_seconds=0,
                rule_catalog=self._get_filter_rule_catalog(),
            )
            is_same = is_same and (case["case_id"] == session_case_id or case.get("matched_topic") or reason == "topic_overlap")
        else:
            is_same, reason = self._same_case_matcher(merged_text, case, now_epoch)
        if is_same:
            return event_seqs, merged_text, "staff_case_appended", int(case["case_id"]), reason
        return event_seqs, merged_text, "ready_for_triage", None, reason

    def _apply_flush_commit_locked(
        self,
        *,
        batch_id: int,
        event_seqs: tuple[int, ...],
        merged_text: str,
        route_stage: str,
        matched_case_id: int | None,
        now_epoch: float,
        expected_status: str,
        expected_generation: int | None = None,
    ) -> bool:
        now_utc = _utc_iso(now_epoch)
        where_clause = "WHERE batch_id = ? AND status = ?"
        params: list[Any] = [merged_text, now_epoch, route_stage, matched_case_id, batch_id, expected_status]
        if expected_generation is not None:
            where_clause += " AND generation = ?"
            params.append(expected_generation)

        cursor = self._conn.execute(
            f"""
            UPDATE merge_batches
            SET status = 'flushed',
                merged_text = ?,
                flushed_at_epoch = ?,
                route_stage = ?,
                staff_case_id = ?
            {where_clause}
            """,
            params,
        )
        if cursor.rowcount == 0:
            return False

        if matched_case_id is not None:
            first_detail = self._awaiting_handoff_detail_locked(matched_case_id)
            self._conn.execute(
                """
                UPDATE staff_cases
                SET status = 'open',
                    closed_at_utc = NULL,
                    closed_by = '',
                    resolution_note = '',
                    summary = CASE WHEN ? THEN ? ELSE summary END,
                    latest_message = ?,
                    updated_at_epoch = ?,
                    updated_at_utc = ?
                WHERE case_id = ?
                """,
                (first_detail, merged_text[:120], merged_text, now_epoch, now_utc, matched_case_id),
            )
            self._conn.execute(
                """
                INSERT INTO staff_case_messages(
                    case_id, batch_id, event_seq, sender_role, content, created_at_epoch, created_at_utc
                ) VALUES (?, ?, ?, 'reader', ?, ?, ?)
                """,
                (
                    matched_case_id,
                    batch_id,
                    event_seqs[-1] if event_seqs else None,
                    merged_text,
                    now_epoch,
                    now_utc,
                ),
            )
            self._conn.execute(
                "UPDATE inbound_events SET staff_case_id = ? WHERE batch_id = ?",
                (matched_case_id, batch_id),
            )
            self._attach_batch_context_to_case_locked(
                matched_case_id, batch_id, now_epoch, now_utc
            )
        return True

    def _flush_batch_locked(self, batch_id: int, *, now_epoch: float) -> FlushOutcome | None:
        batch_row = self._conn.execute(
            "SELECT * FROM merge_batches WHERE batch_id = ?", (batch_id,)
        ).fetchone()
        if batch_row is None or batch_row["status"] != "open":
            return None

        event_seqs, merged_text, route_stage, matched_case_id, same_case_reason = (
            self._compute_batch_route_locked(
                batch_id=batch_id,
                account_id=str(batch_row["account_id"]),
                reader_id=str(batch_row["reader_id"]),
                now_epoch=now_epoch,
            )
        )
        with self._conn:
            committed = self._apply_flush_commit_locked(
                batch_id=batch_id,
                event_seqs=event_seqs,
                merged_text=merged_text,
                route_stage=route_stage,
                matched_case_id=matched_case_id,
                now_epoch=now_epoch,
                expected_status="open",
            )
        if not committed:
            return None
        updated_batch = self.get_batch(batch_id)
        assert updated_batch is not None
        return FlushOutcome(
            batch=updated_batch,
            event_seqs=event_seqs,
            route_stage=route_stage,
            staff_case_id=matched_case_id,
            same_case_reason=same_case_reason,
        )

    def wait_for_supplement(self, batch: BatchSnapshot) -> None:
        """Park this generation without holding a worker or losing its deadline on restart."""
        with self._lock, self._conn:
            if batch.maintenance_epoch != self._maintenance_epoch:
                return
            self._conn.execute(
                """UPDATE merge_batches SET route_stage = 'waiting_supplement', flush_at_epoch = ?
                   WHERE batch_id = ? AND status = 'processing' AND generation = ?""",
                (self.now() + 30, batch.batch_id, batch.generation),
            )

    def resume_due_supplements(
        self, limit: int, *, excluded: tuple[int, ...], blocked_readers: tuple[tuple[str, str], ...],
    ) -> tuple[list[BatchSnapshot], float | None]:
        """Claim up to limit eligible timeouts and return the next eligible wait deadline."""
        placeholders = ", ".join("?" for _ in excluded)
        reader_filter = """
            AND (account_id, reader_id) NOT IN (
                SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]') FROM json_each(?)
            )
        """ if blocked_readers else ""
        reader_params = (json.dumps(blocked_readers),) if blocked_readers else ()
        with self._lock, self._conn:
            rows = self._conn.execute(
                f"""SELECT * FROM merge_batches WHERE status = 'processing'
                       AND route_stage IN ('waiting_supplement', 'supplement_timeout')
                       AND batch_id NOT IN ({placeholders}) {reader_filter}
                    ORDER BY route_stage = 'waiting_supplement', flush_at_epoch, batch_id LIMIT ?""",
                (*excluded, *reader_params, limit),
            ).fetchall()
            now = self.now()
            due = []
            for row in rows:
                if row["route_stage"] == "waiting_supplement":
                    if row["flush_at_epoch"] > now:
                        return due, row["flush_at_epoch"]
                    row = self._conn.execute(
                        """UPDATE merge_batches SET route_stage = 'supplement_timeout'
                           WHERE batch_id = ? AND status = 'processing' AND route_stage = 'waiting_supplement'
                             AND flush_at_epoch <= ? RETURNING *""",
                        (row["batch_id"], now),
                    ).fetchone()
                    if row is None:
                        continue
                due.append(self._row_to_batch(row))
            return due, None

    def prepare_immediate_generation(
        self, batch_id: int, expected_generation: int, *, now_epoch: float | None = None
    ) -> FlushOutcome | None:
        """Compute current merged text and staff-case route without closing the processing batch."""
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            batch_row = self._conn.execute(
                "SELECT * FROM merge_batches WHERE batch_id = ?", (batch_id,)
            ).fetchone()
            if (
                batch_row is None
                or batch_row["status"] != "processing"
                or int(batch_row["generation"]) != expected_generation
            ):
                return None
            event_seqs, merged_text, route_stage, matched_case_id, same_case_reason = (
                self._compute_batch_route_locked(
                    batch_id=batch_id,
                    account_id=str(batch_row["account_id"]),
                    reader_id=str(batch_row["reader_id"]),
                    now_epoch=now_val,
                )
            )
            snapshot = self._row_to_batch(batch_row)
            return FlushOutcome(
                batch=snapshot,
                event_seqs=event_seqs,
                route_stage=route_stage,
                staff_case_id=matched_case_id,
                same_case_reason=same_case_reason,
            )

    def commit_batch_generation(
        self,
        batch_id: int,
        expected_generation: int,
        *,
        route_stage: str,
        staff_case_id: int | None = None,
        same_case_reason: str = "",
        now_epoch: float | None = None,
    ) -> tuple[FlushOutcome | None, BatchSnapshot | None]:
        """Atomically commit a processing batch iff its generation was not preempted."""
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            batch_row = self._conn.execute(
                "SELECT * FROM merge_batches WHERE batch_id = ?", (batch_id,)
            ).fetchone()
            if (
                batch_row is None
                or batch_row["status"] != "processing"
                or int(batch_row["generation"]) != expected_generation
            ):
                return None, None

            event_seqs, merged_text = self._ordered_batch_texts_locked(batch_id)
            account_id = str(batch_row["account_id"])
            reader_id = str(batch_row["reader_id"])
            promoted_snapshot: BatchSnapshot | None = None

            with self._conn:
                committed = self._apply_flush_commit_locked(
                    batch_id=batch_id,
                    event_seqs=event_seqs,
                    merged_text=merged_text,
                    route_stage=route_stage,
                    matched_case_id=staff_case_id,
                    now_epoch=now_val,
                    expected_status="processing",
                    expected_generation=expected_generation,
                )
                if not committed:
                    return None, None

                queued_row = self._conn.execute(
                    """
                    SELECT batch_id FROM merge_batches
                    WHERE account_id = ? AND reader_id = ? AND status = 'queued'
                      AND NOT EXISTS (
                          SELECT 1 FROM merge_batches AS active
                          WHERE active.account_id = ? AND active.reader_id = ?
                            AND active.status IN ('open', 'processing')
                      )
                    ORDER BY batch_id ASC
                    LIMIT 1
                    """,
                    (account_id, reader_id, account_id, reader_id),
                ).fetchone()
                if queued_row is not None:
                    queued_id = int(queued_row["batch_id"])
                    self._conn.execute(
                        """
                        UPDATE merge_batches
                        SET status = 'processing',
                            generation = 1,
                            preempt_count = 0,
                            preempt_locked = 0,
                            max_deadline_epoch = ?,
                            flush_at_epoch = ?
                        WHERE batch_id = ? AND status = 'queued'
                        """,
                        (now_val + self.max_wait_seconds, now_val, queued_id),
                    )
                    promoted_snapshot = self.get_batch(queued_id)

            updated_batch = self.get_batch(batch_id)
            assert updated_batch is not None
            return (
                FlushOutcome(
                    batch=updated_batch,
                    event_seqs=event_seqs,
                    route_stage=route_stage,
                    staff_case_id=staff_case_id,
                    same_case_reason=same_case_reason,
                ),
                promoted_snapshot,
            )

    def _flush_recovery_cutoff(self, now_epoch: float, max_age_seconds: float) -> float:
        window = max(0.0, float(max_age_seconds))
        return now_epoch - (min(window, self.retention_seconds) if self.retention_seconds > 0 else window)

    def recover_uncommitted_flushed_batches(
        self,
        *,
        max_age_seconds: float | None = WECHAT_INTERACTION_WINDOW_SECONDS,
        now_epoch: float | None = None,
        through: BatchSnapshot | None = None,
        limit: int = -1,
    ) -> list[FlushOutcome]:
        """Return recent flushed batches awaiting triage, optionally through a reader's given batch."""
        with self._lock:
            sql = f"SELECT mb.* FROM merge_batches AS mb WHERE {_UNCOMMITTED_FLUSH_SQL}"
            params: list[Any] = []
            if through is not None:
                sql += " AND mb.account_id = ? AND mb.reader_id = ? AND mb.batch_id <= ?"
                params.extend((through.account_id, through.reader_id, through.batch_id))
            if max_age_seconds is not None:
                now_val = float(self._clock() if now_epoch is None else now_epoch)
                sql += " AND COALESCE(mb.flushed_at_epoch, mb.last_received_at_epoch) >= ?"
                params.append(self._flush_recovery_cutoff(now_val, max_age_seconds))
            sql += " ORDER BY mb.batch_id ASC LIMIT ?"
            params.append(limit)
            rows = self._conn.execute(sql, params).fetchall()
            outcomes: list[FlushOutcome] = []
            for row in rows:
                batch = self._row_to_batch(row)
                event_seqs, _ = self._ordered_batch_texts_locked(batch.batch_id)
                outcomes.append(
                    FlushOutcome(
                        batch=batch,
                        event_seqs=event_seqs,
                        route_stage=batch.route_stage,
                        staff_case_id=batch.staff_case_id,
                        same_case_reason="recovered_uncommitted_flush",
                    )
                )
            return outcomes

    def finish_debounce_dispatch(self, batch: BatchSnapshot, expected_epoch: int) -> None:
        """Settle a completed dispatch whose hook did not write a case or triage audit."""
        with self._lock, self._conn:
            if self._maintenance_epoch == expected_epoch:
                self._conn.execute(
                    f"""UPDATE merge_batches AS mb SET route_stage = 'triage_dispatched'
                        WHERE batch_id = ? AND generation = ? AND {_UNCOMMITTED_FLUSH_SQL}""",
                    (batch.batch_id, batch.generation),
                )

    def flush_batch(self, batch_id: int, *, now_epoch: float | None = None) -> FlushOutcome | None:
        """Flush a single open batch immediately regardless of deadline."""
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            return self._flush_batch_locked(batch_id, now_epoch=now_val)

    def _open_dispatch_filter(self, blocked_readers: tuple[tuple[str, str], ...]) -> tuple[str, list[Any]]:
        sql = f"""
            AND NOT EXISTS (
                SELECT 1 FROM merge_batches AS mb
                WHERE mb.account_id = candidate.account_id AND mb.reader_id = candidate.reader_id
                  AND mb.batch_id < candidate.batch_id AND {_UNCOMMITTED_FLUSH_SQL}
                  AND COALESCE(mb.flushed_at_epoch, mb.last_received_at_epoch) >= ?
            )
        """
        params: list[Any] = [self._flush_recovery_cutoff(self.now(), WECHAT_INTERACTION_WINDOW_SECONDS)]
        if blocked_readers:
            sql += " AND (account_id, reader_id) NOT IN (VALUES " + ", ".join(["(?, ?)"] * len(blocked_readers)) + ")"
            params.extend(value for reader in blocked_readers for value in reader)
        return sql, params

    def flush_due_batches(
        self, *, now_epoch: float | None = None, limit: int | None = None,
        blocked_readers: tuple[tuple[str, str], ...] | None = None,
    ) -> list[FlushOutcome]:
        """Flush due batches. A dispatch caller also excludes readers with earlier unfinished work."""
        with self._lock:
            if limit is not None and int(limit) <= 0:
                return []
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            sql = "SELECT batch_id FROM merge_batches AS candidate WHERE status = 'open' AND flush_at_epoch <= ?"
            params: list[Any] = [now_val]
            if blocked_readers is not None:
                condition, blocked_params = self._open_dispatch_filter(blocked_readers)
                sql += condition
                params.extend(blocked_params)
            sql += " ORDER BY flush_at_epoch ASC, batch_id ASC"
            if limit is not None:
                sql += " LIMIT ?"
                params.append(int(limit))
            due_rows = self._conn.execute(sql, params).fetchall()
            outcomes: list[FlushOutcome] = []
            for row in due_rows:
                outcome = self._flush_batch_locked(int(row["batch_id"]), now_epoch=now_val)
                if outcome is not None:
                    outcomes.append(outcome)
            return outcomes

    def due_open_readers(self, cutoff: float, readers: tuple[tuple[str, str], ...]) -> set[tuple[str, str]]:
        with self._lock:
            placeholders = ", ".join("(?, ?)" for _ in readers)
            rows = self._conn.execute(
                "SELECT account_id, reader_id FROM merge_batches WHERE status = 'open' AND flush_at_epoch <= ? "
                f"AND (account_id, reader_id) IN (VALUES {placeholders})",
                (cutoff, *(value for reader in readers for value in reader)),
            )
            return {(row["account_id"], row["reader_id"]) for row in rows}

    def next_open_deadline(self) -> float | None:
        """Return the earliest eligible open batch deadline, or None."""
        return self._next_eligible_open_deadline(())

    def _next_eligible_open_deadline(self, blocked_readers: tuple[tuple[str, str], ...]) -> float | None:
        with self._lock:
            condition, params = self._open_dispatch_filter(blocked_readers)
            row = self._conn.execute(
                "SELECT MIN(flush_at_epoch) FROM merge_batches AS candidate WHERE status = 'open'" + condition,
                params,
            ).fetchone()
            return row[0]

    def get_batch(self, batch_id: int) -> BatchSnapshot | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM merge_batches WHERE batch_id = ?", (batch_id,)
            ).fetchone()
            return self._row_to_batch(row) if row is not None else None

    def list_batches(self, *, limit: int = 20, status: str | None = None) -> list[dict[str, Any]]:
        bounded = max(1, min(limit, 200))
        where_sql = "WHERE status = ?" if status else ""
        params: tuple[Any, ...] = (status, bounded) if status else (bounded,)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM merge_batches {where_sql} ORDER BY batch_id DESC LIMIT ?",
                params,
            ).fetchall()
            return [self._row_to_batch(row).to_dict() for row in rows]
