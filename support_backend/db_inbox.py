"""Librarian inbox lists and counts."""

from __future__ import annotations

import sqlite3
from typing import Any
from .media import format_link_context_text, parse_link_metadata_json
from .schema import utc_iso as _utc_iso
from .db_common import normalize_inbox_filter, _epoch_to_utc8
from .db_inbox_sql import (
    _EVENT_CASE_LINKS_SQL,
    _UNIQUE_EVENT_CASE_SQL,
    _INBOX_CASE_JOIN_SQL,
    _IGNORE_VERSION_EXPR_SQL,
    _STAFF_REPLY_VISIBLE_SQL,
    _INBOX_REPLY_SNAPSHOT_SQL,
    _INBOX_ROW_REPLY_MATCH_SQL,
    _INBOX_VALID_CASE_LINKS_SQL,
    _INBOX_SESSION_WRITE_FIELDS_SQL,
    _INBOX_GROUP_AUTO_REPLY_MATCH_SQL,
    _INBOX_STAFF_REPLY_MATCH_SQL,
    _INBOX_GROUP_STAFF_REPLY_MATCH_SQL,
    _inbox_sent_reply_sql,
    _append_inbox_filter_clauses,
    _inbox_group_ctes,
    _inbox_session_ctes,
)


class InboxQueries:
    def max_librarian_inbox_seq(self) -> int:
        """Capture the sequence bound for an inbox page and its count."""
        with self._lock:
            return int(self._conn.execute("SELECT COALESCE(MAX(seq), 0) FROM inbound_events").fetchone()[0])

    def count_librarian_inbox(
        self,
        *,
        through_seq: int | None = None,
        hide_auto_replied: bool = False,
        inbox_filter: str | None = None,
        group_batches: bool = False,
        group_sessions: bool = False,
    ) -> int:
        """Count messages, batches or conversations after applying the inbox filter."""
        resolved_filter = normalize_inbox_filter(inbox_filter, hide_auto_replied=hide_auto_replied)
        cache_key = (group_sessions, group_batches, resolved_filter)
        with self._lock:
            revision = None
            if self.retention_seconds <= 0 and not self._conn.in_transaction:
                # Reuse the live count only when the bound covers all rows without explicit expiry.
                revision = self._conn.execute(
                    """
                    SELECT value FROM schema_meta WHERE key = 'inbox_count_revision'
                    AND NOT EXISTS (SELECT 1 FROM inbound_events WHERE seq > ?)
                    AND NOT EXISTS (SELECT 1 FROM inbound_events WHERE expires_at_epoch IS NOT NULL)
                    """,
                    (through_seq,),
                ).fetchone()
                if revision is not None:
                    if revision[0] != self._inbox_count_revision:
                        self._inbox_counts.clear()
                        self._inbox_count_revision = revision[0]
                    cached_count = self._inbox_counts.get(cache_key)
                    if cached_count is not None:
                        return cached_count
            now = float(self._clock())
            clauses, params = self._retained_inbox_clauses(now)
            if through_seq is not None:
                clauses.append("ie.seq <= ?")
                params.append(through_seq)
            if group_sessions:
                sql = f"{_inbox_session_ctes(clauses, resolved_filter)} SELECT COUNT(*) FROM inbox_sessions"
            elif group_batches:
                sql = f"{_inbox_group_ctes(clauses, resolved_filter)} SELECT COUNT(*) FROM inbox_groups"
            else:
                _append_inbox_filter_clauses(clauses, resolved_filter)
                sql = f"SELECT COUNT(*) FROM inbound_events AS ie WHERE {' AND '.join(clauses)}"
            count = int(self._conn.execute(sql, params).fetchone()[0])
            if revision is not None:
                self._inbox_counts[cache_key] = count
            return count

    def _ignore_previews_locked(self, case_ids: set[int]) -> dict[int, dict[str, Any]]:
        if not case_ids:
            return {}
        now = float(self._clock())
        cutoff = (now - self.retention_seconds,) if self.retention_seconds > 0 else ()
        # Triage writes merged text later than images received during the same batch.
        rows = self._conn.execute(
            f"""WITH cases AS (
                    SELECT case_id, account_id, reader_id, source_event_seq,
                           latest_message, summary, created_at_epoch
                    FROM staff_cases WHERE case_id IN ({','.join('?' for _ in case_ids)})
                ), candidates AS (
                    SELECT m.case_id, m.item_id, ie.seq,
                           COALESCE(ie.received_at_epoch, m.created_at_epoch) AS received
                    FROM cases c JOIN staff_case_messages m ON m.case_id = c.case_id
                    LEFT JOIN inbound_events ie ON ie.seq = m.event_seq
                    WHERE m.sender_role = 'reader'
                      AND (m.event_seq IS NULL OR (
                           ie.account_id = c.account_id AND ie.reader_id = c.reader_id
                           AND {_UNIQUE_EVENT_CASE_SQL} = c.case_id
                           AND ie.reader_id <> '' AND lower(ie.msg_type) <> 'event' AND ie.event = ''
                           AND ie.filter_category <> 'gray_enroll'
                      ))
                      AND (lower(ie.msg_type) IN ('link', 'image') OR trim(
                           CASE WHEN lower(ie.msg_type) = 'text' THEN ie.content ELSE m.content END,
                           ' ' || char(9, 10, 11, 12, 13)
                      ) <> '')
                    UNION ALL
                    SELECT c.case_id, NULL, ie.seq, ie.received_at_epoch
                    FROM cases c
                    JOIN inbound_events ie ON ie.account_id = c.account_id AND ie.reader_id = c.reader_id
                    WHERE ie.reader_id <> '' AND lower(ie.msg_type) <> 'event' AND ie.event = ''
                      AND ie.filter_category <> 'gray_enroll'
                      AND (ie.expires_at_epoch IS NULL OR ie.expires_at_epoch > ?)
                      {"AND ie.received_at_epoch >= ?" if cutoff else ""}
                      AND (ie.staff_case_id = c.case_id OR (ie.staff_case_id IS NULL AND (
                           ie.seq = c.source_event_seq OR (ie.batch_id IS NOT NULL AND EXISTS (
                               SELECT 1 FROM merge_batches mb WHERE mb.batch_id = ie.batch_id
                                 AND mb.staff_case_id = c.case_id
                                 AND mb.account_id = ie.account_id AND mb.reader_id = ie.reader_id
                           ))
                      )))
                      AND {_UNIQUE_EVENT_CASE_SQL} = c.case_id
                      AND (lower(ie.msg_type) IN ('link', 'image') OR trim(ie.content, ' ' || char(9, 10, 11, 12, 13)) <> '')
                ), ranked AS (
                    SELECT *, ROW_NUMBER() OVER (
                        PARTITION BY case_id ORDER BY received DESC, (seq IS NULL) DESC, seq DESC, item_id DESC
                    ) AS position
                    FROM candidates
                )
                SELECT c.case_id, COALESCE(r.received, c.created_at_epoch) AS created_at_epoch,
                       a.attachment_id, a.fetch_status, lower(ie.msg_type) AS msg_type, ie.link_meta_json,
                       r.case_id IS NULL AS historical,
                       CASE WHEN r.case_id IS NULL THEN
                                 CASE WHEN trim(c.latest_message, ' ' || char(9, 10, 11, 12, 13)) <> ''
                                      THEN c.latest_message ELSE c.summary END
                            WHEN r.item_id IS NULL OR lower(ie.msg_type) = 'text' THEN ie.content
                            ELSE m.content END AS content
                FROM cases c
                LEFT JOIN ranked r ON r.case_id = c.case_id AND r.position = 1
                LEFT JOIN staff_case_messages m ON m.item_id = r.item_id
                LEFT JOIN inbound_events ie ON ie.seq = r.seq
                LEFT JOIN media_attachments a ON a.attachment_id = COALESCE(m.attachment_id, (
                    SELECT MAX(attachment_id) FROM media_attachments
                    WHERE r.item_id IS NULL AND event_seq = r.seq AND direction = 'inbound'
                      AND account_id = c.account_id AND reader_id = c.reader_id
                      AND (case_id IS NULL OR case_id = c.case_id)
                )) AND a.account_id = c.account_id AND a.reader_id = c.reader_id
                   AND (a.case_id = c.case_id OR (r.item_id IS NULL AND a.case_id IS NULL))""",
            (*case_ids, now, *cutoff),
        )
        previews: dict[int, dict[str, Any]] = {}
        for r in rows:
            content = r["content"]
            if r["msg_type"] == "link":
                content = format_link_context_text(parse_link_metadata_json(r["link_meta_json"])) or "[链接消息]"
            elif r["msg_type"] == "image" and not content.strip():
                content = "[图片消息]"
            preview = {
                "time": _epoch_to_utc8(r["created_at_epoch"]).strftime("%m-%d %H:%M"),
                "content": content, "attachment_id": r["attachment_id"], "fetch_status": r["fetch_status"],
            }
            if r["historical"]:
                preview["historical"] = True
            previews[r["case_id"]] = preview
        return previews

    def list_librarian_inbox(
        self,
        *,
        before: int | None = None,
        through_seq: int | None = None,
        limit: int = 50,
        offset: int = 0,
        hide_auto_replied: bool = False,
        inbox_filter: str | None = None,
        department: str | None = None,
        group_batches: bool = False,
        group_sessions: bool = False,
    ) -> list[dict[str, Any]]:
        """Return retained inbox messages, batches or conversations without exposing reader_id."""
        group_batches = group_batches or group_sessions
        bounded = max(1, min(limit, 200))
        safe_offset = max(0, int(offset))
        resolved_filter = normalize_inbox_filter(inbox_filter, hide_auto_replied=hide_auto_replied)
        with self._lock:
            now = float(self._clock())
            clauses, params = self._retained_inbox_clauses(now)
            if before is not None and not group_batches:
                clauses.append("ie.seq < ?")
                params.append(int(before))
            if through_seq is not None:
                clauses.append("ie.seq <= ?")
                params.append(through_seq)
            prefix = group_fields = ""
            if group_sessions:
                cursor = ""
                if before is not None:
                    cursor = """WHERE (activity, session_seq) < (COALESCE((
                        SELECT MAX(activity) FROM session_members WHERE session_seq = ?
                    ), 1e99), ?)"""
                    params.extend((before, before))
                prefix = f"""{_inbox_session_ctes(clauses, resolved_filter)}, page AS (
                    SELECT * FROM inbox_sessions {cursor}
                    ORDER BY activity DESC, session_seq DESC LIMIT ? OFFSET ?
                )"""
                source = """page JOIN session_member_progress AS member ON member.session_seq = page.session_seq
                    JOIN inbound_events AS ie ON ie.seq = member.seq"""
                group_fields = f""", page.session_seq, page.activity, member.batch_seq AS group_seq,
                    page.session_auto_handled, page.session_handled, page.session_staff_replied,
                    member.auto_handled AS group_auto_replied, member.staff_handled AS group_staff_replied,
                    {_INBOX_SESSION_WRITE_FIELDS_SQL}"""
                tail = "ORDER BY page.activity DESC, page.session_seq DESC, member.batch_seq, ie.seq"
            elif group_batches:
                prefix = f"""{_inbox_group_ctes(clauses, resolved_filter)}, page AS (
                    SELECT * FROM inbox_groups
                    {"WHERE group_seq < ?" if before is not None else ""}
                    ORDER BY group_seq DESC LIMIT ? OFFSET ?
                )"""
                if before is not None:
                    params.append(int(before))
                source = """page JOIN inbox_members AS member
                    ON member.valid_batch_id IS page.valid_batch_id AND member.unbatched_seq IS page.unbatched_seq
                    JOIN inbound_events AS ie ON ie.seq = member.seq"""
                group_fields = ", page.group_seq"
                tail = "ORDER BY page.group_seq DESC, ie.seq ASC"
            else:
                _append_inbox_filter_clauses(clauses, resolved_filter)
                source = "inbound_events AS ie"
                tail = f"WHERE {' AND '.join(clauses)} ORDER BY ie.seq DESC LIMIT ? OFFSET ?"
            if group_batches and not group_sessions:
                group_fields += f""",
                    {_inbox_sent_reply_sql(_INBOX_GROUP_AUTO_REPLY_MATCH_SQL)} AS group_auto_replied,
                    {_inbox_sent_reply_sql(_INBOX_GROUP_STAFF_REPLY_MATCH_SQL)} AS group_staff_replied"""
            params.extend((bounded, safe_offset))
            rows = self._conn.execute(
                f"""
                {prefix}
                SELECT ie.seq, ie.received_at_utc, ie.msg_type, ie.content,
                       ie.filter_category, ie.filter_reason, ie.link_meta_json,
                       ie.ignored_at_epoch, ie.ignored_by,
                       ie.batch_id, ie.staff_case_id, ie.feedback_id,
                       ie.account_id, ie.reader_id, sc.status AS case_status, sc.department AS case_department,
                       linked.case_id AS resolved_case_id, linked.department AS resolved_department,
                       CASE WHEN (ie.ignored_at_epoch IS NULL AND linked.status IN ('open', 'replied'))
                         OR (ie.ignored_at_epoch IS NOT NULL AND linked.status = 'ignored')
                       THEN linked.case_id END AS ignore_case_id,
                       CASE WHEN (ie.ignored_at_epoch IS NULL AND linked.status IN ('open', 'replied'))
                         OR (ie.ignored_at_epoch IS NOT NULL AND linked.status = 'ignored')
                       THEN ({_IGNORE_VERSION_EXPR_SQL}) END AS ignore_version,
                       {_INBOX_VALID_CASE_LINKS_SQL} AS valid_case_links
                       {group_fields}
                FROM {source}
                LEFT JOIN staff_cases AS sc ON sc.case_id = ie.staff_case_id
                  AND sc.account_id = ie.account_id AND sc.reader_id = ie.reader_id
                {_INBOX_CASE_JOIN_SQL}
                {tail}
                """,
                params,
            ).fetchall()
            if not rows:
                return []

            seqs = [int(row["seq"]) for row in rows]
            placeholders = ",".join("?" for _ in seqs)
            reply_rows = self._conn.execute(
                f"""
                SELECT ie.seq AS event_seq,
                       o.reply_id,
                       o.content,
                       o.created_at_utc,
                       o.operator_username,
                       o.status,
                       o.msg_type,
                       o.attachment_id
                FROM inbound_events AS ie
                JOIN outbound_replies AS o
                  ON o.account_id = ie.account_id
                 AND o.reader_id = ie.reader_id
                 AND (
                     (o.trigger_kind IN ('staff_dashboard_reply', 'staff_feedback_receipt') AND o.trigger_ref_id = ie.seq)
                     OR (
                         o.trigger_kind = 'staff_case_reply'
                         AND ie.staff_case_id IS NOT NULL
                         AND o.trigger_ref_id = ie.staff_case_id
                         AND {_INBOX_REPLY_SNAPSHOT_SQL}
                         AND NOT EXISTS (
                             SELECT 1
                             FROM inbound_events AS ie2
                             WHERE ie2.account_id = ie.account_id
                               AND ie2.reader_id = ie.reader_id
                               AND ie2.staff_case_id = ie.staff_case_id
                               AND (ie2.received_at_epoch, ie2.seq) > (ie.received_at_epoch, ie.seq)
                               AND ie2.received_at_epoch <= o.created_at_epoch
                               AND (o.outbox_reader_event_seq IS NULL OR ie2.seq <= o.outbox_reader_event_seq)
                               AND COALESCE(ie2.batch_id, -ie2.seq) <> COALESCE(ie.batch_id, -ie.seq)
                         )
                     )
                 )
                WHERE ie.seq IN ({placeholders}) AND {_STAFF_REPLY_VISIBLE_SQL}
                ORDER BY o.reply_id ASC
                """,
                (*seqs, department, department),
            ).fetchall()
            inbound_att_by_seq = self._load_public_attachments_by_event_seqs_locked(seqs)
            reply_att_by_id = self._load_public_attachments_by_ids_locked(
                int(rrow["attachment_id"])
                for rrow in reply_rows
                if rrow["attachment_id"] is not None
            )
            replies_by_seq: dict[int, list[dict[str, Any]]] = {}
            staff_reply_ids_by_seq: dict[int, list[int]] = {}
            for rrow in reply_rows:
                ref_id = int(rrow["event_seq"])
                if group_batches:
                    staff_reply_ids_by_seq.setdefault(ref_id, []).append(int(rrow["reply_id"]))
                rep_att_id = int(rrow["attachment_id"]) if rrow["attachment_id"] is not None else None
                rep_att = reply_att_by_id.get(rep_att_id) if rep_att_id is not None else None
                replies_by_seq.setdefault(ref_id, []).append(
                    {
                        "content": str(rrow["content"]),
                        "created_at_utc": str(rrow["created_at_utc"]),
                        "operator_username": str(rrow["operator_username"] or ""),
                        "status": str(rrow["status"]),
                        "msg_type": str(rrow["msg_type"] or "text"),
                        "attachment": dict(rep_att) if rep_att is not None else None,
                    }
                )

            staff_replied_seqs = {
                ev_seq
                for ev_seq, reps in replies_by_seq.items()
                if any(str(rep.get("status") or "").strip().lower() == "sent" for rep in reps)
            }
            related_reply_check_seqs = [
                int(row["seq"])
                for row in rows
                if int(row["seq"]) not in staff_replied_seqs
                and (row["batch_id"] is not None or row["staff_case_id"] is not None)
            ]
            if group_batches:
                staff_replied_seqs = {int(r["seq"]) for r in rows if r["group_staff_replied"]}
            elif related_reply_check_seqs:
                rel_ph = ",".join("?" for _ in related_reply_check_seqs)
                rel_rows = self._conn.execute(
                    f"""
                    SELECT ie.seq
                    FROM inbound_events AS ie
                    WHERE ie.seq IN ({rel_ph})
                      AND EXISTS (
                          SELECT 1
                          FROM outbound_replies AS o
                          WHERE o.status = 'sent'
                            AND {_INBOX_STAFF_REPLY_MATCH_SQL}
                      )
                    """,
                    related_reply_check_seqs,
                ).fetchall()
                staff_replied_seqs.update(int(r["seq"]) for r in rel_rows)

            auto_reply_rows = self._conn.execute(
                f"""
                SELECT ie.seq AS event_seq,
                       o.reply_id,
                       o.trigger_kind,
                       o.content,
                       o.delivery_mode,
                       o.status,
                       o.operator_username,
                       o.created_at_utc
                FROM inbound_events AS ie
                JOIN outbound_replies AS o
                  ON {_INBOX_ROW_REPLY_MATCH_SQL}
                WHERE ie.seq IN ({placeholders})
                ORDER BY o.reply_id ASC
                """,
                seqs,
            ).fetchall()
            auto_replies_by_seq: dict[int, list[dict[str, Any]]] = {}
            for arow in auto_reply_rows:
                event_seq = int(arow["event_seq"])
                auto_replies_by_seq.setdefault(event_seq, []).append(
                    {
                        "reply_id": int(arow["reply_id"]),
                        "trigger_kind": str(arow["trigger_kind"] or ""),
                        "content": str(arow["content"] or ""),
                        "delivery_mode": str(arow["delivery_mode"] or ""),
                        "status": str(arow["status"] or ""),
                        "operator_username": str(arow["operator_username"] or ""),
                        "created_at_utc": str(arow["created_at_utc"] or ""),
                    }
                )

            reply_maps = (replies_by_seq, auto_replies_by_seq)
            operator_profiles = self._operator_identity_profiles_locked(
                reply.get("operator_username", "")
                for reply_map in reply_maps
                for replies in reply_map.values()
                for reply in replies
            )
            for reply_map in reply_maps:
                for replies in reply_map.values():
                    for reply in replies:
                        profile = operator_profiles.get(
                            str(reply.get("operator_username") or "").strip()
                        )
                        if profile is not None:
                            reply.update(profile)

            if group_sessions:
                previews = self._ignore_previews_locked({
                    r["resolved_case_id"] for r in rows if r["session_emergency"]
                    and (department is None or department == r["resolved_department"])
                })
            else:
                previews = self._ignore_previews_locked({
                    r["ignore_case_id"] for r in rows
                    if r["ignore_case_id"] is not None and r["ignore_version"] and r["ignored_at_epoch"] is None
                })
            quota_cache: dict[tuple[str, str], dict[str, Any]] = {}
            results: list[dict[str, Any]] = []
            for row in rows:
                seq = int(row["seq"])
                key = (str(row["account_id"]), str(row["reader_id"]))
                if key not in quota_cache:
                    quota_cache[key] = self._reader_reply_quota_locked(
                        key[0], key[1], now_epoch=now
                    )
                auto_list = list(auto_replies_by_seq.get(seq, []))
                inb_att = inbound_att_by_seq.get(seq)
                results.append(
                    {
                        "seq": seq,
                        "received_at_utc": str(row["received_at_utc"]),
                        "msg_type": str(row["msg_type"]),
                        "content": str(row["content"]),
                        "filter_category": str(row["filter_category"]),
                        "filter_reason": str(row["filter_reason"] or ""),
                        "link_meta": parse_link_metadata_json(row["link_meta_json"]),
                        "attachment": dict(inb_att) if inb_att is not None else None,
                        "reply_quota": dict(quota_cache[key]),
                        "staff_replies": list(replies_by_seq.get(seq, [])),
                        "staff_replied": seq in staff_replied_seqs,
                        "auto_replies": auto_list,
                        "auto_replied": (
                            bool(row["group_auto_replied"])
                            if group_batches
                            else any(rep["status"] == "sent" for rep in auto_list)
                        ),
                        "ignored": row["ignored_at_epoch"] is not None,
                        "ignored_by": str(row["ignored_by"] or ""),
                        "ignore_version": row["ignore_version"] if row["ignore_case_id"] is not None else None,
                        "ignore_preview": previews.get(row["resolved_case_id"] if group_sessions else row["ignore_case_id"]),
                        "resolved_case_id": row["resolved_case_id"],
                        "can_manage": bool(row["valid_case_links"]) and (
                            department is None or department == (row["resolved_department"] or "circulation")
                        ),
                        "staff_case_id": int(row["staff_case_id"]) if row["staff_case_id"] is not None else None,
                        "case_summary": {
                            "case_id": row["staff_case_id"],
                            "department": row["case_department"],
                            "status": row["case_status"],
                        } if row["case_status"] else None,
                        "feedback_id": int(row["feedback_id"]) if row["feedback_id"] is not None else None,
                    }
                )
            if not group_batches:
                return results

            groups: dict[int, list[dict[str, Any]]] = {}
            group_flags: dict[int, tuple[bool, bool]] = {}
            for row, result in zip(rows, results):
                group_seq = int(row["group_seq"])
                groups.setdefault(group_seq, []).append(result)
                auto, staff = group_flags.get(group_seq, (True, True))
                group_flags[group_seq] = (auto and bool(row["group_auto_replied"]), staff and bool(row["group_staff_replied"]))

            grouped_results: list[dict[str, Any]] = []
            for group_seq, members in groups.items():
                latest = dict(members[-1]) if len(members) > 1 else members[-1]
                latest["message_count"] = len(members)
                latest["auto_replied"], latest["staff_replied"] = group_flags[group_seq]
                if len(members) > 1:
                    latest["messages"] = members
                    latest["content"] = "\n".join(m["content"] for m in members)
                    latest["ignored"] = all(m["ignored"] for m in members)
                    if not latest["ignored"]:
                        latest["ignored_by"] = ""
                    latest["can_manage"] = all(m["can_manage"] for m in members)
                    # Keep linked case and feedback state even if the newest event has no direct link.
                    for fields in (("staff_case_id", "case_summary"), ("feedback_id",), ("resolved_case_id",)):
                        source = next((m for m in reversed(members) if m[fields[0]] is not None), None)
                        if source is not None:
                            latest.update({field: source[field] for field in fields})
                    emergency = next((m for m in reversed(members) if m["ignore_version"] and not m["ignored"]), None)
                    if emergency is None:
                        emergency = next((m for m in reversed(members) if m["ignore_version"]), None)
                    if emergency is not None:
                        latest["ignore_version"] = emergency["ignore_version"]
                        latest["ignore_preview"] = emergency["ignore_preview"]

                    auto_by_id: dict[int, dict[str, Any]] = {}
                    staff_by_id: dict[int, dict[str, Any]] = {}
                    for member in members:
                        for reply in member["auto_replies"]:
                            reply_id = reply["reply_id"]
                            if reply_id not in auto_by_id:
                                auto_by_id[reply_id] = dict(reply, event_seq=member["seq"])
                        staff_by_id.update(zip(staff_reply_ids_by_seq.get(member["seq"], ()), member["staff_replies"]))
                    latest["auto_replies"] = [auto_by_id[rid] for rid in sorted(auto_by_id)]
                    latest["staff_replies"] = [staff_by_id[rid] for rid in sorted(staff_by_id)]
                grouped_results.append(latest)
            if group_sessions:
                return self._inbox_sessions_locked(rows, grouped_results, department, now)
            return grouped_results

    def _inbox_sessions_locked(
        self, rows: list[sqlite3.Row], batches: list[dict[str, Any]], department: str | None, now: float,
    ) -> list[dict[str, Any]]:
        membership = {row["seq"]: row for row in rows}
        members_by_session: dict[int, list[sqlite3.Row]] = {}
        for row in rows:
            members_by_session.setdefault(row["session_seq"], []).append(row)
        cases: dict[int, dict[int, dict[str, Any]]] = {}
        for case in self._conn.execute(
            f"""SELECT ie.seq, sc.case_id, sc.department, sc.status, sc.case_kind, sc.summary
                FROM inbound_events ie JOIN staff_cases sc ON sc.case_id IN ({_EVENT_CASE_LINKS_SQL})
                WHERE ie.seq IN ({','.join('?' for _ in rows)})
                  AND sc.account_id = ie.account_id AND sc.reader_id = ie.reader_id
                ORDER BY ie.seq""",
            tuple(membership),
        ):
            session_cases = cases.setdefault(membership[case["seq"]]["session_seq"], {})
            allowed = department is None or (department and department == case["department"])
            session_cases.setdefault(case["case_id"], {
                "seq": case["seq"], "department": case["department"], "status": case["status"],
                "case_id": case["case_id"] if allowed else None,
                "case_kind": case["case_kind"] if allowed or (
                    case["case_kind"] == "emergency" and case["status"] == "open"
                ) else "",
                "summary": case["summary"] if allowed else "",
            })

        by_session: dict[int, list[dict[str, Any]]] = {}
        for batch in batches:
            seq = membership[batch["seq"]]["session_seq"]
            by_session.setdefault(seq, []).append(batch)
        result = []
        for seq, turns in by_session.items():
            latest = turns[-1]
            members = members_by_session[seq]
            session = membership[seq]
            snapshot = self._inbox_session_snapshot_locked(members, department, now)
            latest.update(
                session_seq=seq, session_activity=_utc_iso(session["activity"]),
                session_cases=list(cases.get(seq, {}).values()),
                session_message_count=sum(t["message_count"] for t in turns),
                session_ignored=all(t["ignored"] for t in turns),
                session_version=snapshot[0] if snapshot is not None else None,
                session_confirm=any(row["session_emergency"] for row in members),
                session_auto_handled=bool(session["session_auto_handled"]),
                session_handled=bool(session["session_handled"]),
                session_staff_replied=bool(session["session_staff_replied"]),
            )
            turns.pop()
            latest["previous_batches"] = turns
            result.append(latest)
        return result
