"""Shared SQL fragments for inbox membership, visibility, and replies."""

from __future__ import annotations

from .db_common import (
    _AUTO_REPLY_BATCH_TRIGGER_KINDS_SQL,
    _AUTO_REPLY_CASE_TRIGGER_KINDS_SQL,
    _AUTO_REPLY_FALLBACK_BATCH_TRIGGER_KINDS_SQL,
    INBOX_FILTER_HIDE_AUTO,
    INBOX_FILTER_HIDE_REPLIED,
)


# UNION deduplicates independent links to the same case. Never pick between conflicting cases.
_EVENT_CASE_LINKS_SQL = """
    SELECT ie.staff_case_id AS case_id WHERE ie.staff_case_id IS NOT NULL
    UNION SELECT case_id FROM staff_cases WHERE source_event_seq = ie.seq
    UNION SELECT case_id FROM staff_case_messages WHERE event_seq = ie.seq
    UNION SELECT staff_case_id FROM merge_batches WHERE batch_id = ie.batch_id AND staff_case_id IS NOT NULL
"""
_UNIQUE_EVENT_CASE_SQL = f"""(SELECT MIN(case_id) FROM ({_EVENT_CASE_LINKS_SQL}) HAVING COUNT(*) = 1)"""
_INBOX_CASE_JOIN_SQL = f"""LEFT JOIN staff_cases AS linked ON linked.case_id = {_UNIQUE_EVENT_CASE_SQL}
    AND linked.account_id = ie.account_id AND linked.reader_id = ie.reader_id"""


# Bind the confirmation to the case and its last message, not a coarse timestamp.
_IGNORE_VERSION_EXPR_SQL = """CASE WHEN lower(trim(linked.case_kind)) = 'emergency' THEN
    COALESCE((SELECT value FROM schema_meta WHERE key = 'maintenance_epoch'), '0') || ':' ||
    linked.case_id || ':' || linked.ignore_revision || ':' ||
    COALESCE((SELECT MAX(m.item_id) FROM staff_case_messages m
                                      WHERE m.case_id = linked.case_id), 0)
END"""
_IGNORE_VERSION_SQL = f"{_IGNORE_VERSION_EXPR_SQL} AS ignore_version"


# A direct inbox reply may share a reader with a ticket without belonging to it.
_STAFF_REPLY_CASE_SQL = """CASE o.trigger_kind
    WHEN 'staff_case_reply' THEN o.trigger_ref_id
    WHEN 'staff_dashboard_reply' THEN o.outbox_case_id END"""
_STAFF_REPLY_VISIBLE_SQL = f"""(
    ? IS NULL OR o.status = 'sent' OR {_STAFF_REPLY_CASE_SQL} IS NULL OR EXISTS (
        SELECT 1 FROM staff_cases AS sc
        WHERE sc.case_id = {_STAFF_REPLY_CASE_SQL} AND sc.department = NULLIF(?, '')
    )
)"""


# For colliding legacy references, the first matching reply belongs to the direct greeting.
_INBOX_DIRECT_GREETING_SQL = """(o.outbox_run_id IS NULL AND EXISTS (
    SELECT 1 FROM inbound_events g WHERE g.seq = o.trigger_ref_id AND g.account_id = o.account_id
      AND g.reader_id = o.reader_id AND g.batch_id IS NULL AND g.filter_category = 'greeting'
) AND NOT EXISTS (
    SELECT 1 FROM outbound_replies prior
    WHERE prior.trigger_kind = 'greeting' AND prior.trigger_ref_id = o.trigger_ref_id
      AND prior.account_id = o.account_id AND prior.reader_id = o.reader_id
      AND prior.outbox_run_id IS NULL AND prior.reply_id < o.reply_id
      AND (prior.outbox_event_seq IS NULL OR prior.outbox_event_seq = o.trigger_ref_id)
))"""
_INBOX_REPLY_SNAPSHOT_SQL = """o.created_at_epoch >= ie.received_at_epoch
    AND (o.outbox_reader_event_seq IS NULL OR ie.seq <= o.outbox_reader_event_seq)"""
