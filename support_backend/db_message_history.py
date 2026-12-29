"""Message history operations for the SQLite support store."""

from __future__ import annotations

import sqlite3
from typing import Any
from .db_common import WECHAT_INTERACTION_WINDOW_SECONDS, INBOX_FILTER_ALL
from .db_inbox_sql import (
    _EVENT_CASE_LINKS_SQL,
    _UNIQUE_EVENT_CASE_SQL,
    _INBOX_CASE_JOIN_SQL,
    _STAFF_REPLY_VISIBLE_SQL,
    _EFFECTIVE_HISTORY_SCOPE_SQL,
    _EFFECTIVE_HISTORY_REPLY_SQL,
    _INBOX_VALID_BATCH_SQL,
    _INBOX_SESSION_SECONDS,
    _inbox_session_ctes,
)


class MessageHistory:
    def _effective_history_cutoff(self, received_at_epoch: float, now: float) -> float:
        cutoff = received_at_epoch - _INBOX_SESSION_SECONDS
        return max(cutoff, now - self.retention_seconds) if self.retention_seconds > 0 else cutoff

    def _sent_clarification_links_locked(
        self, account_id: str, reader_id: str, now: float,
    ) -> dict[int, list[int]]:
        """Link audited follow-ups only when one effective clarification could be the source."""
        links: dict[int, list[int]] = {}
        for row in self._conn.execute(
            f"""
            WITH source_batches AS (
                SELECT ie.batch_id, MAX(ie.seq) AS source_seq
                FROM inbound_events AS ie
                WHERE ie.account_id = :account AND ie.reader_id = :reader AND ie.batch_id IS NOT NULL
                GROUP BY ie.batch_id
            ), history AS (
                SELECT mb.account_id, mb.reader_id, mb.batch_id, s.source_seq,
                       mb.last_received_at_epoch AS received,
                       MAX(mb.last_received_at_epoch - {_INBOX_SESSION_SECONDS}, :retention_cutoff) AS cutoff
                FROM source_batches AS s JOIN merge_batches AS mb ON mb.batch_id = s.batch_id
                WHERE mb.account_id = :account AND mb.reader_id = :reader AND (
                    SELECT tr.clarified_already FROM triage_runs AS tr
                    WHERE tr.batch_id = mb.batch_id AND tr.generation = mb.generation
                    ORDER BY tr.run_id DESC LIMIT 1
                ) = 1
            )
            SELECT h.batch_id, MAX(original.batch_id) AS original_batch_id
            FROM history AS h
            JOIN outbound_replies AS o ON o.trigger_kind = 'clarify'
            LEFT JOIN triage_runs AS tr ON tr.run_id = o.outbox_run_id
            JOIN merge_batches AS original ON original.batch_id = COALESCE(tr.batch_id, o.trigger_ref_id)
              AND original.account_id = h.account_id AND original.reader_id = h.reader_id
              AND original.batch_id <> h.batch_id
            WHERE {_EFFECTIVE_HISTORY_REPLY_SQL}
              AND NOT EXISTS (SELECT 1 FROM history AS prev WHERE prev.source_seq < h.source_seq
                              AND prev.received >= o.created_at_epoch)
            GROUP BY h.batch_id HAVING COUNT(DISTINCT original.batch_id) = 1
            """,
            {
                "account": account_id, "reader": reader_id, "now": now,
                "retention_cutoff": now - self.retention_seconds if self.retention_seconds > 0 else float("-inf"),
            },
        ):
            batch_id, original_batch_id = row
            links.setdefault(batch_id, []).append(original_batch_id)
            links.setdefault(original_batch_id, []).append(batch_id)
        return links

    def get_effective_message_history(
        self, account_id: str, reader_id: str, *, batch_id: int, source_seq: int, received_at_epoch: float,
    ) -> list[dict[str, str]]:
        """Return recent reader-visible exchanges with sent clarifications marked."""
        visible_reader = f"""
            ie.account_id = :account AND ie.reader_id = :reader
            AND ie.received_at_epoch BETWEEN :cutoff AND :received
            AND ie.seq < :source AND ie.batch_id IS NOT :batch AND ie.event = ''
            AND (ie.msg_type IN ('image', 'link') OR (
                ie.msg_type = 'text' AND TRIM(ie.content) <> ''
                AND ie.filter_category NOT IN ('gray_enroll', 'invalid', 'unsupported')
            ))
            AND ie.ignored_at_epoch IS NULL AND (ie.expires_at_epoch IS NULL OR ie.expires_at_epoch > :now)
            AND NOT EXISTS ({_EVENT_CASE_LINKS_SQL})
        """
        with self._lock:
            now = self._clock()
            rows = self._conn.execute(
                f"""
                {_EFFECTIVE_HISTORY_SCOPE_SQL}
                SELECT 'reader' AS role,
                       CASE ie.msg_type WHEN 'image' THEN '[图片消息]' WHEN 'link' THEN '[链接消息]' ELSE ie.content END AS content,
                       '' AS kind, ie.received_at_epoch AS ts, 0 AS outgoing, ie.seq AS id
                FROM inbound_events AS ie
                WHERE {visible_reader}
                UNION ALL
                SELECT CASE WHEN o.trigger_kind IN ('staff_dashboard_reply', 'staff_feedback_receipt')
                            THEN 'staff' ELSE 'assistant' END,
                       CASE WHEN o.msg_type = 'image' THEN '[图片回复]' ELSE o.content END,
                       CASE WHEN o.trigger_kind = 'clarify' THEN 'clarify' ELSE '' END,
                       o.created_at_epoch, 1, o.reply_id
                FROM history AS h CROSS JOIN outbound_replies AS o
                LEFT JOIN triage_runs AS tr ON tr.run_id = o.outbox_run_id
                WHERE {_EFFECTIVE_HISTORY_REPLY_SQL}
                ORDER BY ts, outgoing, id
                """,
                {
                    "account": account_id, "reader": reader_id, "received": received_at_epoch,
                    "cutoff": self._effective_history_cutoff(received_at_epoch, now),
                    "source": source_seq, "batch": batch_id, "now": now,
                },
            )
            history: list[dict[str, str]] = []
            for row in rows:
                turn = {"role": row["role"], "content": row["content"]}
                if row["kind"]:
                    turn["kind"] = row["kind"]
                history.append(turn)
            return history

    def get_reply_updates(
        self, event_seq: int, after_seq: int, *, case_id: int | None, department: str | None,
        include_actions: bool,
    ) -> dict[str, Any] | None:
        """Poll an open composer. Only rebuild the session when the reader wrote again."""
        with self._lock:
            case = self.get_staff_case_target(case_id) if case_id is not None else None
            if case_id is not None and (not case or (department is not None and case["department"] != department)):
                return None
            clauses, params = self._retained_inbox_clauses(float(self._clock()))
            if not event_seq:
                if not case:
                    return None
                # A case without retained history needs its first linked message as anchor.
                anchor = self._conn.execute(
                    f"""SELECT ie.seq FROM inbound_events ie
                        WHERE ie.account_id = ? AND ie.reader_id = ? AND ie.seq > ?
                          AND {' AND '.join(clauses)} AND {_UNIQUE_EVENT_CASE_SQL} = ?
                        ORDER BY ie.seq LIMIT 1""",
                    (case["account_id"], case["reader_id"], after_seq, *params, case_id),
                ).fetchone()
                if not anchor:
                    return {}
                event_seq = anchor["seq"]
                after_seq = event_seq - 1
            else:
                anchor = self._conn.execute(
                    f"SELECT account_id, reader_id FROM inbound_events ie WHERE seq = ? AND {' AND '.join(clauses)}",
                    (event_seq, *params),
                ).fetchone()
                if not anchor or (case and (
                    anchor["account_id"] != case["account_id"] or anchor["reader_id"] != case["reader_id"]
                )):
                    return None
                if self.latest_reader_event_seq(anchor["account_id"], anchor["reader_id"]) <= after_seq:
                    return {}
            history = self.get_inbox_message_history(
                event_seq, department=department, include_actions=include_actions, scope="session",
            )
            if history is None:
                return None
            history["items"] = [item for item in history["items"]
                                if item["role"] == "reader" and item["seq"] > after_seq]
            return history if history["items"] else {}

    def _expand_inbox_history_scope_locked(
        self,
        target: sqlite3.Row,
        target_seq: int,
        account_id: str,
        reader_id: str,
        clauses: list[str],
        params: list[Any],
        *,
        session_scope: bool,
        department: str | None,
        now: float,
    ) -> tuple[set[int], set[int], list[sqlite3.Row], bool] | None:
        seqs: set[int] = {target_seq}
        batch_ids: set[int] = set()
        case_ids: set[int] = set()
        session_rows: list[sqlite3.Row] = []
        if session_scope:
            session_clauses = [*clauses, "ie.account_id = ?", "ie.reader_id = ?"]
            session_rows = self._conn.execute(
                f"""
                {_inbox_session_ctes(session_clauses, INBOX_FILTER_ALL)}
                SELECT sm.seq AS event_seq, o.reply_id, o.trigger_kind, o.trigger_ref_id,
                       o.content, o.delivery_mode, o.status, o.operator_username,
                       o.msg_type, o.attachment_id, o.created_at_epoch, o.created_at_utc
                FROM session_members AS sm
                LEFT JOIN session_reply_anchors AS a ON a.seq = sm.seq
                LEFT JOIN outbound_replies AS o ON o.reply_id = a.reply_id
                    AND {_STAFF_REPLY_VISIBLE_SQL}
                WHERE sm.session_seq = (SELECT session_seq FROM session_members WHERE seq = ?)
                """,
                (*params, account_id, reader_id, department, department, target_seq),
            ).fetchall()
            seqs = {int(row["event_seq"]) for row in session_rows}
            if not seqs:
                return None
            # Only the selected message's linked case supplies metadata to the dialog.
            linked_case = self._conn.execute(
                f"""SELECT linked.case_id FROM inbound_events AS ie
                {_INBOX_CASE_JOIN_SQL}
                WHERE ie.seq = ? AND {_INBOX_VALID_BATCH_SQL}""",
                (target_seq,),
            ).fetchone()
            if linked_case is not None and linked_case["case_id"] is not None:
                case_ids.add(int(linked_case["case_id"]))
        else:
            if target["batch_id"] is not None:
                batch_ids.add(int(target["batch_id"]))
            if target["staff_case_id"] is not None:
                case_ids.add(int(target["staff_case_id"]))

            # Defense in depth: catch cases referencing target_seq via source_event_seq or staff_case_messages.
            for crow in self._conn.execute(
                """
                    SELECT case_id FROM staff_cases
                    WHERE account_id = ? AND reader_id = ? AND source_event_seq = ?
                    UNION
                    SELECT scm.case_id FROM staff_case_messages AS scm
                    JOIN staff_cases AS sc ON sc.case_id = scm.case_id
                    WHERE sc.account_id = ? AND sc.reader_id = ? AND scm.event_seq = ?
                    """,
                (account_id, reader_id, target_seq, account_id, reader_id, target_seq),
            ).fetchall():
                case_ids.add(int(crow["case_id"]))

        clarification_links = (
            self._sent_clarification_links_locked(account_id, reader_id, now)
            if not session_scope and (batch_ids or case_ids)
            else {}
        )
        used_clarification = False
        handoff_context_cases: set[int] = set()

        # Expand legacy topics only. Session membership is fixed by the CTE.
        for _ in range(0 if session_scope else 12):
            before_size = (len(seqs), len(batch_ids), len(case_ids))

            if batch_ids:
                for bid in tuple(batch_ids):
                    related_batches = clarification_links.get(bid)
                    if related_batches:
                        for related in related_batches:
                            if related not in batch_ids:
                                batch_ids.add(related)
                                used_clarification = True

                b_ph = ",".join("?" for _ in batch_ids)
                b_params = [account_id, reader_id, *sorted(batch_ids)]
                for row in self._conn.execute(
                    f"""
                    SELECT staff_case_id FROM merge_batches
                    WHERE account_id = ? AND reader_id = ?
                      AND batch_id IN ({b_ph}) AND staff_case_id IS NOT NULL
                    UNION
                    SELECT staff_case_id FROM triage_runs
                    WHERE account_id = ? AND reader_id = ?
                      AND batch_id IN ({b_ph}) AND staff_case_id IS NOT NULL
                    """,
                    (*b_params, *b_params),
                ).fetchall():
                    case_ids.add(int(row["staff_case_id"]))

                for row in self._conn.execute(
                    f"""
                    SELECT seq, staff_case_id FROM inbound_events
                    WHERE account_id = ? AND reader_id = ?
                      AND batch_id IN ({b_ph})
                      AND LOWER(msg_type) <> 'event' AND event = ''
                    """,
                    b_params,
                ).fetchall():
                    seqs.add(int(row["seq"]))
                    if row["staff_case_id"] is not None:
                        case_ids.add(int(row["staff_case_id"]))

            if case_ids:
                c_ph = ",".join("?" for _ in case_ids)
                c_params = [account_id, reader_id, *sorted(case_ids)]
                for handoff in self._conn.execute(
                    f"""
                    SELECT staff_case_id, seq, received_at_epoch
                    FROM inbound_events
                    WHERE account_id = ? AND reader_id = ?
                      AND staff_case_id IN ({c_ph})
                      AND filter_category = 'human_request'
                      AND filter_reason = 'explicit_human_request'
                    ORDER BY received_at_epoch, seq
                    """,
                    c_params,
                ).fetchall():
                    case_id = int(handoff["staff_case_id"])
                    if case_id in handoff_context_cases:
                        continue
                    handoff_context_cases.add(case_id)
                    handoff_time = float(handoff["received_at_epoch"])
                    cutoff = handoff_time - WECHAT_INTERACTION_WINDOW_SECONDS
                    if self.retention_seconds > 0:
                        cutoff = max(cutoff, now - self.retention_seconds)
                    barrier = self._conn.execute(
                        """
                            SELECT received_at_epoch, seq FROM inbound_events
                            WHERE account_id = ? AND reader_id = ?
                              AND staff_case_id IS NOT NULL AND staff_case_id <> ?
                              AND received_at_epoch >= ?
                              AND (received_at_epoch < ? OR (received_at_epoch = ? AND seq < ?))
                            ORDER BY received_at_epoch DESC, seq DESC LIMIT 1
                            """,
                        (account_id, reader_id, case_id, cutoff, handoff_time, handoff_time, int(handoff["seq"])),
                    ).fetchone()
                    barrier_time = float(barrier["received_at_epoch"]) if barrier else cutoff
                    barrier_seq = int(barrier["seq"]) if barrier else 0
                    for row in self._conn.execute(
                        """
                            SELECT seq FROM inbound_events
                            WHERE account_id = ? AND reader_id = ?
                              AND staff_case_id IS NULL
                              AND LOWER(msg_type) <> 'event' AND event = ''
                              AND (received_at_epoch > ? OR (received_at_epoch = ? AND seq > ?))
                              AND (received_at_epoch < ? OR (received_at_epoch = ? AND seq < ?))
                              AND (expires_at_epoch IS NULL OR expires_at_epoch > ?)
                            ORDER BY received_at_epoch DESC, seq DESC
                            """,
                        (account_id, reader_id, barrier_time, barrier_time, barrier_seq,
                         handoff_time, handoff_time, int(handoff["seq"]), now),
                    ).fetchall():
                        seqs.add(int(row["seq"]))

                for row in self._conn.execute(
                    f"""
                    SELECT seq, batch_id FROM inbound_events
                    WHERE account_id = ? AND reader_id = ?
                      AND staff_case_id IN ({c_ph})
                      AND LOWER(msg_type) <> 'event' AND event = ''
                    """,
                    c_params,
                ).fetchall():
                    seqs.add(int(row["seq"]))
                    if row["batch_id"] is not None:
                        batch_ids.add(int(row["batch_id"]))

                for row in self._conn.execute(
                    f"""
                    SELECT batch_id FROM merge_batches
                    WHERE account_id = ? AND reader_id = ? AND staff_case_id IN ({c_ph})
                    UNION
                    SELECT batch_id FROM triage_runs
                    WHERE account_id = ? AND reader_id = ? AND staff_case_id IN ({c_ph})
                    """,
                    (*c_params, *c_params),
                ).fetchall():
                    batch_ids.add(int(row["batch_id"]))

                for row in self._conn.execute(
                    f"""
                    SELECT event_seq, batch_id FROM staff_case_messages
                    WHERE case_id IN ({c_ph})
                    """,
                    tuple(sorted(case_ids)),
                ).fetchall():
                    if row["event_seq"] is not None:
                        seqs.add(int(row["event_seq"]))
                    if row["batch_id"] is not None:
                        batch_ids.add(int(row["batch_id"]))

            if (len(seqs), len(batch_ids), len(case_ids)) == before_size:
                break
        return seqs, case_ids, session_rows, used_clarification
