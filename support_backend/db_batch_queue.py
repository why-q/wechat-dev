"""Batch queue operations for the SQLite support store."""

from __future__ import annotations

import sqlite3
from .db_common import _SUPERSEDABLE_REPLY_TRIGGER_KINDS_SQL
from .db_inbox_sql import _INBOX_SESSION_SECONDS


class BatchQueue:
    def _append_batch_message_locked(
        self,
        *,
        batch_id: int,
        seq: int,
        now_epoch: float,
        text_content: str,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO batch_messages(batch_id, event_seq, received_at_epoch, text_content)
            VALUES (?, ?, ?, ?)
            """,
            (batch_id, seq, now_epoch, text_content),
        )
        self._conn.execute(
            "UPDATE inbound_events SET batch_id = ? WHERE seq = ?",
            (batch_id, seq),
        )

    def _ordered_batch_texts_locked(self, batch_id: int) -> tuple[tuple[int, ...], str]:
        msg_rows = self._conn.execute(
            """
            SELECT event_seq, text_content
            FROM batch_messages
            WHERE batch_id = ?
            ORDER BY received_at_epoch ASC, event_seq ASC
            """,
            (batch_id,),
        ).fetchall()
        event_seqs = tuple(int(r["event_seq"]) for r in msg_rows)
        merged_text = "\n".join(str(r["text_content"]) for r in msg_rows if str(r["text_content"]).strip())
        return event_seqs, merged_text

    def _enqueue_debounce_locked(
        self,
        *,
        account_id: str,
        reader_id: str,
        seq: int,
        text_content: str,
        now_epoch: float,
    ) -> int:
        active_row = self._conn.execute(
            """
            SELECT * FROM merge_batches
            WHERE account_id = ? AND reader_id = ? AND status IN ('open', 'processing') AND preempt_locked = 0
            """,
            (account_id, reader_id),
        ).fetchone()
        if active_row is not None and active_row["status"] == "processing":
            self._conn.execute(
                "UPDATE merge_batches SET preempt_locked = 1 WHERE batch_id = ?",
                (int(active_row["batch_id"]),),
            )
            active_row = None

        if active_row is None:
            quiet_deadline = now_epoch + self.quiet_seconds
            max_deadline = now_epoch + self.max_wait_seconds
            flush_at = min(quiet_deadline, max_deadline)
            batch_cursor = self._conn.execute(
                """
                INSERT INTO merge_batches(
                    account_id, reader_id, status,
                    first_received_at_epoch, last_received_at_epoch,
                    quiet_deadline_epoch, max_deadline_epoch, flush_at_epoch,
                    message_count, route_stage, generation, preempt_count, preempt_locked
                ) VALUES (?, ?, 'open', ?, ?, ?, ?, ?, 1, 'pending', 1, 0, 0)
                """,
                (
                    account_id,
                    reader_id,
                    now_epoch,
                    now_epoch,
                    quiet_deadline,
                    max_deadline,
                    flush_at,
                ),
            )
            batch_id = int(batch_cursor.lastrowid)
        else:
            batch_id = int(active_row["batch_id"])
            quiet_deadline = now_epoch + self.quiet_seconds
            max_deadline = float(active_row["max_deadline_epoch"])
            flush_at = min(quiet_deadline, max_deadline)
            self._conn.execute(
                """
                UPDATE merge_batches
                SET last_received_at_epoch = ?,
                    quiet_deadline_epoch = ?,
                    flush_at_epoch = ?,
                    message_count = message_count + 1
                WHERE batch_id = ?
                """,
                (now_epoch, quiet_deadline, flush_at, batch_id),
            )
        self._append_batch_message_locked(
            batch_id=batch_id, seq=seq, now_epoch=now_epoch, text_content=text_content
        )
        return batch_id

    def _pending_flushed_batch_locked(
        self, account_id: str, reader_id: str, now_epoch: float,
    ) -> sqlite3.Row | None:
        """Find recent flushed work that has not crossed the send claim."""
        row = self._conn.execute(
            f"""
            SELECT mb.*, o.reply_id AS pending_reply_id,
                   (SELECT MAX(event_seq) FROM batch_messages WHERE batch_id = mb.batch_id) AS latest_seq
            FROM merge_batches AS mb
            LEFT JOIN triage_runs AS tr ON tr.batch_id = mb.batch_id AND tr.generation = mb.generation
            LEFT JOIN outbound_replies AS o ON o.outbox_run_id = tr.run_id
            WHERE mb.account_id = ? AND mb.reader_id = ?
              AND mb.status = 'flushed' AND mb.route_stage = 'ready_for_triage'
              AND mb.staff_case_id IS NULL AND mb.preempt_locked = 0
              AND mb.last_received_at_epoch >= ?
              AND (tr.run_id IS NULL OR (
                  tr.staff_case_id IS NULL AND o.status = 'pending'
                  AND o.trigger_kind IN ({_SUPERSEDABLE_REPLY_TRIGGER_KINDS_SQL})
              ))
              AND NOT EXISTS (
                  SELECT 1 FROM batch_messages AS bm JOIN inbound_events AS ie ON ie.seq = bm.event_seq
                  WHERE bm.batch_id = mb.batch_id AND (
                      ie.staff_case_id IS NOT NULL OR ie.feedback_id IS NOT NULL
                      OR ie.ignored_at_epoch IS NOT NULL OR ie.expires_at_epoch <= ?
                  )
              )
            ORDER BY mb.batch_id DESC LIMIT 1
            """,
            (account_id, reader_id, now_epoch - _INBOX_SESSION_SECONDS, now_epoch),
        ).fetchone()
        if row is None or row["latest_seq"] is None or self._inbox_event_has_confirmed_reply_locked(
            account_id, reader_id, int(row["latest_seq"]),
        ):
            return None
        return row

    def _active_batch_has_confirmed_reply_locked(self, batch: sqlite3.Row) -> bool:
        account_id, reader_id = batch["account_id"], batch["reader_id"]
        # Most in-flight batches have no sent reply since their last question.
        row = self._conn.execute(
            """
            SELECT (SELECT MAX(event_seq) FROM batch_messages WHERE batch_id = ?)
            FROM outbound_replies
            WHERE account_id = ? AND reader_id = ? AND status = 'sent' AND created_at_epoch >= ?
            LIMIT 1
            """,
            (batch["batch_id"], account_id, reader_id, batch["last_received_at_epoch"]),
        ).fetchone()
        return row is not None and row[0] is not None and self._inbox_event_has_confirmed_reply_locked(
            account_id, reader_id, int(row[0]),
        )

    def _enqueue_immediate_locked(
        self,
        *,
        account_id: str,
        reader_id: str,
        seq: int,
        text_content: str,
        now_epoch: float,
    ) -> tuple[int, int | None, int | None]:
        """Enqueue into an immediate-mode generation or queue behind a locked batch."""
        locked_row = self._conn.execute(
            """
            SELECT batch_id FROM merge_batches
            WHERE account_id = ? AND reader_id = ? AND status = 'processing' AND preempt_locked = 1
            ORDER BY batch_id DESC
            LIMIT 1
            """,
            (account_id, reader_id),
        ).fetchone()
        if locked_row is not None:
            batch_id = self._append_or_create_queued_locked(
                account_id=account_id,
                reader_id=reader_id,
                seq=seq,
                text_content=text_content,
                now_epoch=now_epoch,
            )
            return batch_id, None, int(locked_row["batch_id"])

        active_row = self._conn.execute(
            """
            SELECT * FROM merge_batches
            WHERE account_id = ? AND reader_id = ? AND status IN ('open', 'processing') AND preempt_locked = 0
            """,
            (account_id, reader_id),
        ).fetchone()
        settled_batch_id = None
        if self.max_preempts is None:
            if active_row is None:
                active_row = self._pending_flushed_batch_locked(account_id, reader_id, now_epoch)
            elif self._active_batch_has_confirmed_reply_locked(active_row):
                settled_batch_id = int(active_row["batch_id"])
                self._conn.execute(
                    """UPDATE merge_batches SET status = 'flushed', route_stage = 'triage_dispatched',
                           flushed_at_epoch = ?, generation = generation + 1
                       WHERE batch_id = ?""",
                    (now_epoch, settled_batch_id),
                )
                active_row = None
        if active_row is None:
            max_deadline = now_epoch + self.max_wait_seconds
            batch_cursor = self._conn.execute(
                """
                INSERT INTO merge_batches(
                    account_id, reader_id, status,
                    first_received_at_epoch, last_received_at_epoch,
                    quiet_deadline_epoch, max_deadline_epoch, flush_at_epoch,
                    message_count, merged_text, route_stage, generation, preempt_count, preempt_locked
                ) VALUES (?, ?, 'processing', ?, ?, ?, ?, ?, 1, ?, 'pending', 1, 0, 0)
                """,
                (
                    account_id,
                    reader_id,
                    now_epoch,
                    now_epoch,
                    now_epoch,
                    max_deadline,
                    now_epoch,
                    text_content,
                ),
            )
            batch_id = int(batch_cursor.lastrowid)
            self._append_batch_message_locked(
                batch_id=batch_id, seq=seq, now_epoch=now_epoch, text_content=text_content
            )
            return batch_id, settled_batch_id, None

        active_id = int(active_row["batch_id"])
        if self.max_preempts is None:
            can_preempt = now_epoch - float(active_row["last_received_at_epoch"]) <= _INBOX_SESSION_SECONDS
        else:
            can_preempt = (
                int(active_row["preempt_count"]) < self.max_preempts
                and now_epoch < float(active_row["max_deadline_epoch"])
            )
        if can_preempt:
            if active_row["status"] == "flushed" and active_row["pending_reply_id"] is not None:
                # Ingest and claim both write in SQLite, so only one can take this reply.
                self._conn.execute(
                    "UPDATE outbound_replies SET status = 'cancelled', errmsg = 'superseded_by_inbound' "
                    "WHERE reply_id = ?",
                    (active_row["pending_reply_id"],),
                )
            self._append_batch_message_locked(
                batch_id=active_id, seq=seq, now_epoch=now_epoch, text_content=text_content
            )
            _, merged_text = self._ordered_batch_texts_locked(active_id)
            self._conn.execute(
                """
                UPDATE merge_batches
                SET status = 'processing',
                    route_stage = 'pending',
                    flushed_at_epoch = NULL,
                    last_received_at_epoch = ?,
                    quiet_deadline_epoch = ?,
                    flush_at_epoch = ?,
                    message_count = message_count + 1,
                    merged_text = ?,
                    generation = generation + 1,
                    preempt_count = preempt_count + 1
                WHERE batch_id = ?
                """,
                (now_epoch, now_epoch, now_epoch, merged_text, active_id),
            )
            return active_id, active_id, None

        # A cap or session gap leaves the existing batch separate.
        self._conn.execute(
            "UPDATE merge_batches SET preempt_locked = 1 WHERE batch_id = ?",
            (active_id,),
        )
        queued_id = self._append_or_create_queued_locked(
            account_id=account_id,
            reader_id=reader_id,
            seq=seq,
            text_content=text_content,
            now_epoch=now_epoch,
        )
        return queued_id, None, active_id

    def _append_or_create_queued_locked(
        self,
        *,
        account_id: str,
        reader_id: str,
        seq: int,
        text_content: str,
        now_epoch: float,
    ) -> int:
        queued_row = self._conn.execute(
            """
            SELECT batch_id FROM merge_batches
            WHERE account_id = ? AND reader_id = ? AND status = 'queued'
            """,
            (account_id, reader_id),
        ).fetchone()
        if queued_row is None:
            max_deadline = now_epoch + self.max_wait_seconds
            cursor = self._conn.execute(
                """
                INSERT INTO merge_batches(
                    account_id, reader_id, status,
                    first_received_at_epoch, last_received_at_epoch,
                    quiet_deadline_epoch, max_deadline_epoch, flush_at_epoch,
                    message_count, merged_text, route_stage, generation, preempt_count, preempt_locked
                ) VALUES (?, ?, 'queued', ?, ?, ?, ?, ?, 1, ?, 'pending', 1, 0, 0)
                """,
                (
                    account_id,
                    reader_id,
                    now_epoch,
                    now_epoch,
                    now_epoch,
                    max_deadline,
                    now_epoch,
                    text_content,
                ),
            )
            batch_id = int(cursor.lastrowid)
            self._append_batch_message_locked(
                batch_id=batch_id, seq=seq, now_epoch=now_epoch, text_content=text_content
            )
            return batch_id

        batch_id = int(queued_row["batch_id"])
        self._append_batch_message_locked(
            batch_id=batch_id, seq=seq, now_epoch=now_epoch, text_content=text_content
        )
        _, merged_text = self._ordered_batch_texts_locked(batch_id)
        self._conn.execute(
            """
            UPDATE merge_batches
            SET last_received_at_epoch = ?,
                message_count = message_count + 1,
                merged_text = ?
            WHERE batch_id = ?
            """,
            (now_epoch, merged_text, batch_id),
        )
        return batch_id