_INBOX_GREETING_REPLY_MATCH_SQL = f"""{_INBOX_REPLY_SNAPSHOT_SQL}
    AND ie.seq = COALESCE(o.outbox_event_seq, CASE
        WHEN {_INBOX_DIRECT_GREETING_SQL} THEN o.trigger_ref_id
        WHEN ie.batch_id = o.trigger_ref_id THEN (
            SELECT MAX(ie.seq) FROM inbound_events AS ie
            WHERE ie.batch_id = o.trigger_ref_id AND ie.account_id = o.account_id
              AND ie.reader_id = o.reader_id AND {_INBOX_REPLY_SNAPSHOT_SQL}
        )
    END)"""
_INBOX_AUTO_REPLY_MATCH_SQL = (
    "o.account_id = ie.account_id "
    "AND o.reader_id = ie.reader_id "
    "AND o.trigger_kind NOT IN ('staff_dashboard_reply', 'staff_case_reply', 'staff_feedback_receipt') "
    "AND ("
    f"(ie.batch_id IS NOT NULL AND o.trigger_kind IN ({_AUTO_REPLY_BATCH_TRIGGER_KINDS_SQL}) "
    "AND o.trigger_kind <> 'greeting' AND o.trigger_ref_id = ie.batch_id) "
    f"OR (ie.staff_case_id IS NOT NULL AND o.trigger_kind IN ({_AUTO_REPLY_CASE_TRIGGER_KINDS_SQL}) AND o.trigger_ref_id = ie.staff_case_id AND o.created_at_epoch >= ie.received_at_epoch) "
    f"OR (ie.staff_case_id IS NULL AND ie.batch_id IS NOT NULL AND o.trigger_kind IN ({_AUTO_REPLY_FALLBACK_BATCH_TRIGGER_KINDS_SQL}) AND o.trigger_ref_id = ie.batch_id AND o.created_at_epoch >= ie.received_at_epoch AND NOT EXISTS (SELECT 1 FROM staff_cases sc WHERE sc.case_id = o.trigger_ref_id AND sc.account_id = o.account_id AND sc.reader_id = o.reader_id AND sc.created_at_epoch <= o.created_at_epoch AND sc.updated_at_epoch >= ie.received_at_epoch)) "
    "OR (ie.feedback_id IS NOT NULL AND o.trigger_kind = 'feedback' AND o.trigger_ref_id = ie.feedback_id) "
    "OR (o.trigger_kind = 'gray_enroll' AND o.trigger_ref_id = ie.seq)"
    f"OR (o.trigger_kind = 'greeting' AND {_INBOX_GREETING_REPLY_MATCH_SQL})"
    ")"
)
_EFFECTIVE_HISTORY_SCOPE_SQL = """
    WITH history(account_id, reader_id, cutoff, received, source_seq, batch_id) AS (
        VALUES (:account, :reader, :cutoff, :received, :source, :batch)
    )
"""
_EFFECTIVE_HISTORY_REPLY_SQL = f"""
    o.account_id = h.account_id AND o.reader_id = h.reader_id
    AND o.created_at_epoch BETWEEN h.cutoff AND h.received AND o.status = 'sent'
    AND (o.msg_type = 'image' OR (o.msg_type = 'text' AND TRIM(o.content) <> ''))
    AND o.outbox_case_id IS NULL AND o.trigger_kind NOT IN (
        'staff_case_reply', 'gray_enroll', {_AUTO_REPLY_CASE_TRIGGER_KINDS_SQL}
    )
    AND tr.staff_case_id IS NULL
    AND (o.outbox_reader_event_seq IS NULL OR o.outbox_reader_event_seq < h.source_seq)
    AND NOT EXISTS (
        SELECT 1 FROM inbound_events AS ie
        WHERE ie.account_id = o.account_id AND ie.reader_id = o.reader_id
          AND (ie.seq = o.outbox_event_seq OR ie.batch_id = tr.batch_id OR (
              o.outbox_event_seq IS NULL AND (
                  (o.trigger_kind IN ('staff_dashboard_reply', 'staff_feedback_receipt')
                      AND ie.seq = o.trigger_ref_id) OR ({_INBOX_AUTO_REPLY_MATCH_SQL})
              )
          ))
          AND (ie.seq >= h.source_seq OR ie.batch_id = h.batch_id OR ie.ignored_at_epoch IS NOT NULL
              OR ie.filter_category = 'gray_enroll' OR ie.expires_at_epoch <= :now
              OR EXISTS ({_EVENT_CASE_LINKS_SQL}))
    )
"""


