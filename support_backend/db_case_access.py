"""Case access operations for the SQLite support store."""

from __future__ import annotations

from typing import Any
from .auth import DEPARTMENT_LABELS
from .schema import utc_iso as _utc_iso
from .db_common import INBOX_FILTER_ALL
from .db_inbox_sql import (
    _EVENT_CASE_LINKS_SQL,
    _STAFF_REPLY_CASE_SQL,
    _INBOX_ROW_REPLY_MATCH_SQL,
    _inbox_session_ctes,
    _MEDIA_BATCH_FINISHED_WITHOUT_CASE_SQL,
)


class CaseAccess:
    def _staff_takeover_owner_matches_locked(
        self,
        account_id: str,
        reader_id: str,
        batch_id: int | None,
        *,
        transfer_event_seq: int | None = None,
        run_case_id: int | None = None,
        new_case_at: float | None = None,
    ) -> bool:
        if not account_id:
            return False
        # Case creation can reclaim up to five images after setting the target batch's case ID.
        reclaim_sql = _MEDIA_BATCH_FINISHED_WITHOUT_CASE_SQL.format(batch_id_expr="ma.batch_id")
        return self._conn.execute(
            f"""WITH reclaimed_attachments AS (
                   SELECT ma.attachment_id
                   FROM inbound_events AS ie
                   JOIN media_attachments AS ma ON ma.event_seq = ie.seq
                   WHERE :reclaim_since IS NOT NULL
                     AND ie.account_id = :account AND ie.reader_id = :reader
                     AND ie.context_consumed_at_epoch IS NULL
                     AND ie.received_at_epoch >= (
                         SELECT MAX(first_received_at_epoch, :reclaim_since)
                         FROM merge_batches WHERE batch_id = :batch
                     )
                     AND ie.batch_id IS NULL AND ie.staff_case_id IS NULL
                     AND ma.direction = 'inbound' AND ma.account_id = :account AND ma.reader_id = :reader
                     AND ma.case_id IS NULL
                     AND (ma.batch_id IS NULL OR (ma.batch_id <> :batch AND {reclaim_sql}))
                   ORDER BY ma.attachment_id LIMIT 5
               ), target_attachments AS (
                   SELECT attachment_id, account_id, reader_id, event_seq, batch_id, case_id
                   FROM media_attachments
                   WHERE (batch_id = :batch AND direction = 'inbound') OR event_seq = :transfer_event
                      OR event_seq IN (SELECT seq FROM inbound_events WHERE batch_id = :batch)
                      OR attachment_id IN (SELECT attachment_id FROM reclaimed_attachments)
               ), event_links(seq) AS (
                   SELECT seq FROM inbound_events WHERE batch_id = :batch
                   UNION SELECT event_seq FROM batch_messages WHERE batch_id = :batch
                   UNION SELECT event_seq FROM target_attachments WHERE event_seq IS NOT NULL
               ), target_events AS (
                   SELECT links.seq, ie.account_id, ie.reader_id, ie.batch_id, ie.staff_case_id
                   FROM event_links AS links LEFT JOIN inbound_events AS ie ON ie.seq = links.seq
               ), batch_links(batch_id) AS (
                   SELECT :batch WHERE :batch IS NOT NULL
                   UNION SELECT batch_id FROM target_events WHERE batch_id IS NOT NULL
                   UNION SELECT batch_id FROM batch_messages WHERE event_seq IN (SELECT seq FROM target_events)
                   UNION SELECT batch_id FROM target_attachments WHERE batch_id IS NOT NULL
               ), target_batches AS (
                   SELECT mb.account_id, mb.reader_id, mb.staff_case_id
                   FROM batch_links AS links LEFT JOIN merge_batches AS mb ON mb.batch_id = links.batch_id
               ), case_links(case_id) AS (
                   SELECT :run_case
                   UNION ALL SELECT staff_case_id FROM target_batches
                   UNION ALL SELECT staff_case_id FROM target_events
                   UNION ALL SELECT case_id FROM target_attachments
                   UNION ALL SELECT case_id FROM staff_cases WHERE source_event_seq IN (SELECT seq FROM target_events)
                   UNION ALL SELECT case_id FROM staff_cases WHERE source_batch_id = :batch
                   UNION ALL SELECT case_id FROM staff_case_messages WHERE event_seq IN (SELECT seq FROM target_events)
                   UNION ALL SELECT case_id FROM staff_case_messages
                       WHERE batch_id = :batch OR attachment_id IN (SELECT attachment_id FROM target_attachments)
               ), owners(account_id, reader_id) AS (
                   SELECT account_id, reader_id FROM target_batches
                   UNION ALL SELECT account_id, reader_id FROM target_events
                   UNION ALL SELECT account_id, reader_id FROM target_attachments
                   UNION ALL SELECT sc.account_id, sc.reader_id FROM case_links AS links
                       LEFT JOIN staff_cases AS sc ON sc.case_id = links.case_id WHERE links.case_id IS NOT NULL
               )
               SELECT 1 FROM owners WHERE (account_id, reader_id) IS NOT (:account, :reader) LIMIT 1""",
            {
                "account": account_id,
                "reader": reader_id,
                "batch": batch_id,
                "transfer_event": transfer_event_seq,
                "run_case": run_case_id,
                "reclaim_since": (
                    new_case_at - self.context_media_window_seconds
                    if new_case_at is not None and self.context_media_window_seconds > 0 else None
                ),
            },
        ).fetchone() is None

    def escalate_inbound_event_to_staff_case(
        self,
        seq: int,
        *,
        operator_username: str = "",
        expected_department: str | None = None,
        now_epoch: float | None = None,
        batch_seqs: tuple[int, ...] | None = None,
    ) -> dict[str, Any] | None:
        """Create (or restore) an open `staff_todo` case for an inbound text event or its group."""
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            if not self._inbox_group_matches_locked(seq, batch_seqs, now_epoch=now_epoch):
                return None
            member_seqs = batch_seqs or (seq,)
            placeholders = ",".join("?" for _ in member_seqs)
            rows = self._conn.execute(
                f"""
                SELECT seq, account_id, reader_id, msg_type, content, filter_category, batch_id
                FROM inbound_events
                WHERE seq IN ({placeholders})
                  AND reader_id <> ''
                  AND LOWER(msg_type) <> 'event'
                  AND event = ''
                ORDER BY seq
                """,
                member_seqs,
            ).fetchall()
            if (len(rows) != len(member_seqs)
                or any(str(row["filter_category"] or "").strip().lower() == "gray_enroll" for row in rows)
                or not any(str(row["msg_type"]).lower() == "text" and str(row["content"] or "").strip() for row in rows)):
                return None
            row = rows[-1]
            content = str(row["content"] or "").strip()
            case_ids = self._inbox_member_case_ids_locked(member_seqs)
            if case_ids is None or len(case_ids) != 1:
                return None
            existing_case_id = next(iter(case_ids))
            if expected_department is not None:
                if existing_case_id is None and expected_department != "circulation":
                    return None
                if existing_case_id is not None and not self.can_access_case(existing_case_id, expected_department):
                    return None
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            now_utc = _utc_iso(now_val)
            with self._conn:
                if existing_case_id is not None:
                    if self._conn.execute(
                        "SELECT 1 FROM staff_cases WHERE case_id = ? AND status = 'ignored' AND lower(trim(case_kind)) = 'emergency'",
                        (existing_case_id,),
                    ).fetchone() is not None:
                        return None  # Emergency restore requires its own confirmation.
                    self._conn.execute(
                        """
                        UPDATE staff_cases
                        SET status = 'open', ignore_revision = ignore_revision + 1,
                            closed_at_utc = NULL,
                            closed_by = '',
                            resolution_note = '',
                            updated_at_epoch = ?,
                            updated_at_utc = ?
                        WHERE case_id = ? AND status = 'ignored'
                        """,
                        (now_val, now_utc, existing_case_id),
                    )
                    self._clear_inbox_member_ignores_locked(member_seqs)
                    return {
                        "seq": int(seq),
                        "case_id": existing_case_id,
                        "already_existed": True,
                    }
                batch_id = row["batch_id"]
                if not self._staff_takeover_owner_matches_locked(
                    row["account_id"], row["reader_id"], batch_id, new_case_at=now_val,
                ):
                    return None
                if batch_id is not None:
                    _, batch_text = self._ordered_batch_texts_locked(batch_id)
                    content = batch_text or "\n".join(str(member["content"] or "").strip() for member in rows)
                case_id = self._create_staff_case_locked(
                    account_id=str(row["account_id"] or "default"),
                    reader_id=str(row["reader_id"]),
                    summary=content[:120],
                    latest_message=content,
                    source_batch_id=batch_id,
                    source_event_seq=int(seq),
                    case_kind="staff_todo",
                    now_val=now_val,
                    now_utc=now_utc,
                )
                if batch_id is not None:
                    self._conn.execute(
                        """UPDATE merge_batches
                           SET status = 'flushed', route_stage = 'staff_case_appended',
                               merged_text = ?, flushed_at_epoch = ?, generation = generation + 1
                           WHERE batch_id = ? AND (status IN ('open', 'processing', 'queued')
                               OR (status = 'flushed' AND route_stage = 'ready_for_triage'))""",
                        (content, now_val, batch_id),
                    )
                self._clear_inbox_member_ignores_locked(member_seqs)
            return {
                "seq": int(seq),
                "case_id": case_id,
                "already_existed": False,
            }

    def escalate_triage_run_to_staff_case(
        self,
        run_id: int,
        *,
        operator_username: str = "",
        now_epoch: float | None = None,
    ) -> dict[str, Any] | None:
        """Create an open `staff_todo` case from a triage run and record `triage_feedback`."""
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            batch_row = self._current_triage_batch_locked(run_id)
            if batch_row is None:
                return None
            bid = batch_row["batch_id"]
            account_id = batch_row["account_id"]
            reader_id = batch_row["reader_id"]
            merged_text = str(batch_row["merged_text"] or "").strip()
            if not reader_id.strip() or not merged_text:
                return None
            run_case_id = batch_row["run_case_id"]
            existing_case_id = run_case_id if run_case_id is not None else batch_row["staff_case_id"]
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            if not self._staff_takeover_owner_matches_locked(
                account_id, reader_id, bid, run_case_id=run_case_id,
                new_case_at=now_val if existing_case_id is None else None,
            ):
                return None
            seq_rows = self._conn.execute(
                """
                SELECT seq FROM inbound_events WHERE batch_id = ?
                UNION
                SELECT event_seq AS seq FROM batch_messages WHERE batch_id = ?
                ORDER BY seq ASC
                """,
                (bid, bid),
            ).fetchall()
            target_seqs = [int(r["seq"]) for r in seq_rows if r["seq"] is not None]
            source_seq = target_seqs[-1] if target_seqs else None

            now_utc = _utc_iso(now_val)
            already_existed = existing_case_id is not None
            if existing_case_id is not None:
                case_id = existing_case_id
                self._conn.execute(
                    """
                    UPDATE staff_cases
                    SET status = 'open', ignore_revision = ignore_revision + 1,
                        closed_at_utc = NULL,
                        closed_by = '',
                        resolution_note = '',
                        updated_at_epoch = ?,
                        updated_at_utc = ?
                    WHERE case_id = ? AND status = 'ignored'
                    """,
                    (now_val, now_utc, case_id),
                )
            else:
                case_id = self._create_staff_case_locked(
                    account_id=account_id,
                    reader_id=reader_id,
                    summary=merged_text[:120],
                    latest_message=merged_text,
                    source_batch_id=bid,
                    source_event_seq=source_seq,
                    case_kind="staff_todo",
                    now_val=now_val,
                    now_utc=now_utc,
                )
            self._conn.execute(
                "UPDATE triage_runs SET staff_case_id = ? WHERE run_id = ?",
                (case_id, int(run_id)),
            )
            self._conn.execute(
                "UPDATE merge_batches SET staff_case_id = ? WHERE batch_id = ?",
                (case_id, bid),
            )
            if target_seqs:
                ph = ",".join("?" for _ in target_seqs)
                self._conn.execute(
                    f"""
                    UPDATE inbound_events
                    SET staff_case_id = ?, ignored_at_epoch = NULL, ignored_by = ''
                    WHERE seq IN ({ph})
                    """,
                    (case_id, *target_seqs),
                )
            fb_res = self._upsert_triage_feedback_locked(
                run_id=int(run_id),
                expected_route="staff_action",
                note="",
                operator_username=operator_username,
                now_val=now_val,
                now_utc=now_utc,
                preserve_existing_note=True,
            )
            return {
                "run_id": int(run_id),
                "batch_id": bid,
                "case_id": case_id,
                "already_existed": already_existed,
                "revoked_rule_id": fb_res.get("revoked_rule_id") if fb_res else None,
            }

    def can_access_case(self, case_id: int, department: str | None) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT department FROM staff_cases WHERE case_id = ?", (case_id,)
            ).fetchone()
            return row is not None and (department is None or bool(department) and row["department"] == department)

    def _event_case_ids_locked(self, event_seq: int) -> list[int] | None:
        """Return linked case IDs, or None if any link has invalid ownership."""
        rows = self._conn.execute(
            f"""SELECT sc.case_id, (sc.account_id, sc.reader_id) IS (ie.account_id, ie.reader_id) AS same_owner
                FROM inbound_events ie JOIN staff_cases sc ON sc.case_id IN ({_EVENT_CASE_LINKS_SQL})
                WHERE ie.seq = :seq
                UNION ALL SELECT NULL, 0 FROM inbound_events ie
                LEFT JOIN merge_batches b ON b.batch_id = ie.batch_id
                WHERE ie.seq = :seq AND (
                    (ie.batch_id IS NOT NULL AND (b.account_id, b.reader_id) IS NOT (ie.account_id, ie.reader_id))
                    OR (ie.staff_case_id IS NOT NULL AND NOT EXISTS (
                        SELECT 1 FROM staff_cases WHERE case_id = ie.staff_case_id))
                    OR (b.staff_case_id IS NOT NULL AND NOT EXISTS (
                        SELECT 1 FROM staff_cases WHERE case_id = b.staff_case_id)))""",
            {"seq": event_seq},
        )
        ids = []
        for row in rows:
            if not row["same_owner"]:
                return None
            ids.append(int(row["case_id"]))
        return ids

    def _inbox_member_case_ids_locked(self, member_seqs: tuple[int, ...]) -> set[int | None] | None:
        case_ids: set[int | None] = set()
        for seq in member_seqs:
            links = self._event_case_ids_locked(seq)
            if links is None or len(links) > 1:
                return None
            case_ids.add(links[0] if links else None)
        return case_ids

    def can_access_inbox_event(self, event_seq: int, department: str | None, *, write: bool = False) -> bool:
        with self._lock:
            event = self._conn.execute(
                "SELECT 1 FROM inbound_events WHERE seq = ? AND reader_id <> '' AND event = '' AND LOWER(msg_type) <> 'event'",
                (event_seq,),
            ).fetchone()
            if event is None:
                return False
            if not write:
                return True
            ids = self._event_case_ids_locked(event_seq)
            if ids is None or len(ids) > 1:
                return False
            if department is None:
                return True
            return self.can_access_case(ids[0], department) if ids else department == "circulation"

    def can_access_attachment(self, attachment_id: int, department: str | None) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT case_id, event_seq, direction FROM media_attachments WHERE attachment_id = ?", (attachment_id,)
            ).fetchone()
            if row is None:
                return False
            if department is None or (row["event_seq"] is not None and row["direction"] == "inbound"):
                return True
            if self._conn.execute(
                """SELECT 1 FROM outbound_replies
                   WHERE attachment_id = ? AND (
                       status = 'sent'
                       OR (trigger_kind = 'staff_dashboard_reply' AND outbox_case_id IS NULL AND status = 'failed')
                   ) LIMIT 1""",
                (attachment_id,),
            ).fetchone() is not None:
                return True
            case_ids = {int(item["case_id"]) for item in self._conn.execute(
                "SELECT case_id FROM staff_case_messages WHERE attachment_id = ?", (attachment_id,)
            ).fetchall()}
            case_ids.update(
                int(item["case_id"])
                for item in self._conn.execute(
                    f"""SELECT {_STAFF_REPLY_CASE_SQL} AS case_id FROM outbound_replies AS o
                        WHERE attachment_id = ? AND status <> 'sent'""",
                    (attachment_id,),
                )
                if item["case_id"] is not None
            )
            if row["case_id"] is not None:
                case_ids.add(int(row["case_id"]))
            if row["event_seq"] is not None:
                event_case_ids = self._event_case_ids_locked(int(row["event_seq"]))
                if event_case_ids is None:
                    return False
                case_ids.update(event_case_ids)
            if case_ids:
                return all(self.can_access_case(case_id, department) for case_id in case_ids)
            return department == "circulation" and row["event_seq"] is not None

    def _transfer_staff_case_locked(
        self, case_id: int, *, expected_department: str | None, target_department: str,
        actor: str, reason: str, is_admin: bool, now_val: float, expected_version: int | None,
    ) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT account_id, reader_id, department, transfer_version FROM staff_cases WHERE case_id = ?", (case_id,)
        ).fetchone()
        if row is None:
            return None
        current = str(row["department"])
        reason = reason.strip()
        if (target_department not in DEPARTMENT_LABELS or current not in DEPARTMENT_LABELS
            or current == target_department or not actor.strip() or len(reason) > 500
            or (not is_admin and (not expected_department or expected_department != current))
            or (expected_department is not None and expected_department != current)
            or (expected_version is not None and expected_version != int(row["transfer_version"]))
            or (current != "circulation" and (target_department != "circulation" or not reason))
            or (current == "circulation" and target_department == "circulation")):
            return None
        if self._campus_question_sending_locked(case_id, row["account_id"], row["reader_id"]):
            return None
        cursor = self._conn.execute(
            "UPDATE staff_cases SET department = ?, transfer_version = transfer_version + 1 WHERE case_id = ? AND department = ? AND transfer_version = ?",
            (target_department, case_id, current, int(row["transfer_version"])),
        )
        if cursor.rowcount != 1:
            return None
        stamp = _utc_iso(now_val)
        self._conn.execute(
            """INSERT INTO staff_case_transfers
               (case_id, from_department, to_department, actor, reason, created_at_epoch, created_at_utc)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (case_id, current, target_department, actor.strip(), reason, now_val, stamp),
        )
        self._conn.execute(
            """INSERT INTO staff_case_messages
               (case_id, sender_role, content, operator_username, created_at_epoch, created_at_utc)
               VALUES (?, 'transfer', ?, ?, ?, ?)""",
            (case_id, target_department, actor.strip(), now_val, stamp),
        )
        return {"case_id": case_id, "from_department": current, "to_department": target_department}

    def transfer_staff_case(
        self, case_id: int, *, expected_department: str | None, target_department: str,
        actor: str, reason: str = "", is_admin: bool = False, expected_version: int | None = None,
    ) -> dict[str, Any] | None:
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            return self._transfer_staff_case_locked(
                case_id, expected_department=expected_department, target_department=target_department,
                actor=actor, reason=reason, is_admin=is_admin, now_val=float(self._clock()), expected_version=expected_version,
            )

    def transfer_inbox_event(
        self, event_seq: int, *, expected_department: str | None, target_department: str,
        actor: str, reason: str = "", is_admin: bool = False, expected_version: int | None = None,
        batch_seqs: tuple[int, ...] | None = None,
    ) -> dict[str, Any] | None:
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            if not self._inbox_group_matches_locked(event_seq, batch_seqs):
                return None
            member_seqs = batch_seqs or (event_seq,)
            placeholders = ",".join("?" for _ in member_seqs)
            events = self._conn.execute(
                f"""SELECT seq, account_id, reader_id, batch_id, msg_type, content,
                       link_meta_json, received_at_epoch, expires_at_epoch
                   FROM inbound_events WHERE seq IN ({placeholders}) AND reader_id <> '' AND event = ''
                   AND LOWER(msg_type) <> 'event' AND lower(trim(filter_category)) <> 'gray_enroll'
                   ORDER BY seq""",
                member_seqs,
            ).fetchall()
            if len(events) != len(member_seqs):
                return None
            now_val = float(self._clock())
            if any((event["expires_at_epoch"] is not None and event["expires_at_epoch"] <= now_val)
                or (self.retention_seconds > 0 and event["received_at_epoch"] < now_val - self.retention_seconds)
                for event in events):
                return None
            case_ids = self._inbox_member_case_ids_locked(member_seqs)
            if case_ids is None or len(case_ids) != 1:
                return None
            case_id = next(iter(case_ids))
            event = events[-1]
            if case_id is None:
                if ((not is_admin and expected_department != "circulation")
                    or expected_department not in (None, "circulation")
                    or target_department not in DEPARTMENT_LABELS or target_department == "circulation"
                    or expected_version not in (None, 0)
                    or not actor.strip() or len(reason.strip()) > 500):
                    return None
                batch_id = event["batch_id"]
                if not self._staff_takeover_owner_matches_locked(
                    event["account_id"], event["reader_id"], batch_id,
                    transfer_event_seq=event_seq, new_case_at=now_val,
                ):
                    return None
                content = str(event["content"] or "").strip()
                if batch_id is not None:
                    _, batch_text = self._ordered_batch_texts_locked(batch_id)
                    content = batch_text or "\n".join(str(member["content"] or "").strip() for member in events).strip()
                if not content and any(str(member["msg_type"]).lower() == "image" for member in events):
                    content = "[图片消息]"
                if not content:
                    return None
                case_id = self._create_staff_case_locked(
                    account_id=str(event["account_id"]), reader_id=str(event["reader_id"]),
                    summary=content[:120], latest_message=content, source_batch_id=batch_id,
                    source_event_seq=event_seq, now_val=now_val, now_utc=_utc_iso(now_val),
                )
                if batch_id is not None:
                    self._conn.execute(
                        """UPDATE merge_batches
                           SET status = 'flushed', route_stage = 'staff_case_appended',
                               merged_text = ?, flushed_at_epoch = ?, generation = generation + 1
                           WHERE batch_id = ? AND (status IN ('open', 'processing', 'queued')
                               OR (status = 'flushed' AND route_stage = 'ready_for_triage'))""",
                        (content, now_val, batch_id),
                    )
                self._conn.execute(
                    "UPDATE media_attachments SET case_id = ? WHERE event_seq = ? AND case_id IS NULL",
                    (case_id, event_seq),
                )
                self._conn.execute(
                    """UPDATE staff_case_messages SET
                       attachment_id = (SELECT attachment_id FROM media_attachments WHERE event_seq = ? LIMIT 1),
                       link_meta_json = ?
                       WHERE case_id = ? AND event_seq = ?""",
                    (event_seq, event["link_meta_json"], case_id, event_seq),
                )
            return self._transfer_staff_case_locked(
                case_id, expected_department=expected_department, target_department=target_department,
                actor=actor, reason=reason, is_admin=is_admin, now_val=now_val, expected_version=expected_version,
            )

    def get_staff_case_target(self, case_id: int) -> dict[str, Any] | None:
        """Return internal routing metadata for a staff case (backend-only, contains reader_id)."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT case_id, account_id, reader_id, case_kind, status, summary, latest_message,
                       department, transfer_version, needs_campus, campus
                FROM staff_cases
                WHERE case_id = ?
                """,
                (int(case_id),),
            ).fetchone()
            if row is None:
                return None
            return {
                "case_id": int(row["case_id"]),
                "account_id": str(row["account_id"]),
                "reader_id": str(row["reader_id"]),
                "case_kind": str(row["case_kind"]),
                "status": str(row["status"]),
                "summary": str(row["summary"]),
                "department": str(row["department"]),
                "transfer_version": int(row["transfer_version"]),
                "needs_campus": bool(row["needs_campus"]),
                "campus": row["campus"],
                "latest_message": str(row["latest_message"]),
            }

    def get_inbox_event_target(
        self, event_seq: int, *, batch_seqs: tuple[int, ...] | None = None,
        reader_event_snapshot: int | None = None,
    ) -> dict[str, Any] | None:
        """Return internal routing metadata for a non-event reader inbox message or group (backend-only)."""
        with self._lock:
            if not self._inbox_group_matches_locked(
                event_seq, batch_seqs, allow_appends=reader_event_snapshot is not None,
            ):
                return None
            member_seqs = batch_seqs or (event_seq,)
            placeholders = ",".join("?" for _ in member_seqs)
            rows = self._conn.execute(
                f"""
                SELECT seq, account_id, reader_id, content, filter_category, received_at_epoch
                FROM inbound_events
                WHERE seq IN ({placeholders})
                  AND reader_id <> ''
                  AND LOWER(msg_type) <> 'event'
                  AND event = ''
                ORDER BY seq
                """,
                member_seqs,
            ).fetchall()
            if len(rows) != len(member_seqs):
                return None
            row = rows[-1]
            if reader_event_snapshot is not None and reader_event_snapshot != event_seq:
                clauses, params = self._retained_inbox_clauses(float(self._clock()))
                clauses.append("ie.account_id = ? AND ie.reader_id = ? AND ie.seq <= ?")
                visible = self._conn.execute(
                    f"""{_inbox_session_ctes(clauses, INBOX_FILTER_ALL)}
                    SELECT 1 FROM session_members WHERE seq = ? AND session_seq = ?""",
                    (*params, row["account_id"], row["reader_id"], reader_event_snapshot, event_seq, reader_event_snapshot),
                ).fetchone()
                if visible is None:
                    return None
            filter_category = str(row["filter_category"] or "").strip().lower()
            if any(str(member["filter_category"] or "").strip().lower() == "gray_enroll" for member in rows):
                filter_category = "gray_enroll"
            case_ids = self._inbox_member_case_ids_locked(member_seqs)
            if case_ids is None:
                return None
            # Shared inbox replies may reach a reader without modifying any private ticket.
            case_id = next(iter(case_ids)) if len(case_ids) == 1 else None
            linked = self.get_staff_case_target(case_id) if case_id is not None else None
            return {
                "seq": int(row["seq"]),
                "account_id": str(row["account_id"]),
                "reader_id": str(row["reader_id"]),
                "content": "" if filter_category == "gray_enroll" else "\n".join(str(member["content"]) for member in rows),
                "filter_category": filter_category,
                "received_at_epoch": float(row["received_at_epoch"]),
                "staff_case_id": case_id,
                "department": linked["department"] if linked else "circulation",
                "transfer_version": linked["transfer_version"] if linked else 0,
            }

    def get_inbox_shadow_reply_target(
        self, event_seq: int, reply_id: int, *, batch_seqs: tuple[int, ...] | None = None,
    ) -> dict[str, Any] | None:
        """Return backend-only metadata for a draft anchored to the event or a valid group member."""
        with self._lock:
            if not self._inbox_group_matches_locked(event_seq, batch_seqs):
                return None
            member_seqs = batch_seqs or (event_seq,)
            if batch_seqs is not None and self._inbox_member_case_ids_locked(member_seqs) is None:
                return None
            placeholders = ",".join("?" for _ in member_seqs)
            row = self._conn.execute(
                f"""
                SELECT ie.seq AS event_seq,
                       ie.batch_id,
                       ie.staff_case_id,
                       o.reply_id,
                       o.account_id,
                       o.reader_id,
                       o.trigger_kind,
                       o.trigger_ref_id,
                       o.content,
                       o.status
                FROM inbound_events AS ie
                JOIN outbound_replies AS o
                  ON {_INBOX_ROW_REPLY_MATCH_SQL}
                WHERE ie.seq IN ({placeholders})
                  AND o.reply_id = ?
                  AND ie.reader_id <> ''
                  AND LOWER(ie.msg_type) <> 'event'
                  AND ie.event = ''
                ORDER BY ie.seq DESC
                LIMIT 1
                """,
                (*member_seqs, reply_id),
            ).fetchone()
            if row is None:
                return None
            return {
                "event_seq": int(row["event_seq"]),
                "reply_id": int(row["reply_id"]),
                "account_id": str(row["account_id"]),
                "reader_id": str(row["reader_id"]),
                "trigger_kind": str(row["trigger_kind"] or ""),
                "trigger_ref_id": int(row["trigger_ref_id"]) if row["trigger_ref_id"] is not None else None,
                "content": str(row["content"] or ""),
                "status": str(row["status"] or ""),
                "batch_id": int(row["batch_id"]) if row["batch_id"] is not None else None,
                "staff_case_id": int(row["staff_case_id"]) if row["staff_case_id"] is not None else None,
            }

    def append_staff_case_reply(
        self,
        case_id: int,
        content: str,
        *,
        operator_username: str = "",
        now_epoch: float | None = None,
    ) -> bool:
        """Record a staff reply message on an open or closed staff case."""
        clean_content = content.strip() if isinstance(content, str) else ""
        if not clean_content:
            return False
        clean_operator = operator_username.strip() if isinstance(operator_username, str) else ""
        with self._lock:
            existing = self._conn.execute(
                "SELECT case_id FROM staff_cases WHERE case_id = ?",
                (int(case_id),),
            ).fetchone()
            if existing is None:
                return False
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            now_utc = _utc_iso(now_val)
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO staff_case_messages(
                        case_id, sender_role, content, operator_username, created_at_epoch, created_at_utc
                    ) VALUES (?, 'staff', ?, ?, ?, ?)
                    """,
                    (int(case_id), clean_content, clean_operator, now_val, now_utc),
                )
                self._conn.execute(
                    """
                    UPDATE staff_cases
                    SET updated_at_epoch = ?, updated_at_utc = ?
                    WHERE case_id = ?
                    """,
                    (now_val, now_utc, int(case_id)),
                )
            return True
