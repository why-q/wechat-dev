"""Reader feedback persistence and conversion."""

from __future__ import annotations

import sqlite3
from typing import Any, Sequence
from .schema import utc_iso as _utc_iso
from .db_inbox_sql import _BATCH_HAS_COMPLETION_RECORD_SQL


class ReaderFeedback:
    def list_feedbacks(self, *, limit: int = 20) -> list[dict[str, Any]]:
        bounded = max(1, min(limit, 200))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT feedback_id, account_id, reader_id, event_seq, created_at_utc, content, status, staff_note
                FROM feedback_records
                ORDER BY feedback_id DESC
                LIMIT ?
                """,
                (bounded,),
            ).fetchall()
            return [dict(row) for row in rows]

    def _upsert_triage_feedback_locked(
        self,
        *,
        run_id: int,
        expected_route: str,
        note: str = "",
        operator_username: str = "",
        now_val: float,
        now_utc: str,
        preserve_existing_note: bool = False,
    ) -> dict[str, Any] | None:
        clean_route = str(expected_route or "").strip()
        if not clean_route:
            raise ValueError("expected_route is required")
        clean_note = str(note or "").strip()[:500]
        clean_op = str(operator_username or "").strip()[:64]
        run_row = self._conn.execute(
            "SELECT learned_rule_id FROM triage_runs WHERE run_id = ?",
            (int(run_id),),
        ).fetchone()
        if run_row is None:
            return None
        if preserve_existing_note and not clean_note:
            existing_fb = self._conn.execute(
                "SELECT note FROM triage_feedback WHERE run_id = ?",
                (int(run_id),),
            ).fetchone()
            if existing_fb is not None and existing_fb["note"]:
                clean_note = str(existing_fb["note"]).strip()[:500]
        revoked_rule_id: int | None = None
        raw_rule_id = run_row["learned_rule_id"]
        self._conn.execute(
            """
            INSERT INTO triage_feedback(
                run_id, expected_route, note, operator_username,
                created_at_epoch, created_at_utc, updated_at_epoch, updated_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(run_id) DO UPDATE SET
                expected_route = excluded.expected_route,
                note = excluded.note,
                operator_username = excluded.operator_username,
                updated_at_epoch = excluded.updated_at_epoch,
                updated_at_utc = excluded.updated_at_utc
            """,
            (
                int(run_id),
                clean_route,
                clean_note,
                clean_op,
                now_val,
                now_utc,
                now_val,
                now_utc,
            ),
        )
        if clean_route != "ok" and raw_rule_id is not None:
            cur = self._conn.execute(
                """
                UPDATE learned_routing_rules
                SET status = 'revoked',
                    updated_at_epoch = ?,
                    updated_at_utc = ?,
                    updated_by = ?,
                    revoke_reason = ?
                WHERE rule_id = ? AND status IN ('active', 'candidate')
                """,
                (
                    now_val,
                    now_utc,
                    clean_op or "system:triage_feedback",
                    f"triage_feedback:{clean_route}",
                    int(raw_rule_id),
                ),
            )
            if int(cur.rowcount or 0) > 0:
                revoked_rule_id = int(raw_rule_id)
        return {
            "run_id": int(run_id),
            "expected_route": clean_route,
            "note": clean_note,
            "operator_username": clean_op,
            "updated_at_utc": now_utc,
            "revoked_rule_id": revoked_rule_id,
        }

    def upsert_triage_feedback(
        self,
        *,
        run_id: int,
        expected_route: str,
        note: str = "",
        operator_username: str = "",
        now_epoch: float | None = None,
    ) -> dict[str, Any] | None:
        """Record or update admin misroute feedback for a triage run."""
        clean_route = str(expected_route or "").strip()
        if not clean_route:
            raise ValueError("expected_route is required")
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            now_utc = _utc_iso(now_val)
            with self._conn:
                return self._upsert_triage_feedback_locked(
                    run_id=run_id,
                    expected_route=clean_route,
                    note=note,
                    operator_username=operator_username,
                    now_val=now_val,
                    now_utc=now_utc,
                )

    def _create_feedback_record_locked(
        self,
        *,
        account_id: str,
        reader_id: str,
        content: str,
        event_seq: int | None = None,
        event_seqs: Sequence[int] | None = None,
        now_epoch: float,
        now_utc: str,
    ) -> int:
        clean_content = str(content or "").strip()
        if not clean_content:
            raise ValueError("feedback content is required")
        target_seqs: list[int] = []
        if event_seq is not None:
            target_seqs.append(int(event_seq))
        if event_seqs:
            for seq_item in event_seqs:
                val = int(seq_item)
                if val not in target_seqs:
                    target_seqs.append(val)
        primary_seq = target_seqs[0] if target_seqs else None
        existing_fb_id: int | None = None
        if target_seqs:
            ph = ",".join("?" for _ in target_seqs)
            row = self._conn.execute(
                f"""
                SELECT feedback_id
                FROM inbound_events
                WHERE seq IN ({ph}) AND feedback_id IS NOT NULL
                ORDER BY seq ASC
                LIMIT 1
                """,
                target_seqs,
            ).fetchone()
            if row is not None and row["feedback_id"] is not None:
                existing_fb_id = int(row["feedback_id"])
        if existing_fb_id is None:
            fb_cursor = self._conn.execute(
                """
                INSERT INTO feedback_records(
                    account_id, reader_id, event_seq, created_at_epoch, created_at_utc, content
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (account_id or "default", reader_id, primary_seq, now_epoch, now_utc, clean_content),
            )
            feedback_id = int(fb_cursor.lastrowid)
        else:
            feedback_id = existing_fb_id
        if target_seqs:
            ph = ",".join("?" for _ in target_seqs)
            self._conn.execute(
                f"UPDATE inbound_events SET feedback_id = ? WHERE seq IN ({ph})",
                (feedback_id, *target_seqs),
            )
        return feedback_id

    def create_feedback_record(
        self,
        *,
        account_id: str,
        reader_id: str,
        content: str,
        event_seq: int | None = None,
        event_seqs: Sequence[int] | None = None,
        now_epoch: float | None = None,
    ) -> int:
        """Persist a feedback record and idempotently bind `inbound_events.feedback_id`."""
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            now_utc = _utc_iso(now_val)
            with self._conn:
                return self._create_feedback_record_locked(
                    account_id=account_id, reader_id=reader_id, content=content,
                    event_seq=event_seq, event_seqs=event_seqs,
                    now_epoch=now_val, now_utc=now_utc,
                )

    def _detach_event_from_batch_locked(
        self, *, seq: int, batch_id: int | None, now_epoch: float, ignored: bool = False,
    ) -> dict[str, Any] | None:
        if batch_id is None:
            return None
        batch = self._conn.execute(
            f"""SELECT status, route_stage, generation FROM merge_batches AS mb
                WHERE batch_id = ? AND staff_case_id IS NULL
                  AND (NOT ? OR NOT {_BATCH_HAS_COMPLETION_RECORD_SQL})""",
            (int(batch_id), ignored),
        ).fetchone()
        if batch is None:
            return None
        status = str(batch["status"])
        route_stage = str(batch["route_stage"] or "")
        if status not in {"open", "processing", "queued"} and not (
            status == "flushed" and route_stage in {"pending", "ready_for_triage"}
        ):
            return None
        cursor = self._conn.execute(
            "DELETE FROM batch_messages WHERE batch_id = ? AND event_seq = ?",
            (int(batch_id), int(seq)),
        )
        if cursor.rowcount != 1:
            return None
        self._conn.execute("UPDATE inbound_events SET batch_id = NULL WHERE seq = ?", (int(seq),))
        event_seqs, merged_text = self._ordered_batch_texts_locked(int(batch_id))
        generation = int(batch["generation"]) + 1
        if not event_seqs:
            self._conn.execute(
                """UPDATE merge_batches
                   SET status = 'flushed', message_count = 0, merged_text = '',
                       flushed_at_epoch = ?, route_stage = ?, staff_case_id = NULL,
                       generation = ?, preempt_locked = 0
                   WHERE batch_id = ?""",
                (now_epoch, "ignored_only" if ignored else "feedback_only", generation, int(batch_id)),
            )
            return {"batch_id": int(batch_id), "status": "flushed", "generation": generation}

        times = self._conn.execute(
            "SELECT MIN(received_at_epoch), MAX(received_at_epoch) FROM batch_messages WHERE batch_id = ?",
            (int(batch_id),),
        ).fetchone()
        first_received = float(times[0])
        last_received = float(times[1])
        next_status = status
        flushed_at: float | None = None
        next_route = route_stage or "pending"
        if status == "flushed":
            next_status = "open" if self.merge_enabled else "processing"
            next_route = "pending"
        if next_status == "open":
            quiet_deadline = last_received + self.quiet_seconds
            max_deadline = first_received + self.max_wait_seconds
            flush_at = now_epoch if status == "flushed" else min(quiet_deadline, max_deadline)
        else:
            quiet_deadline = float(self._clock()) + self.quiet_seconds
            max_deadline = first_received + self.max_wait_seconds
            flush_at = min(quiet_deadline, max_deadline)
        # A newer batch may already own the reader's active slot. Keep retries separate.
        self._conn.execute(
            """UPDATE merge_batches
               SET status = ?, first_received_at_epoch = ?, last_received_at_epoch = ?,
                   quiet_deadline_epoch = ?, max_deadline_epoch = ?, flush_at_epoch = ?,
                   message_count = ?, merged_text = ?, flushed_at_epoch = ?, route_stage = ?,
                   staff_case_id = NULL, generation = ?, preempt_locked = (preempt_locked OR status = 'flushed')
               WHERE batch_id = ?""",
            (next_status, first_received, last_received, quiet_deadline, max_deadline, flush_at,
             len(event_seqs), merged_text, flushed_at, next_route, generation, int(batch_id)),
        )
        return {"batch_id": int(batch_id), "status": next_status, "generation": generation}

    def _finish_inbox_group_batch_locked(
        self, batch_id: int, *, now_epoch: float, ignored: bool,
    ) -> dict[str, Any] | None:
        # Restoring ignored events must not revive a previously pending automatic reply.
        self._conn.execute(
            """UPDATE outbound_replies AS o SET status = 'cancelled', errmsg = 'stale_reply_context'
               WHERE o.status = 'pending' AND o.outbox_run_id IN (
                   SELECT run_id FROM triage_runs WHERE batch_id = ?)
                 AND (o.account_id, o.reader_id) = (
                     SELECT account_id, reader_id FROM merge_batches WHERE batch_id = ?)""",
            (batch_id, batch_id),
        )
        batch = self._conn.execute(
            f"""SELECT generation FROM merge_batches AS mb WHERE batch_id = ? AND (
                status IN ('open', 'processing', 'queued') OR (
                    status = 'flushed' AND route_stage IN ('pending', 'ready_for_triage')
                    AND (NOT ? OR NOT {_BATCH_HAS_COMPLETION_RECORD_SQL})))""",
            (batch_id, ignored),
        ).fetchone()
        if batch is None:
            return None
        generation = int(batch["generation"]) + 1
        self._conn.execute(
            """UPDATE merge_batches
               SET status = 'flushed', flushed_at_epoch = COALESCE(flushed_at_epoch, ?),
                   route_stage = ?, generation = ?, preempt_locked = 0
               WHERE batch_id = ?""",
            (now_epoch, "ignored_only" if ignored else "feedback_only", generation, batch_id),
        )
        return {"batch_id": batch_id, "status": "flushed", "generation": generation}

    def convert_inbound_event_to_feedback(
        self,
        seq: int,
        *,
        batch_seqs: tuple[int, ...] | None = None,
        operator_username: str = "",
        now_epoch: float | None = None,
        receipt_text: str | None = None,
        expected_maintenance_epoch: int | None = None,
    ) -> dict[str, Any] | None:
        """Convert an inbound text event or group to one feedback record and optional receipt."""
        with self._lock:
            if expected_maintenance_epoch is not None and self._maintenance_epoch != expected_maintenance_epoch:
                return None
            with self._conn:
                self._conn.execute("BEGIN IMMEDIATE")
                now_val = float(self._clock() if now_epoch is None else now_epoch)
                if not self._inbox_group_matches_locked(seq, batch_seqs, now_epoch=now_val):
                    return None
                seqs = batch_seqs or (int(seq),)
                ph = ",".join("?" for _ in seqs)
                rows = self._conn.execute(
                    f"""SELECT seq, account_id, reader_id, content, filter_category, feedback_id, batch_id
                        FROM inbound_events
                        WHERE seq IN ({ph}) AND reader_id <> ''
                          AND LOWER(msg_type) = 'text' AND event = ''
                        ORDER BY seq""",
                    seqs,
                ).fetchall()
                if len(rows) != len(seqs):
                    return None
                row = rows[-1]
                contents = []
                linked_case_id = None
                for member in rows:
                    case_ids = self._event_case_ids_locked(int(member["seq"]))
                    if (case_ids is None or (case_ids and member["feedback_id"] is None)
                            or member["feedback_id"] != row["feedback_id"]):
                        return None
                    if batch_seqs is not None and case_ids:
                        if len(case_ids) != 1 or linked_case_id not in (None, case_ids[0]):
                            return None
                        linked_case_id = case_ids[0]
                    content = str(member["content"] or "").strip()
                    if str(member["filter_category"] or "").strip().lower() == "gray_enroll" or not content:
                        return None
                    contents.append(content)
                now_utc = _utc_iso(now_val)
                already_existed = row["feedback_id"] is not None
                if already_existed:
                    feedback_id = int(row["feedback_id"])
                    if batch_seqs is not None and self._conn.execute(
                        """SELECT 1 FROM feedback_records WHERE feedback_id = ? AND account_id = ? AND reader_id = ?""",
                        (feedback_id, row["account_id"], row["reader_id"]),
                    ).fetchone() is None:
                        return None
                else:
                    feedback_id = self._create_feedback_record_locked(
                        account_id=str(row["account_id"] or "default"),
                        reader_id=str(row["reader_id"]), content="\n".join(contents), event_seq=int(seq),
                        event_seqs=batch_seqs, now_epoch=now_val, now_utc=now_utc,
                    )
                self._conn.execute(
                    f"UPDATE inbound_events SET ignored_at_epoch = NULL, ignored_by = '' WHERE seq IN ({ph})",
                    seqs,
                )
                if batch_seqs is None:
                    batch = self._detach_event_from_batch_locked(
                        seq=int(seq), batch_id=int(row["batch_id"]) if row["batch_id"] is not None else None,
                        now_epoch=now_val,
                    )
                elif linked_case_id is not None:
                    batch = None
                else:
                    batch = self._finish_inbox_group_batch_locked(
                        row["batch_id"], now_epoch=now_val, ignored=False,
                    )
                receipt_reply_id: int | None = None
                receipt_status: str | None = None
                clean_receipt = str(receipt_text or "").strip()
                if clean_receipt:
                    existing = self._conn.execute(
                        """SELECT o.reply_id, o.status FROM outbound_replies AS o
                           WHERE o.trigger_kind = 'staff_feedback_receipt'
                             AND o.account_id = ? AND o.reader_id = ?
                             AND (o.trigger_ref_id = ? OR EXISTS (
                                 SELECT 1 FROM feedback_records AS f
                                 WHERE f.feedback_id = ? AND f.account_id = o.account_id AND f.reader_id = o.reader_id
                                   AND (f.event_seq = o.trigger_ref_id OR EXISTS (
                                       SELECT 1 FROM inbound_events AS source
                                       WHERE source.seq = o.trigger_ref_id AND source.feedback_id = f.feedback_id
                                         AND source.account_id = f.account_id AND source.reader_id = f.reader_id))))
                           ORDER BY o.reply_id LIMIT 1""",
                        (str(row["account_id"] or "default"), str(row["reader_id"]), int(seq), feedback_id),
                    ).fetchone()
                    if existing is None:
                        cursor = self._conn.execute(
                            """INSERT INTO outbound_replies(
                                   account_id, reader_id, trigger_kind, trigger_ref_id, content,
                                   delivery_mode, status, operator_username, created_at_epoch, created_at_utc,
                                   outbox_event_seq, outbox_epoch
                               ) VALUES (?, ?, 'staff_feedback_receipt', ?, ?, 'direct_https', 'pending', ?, ?, ?, ?, ?)""",
                            (str(row["account_id"] or "default"), str(row["reader_id"]), int(seq),
                             clean_receipt, str(operator_username or "").strip(), now_val, now_utc,
                             int(seq), self._maintenance_epoch),
                        )
                        receipt_reply_id = int(cursor.lastrowid)
                        receipt_status = "pending"
                    else:
                        receipt_reply_id = int(existing["reply_id"])
                        receipt_status = str(existing["status"])
                result = {
                    "seq": int(seq), "feedback_id": feedback_id, "already_existed": already_existed,
                    "receipt_reply_id": receipt_reply_id, "receipt_status": receipt_status,
                }
                if batch is not None:
                    result.update(batch)
                return result

    def get_feedback_receipt_reply(self, reply_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """SELECT reply_id, account_id, reader_id, trigger_ref_id, content, status,
                          operator_username, outbox_event_seq, outbox_epoch
                   FROM outbound_replies
                   WHERE reply_id = ? AND trigger_kind = 'staff_feedback_receipt'""",
                (int(reply_id),),
            ).fetchone()
            return dict(row) if row is not None else None

    def claim_feedback_receipt(self, reply_id: int, expected_epoch: int) -> dict[str, Any] | None:
        with self._lock, self._conn:
            if self._maintenance_epoch != expected_epoch:
                return None
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                """SELECT o.reply_id, o.account_id, o.reader_id, o.trigger_ref_id, o.content,
                          o.operator_username, o.outbox_event_seq, e.feedback_id
                   FROM outbound_replies AS o
                   JOIN inbound_events AS e ON e.seq = o.outbox_event_seq
                   WHERE o.reply_id = ? AND o.trigger_kind = 'staff_feedback_receipt'
                     AND o.status = 'pending' AND o.outbox_epoch = ?
                     AND e.account_id = o.account_id AND e.reader_id = o.reader_id
                     AND e.feedback_id IS NOT NULL""",
                (int(reply_id), expected_epoch),
            ).fetchone()
            if row is None:
                return None
            now = self._clock()
            quota = self._reader_reply_quota_locked(str(row["account_id"]), str(row["reader_id"]), now_epoch=now)
            if not quota["can_reply"]:
                self._conn.execute(
                    "UPDATE outbound_replies SET status = 'failed', errmsg = ? WHERE reply_id = ? AND status = 'pending'",
                    (str(quota["blocked_reason"] or "reply_quota_blocked"), int(reply_id)),
                )
                return {**dict(row), "status": "failed", "errmsg": str(quota["blocked_reason"] or "reply_quota_blocked")}
            cursor = self._conn.execute(
                "UPDATE outbound_replies SET status = 'sending', created_at_epoch = ?, created_at_utc = ? "
                "WHERE reply_id = ? AND status = 'pending' AND outbox_epoch = ?",
                (now, _utc_iso(now), int(reply_id), expected_epoch),
            )
            return {**dict(row), "status": "sending"} if cursor.rowcount == 1 else None

    def _current_triage_batch_locked(self, run_id: int) -> sqlite3.Row | None:
        # A new inbound message can reuse the batch ID before the reply is claimed.
        return self._conn.execute(
            """SELECT mb.batch_id, mb.account_id, mb.reader_id, mb.merged_text,
                      mb.staff_case_id, tr.staff_case_id AS run_case_id
               FROM triage_runs AS tr
               JOIN merge_batches AS mb USING (batch_id, generation, account_id, reader_id)
               WHERE tr.run_id = ?""",
            (int(run_id),),
        ).fetchone()

    def convert_triage_run_to_feedback(
        self,
        run_id: int,
        *,
        operator_username: str = "",
        now_epoch: float | None = None,
    ) -> dict[str, Any] | None:
        """Convert a triage run into a `feedback_records` entry and record `triage_feedback`."""
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            batch_row = self._current_triage_batch_locked(run_id)
            if batch_row is None:
                return None
            bid = batch_row["batch_id"]
            account_id = str(batch_row["account_id"] or "default")
            reader_id = str(batch_row["reader_id"] or "").strip()
            merged_text = str(batch_row["merged_text"] or "").strip()
            if not reader_id or not merged_text:
                return None

            seq_rows = self._conn.execute(
                """
                SELECT seq, feedback_id FROM inbound_events WHERE batch_id = ?
                UNION
                SELECT bm.event_seq AS seq, ie.feedback_id
                FROM batch_messages AS bm
                LEFT JOIN inbound_events AS ie ON ie.seq = bm.event_seq
                WHERE bm.batch_id = ?
                ORDER BY seq ASC
                """,
                (bid, bid),
            ).fetchall()
            target_seqs = [int(r["seq"]) for r in seq_rows if r["seq"] is not None]
            source_seq = target_seqs[0] if target_seqs else None
            existing_fb = next(
                (int(r["feedback_id"]) for r in seq_rows if r["feedback_id"] is not None),
                None,
            )

            now_val = float(self._clock() if now_epoch is None else now_epoch)
            now_utc = _utc_iso(now_val)
            already_existed = existing_fb is not None
            if existing_fb is not None:
                feedback_id = existing_fb
            else:
                fb_cursor = self._conn.execute(
                    """
                    INSERT INTO feedback_records(
                        account_id, reader_id, event_seq, created_at_epoch, created_at_utc, content
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (account_id, reader_id, source_seq, now_val, now_utc, merged_text),
                )
                feedback_id = int(fb_cursor.lastrowid)
            if target_seqs:
                ph = ",".join("?" for _ in target_seqs)
                self._conn.execute(
                    f"""
                    UPDATE inbound_events
                    SET feedback_id = ?, ignored_at_epoch = NULL, ignored_by = ''
                    WHERE seq IN ({ph})
                    """,
                    (feedback_id, *target_seqs),
                )
            fb_res = self._upsert_triage_feedback_locked(
                run_id=int(run_id),
                expected_route="feedback",
                note="",
                operator_username=operator_username,
                now_val=now_val,
                now_utc=now_utc,
                preserve_existing_note=True,
            )
            return {
                "run_id": int(run_id),
                "batch_id": bid,
                "source_seq": source_seq,
                "feedback_id": feedback_id,
                "already_existed": already_existed,
                "revoked_rule_id": fb_res.get("revoked_rule_id") if fb_res else None,
            }