# Anchor drafts at generation; don't attach a sent reply to an unseen batch member.
_INBOX_ROW_REPLY_MATCH_SQL = f"""
    {_INBOX_AUTO_REPLY_MATCH_SQL}
    AND ie.seq <= COALESCE(o.outbox_reader_event_seq, o.outbox_event_seq, ie.seq)
    AND (o.status <> 'shadow' OR ie.seq = COALESCE(o.outbox_event_seq, (
        SELECT MAX(ie.seq) FROM inbound_events AS ie
        WHERE {_INBOX_REPLY_SNAPSHOT_SQL} AND {_INBOX_AUTO_REPLY_MATCH_SQL}
    )))
"""
_INBOX_VALID_BATCH_SQL = """(ie.batch_id IS NULL OR EXISTS (
    SELECT 1 FROM merge_batches AS mb
    WHERE mb.batch_id = ie.batch_id AND mb.account_id = ie.account_id AND mb.reader_id = ie.reader_id
))"""
_INBOX_VALID_CASE_LINKS_SQL = f"""({_INBOX_VALID_BATCH_SQL}
    AND (linked.case_id IS NOT NULL OR NOT EXISTS ({_EVENT_CASE_LINKS_SQL})))"""
_INBOX_SESSION_WRITE_FIELDS_SQL = """linked.status AS session_case_status,
    linked.case_kind AS session_case_kind, linked.ignore_revision, linked.transfer_version,
    linked.updated_at_epoch AS session_case_updated,
    (SELECT MAX(item_id) FROM staff_case_messages WHERE case_id = linked.case_id) AS session_case_last_item,
    (lower(trim(linked.case_kind)) = 'emergency' AND linked.status IN ('open', 'replied')) AS session_emergency,
    NOT EXISTS (SELECT 1 FROM batch_messages bm WHERE bm.event_seq = ie.seq
        AND bm.batch_id IS NOT ie.batch_id) AS valid_batch_message,
    COALESCE((SELECT value FROM schema_meta WHERE key = 'maintenance_epoch'), '0') AS session_epoch"""
_INBOX_GROUP_AUTO_REPLY_MATCH_SQL = f"{_INBOX_AUTO_REPLY_MATCH_SQL} AND {_INBOX_REPLY_SNAPSHOT_SQL}"


def _inbox_staff_reply_match_sql(*, grouped: bool = False) -> str:
    related_triggers = (
        "o.trigger_kind = 'staff_dashboard_reply'" if grouped
        else "o.trigger_kind IN ('staff_dashboard_reply', 'staff_feedback_receipt')"
    )
    batch_guard = f"AND {_INBOX_VALID_BATCH_SQL} AND {_INBOX_REPLY_SNAPSHOT_SQL}" if grouped else ""
    case_guard = f"AND {_INBOX_REPLY_SNAPSHOT_SQL}" if grouped else ""
    # A receipt only covers another event when both explicitly belong to the same feedback record.
    shared_receipt = f"""OR (o.trigger_kind = 'staff_feedback_receipt' AND ie.feedback_id IS NOT NULL
        AND {_INBOX_REPLY_SNAPSHOT_SQL} AND EXISTS (
            SELECT 1 FROM inbound_events AS ie_f
            JOIN feedback_records AS f ON f.feedback_id = ie_f.feedback_id
                AND f.account_id = ie.account_id AND f.reader_id = ie.reader_id
            WHERE ie_f.seq = o.trigger_ref_id AND ie_f.account_id = ie.account_id
              AND ie_f.reader_id = ie.reader_id AND ie_f.feedback_id = ie.feedback_id
        ))""" if grouped else ""
    return f"""o.account_id = ie.account_id AND o.reader_id = ie.reader_id AND (
        (o.trigger_kind IN ('staff_dashboard_reply', 'staff_feedback_receipt') AND o.trigger_ref_id = ie.seq)
        OR (ie.batch_id IS NOT NULL AND {related_triggers} {batch_guard} AND EXISTS (
            SELECT 1 FROM inbound_events AS ie_b
            WHERE ie_b.seq = o.trigger_ref_id AND ie_b.account_id = ie.account_id
              AND ie_b.reader_id = ie.reader_id AND ie_b.batch_id = ie.batch_id
        ))
        OR (ie.staff_case_id IS NOT NULL AND o.created_at_epoch >= ie.received_at_epoch {case_guard} AND (
            (o.trigger_kind = 'staff_case_reply' AND o.trigger_ref_id = ie.staff_case_id)
            OR ({related_triggers} AND EXISTS (
                SELECT 1 FROM inbound_events AS ie_c
                WHERE ie_c.seq = o.trigger_ref_id AND ie_c.account_id = ie.account_id
                  AND ie_c.reader_id = ie.reader_id AND ie_c.staff_case_id = ie.staff_case_id
            ))
        ))
        {shared_receipt}
    )"""


