"""Message context operations for the SQLite support store."""

from __future__ import annotations

import sqlite3
from .media import format_link_context_text, parse_link_metadata_json
from .db_inbox_sql import (
    _INBOX_SESSION_SECONDS,
    _BATCH_HAS_COMPLETION_RECORD_SQL,
    _MEDIA_BATCH_FINISHED_WITHOUT_CASE_SQL,
)


class MessageContext:
    def _find_active_or_intriage_batch_for_media_locked(
        self,
        *,
        account_id: str,
        reader_id: str,
        now_epoch: float,
    ) -> tuple[int, float] | None:
        """Return latest `(batch_id, last_received_at_epoch)` for an active or in-triage batch."""
        if not reader_id:
            return None
        acct = account_id or "default"
        candidates: list[tuple[int, float]] = []
        active_row = self._conn.execute(
            """
            SELECT mb.batch_id, mb.last_received_at_epoch
            FROM merge_batches AS mb
            WHERE mb.account_id = ? AND mb.reader_id = ?
              AND mb.status IN ('open', 'processing', 'queued')
              AND mb.last_received_at_epoch >= ?
            ORDER BY mb.batch_id DESC
            LIMIT 1
            """,
            (acct, reader_id, now_epoch - _INBOX_SESSION_SECONDS),
        ).fetchone()
        if active_row is not None:
            candidates.append((int(active_row["batch_id"]), float(active_row["last_received_at_epoch"])))
        if self.context_media_window_seconds > 0:
            flushed_cutoff = now_epoch - self.context_media_window_seconds
            intriage_row = self._conn.execute(
                f"""
                SELECT mb.batch_id, mb.last_received_at_epoch
                FROM inbound_events AS ie_mb
                CROSS JOIN merge_batches AS mb ON mb.batch_id = ie_mb.batch_id
                WHERE ie_mb.account_id = ? AND ie_mb.reader_id = ?
                  AND ie_mb.received_at_epoch >= ?
                  AND ie_mb.batch_id IS NOT NULL
                  AND mb.account_id = ? AND mb.reader_id = ?
                  AND mb.status = 'flushed'
                  AND mb.route_stage = 'ready_for_triage'
                  AND mb.staff_case_id IS NULL
                  AND mb.last_received_at_epoch >= ?
                  AND NOT {_BATCH_HAS_COMPLETION_RECORD_SQL}
                ORDER BY mb.batch_id DESC
                LIMIT 1
                """,
                (acct, reader_id, flushed_cutoff, acct, reader_id, flushed_cutoff),
            ).fetchone()
            if intriage_row is not None:
                candidates.append(
                    (int(intriage_row["batch_id"]), float(intriage_row["last_received_at_epoch"]))
                )
        if not candidates:
            return None
        return max(candidates, key=lambda item: item[0])

    def _list_pending_context_events_locked(
        self,
        *,
        account_id: str,
        reader_id: str,
        before_seq: int,
        now_epoch: float,
        allow_inflight_post_batch_images: bool = False,
    ) -> list[sqlite3.Row]:
        """Return unconsumed recent link/image events eligible for attachment before `before_seq`."""
        if not reader_id or self.context_media_window_seconds <= 0:
            return []
        cutoff = now_epoch - self.context_media_window_seconds
        if allow_inflight_post_batch_images:
            reclaimable_batch_sql = (
                "EXISTS ("
                "SELECT 1 FROM merge_batches AS mb "
                "WHERE mb.batch_id = ma.batch_id "
                "AND mb.staff_case_id IS NULL "
                "AND ("
                f"(mb.status = 'flushed' AND {_BATCH_HAS_COMPLETION_RECORD_SQL}) "
                "OR mb.last_received_at_epoch <= inbound_events.received_at_epoch"
                ")"
                ")"
            )
        else:
            reclaimable_batch_sql = _MEDIA_BATCH_FINISHED_WITHOUT_CASE_SQL.format(
                batch_id_expr="ma.batch_id"
            )
        return self._conn.execute(
            f"""
            SELECT seq, msg_type, filter_reason, link_meta_json, received_at_epoch, received_at_utc
            FROM inbound_events
            WHERE account_id = ?
              AND reader_id = ?
              AND seq < ?
              AND context_consumed_at_epoch IS NULL
              AND batch_id IS NULL
              AND staff_case_id IS NULL
              AND received_at_epoch >= ?
              AND (LOWER(msg_type) IN ('link', 'image') OR filter_reason = 'text_only_url')
              AND (
                  LOWER(msg_type) <> 'image'
                  OR NOT EXISTS (
                      SELECT 1
                      FROM media_attachments AS ma
                      WHERE ma.event_seq = inbound_events.seq
                        AND ma.direction = 'inbound'
                        AND (
                            ma.case_id IS NOT NULL
                            OR (ma.batch_id IS NOT NULL AND NOT ({reclaimable_batch_sql}))
                        )
                  )
              )
            ORDER BY received_at_epoch ASC, seq ASC
            LIMIT 5
            """,
            (account_id, reader_id, before_seq, cutoff),
        ).fetchall()

    def _attach_inbound_image_to_case_locked(
        self,
        *,
        case_id: int,
        att_row: sqlite3.Row,
        batch_id: int | None,
        clear_media_batch_id: bool,
        now_epoch: float,
        now_utc: str,
    ) -> None:
        att_id = int(att_row["attachment_id"])
        ev_seq = int(att_row["event_seq"]) if att_row["event_seq"] is not None else None
        if clear_media_batch_id:
            self._conn.execute(
                "UPDATE media_attachments SET case_id = ?, batch_id = NULL WHERE attachment_id = ?",
                (case_id, att_id),
            )
        else:
            self._conn.execute(
                "UPDATE media_attachments SET case_id = ? WHERE attachment_id = ?",
                (case_id, att_id),
            )
        if ev_seq is not None:
            self._conn.execute(
                """
                UPDATE inbound_events
                SET staff_case_id = COALESCE(staff_case_id, ?),
                    batch_id = COALESCE(batch_id, ?),
                    context_consumed_at_epoch = COALESCE(context_consumed_at_epoch, ?)
                WHERE seq = ?
                """,
                (case_id, batch_id, now_epoch, ev_seq),
            )
        existing_att_msg = self._conn.execute(
            """
            SELECT 1 FROM staff_case_messages
            WHERE case_id = ? AND attachment_id = ?
            LIMIT 1
            """,
            (case_id, att_id),
        ).fetchone()
        if existing_att_msg is None:
            att_epoch = (
                float(att_row["created_at_epoch"])
                if att_row["created_at_epoch"] is not None
                else now_epoch
            )
            att_utc = str(att_row["created_at_utc"] or "") or now_utc
            self._conn.execute(
                """
                INSERT INTO staff_case_messages(
                    case_id, batch_id, event_seq, sender_role, content,
                    attachment_id, created_at_epoch, created_at_utc
                ) VALUES (?, ?, ?, 'reader', '[图片消息]', ?, ?, ?)
                """,
                (case_id, batch_id, ev_seq, att_id, att_epoch, att_utc),
            )

    def _attach_inbound_link_to_case_locked(
        self,
        *,
        case_id: int,
        event_seq: int,
        raw_link_json: str,
        ev_epoch: float | None,
        ev_utc: str,
        batch_id: int | None,
        now_epoch: float,
        now_utc: str,
    ) -> None:
        clean_link_json = (raw_link_json or "").strip()
        if not clean_link_json:
            return
        self._conn.execute(
            """
            UPDATE inbound_events
            SET staff_case_id = COALESCE(staff_case_id, ?),
                context_consumed_at_epoch = COALESCE(context_consumed_at_epoch, ?)
            WHERE seq = ?
            """,
            (case_id, now_epoch, event_seq),
        )
        existing_link_msg = self._conn.execute(
            """
            SELECT item_id, link_meta_json
            FROM staff_case_messages
            WHERE case_id = ? AND event_seq = ?
            LIMIT 1
            """,
            (case_id, event_seq),
        ).fetchone()
        if existing_link_msg is not None:
            if not str(existing_link_msg["link_meta_json"] or "").strip():
                self._conn.execute(
                    "UPDATE staff_case_messages SET link_meta_json = ? WHERE item_id = ?",
                    (clean_link_json, int(existing_link_msg["item_id"])),
                )
            return
        parsed_meta = parse_link_metadata_json(clean_link_json)
        link_text = format_link_context_text(parsed_meta) or "[链接消息]"
        msg_epoch = float(ev_epoch) if ev_epoch is not None else now_epoch
        msg_utc = (ev_utc or "").strip() or now_utc
        self._conn.execute(
            """
            INSERT INTO staff_case_messages(
                case_id, batch_id, event_seq, sender_role, content,
                link_meta_json, created_at_epoch, created_at_utc
            ) VALUES (?, ?, ?, 'reader', ?, ?, ?, ?)
            """,
            (case_id, batch_id, event_seq, link_text, clean_link_json, msg_epoch, msg_utc),
        )

    def _attach_batch_context_to_case_locked(
        self,
        case_id: int,
        batch_id: int,
        now_epoch: float,
        now_utc: str,
    ) -> None:
        """Auto-attach batch-linked (and reclaimable in-flight) inbound images and link cards onto a staff case thread."""
        if self.context_media_window_seconds > 0:
            batch_row = self._conn.execute(
                """
                SELECT account_id, reader_id, first_received_at_epoch
                FROM merge_batches
                WHERE batch_id = ?
                """,
                (batch_id,),
            ).fetchone()
            if batch_row is not None and str(batch_row["reader_id"] or ""):
                acct_id = str(batch_row["account_id"])
                rdr_id = str(batch_row["reader_id"])
                cutoff = max(
                    float(batch_row["first_received_at_epoch"]),
                    now_epoch - self.context_media_window_seconds,
                )
                reclaim_sql = _MEDIA_BATCH_FINISHED_WITHOUT_CASE_SQL.format(
                    batch_id_expr="ma.batch_id"
                )
                self._conn.execute(
                    f"""
                    UPDATE media_attachments
                    SET batch_id = ?
                    WHERE attachment_id IN (
                        SELECT ma.attachment_id
                        FROM inbound_events AS ie
                        CROSS JOIN media_attachments AS ma ON ma.event_seq = ie.seq
                        WHERE ie.account_id = ?
                          AND ie.reader_id = ?
                          AND ie.context_consumed_at_epoch IS NULL
                          AND ie.received_at_epoch >= ?
                          AND ie.batch_id IS NULL
                          AND ie.staff_case_id IS NULL
                          AND ma.direction = 'inbound'
                          AND ma.account_id = ?
                          AND ma.reader_id = ?
                          AND ma.case_id IS NULL
                          AND (ma.batch_id IS NULL OR {reclaim_sql})
                        ORDER BY ma.attachment_id ASC
                        LIMIT 5
                    )
                    """,
                    (batch_id, acct_id, rdr_id, cutoff, acct_id, rdr_id),
                )

        att_rows = self._conn.execute(
            """
            SELECT attachment_id, event_seq, created_at_epoch, created_at_utc
            FROM media_attachments
            WHERE batch_id = ? AND direction = 'inbound'
              AND (case_id IS NULL OR case_id = ?)
            ORDER BY attachment_id ASC
            """,
            (batch_id, case_id),
        ).fetchall()
        for arow in att_rows:
            self._attach_inbound_image_to_case_locked(
                case_id=case_id,
                att_row=arow,
                batch_id=batch_id,
                clear_media_batch_id=False,
                now_epoch=now_epoch,
                now_utc=now_utc,
            )

        link_rows = self._conn.execute(
            """
            SELECT seq, link_meta_json, received_at_epoch, received_at_utc
            FROM inbound_events
            WHERE batch_id = ? AND link_meta_json <> ''
            ORDER BY received_at_epoch ASC, seq ASC
            """,
            (batch_id,),
        ).fetchall()
        for lrow in link_rows:
            self._attach_inbound_link_to_case_locked(
                case_id=case_id,
                event_seq=int(lrow["seq"]),
                raw_link_json=str(lrow["link_meta_json"] or ""),
                ev_epoch=lrow["received_at_epoch"],
                ev_utc=str(lrow["received_at_utc"] or ""),
                batch_id=batch_id,
                now_epoch=now_epoch,
                now_utc=now_utc,
            )
