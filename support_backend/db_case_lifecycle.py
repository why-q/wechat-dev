"""Case lifecycle operations for the SQLite support store."""

from __future__ import annotations

from typing import Any, Literal, overload
from .filters import default_same_case_matcher
from .media import parse_link_metadata_json
from .schema import (
    StaffCaseSnapshot,
    default_same_case_adapter as _default_same_case_adapter,
    utc_iso as _utc_iso,
)
from .db_common import (
    DEFAULT_AUTO_CLOSE_REPLIED_SECONDS,
    DEFAULT_CLOSED_REOPEN_WINDOW_SECONDS,
    IgnoreConfirmationRequired,
    StaleIgnoreConfirmation,
)
from .db_inbox_sql import _UNIQUE_EVENT_CASE_SQL, _IGNORE_VERSION_SQL


class CaseLifecycle:
    def _find_recent_closed_case_locked(
        self,
        *,
        account_id: str,
        reader_id: str,
        merged_text: str,
        reopen_window_seconds: float,
        now_epoch: float,
    ) -> tuple[int, str] | None:
        if not reader_id or not merged_text.strip() or reopen_window_seconds <= 0:
            return None
        acct = account_id or "default"
        cutoff = now_epoch - reopen_window_seconds
        row = self._conn.execute(
            """
            SELECT * FROM staff_cases
            WHERE account_id = ? AND reader_id = ?
              AND case_kind = 'staff_todo' AND status = 'closed'
              AND updated_at_epoch >= ?
            ORDER BY updated_at_epoch DESC, case_id DESC
            LIMIT 1
            """,
            (acct, reader_id, cutoff),
        ).fetchone()
        if row is None:
            return None
        case_id = int(row["case_id"])
        case_dict = self._row_to_case(row).to_dict()
        case_dict["recent_messages_text"] = " ".join(
            str(message["content"] or "") for message in self._case_messages_for_triage_locked(case_id)
        )
        if self._same_case_matcher is _default_same_case_adapter:
            is_same, reason = default_same_case_matcher(
                merged_text,
                case_dict,
                now_epoch=now_epoch,
                continuation_window_seconds=reopen_window_seconds,
                rule_catalog=self._get_filter_rule_catalog(),
            )
        else:
            is_same, reason = self._same_case_matcher(merged_text, case_dict, now_epoch)
        if not is_same:
            return None
        return case_id, reason

    def find_recent_closed_matching_case(
        self,
        *,
        account_id: str,
        reader_id: str,
        merged_text: str,
        reopen_window_seconds: float = 1800.0,
        now_epoch: float | None = None,
    ) -> tuple[int, str] | None:
        """Check whether a follow-up matches a recently closed staff_todo case for the same reader."""
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            return self._find_recent_closed_case_locked(
                account_id=account_id,
                reader_id=reader_id,
                merged_text=merged_text,
                reopen_window_seconds=reopen_window_seconds,
                now_epoch=now_val,
            )

    def reopen_recent_closed_staff_case_if_matching(
        self,
        *,
        account_id: str,
        reader_id: str,
        merged_text: str,
        source_batch_id: int | None = None,
        source_event_seq: int | None = None,
        reopen_window_seconds: float = DEFAULT_CLOSED_REOPEN_WINDOW_SECONDS,
        now_epoch: float | None = None,
    ) -> StaffCaseSnapshot | None:
        """Reopen and append to a recently closed matching case instead of creating a disconnected orphan case."""
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            matched = self._find_recent_closed_case_locked(
                account_id=account_id,
                reader_id=reader_id,
                merged_text=merged_text,
                reopen_window_seconds=reopen_window_seconds,
                now_epoch=now_val,
            )
            if matched is None:
                return None
            case_id, _ = matched
            now_utc = _utc_iso(now_val)
            body = merged_text.strip()
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE staff_cases
                    SET status = 'open',
                        closed_at_utc = NULL,
                        closed_by = '',
                        resolution_note = '',
                        latest_message = ?,
                        updated_at_epoch = ?,
                        updated_at_utc = ?
                    WHERE case_id = ?
                    """,
                    (body, now_val, now_utc, case_id),
                )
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
            row = self._conn.execute("SELECT * FROM staff_cases WHERE case_id = ?", (case_id,)).fetchone()
            return self._row_to_case(row) if row is not None else None

    def auto_close_stale_replied_cases(
        self,
        *,
        timeout_seconds: float = DEFAULT_AUTO_CLOSE_REPLIED_SECONDS,
        now_epoch: float | None = None,
    ) -> int:
        """Auto-close `replied` cases when no reader follow-up arrived within timeout_seconds."""
        if timeout_seconds <= 0:
            return 0
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            now_utc = _utc_iso(now_val)
            cutoff = now_val - float(timeout_seconds)
            with self._conn:
                cursor = self._conn.execute(
                    """
                    UPDATE staff_cases
                    SET status = 'closed',
                        closed_at_utc = ?,
                        closed_by = 'auto:timeout',
                        updated_at_epoch = ?,
                        updated_at_utc = ?,
                        resolution_note = CASE
                            WHEN TRIM(resolution_note) = '' THEN '超24小时无追问自动结案'
                            ELSE resolution_note
                        END
                    WHERE status = 'replied' AND updated_at_epoch <= ?
                      AND NOT (needs_campus = 1 AND campus IS NULL)
                    """,
                    (now_utc, now_val, now_utc, cutoff),
                )
                return int(cursor.rowcount)

    def mark_staff_case_replied(
        self,
        case_id: int,
        reply_content: str = "",
        *,
        operator_username: str = "",
        expected_department: str | None = None,
        now_epoch: float | None = None,
        attachment_id: int | None = None,
    ) -> bool:
        """Append librarian reply and mark an open case as `replied` (handled, awaiting reader)."""
        text = (reply_content or "").strip()
        if not text and attachment_id is not None:
            text = "[图片回复]"
        if not text:
            return False
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            return self._mark_staff_case_replied_locked(
                case_id, text, operator_username, expected_department, now_epoch, attachment_id,
            )

    def _mark_staff_case_replied_locked(
        self, case_id: int, text: str, operator_username: str, expected_department: str | None,
        now_epoch: float | None, attachment_id: int | None,
        reader_event_snapshot: int | None = None,
    ) -> bool:
        if expected_department is not None and not self.can_access_case(case_id, expected_department):
            return False
        row = self._conn.execute(
            "SELECT account_id, reader_id, status, needs_campus, campus FROM staff_cases WHERE case_id = ?", (case_id,)
        ).fetchone()
        if row is None:
            return False
        now_val = float(self._clock() if now_epoch is None else now_epoch)
        now_utc = _utc_iso(now_val)
        prev_status = str(row["status"])
        has_new_reader_message = reader_event_snapshot is not None and self._conn.execute(
            f"""SELECT 1 FROM inbound_events AS ie
                WHERE ie.account_id = ? AND ie.reader_id = ? AND ie.seq > ?
                  AND LOWER(ie.msg_type) <> 'event' AND ie.event = ''
                  AND {_UNIQUE_EVENT_CASE_SQL} = ? LIMIT 1""",
            (row["account_id"], row["reader_id"], reader_event_snapshot, case_id),
        ).fetchone() is not None
        next_status = (
            prev_status if has_new_reader_message
            else "closed" if prev_status == "closed"
            else "open" if row["needs_campus"] and row["campus"] is None
            else "replied"
        )
        self._conn.execute(
            """
            INSERT INTO staff_case_messages(
                case_id, sender_role, content, operator_username,
                attachment_id, created_at_epoch, created_at_utc
            ) VALUES (?, 'staff', ?, ?, ?, ?, ?)
            """,
            (case_id, text, operator_username.strip(), attachment_id, now_val, now_utc),
        )
        if prev_status == "ignored":
            self._conn.execute(
                """
                UPDATE staff_cases
                SET status = ?,
                    closed_at_utc = NULL,
                    closed_by = '',
                    resolution_note = '',
                    updated_at_epoch = ?,
                    updated_at_utc = ?
                WHERE case_id = ?
                """,
                (next_status, now_val, now_utc, case_id),
            )
            self._set_case_events_ignored_locked(case_id, ignored_at_epoch=None, ignored_by="")
        else:
            self._conn.execute(
                """
                UPDATE staff_cases
                SET status = ?, updated_at_epoch = ?, updated_at_utc = ?
                WHERE case_id = ?
                """,
                (next_status, now_val, now_utc, case_id),
            )
        if attachment_id is not None:
            self._conn.execute(
                "UPDATE media_attachments SET case_id = ? WHERE attachment_id = ?",
                (case_id, int(attachment_id)),
            )
        return True

    def _set_case_events_ignored_locked(
        self,
        case_id: int,
        *,
        ignored_at_epoch: float | None,
        ignored_by: str,
    ) -> None:
        """Sync only unambiguous links within the case owner's history."""
        self._conn.execute(
            f"""UPDATE inbound_events AS ie
            SET ignored_by = CASE WHEN :stamp IS NULL THEN '' WHEN ignored_at_epoch IS NULL THEN :actor ELSE ignored_by END,
                ignored_at_epoch = CASE WHEN :stamp IS NULL THEN NULL ELSE COALESCE(ignored_at_epoch, :stamp) END
            WHERE (ie.account_id, ie.reader_id) = (SELECT account_id, reader_id FROM staff_cases WHERE case_id = :cid)
              AND (ie.batch_id IS NULL OR EXISTS (
                  SELECT 1 FROM merge_batches b WHERE b.batch_id = ie.batch_id
                    AND b.account_id = ie.account_id AND b.reader_id = ie.reader_id))
              AND {_UNIQUE_EVENT_CASE_SQL} = :cid""",
            {"stamp": ignored_at_epoch, "actor": ignored_by.strip(), "cid": case_id},
        )

    @staticmethod
    def _check_ignore_version(current: str | None, submitted: str | None) -> None:
        if current is not None and submitted is None:
            raise IgnoreConfirmationRequired
        if current != submitted:
            raise StaleIgnoreConfirmation

    def ignore_staff_case(
        self,
        case_id: int,
        *,
        reason: str = "",
        ignored_by: str = "",
        ignore_version: str | None = None,
        expected_department: str | None = None,
        now_epoch: float | None = None,
    ) -> StaffCaseSnapshot | None:
        """Mark an open/replied staff case as ignored (excluded from KPIs and 72h follow-up)."""
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            target = self._conn.execute(
                f"""SELECT {_IGNORE_VERSION_SQL} FROM staff_cases AS linked
                   WHERE case_id = ? AND status IN ('open', 'replied')
                     AND (? IS NULL OR department = NULLIF(?, ''))""",
                (int(case_id), expected_department, expected_department),
            ).fetchone()
            if target is None:
                return None
            self._check_ignore_version(target["ignore_version"], ignore_version)
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            now_utc = _utc_iso(now_val)
            clean_reason = reason.strip()[:500]
            clean_operator = ignored_by.strip()[:64]
            self._conn.execute(
                """
                UPDATE staff_cases
                SET status = 'ignored', ignore_revision = ignore_revision + 1,
                    closed_at_utc = ?, updated_at_epoch = ?, updated_at_utc = ?,
                    resolution_note = ?, closed_by = ?
                WHERE case_id = ?
                """,
                (now_utc, now_val, now_utc, clean_reason, clean_operator, int(case_id)),
            )
            self._set_case_events_ignored_locked(
                int(case_id), ignored_at_epoch=now_val, ignored_by=clean_operator,
            )
            row = self._conn.execute(
                "SELECT * FROM staff_cases WHERE case_id = ?", (int(case_id),)
            ).fetchone()
            return self._row_to_case(row) if row is not None else None

    def restore_ignored_staff_case(
        self,
        case_id: int,
        *,
        ignore_version: str | None = None,
        expected_department: str | None = None,
        now_epoch: float | None = None,
    ) -> StaffCaseSnapshot | None:
        """Restore an ignored staff case back to open and clear ignored flags on its events."""
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            target = self._conn.execute(
                f"""SELECT {_IGNORE_VERSION_SQL} FROM staff_cases AS linked
                    WHERE case_id = ? AND status = 'ignored'
                      AND (? IS NULL OR department = NULLIF(?, ''))""",
                (case_id, expected_department, expected_department),
            ).fetchone()
            if target is None:
                return None
            self._check_ignore_version(target["ignore_version"], ignore_version)
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            self._conn.execute(
                """UPDATE staff_cases SET status = 'open', ignore_revision = ignore_revision + 1,
                       closed_at_utc = NULL, closed_by = '', resolution_note = '',
                       updated_at_epoch = ?, updated_at_utc = ? WHERE case_id = ?""",
                (now_val, _utc_iso(now_val), case_id),
            )
            self._set_case_events_ignored_locked(case_id, ignored_at_epoch=None, ignored_by="")
            row = self._conn.execute(
                "SELECT * FROM staff_cases WHERE case_id = ?", (int(case_id),)
            ).fetchone()
            return self._row_to_case(row) if row is not None else None

    def close_staff_case(
        self,
        case_id: int,
        *,
        resolution_note: str = "",
        closed_by: str = "",
        expected_department: str | None = None,
        now_epoch: float | None = None,
    ) -> StaffCaseSnapshot | None:
        """Mark a staff case resolved on the Dashboard so later questions take normal flow."""
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            now_utc = _utc_iso(now_val)
            clean_note = resolution_note.strip()
            clean_operator = closed_by.strip()
            with self._conn:
                cursor = self._conn.execute(
                    """
                    UPDATE staff_cases
                    SET status = 'closed',
                        closed_at_utc = ?,
                        updated_at_epoch = ?,
                        updated_at_utc = ?,
                        resolution_note = ?,
                        closed_by = ?
                    WHERE case_id = ? AND status IN ('open', 'replied') AND (? IS NULL OR department = ?)
                    """,
                    (now_utc, now_val, now_utc, clean_note, clean_operator, case_id,
                     expected_department, expected_department),
                )
                if cursor.rowcount > 0 and clean_note:
                    self._conn.execute(
                        """
                        INSERT INTO staff_case_messages(
                            case_id, sender_role, content, operator_username, created_at_epoch, created_at_utc
                        ) VALUES (?, 'staff', ?, ?, ?, ?)
                        """,
                        (case_id, clean_note, clean_operator, now_val, now_utc),
                    )
                if cursor.rowcount == 0 and expected_department is not None:
                    return None
            row = self._conn.execute("SELECT * FROM staff_cases WHERE case_id = ?", (case_id,)).fetchone()
            return self._row_to_case(row) if row is not None else None

    @overload
    def list_staff_cases(
        self,
        *,
        limit: int = 20,
        status: str | None = None,
        before: tuple[float, int] | None = None,
        with_has_more: Literal[False] = False,
    ) -> list[dict[str, Any]]: ...

    @overload
    def list_staff_cases(
        self,
        *,
        limit: int = 20,
        status: str | None = None,
        before: tuple[float, int] | None = None,
        with_has_more: Literal[True],
    ) -> tuple[list[dict[str, Any]], bool]: ...

    def list_staff_cases(
        self,
        *,
        limit: int = 20,
        status: str | None = None,
        before: tuple[float, int] | None = None,
        with_has_more: bool = False,
    ) -> list[dict[str, Any]] | tuple[list[dict[str, Any]], bool]:
        bounded = max(1, min(limit, 200))
        filters = []
        params: list[Any] = []
        if status:
            filters.append("status = ?")
            params.append(status)
        if before is not None:
            filters.append("(updated_at_epoch, case_id) < (?, ?)")
            params.extend(before)
        where_sql = "WHERE " + " AND ".join(filters) if filters else ""
        params.append(bounded + int(with_has_more))
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM staff_cases
                {where_sql}
                ORDER BY updated_at_epoch DESC, case_id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
            has_more = len(rows) > bounded
            if has_more:
                rows.pop()
            cases = [self._row_to_case(row).to_dict() for row in rows]
            if not cases:
                return (cases, False) if with_has_more else cases
            case_ids = [int(item["case_id"]) for item in cases]
            placeholders = ",".join("?" for _ in case_ids)
            msgs_by_case: dict[int, list[dict[str, Any]]] = {cid: [] for cid in case_ids}
            msg_rows = self._conn.execute(
                f"""
                SELECT case_id, item_id, batch_id, event_seq, sender_role, content,
                       operator_username, attachment_id, link_meta_json, created_at_utc
                FROM staff_case_messages
                WHERE case_id IN ({placeholders}) AND sender_role <> 'transfer'
                ORDER BY item_id ASC
                """,
                case_ids,
            ).fetchall()
            att_by_id = self._load_public_attachments_by_ids_locked(
                int(mrow["attachment_id"])
                for mrow in msg_rows
                if mrow["attachment_id"] is not None
            )
            for mrow in msg_rows:
                cid = int(mrow["case_id"])
                m_att_id = int(mrow["attachment_id"]) if mrow["attachment_id"] is not None else None
                m_att = att_by_id.get(m_att_id) if m_att_id is not None else None
                msgs_by_case[cid].append(
                    {
                        "item_id": mrow["item_id"],
                        "batch_id": mrow["batch_id"],
                        "event_seq": mrow["event_seq"],
                        "sender_role": mrow["sender_role"],
                        "content": mrow["content"],
                        "operator_username": mrow["operator_username"],
                        "created_at_utc": mrow["created_at_utc"],
                        "link_meta": parse_link_metadata_json(mrow["link_meta_json"]),
                        "attachment": dict(m_att) if m_att is not None else None,
                    }
                )
            for item in cases:
                item["messages"] = msgs_by_case.get(int(item["case_id"]), [])
            return (cases, has_more) if with_has_more else cases

    def get_staff_case_with_messages(self, case_id: int) -> dict[str, Any] | None:
        """Fetch a single staff case with its full chronological message thread in 2 queries."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM staff_cases WHERE case_id = ?",
                (int(case_id),),
            ).fetchone()
            if row is None:
                return None
            item = self._row_to_case(row).to_dict()
            msgs = self._conn.execute(
                """
                SELECT item_id, batch_id, event_seq, sender_role, content,
                       operator_username, attachment_id, link_meta_json, created_at_utc
                FROM staff_case_messages
                WHERE case_id = ? AND sender_role <> 'transfer'
                ORDER BY item_id ASC
                """,
                (int(case_id),),
            ).fetchall()
            att_by_id = self._load_public_attachments_by_ids_locked(
                int(m["attachment_id"]) for m in msgs if m["attachment_id"] is not None
            )
            item["messages"] = [
                {
                    "item_id": m["item_id"],
                    "batch_id": m["batch_id"],
                    "event_seq": m["event_seq"],
                    "sender_role": m["sender_role"],
                    "content": m["content"],
                    "operator_username": m["operator_username"],
                    "created_at_utc": m["created_at_utc"],
                    "link_meta": parse_link_metadata_json(m["link_meta_json"]),
                    "attachment": (
                        dict(att_by_id[int(m["attachment_id"])])
                        if m["attachment_id"] is not None and int(m["attachment_id"]) in att_by_id
                        else None
                    ),
                }
                for m in msgs
            ]
            return item