_INBOX_STAFF_REPLY_MATCH_SQL = _inbox_staff_reply_match_sql()
_INBOX_GROUP_STAFF_REPLY_MATCH_SQL = _inbox_staff_reply_match_sql(grouped=True)


def _inbox_sent_reply_sql(match_sql: str) -> str:
    return f"EXISTS (SELECT 1 FROM outbound_replies AS o INDEXED BY idx_outbound_reader_time WHERE o.status = 'sent' AND {match_sql})"


def _append_inbox_filter_clauses(clauses: list[str], inbox_filter: str, *, grouped: bool = False) -> None:
    """Append SQL predicates for the resolved librarian inbox filter."""
    if inbox_filter in (INBOX_FILTER_HIDE_AUTO, INBOX_FILTER_HIDE_REPLIED):
        clauses.append("ie.ignored_at_epoch IS NULL")
        auto_match = _INBOX_GROUP_AUTO_REPLY_MATCH_SQL if grouped else _INBOX_AUTO_REPLY_MATCH_SQL
        clauses.append(f"NOT {_inbox_sent_reply_sql(auto_match)}")
    if inbox_filter == INBOX_FILTER_HIDE_REPLIED:
        staff_match = _INBOX_GROUP_STAFF_REPLY_MATCH_SQL if grouped else _INBOX_STAFF_REPLY_MATCH_SQL
        clauses.append(f"NOT {_inbox_sent_reply_sql(staff_match)}")


def _inbox_group_ctes(clauses: list[str], inbox_filter: str) -> str:
    """Select complete retained groups; keep a group if any member still matches the filter."""
    visible: list[str] = []
    _append_inbox_filter_clauses(visible, inbox_filter, grouped=True)
    visibility_column = f", ({' AND '.join(visible)}) AS visible" if visible else ""
    return f"""WITH inbox_members AS (
        SELECT ie.seq, mb.batch_id AS valid_batch_id,
               CASE WHEN mb.batch_id IS NULL THEN ie.seq END AS unbatched_seq
               {visibility_column}
        FROM inbound_events AS ie
        LEFT JOIN merge_batches AS mb ON mb.batch_id = ie.batch_id
          AND mb.account_id = ie.account_id AND mb.reader_id = ie.reader_id
        WHERE {' AND '.join(clauses)}
    ), inbox_groups AS (
        SELECT MAX(seq) AS group_seq, valid_batch_id, unbatched_seq
        FROM inbox_members
        GROUP BY valid_batch_id, unbatched_seq
        {"HAVING MAX(visible)" if visible else ""}
    )"""


_INBOX_SESSION_SECONDS = 24 * 3600
_INBOX_SESSION_AUTO_ANSWER_KINDS = (
    "preset_exact", "preset_learned", "preset_decision", "tier2_short", "tier2_long", "triage_reply",
)
_INBOX_SESSION_AUTO_ANSWER_KINDS_SQL = ", ".join(f"'{kind}'" for kind in _INBOX_SESSION_AUTO_ANSWER_KINDS)


