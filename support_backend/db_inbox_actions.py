"""Inbox actions operations for the SQLite support store."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any, Sequence
from .schema import utc_iso as _utc_iso
from .db_common import INBOX_FILTER_ALL, IgnoreConfirmationRequired, StaleIgnoreConfirmation
from .db_inbox_sql import (
    _EVENT_CASE_LINKS_SQL,
    _INBOX_CASE_JOIN_SQL,
    _IGNORE_VERSION_SQL,
    _INBOX_VALID_CASE_LINKS_SQL,
    _INBOX_SESSION_WRITE_FIELDS_SQL,
    _inbox_session_ctes,
)


class InboxActions:
    def _inbox_group_matches_locked(
        self, event_seq: int, batch_seqs: tuple[int, ...] | None, *, now_epoch: float | None = None,
        allow_appends: bool = False,
    ) -> bool:
        """Require all live batch members, or all members through a reply's original anchor."""
        if batch_seqs is None:
            return True
        if len(batch_seqs) < 2 or batch_seqs[-1] != event_seq:
            return False
        now = float(self._clock() if now_epoch is None else now_epoch)
        members = self._inbox_batch_members_locked(event_seq, now, through_seq=event_seq if allow_appends else None)
        return members == batch_seqs

    def _inbox_batch_members_locked(
        self, event_seq: int, now: float, *, through_seq: int | None = None,
    ) -> tuple[int, ...]:
        rows = self._conn.execute(
            """
            SELECT member.seq
            FROM inbound_events AS anchor
            JOIN merge_batches AS mb ON mb.batch_id = anchor.batch_id
              AND (mb.account_id, mb.reader_id) = (anchor.account_id, anchor.reader_id)
            JOIN inbound_events AS member ON member.batch_id = mb.batch_id
            WHERE anchor.seq = :seq AND member.reader_id <> ''
              AND (:through_seq IS NULL OR member.seq <= :through_seq)
              AND LOWER(member.msg_type) <> 'event' AND member.event = ''
              AND (member.expires_at_epoch IS NULL OR member.expires_at_epoch > :now)
              AND (:cutoff IS NULL OR member.received_at_epoch >= :cutoff)
              AND NOT EXISTS (
                  SELECT 1 FROM inbound_events AS ie
                  LEFT JOIN batch_messages AS bm ON bm.event_seq = ie.seq
                  WHERE ie.batch_id = mb.batch_id AND (
                      (ie.account_id, ie.reader_id) IS NOT (mb.account_id, mb.reader_id)
                      OR (bm.batch_id IS NOT NULL AND bm.batch_id <> mb.batch_id)))
              AND NOT EXISTS (
                  SELECT 1 FROM batch_messages AS bm
                  LEFT JOIN inbound_events AS ie ON ie.seq = bm.event_seq
                  WHERE bm.batch_id = mb.batch_id
                    AND (ie.batch_id, ie.account_id, ie.reader_id) IS NOT
                        (mb.batch_id, mb.account_id, mb.reader_id))
            ORDER BY member.seq
            """,
            {"seq": event_seq, "now": now, "through_seq": through_seq,
             "cutoff": now - self.retention_seconds if self.retention_seconds > 0 else None},
        )
        return tuple(row["seq"] for row in rows)

    def _retained_inbox_clauses(self, now: float) -> tuple[list[str], list[Any]]:
        clauses = [
            "ie.reader_id <> ''",
            "LOWER(ie.msg_type) <> 'event'",
            "ie.event = ''",
            "(ie.expires_at_epoch IS NULL OR ie.expires_at_epoch > ?)",
        ]
        params: list[Any] = [now]
        if self.retention_seconds > 0:
            clauses.append("ie.received_at_epoch >= ?")
            params.append(now - self.retention_seconds)
        return clauses, params

    def _inbox_event_has_confirmed_reply_locked(self, account_id: str, reader_id: str, event_seq: int) -> bool:
        clauses, params = self._retained_inbox_clauses(float(self._clock()))
        clauses.append("ie.account_id = ? AND ie.reader_id = ?")
        return self._conn.execute(
            f"""{_inbox_session_ctes(clauses, INBOX_FILTER_ALL)}
            SELECT 1 FROM session_member_progress WHERE seq = ? AND (auto_handled OR staff_handled)""",
            (*params, account_id, reader_id, event_seq),
        ).fetchone() is not None

    def _inbox_session_snapshot_locked(
        self, rows: Sequence[sqlite3.Row], department: str | None, now: float,
    ) -> tuple[str, dict[int, str], tuple[int, ...]] | None:
        members = sorted(rows, key=lambda row: row["seq"])
        cases: dict[int, str] = {}
        batches: dict[int, list[int]] = {}
        for row in members:
            cid = row["resolved_case_id"]
            owner = row["resolved_department"] if cid is not None else "circulation"
            if (not row["valid_case_links"] or not row["valid_batch_message"]
                    or (department is not None and (not department or department != owner))):
                return None
            if cid is not None:
                cases[cid] = row["session_case_status"]
            if row["batch_id"] is not None:
                batches.setdefault(row["batch_id"], []).append(row["seq"])
        # Finishing a batch or changing a live case must not affect another retained session.
        for seqs in batches.values():
            if self._inbox_batch_members_locked(seqs[-1], now) != tuple(seqs):
                return None
        live_cases = tuple(cid for cid, status in cases.items() if status in ("open", "replied", "ignored"))
        if live_cases:
            clauses, params = self._retained_inbox_clauses(now)
            clauses.extend([
                "ie.account_id = ? AND ie.reader_id = ?",
                f"ie.seq NOT IN ({','.join('?' for _ in members)})",
                f"EXISTS (SELECT 1 FROM ({_EVENT_CASE_LINKS_SQL}) WHERE case_id IN ({','.join('?' for _ in live_cases)}))",
            ])
            if self._conn.execute(
                f"SELECT 1 FROM inbound_events AS ie WHERE {' AND '.join(clauses)} LIMIT 1",
                (*params, members[0]["account_id"], members[0]["reader_id"],
                 *(row["seq"] for row in members), *live_cases),
            ).fetchone() is not None:
                return None
        fields = (
            "seq", "account_id", "reader_id", "batch_id", "ignored_at_epoch", "ignored_by",
            "resolved_case_id", "resolved_department", "session_case_status", "session_case_kind",
            "ignore_revision", "transfer_version", "session_case_updated", "session_case_last_item",
        )
        snapshot = (members[0]["session_epoch"], [tuple(row[field] for field in fields) for row in members])
        version = hashlib.sha256(json.dumps(snapshot, separators=(",", ":")).encode()).hexdigest()
        return version, cases, tuple(batches)

    def set_inbox_session_ignored(
        self, event_seq: int, *, session_version: str, ignored: bool, ignored_by: str,
        confirmed: bool, expected_department: str | None,
    ) -> dict[str, Any] | None:
        """Ignore or restore one complete retained display session in a single transaction."""
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            now = float(self._clock())
            clauses, params = self._retained_inbox_clauses(now)
            clauses.append("(ie.account_id, ie.reader_id) = (SELECT account_id, reader_id FROM inbound_events WHERE seq = ?)")
            rows = self._conn.execute(
                f"""{_inbox_session_ctes(clauses, INBOX_FILTER_ALL)}
                SELECT ie.seq, ie.account_id, ie.reader_id, ie.batch_id, ie.ignored_at_epoch, ie.ignored_by,
                       linked.case_id AS resolved_case_id, linked.department AS resolved_department,
                       {_INBOX_VALID_CASE_LINKS_SQL} AS valid_case_links, {_INBOX_SESSION_WRITE_FIELDS_SQL}
                FROM session_members AS member JOIN inbound_events ie ON ie.seq = member.seq
                {_INBOX_CASE_JOIN_SQL}
                WHERE member.session_seq = (SELECT session_seq FROM session_members WHERE seq = ?)
                ORDER BY ie.seq""",
                (*params, event_seq, event_seq),
            ).fetchall()
            if not rows:
                return None
            snapshot = self._inbox_session_snapshot_locked(rows, expected_department, now)
            if snapshot is None:
                return None
            version, cases, batch_ids = snapshot
            if rows[-1]["seq"] != event_seq or version != session_version:
                raise StaleIgnoreConfirmation
            if ignored and not confirmed and any(row["session_emergency"] for row in rows):
                raise IgnoreConfirmationRequired

            seqs = tuple(row["seq"] for row in rows)
            placeholders = ",".join("?" for _ in seqs)
            now_utc = _utc_iso(now)
            operator = ignored_by.strip()[:64]
            batches = []
            if ignored:
                self._conn.execute(
                    f"""UPDATE inbound_events SET ignored_at_epoch = ?, ignored_by = ?
                        WHERE seq IN ({placeholders}) AND ignored_at_epoch IS NULL""",
                    (now, operator, *seqs),
                )
                for case_id, status in cases.items():
                    if status in ("open", "replied"):
                        self._conn.execute(
                            """UPDATE staff_cases SET status = 'ignored', ignore_revision = ignore_revision + 1,
                                   closed_at_utc = ?, closed_by = ?, updated_at_epoch = ?, updated_at_utc = ?
                               WHERE case_id = ?""",
                            (now_utc, operator, now, now_utc, case_id),
                        )
                for batch_id in batch_ids:
                    batch = self._finish_inbox_group_batch_locked(batch_id, now_epoch=now, ignored=True)
                    if batch is not None:
                        batches.append(batch)
            else:
                self._conn.execute(
                    f"""UPDATE inbound_events SET ignored_at_epoch = NULL, ignored_by = ''
                        WHERE seq IN ({placeholders}) AND ignored_at_epoch IS NOT NULL""",
                    seqs,
                )
                for case_id, status in cases.items():
                    if status == "ignored":
                        self._conn.execute(
                            """UPDATE staff_cases SET status = 'open', ignore_revision = ignore_revision + 1,
                                   closed_at_utc = NULL, closed_by = '', resolution_note = '',
                                   updated_at_epoch = ?, updated_at_utc = ? WHERE case_id = ?""",
                            (now, now_utc, case_id),
                        )
            return {"batches": batches}

    def _inbox_ignore_target_locked(
        self, event_seq: int, now: float,
    ) -> sqlite3.Row | None:
        clauses = [
            "ie.seq = ?",
            "ie.reader_id <> ''",
            "LOWER(ie.msg_type) <> 'event'",
            "ie.event = ''",
            "(ie.expires_at_epoch IS NULL OR ie.expires_at_epoch > ?)",
        ]
        params: list[Any] = [int(event_seq), now]
        if self.retention_seconds > 0:
            clauses.append("ie.received_at_epoch >= ?")
            params.append(now - self.retention_seconds)
        return self._conn.execute(
            f"""
            SELECT ie.ignored_at_epoch, ie.batch_id, linked.case_id, linked.status AS case_status, {_IGNORE_VERSION_SQL}
            FROM inbound_events AS ie
            {_INBOX_CASE_JOIN_SQL}
            WHERE {' AND '.join(clauses)}
            """,
            params,
        ).fetchone()

    def _inbox_ignore_targets_locked(
        self, event_seq: int, batch_seqs: tuple[int, ...] | None, now: float, *,
        ignore_version: str | None, expected_department: str | None,
        require_unlinked: bool, restore: bool = False,
    ) -> tuple[list[sqlite3.Row], int | None] | None:
        if ((require_unlinked and batch_seqs is not None)
                or not self._inbox_group_matches_locked(event_seq, batch_seqs, now_epoch=now)):
            return None
        targets = []
        case = None
        for seq in batch_seqs if batch_seqs is not None else (event_seq,):
            if not self.can_access_inbox_event(seq, expected_department, write=True):
                return None
            row = self._inbox_ignore_target_locked(seq, now)
            if row is None:
                return None
            if row["case_id"] is not None:
                if require_unlinked or (case is not None and case["case_id"] != row["case_id"]):
                    return None
                case = row
            targets.append(row)
        statuses = ("ignored",) if restore else ("open", "replied")
        if case is not None and case["case_status"] not in statuses:
            case = None
        self._check_ignore_version(case["ignore_version"] if case is not None else None, ignore_version)
        return targets, case["case_id"] if case is not None else None

    def ignore_inbox_event(
        self,
        event_seq: int,
        *,
        batch_seqs: tuple[int, ...] | None = None,
        ignored_by: str = "",
        ignore_version: str | None = None,
        expected_department: str | None = None,
        require_unlinked: bool = False,
        now_epoch: float | None = None,
    ) -> dict[str, Any] | None:
        """Ignore a retained inbox event or group and its linked active case, if any."""
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            target = self._inbox_ignore_targets_locked(
                event_seq, batch_seqs, now_val, ignore_version=ignore_version,
                expected_department=expected_department, require_unlinked=require_unlinked,
            )
            if target is None:
                return None
            rows, linked_cid = target
            now_utc = _utc_iso(now_val)
            clean_operator = ignored_by.strip()[:64]
            already_ignored = all(row["ignored_at_epoch"] is not None for row in rows)
            ignored_case_id: int | None = None
            batch = None
            if not already_ignored:
                seqs = batch_seqs or (int(event_seq),)
                ph = ",".join("?" for _ in seqs)
                self._conn.execute(
                    f"""UPDATE inbound_events SET ignored_at_epoch = ?, ignored_by = ?
                        WHERE seq IN ({ph}) AND ignored_at_epoch IS NULL""",
                    (now_val, clean_operator, *seqs),
                )
                if batch_seqs is None and linked_cid is None:
                    batch = self._detach_event_from_batch_locked(
                        seq=event_seq, batch_id=rows[0]["batch_id"], now_epoch=now_val, ignored=True,
                    )
            if batch_seqs is not None:
                batch = self._finish_inbox_group_batch_locked(
                    rows[-1]["batch_id"], now_epoch=now_val, ignored=True,
                )
            if linked_cid is not None:
                cur = self._conn.execute(
                    """
                    UPDATE staff_cases
                    SET status = 'ignored', ignore_revision = ignore_revision + 1,
                        closed_at_utc = ?,
                        updated_at_epoch = ?,
                        updated_at_utc = ?,
                        closed_by = ?
                    WHERE case_id = ? AND status IN ('open', 'replied')
                    """,
                    (now_utc, now_val, now_utc, clean_operator, linked_cid),
                )
                if cur.rowcount > 0:
                    ignored_case_id = linked_cid
                    self._set_case_events_ignored_locked(
                        linked_cid,
                        ignored_at_epoch=now_val,
                        ignored_by=clean_operator,
                    )
            return {
                "seq": int(event_seq),
                "already_ignored": already_ignored,
                "ignored_case_id": ignored_case_id,
                **(batch or {}),
            }

    def restore_ignored_inbox_event(
        self,
        event_seq: int,
        *,
        batch_seqs: tuple[int, ...] | None = None,
        ignore_version: str | None = None,
        expected_department: str | None = None,
        require_unlinked: bool = False,
        now_epoch: float | None = None,
    ) -> dict[str, Any] | None:
        """Undo ignore on a retained inbox event or group and reopen its linked ignored case if any."""
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            target = self._inbox_ignore_targets_locked(
                event_seq, batch_seqs, now_val, ignore_version=ignore_version,
                expected_department=expected_department, require_unlinked=require_unlinked, restore=True,
            )
            if target is None:
                return None
            rows, linked_cid = target
            now_utc = _utc_iso(now_val)
            was_ignored = any(row["ignored_at_epoch"] is not None for row in rows)
            restored_case_id: int | None = None
            if was_ignored:
                seqs = batch_seqs or (int(event_seq),)
                ph = ",".join("?" for _ in seqs)
                self._conn.execute(
                    f"UPDATE inbound_events SET ignored_at_epoch = NULL, ignored_by = '' WHERE seq IN ({ph})",
                    seqs,
                )
            if linked_cid is not None:
                cur = self._conn.execute(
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
                    (now_val, now_utc, linked_cid),
                )
                if cur.rowcount > 0:
                    restored_case_id = linked_cid
                    self._set_case_events_ignored_locked(
                        linked_cid,
                        ignored_at_epoch=None,
                        ignored_by="",
                    )
            return {
                "seq": int(event_seq),
                "was_ignored": was_ignored,
                "restored_case_id": restored_case_id,
            }

    def clear_inbox_event_ignored(self, event_seq: int) -> bool:
        """Clear only the inbox flag after replying; leave any linked case untouched."""
        with self._lock, self._conn:
            cur = self._conn.execute(
                """
                UPDATE inbound_events
                SET ignored_at_epoch = NULL, ignored_by = ''
                WHERE seq = ? AND ignored_at_epoch IS NOT NULL
                """,
                (int(event_seq),),
            )
            return cur.rowcount > 0
