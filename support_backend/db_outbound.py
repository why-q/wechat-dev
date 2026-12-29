"""Outbound operations for the SQLite support store."""

from __future__ import annotations

from collections.abc import Mapping
import json
import sqlite3
from typing import Any, Callable
from .schema import utc_iso as _utc_iso
from .db_common import (
    WECHAT_INTERACTION_WINDOW_SECONDS,
    WECHAT_INTERACTION_QUOTA_LIMIT,
    _AUTO_REPLY_BATCH_TRIGGER_KIND_SET,
    _SUPERSEDABLE_REPLY_TRIGGER_KINDS,
)
from .db_inbox_sql import _INBOX_REPLY_SNAPSHOT_SQL, _INBOX_AUTO_REPLY_MATCH_SQL


class OutboundReplies:
    def latest_reader_event_seq(self, account_id: str, reader_id: str) -> int:
        """Return the latest committed reader message sequence for one conversation."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT MAX(seq) FROM inbound_events
                WHERE account_id = ? AND reader_id = ?
                  AND LOWER(msg_type) <> 'event' AND event = ''
                """,
                (account_id or "default", reader_id),
            ).fetchone()
            return int(row[0]) if row is not None and row[0] is not None else 0

    def record_outbound_reply(
        self,
        *,
        account_id: str,
        reader_id: str,
        trigger_kind: str,
        trigger_ref_id: int | None,
        content: str,
        delivery_mode: str,
        status: str,
        errcode: int | None = None,
        errmsg: str = "",
        duration_ms: int | None = None,
        operator_username: str = "",
        now_epoch: float | None = None,
        msg_type: str = "text",
        attachment_id: int | None = None,
        expected_maintenance_epoch: int | None = None,
        consume_inbound_event_seq: int | None = None,
        outbox_event_seq: int | None = None,
        outbox_case_id: int | None = None,
        outbox_expected_department: str | None = None,
        outbox_clear_ignored_seq: int | None = None,
        outbox_reader_event_seq: int | None = None,
        should_shadow: Callable[[], bool] | None = None,
        batch_seqs: tuple[int, ...] | None = None,
    ) -> int:
        clean_msg_type = (msg_type or "text").strip().lower() or "text"
        with self._lock:
            if expected_maintenance_epoch is not None and self._maintenance_epoch != expected_maintenance_epoch:
                return 0
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            now_utc = _utc_iso(now_val)
            with self._conn:
                if should_shadow is not None or batch_seqs is not None:
                    self._conn.execute("BEGIN IMMEDIATE")
                if batch_seqs is not None:
                    if outbox_event_seq is None or not self._inbox_group_matches_locked(
                        outbox_event_seq, batch_seqs, allow_appends=trigger_kind == "staff_dashboard_reply",
                    ):
                        return 0
                    if self._conn.execute(
                        "SELECT 1 FROM inbound_events WHERE seq = ? AND account_id = ? AND reader_id = ?",
                        (outbox_event_seq, account_id or "default", reader_id),
                    ).fetchone() is None:
                        return 0
                    case_ids = self._inbox_member_case_ids_locked(batch_seqs)
                    if case_ids is None or (outbox_case_id is not None and (
                        case_ids != {outbox_case_id} or not self.can_access_case(outbox_case_id, outbox_expected_department)
                    )):
                        return 0
                if consume_inbound_event_seq is not None:
                    if self._conn.execute(
                        "DELETE FROM pending_inbound_work WHERE event_seq = ?", (consume_inbound_event_seq,),
                    ).rowcount != 1:
                        return 0
                    if trigger_kind == "greeting" and self._session_human_case_locked(
                        account_id, reader_id, consume_inbound_event_seq, now_epoch=now_val,
                    ) is not None:
                        return 0
                if should_shadow is not None and should_shadow():
                    delivery_mode, status = "shadow", "shadow"
                if (status == "shadow" and trigger_ref_id is not None
                        and outbox_reader_event_seq is None and outbox_event_seq is None):
                    # Legacy drafts still need a stable anchor when two messages share a timestamp.
                    outbox_reader_event_seq = self._conn.execute(
                        """SELECT MAX(seq) FROM inbound_events WHERE account_id = ? AND reader_id = ?
                           AND received_at_epoch <= ? AND LOWER(msg_type) <> 'event' AND event = ''""",
                        (account_id or "default", reader_id, now_val),
                    ).fetchone()[0]
                cursor = self._conn.execute(
                    """
                    INSERT INTO outbound_replies(
                        account_id, reader_id, trigger_kind, trigger_ref_id,
                        content, delivery_mode, status, errcode, errmsg, duration_ms,
                        operator_username, created_at_epoch, created_at_utc,
                        msg_type, attachment_id, outbox_event_seq, outbox_epoch,
                        outbox_case_id, outbox_expected_department, outbox_clear_ignored_seq,
                        outbox_reader_event_seq
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        account_id or "default",
                        reader_id,
                        trigger_kind,
                        trigger_ref_id,
                        content,
                        delivery_mode,
                        status,
                        errcode,
                        errmsg,
                        duration_ms,
                        operator_username.strip(),
                        now_val,
                        now_utc,
                        clean_msg_type,
                        attachment_id,
                        outbox_event_seq,
                        expected_maintenance_epoch,
                        outbox_case_id,
                        outbox_expected_department,
                        outbox_clear_ignored_seq,
                        outbox_reader_event_seq,
                    ),
                )
                reply_id = int(cursor.lastrowid)
                if attachment_id is not None:
                    self._conn.execute(
                        "UPDATE media_attachments SET reply_id = ? WHERE attachment_id = ?",
                        (reply_id, int(attachment_id)),
                    )
                return reply_id

    def _campus_question_sending_locked(self, case_id: int, account_id: str, reader_id: str) -> bool:
        return self._conn.execute(
            """SELECT 1 FROM outbound_replies
               WHERE trigger_kind = 'campus_clarify' AND trigger_ref_id = ?
                 AND account_id = ? AND reader_id = ? AND status = 'sending' LIMIT 1""",
            (case_id, account_id, reader_id),
        ).fetchone() is not None

    def claim_shadow_reply(
        self, reply_id: int, *, expected_epoch: int, expected_department: str | None = None,
        event_seq: int | None = None, batch_seqs: tuple[int, ...] | None = None,
    ) -> tuple[bool, str, int | None]:
        """Reserve a draft and return its status and any claimed campus case ID."""
        with self._lock, self._conn:
            if self._maintenance_epoch != expected_epoch:
                return False, "cancelled", None
            self._conn.execute("BEGIN IMMEDIATE")
            reply = self._conn.execute(
                f"""SELECT account_id, reader_id, trigger_kind, trigger_ref_id, status,
                          COALESCE(outbox_event_seq, (
                              SELECT MAX(ie.seq) FROM inbound_events ie
                              WHERE {_INBOX_REPLY_SNAPSHOT_SQL} AND {_INBOX_AUTO_REPLY_MATCH_SQL}
                          )) AS anchor_seq
                   FROM outbound_replies o WHERE reply_id = ?""",
                (reply_id,),
            ).fetchone()
            if reply is None or reply["status"] != "shadow":
                return False, reply["status"] if reply is not None else "missing", None
            if (event_seq is None and batch_seqs is not None) or (
                event_seq is not None and self.get_inbox_shadow_reply_target(
                    event_seq, reply_id, batch_seqs=batch_seqs,
                ) is None
            ):
                return False, "missing", None
            account_id, reader_id, anchor = reply["account_id"], reply["reader_id"], reply["anchor_seq"]
            if (anchor is not None and reply["trigger_kind"] in _AUTO_REPLY_BATCH_TRIGGER_KIND_SET
                    and reply["trigger_kind"] not in ("feedback", "greeting")) and (
                self._conn.execute(
                    """SELECT 1 FROM inbound_events WHERE account_id = ? AND reader_id = ? AND seq > ?
                       AND LOWER(msg_type) <> 'event' AND event = ''
                       AND (filter_category IN ('question', 'emergency', 'human_request')
                            OR LOWER(msg_type) IN ('image', 'link')) LIMIT 1""",
                    (account_id, reader_id, anchor),
                ).fetchone() is not None
                or self._inbox_event_has_confirmed_reply_locked(account_id, reader_id, anchor)
            ):
                return False, "stale_reply_context", None
            now = self._clock()
            campus_case_id = None
            if reply["trigger_kind"] == "campus_clarify":
                case = self._recent_campus_case_locked(account_id, reader_id, now, 1800)
                if case is None or case["case_id"] != reply["trigger_ref_id"]:
                    return False, "campus_question_stale", None
                if expected_department is not None and (not expected_department or case["department"] != expected_department):
                    return False, "permission_denied", None
                if case["campus"] is not None or case["campus_asked_at_epoch"] is not None:
                    return False, "campus_question_stale", None
                campus_case_id = case["case_id"]
                if self._campus_question_sending_locked(campus_case_id, account_id, reader_id):
                    return False, "sending", None
            self._conn.execute(
                """UPDATE outbound_replies
                   SET status = 'sending', created_at_epoch = ?, created_at_utc = ?,
                       outbox_reader_event_seq = CASE WHEN outbox_event_seq IS NULL THEN ? ELSE outbox_reader_event_seq END,
                       outbox_event_seq = COALESCE(outbox_event_seq, ?)
                   WHERE reply_id = ?""",
                (now, _utc_iso(now), anchor, anchor, reply_id),
            )
            return True, "sending", campus_case_id

    def finish_unsent_shadow_reply(
        self,
        reply_id: int,
        *,
        expected_epoch: int,
        rejected: bool = False,
        errcode: int | None = None,
        errmsg: str = "",
        duration_ms: int | None = None,
    ) -> bool:
        """Return a rejected draft to shadow, or keep an unconfirmed delivery unretryable."""
        with self._lock, self._conn:
            if self._maintenance_epoch != expected_epoch:
                return False
            cursor = self._conn.execute(
                """
                UPDATE outbound_replies SET status = ?, errcode = ?, errmsg = ?, duration_ms = ?
                WHERE reply_id = ? AND status = 'sending'
                """,
                ("shadow" if rejected else "unknown", errcode, errmsg, duration_ms, reply_id),
            )
            return cursor.rowcount == 1

    def mark_shadow_reply_sent(
        self,
        reply_id: int,
        *,
        delivery_mode: str,
        errcode: int | None = None,
        errmsg: str = "",
        duration_ms: int | None = None,
        operator_username: str = "",
        now_epoch: float | None = None,
        expected_epoch: int | None = None,
        campus_case_id: int | None = None,
        batch_seqs: tuple[int, ...] | None = None,
    ) -> bool:
        """Record confirmed delivery, guarding live claims against maintenance and recovery."""
        with self._lock:
            if expected_epoch is not None and self._maintenance_epoch != expected_epoch:
                return False
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            now_utc = _utc_iso(now_val)
            with self._conn:
                cursor = self._conn.execute(
                    """
                    UPDATE outbound_replies
                    SET delivery_mode = ?,
                        status = 'sent',
                        errcode = ?,
                        errmsg = ?,
                        duration_ms = ?,
                        operator_username = ?,
                        created_at_epoch = ?,
                        created_at_utc = ?
                    WHERE reply_id = ? AND status = ?
                    """,
                    (
                        delivery_mode,
                        errcode,
                        errmsg,
                        duration_ms,
                        operator_username.strip(),
                        now_val,
                        now_utc,
                        int(reply_id),
                        "shadow" if expected_epoch is None else "sending",
                    ),
                )
                promoted = cursor.rowcount == 1
                if promoted and batch_seqs is not None:
                    self._clear_inbox_member_ignores_locked(batch_seqs)
                if promoted and campus_case_id is not None:
                    self.mark_campus_question_sent(campus_case_id, now_epoch=now_val)
                return promoted

    def _outbound_case_context_locked(
        self, account_id: str, reader_id: str, case_id: int | None,
    ) -> sqlite3.Row | None:
        if case_id is None:
            return None
        return self._conn.execute(
            """
            SELECT case_id, status, updated_at_epoch, transfer_version, campus, campus_asked_at_epoch,
                   department, (SELECT MAX(item_id) FROM staff_case_messages WHERE case_id = c.case_id)
            FROM staff_cases AS c
            WHERE case_id = ? AND account_id = ? AND reader_id = ? AND status IN ('open', 'replied')
            """,
            (case_id, account_id or "default", reader_id),
        ).fetchone()

    def has_triage_reply(self, batch_id: int) -> bool:
        with self._lock:
            return self._conn.execute(
                """SELECT 1 FROM triage_runs AS tr
                   JOIN merge_batches AS mb ON mb.batch_id = tr.batch_id AND mb.generation = tr.generation
                   JOIN outbound_replies AS o ON o.outbox_run_id = tr.run_id
                   WHERE tr.batch_id = ? LIMIT 1""", (batch_id,),
            ).fetchone() is not None

    def recover_pending_outbound_replies(self) -> tuple[int, list[sqlite3.Row]]:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE outbound_replies SET status = 'unknown', errmsg = 'delivery_unconfirmed' "
                "WHERE status = 'sending'"
            )
            rows = self._conn.execute(
                """SELECT o.account_id, o.reader_id, o.reply_id, o.trigger_kind, o.trigger_ref_id, o.content,
                          o.outbox_run_id, o.outbox_event_seq, tr.batch_id, tr.staff_case_id
                   FROM outbound_replies AS o
                   LEFT JOIN triage_runs AS tr ON tr.run_id = o.outbox_run_id
                   WHERE o.status = 'pending'
                     AND (o.outbox_run_id IS NOT NULL OR o.trigger_kind = 'staff_feedback_receipt')
                     AND (o.outbox_run_id IS NULL OR tr.run_id IS NOT NULL)
                   ORDER BY o.reply_id"""
            ).fetchall()
            return self._maintenance_epoch, rows

    def claim_triage_reply(
        self, run_id: int, expected_epoch: int, *, recovering: bool, shadow: bool,
        should_shadow: Callable[[], bool] | None = None,
    ) -> int:
        """Check the committed context and cross the no-automatic-retry boundary once."""
        with self._lock, self._conn:
            if self._maintenance_epoch != expected_epoch:
                return 0
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                """
                    SELECT o.reply_id, o.account_id, o.reader_id, o.trigger_kind, o.outbox_epoch,
                       o.outbox_event_seq, o.outbox_case_context, tr.staff_case_id, tr.generation,
                       mb.batch_id, mb.status AS batch_status, mb.generation AS batch_generation, mb.route_stage,
                       mb.staff_case_id AS batch_case_id, mb.last_received_at_epoch,
                       ie.seq AS live_event_seq, ie.ignored_at_epoch, ie.expires_at_epoch,
                       CASE WHEN sc.source_batch_id = mb.batch_id THEN sc.case_id END AS new_case_id
                FROM outbound_replies AS o
                JOIN triage_runs AS tr ON tr.run_id = o.outbox_run_id
                JOIN merge_batches AS mb ON mb.batch_id = tr.batch_id
                LEFT JOIN inbound_events AS ie ON ie.seq = o.outbox_event_seq AND ie.batch_id = mb.batch_id
                LEFT JOIN staff_cases sc ON sc.case_id = tr.staff_case_id
                WHERE o.outbox_run_id = ? AND o.status = 'pending'
                  AND mb.account_id = o.account_id AND mb.reader_id = o.reader_id
                """, (run_id,),
            ).fetchone()
            if row is None:
                return 0
            now = self._clock()
            account_id, reader_id, case_id = row["account_id"], row["reader_id"], row["staff_case_id"]
            stale = (
                row["outbox_epoch"] != expected_epoch
                or row["generation"] != row["batch_generation"]
                or row["batch_status"] != "flushed"
                or (row["outbox_event_seq"] is not None and row["live_event_seq"] is None)
                or row["ignored_at_epoch"] is not None
                or (row["expires_at_epoch"] is not None and row["expires_at_epoch"] <= now)
                or (row["route_stage"] == "staff_case_appended"
                    and not (row["trigger_kind"] == "staff_case_reopened" and row["batch_case_id"] == case_id))
                or (row["trigger_kind"] not in ("emergency", "feedback") and self._session_human_case_locked(
                    account_id, reader_id, row["outbox_event_seq"], now_epoch=now, exclude_case_id=row["new_case_id"],
                ) is not None)
            )
            if not stale and row["trigger_kind"] in _SUPERSEDABLE_REPLY_TRIGGER_KINDS:
                source_seq = row["outbox_event_seq"]
                if source_seq is not None:
                    stale = self._inbox_event_has_confirmed_reply_locked(account_id, reader_id, int(source_seq))
            elif not stale:
                # Preserve source-specific receipt and case-reply deduplication.
                stale = self._conn.execute(
                    """
                    SELECT 1 FROM inbound_events AS src
                    JOIN outbound_replies AS staff ON staff.trigger_ref_id = src.seq
                      AND staff.trigger_kind IN ('staff_dashboard_reply', 'staff_feedback_receipt')
                    WHERE src.batch_id = ? AND staff.account_id = ? AND staff.reader_id = ?
                      AND staff.status = 'sent'
                      AND (src.seq = ? OR (staff.trigger_kind = 'staff_dashboard_reply' AND staff.reply_id > ?))
                    LIMIT 1
                    """, (row["batch_id"], account_id, reader_id, row["outbox_event_seq"], row["reply_id"]),
                ).fetchone() is not None
            if not stale and recovering:
                stale = now - row["last_received_at_epoch"] >= WECHAT_INTERACTION_WINDOW_SECONDS
                if not stale and case_id is not None:
                    current_case = self._outbound_case_context_locked(account_id, reader_id, case_id)
                    stale = current_case is None or row["outbox_case_context"] != json.dumps(tuple(current_case))
            if not stale and row["trigger_kind"] == "campus_clarify" and case_id is not None:
                campus = self._recent_campus_case_locked(account_id, reader_id, now, 1800)
                stale = (campus is None or campus["case_id"] != case_id or campus["campus"] is not None
                         or campus["campus_asked_at_epoch"] is not None)
            if not stale and not shadow and should_shadow is not None:
                shadow = should_shadow()
            status, errmsg = (
                ("cancelled", "stale_reply_context") if stale else
                ("shadow", "") if shadow else
                ("sending", "")
            )
            attempted_at = now if status == "sending" else None
            self._conn.execute(
                """
                UPDATE outbound_replies
                SET status = ?, errmsg = ?, delivery_mode = ?,
                    created_at_epoch = COALESCE(?, created_at_epoch),
                    created_at_utc = COALESCE(?, created_at_utc)
                WHERE reply_id = ?
                """,
                (status, errmsg, "shadow" if status == "shadow" else "direct_https",
                 attempted_at, _utc_iso(now) if attempted_at is not None else None, row["reply_id"]),
            )
            return 0 if stale else int(row["reply_id"])

    def _clear_inbox_member_ignores_locked(self, member_seqs: tuple[int, ...]) -> None:
        placeholders = ",".join("?" for _ in member_seqs)
        self._conn.execute(
            f"UPDATE inbound_events SET ignored_at_epoch = NULL, ignored_by = '' WHERE seq IN ({placeholders})",
            member_seqs,
        )

    def finish_outbound_reply(
        self, reply_id: int, *, status: str, errcode: int | None = None, errmsg: str = "",
        duration_ms: int | None = None, delivery_mode: str = "direct_https",
        attachment_id: int | None = None, expected_epoch: int | None = None,
        campus_case_id: int | None = None,
        outbound_image: Mapping[str, Any] | None = None,
        batch_seqs: tuple[int, ...] | None = None,
    ) -> bool:
        if status not in {"sent", "failed", "unknown", "shadow"}:
            raise ValueError("invalid outbound result status")
        with self._lock, self._conn:
            if expected_epoch is not None and self._maintenance_epoch != expected_epoch:
                return False
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                "SELECT * FROM outbound_replies WHERE reply_id = ?", (reply_id,),
            ).fetchone()
            if row is None or row["status"] != "sending":
                return False
            case_id = row["outbox_case_id"] if row["trigger_kind"] == "staff_case_reply" else None
            if status == "sent" and outbound_image is not None:
                now_val = float(self._clock())
                now_utc = _utc_iso(now_val)
                expires_at = now_val + self.retention_seconds if self.retention_seconds > 0 else None
                cursor = self._conn.execute(
                    """
                    INSERT INTO media_attachments(
                        direction, account_id, reader_id, case_id, reply_id,
                        wechat_media_id, mime_type, byte_size, storage_name, sha256,
                        fetch_status, created_at_epoch, created_at_utc, expires_at_epoch
                    ) VALUES ('outbound', ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ready', ?, ?, ?)
                    """,
                    (
                        row["account_id"], row["reader_id"], case_id, reply_id,
                        str(outbound_image.get("wechat_media_id") or "").strip()[:256],
                        str(outbound_image["mime_type"]), max(0, int(outbound_image["byte_size"])),
                        str(outbound_image["storage_name"]), str(outbound_image["sha256"]),
                        now_val, now_utc, expires_at,
                    ),
                )
                attachment_id = int(cursor.lastrowid)
            self._conn.execute(
                """
                UPDATE outbound_replies
                SET status = ?, errcode = ?, errmsg = ?, duration_ms = ?, delivery_mode = ?,
                    attachment_id = COALESCE(?, attachment_id)
                WHERE reply_id = ?
                """,
                (status, errcode, errmsg, duration_ms, delivery_mode, attachment_id, reply_id),
            )
            if attachment_id is not None:
                self._conn.execute(
                    "UPDATE media_attachments SET reply_id = ? WHERE attachment_id = ?",
                    (reply_id, attachment_id),
                )
            if status == "sent":
                if campus_case_id is not None:
                    self.mark_campus_question_sent(campus_case_id)
                if case_id is not None:
                    self._mark_staff_case_replied_locked(
                        int(case_id), row["content"], row["operator_username"],
                        row["outbox_expected_department"], None, attachment_id,
                        row["outbox_reader_event_seq"],
                    )
                if row["outbox_clear_ignored_seq"] is not None:
                    # Settle the validated send snapshot, not members that arrived during transport.
                    self._clear_inbox_member_ignores_locked(batch_seqs or (int(row["outbox_clear_ignored_seq"]),))
            return True

    def list_outbound_replies(self, *, limit: int = 20) -> list[dict[str, Any]]:
        bounded = max(1, min(limit, 200))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT reply_id, account_id, reader_id, trigger_kind, trigger_ref_id,
                       content, delivery_mode, status, errcode, errmsg, duration_ms,
                       operator_username, created_at_utc
                FROM outbound_replies
                ORDER BY reply_id DESC
                LIMIT ?
                """,
                (bounded,),
            ).fetchall()
            return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # Direct Reply Quota & Target Helpers
    # ------------------------------------------------------------------

    def _reader_reply_quota_locked(
        self, account_id: str, reader_id: str, *, now_epoch: float
    ) -> dict[str, Any]:
        acct = (account_id or "default").strip() or "default"
        clean_reader = reader_id.strip() if isinstance(reader_id, str) else ""
        if not clean_reader:
            return {
                "window_open": False,
                "window_remaining_seconds": 0,
                "sent_in_window": 0,
                "quota_limit": WECHAT_INTERACTION_QUOTA_LIMIT,
                "quota_remaining": 0,
                "remaining_quota": 0,
                "can_reply": False,
                "blocked_reason": "no_inbound",
            }
        row = self._conn.execute(
            """
            SELECT MAX(received_at_epoch) AS last_inbound
            FROM inbound_events
            WHERE account_id = ? AND reader_id = ?
              AND LOWER(msg_type) <> 'event' AND event = ''
            """,
            (acct, clean_reader),
        ).fetchone()
        if row is None or row["last_inbound"] is None:
            return {
                "window_open": False,
                "window_remaining_seconds": 0,
                "sent_in_window": 0,
                "quota_limit": WECHAT_INTERACTION_QUOTA_LIMIT,
                "quota_remaining": 0,
                "remaining_quota": 0,
                "can_reply": False,
                "blocked_reason": "no_inbound",
            }

        last_inbound = float(row["last_inbound"])
        window_remaining_seconds = max(
            0, int((last_inbound + WECHAT_INTERACTION_WINDOW_SECONDS) - now_epoch)
        )
        window_open = window_remaining_seconds > 0
        window_start = max(last_inbound, now_epoch - WECHAT_INTERACTION_WINDOW_SECONDS)
        sent_in_window, occupied_in_window = self._conn.execute(
            """
            SELECT COUNT(*) FILTER (WHERE status = 'sent'), COUNT(*)
            FROM outbound_replies
            WHERE account_id = ? AND reader_id = ?
              AND status IN ('sent', 'sending', 'unknown')
              AND created_at_epoch >= ?
            """,
            (acct, clean_reader, window_start),
        ).fetchone()
        quota_remaining = max(0, WECHAT_INTERACTION_QUOTA_LIMIT - occupied_in_window)
        can_reply = window_open and quota_remaining > 0
        remaining_quota = quota_remaining if can_reply else 0
        blocked_reason = "" if can_reply else ("window_expired" if not window_open else "quota_exhausted")
        return {
            "window_open": window_open,
            "window_remaining_seconds": window_remaining_seconds,
            "sent_in_window": sent_in_window,
            "quota_limit": WECHAT_INTERACTION_QUOTA_LIMIT,
            "quota_remaining": quota_remaining,
            "remaining_quota": remaining_quota,
            "can_reply": can_reply,
            "blocked_reason": blocked_reason,
        }

    def get_reader_reply_quota(
        self, account_id: str, reader_id: str, *, now_epoch: float | None = None
    ) -> dict[str, Any]:
        """Compute a reader's WeChat 48h interaction window and 5-message reply quota without returning reader_id."""
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            return self._reader_reply_quota_locked(account_id, reader_id, now_epoch=now_val)