def _inbox_session_ctes(clauses: list[str], inbox_filter: str) -> str:
    """Group retained reader turns into display sessions and calculate confirmed reply progress."""
    having = {
        INBOX_FILTER_HIDE_AUTO: "HAVING NOT session_auto_handled",
        INBOX_FILTER_HIDE_REPLIED: "HAVING NOT session_handled",
    }.get(inbox_filter, "")
    # Replies belong to the message they answer. A delayed reply on an older thread
    # must not extend a newer one. Only check for bridging replies after a 24h gap.
    return f"""WITH RECURSIVE turns AS (
        SELECT ie.seq, ie.account_id, ie.reader_id, ie.received_at_epoch,
               COALESCE(mb.batch_id, -ie.seq) AS batch_key,
               LEAD(ie.seq) OVER reader AS next_seq,
               LAG(ie.received_at_epoch) OVER reader AS previous_time
        FROM inbound_events ie LEFT JOIN merge_batches mb ON mb.batch_id = ie.batch_id
          AND mb.account_id = ie.account_id AND mb.reader_id = ie.reader_id
        WHERE {' AND '.join(clauses)}
        WINDOW reader AS (PARTITION BY ie.account_id, ie.reader_id ORDER BY ie.seq)
    ), session_reply_anchors AS (
        SELECT o.reply_id, MAX(ie.seq) AS seq
        FROM turns t JOIN inbound_events ie ON ie.seq = t.seq
        JOIN outbound_replies o ON o.account_id = ie.account_id AND o.reader_id = ie.reader_id
          AND {_INBOX_REPLY_SNAPSHOT_SQL} AND (
            o.outbox_event_seq = ie.seq OR (o.outbox_event_seq IS NULL AND (
                (o.trigger_kind IN ('staff_dashboard_reply', 'staff_feedback_receipt') AND o.trigger_ref_id = ie.seq)
                OR (o.trigger_kind = 'staff_case_reply' AND o.trigger_ref_id IN ({_EVENT_CASE_LINKS_SQL}))
                OR ({_INBOX_VALID_BATCH_SQL} AND {_INBOX_AUTO_REPLY_MATCH_SQL})
            ))
          )
        GROUP BY o.reply_id
    ), sent AS MATERIALIZED (
        SELECT a.seq, o.created_at_epoch, o.account_id, o.reader_id, o.trigger_kind, o.trigger_ref_id,
               o.outbox_reader_event_seq, COALESCE(o.outbox_reader_event_seq, a.seq) AS reader_event_snapshot
        FROM session_reply_anchors a JOIN outbound_replies o USING(reply_id) WHERE o.status = 'sent'
    ), activity AS (
        SELECT seq, MAX(ts) AS last_exchange FROM (
            SELECT seq, received_at_epoch AS ts FROM turns
            UNION ALL SELECT seq, created_at_epoch FROM sent
        ) GROUP BY seq
    ), chain(seq, next_seq, start_seq) AS (
        SELECT seq, next_seq, seq FROM turns WHERE previous_time IS NULL
        UNION ALL
        SELECT t.seq, t.next_seq, CASE WHEN t.received_at_epoch <= t.previous_time + {_INBOX_SESSION_SECONDS}
            OR EXISTS (SELECT 1 FROM sent s WHERE s.account_id = t.account_id AND s.reader_id = t.reader_id
                       AND s.seq BETWEEN chain.start_seq AND chain.seq
                       AND s.created_at_epoch BETWEEN t.received_at_epoch - {_INBOX_SESSION_SECONDS} AND t.received_at_epoch)
            THEN chain.start_seq ELSE t.seq END
        FROM chain JOIN turns t ON t.seq = chain.next_seq
    ), session_members AS (
        SELECT t.seq, c.start_seq, MAX(t.seq) OVER session AS session_seq,
               MAX(t.seq) OVER (PARTITION BY c.start_seq, t.batch_key) AS batch_seq,
               MAX(a.last_exchange) OVER session AS activity
        FROM chain c JOIN turns t ON t.seq = c.seq JOIN activity a ON a.seq = t.seq
        WINDOW session AS (PARTITION BY c.start_seq)
    ), session_answers AS (
        SELECT c.start_seq,
               MAX(CASE WHEN s.trigger_kind IN ({_INBOX_SESSION_AUTO_ANSWER_KINDS_SQL})
                        THEN s.reader_event_snapshot END) AS auto_through,
               MAX(CASE WHEN s.trigger_kind IN ('staff_dashboard_reply', 'staff_case_reply')
                        THEN s.reader_event_snapshot END) AS staff_through
        FROM sent s JOIN chain c ON c.seq = s.seq
        GROUP BY c.start_seq
    ), session_member_progress AS (
        SELECT sm.*, ie.ignored_at_epoch IS NOT NULL AS ignored,
               (sm.seq <= COALESCE(answer.auto_through, 0) OR EXISTS (
                   SELECT 1 FROM sent s WHERE s.account_id = ie.account_id AND s.reader_id = ie.reader_id AND (
                       (s.seq = sm.seq AND (
                           s.trigger_kind IN ('greeting', 'case_ack_close')
                           OR (s.trigger_kind = 'feedback' AND ie.filter_category = 'feedback')
                           OR (s.trigger_kind = 'gray_enroll' AND ie.filter_category = 'gray_enroll')
                       )) OR (s.trigger_kind = 'feedback' AND s.trigger_ref_id = ie.feedback_id
                              AND sm.seq <= s.reader_event_snapshot)
                   )
               )) AS auto_handled,
               (sm.seq <= COALESCE(answer.staff_through, 0) OR EXISTS (
                   SELECT 1 FROM sent s JOIN inbound_events r ON r.seq = s.seq
                   WHERE s.account_id = ie.account_id AND s.reader_id = ie.reader_id
                     AND s.trigger_kind = 'staff_feedback_receipt' AND (
                         (s.seq = sm.seq AND ie.filter_category = 'feedback')
                         OR (r.feedback_id = ie.feedback_id AND s.created_at_epoch >= ie.received_at_epoch
                             AND (s.outbox_reader_event_seq IS NULL OR sm.seq <= s.outbox_reader_event_seq))
                     )
               )) AS staff_handled
        FROM session_members sm JOIN inbound_events ie ON ie.seq = sm.seq
        LEFT JOIN session_answers answer ON answer.start_seq = sm.start_seq
    ), inbox_sessions AS (
        SELECT session_seq, activity,
               MIN(ignored OR auto_handled) AS session_auto_handled,
               MIN(ignored OR auto_handled OR staff_handled) AS session_handled,
               MAX(NOT ignored AND staff_handled) AS session_staff_replied
        FROM session_member_progress GROUP BY session_seq {having}
    )"""


_BATCH_HAS_COMPLETION_RECORD_SQL = (
    "("
    "EXISTS (SELECT 1 FROM triage_runs AS tr WHERE tr.batch_id = mb.batch_id AND tr.generation = mb.generation) "
    "OR EXISTS ("
    "SELECT 1 FROM outbound_replies AS o "
    "WHERE o.account_id = mb.account_id "
    "AND o.reader_id = mb.reader_id "
    "AND o.outbox_run_id IS NULL "
    "AND o.trigger_ref_id = mb.batch_id "
    "AND o.created_at_epoch >= mb.first_received_at_epoch "
    "AND ("
    f"(o.trigger_kind IN ({_AUTO_REPLY_BATCH_TRIGGER_KINDS_SQL}) "
    "AND (o.trigger_kind <> 'greeting' OR NOT EXISTS ("
    "SELECT 1 FROM inbound_events AS ie_g "
    "WHERE ie_g.seq = o.trigger_ref_id "
    "AND ie_g.account_id = o.account_id "
    "AND ie_g.reader_id = o.reader_id "
    "AND ie_g.batch_id IS NULL "
    "AND ie_g.filter_category = 'greeting'"
    "))) "
    f"OR (o.trigger_kind IN ({_AUTO_REPLY_FALLBACK_BATCH_TRIGGER_KINDS_SQL}) "
    "AND NOT EXISTS ("
    "SELECT 1 FROM staff_cases AS sc "
    "WHERE sc.case_id = o.trigger_ref_id "
    "AND sc.account_id = o.account_id "
    "AND sc.reader_id = o.reader_id"
    "))"
    ")"
    ")"
    ")"
)
_MEDIA_BATCH_FINISHED_WITHOUT_CASE_SQL = (
    "EXISTS ("
    "SELECT 1 FROM merge_batches AS mb "
    "WHERE mb.batch_id = {batch_id_expr} "
    "AND mb.status = 'flushed' "
    "AND mb.staff_case_id IS NULL "
    f"AND {_BATCH_HAS_COMPLETION_RECORD_SQL}"
    ")"
)
