"""SQLite WAL persistence layer for WeChat library support intake, merging, and staff cases."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
import time
import uuid
from typing import Any, Callable, Iterable, Literal, Sequence, overload
import unicodedata

from .auth import (
    ALL_LIBRARIAN_PERMISSIONS,
    DEFAULT_LIBRARIAN_PERMISSIONS,
    DEPARTMENT_LABELS,
    DUMMY_PASSWORD_HASH,
    RESERVED_BOOTSTRAP_USERNAMES,
    VALID_ROLES,
    DashboardPrincipal,
    SSOUsernameError,
    VerifiedDashboardCredentials,
    generate_session_token,
    hash_password,
    normalize_staff_email,
    hash_session_token,
    normalize_permissions,
    normalize_sso_username,
    valid_password,
    valid_username,
    verify_password,
)
from .eval_export import redact_eval_text
from .filters import FilterDecision, case_topic_scorer, default_same_case_matcher, is_reader_closing_ack
from .learned_rules import (
    DEFAULT_LEARN_AUTO_MIN_READERS,
    LearnedRule,
    MAX_STORED_READER_HASHES,
    VALID_LEARNED_MATCH_TYPES,
    VALID_LEARNED_STATUSES,
    VALID_LEARNED_TARGET_KINDS,
    normalize_learned_pattern,
    validate_exact_candidate,
    validate_regex_pattern,
)
from .media import (
    DEFAULT_CONTEXT_MEDIA_WINDOW_SECONDS,
    MediaStore,
    StaffFeedbackMediaStore,
    extract_image_metadata,
    extract_link_metadata,
    format_link_context_text,
    format_link_display_summary,
    parse_link_metadata_json,
    serialize_link_metadata,
)
from .notifications import (
    build_announcement_target_url,
    build_case_target_url,
    build_inbox_target_url,
    build_staff_feedback_target_url,
    classify_inbound_notification,
    classify_notification_reason,
    truncate_notification_text,
)
from .policies import PolicyCatalog
from .presets import normalize_alias_text
from .runtime_logs import log_warning, mask_reader_id
from .schema import (
    SCHEMA_SQL as _SCHEMA_SQL,
    SCHEMA_VERSION,
    BatchSnapshot,
    FlushOutcome,
    IngestResult,
    MediaAttachmentSnapshot,
    ServiceHealthCheckSnapshot,
    StaffCaseSnapshot,
    SystemLogSnapshot,
    coerce_headers_json as _coerce_headers_json,
    coerce_msg_id as _coerce_msg_id,
    coerce_str as _coerce_str,
    default_same_case_adapter as _default_same_case_adapter,
    utc_iso as _utc_iso,
)

DEFAULT_QUIET_SECONDS = 5.0
DEFAULT_MAX_WAIT_SECONDS = 15.0
DEFAULT_MERGE_ENABLED = True
DEFAULT_MAX_PREEMPTS = 2
DEFAULT_RETENTION_SECONDS = 0
DEFAULT_AUTO_CLOSE_REPLIED_SECONDS = 24 * 3600.0
DEFAULT_CLOSED_REOPEN_WINDOW_SECONDS = 72 * 3600.0
DEFAULT_HEALTH_CHECK_RETENTION_SECONDS = 14 * 24 * 3600.0
DEFAULT_LOG_RETENTION_SECONDS = 7 * 24 * 3600.0
DEFAULT_LOG_DEBUG_RETENTION_SECONDS = 3 * 24 * 3600.0
DEFAULT_LOG_MAX_ROWS = 50_000
DEFAULT_LOG_EXPORT_LIMIT = 10_000
DEFAULT_FEEDBACK_EXPORT_LIMIT = 10_000
ANNOUNCEMENT_TITLE_MAX_LEN = 120
ANNOUNCEMENT_CONTENT_MAX_LEN = 4000
STAFF_FEEDBACK_CATEGORIES: tuple[str, ...] = ("bug", "permission", "suggestion", "other")
STAFF_FEEDBACK_STATUSES: tuple[str, ...] = ("open", "in_progress", "resolved", "closed")
STAFF_FEEDBACK_TITLE_MAX_LEN = 120
STAFF_FEEDBACK_CONTENT_MAX_LEN = 4000
STAFF_FEEDBACK_CONTEXT_MAX_LEN = 200
STAFF_FEEDBACK_REPLY_MAX_LEN = 2000
_STAFF_FEEDBACK_DELETE_KEY_PREFIX = "staff_feedback_delete:"
# FK-safe child-before-parent deletion order for clearing operational conversation & triage history.
OPERATIONAL_HISTORY_TABLES: tuple[str, ...] = (
    "media_attachments",
    "triage_feedback",
    "triage_runs",
    "staff_case_transfers",
    "staff_case_messages",
    "batch_messages",
    "inbound_events",
    "merge_batches",
    "staff_cases",
    "feedback_records",
    "outbound_replies",
    "daily_inbound_stats",
)
RESTORABLE_CONFIG_TABLES: tuple[str, ...] = (
    "auto_reply_allowlist",
    "static_allowlist_opt_out",
    "preset_drafts",
    "learned_routing_rules",
    "builtin_template_overrides",
    "announcement_version_reads",
    "announcement_reads",
    "announcements",
)
_REQUIRED_BACKUP_TABLES: frozenset[str] = frozenset(
    {"inbound_events", "merge_batches", "staff_cases"}
)
_REQUIRED_BACKUP_COLUMNS: dict[str, frozenset[str]] = {
    "inbound_events": frozenset(
        {
            "seq", "received_at_epoch", "received_at_utc", "create_time", "account_id",
            "reader_id", "msg_type", "event", "content", "filter_category", "filter_reason",
            "batch_id", "staff_case_id", "client_ip", "wx_headers_json", "raw_body",
            "expires_at_epoch",
        }
    ),
    "merge_batches": frozenset(
        {
            "batch_id", "account_id", "reader_id", "status", "first_received_at_epoch",
            "last_received_at_epoch", "quiet_deadline_epoch", "max_deadline_epoch",
            "flush_at_epoch", "message_count", "route_stage", "staff_case_id",
        }
    ),
    "staff_cases": frozenset(
        {
            "case_id", "account_id", "reader_id", "source_batch_id", "source_event_seq",
            "case_kind", "status", "summary", "latest_message", "created_at_epoch",
            "created_at_utc", "updated_at_epoch", "updated_at_utc", "closed_at_utc",
            "resolution_note",
        }
    ),
}
_SQLITE_HEADER_MAGIC = b"SQLite format 3\x00"
WECHAT_INTERACTION_WINDOW_SECONDS = 48 * 3600
WECHAT_INTERACTION_QUOTA_LIMIT = 5
VALID_HEALTH_STATUSES = frozenset({"ok", "degraded", "down", "unconfigured"})
VALID_PROBE_MODES = frozenset({"light", "deep"})
VALID_LOG_LEVELS = frozenset({"debug", "info", "warning", "error"})
_RUNTIME_INFRA_STAGE_PATHS = (
    "tier2_unavailable_fallback",
    "tier2_error_fallback",
)

_UTC8 = timezone(timedelta(hours=8))
_WEEKDAY_ZH = ("一", "二", "三", "四", "五", "六", "日")
_PURGE_CHUNK_SIZE = 500
_UNCOMMITTED_FLUSH_SQL = """
    mb.status = 'flushed' AND mb.route_stage = 'ready_for_triage' AND mb.staff_case_id IS NULL
    AND NOT EXISTS (
        SELECT 1 FROM triage_runs AS tr WHERE tr.batch_id = mb.batch_id AND tr.generation = mb.generation
    )
"""
_ROUTING_TIER1_PRESET = frozenset({"exact_alias", "decision_preset", "learned_exact", "learned_regex"})
_ROUTING_TIER2_RAG = frozenset({"tier2_short", "tier2_long"})
_ROUTING_CLARIFY = frozenset({"decision_clarify", "tier2_clarify"})
_ROUTING_STAFF_FALLBACK = frozenset(
    {
        "decision_emergency",
        "tier2_emergency",
        "decision_staff",
        "tier2_staff",
        "clarify_limit_fallback",
        "tier2_unavailable_fallback",
        "tier2_error_fallback",
        "tier2_fallback",
        "campus_followup",
        "staff_case_appended",
        "decision_case_followup",
        "fallback_case_followup",
        "reopened_closed_case_followup",
        "campus_staff",
    }
)
_AUTO_REPLY_BATCH_TRIGGER_KINDS: tuple[str, ...] = (
    "preset_exact",
    "preset_learned",
    "preset_decision",
    "tier2_short",
    "tier2_long",
    "clarify",
    "feedback",
    "vague_complaint",
    "fallback_unknown",
    "triage_reply",
    "greeting",
)
_AUTO_REPLY_CASE_TRIGGER_KINDS: tuple[str, ...] = (
    "emergency",
    "fallback_staff",
    "fallback_clarify_limit",
    "fallback_tier2_unavailable",
    "fallback_tier2_error",
    "fallback_unsupported",
    "case_ack_close",
    "staff_case_reopened",
    "campus_clarify",
    "campus_staff",
)
_AUTO_REPLY_FALLBACK_BATCH_TRIGGER_KINDS: tuple[str, ...] = (
    "fallback_staff",
    "fallback_clarify_limit",
    "fallback_tier2_unavailable",
    "fallback_tier2_error",
    "fallback_unsupported",
)
_AUTO_REPLY_BATCH_TRIGGER_KIND_SET = frozenset(_AUTO_REPLY_BATCH_TRIGGER_KINDS)
_SUPERSEDABLE_REPLY_TRIGGER_KINDS = _AUTO_REPLY_BATCH_TRIGGER_KIND_SET - {"greeting", "feedback"}
_SUPERSEDABLE_REPLY_TRIGGER_KINDS_SQL = ", ".join(f"'{k}'" for k in sorted(_SUPERSEDABLE_REPLY_TRIGGER_KINDS))
_AUTO_REPLY_BATCH_TRIGGER_KINDS_SQL = ", ".join(f"'{k}'" for k in _AUTO_REPLY_BATCH_TRIGGER_KINDS)
_AUTO_REPLY_CASE_TRIGGER_KINDS_SQL = ", ".join(f"'{k}'" for k in _AUTO_REPLY_CASE_TRIGGER_KINDS)
_AUTO_REPLY_FALLBACK_BATCH_TRIGGER_KINDS_SQL = ", ".join(
    f"'{k}'" for k in _AUTO_REPLY_FALLBACK_BATCH_TRIGGER_KINDS
)
_FLOW_STAGE_PREFERRED_TRIGGER_KINDS: dict[str, tuple[str, ...]] = {
    "exact_alias": ("preset_exact",),
    "learned_exact": ("preset_learned", "vague_complaint", "fallback_unknown", "greeting"),
    "learned_regex": ("preset_learned", "vague_complaint", "fallback_unknown", "greeting"),
    "decision_preset": ("preset_decision",),
    "decision_feedback": ("feedback",),
    "decision_greeting": ("greeting",),
    "decision_vague_complaint": ("vague_complaint",),
    "decision_unknown_fallback": ("fallback_unknown",),
    "decision_clarify": ("clarify",),
    "tier2_clarify": ("clarify",),
    "tier2_short": ("tier2_short",),
    "tier2_long": ("tier2_long",),
    "decision_emergency": ("emergency",),
    "tier2_emergency": ("emergency",),
    "decision_staff": ("fallback_staff",),
    "tier2_staff": ("fallback_staff",),
    "campus_staff": ("campus_clarify", "campus_staff"),
    "clarify_limit_fallback": ("fallback_clarify_limit",),
    "tier2_unavailable_fallback": ("fallback_tier2_unavailable",),
    "tier2_error_fallback": ("fallback_tier2_error",),
    "tier2_fallback": ("fallback_unsupported",),
    "decision_case_ack_close": ("case_ack_close",),
    "decision_case_followup": ("staff_case_reopened",),
    "fallback_case_followup": ("staff_case_reopened",),
    "reopened_closed_case_followup": ("staff_case_reopened",),
}
_FLOW_STAGE_STRICT_CASE_STAGES = frozenset(
    {
        "decision_case_ack_close",
        "decision_case_followup",
        "fallback_case_followup",
    }
)
_PRESET_DRAFT_DEDUPE_STATUSES: tuple[str, ...] = ("draft", "rejected", "published")
_GRAY_ENROLL_REDACTED_TEXT = "灰度名单口令消息，内容不展示"
INBOX_FILTER_ALL = "all"
INBOX_FILTER_HIDE_AUTO = "unreplied"
INBOX_FILTER_HIDE_REPLIED = "hide_replied"
VALID_INBOX_FILTERS: frozenset[str] = frozenset(
    {
        INBOX_FILTER_ALL,
        INBOX_FILTER_HIDE_AUTO,
        INBOX_FILTER_HIDE_REPLIED,
    }
)


def normalize_inbox_filter(
    inbox_filter: object = None,
    *,
    hide_auto_replied: bool = False,
) -> str:
    """Normalize a librarian inbox filter string with backward-compatible bool fallback."""
    raw = str(inbox_filter or "").strip().lower()
    if raw in VALID_INBOX_FILTERS:
        return raw
    return INBOX_FILTER_HIDE_AUTO if hide_auto_replied else INBOX_FILTER_ALL


def _canonical_case_kind(value: str) -> str:
    normalized = value.strip().lower()
    return normalized if normalized in ("emergency", "staff_todo") else value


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


def _epoch_to_utc8(epoch_seconds: float) -> datetime:
    return datetime.fromtimestamp(float(epoch_seconds), tz=_UTC8)


def _parse_closed_epoch(closed_at_utc: str | None, updated_at_epoch: float) -> float:
    if isinstance(closed_at_utc, str) and closed_at_utc.strip():
        raw = closed_at_utc.strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            pass
    return float(updated_at_epoch)


def _sanitize_json_floats(value: Any) -> Any:
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _sanitize_json_floats(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_json_floats(v) for v in value]
    return value


def _normalize_announcement_fields(title: str, content: str) -> tuple[str, str]:
    raw_title = "" if title is None else str(title)
    if any(
        ch not in ("\n", "\r", "\t") and unicodedata.category(ch) == "Cc"
        for ch in raw_title
    ):
        raise ValueError("announcement title contains invalid control characters")
    clean_title = " ".join(raw_title.split()).strip()
    if not clean_title:
        raise ValueError("announcement title cannot be empty")
    if len(clean_title) > ANNOUNCEMENT_TITLE_MAX_LEN:
        raise ValueError(f"announcement title exceeds {ANNOUNCEMENT_TITLE_MAX_LEN} characters")

    raw_content = "" if content is None else str(content)
    norm_content = raw_content.replace("\r\n", "\n").replace("\r", "\n")
    if any(
        ch not in ("\n", "\t") and unicodedata.category(ch) == "Cc"
        for ch in norm_content
    ):
        raise ValueError("announcement content contains invalid control characters")
    clean_content = norm_content.strip()
    if not clean_content:
        raise ValueError("announcement content cannot be empty")
    if len(clean_content) > ANNOUNCEMENT_CONTENT_MAX_LEN:
        raise ValueError(f"announcement content exceeds {ANNOUNCEMENT_CONTENT_MAX_LEN} characters")
    return clean_title, clean_content


SameCaseMatcher = Callable[[str, dict[str, Any], float], tuple[bool, str]]

_LEARNED_LABELED_ID_RE = re.compile(
    r"(?:学号|卡号|借书证(?:号)?|借阅证(?:号)?|一卡通(?:号)?|身份证(?:号)?|手机号)"
    r"\s*(?:是|为|[:=])?\s*[A-Za-z\d零〇一二两三四五六七八九壹贰叁肆伍陆柒捌玖]{3,}"
)


def _validate_learned_rule_privacy(*texts: str, policy_catalog: Any = None) -> None:
    catalog = policy_catalog or PolicyCatalog.default()
    for text in texts:
        normalized = unicodedata.normalize("NFKC", text).replace(r"\.", ".").replace(r"\-", "-")
        public_tokens = catalog.preset_and_redaction_guardrails.strip_allowed_public_tokens(normalized)
        if _LEARNED_LABELED_ID_RE.search(normalized) or redact_eval_text(public_tokens, policy_catalog=catalog)[1]:
            raise ValueError("private_pattern")


class IgnoreConfirmationRequired(ValueError):
    """An emergency case cannot be ignored without explicit false-alarm confirmation."""


class StaleIgnoreConfirmation(ValueError):
    """The case or its conversation changed after the confirmation form was rendered."""


class TriageTargetUnavailable(Exception):
    """A live follow-up cannot attach to the case selected during triage."""


class LastActiveAdminError(ValueError):
    """Raised when an update would remove the last active database administrator."""


class HistoryClearCleanupPending(RuntimeError):
    """Raised when isolated files from a committed history clear still need cleanup."""

    def __init__(self, epoch: int) -> None:
        super().__init__("history_clear_cleanup_pending")
        self.epoch = epoch


class SupportStore:
    """Thread-safe SQLite store managing inbound events, merge windows, feedbacks, and staff cases."""

    def __init__(
        self,
        db_path: Path,
        *,
        quiet_seconds: float = DEFAULT_QUIET_SECONDS,
        max_wait_seconds: float = DEFAULT_MAX_WAIT_SECONDS,
        merge_enabled: bool = DEFAULT_MERGE_ENABLED,
        max_preempts: int | None = DEFAULT_MAX_PREEMPTS,
        retention_seconds: float = DEFAULT_RETENTION_SECONDS,
        clock: Callable[[], float] = time.time,
        same_case_matcher: SameCaseMatcher = _default_same_case_adapter,
        defer_case_routing_to_triage: bool = False,
        context_media_window_seconds: float = DEFAULT_CONTEXT_MEDIA_WINDOW_SECONDS,
        replied_continuity_window_seconds: float = DEFAULT_AUTO_CLOSE_REPLIED_SECONDS,
        media_store: MediaStore | None = None,
        staff_feedback_media_store: StaffFeedbackMediaStore | None = None,
        filter_rules_getter: Callable[[], Any] | None = None,
    ) -> None:
        if quiet_seconds <= 0:
            raise ValueError("quiet_seconds must be positive")
        if max_wait_seconds < quiet_seconds:
            raise ValueError("max_wait_seconds must be >= quiet_seconds")
        if max_preempts is not None and max_preempts < 0:
            raise ValueError("max_preempts must be >= 0")
        self.db_path = Path(db_path)
        self.quiet_seconds = float(quiet_seconds)
        self.max_wait_seconds = float(max_wait_seconds)
        self.merge_enabled = bool(merge_enabled)
        self.max_preempts = None if max_preempts is None else int(max_preempts)
        self.retention_seconds = float(retention_seconds)
        self.defer_case_routing_to_triage = bool(defer_case_routing_to_triage)
        self.context_media_window_seconds = max(0.0, float(context_media_window_seconds))
        self.replied_continuity_window_seconds = max(0.0, float(replied_continuity_window_seconds))
        self.media_store: MediaStore | None = (
            media_store
            if media_store is not None
            else (MediaStore(self.db_path.parent / "media") if str(self.db_path) != ":memory:" else None)
        )
        self.staff_feedback_media_store: StaffFeedbackMediaStore | None = (
            staff_feedback_media_store
            if staff_feedback_media_store is not None
            else (
                StaffFeedbackMediaStore(self.db_path.parent / "staff-feedback-media")
                if str(self.db_path) != ":memory:"
                else None
            )
        )
        self._clock = clock
        self._same_case_matcher = same_case_matcher
        self._filter_rules_getter: Callable[[], Any] | None = filter_rules_getter
        self._campus_reply_parser: Callable[[str, str | None, str], str | None] | None = None
        self._lock = threading.RLock()
        self._wal_perms_checked = False
        self._inbox_count_revision: str | None = None
        self._inbox_counts: dict[tuple[bool, bool, str], int] = {}
        self._conn = self._open_connection()
        try:
            self._init_schema()
            epoch_row = self._conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'maintenance_epoch'"
            ).fetchone()
            self._maintenance_epoch = int(epoch_row[0]) if epoch_row is not None else 0
            with self._conn:
                self._apply_history_retention()
            self._enforce_permissions()
            if self.media_store is not None:
                try:
                    self.media_store.recover_staged_restore_files(
                        self.list_retained_media_storage_names()
                    )
                except OSError as exc:
                    log_warning(
                        "storage", "history.restore_media_recovery_failed",
                        "恢复图片暂存清理失败，将在下次启动重试",
                        detail={"errno": exc.errno}, store=self,
                    )
            self._recover_staff_feedback_deletes()
        except BaseException:
            self._conn.close()
            raise

    @property
    def maintenance_epoch(self) -> int:
        """Monotonic counter incremented on every history clear or backup restore."""
        with self._lock:
            return self._maintenance_epoch

    def apply_to_history(self, epoch: int | None, operation: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
        """Apply a short store operation only while its source IDs still name the same history."""
        with self._lock:
            if epoch != self._maintenance_epoch:
                return None
            return operation(*args, **kwargs)

    def set_filter_rules_getter(self, getter: Callable[[], Any] | None) -> None:
        """Attach or clear a zero-arg callable returning the live FilterRuleCatalog."""
        with self._lock:
            self._filter_rules_getter = getter

    def set_campus_reply_parser(self, parser: Callable[[str, str | None, str], str | None] | None) -> None:
        """Set the parser for short, unambiguous campus follow-ups."""
        with self._lock:
            self._campus_reply_parser = parser

    def _get_filter_rule_catalog(self) -> Any:
        getter = self._filter_rules_getter
        if getter is None:
            return None
        try:
            return getter()
        except Exception:
            return None

    def _open_connection(self) -> sqlite3.Connection:
        parent = self.db_path.parent
        parent_existed = parent.exists()
        parent.mkdir(parents=True, exist_ok=True)
        if not parent_existed and parent != parent.parent:
            try:
                st = parent.stat()
                if not (st.st_mode & stat.S_ISVTX):
                    os.chmod(parent, 0o700)
            except OSError:
                pass
        conn = sqlite3.connect(self.db_path, timeout=5.0, check_same_thread=False)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=FULL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("PRAGMA busy_timeout=5000;")
            return conn
        except BaseException:
            conn.close()
            raise

    def _apply_history_retention(self) -> None:
        """Remove legacy deadlines before the first read or purge, including after restore."""
        if self.retention_seconds <= 0:
            for table in ("inbound_events", "media_attachments"):
                self._conn.execute(
                    f"UPDATE {table} SET expires_at_epoch = NULL WHERE expires_at_epoch IS NOT NULL"
                )

    def _init_schema(self) -> None:
        with self._lock:
            meta_table = self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_meta'"
            ).fetchone()
            if meta_table is not None:
                ver_row = self._conn.execute(
                    "SELECT value FROM schema_meta WHERE key = 'schema_version'"
                ).fetchone()
                if ver_row is not None:
                    try:
                        existing_version = int(str(ver_row["value"]).strip())
                    except ValueError as exc:
                        raise RuntimeError(
                            f"invalid schema_version in database: {ver_row['value']!r}"
                        ) from exc
                    if existing_version > SCHEMA_VERSION:
                        raise RuntimeError(
                            f"database schema version {existing_version} is newer than supported version {SCHEMA_VERSION}"
                        )
            self._conn.executescript(_SCHEMA_SQL)
            existing_cols = {
                str(row["name"])
                for row in self._conn.execute("PRAGMA table_info(merge_batches)").fetchall()
            }
            staff_cases_cols = {
                str(row["name"])
                for row in self._conn.execute("PRAGMA table_info(staff_cases)").fetchall()
            }
            case_msg_cols = {
                str(row["name"])
                for row in self._conn.execute("PRAGMA table_info(staff_case_messages)").fetchall()
            }
            outbound_cols = {
                str(row["name"])
                for row in self._conn.execute("PRAGMA table_info(outbound_replies)").fetchall()
            }
            triage_cols = {
                str(row["name"])
                for row in self._conn.execute("PRAGMA table_info(triage_runs)").fetchall()
            }
            inbound_cols = {
                str(row["name"])
                for row in self._conn.execute("PRAGMA table_info(inbound_events)").fetchall()
            }
            user_cols = {
                str(row["name"])
                for row in self._conn.execute("PRAGMA table_info(dashboard_users)").fetchall()
            }
            preset_draft_cols = {
                str(row["name"])
                for row in self._conn.execute("PRAGMA table_info(preset_drafts)").fetchall()
            }
            learned_rule_cols = {
                str(row["name"])
                for row in self._conn.execute("PRAGMA table_info(learned_routing_rules)").fetchall()
            }
            with self._conn:
                if "eligible_reader_hashes_json" not in learned_rule_cols:
                    # Legacy aggregate confidence cannot prove which readers qualified.
                    self._conn.execute(
                        "ALTER TABLE learned_routing_rules ADD COLUMN "
                        "eligible_reader_hashes_json TEXT NOT NULL DEFAULT '[]'"
                    )
                if "generation" not in existing_cols:
                    self._conn.execute(
                        "ALTER TABLE merge_batches ADD COLUMN generation INTEGER NOT NULL DEFAULT 1"
                    )
                if "preempt_count" not in existing_cols:
                    self._conn.execute(
                        "ALTER TABLE merge_batches ADD COLUMN preempt_count INTEGER NOT NULL DEFAULT 0"
                    )
                if "preempt_locked" not in existing_cols:
                    self._conn.execute(
                        "ALTER TABLE merge_batches ADD COLUMN preempt_locked INTEGER NOT NULL DEFAULT 0"
                    )
                if "closed_by" not in staff_cases_cols:
                    self._conn.execute(
                        "ALTER TABLE staff_cases ADD COLUMN closed_by TEXT NOT NULL DEFAULT ''"
                    )
                for column, definition in (
                    ("department", "TEXT NOT NULL DEFAULT 'circulation'"),
                    ("campus", "TEXT"),
                    ("needs_campus", "INTEGER NOT NULL DEFAULT 0"),
                    ("campus_asked_at_epoch", "REAL"),
                    ("transfer_version", "INTEGER NOT NULL DEFAULT 0"),
                    ("ignore_revision", "INTEGER NOT NULL DEFAULT 0"),
                ):
                    if column not in staff_cases_cols:
                        self._conn.execute(f"ALTER TABLE staff_cases ADD COLUMN {column} {definition}")
                if "department" not in user_cols:
                    self._conn.execute("ALTER TABLE dashboard_users ADD COLUMN department TEXT")
                if "deleted_at_utc" not in user_cols:
                    self._conn.execute("ALTER TABLE dashboard_users ADD COLUMN deleted_at_utc TEXT")
                if "deleted_by" not in user_cols:
                    self._conn.execute("ALTER TABLE dashboard_users ADD COLUMN deleted_by TEXT")
                if "sso_username" not in user_cols:
                    self._conn.execute("ALTER TABLE dashboard_users ADD COLUMN sso_username TEXT COLLATE NOCASE")
                if "sso_email" not in user_cols:
                    self._conn.execute("ALTER TABLE dashboard_users ADD COLUMN sso_email TEXT COLLATE NOCASE")
                self._conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_dashboard_users_sso_username "
                    "ON dashboard_users(sso_username) WHERE sso_username IS NOT NULL"
                )
                self._conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_dashboard_users_sso_email "
                    "ON dashboard_users(sso_email) WHERE sso_email IS NOT NULL"
                )
                if "operator_username" not in case_msg_cols:
                    self._conn.execute(
                        "ALTER TABLE staff_case_messages ADD COLUMN operator_username TEXT NOT NULL DEFAULT ''"
                    )
                if "attachment_id" not in case_msg_cols:
                    self._conn.execute(
                        "ALTER TABLE staff_case_messages ADD COLUMN attachment_id INTEGER"
                    )
                if "link_meta_json" not in case_msg_cols:
                    self._conn.execute(
                        "ALTER TABLE staff_case_messages ADD COLUMN link_meta_json TEXT NOT NULL DEFAULT ''"
                    )
                if "operator_username" not in outbound_cols:
                    self._conn.execute(
                        "ALTER TABLE outbound_replies ADD COLUMN operator_username TEXT NOT NULL DEFAULT ''"
                    )
                if "msg_type" not in outbound_cols:
                    self._conn.execute(
                        "ALTER TABLE outbound_replies ADD COLUMN msg_type TEXT NOT NULL DEFAULT 'text'"
                    )
                if "attachment_id" not in outbound_cols:
                    self._conn.execute(
                        "ALTER TABLE outbound_replies ADD COLUMN attachment_id INTEGER"
                    )
                for column, definition in (
                    ("outbox_run_id", "INTEGER"),
                    ("outbox_event_seq", "INTEGER"),
                    ("outbox_epoch", "INTEGER"),
                    ("outbox_case_context", "TEXT NOT NULL DEFAULT ''"),
                    ("outbox_case_id", "INTEGER"),
                    ("outbox_expected_department", "TEXT"),
                    ("outbox_clear_ignored_seq", "INTEGER"),
                    ("outbox_reader_event_seq", "INTEGER"),
                ):
                    if column not in outbound_cols:
                        self._conn.execute(f"ALTER TABLE outbound_replies ADD COLUMN {column} {definition}")
                self._conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_outbound_run_id "
                    "ON outbound_replies(outbox_run_id) WHERE outbox_run_id IS NOT NULL"
                )
                if "learned_rule_id" not in triage_cols:
                    self._conn.execute(
                        "ALTER TABLE triage_runs ADD COLUMN learned_rule_id INTEGER"
                    )
                if "link_meta_json" not in inbound_cols:
                    self._conn.execute(
                        "ALTER TABLE inbound_events ADD COLUMN link_meta_json TEXT NOT NULL DEFAULT ''"
                    )
                if "context_consumed_at_epoch" not in inbound_cols:
                    self._conn.execute(
                        "ALTER TABLE inbound_events ADD COLUMN context_consumed_at_epoch REAL"
                    )
                if "ignored_at_epoch" not in inbound_cols:
                    self._conn.execute(
                        "ALTER TABLE inbound_events ADD COLUMN ignored_at_epoch REAL"
                    )
                if "ignored_by" not in inbound_cols:
                    self._conn.execute(
                        "ALTER TABLE inbound_events ADD COLUMN ignored_by TEXT NOT NULL DEFAULT ''"
                    )
                if "revision_note" not in preset_draft_cols:
                    self._conn.execute(
                        "ALTER TABLE preset_drafts ADD COLUMN revision_note TEXT NOT NULL DEFAULT ''"
                    )
                self._conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_inbound_pending_context
                    ON inbound_events(account_id, reader_id, context_consumed_at_epoch, received_at_epoch);
                    """
                )
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_inbound_cloud_received "
                    "ON inbound_events(received_at_epoch) WHERE transport = 'cloud'"
                )
                self._conn.execute("DROP INDEX IF EXISTS idx_merge_open_reader;")
                self._conn.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_merge_active_reader
                    ON merge_batches(account_id, reader_id)
                    WHERE status IN ('open', 'processing') AND preempt_locked = 0;
                    """
                )
                self._conn.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_merge_queued_reader
                    ON merge_batches(account_id, reader_id)
                    WHERE status = 'queued';
                    """
                )
                self._conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_merge_pending_dispatch_reader
                    ON merge_batches(account_id, reader_id, batch_id)
                    WHERE status = 'flushed' AND route_stage = 'ready_for_triage' AND staff_case_id IS NULL;
                    """
                )
                self._conn.execute(
                    "INSERT OR REPLACE INTO schema_meta(key, value) VALUES('schema_version', ?)",
                    (str(SCHEMA_VERSION),),
                )
                self._conn.execute(
                    "INSERT OR IGNORE INTO schema_meta(key, value) VALUES ('inbox_count_revision', '0')"
                )
                # Keep the revision in the same transaction as writes from any connection.
                for table in (
                    "inbound_events", "outbound_replies", "staff_cases", "staff_case_messages",
                    "merge_batches", "feedback_records",
                ):
                    for operation in ("INSERT", "UPDATE", "DELETE"):
                        self._conn.execute(
                            f"""
                            CREATE TRIGGER IF NOT EXISTS inbox_count_{table}_{operation.lower()}
                            AFTER {operation} ON {table}
                            BEGIN
                                UPDATE schema_meta SET value = CAST(value AS INTEGER) + 1
                                WHERE key = 'inbox_count_revision';
                            END
                            """
                        )
                if self._conn.execute(
                    "INSERT OR IGNORE INTO schema_meta(key, value) VALUES('case_kinds_normalized', '1')"
                ).rowcount:
                    self._normalize_stored_case_kinds()
                backfill_row = self._conn.execute(
                    "SELECT value FROM schema_meta WHERE key = 'daily_inbound_stats_backfilled'"
                ).fetchone()
                if backfill_row is None or str(backfill_row["value"]).strip() != "1":
                    self._backfill_daily_inbound_stats()
                    self._conn.execute(
                        "INSERT OR REPLACE INTO schema_meta(key, value) VALUES('daily_inbound_stats_backfilled', '1')"
                    )

    def _normalize_stored_case_kinds(self) -> None:
        variants = self._conn.execute(
            "SELECT DISTINCT case_kind FROM staff_cases WHERE case_kind NOT IN ('emergency', 'staff_todo')"
        ).fetchall()
        for (kind,) in variants:
            canonical = _canonical_case_kind(kind)
            if canonical != kind:
                self._conn.execute("UPDATE staff_cases SET case_kind = ? WHERE case_kind = ?", (canonical, kind))

    def _backfill_daily_inbound_stats(self) -> None:
        # Older backups can lack daily totals or retain higher counts after a purge.
        self._conn.execute(
            """
            INSERT INTO daily_inbound_stats(day_utc8, total_count)
            SELECT date(CAST(received_at_epoch AS INTEGER), 'unixepoch', '+8 hours'), COUNT(*)
            FROM inbound_events
            WHERE LOWER(msg_type) <> 'event' AND event = ''
            GROUP BY 1
            ON CONFLICT(day_utc8) DO UPDATE SET total_count = MAX(total_count, excluded.total_count)
            """
        )

    def _enforce_permissions(self) -> None:
        wal_seen = True
        for suffix in ("", "-wal", "-shm"):
            target = Path(f"{self.db_path}{suffix}")
            if target.exists():
                try:
                    os.chmod(target, 0o600)
                except OSError:
                    pass
            elif suffix in ("-wal", "-shm"):
                wal_seen = False
        if wal_seen:
            self._wal_perms_checked = True

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> SupportStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def now(self) -> float:
        return float(self._clock())

    def _row_to_batch(self, row: sqlite3.Row) -> BatchSnapshot:
        return BatchSnapshot(
            batch_id=int(row["batch_id"]),
            account_id=str(row["account_id"]),
            reader_id=str(row["reader_id"]),
            status=str(row["status"]),
            first_received_at_epoch=float(row["first_received_at_epoch"]),
            last_received_at_epoch=float(row["last_received_at_epoch"]),
            quiet_deadline_epoch=float(row["quiet_deadline_epoch"]),
            max_deadline_epoch=float(row["max_deadline_epoch"]),
            flush_at_epoch=float(row["flush_at_epoch"]),
            message_count=int(row["message_count"]),
            merged_text=row["merged_text"],
            flushed_at_epoch=float(row["flushed_at_epoch"]) if row["flushed_at_epoch"] is not None else None,
            route_stage=str(row["route_stage"]),
            staff_case_id=int(row["staff_case_id"]) if row["staff_case_id"] is not None else None,
            generation=int(row["generation"]),
            preempt_count=int(row["preempt_count"]),
            preempt_locked=bool(row["preempt_locked"]),
            maintenance_epoch=self._maintenance_epoch,
        )

    def _row_to_case(self, row: sqlite3.Row) -> StaffCaseSnapshot:
        keys = row.keys()
        closed_by = str(row["closed_by"]) if "closed_by" in keys and row["closed_by"] is not None else ""
        return StaffCaseSnapshot(
            case_id=int(row["case_id"]),
            account_id=str(row["account_id"]),
            reader_id=str(row["reader_id"]),
            case_kind=str(row["case_kind"]),
            status=str(row["status"]),
            summary=str(row["summary"]),
            latest_message=str(row["latest_message"]),
            created_at_utc=str(row["created_at_utc"]),
            updated_at_utc=str(row["updated_at_utc"]),
            updated_at_epoch=float(row["updated_at_epoch"]),
            closed_at_utc=row["closed_at_utc"],
            resolution_note=str(row["resolution_note"]),
            closed_by=closed_by,
            department=str(row["department"]),
            campus=row["campus"],
            needs_campus=bool(row["needs_campus"]),
            campus_asked_at_epoch=row["campus_asked_at_epoch"],
            transfer_version=int(row["transfer_version"]),
        )

    def find_inbound_message(self, payload: dict[str, Any]) -> sqlite3.Row | None:
        """Look up an existing WeChat callback for duplicate request tracing."""
        msg_id = _coerce_msg_id(payload.get("msg_id"))
        if not msg_id:
            return None
        account_id = _coerce_str(payload.get("to_user")).strip() or "default"
        with self._lock:
            return self._conn.execute(
                """
                SELECT seq, filter_category, filter_reason, batch_id, staff_case_id, reader_id
                FROM inbound_events WHERE dedup_key = ?
                """,
                (f"msg:{account_id}:{msg_id}",),
            ).fetchone()

    def ingest_event(
        self,
        payload: dict[str, Any],
        decision: FilterDecision,
        *,
        client_ip: str = "",
        received_at_epoch: float | None = None,
        static_member: bool = False,
        relay_id: str = "",
    ) -> IngestResult:
        """Persist an inbound event atomically, deduplicate, and route by Filter."""
        account_id = _coerce_str(payload.get("to_user")).strip() or "default"
        reader_id = _coerce_str(payload.get("from_user")).strip()
        msg_type = _coerce_str(payload.get("msg_type")).strip().lower()
        event_name = _coerce_str(payload.get("event")).strip()
        msg_id = _coerce_msg_id(payload.get("msg_id"))
        dedup_key = f"msg:{account_id}:{msg_id}" if msg_id else (f"relay:{relay_id}" if relay_id else None)

        with self._lock:
            now_epoch = float(self._clock() if received_at_epoch is None else received_at_epoch)
            if dedup_key:
                existing = self._conn.execute(
                    """
                    SELECT seq, filter_category, filter_reason, content, batch_id, staff_case_id, feedback_id
                    FROM inbound_events
                    WHERE dedup_key = ?
                    """,
                    (dedup_key,),
                ).fetchone()
                if existing is not None:
                    existing_batch = (
                        self.get_batch(int(existing["batch_id"]))
                        if existing["batch_id"] is not None
                        else None
                    )
                    return IngestResult(
                        duplicate=True,
                        maintenance_epoch=self._maintenance_epoch,
                        seq=int(existing["seq"]),
                        received_at_epoch=now_epoch,
                        filter_decision=FilterDecision(
                            category=str(existing["filter_category"]),
                            reason=str(existing["filter_reason"]),
                            normalized_text=str(existing["content"]),
                        ),
                        batch=existing_batch,
                        feedback_id=int(existing["feedback_id"]) if existing["feedback_id"] is not None else None,
                        staff_case_id=(
                            int(existing["staff_case_id"]) if existing["staff_case_id"] is not None else None
                        ),
                    )

            pre_flushed: list[FlushOutcome] = []
            if decision.category == "question" and reader_id and self.merge_enabled:
                open_row = self._conn.execute(
                    """
                    SELECT * FROM merge_batches
                    WHERE account_id = ? AND reader_id = ? AND status = 'open'
                    """,
                    (account_id, reader_id),
                ).fetchone()
                if open_row is not None and now_epoch >= float(open_row["flush_at_epoch"]):
                    outcome = self._flush_batch_locked(int(open_row["batch_id"]), now_epoch=now_epoch)
                    if outcome is not None:
                        pre_flushed.append(outcome)

            now_utc = _utc_iso(now_epoch)
            expires_at = now_epoch + self.retention_seconds if self.retention_seconds > 0 else None
            content_raw = _coerce_str(payload.get("content"))
            raw_body = _coerce_str(payload.get("raw_body"))
            link_meta = extract_link_metadata(
                msg_type=msg_type,
                content=content_raw,
                raw_body=raw_body,
                payload=payload,
            )
            image_meta = extract_image_metadata(
                msg_type=msg_type,
                raw_body=raw_body,
                payload=payload,
            )
            link_meta_json = serialize_link_metadata(link_meta)
            stored_content = (
                format_link_display_summary(link_meta)
                if msg_type == "link" and not content_raw.strip() and link_meta is not None
                else content_raw
            )

            with self._conn:
                cursor = self._conn.execute(
                    """
                    INSERT INTO inbound_events(
                        dedup_key, transport, received_at_epoch, received_at_utc, create_time,
                        account_id, reader_id, msg_type, event, msg_id, content,
                        filter_category, filter_reason, client_ip, wx_headers_json, raw_body,
                        expires_at_epoch, link_meta_json, context_consumed_at_epoch
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                    """,
                    (
                        dedup_key,
                        _coerce_str(payload.get("transport")),
                        now_epoch,
                        now_utc,
                        _coerce_str(payload.get("create_time")),
                        account_id,
                        reader_id,
                        msg_type,
                        event_name,
                        msg_id or None,
                        stored_content,
                        decision.category,
                        decision.reason,
                        client_ip,
                        _coerce_headers_json(payload.get("wx_headers")),
                        raw_body,
                        expires_at,
                        link_meta_json,
                    ),
                )
                seq = int(cursor.lastrowid)
                if msg_type != "event" and not event_name:
                    day_utc8 = _epoch_to_utc8(now_epoch).strftime("%Y-%m-%d")
                    self._conn.execute(
                        """
                        INSERT INTO daily_inbound_stats(day_utc8, total_count)
                        VALUES (?, 1)
                        ON CONFLICT(day_utc8) DO UPDATE SET total_count = total_count + 1
                        """,
                        (day_utc8,),
                    )

                effective_decision = decision
                batch_snapshot: BatchSnapshot | None = None
                feedback_id: int | None = None
                staff_case_id: int | None = None
                preempted_batch_id: int | None = None
                queued_behind_batch_id: int | None = None
                allowlist_enrolled: bool | None = None
                pending_media_attachment_id: int | None = None
                pending_media_wechat_id = ""
                pending_media_pic_url = ""

                if (
                    decision.category == "invalid"
                    and reader_id
                    and is_reader_closing_ack(content_raw, rule_catalog=self._get_filter_rule_catalog())
                ):
                    closed_ack_id = self._auto_close_replied_case_on_ack_locked(
                        account_id=account_id,
                        reader_id=reader_id,
                        ack_text=content_raw,
                        event_seq=seq,
                        now_epoch=now_epoch,
                    )
                    if closed_ack_id is not None:
                        staff_case_id = closed_ack_id
                        self._conn.execute(
                            "UPDATE inbound_events SET staff_case_id = ? WHERE seq = ?",
                            (staff_case_id, seq),
                        )

                elif (msg_type == "link" or decision.reason == "text_only_url") and link_meta is not None and reader_id:
                    link_ctx = format_link_context_text(link_meta)
                    if link_ctx:
                        active_batch_row = self._conn.execute(
                            """SELECT 1 FROM merge_batches
                               WHERE account_id = ? AND reader_id = ? AND status IN ('open', 'processing')
                                 AND last_received_at_epoch >= ? LIMIT 1""",
                            (account_id, reader_id, now_epoch - _INBOX_SESSION_SECONDS),
                        ).fetchone()
                        case = None if active_batch_row else self._session_human_case_locked(
                            account_id, reader_id, seq, now_epoch=now_epoch,
                        )
                        context_reason = "context_link_batch" if active_batch_row else ""
                        if not context_reason and case is None and self._conn.execute(
                            f"""{_EFFECTIVE_HISTORY_SCOPE_SQL}
                            SELECT 1 FROM history AS h CROSS JOIN outbound_replies AS o
                            LEFT JOIN triage_runs AS tr ON tr.run_id = o.outbox_run_id
                            WHERE o.trigger_kind = 'clarify' AND {_EFFECTIVE_HISTORY_REPLY_SQL}
                            ORDER BY o.created_at_epoch DESC, o.reply_id DESC LIMIT 1""",
                            {
                                "account": account_id, "reader": reader_id, "received": now_epoch,
                                "cutoff": self._effective_history_cutoff(now_epoch, now_epoch),
                                "source": seq, "batch": None, "now": now_epoch,
                            },
                        ).fetchone():
                            context_reason = "context_link_clarify"
                        if context_reason:
                            if self.merge_enabled:
                                batch_id = self._enqueue_debounce_locked(
                                    account_id=account_id, reader_id=reader_id, seq=seq,
                                    text_content=link_ctx, now_epoch=now_epoch,
                                )
                            else:
                                batch_id, preempted_batch_id, queued_behind_batch_id = self._enqueue_immediate_locked(
                                    account_id=account_id, reader_id=reader_id, seq=seq,
                                    text_content=link_ctx, now_epoch=now_epoch,
                                )
                            self._conn.execute(
                                """UPDATE inbound_events SET filter_category = 'question',
                                   filter_reason = ?, context_consumed_at_epoch = ? WHERE seq = ?""",
                                (context_reason, now_epoch, seq),
                            )
                            batch_snapshot = self.get_batch(batch_id)
                            effective_decision = FilterDecision(
                                category="question", reason=context_reason, normalized_text=link_ctx,
                            )
                        if case is not None:
                            case_id = int(case["case_id"])
                            self._attach_inbound_link_to_case_locked(
                                case_id=case_id, event_seq=seq, raw_link_json=link_meta_json,
                                ev_epoch=now_epoch, ev_utc=now_utc, batch_id=None,
                                now_epoch=now_epoch, now_utc=now_utc,
                            )
                            self._conn.execute(
                                """UPDATE staff_cases SET status = 'open', latest_message = ?,
                                   updated_at_epoch = ?, updated_at_utc = ? WHERE case_id = ?""",
                                (link_ctx, now_epoch, now_utc, case_id),
                            )
                            self._conn.execute(
                                "UPDATE inbound_events SET filter_reason = 'context_link_case' WHERE seq = ?",
                                (seq,),
                            )
                            staff_case_id = case_id
                            effective_decision = FilterDecision(
                                category=decision.category, reason="context_link_case", normalized_text=link_ctx,
                            )
                elif msg_type == "image" and reader_id:
                    pending_media_wechat_id = image_meta.media_id if image_meta is not None else ""
                    pending_media_pic_url = image_meta.pic_url if image_meta is not None else ""
                    att_cursor = self._conn.execute(
                        """
                        INSERT INTO media_attachments(
                            direction, account_id, reader_id, event_seq,
                            wechat_media_id, source_url, fetch_status,
                            created_at_epoch, created_at_utc, expires_at_epoch
                        ) VALUES ('inbound', ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
                        """,
                        (
                            account_id,
                            reader_id,
                            seq,
                            pending_media_wechat_id,
                            pending_media_pic_url,
                            now_epoch,
                            now_utc,
                            expires_at,
                        ),
                    )
                    pending_media_attachment_id = int(att_cursor.lastrowid)
                    active_batch = self._find_active_or_intriage_batch_for_media_locked(
                        account_id=account_id,
                        reader_id=reader_id,
                        now_epoch=now_epoch,
                    )
                    active_case = self._session_human_case_locked(account_id, reader_id, seq, now_epoch=now_epoch)
                    if active_batch is not None and (
                        active_case is None or active_batch[1] >= active_case["updated_at_epoch"]
                    ):
                        self._conn.execute(
                            "UPDATE media_attachments SET batch_id = ? WHERE attachment_id = ?",
                            (active_batch[0], pending_media_attachment_id),
                        )
                    elif active_case is not None:
                        active_case_id = int(active_case["case_id"])
                        self._conn.execute(
                            """
                            INSERT INTO staff_case_messages(
                                case_id, event_seq, sender_role, content, attachment_id,
                                created_at_epoch, created_at_utc
                            ) VALUES (?, ?, 'reader', '[图片消息]', ?, ?, ?)
                            """,
                            (active_case_id, seq, pending_media_attachment_id, now_epoch, now_utc),
                        )
                        self._conn.execute(
                            """
                            UPDATE staff_cases
                            SET status = 'open',
                                latest_message = '[图片消息]',
                                updated_at_epoch = ?,
                                updated_at_utc = ?
                            WHERE case_id = ?
                            """,
                            (now_epoch, now_utc, active_case_id),
                        )
                        self._conn.execute(
                            "UPDATE media_attachments SET case_id = ? WHERE attachment_id = ?",
                            (active_case_id, pending_media_attachment_id),
                        )
                        self._conn.execute(
                            """
                            UPDATE inbound_events
                            SET staff_case_id = ?,
                                context_consumed_at_epoch = ?
                            WHERE seq = ?
                            """,
                            (active_case_id, now_epoch, seq),
                        )
                        staff_case_id = active_case_id

                elif decision.category == "human_request" and reader_id:
                    staff_case_id, preempted_batch_id, handoff_reason = self._route_explicit_handoff_locked(
                        account_id=account_id,
                        reader_id=reader_id,
                        seq=seq,
                        text=decision.normalized_text,
                        now_epoch=now_epoch,
                        now_utc=now_utc,
                    )
                    effective_decision = FilterDecision(
                        category="human_request",
                        reason=handoff_reason,
                        normalized_text=decision.normalized_text,
                    )

                elif decision.category == "question" and reader_id and self._campus_reply_parser and (
                    (campus_case := self._recent_campus_case_locked(account_id, reader_id, now_epoch, 1800, before_seq=seq))
                    is not None
                ) and (
                    (campus := self._campus_reply_parser(content_raw, campus_case["campus"], str(campus_case["summary"])))
                    in ("sangpushan", "east_coast")
                ):
                    staff_case_id = int(campus_case["case_id"])
                    self._append_followup_to_staff_case_locked(
                        staff_case_id, merged_text=content_raw, source_event_seq=seq,
                        now_epoch=now_epoch, now_utc=now_utc,
                    )
                    self._conn.execute(
                        "UPDATE staff_cases SET campus = ? WHERE case_id = ?",
                        (campus, staff_case_id),
                    )
                    effective_decision = FilterDecision(
                        category="question", reason="campus_followup",
                        normalized_text=decision.normalized_text,
                    )
                    self._conn.execute(
                        "UPDATE inbound_events SET filter_reason = 'campus_followup' WHERE seq = ?", (seq,)
                    )

                elif decision.category == "question" and reader_id:
                    if is_reader_closing_ack(content_raw, rule_catalog=self._get_filter_rule_catalog()):
                        closed_ack_id = self._auto_close_replied_case_on_ack_locked(
                            account_id=account_id,
                            reader_id=reader_id,
                            ack_text=content_raw,
                            event_seq=seq,
                            now_epoch=now_epoch,
                        )
                        if closed_ack_id is not None:
                            staff_case_id = closed_ack_id
                            self._conn.execute(
                                "UPDATE inbound_events SET staff_case_id = ? WHERE seq = ?",
                                (staff_case_id, seq),
                            )
                    if staff_case_id is None:
                        link_prefix_lines: list[str] = []
                        consumed_ctx_seqs: list[int] = []
                        pending_image_seqs: list[int] = []
                        for ctx_row in self._list_pending_context_events_locked(
                            account_id=account_id,
                            reader_id=reader_id,
                            before_seq=seq,
                            now_epoch=now_epoch,
                        ):
                            ctx_seq = int(ctx_row["seq"])
                            ctx_type = str(ctx_row["msg_type"] or "").strip().lower()
                            ctx_reason = str(ctx_row["filter_reason"] or "").strip()
                            if ctx_type == "image":
                                pending_image_seqs.append(ctx_seq)
                            elif ctx_type == "link" or ctx_reason == "text_only_url":
                                parsed_ctx_meta = parse_link_metadata_json(ctx_row["link_meta_json"])
                                ctx_line = format_link_context_text(
                                    parsed_ctx_meta,
                                    prefix="读者附带链接",
                                )
                                if ctx_line:
                                    link_prefix_lines.append(ctx_line)
                                consumed_ctx_seqs.append(ctx_seq)

                        effective_text = (
                            "\n".join([*link_prefix_lines, decision.normalized_text])
                            if link_prefix_lines
                            else decision.normalized_text
                        )
                        if self.merge_enabled:
                            batch_id = self._enqueue_debounce_locked(
                                account_id=account_id,
                                reader_id=reader_id,
                                seq=seq,
                                text_content=effective_text,
                                now_epoch=now_epoch,
                            )
                        else:
                            batch_id, preempted_batch_id, queued_behind_batch_id = (
                                self._enqueue_immediate_locked(
                                    account_id=account_id,
                                    reader_id=reader_id,
                                    seq=seq,
                                    text_content=effective_text,
                                    now_epoch=now_epoch,
                                )
                            )
                        for ctx_seq in consumed_ctx_seqs:
                            self._conn.execute(
                                """
                                UPDATE inbound_events
                                SET batch_id = ?, context_consumed_at_epoch = ?
                                WHERE seq = ?
                                """,
                                (batch_id, now_epoch, ctx_seq),
                            )
                        reclaim_sql = _MEDIA_BATCH_FINISHED_WITHOUT_CASE_SQL.format(
                            batch_id_expr="media_attachments.batch_id"
                        )
                        for img_seq in pending_image_seqs:
                            self._conn.execute(
                                f"""
                                UPDATE media_attachments
                                SET batch_id = ?
                                WHERE event_seq = ? AND direction = 'inbound' AND case_id IS NULL
                                  AND (batch_id IS NULL OR {reclaim_sql})
                                """,
                                (batch_id, img_seq),
                            )
                        batch_snapshot = self.get_batch(batch_id)

                elif decision.category == "feedback":
                    feedback_id = self._record_feedback_locked(
                        account_id=account_id,
                        reader_id=reader_id,
                        seq=seq,
                        content=decision.normalized_text,
                        now_epoch=now_epoch,
                        now_utc=now_utc,
                    )

                elif decision.category == "emergency":
                    staff_case_id = self._record_emergency_locked(
                        account_id=account_id,
                        reader_id=reader_id,
                        seq=seq,
                        content=decision.normalized_text,
                        now_epoch=now_epoch,
                        now_utc=now_utc,
                    )

                elif decision.category == "gray_enroll" and reader_id:
                    # Toggle inside the MsgId dedup transaction, never on callback retries.
                    key = (account_id, reader_id)
                    if self.is_allowlisted(account_id, reader_id, static_member=static_member):
                        self._conn.execute(
                            "DELETE FROM auto_reply_allowlist WHERE account_id = ? AND reader_id = ?", key
                        )
                        if static_member:
                            self._conn.execute("INSERT INTO static_allowlist_opt_out VALUES (?, ?)", key)
                        allowlist_enrolled = False
                    elif static_member:
                        self._conn.execute(
                            "DELETE FROM static_allowlist_opt_out WHERE account_id = ? AND reader_id = ?", key
                        )
                        allowlist_enrolled = True
                    else:
                        allowlist_enrolled = self._enroll_allowlist_locked(
                            account_id=account_id, reader_id=reader_id, source="keyword",
                            now_epoch=now_epoch, now_utc=now_utc,
                        )

                reply_kind = ""
                reply_ref_id = None
                if reader_id and pending_media_attachment_id is None:
                    category = effective_decision.category
                    if category == "human_request" and effective_decision.reason == "explicit_human_request":
                        reply_kind, reply_ref_id = "fallback_staff", staff_case_id
                    elif category == "emergency":
                        reply_kind, reply_ref_id = category, staff_case_id
                    elif category == "feedback":
                        reply_kind, reply_ref_id = category, feedback_id
                    elif category == "greeting" and self._session_human_case_locked(
                        account_id, reader_id, seq, now_epoch=now_epoch,
                    ) is None:
                        reply_kind, reply_ref_id = category, seq
                    elif category == "gray_enroll":
                        reply_kind = "gray_enroll_added" if allowlist_enrolled else "gray_enroll_removed"
                        reply_ref_id = seq
                if reply_kind or pending_media_attachment_id is not None:
                    self._conn.execute(
                        "INSERT INTO pending_inbound_work VALUES (?, ?, ?, ?)",
                        (seq, reply_kind, reply_ref_id, pending_media_attachment_id),
                    )

            if not self._wal_perms_checked:
                self._enforce_permissions()
            return IngestResult(
                duplicate=False,
                maintenance_epoch=self._maintenance_epoch,
                seq=seq,
                received_at_epoch=now_epoch,
                filter_decision=effective_decision,
                batch=batch_snapshot,
                feedback_id=feedback_id,
                staff_case_id=staff_case_id,
                pre_flushed=tuple(pre_flushed),
                preempted_batch_id=preempted_batch_id,
                queued_behind_batch_id=queued_behind_batch_id,
                allowlist_enrolled=allowlist_enrolled,
                pending_media_attachment_id=pending_media_attachment_id,
                pending_media_wechat_id=pending_media_wechat_id,
                pending_media_pic_url=pending_media_pic_url,
                pending_direct_reply=bool(reply_kind),
            )

    def recover_pending_inbound_work(self) -> tuple[int, list[sqlite3.Row]]:
        """Requeue unfinished downloads and return unstarted direct replies."""
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO pending_inbound_work(event_seq, reply_kind, attachment_id)
                    SELECT event.seq, '', media.attachment_id
                    FROM media_attachments AS media
                    JOIN inbound_events AS event ON event.seq = media.event_seq
                    WHERE media.direction = 'inbound' AND media.fetch_status = 'pending'
                    """
                )
            return self.pending_inbound_replies()

    def pending_inbound_replies(self, event_seq: int | None = None) -> tuple[int, list[sqlite3.Row]]:
        """Return direct replies that have not begun, together with their maintenance epoch."""
        event_filter = "" if event_seq is None else "AND work.event_seq = ?"
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT work.event_seq, work.reply_kind, work.reply_ref_id, event.account_id, event.reader_id
                FROM pending_inbound_work AS work
                JOIN inbound_events AS event ON event.seq = work.event_seq
                WHERE work.attachment_id IS NULL {event_filter}
                ORDER BY work.event_seq
                """,
                () if event_seq is None else (event_seq,),
            ).fetchall()
            return self._maintenance_epoch, rows

    def claim_pending_inbound_image(
        self, expected_epoch: int, *, event_seq: int | None = None,
    ) -> sqlite3.Row | None:
        """Take one eligible image just before downloading; its attachment stays pending until completion."""
        event_filter = "" if event_seq is None else "AND media.event_seq = ?"
        with self._lock, self._conn:
            if self._maintenance_epoch != expected_epoch:
                return None
            claimed = self._conn.execute(
                f"""
                DELETE FROM pending_inbound_work WHERE event_seq = (
                    SELECT media.event_seq
                    FROM media_attachments AS media
                    JOIN pending_inbound_work AS work
                      ON work.event_seq = media.event_seq AND work.attachment_id = media.attachment_id
                    WHERE media.direction = 'inbound' AND media.fetch_status = 'pending' {event_filter}
                    ORDER BY media.event_seq
                    LIMIT 1
                ) RETURNING attachment_id
                """,
                () if event_seq is None else (event_seq,),
            ).fetchone()
            if claimed is None:
                return None
            return self._conn.execute(
                "SELECT event_seq, attachment_id, wechat_media_id, source_url FROM media_attachments WHERE attachment_id = ?",
                (claimed["attachment_id"],),
            ).fetchone()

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

    def _record_feedback_locked(
        self,
        *,
        account_id: str,
        reader_id: str,
        seq: int,
        content: str,
        now_epoch: float,
        now_utc: str,
    ) -> int:
        fb_cursor = self._conn.execute(
            """
            INSERT INTO feedback_records(
                account_id, reader_id, event_seq, created_at_epoch, created_at_utc, content
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (account_id, reader_id, seq, now_epoch, now_utc, content),
        )
        feedback_id = int(fb_cursor.lastrowid)
        self._conn.execute(
            "UPDATE inbound_events SET feedback_id = ? WHERE seq = ?",
            (feedback_id, seq),
        )
        return feedback_id

    def _record_emergency_locked(
        self,
        *,
        account_id: str,
        reader_id: str,
        seq: int,
        content: str,
        now_epoch: float,
        now_utc: str,
    ) -> int:
        case_cursor = self._conn.execute(
            """
            INSERT INTO staff_cases(
                account_id, reader_id, source_event_seq, case_kind, status,
                summary, latest_message, created_at_epoch, created_at_utc,
                updated_at_epoch, updated_at_utc
            ) VALUES (?, ?, ?, 'emergency', 'open', ?, ?, ?, ?, ?, ?)
            """,
            (
                account_id,
                reader_id,
                seq,
                content[:120],
                content,
                now_epoch,
                now_utc,
                now_epoch,
                now_utc,
            ),
        )
        staff_case_id = int(case_cursor.lastrowid)
        self._conn.execute(
            """
            INSERT INTO staff_case_messages(
                case_id, event_seq, sender_role, content, created_at_epoch, created_at_utc
            ) VALUES (?, ?, 'reader', ?, ?, ?)
            """,
            (staff_case_id, seq, content, now_epoch, now_utc),
        )
        self._conn.execute(
            "UPDATE inbound_events SET staff_case_id = ? WHERE seq = ?",
            (staff_case_id, seq),
        )
        for ctx_row in self._list_pending_context_events_locked(
            account_id=account_id,
            reader_id=reader_id,
            before_seq=seq,
            now_epoch=now_epoch,
            allow_inflight_post_batch_images=True,
        ):
            ctx_seq = int(ctx_row["seq"])
            ctx_type = str(ctx_row["msg_type"] or "").strip().lower()
            ctx_reason = str(ctx_row["filter_reason"] or "").strip()
            if ctx_type == "image":
                ctx_received_epoch = (
                    float(ctx_row["received_at_epoch"])
                    if ctx_row["received_at_epoch"] is not None
                    else now_epoch
                )
                att_rows = self._conn.execute(
                    f"""
                    SELECT ma.attachment_id, ma.event_seq, ma.created_at_epoch, ma.created_at_utc
                    FROM media_attachments AS ma
                    WHERE ma.event_seq = ?
                      AND ma.direction = 'inbound'
                      AND ma.case_id IS NULL
                      AND (
                          ma.batch_id IS NULL
                          OR EXISTS (
                              SELECT 1 FROM merge_batches AS mb
                              WHERE mb.batch_id = ma.batch_id
                                AND mb.staff_case_id IS NULL
                                AND (
                                    (mb.status = 'flushed' AND {_BATCH_HAS_COMPLETION_RECORD_SQL})
                                    OR mb.last_received_at_epoch <= ?
                                )
                          )
                      )
                    ORDER BY ma.attachment_id ASC
                    """,
                    (ctx_seq, ctx_received_epoch),
                ).fetchall()
                for arow in att_rows:
                    self._attach_inbound_image_to_case_locked(
                        case_id=staff_case_id,
                        att_row=arow,
                        batch_id=None,
                        clear_media_batch_id=True,
                        now_epoch=now_epoch,
                        now_utc=now_utc,
                    )
            elif ctx_type == "link" or ctx_reason == "text_only_url":
                self._attach_inbound_link_to_case_locked(
                    case_id=staff_case_id,
                    event_seq=ctx_seq,
                    raw_link_json=str(ctx_row["link_meta_json"] or ""),
                    ev_epoch=ctx_row["received_at_epoch"],
                    ev_utc=str(ctx_row["received_at_utc"] or ""),
                    batch_id=None,
                    now_epoch=now_epoch,
                    now_utc=now_utc,
                )
        return staff_case_id

    def _enroll_allowlist_locked(
        self,
        *,
        account_id: str,
        reader_id: str,
        source: str,
        now_epoch: float,
        now_utc: str,
    ) -> bool:
        acct = account_id or "default"
        self._conn.execute(
            "DELETE FROM static_allowlist_opt_out WHERE account_id = ? AND reader_id = ?", (acct, reader_id)
        )
        existing = self._conn.execute(
            "SELECT 1 FROM auto_reply_allowlist WHERE account_id = ? AND reader_id = ?",
            (acct, reader_id),
        ).fetchone()
        if existing is None:
            self._conn.execute(
                """
                INSERT INTO auto_reply_allowlist(
                    account_id, reader_id, source,
                    created_at_epoch, created_at_utc, updated_at_epoch, updated_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (acct, reader_id, source, now_epoch, now_utc, now_epoch, now_utc),
            )
            return True
        self._conn.execute(
            """
            UPDATE auto_reply_allowlist
            SET source = ?, updated_at_epoch = ?, updated_at_utc = ?
            WHERE account_id = ? AND reader_id = ?
            """,
            (source, now_epoch, now_utc, acct, reader_id),
        )
        return False

    def enroll_allowlist(
        self,
        *,
        account_id: str,
        reader_id: str,
        source: str = "keyword",
        now_epoch: float | None = None,
    ) -> bool:
        """Persist a dynamic allowlist reader and return True iff newly added."""
        clean_reader = reader_id.strip()
        if not clean_reader:
            raise ValueError("reader_id must be non-empty")
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            now_utc = _utc_iso(now_val)
            with self._conn:
                return self._enroll_allowlist_locked(
                    account_id=account_id.strip() or "default",
                    reader_id=clean_reader,
                    source=source,
                    now_epoch=now_val,
                    now_utc=now_utc,
                )

    def is_allowlisted(self, account_id: str, reader_id: str, *, static_member: bool = False) -> bool:
        if not reader_id:
            return False
        with self._lock:
            key = (account_id or "default", reader_id)
            if static_member:
                return self._conn.execute(
                    "SELECT 1 FROM static_allowlist_opt_out WHERE account_id = ? AND reader_id = ?", key
                ).fetchone() is None
            return self._conn.execute(
                "SELECT 1 FROM auto_reply_allowlist WHERE account_id = ? AND reader_id = ?", key
            ).fetchone() is not None

    def active_static_readers(self, configured: frozenset[str]) -> frozenset[str]:
        if not configured:
            return configured
        with self._lock:
            rows = self._conn.execute("SELECT DISTINCT reader_id FROM static_allowlist_opt_out")
            return configured.difference(row[0] for row in rows)

    def allowlist_reader_ids(self) -> frozenset[str]:
        """Return distinct reader IDs enrolled in the dynamic allowlist."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT reader_id FROM auto_reply_allowlist"
            ).fetchall()
            return frozenset(str(row["reader_id"]) for row in rows)

    def list_allowlist(self, *, limit: int = 200) -> list[dict[str, Any]]:
        """List dynamic allowlist entries ordered by most recent enrollment/refresh."""
        bounded = max(1, min(limit, 200))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT account_id, reader_id, source, created_at_utc, updated_at_utc
                FROM auto_reply_allowlist
                ORDER BY updated_at_epoch DESC, reader_id ASC
                LIMIT ?
                """,
                (bounded,),
            ).fetchall()
            return [dict(row) for row in rows]

    def remove_allowlist(self, reader_id: str, *, account_id: str | None = None) -> int:
        """Remove a reader from the dynamic allowlist and return deleted row count."""
        clean_reader = reader_id.strip()
        if not clean_reader:
            return 0
        with self._lock:
            with self._conn:
                if account_id is not None and account_id.strip():
                    cursor = self._conn.execute(
                        "DELETE FROM auto_reply_allowlist WHERE account_id = ? AND reader_id = ?",
                        (account_id.strip(), clean_reader),
                    )
                else:
                    cursor = self._conn.execute(
                        "DELETE FROM auto_reply_allowlist WHERE reader_id = ?",
                        (clean_reader,),
                    )
                return int(cursor.rowcount)

    def clear_allowlist(self) -> int:
        """Remove all readers from the dynamic allowlist and return deleted row count."""
        with self._lock:
            with self._conn:
                cursor = self._conn.execute("DELETE FROM auto_reply_allowlist")
                return int(cursor.rowcount)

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

    def _case_messages_for_triage_locked(self, case_id: int, limit: int = 6) -> list[sqlite3.Row]:
        # Case-only staff entries can be private notes, even after reopening.
        return self._conn.execute(
            f"""
            SELECT m.sender_role, m.content, m.created_at_epoch, m.item_id
            FROM staff_case_messages m LEFT JOIN inbound_events ie ON ie.seq = m.event_seq
            WHERE m.case_id = ? AND m.sender_role = 'reader' AND ie.ignored_at_epoch IS NULL
            UNION ALL
            SELECT 'staff', content, created_at_epoch, reply_id
            FROM ({self._CONFIRMED_STAFF_REPLIES_SQL})
            WHERE case_id = ?
            ORDER BY created_at_epoch DESC, sender_role DESC, item_id DESC
            LIMIT ?
            """,
            (case_id, case_id, limit),
        ).fetchall()

    def _auto_close_replied_case_on_ack_locked(
        self,
        *,
        account_id: str,
        reader_id: str,
        ack_text: str,
        event_seq: int,
        now_epoch: float,
    ) -> int | None:
        """Close the current session's latest `replied` case on a reader acknowledgment."""
        row = self._session_human_case_locked(
            account_id, reader_id, event_seq, now_epoch=now_epoch, replied_only=True,
        )
        if row is None or (row["needs_campus"] and row["campus"] is None):
            return None
        case_id = int(row["case_id"])
        now_utc = _utc_iso(now_epoch)
        existing_note = str(row["resolution_note"] or "").strip()
        final_note = existing_note or "读者已确认收到回复，系统自动结案"
        cursor = self._conn.execute(
            """
            UPDATE staff_cases
            SET status = 'closed',
                closed_at_utc = ?,
                closed_by = 'auto:reader_ack',
                updated_at_epoch = ?,
                updated_at_utc = ?,
                resolution_note = ?
            WHERE case_id = ? AND case_kind <> 'emergency'
            """,
            (now_utc, now_epoch, now_utc, final_note, case_id),
        )
        if not cursor.rowcount:
            return None
        if ack_text.strip():
            self._conn.execute(
                """
                INSERT INTO staff_case_messages(
                    case_id, event_seq, sender_role, content, created_at_epoch, created_at_utc
                ) VALUES (?, ?, 'reader', ?, ?, ?)
                """,
                (case_id, event_seq, ack_text.strip(), now_epoch, now_utc),
            )
        return case_id

    def _compute_batch_route_locked(
        self,
        *,
        batch_id: int,
        account_id: str,
        reader_id: str,
        now_epoch: float,
    ) -> tuple[tuple[int, ...], str, str, int | None, str]:
        event_seqs, merged_text = self._ordered_batch_texts_locked(batch_id)
        if self.defer_case_routing_to_triage:
            return event_seqs, merged_text, "ready_for_triage", None, "deferred_to_triage"
        session_case = self._session_human_case_locked(
            account_id, reader_id, event_seqs[-1] if event_seqs else None, now_epoch=now_epoch,
        )
        session_case_id = session_case["case_id"] if session_case is not None else None
        case = self.get_latest_active_staff_case(
            account_id, reader_id, question=merged_text, session_case_id=session_case_id,
            closed_window_seconds=0, now_epoch=now_epoch,
        )
        if case is None:
            return event_seqs, merged_text, "ready_for_triage", None, "no_open_case"
        if self._same_case_matcher is _default_same_case_adapter:
            is_same, reason = default_same_case_matcher(
                merged_text, case, now_epoch=now_epoch, continuation_window_seconds=0,
                rule_catalog=self._get_filter_rule_catalog(),
            )
            is_same = is_same and (case["case_id"] == session_case_id or case.get("matched_topic") or reason == "topic_overlap")
        else:
            is_same, reason = self._same_case_matcher(merged_text, case, now_epoch)
        if is_same:
            return event_seqs, merged_text, "staff_case_appended", int(case["case_id"]), reason
        return event_seqs, merged_text, "ready_for_triage", None, reason

    def _apply_flush_commit_locked(
        self,
        *,
        batch_id: int,
        event_seqs: tuple[int, ...],
        merged_text: str,
        route_stage: str,
        matched_case_id: int | None,
        now_epoch: float,
        expected_status: str,
        expected_generation: int | None = None,
    ) -> bool:
        now_utc = _utc_iso(now_epoch)
        where_clause = "WHERE batch_id = ? AND status = ?"
        params: list[Any] = [merged_text, now_epoch, route_stage, matched_case_id, batch_id, expected_status]
        if expected_generation is not None:
            where_clause += " AND generation = ?"
            params.append(expected_generation)

        cursor = self._conn.execute(
            f"""
            UPDATE merge_batches
            SET status = 'flushed',
                merged_text = ?,
                flushed_at_epoch = ?,
                route_stage = ?,
                staff_case_id = ?
            {where_clause}
            """,
            params,
        )
        if cursor.rowcount == 0:
            return False

        if matched_case_id is not None:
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
                (merged_text, now_epoch, now_utc, matched_case_id),
            )
            self._conn.execute(
                """
                INSERT INTO staff_case_messages(
                    case_id, batch_id, event_seq, sender_role, content, created_at_epoch, created_at_utc
                ) VALUES (?, ?, ?, 'reader', ?, ?, ?)
                """,
                (
                    matched_case_id,
                    batch_id,
                    event_seqs[-1] if event_seqs else None,
                    merged_text,
                    now_epoch,
                    now_utc,
                ),
            )
            self._conn.execute(
                "UPDATE inbound_events SET staff_case_id = ? WHERE batch_id = ?",
                (matched_case_id, batch_id),
            )
            self._attach_batch_context_to_case_locked(
                matched_case_id, batch_id, now_epoch, now_utc
            )
        return True

    def _flush_batch_locked(self, batch_id: int, *, now_epoch: float) -> FlushOutcome | None:
        batch_row = self._conn.execute(
            "SELECT * FROM merge_batches WHERE batch_id = ?", (batch_id,)
        ).fetchone()
        if batch_row is None or batch_row["status"] != "open":
            return None

        event_seqs, merged_text, route_stage, matched_case_id, same_case_reason = (
            self._compute_batch_route_locked(
                batch_id=batch_id,
                account_id=str(batch_row["account_id"]),
                reader_id=str(batch_row["reader_id"]),
                now_epoch=now_epoch,
            )
        )
        with self._conn:
            committed = self._apply_flush_commit_locked(
                batch_id=batch_id,
                event_seqs=event_seqs,
                merged_text=merged_text,
                route_stage=route_stage,
                matched_case_id=matched_case_id,
                now_epoch=now_epoch,
                expected_status="open",
            )
        if not committed:
            return None
        updated_batch = self.get_batch(batch_id)
        assert updated_batch is not None
        return FlushOutcome(
            batch=updated_batch,
            event_seqs=event_seqs,
            route_stage=route_stage,
            staff_case_id=matched_case_id,
            same_case_reason=same_case_reason,
        )

    def wait_for_supplement(self, batch: BatchSnapshot) -> None:
        """Park this generation without holding a worker or losing its deadline on restart."""
        with self._lock, self._conn:
            if batch.maintenance_epoch != self._maintenance_epoch:
                return
            self._conn.execute(
                """UPDATE merge_batches SET route_stage = 'waiting_supplement', flush_at_epoch = ?
                   WHERE batch_id = ? AND status = 'processing' AND generation = ?""",
                (self.now() + 30, batch.batch_id, batch.generation),
            )

    def resume_due_supplements(
        self, limit: int, *, excluded: tuple[int, ...], blocked_readers: tuple[tuple[str, str], ...],
    ) -> tuple[list[BatchSnapshot], float | None]:
        """Claim up to limit eligible timeouts and return the next eligible wait deadline."""
        placeholders = ", ".join("?" for _ in excluded)
        reader_filter = """
            AND (account_id, reader_id) NOT IN (
                SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]') FROM json_each(?)
            )
        """ if blocked_readers else ""
        reader_params = (json.dumps(blocked_readers),) if blocked_readers else ()
        with self._lock, self._conn:
            rows = self._conn.execute(
                f"""SELECT * FROM merge_batches WHERE status = 'processing'
                       AND route_stage IN ('waiting_supplement', 'supplement_timeout')
                       AND batch_id NOT IN ({placeholders}) {reader_filter}
                    ORDER BY route_stage = 'waiting_supplement', flush_at_epoch, batch_id LIMIT ?""",
                (*excluded, *reader_params, limit),
            ).fetchall()
            now = self.now()
            due = []
            for row in rows:
                if row["route_stage"] == "waiting_supplement":
                    if row["flush_at_epoch"] > now:
                        return due, row["flush_at_epoch"]
                    row = self._conn.execute(
                        """UPDATE merge_batches SET route_stage = 'supplement_timeout'
                           WHERE batch_id = ? AND status = 'processing' AND route_stage = 'waiting_supplement'
                             AND flush_at_epoch <= ? RETURNING *""",
                        (row["batch_id"], now),
                    ).fetchone()
                    if row is None:
                        continue
                due.append(self._row_to_batch(row))
            return due, None

    def prepare_immediate_generation(
        self, batch_id: int, expected_generation: int, *, now_epoch: float | None = None
    ) -> FlushOutcome | None:
        """Compute current merged text and staff-case route without closing the processing batch."""
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            batch_row = self._conn.execute(
                "SELECT * FROM merge_batches WHERE batch_id = ?", (batch_id,)
            ).fetchone()
            if (
                batch_row is None
                or batch_row["status"] != "processing"
                or int(batch_row["generation"]) != expected_generation
            ):
                return None
            event_seqs, merged_text, route_stage, matched_case_id, same_case_reason = (
                self._compute_batch_route_locked(
                    batch_id=batch_id,
                    account_id=str(batch_row["account_id"]),
                    reader_id=str(batch_row["reader_id"]),
                    now_epoch=now_val,
                )
            )
            snapshot = self._row_to_batch(batch_row)
            return FlushOutcome(
                batch=snapshot,
                event_seqs=event_seqs,
                route_stage=route_stage,
                staff_case_id=matched_case_id,
                same_case_reason=same_case_reason,
            )

    def commit_batch_generation(
        self,
        batch_id: int,
        expected_generation: int,
        *,
        route_stage: str,
        staff_case_id: int | None = None,
        same_case_reason: str = "",
        now_epoch: float | None = None,
    ) -> tuple[FlushOutcome | None, BatchSnapshot | None]:
        """Atomically commit a processing batch iff its generation was not preempted."""
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            batch_row = self._conn.execute(
                "SELECT * FROM merge_batches WHERE batch_id = ?", (batch_id,)
            ).fetchone()
            if (
                batch_row is None
                or batch_row["status"] != "processing"
                or int(batch_row["generation"]) != expected_generation
            ):
                return None, None

            event_seqs, merged_text = self._ordered_batch_texts_locked(batch_id)
            account_id = str(batch_row["account_id"])
            reader_id = str(batch_row["reader_id"])
            promoted_snapshot: BatchSnapshot | None = None

            with self._conn:
                committed = self._apply_flush_commit_locked(
                    batch_id=batch_id,
                    event_seqs=event_seqs,
                    merged_text=merged_text,
                    route_stage=route_stage,
                    matched_case_id=staff_case_id,
                    now_epoch=now_val,
                    expected_status="processing",
                    expected_generation=expected_generation,
                )
                if not committed:
                    return None, None

                queued_row = self._conn.execute(
                    """
                    SELECT batch_id FROM merge_batches
                    WHERE account_id = ? AND reader_id = ? AND status = 'queued'
                      AND NOT EXISTS (
                          SELECT 1 FROM merge_batches AS active
                          WHERE active.account_id = ? AND active.reader_id = ?
                            AND active.status IN ('open', 'processing')
                      )
                    ORDER BY batch_id ASC
                    LIMIT 1
                    """,
                    (account_id, reader_id, account_id, reader_id),
                ).fetchone()
                if queued_row is not None:
                    queued_id = int(queued_row["batch_id"])
                    self._conn.execute(
                        """
                        UPDATE merge_batches
                        SET status = 'processing',
                            generation = 1,
                            preempt_count = 0,
                            preempt_locked = 0,
                            max_deadline_epoch = ?,
                            flush_at_epoch = ?
                        WHERE batch_id = ? AND status = 'queued'
                        """,
                        (now_val + self.max_wait_seconds, now_val, queued_id),
                    )
                    promoted_snapshot = self.get_batch(queued_id)

            updated_batch = self.get_batch(batch_id)
            assert updated_batch is not None
            return (
                FlushOutcome(
                    batch=updated_batch,
                    event_seqs=event_seqs,
                    route_stage=route_stage,
                    staff_case_id=staff_case_id,
                    same_case_reason=same_case_reason,
                ),
                promoted_snapshot,
            )

    def _flush_recovery_cutoff(self, now_epoch: float, max_age_seconds: float) -> float:
        window = max(0.0, float(max_age_seconds))
        return now_epoch - (min(window, self.retention_seconds) if self.retention_seconds > 0 else window)

    def recover_uncommitted_flushed_batches(
        self,
        *,
        max_age_seconds: float | None = WECHAT_INTERACTION_WINDOW_SECONDS,
        now_epoch: float | None = None,
        through: BatchSnapshot | None = None,
        limit: int = -1,
    ) -> list[FlushOutcome]:
        """Return recent flushed batches awaiting triage, optionally through a reader's given batch."""
        with self._lock:
            sql = f"SELECT mb.* FROM merge_batches AS mb WHERE {_UNCOMMITTED_FLUSH_SQL}"
            params: list[Any] = []
            if through is not None:
                sql += " AND mb.account_id = ? AND mb.reader_id = ? AND mb.batch_id <= ?"
                params.extend((through.account_id, through.reader_id, through.batch_id))
            if max_age_seconds is not None:
                now_val = float(self._clock() if now_epoch is None else now_epoch)
                sql += " AND COALESCE(mb.flushed_at_epoch, mb.last_received_at_epoch) >= ?"
                params.append(self._flush_recovery_cutoff(now_val, max_age_seconds))
            sql += " ORDER BY mb.batch_id ASC LIMIT ?"
            params.append(limit)
            rows = self._conn.execute(sql, params).fetchall()
            outcomes: list[FlushOutcome] = []
            for row in rows:
                batch = self._row_to_batch(row)
                event_seqs, _ = self._ordered_batch_texts_locked(batch.batch_id)
                outcomes.append(
                    FlushOutcome(
                        batch=batch,
                        event_seqs=event_seqs,
                        route_stage=batch.route_stage,
                        staff_case_id=batch.staff_case_id,
                        same_case_reason="recovered_uncommitted_flush",
                    )
                )
            return outcomes

    def finish_debounce_dispatch(self, batch: BatchSnapshot, expected_epoch: int) -> None:
        """Settle a completed dispatch whose hook did not write a case or triage audit."""
        with self._lock, self._conn:
            if self._maintenance_epoch == expected_epoch:
                self._conn.execute(
                    f"""UPDATE merge_batches AS mb SET route_stage = 'triage_dispatched'
                        WHERE batch_id = ? AND generation = ? AND {_UNCOMMITTED_FLUSH_SQL}""",
                    (batch.batch_id, batch.generation),
                )

    def flush_batch(self, batch_id: int, *, now_epoch: float | None = None) -> FlushOutcome | None:
        """Flush a single open batch immediately regardless of deadline."""
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            return self._flush_batch_locked(batch_id, now_epoch=now_val)

    def _open_dispatch_filter(self, blocked_readers: tuple[tuple[str, str], ...]) -> tuple[str, list[Any]]:
        sql = f"""
            AND NOT EXISTS (
                SELECT 1 FROM merge_batches AS mb
                WHERE mb.account_id = candidate.account_id AND mb.reader_id = candidate.reader_id
                  AND mb.batch_id < candidate.batch_id AND {_UNCOMMITTED_FLUSH_SQL}
                  AND COALESCE(mb.flushed_at_epoch, mb.last_received_at_epoch) >= ?
            )
        """
        params: list[Any] = [self._flush_recovery_cutoff(self.now(), WECHAT_INTERACTION_WINDOW_SECONDS)]
        if blocked_readers:
            sql += " AND (account_id, reader_id) NOT IN (VALUES " + ", ".join(["(?, ?)"] * len(blocked_readers)) + ")"
            params.extend(value for reader in blocked_readers for value in reader)
        return sql, params

    def flush_due_batches(
        self, *, now_epoch: float | None = None, limit: int | None = None,
        blocked_readers: tuple[tuple[str, str], ...] | None = None,
    ) -> list[FlushOutcome]:
        """Flush due batches. A dispatch caller also excludes readers with earlier unfinished work."""
        with self._lock:
            if limit is not None and int(limit) <= 0:
                return []
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            sql = "SELECT batch_id FROM merge_batches AS candidate WHERE status = 'open' AND flush_at_epoch <= ?"
            params: list[Any] = [now_val]
            if blocked_readers is not None:
                condition, blocked_params = self._open_dispatch_filter(blocked_readers)
                sql += condition
                params.extend(blocked_params)
            sql += " ORDER BY flush_at_epoch ASC, batch_id ASC"
            if limit is not None:
                sql += " LIMIT ?"
                params.append(int(limit))
            due_rows = self._conn.execute(sql, params).fetchall()
            outcomes: list[FlushOutcome] = []
            for row in due_rows:
                outcome = self._flush_batch_locked(int(row["batch_id"]), now_epoch=now_val)
                if outcome is not None:
                    outcomes.append(outcome)
            return outcomes

    def due_open_readers(self, cutoff: float, readers: tuple[tuple[str, str], ...]) -> set[tuple[str, str]]:
        with self._lock:
            placeholders = ", ".join("(?, ?)" for _ in readers)
            rows = self._conn.execute(
                "SELECT account_id, reader_id FROM merge_batches WHERE status = 'open' AND flush_at_epoch <= ? "
                f"AND (account_id, reader_id) IN (VALUES {placeholders})",
                (cutoff, *(value for reader in readers for value in reader)),
            )
            return {(row["account_id"], row["reader_id"]) for row in rows}

    def next_open_deadline(self) -> float | None:
        """Return the earliest eligible open batch deadline, or None."""
        return self._next_eligible_open_deadline(())

    def _next_eligible_open_deadline(self, blocked_readers: tuple[tuple[str, str], ...]) -> float | None:
        with self._lock:
            condition, params = self._open_dispatch_filter(blocked_readers)
            row = self._conn.execute(
                "SELECT MIN(flush_at_epoch) FROM merge_batches AS candidate WHERE status = 'open'" + condition,
                params,
            ).fetchone()
            return row[0]

    def _case_session_ctes(
        self, account_id: str, reader_id: str, event_seq: int, now_epoch: float,
    ) -> tuple[str, list[Any]]:
        clauses, params = self._retained_inbox_clauses(now_epoch)
        # Build the same timeline as the inbox before excluding ignored work.
        clauses.append("ie.account_id = ? AND ie.reader_id = ?")
        params.extend((account_id or "default", reader_id, event_seq))
        return f"""{_inbox_session_ctes(clauses, INBOX_FILTER_ALL)}, case_session_events AS MATERIALIZED (
            SELECT ie.seq, ie.batch_id, ie.staff_case_id, ie.received_at_epoch
            FROM session_members member JOIN inbound_events ie USING(seq)
            WHERE member.session_seq = (SELECT session_seq FROM session_members WHERE seq = ?)
              AND ie.ignored_at_epoch IS NULL
        )""", params

    def _session_human_case_locked(
        self, account_id: str, reader_id: str, event_seq: int | None, *, now_epoch: float,
        explicit_only: bool = False, replied_only: bool = False, exclude_case_id: int | None = None,
    ) -> sqlite3.Row | None:
        if not reader_id or event_seq is None:
            return None
        ctes, params = self._case_session_ctes(account_id, reader_id, event_seq, now_epoch)
        return self._conn.execute(
            f"""{ctes}
            SELECT sc.case_id, sc.updated_at_epoch, sc.resolution_note, sc.needs_campus, sc.campus
            FROM staff_cases sc
            WHERE sc.account_id = ? AND sc.reader_id = ? AND sc.status IN ('open', 'replied')
              AND sc.case_id IS NOT ? AND (NOT ? OR sc.status = 'replied')
              AND (NOT ? OR EXISTS (
                  SELECT 1 FROM inbound_events request
                  WHERE request.staff_case_id = sc.case_id AND request.filter_category = 'human_request'
                    AND request.filter_reason = 'explicit_human_request'
              ))
              AND (EXISTS (SELECT 1 FROM case_session_events ie WHERE sc.case_id IN ({_EVENT_CASE_LINKS_SQL}))
                  OR (sc.source_event_seq IS NULL AND sc.source_batch_id IS NULL AND NOT EXISTS (
                      SELECT 1 FROM staff_case_messages cm WHERE cm.case_id = sc.case_id
                        AND cm.event_seq IS NOT NULL AND cm.sender_role = 'reader'
                  ) AND sc.created_at_epoch BETWEEN
                      (SELECT MIN(received_at_epoch) - {_INBOX_SESSION_SECONDS} FROM case_session_events)
                      AND (SELECT MAX(received_at_epoch) + {_INBOX_SESSION_SECONDS} FROM case_session_events)))
            ORDER BY sc.updated_at_epoch DESC, sc.case_id DESC LIMIT 1""",
            (*params, account_id or "default", reader_id, exclude_case_id, replied_only, explicit_only),
        ).fetchone()

    def get_session_human_case_id(
        self, account_id: str, reader_id: str, event_seq: int, *, exclude_case_id: int | None = None,
    ) -> int | None:
        """Return the latest unresolved human case in the event's rolling session."""
        with self._lock:
            row = self._session_human_case_locked(
                account_id, reader_id, event_seq, now_epoch=self.now(), exclude_case_id=exclude_case_id,
            )
            return int(row["case_id"]) if row is not None else None

    def session_has_human_case(
        self, account_id: str, reader_id: str, event_seq: int, *, exclude_case_id: int | None = None,
    ) -> bool:
        """Whether a human case is still open or replied for this event's rolling session."""
        return self.get_session_human_case_id(account_id, reader_id, event_seq, exclude_case_id=exclude_case_id) is not None

    def _route_explicit_handoff_locked(
        self,
        *,
        account_id: str,
        reader_id: str,
        seq: int,
        text: str,
        now_epoch: float,
        now_utc: str,
    ) -> tuple[int, int | None, str]:
        active_case = self._session_human_case_locked(account_id, reader_id, seq, now_epoch=now_epoch, explicit_only=True)
        active_case_id = int(active_case["case_id"]) if active_case is not None else None
        ctes, params = self._case_session_ctes(account_id, reader_id, seq, now_epoch)
        pending_rows = self._conn.execute(
            f"""{ctes}
            SELECT batch_id, status, generation
            FROM merge_batches
            WHERE account_id = ? AND reader_id = ? AND staff_case_id IS NULL
              AND batch_id IN (SELECT batch_id FROM case_session_events)
              AND (
                  status IN ('open', 'processing', 'queued')
                  OR (
                      status = 'flushed' AND route_stage = 'ready_for_triage'
                      AND (
                          NOT EXISTS (
                              SELECT 1 FROM triage_runs tr WHERE tr.batch_id = merge_batches.batch_id
                                AND tr.generation = merge_batches.generation
                          ) OR EXISTS (
                              SELECT 1 FROM triage_runs tr JOIN outbound_replies o ON o.outbox_run_id = tr.run_id
                              WHERE tr.batch_id = merge_batches.batch_id AND tr.generation = merge_batches.generation
                                AND o.status = 'pending' AND o.trigger_kind NOT IN ('emergency', 'feedback')
                          )
                      )
                  )
              )
            ORDER BY first_received_at_epoch, batch_id
            """,
            (*params, account_id or "default", reader_id),
        ).fetchall()
        case_id = active_case_id
        pending_start = 0
        preempted_batch_id: int | None = None

        if case_id is None and pending_rows:
            first = pending_rows[0]
            first_batch_id = int(first["batch_id"])
            _, first_text = self._ordered_batch_texts_locked(first_batch_id)
            first_text = first_text or "读者请求人工服务"
            case_id = self._create_staff_case_locked(
                account_id=account_id,
                reader_id=reader_id,
                summary=first_text[:120],
                latest_message=first_text,
                source_batch_id=first_batch_id,
                now_val=now_epoch,
                now_utc=now_utc,
            )
            cursor = self._conn.execute(
                """
                UPDATE merge_batches
                SET status = 'flushed', merged_text = ?, flushed_at_epoch = ?,
                    route_stage = 'staff_case_appended', staff_case_id = ?
                WHERE batch_id = ? AND status = ? AND generation = ?
                """,
                (
                    first_text if first_text != "读者请求人工服务" else "",
                    now_epoch,
                    case_id,
                    first_batch_id,
                    str(first["status"]),
                    int(first["generation"]),
                ),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Pending handoff batch changed during transaction")
            self._conn.execute(
                "UPDATE inbound_events SET staff_case_id = ? WHERE batch_id = ?",
                (case_id, first_batch_id),
            )
            if str(first["status"]) == "processing":
                preempted_batch_id = first_batch_id
            pending_start = 1
        elif case_id is None:
            case_id = self._create_staff_case_locked(
                account_id=account_id,
                reader_id=reader_id,
                summary="读者请求人工服务",
                latest_message=text,
                source_event_seq=seq,
                now_val=now_epoch,
                now_utc=now_utc,
            )

        for pending in pending_rows[pending_start:]:
            batch_id = int(pending["batch_id"])
            event_seqs, merged_text = self._ordered_batch_texts_locked(batch_id)
            committed = self._apply_flush_commit_locked(
                batch_id=batch_id,
                event_seqs=event_seqs,
                merged_text=merged_text,
                route_stage="staff_case_appended",
                matched_case_id=case_id,
                now_epoch=now_epoch,
                expected_status=str(pending["status"]),
                expected_generation=int(pending["generation"]),
            )
            if not committed:
                raise RuntimeError("Pending handoff batch changed during transaction")
            if str(pending["status"]) == "processing":
                preempted_batch_id = batch_id

        if active_case_id is not None or pending_rows:
            self._append_followup_to_staff_case_locked(
                case_id,
                merged_text=text,
                source_event_seq=seq,
                now_epoch=now_epoch,
                now_utc=now_utc,
            )
        return (
            case_id,
            preempted_batch_id,
            "explicit_human_followup" if active_case_id is not None else "explicit_human_request",
        )

    def _create_staff_case_locked(
        self,
        *,
        account_id: str,
        reader_id: str,
        summary: str,
        latest_message: str = "",
        source_batch_id: int | None = None,
        source_event_seq: int | None = None,
        case_kind: str = "staff_todo",
        now_val: float,
        now_utc: str,
    ) -> int:
        body = latest_message or summary
        cursor = self._conn.execute(
            """
            INSERT INTO staff_cases(
                account_id, reader_id, source_batch_id, source_event_seq,
                case_kind, status, summary, latest_message,
                created_at_epoch, created_at_utc, updated_at_epoch, updated_at_utc
            ) VALUES (?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, ?, ?)
            """,
            (
                account_id or "default",
                reader_id,
                source_batch_id,
                source_event_seq,
                _canonical_case_kind(case_kind),
                summary,
                body,
                now_val,
                now_utc,
                now_val,
                now_utc,
            ),
        )
        case_id = int(cursor.lastrowid)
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
        return case_id

    def create_staff_case(
        self,
        *,
        account_id: str,
        reader_id: str,
        summary: str,
        latest_message: str = "",
        source_batch_id: int | None = None,
        source_event_seq: int | None = None,
        case_kind: str = "staff_todo",
        now_epoch: float | None = None,
        expected_maintenance_epoch: int | None = None,
        expected_batch_generation: int | None = None,
    ) -> StaffCaseSnapshot | None:
        """Create an open staff case, optionally only for a batch still awaiting triage."""
        with self._lock:
            if expected_maintenance_epoch is not None and self._maintenance_epoch != expected_maintenance_epoch:
                return None
            with self._conn:
                if expected_batch_generation is not None:
                    self._conn.execute("BEGIN IMMEDIATE")
                now_val = float(self._clock() if now_epoch is None else now_epoch)
                if expected_batch_generation is not None:
                    batch = self._conn.execute(
                        f"""SELECT mb.batch_id, mb.account_id, mb.reader_id, mb.last_received_at_epoch
                            FROM merge_batches AS mb
                            WHERE mb.batch_id = ? AND mb.account_id = ? AND mb.reader_id = ? AND mb.generation = ?
                              AND mb.staff_case_id IS NULL
                              AND ((mb.status = 'flushed' AND mb.route_stage = 'ready_for_triage')
                                   OR (mb.status = 'processing' AND mb.route_stage IN ('pending', 'supplement_timeout')))
                              AND NOT {_BATCH_HAS_COMPLETION_RECORD_SQL}
                              AND EXISTS (SELECT 1 FROM inbound_events WHERE seq = ? AND batch_id = mb.batch_id)
                              AND NOT EXISTS (
                                  SELECT 1 FROM batch_messages AS bm JOIN inbound_events AS ie ON ie.seq = bm.event_seq
                                  WHERE bm.batch_id = mb.batch_id AND (
                                      ie.staff_case_id IS NOT NULL OR ie.feedback_id IS NOT NULL
                                      OR ie.ignored_at_epoch IS NOT NULL OR ie.expires_at_epoch <= ?
                                  )
                              )""",
                        (source_batch_id, account_id or "default", reader_id, expected_batch_generation,
                         source_event_seq, now_val),
                    ).fetchone()
                    if batch is None or self._active_batch_has_confirmed_reply_locked(batch):
                        return None
                case_id = self._create_staff_case_locked(
                    account_id=account_id,
                    reader_id=reader_id,
                    summary=summary,
                    latest_message=latest_message,
                    source_batch_id=source_batch_id,
                    source_event_seq=source_event_seq,
                    case_kind=case_kind,
                    now_val=now_val,
                    now_utc=_utc_iso(now_val),
                )
            row = self._conn.execute("SELECT * FROM staff_cases WHERE case_id = ?", (case_id,)).fetchone()
            assert row is not None
            return self._row_to_case(row)

    def create_campus_case(
        self, *, account_id: str, reader_id: str, summary: str,
        latest_message: str = "", source_batch_id: int | None = None,
        source_event_seq: int | None = None, campus: str | None = None,
        needs_campus: bool = True, expected_generation: int | None = None,
        now_epoch: float | None = None,
    ) -> StaffCaseSnapshot | None:
        """Create and link a campus case only while its source is still available."""
        if campus not in (None, "sangpushan", "east_coast") or not reader_id:
            raise ValueError("invalid campus case")
        account_id = account_id or "default"
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            if source_batch_id is not None:
                batch = self._conn.execute(
                    "SELECT * FROM merge_batches WHERE batch_id = ?", (source_batch_id,)
                ).fetchone()
                if (
                    batch is None or batch["account_id"] != account_id or batch["reader_id"] != reader_id
                    or batch["status"] != "flushed" or batch["route_stage"] != "ready_for_triage"
                    or batch["staff_case_id"] is not None
                    or (expected_generation is not None and batch["generation"] != expected_generation)
                ):
                    return None
            if source_event_seq is not None:
                event = self._conn.execute(
                    "SELECT account_id, reader_id, batch_id, staff_case_id FROM inbound_events WHERE seq = ?",
                    (source_event_seq,),
                ).fetchone()
                if (
                    event is None or event["account_id"] != account_id or event["reader_id"] != reader_id
                    or event["staff_case_id"] is not None
                    or (source_batch_id is not None and event["batch_id"] != source_batch_id)
                ):
                    return None
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            case_id = self._create_staff_case_locked(
                account_id=account_id, reader_id=reader_id, summary=summary,
                latest_message=latest_message, source_batch_id=source_batch_id,
                source_event_seq=source_event_seq, now_val=now_val, now_utc=_utc_iso(now_val),
            )
            self._conn.execute(
                "UPDATE staff_cases SET campus = ?, needs_campus = ? WHERE case_id = ?",
                (campus, int(needs_campus), case_id),
            )
            row = self._conn.execute("SELECT * FROM staff_cases WHERE case_id = ?", (case_id,)).fetchone()
            return self._row_to_case(row)

    def _recent_campus_case_locked(
        self, account_id: str, reader_id: str, now_epoch: float, window_seconds: float,
        *, before_seq: int | None = None,
    ) -> sqlite3.Row | None:
        row = self._conn.execute(
            """SELECT * FROM staff_cases
               WHERE account_id = ? AND reader_id = ? AND status IN ('open', 'replied')
                 AND updated_at_epoch >= ? AND updated_at_epoch <= ?
               ORDER BY updated_at_epoch DESC, case_id DESC LIMIT 1""",
            (account_id or "default", reader_id, now_epoch - window_seconds, now_epoch),
        ).fetchone()
        if row is None or not row["needs_campus"]:
            return None
        if before_seq is not None:
            previous = self._conn.execute(
                """SELECT staff_case_id FROM inbound_events
                   WHERE account_id = ? AND reader_id = ? AND seq < ? AND event = ''
                     AND received_at_epoch >= ?
                   ORDER BY seq DESC LIMIT 1""",
                (account_id or "default", reader_id, before_seq, row["created_at_epoch"]),
            ).fetchone()
            if previous is not None and previous["staff_case_id"] != row["case_id"]:
                return None
        return row

    def get_recent_campus_case(
        self, account_id: str, reader_id: str, *, now_epoch: float | None = None,
        window_seconds: float = 1800,
    ) -> dict[str, Any] | None:
        """Return the latest relevant case, including an already specified campus."""
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            row = self._recent_campus_case_locked(account_id, reader_id, now_val, window_seconds)
            return self._row_to_case(row).to_dict() if row is not None else None

    def _pending_campus_case_locked(
        self, account_id: str, reader_id: str, now_epoch: float, first_seq: int,
    ) -> sqlite3.Row | None:
        row = self._recent_campus_case_locked(account_id, reader_id, now_epoch, 1800)
        if row is None or row["campus"] is not None:
            return None
        previous = self._conn.execute(
            """SELECT staff_case_id, ignored_at_epoch FROM inbound_events
               WHERE account_id = ? AND reader_id = ? AND seq < ? AND event = ''
               ORDER BY seq DESC LIMIT 1""",
            (account_id, reader_id, first_seq),
        ).fetchone()
        if previous is None or previous["staff_case_id"] != row["case_id"] or previous["ignored_at_epoch"] is not None:
            return None
        return row

    def get_pending_campus_case(self, account_id: str, reader_id: str, *, batch_id: int) -> dict[str, Any] | None:
        """Return the pending campus case immediately preceding the reader's batch."""
        account_id = account_id or "default"
        with self._lock:
            first_seq = self._conn.execute(
                """SELECT MIN(ie.seq) FROM merge_batches AS b
                   JOIN inbound_events AS ie ON ie.batch_id = b.batch_id
                   WHERE b.batch_id = ? AND b.account_id = ? AND b.reader_id = ?
                     AND ie.account_id = b.account_id AND ie.reader_id = b.reader_id""",
                (batch_id, account_id, reader_id),
            ).fetchone()[0]
            if first_seq is None:
                return None
            row = self._pending_campus_case_locked(account_id, reader_id, self._clock(), first_seq)
            return self._row_to_case(row).to_dict() if row is not None else None

    def _committed_campus_followup_locked(
        self, case_id: int, *, account_id: str, reader_id: str, batch_id: int,
        source_event_seq: int | None, expected_generation: int, now_epoch: float,
    ) -> tuple[sqlite3.Row | None, bool]:
        batch = self._conn.execute(
            """SELECT account_id, reader_id, status, generation, route_stage, staff_case_id, message_count
               FROM merge_batches WHERE batch_id = ?""",
            (batch_id,),
        ).fetchone()
        if (
            batch is None or batch["account_id"] != account_id or batch["reader_id"] != reader_id
            or batch["status"] != "flushed" or batch["generation"] != expected_generation
        ):
            return None, False
        already_appended = batch["route_stage"] == "staff_case_appended" and batch["staff_case_id"] == case_id
        if not already_appended and (batch["route_stage"] != "ready_for_triage" or batch["staff_case_id"] is not None):
            return None, False
        events = self._conn.execute(
            """SELECT ie.seq, ie.account_id, ie.reader_id, ie.staff_case_id, ie.ignored_at_epoch,
                      ie.feedback_id, ie.expires_at_epoch, ie.filter_reason, bm.batch_id AS message_batch_id
               FROM inbound_events AS ie
               LEFT JOIN batch_messages AS bm ON bm.event_seq = ie.seq
               WHERE ie.batch_id = ? ORDER BY ie.seq""",
            (batch_id,),
        ).fetchall()
        if (
            not events or len(events) != batch["message_count"]
            or (source_event_seq is not None and not any(event["seq"] == source_event_seq for event in events))
        ):
            return None, False
        expected_case = case_id if already_appended else None
        for event in events:
            if (
                event["account_id"] != account_id or event["reader_id"] != reader_id
                or event["message_batch_id"] != batch_id or event["staff_case_id"] != expected_case
                or event["ignored_at_epoch"] is not None or event["feedback_id"] is not None
                or (event["expires_at_epoch"] is not None and event["expires_at_epoch"] <= now_epoch)
                or (already_appended and event["filter_reason"] != "campus_followup")
            ):
                return None, False
        if already_appended:
            return self._recent_campus_case_locked(account_id, reader_id, now_epoch, 1800), True
        return self._pending_campus_case_locked(account_id, reader_id, now_epoch, events[0]["seq"]), False

    def mark_campus_question_sent(self, case_id: int, *, now_epoch: float | None = None) -> bool:
        """Record a campus question only after the caller confirms live delivery."""
        with self._lock, self._conn:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            cursor = self._conn.execute(
                """UPDATE staff_cases SET campus_asked_at_epoch = ?
                   WHERE case_id = ? AND needs_campus = 1 AND campus IS NULL
                     AND campus_asked_at_epoch IS NULL AND status IN ('open', 'replied')""",
                (now_val, case_id),
            )
            return cursor.rowcount == 1

    def append_campus_followup(
        self, case_id: int, *, account_id: str, reader_id: str, merged_text: str,
        campus: str | None, source_batch_id: int | None = None, source_event_seq: int | None = None,
        expected_generation: int | None = None, now_epoch: float | None = None,
    ) -> StaffCaseSnapshot | None:
        """Attach a reader's campus followup to its original case atomically."""
        if campus not in (None, "sangpushan", "east_coast") or not merged_text.strip():
            return None
        if (expected_generation is None and campus is None) or (expected_generation is not None and source_batch_id is None):
            return None
        account_id = account_id or "default"
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            already_appended = False
            if expected_generation is not None and source_batch_id is not None:
                row, already_appended = self._committed_campus_followup_locked(
                    case_id, account_id=account_id, reader_id=reader_id, batch_id=source_batch_id,
                    source_event_seq=source_event_seq, expected_generation=expected_generation, now_epoch=now_val,
                )
            else:
                row = self._recent_campus_case_locked(account_id, reader_id, now_val, 1800)
            if row is None or row["case_id"] != case_id:
                return None
            if already_appended:
                return self._row_to_case(row)
            if expected_generation is None and source_batch_id is not None:
                batch = self._conn.execute(
                    "SELECT account_id, reader_id, staff_case_id FROM merge_batches WHERE batch_id = ?",
                    (source_batch_id,),
                ).fetchone()
                if (batch is None or batch["account_id"] != account_id or batch["reader_id"] != reader_id
                    or batch["staff_case_id"] not in (None, case_id)):
                    return None
            if expected_generation is None and source_event_seq is not None:
                event = self._conn.execute(
                    "SELECT account_id, reader_id, batch_id, staff_case_id FROM inbound_events WHERE seq = ?",
                    (source_event_seq,),
                ).fetchone()
                if (event is None or event["account_id"] != account_id or event["reader_id"] != reader_id
                    or event["staff_case_id"] not in (None, case_id)
                    or (source_batch_id is not None and event["batch_id"] != source_batch_id)):
                    return None
                if event["staff_case_id"] == case_id:
                    return self._row_to_case(row)
            self._append_followup_to_staff_case_locked(
                case_id, merged_text=merged_text, source_batch_id=source_batch_id,
                source_event_seq=source_event_seq, now_epoch=now_val, now_utc=_utc_iso(now_val),
            )
            if expected_generation is not None:
                self._conn.execute(
                    "UPDATE inbound_events SET filter_reason = 'campus_followup' WHERE batch_id = ?",
                    (source_batch_id,),
                )
            if campus is not None:
                self._conn.execute("UPDATE staff_cases SET campus = ? WHERE case_id = ?", (campus, case_id))
            updated = self._conn.execute("SELECT * FROM staff_cases WHERE case_id = ?", (case_id,)).fetchone()
            return self._row_to_case(updated)

    _CONFIRMED_STAFF_REPLIES_SQL = f"""
        SELECT c.case_id, o.content, o.created_at_epoch, o.reply_id, o.msg_type
        FROM staff_cases AS c
        JOIN outbound_replies AS o ON o.account_id = c.account_id AND o.reader_id = c.reader_id
        WHERE {_STAFF_REPLY_CASE_SQL} = c.case_id AND o.status = 'sent'
    """
    _CONFIRMED_STAFF_TEXT_SQL = f"""
        SELECT * FROM ({_CONFIRMED_STAFF_REPLIES_SQL})
        WHERE msg_type = 'text' AND TRIM(content) <> ''
    """

    def get_latest_confirmed_staff_reply(self, case_id: int) -> str:
        """Return the case's latest confirmed text reply to the reader, if any."""
        with self._lock:
            row = self._conn.execute(
                f"""
                SELECT content FROM ({self._CONFIRMED_STAFF_TEXT_SQL}) WHERE case_id = ?
                ORDER BY created_at_epoch DESC, reply_id DESC LIMIT 1
                """,
                (case_id,),
            ).fetchone()
            return str(row["content"]).strip() if row is not None else ""

    def get_latest_active_staff_case(
        self,
        account_id: str,
        reader_id: str,
        *,
        replied_window_seconds: float = DEFAULT_AUTO_CLOSE_REPLIED_SECONDS,
        closed_window_seconds: float = DEFAULT_CLOSED_REOPEN_WINDOW_SECONDS,
        open_window_seconds: float | None = None,
        now_epoch: float | None = None,
        recent_messages_limit: int = 6,
        question: str = "",
        session_case_id: int | None = None,
    ) -> dict[str, Any] | None:
        """Return the active case, favoring clear topic overlap when routing a reader question."""
        if not reader_id:
            return None
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            acct = account_id or "default"
            status_clauses: list[str] = []
            params: list[Any] = [acct, reader_id, bool(question)]
            if open_window_seconds is not None and open_window_seconds > 0:
                status_clauses.append("(status = 'open' AND updated_at_epoch >= ?)")
                params.append(now_val - float(open_window_seconds))
            else:
                status_clauses.append("status = 'open'")
            if question:
                status_clauses.append("status = 'replied'")
            elif replied_window_seconds > 0:
                status_clauses.append("(status = 'replied' AND updated_at_epoch >= ?)")
                params.append(now_val - float(replied_window_seconds))
            if closed_window_seconds > 0:
                status_clauses.append("(status = 'closed' AND updated_at_epoch >= ?)")
                params.append(now_val - float(closed_window_seconds))
            params.append(session_case_id)
            rows = self._conn.execute(
                f"""
                SELECT * FROM staff_cases
                WHERE account_id = ? AND reader_id = ? AND (? OR case_kind = 'staff_todo')
                  AND ({' OR '.join(status_clauses)})
                ORDER BY CASE WHEN case_id = ? THEN -1 WHEN status = 'open' THEN 0
                              WHEN status = 'replied' THEN 1 ELSE 2 END,
                         updated_at_epoch DESC, case_id DESC
                {'' if question else 'LIMIT 1'}
                """,
                params,
            )
            row = rows.fetchone()
            if row is None:
                return None
            best_score = 1
            if question and (score := case_topic_scorer(question, rule_catalog=self._get_filter_rule_catalog())):
                candidate = row
                while candidate is not None:
                    overlap = score({"summary": candidate["summary"], "latest_message": candidate["latest_message"],
                                     "needs_campus": candidate["needs_campus"]})
                    if overlap > best_score:
                        row, best_score = candidate, overlap
                    candidate = rows.fetchone()
            case_id = int(row["case_id"])
            case_dict = self._row_to_case(row).to_dict()
            if question:
                case_dict["matched_topic"] = best_score >= 2
            msg_limit = max(0, min(int(recent_messages_limit), 50))
            msg_rows = self._case_messages_for_triage_locked(case_id, msg_limit) if msg_limit > 0 else []
            recent_messages = [
                {
                    "role": str(m["sender_role"] or "reader"),
                    "content": str(m["content"] or "").strip(),
                }
                for m in reversed(msg_rows)
                if str(m["content"] or "").strip()
            ]
            case_dict["recent_messages"] = recent_messages
            case_dict["recent_messages_text"] = " ".join(m["content"] for m in recent_messages)
            return case_dict

    def _append_followup_to_staff_case_locked(
        self,
        case_id: int,
        *,
        merged_text: str,
        source_batch_id: int | None = None,
        source_event_seq: int | None = None,
        now_epoch: float,
        now_utc: str,
    ) -> StaffCaseSnapshot | None:
        body = (merged_text or "").strip()
        if not body or self._conn.execute(
            "SELECT 1 FROM staff_cases WHERE case_id = ?", (case_id,)
        ).fetchone() is None:
            return None
        self._conn.execute(
            """
            UPDATE staff_cases
            SET status = 'open', closed_at_utc = NULL, closed_by = '', resolution_note = '',
                latest_message = ?, updated_at_epoch = ?, updated_at_utc = ?
            WHERE case_id = ?
            """,
            (body, now_epoch, now_utc, case_id),
        )
        self._conn.execute(
            """
            INSERT INTO staff_case_messages(
                case_id, batch_id, event_seq, sender_role, content, created_at_epoch, created_at_utc
            ) VALUES (?, ?, ?, 'reader', ?, ?, ?)
            """,
            (case_id, source_batch_id, source_event_seq, body, now_epoch, now_utc),
        )
        if source_batch_id is not None:
            self._conn.execute(
                "UPDATE merge_batches SET route_stage = 'staff_case_appended', staff_case_id = ? WHERE batch_id = ?",
                (case_id, source_batch_id),
            )
            self._conn.execute(
                "UPDATE inbound_events SET staff_case_id = ? WHERE batch_id = ?",
                (case_id, source_batch_id),
            )
            self._attach_batch_context_to_case_locked(case_id, source_batch_id, now_epoch, now_utc)
        elif source_event_seq is not None:
            self._conn.execute(
                "UPDATE inbound_events SET staff_case_id = ? WHERE seq = ?",
                (case_id, source_event_seq),
            )
        row = self._conn.execute("SELECT * FROM staff_cases WHERE case_id = ?", (case_id,)).fetchone()
        return self._row_to_case(row) if row is not None else None

    def append_followup_to_staff_case(
        self,
        case_id: int,
        *,
        merged_text: str,
        source_batch_id: int | None = None,
        source_event_seq: int | None = None,
        now_epoch: float | None = None,
    ) -> StaffCaseSnapshot | None:
        """Append a reader follow-up to an existing case and flip it back to `open`."""
        if not (merged_text or "").strip():
            return None
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            with self._conn:
                return self._append_followup_to_staff_case_locked(
                    case_id,
                    merged_text=merged_text,
                    source_batch_id=source_batch_id,
                    source_event_seq=source_event_seq,
                    now_epoch=now_val,
                    now_utc=_utc_iso(now_val),
                )


    def close_replied_staff_case_on_ack(
        self,
        case_id: int,
        *,
        ack_text: str,
        source_batch_id: int | None = None,
        source_event_seq: int | None = None,
        now_epoch: float | None = None,
    ) -> StaffCaseSnapshot | None:
        """Auto-close an active non-emergency case after decision-model confirms natural-language reader ack."""
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            now_utc = _utc_iso(now_val)
            row = self._conn.execute(
                """SELECT case_id, resolution_note FROM staff_cases WHERE case_id = ?
                   AND status IN ('open', 'replied') AND case_kind <> 'emergency'
                   AND NOT (needs_campus = 1 AND campus IS NULL)""",
                (case_id,),
            ).fetchone()
            if row is None:
                return None
            existing_note = str(row["resolution_note"] or "").strip()
            final_note = existing_note or "读者已确认问题解决，系统自动结案"
            body = (ack_text or "").strip()
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE staff_cases
                    SET status = 'closed',
                        closed_at_utc = ?,
                        closed_by = 'auto:reader_ack',
                        updated_at_epoch = ?,
                        updated_at_utc = ?,
                        resolution_note = ?
                    WHERE case_id = ? AND status IN ('open', 'replied')
                      AND case_kind <> 'emergency' AND NOT (needs_campus = 1 AND campus IS NULL)
                    """,
                    (now_utc, now_val, now_utc, final_note, case_id),
                )
                if body:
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
                if source_event_seq is not None:
                    self._conn.execute(
                        "UPDATE inbound_events SET staff_case_id = ? WHERE seq = ?",
                        (case_id, source_event_seq),
                    )
            updated = self._conn.execute("SELECT * FROM staff_cases WHERE case_id = ?", (case_id,)).fetchone()
            return self._row_to_case(updated) if updated is not None else None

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

    # ------------------------------------------------------------------
    # Media Attachments CRUD & Sanitized Projections
    # ------------------------------------------------------------------

    @staticmethod
    def _public_attachment_dict(row: sqlite3.Row | Mapping[str, Any] | None) -> dict[str, Any] | None:
        if row is None:
            return None
        aid = row["attachment_id"]
        if aid is None:
            return None
        aid_int = int(aid)
        mime_type = str(row["mime_type"] or "").strip()
        return {
            "attachment_id": aid_int,
            "url": f"/dashboard/media/{aid_int}",
            "mime_type": mime_type,
            "byte_size": int(row["byte_size"] or 0),
            "fetch_status": str(row["fetch_status"] or "pending"),
            "is_gif": mime_type == "image/gif",
        }

    def _load_public_attachments_by_ids_locked(
        self, attachment_ids: Iterable[int]
    ) -> dict[int, dict[str, Any]]:
        ids = sorted({int(aid) for aid in attachment_ids if aid is not None})
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        rows = self._conn.execute(
            f"""
            SELECT attachment_id, mime_type, byte_size, fetch_status
            FROM media_attachments
            WHERE attachment_id IN ({placeholders})
            """,
            ids,
        ).fetchall()
        out: dict[int, dict[str, Any]] = {}
        for r in rows:
            proj = self._public_attachment_dict(r)
            if proj is not None:
                out[int(r["attachment_id"])] = proj
        return out

    def _load_public_attachments_by_event_seqs_locked(
        self, event_seqs: Iterable[int]
    ) -> dict[int, dict[str, Any]]:
        seqs = sorted({int(s) for s in event_seqs if s is not None})
        if not seqs:
            return {}
        placeholders = ",".join("?" for _ in seqs)
        rows = self._conn.execute(
            f"""
            SELECT event_seq, attachment_id, mime_type, byte_size, fetch_status
            FROM media_attachments
            WHERE event_seq IN ({placeholders})
            ORDER BY attachment_id ASC
            """,
            seqs,
        ).fetchall()
        out: dict[int, dict[str, Any]] = {}
        for r in rows:
            ev_seq = r["event_seq"]
            proj = self._public_attachment_dict(r)
            if ev_seq is not None and proj is not None:
                out[int(ev_seq)] = proj
        return out

    def get_media_attachment(self, attachment_id: int) -> dict[str, Any] | None:
        """Fetch full internal metadata for one media attachment row (backend-only)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM media_attachments WHERE attachment_id = ?",
                (int(attachment_id),),
            ).fetchone()
            return dict(row) if row is not None else None

    def update_media_attachment_fetched(
        self,
        attachment_id: int,
        *,
        status: str,
        mime_type: str = "",
        byte_size: int = 0,
        storage_name: str = "",
        sha256: str = "",
        error: str = "",
        expected_maintenance_epoch: int | None = None,
        expected_event_seq: int | None = None,
        expected_wechat_media_id: str | None = None,
    ) -> bool:
        """Update fetch status and local file metadata for a pending inbound media attachment.

        Returns True iff the target row matched all identity/epoch guards and was updated.
        """
        with self._lock:
            if (
                expected_maintenance_epoch is not None
                and self._maintenance_epoch != int(expected_maintenance_epoch)
            ):
                return False
            clauses = [
                "attachment_id = ?",
                "direction = 'inbound'",
                "fetch_status = 'pending'",
            ]
            params: list[Any] = [
                str(status or "").strip() or "failed",
                str(mime_type or "").strip(),
                max(0, int(byte_size)),
                str(storage_name or "").strip(),
                str(sha256 or "").strip(),
                str(error or "").strip()[:500],
                int(attachment_id),
            ]
            if expected_event_seq is not None:
                clauses.append("event_seq IS ?")
                params.append(int(expected_event_seq))
            if expected_wechat_media_id is not None:
                clauses.append("wechat_media_id = ?")
                params.append(str(expected_wechat_media_id).strip()[:256])
            where_sql = " AND ".join(clauses)
            with self._conn:
                cursor = self._conn.execute(
                    f"""
                    UPDATE media_attachments
                    SET fetch_status = ?,
                        mime_type = ?,
                        byte_size = ?,
                        storage_name = ?,
                        sha256 = ?,
                        fetch_error = ?
                    WHERE {where_sql}
                    """,
                    params,
                )
                return cursor.rowcount > 0

    def create_outbound_image_attachment(
        self,
        *,
        account_id: str,
        reader_id: str,
        mime_type: str,
        byte_size: int,
        storage_name: str,
        sha256: str,
        wechat_media_id: str = "",
        case_id: int | None = None,
        reply_id: int | None = None,
        fetch_status: str = "ready",
        now_epoch: float | None = None,
    ) -> int:
        """Persist metadata for a locally stored outbound staff image reply."""
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            now_utc = _utc_iso(now_val)
            expires_at = now_val + self.retention_seconds if self.retention_seconds > 0 else None
            with self._conn:
                cursor = self._conn.execute(
                    """
                    INSERT INTO media_attachments(
                        direction, account_id, reader_id, case_id, reply_id,
                        wechat_media_id, mime_type, byte_size, storage_name, sha256,
                        fetch_status, created_at_epoch, created_at_utc, expires_at_epoch
                    ) VALUES ('outbound', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        (account_id or "default").strip() or "default",
                        reader_id.strip() if isinstance(reader_id, str) else "",
                        case_id,
                        reply_id,
                        str(wechat_media_id or "").strip()[:256],
                        str(mime_type or "").strip(),
                        max(0, int(byte_size)),
                        str(storage_name or "").strip(),
                        str(sha256 or "").strip(),
                        str(fetch_status or "ready").strip() or "ready",
                        now_val,
                        now_utc,
                        expires_at,
                    ),
                )
                return int(cursor.lastrowid)

    def list_retained_media_storage_names(self) -> list[str]:
        """Return sorted distinct non-empty storage names for ready media attachments."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT DISTINCT storage_name
                FROM media_attachments
                WHERE fetch_status = 'ready'
                  AND storage_name <> ''
                ORDER BY storage_name ASC
                """
            ).fetchall()
            return [str(r["storage_name"]) for r in rows]

    def _shared_feedback_media_names_locked(self) -> set[str]:
        """Return feedback attachments sharing the reader media directory."""
        if self.media_store is None or self.staff_feedback_media_store is None:
            return set()
        if os.path.realpath(self.media_store.root_dir) != os.path.realpath(
            self.staff_feedback_media_store.root_dir
        ):
            return set()
        return set(self.list_staff_feedback_media_storage_names())

    def _reconcile_media_attachments_with_files_locked(
        self,
        present_storage_names: Iterable[str],
        *,
        reason: str = "not_in_backup",
        restored_names: Mapping[str, str] | None = None,
    ) -> int:
        """Expire absent attachments and apply any restored filenames. Caller holds lock and transaction."""
        present = {
            str(name or "").strip()
            for name in present_storage_names
            if str(name or "").strip()
        }
        error_text = str(reason or "not_in_backup").strip()[:500] or "not_in_backup"
        rows = self._conn.execute(
            """
            SELECT attachment_id, storage_name
            FROM media_attachments
            WHERE fetch_status = 'ready'
            """
        ).fetchall()
        missing_ids: list[int] = []
        renamed: list[tuple[str, int]] = []
        for row in rows:
            name = str(row["storage_name"] or "").strip()
            attachment_id = int(row["attachment_id"])
            if name not in present:
                missing_ids.append(attachment_id)
            elif restored_names is not None and restored_names[name] != row["storage_name"]:
                renamed.append((restored_names[name], attachment_id))
        if renamed:
            self._conn.executemany(
                "UPDATE media_attachments SET storage_name = ? WHERE attachment_id = ?", renamed,
            )
        for offset in range(0, len(missing_ids), _PURGE_CHUNK_SIZE):
            chunk = missing_ids[offset : offset + _PURGE_CHUNK_SIZE]
            placeholders = ", ".join("?" for _ in chunk)
            self._conn.execute(
                f"""
                UPDATE media_attachments
                SET fetch_status = 'expired',
                    storage_name = '',
                    fetch_error = ?
                WHERE attachment_id IN ({placeholders})
                """,
                (error_text, *chunk),
            )
        return len(missing_ids)

    def reconcile_media_attachments_with_files(
        self,
        present_storage_names: Iterable[str],
        *,
        reason: str = "not_in_backup",
    ) -> int:
        """Mark 'ready' media_attachments whose backing file is absent as expired."""
        with self._lock:
            with self._conn:
                return self._reconcile_media_attachments_with_files_locked(
                    present_storage_names,
                    reason=reason,
                )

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

    def get_batch(self, batch_id: int) -> BatchSnapshot | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM merge_batches WHERE batch_id = ?", (batch_id,)
            ).fetchone()
            return self._row_to_batch(row) if row is not None else None

    def list_events(self, *, limit: int = 20, category: str | None = None) -> list[dict[str, Any]]:
        bounded = max(1, min(limit, 200))
        where_sql = "WHERE filter_category = ?" if category else ""
        params: tuple[Any, ...] = (category, bounded) if category else (bounded,)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT seq, received_at_utc, received_at_epoch, transport, account_id, reader_id,
                       msg_type, event, msg_id, content, filter_category, filter_reason,
                       batch_id, staff_case_id, feedback_id
                FROM inbound_events
                {where_sql}
                ORDER BY seq DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
            return [dict(row) for row in rows]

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

    def get_inbox_message_history(
        self, event_seq: int, *, department: str | None = None, include_actions: bool = False,
        scope: str = "topic",
    ) -> dict[str, Any] | None:
        """Return sanitized chronological history for one retained inbox message.

        Topic history follows case, clarification and batch links, with retained
        handoff context. Session history instead follows the same sliding window
        as the inbox, without pruned reader events or internal case notes.
        Never exposes ``reader_id`` or ``account_id`` or raw ``gray_enroll`` text.
        """
        session_scope = scope == "session"
        with self._lock:
            now = float(self._clock())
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
            target = self._conn.execute(
                f"""
                SELECT seq, account_id, reader_id, received_at_epoch, received_at_utc,
                       msg_type, content, filter_category, batch_id, staff_case_id, feedback_id
                FROM inbound_events AS ie
                WHERE ie.seq = ? AND {' AND '.join(clauses)}
                """,
                (int(event_seq), *params),
            ).fetchone()
            if target is None:
                return None

            target_seq = int(target["seq"])
            account_id = str(target["account_id"])
            reader_id = str(target["reader_id"])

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

            # 1) Reader inbound messages
            seq_list = sorted(seqs)
            s_ph = ",".join("?" for _ in seq_list)
            inbound_rows = self._conn.execute(
                f"""
                SELECT seq, received_at_epoch, received_at_utc, msg_type, content,
                       filter_category, filter_reason, link_meta_json,
                       batch_id, staff_case_id, feedback_id
                FROM inbound_events
                WHERE account_id = ? AND reader_id = ?
                  AND seq IN ({s_ph})
                  AND LOWER(msg_type) <> 'event' AND event = ''
                ORDER BY received_at_epoch ASC, seq ASC
                """,
                (account_id, reader_id, *seq_list),
            ).fetchall()
            inbox_actions: dict[int, dict[str, Any]] = {}
            if include_actions:
                action_clauses = [
                    f"ie.seq IN ({s_ph})",
                    "ie.reader_id <> ''",
                    "LOWER(ie.msg_type) <> 'event'",
                    "ie.event = ''",
                    "(ie.expires_at_epoch IS NULL OR ie.expires_at_epoch > ?)",
                ]
                action_params: list[Any] = [*seq_list, now]
                if self.retention_seconds > 0:
                    action_clauses.append("ie.received_at_epoch >= ?")
                    action_params.append(now - self.retention_seconds)
                action_rows = self._conn.execute(
                    f"""SELECT ie.seq, ie.ignored_at_epoch, ie.ignored_by, ie.feedback_id,
                               COALESCE(ie.feedback_id, (
                                   SELECT MAX(f.feedback_id) FROM feedback_records AS f
                                   WHERE f.event_seq = ie.seq AND f.account_id = ie.account_id
                                     AND f.reader_id = ie.reader_id
                               )) AS resolved_feedback_id,
                               linked.case_id AS resolved_case_id, linked.department AS resolved_department,
                               CASE WHEN (ie.ignored_at_epoch IS NULL AND linked.status IN ('open', 'replied'))
                                 OR (ie.ignored_at_epoch IS NOT NULL AND linked.status = 'ignored')
                               THEN linked.case_id END AS ignore_case_id,
                               CASE WHEN (ie.ignored_at_epoch IS NULL AND linked.status IN ('open', 'replied'))
                                 OR (ie.ignored_at_epoch IS NOT NULL AND linked.status = 'ignored')
                               THEN ({_IGNORE_VERSION_EXPR_SQL}) END AS ignore_version,
                               ({_INBOX_VALID_BATCH_SQL} AND (
                                   linked.case_id IS NOT NULL OR NOT EXISTS ({_EVENT_CASE_LINKS_SQL})
                               )) AS valid_case_links
                        FROM inbound_events AS ie
                        {_INBOX_CASE_JOIN_SQL}
                        WHERE {' AND '.join(action_clauses)}""",
                    action_params,
                ).fetchall()
                previews = {} if session_scope else self._ignore_previews_locked({
                    int(row["ignore_case_id"]) for row in action_rows
                    if row["ignore_case_id"] is not None and row["ignore_version"]
                    and row["ignored_at_epoch"] is None
                })
                for row in action_rows:
                    seq_val = int(row["seq"])
                    unlinked = bool(row["valid_case_links"]) and row["resolved_case_id"] is None
                    if session_scope and not unlinked:
                        continue
                    inbox_actions[seq_val] = {
                        "can_manage": unlinked and (department is None or department == "circulation"),
                        "can_feedback": unlinked,
                        "ignored": row["ignored_at_epoch"] is not None,
                        "ignore_version": row["ignore_version"],
                        "ignore_preview": previews.get(row["ignore_case_id"]),
                        "staff_case_id": int(row["resolved_case_id"]) if row["resolved_case_id"] is not None else None,
                        "feedback_id": int(row["resolved_feedback_id"]) if row["resolved_feedback_id"] is not None else None,
                    }
            inbound_att_by_seq = self._load_public_attachments_by_event_seqs_locked(seq_list)

            entries: list[dict[str, Any]] = []
            included_seqs: set[int] = set()
            included_batch_ids: set[int] = set()
            event_ts_by_seq: dict[int, float] = {}
            max_seq_by_batch: dict[int, int] = {}

            for irow in inbound_rows:
                seq_val = int(irow["seq"])
                cat = str(irow["filter_category"] or "").strip().lower()
                raw_content = str(irow["content"] or "").strip()
                safe_content = _GRAY_ENROLL_REDACTED_TEXT if cat == "gray_enroll" else raw_content
                ts_epoch = float(irow["received_at_epoch"])
                bid = int(irow["batch_id"]) if irow["batch_id"] is not None else None
                included_seqs.add(seq_val)
                event_ts_by_seq[seq_val] = ts_epoch
                if bid is not None:
                    included_batch_ids.add(bid)
                    max_seq_by_batch[bid] = max(max_seq_by_batch.get(bid, 0), seq_val)
                inb_att = inbound_att_by_seq.get(seq_val)
                reader_entry = {
                        "role": "reader",
                        "seq": seq_val,
                        "msg_type": str(irow["msg_type"] or "").strip().lower(),
                        "filter_category": cat,
                        "filter_reason": str(irow["filter_reason"] or ""),
                        "link_meta": parse_link_metadata_json(irow["link_meta_json"]),
                        "attachment": dict(inb_att) if inb_att is not None else None,
                        "content": safe_content,
                        "created_at_epoch": ts_epoch,
                        "created_at_utc": str(irow["received_at_utc"] or ""),
                        "is_current": seq_val == target_seq,
                        "status": "",
                        "trigger_kind": "",
                        "operator_username": "",
                        "_anchor_seq": seq_val,
                        "_role_order": 0,
                        "_tie_id": seq_val,
                    }
                if seq_val in inbox_actions:
                    reader_entry["inbox_action"] = inbox_actions[seq_val]
                entries.append(reader_entry)

            def _anchor_seq_for_time(ts_epoch: float) -> int:
                prior = [s for s, t in event_ts_by_seq.items() if t <= ts_epoch + 1e-6]
                if prior:
                    return max(prior)
                return max(included_seqs) if included_seqs else target_seq

            # 2) Linked case metadata and case message thread (fallback for pruned reader events + notes)
            case_info: dict[str, Any] | None = None
            case_summary = None
            case_rows_by_id: dict[int, dict[str, Any]] = {}
            case_msg_rows: list[sqlite3.Row] = []
            case_msg_att_by_id: dict[int, dict[str, Any]] = {}
            if case_ids:
                c_list = sorted(case_ids)
                c_ph = ",".join("?" for _ in c_list)
                for scrow in self._conn.execute(
                    f"""
                    SELECT case_id, case_kind, status, closed_by, resolution_note, department
                    FROM staff_cases
                    WHERE account_id = ? AND reader_id = ? AND case_id IN ({c_ph})
                    ORDER BY case_id ASC
                    """,
                    (account_id, reader_id, *c_list),
                ).fetchall():
                    cid = int(scrow["case_id"])
                    case_rows_by_id[cid] = {
                        "case_id": cid,
                        "case_kind": str(scrow["case_kind"] or "staff_todo"),
                        "status": str(scrow["status"] or "open"),
                        "closed_by": str(scrow["closed_by"] or ""),
                        "resolution_note": str(scrow["resolution_note"] or ""),
                        "department": str(scrow["department"]),
                    }
                primary_cid = (
                    int(target["staff_case_id"])
                    if target["staff_case_id"] is not None and int(target["staff_case_id"]) in case_rows_by_id
                    else (max(case_rows_by_id) if case_rows_by_id else None)
                )
                if primary_cid is not None:
                    primary_case = case_rows_by_id[primary_cid]
                    case_summary = {key: primary_case[key] for key in ("case_id", "department", "status")}
                    if department is None or primary_case["department"] == department:
                        case_info = {key: value for key, value in primary_case.items() if key != "department"}
                        if session_scope:
                            case_info.pop("closed_by")
                            case_info.pop("resolution_note")
                    elif session_scope:
                        case_summary.pop("case_id")

                if case_rows_by_id and not session_scope:
                    valid_cids = sorted(case_rows_by_id)
                    vc_ph = ",".join("?" for _ in valid_cids)
                    case_msg_rows = self._conn.execute(
                        f"""
                        SELECT item_id, case_id, batch_id, event_seq, sender_role,
                               content, operator_username, attachment_id, link_meta_json,
                               created_at_epoch, created_at_utc
                        FROM staff_case_messages
                        WHERE case_id IN ({vc_ph})
                        ORDER BY created_at_epoch ASC, item_id ASC
                        """,
                        tuple(valid_cids),
                    ).fetchall()
                    case_msg_att_by_id = self._load_public_attachments_by_ids_locked(
                        int(mrow["attachment_id"])
                        for mrow in case_msg_rows
                        if mrow["attachment_id"] is not None
                    )
                    for mrow in case_msg_rows:
                        role_raw = str(mrow["sender_role"] or "").strip().lower()
                        if role_raw not in ("reader", "user"):
                            continue
                        m_seq = int(mrow["event_seq"]) if mrow["event_seq"] is not None else None
                        m_bid = int(mrow["batch_id"]) if mrow["batch_id"] is not None else None
                        if (m_seq is not None and m_seq in included_seqs) or (
                            m_bid is not None and m_bid in included_batch_ids
                        ):
                            continue
                        m_content = str(mrow["content"] or "").strip()
                        if not m_content:
                            continue
                        m_att_id = int(mrow["attachment_id"]) if mrow["attachment_id"] is not None else None
                        m_att = case_msg_att_by_id.get(m_att_id) if m_att_id is not None else None
                        m_link_meta = parse_link_metadata_json(mrow["link_meta_json"])
                        entries.append(
                            {
                                "role": "reader",
                                "seq": m_seq,
                                "msg_type": "image" if m_att is not None else ("link" if m_link_meta is not None else "text"),
                                "filter_category": "question",
                                "filter_reason": "",
                                "link_meta": m_link_meta,
                                "attachment": dict(m_att) if m_att is not None else None,
                                "content": m_content,
                                "created_at_epoch": float(mrow["created_at_epoch"]),
                                "created_at_utc": str(mrow["created_at_utc"] or ""),
                                "is_current": False,
                                "status": "",
                                "trigger_kind": "",
                                "operator_username": "",
                                "_anchor_seq": m_seq if m_seq is not None else 0,
                                "_role_order": 0,
                                "_tie_id": int(mrow["item_id"]),
                            }
                        )

            # 3) AI / system auto replies bound to events or linked cases
            auto_by_id: dict[int, dict[str, Any]] = {}
            auto_anchor_by_id: dict[int, int] = {}
            staff_out_rows: list[sqlite3.Row] = []
            if session_scope:
                for row in session_rows:
                    if row["reply_id"] is None:
                        continue
                    if row["trigger_kind"] in ("staff_dashboard_reply", "staff_feedback_receipt", "staff_case_reply"):
                        staff_out_rows.append(row)
                    else:
                        rid = int(row["reply_id"])
                        auto_by_id[rid] = dict(row)
                        auto_anchor_by_id[rid] = int(row["event_seq"])
            elif included_seqs:
                inc_list = sorted(included_seqs)
                inc_ph = ",".join("?" for _ in inc_list)
                for arow in self._conn.execute(
                    f"""
                    SELECT ie.seq AS event_seq,
                           o.reply_id,
                           o.trigger_kind,
                           o.trigger_ref_id,
                           o.content,
                           o.delivery_mode,
                           o.status,
                           o.operator_username,
                           o.msg_type,
                           o.attachment_id,
                           o.created_at_epoch,
                           o.created_at_utc
                    FROM inbound_events AS ie
                    JOIN outbound_replies AS o
                      ON {_INBOX_AUTO_REPLY_MATCH_SQL}
                    WHERE ie.seq IN ({inc_ph})
                    ORDER BY o.reply_id ASC
                    """,
                    tuple(inc_list),
                ).fetchall():
                    rid = int(arow["reply_id"])
                    auto_anchor_by_id[rid] = max(auto_anchor_by_id.get(rid, 0), int(arow["event_seq"]))
                    if rid not in auto_by_id:
                        auto_by_id[rid] = dict(arow)

            if not session_scope and case_rows_by_id:
                valid_cids = sorted(case_rows_by_id)
                vc_ph = ",".join("?" for _ in valid_cids)
                for arow in self._conn.execute(
                    f"""
                    SELECT reply_id, trigger_kind, trigger_ref_id, content,
                           delivery_mode, status, operator_username,
                           msg_type, attachment_id,
                           created_at_epoch, created_at_utc
                    FROM outbound_replies
                    WHERE account_id = ? AND reader_id = ?
                      AND trigger_kind IN ({_AUTO_REPLY_CASE_TRIGGER_KINDS_SQL})
                      AND trigger_ref_id IN ({vc_ph})
                    ORDER BY reply_id ASC
                    """,
                    (account_id, reader_id, *valid_cids),
                ).fetchall():
                    rid = int(arow["reply_id"])
                    if rid not in auto_by_id:
                        auto_by_id[rid] = dict(arow)
                        auto_anchor_by_id[rid] = _anchor_seq_for_time(float(arow["created_at_epoch"]))

            auto_att_by_id = self._load_public_attachments_by_ids_locked(
                int(arow["attachment_id"])
                for arow in auto_by_id.values()
                if arow.get("attachment_id") is not None
            )
            for rid, arow in sorted(auto_by_id.items()):
                tkind = str(arow["trigger_kind"] or "").strip().lower()
                st = str(arow["status"] or "").strip().lower()
                if st == "shadow":
                    continue
                content = str(arow["content"] or "").strip()
                if not content and arow.get("attachment_id") is None:
                    continue
                a_att_id = int(arow["attachment_id"]) if arow.get("attachment_id") is not None else None
                a_att = auto_att_by_id.get(a_att_id) if a_att_id is not None else None
                entries.append(
                    {
                        "role": "auto",
                        "seq": None,
                        "msg_type": str(arow.get("msg_type") or "").strip().lower() if a_att is not None else "",
                        "filter_category": "",
                        "filter_reason": "",
                        "link_meta": None,
                        "attachment": dict(a_att) if a_att is not None else None,
                        "content": content,
                        "created_at_epoch": float(arow["created_at_epoch"]),
                        "created_at_utc": str(arow["created_at_utc"] or ""),
                        "is_current": False,
                        "status": st,
                        "trigger_kind": tkind,
                        "operator_username": str(arow["operator_username"] or "").strip(),
                        "_anchor_seq": auto_anchor_by_id[rid],
                        "_role_order": 1,
                        "_tie_id": rid,
                    }
                )

            # 4) Staff replies from outbound_replies + deduplicated staff_case_messages
            staff_clauses: list[str] = []
            staff_params: list[Any] = [account_id, reader_id]
            if not session_scope and included_seqs:
                inc_list = sorted(included_seqs)
                inc_ph = ",".join("?" for _ in inc_list)
                staff_clauses.append(
                    f"(trigger_kind IN ('staff_dashboard_reply', 'staff_feedback_receipt') AND trigger_ref_id IN ({inc_ph}))"
                )
                staff_params.extend(inc_list)
            if not session_scope and case_rows_by_id:
                valid_cids = sorted(case_rows_by_id)
                vc_ph = ",".join("?" for _ in valid_cids)
                staff_params.extend(valid_cids)
                staff_clauses.append(
                    f"(trigger_kind = 'staff_case_reply' AND trigger_ref_id IN ({vc_ph}))"
                )

            sent_staff_dedupe: list[dict[str, Any]] = []
            if staff_clauses:
                staff_out_rows = self._conn.execute(
                    f"""
                    SELECT reply_id, trigger_kind, trigger_ref_id, content,
                           status, operator_username, msg_type, attachment_id,
                           created_at_epoch, created_at_utc
                    FROM outbound_replies AS o
                    WHERE account_id = ? AND reader_id = ?
                      AND ({' OR '.join(staff_clauses)})
                      AND {_STAFF_REPLY_VISIBLE_SQL}
                    ORDER BY reply_id ASC
                    """,
                    (*staff_params, department, department),
                ).fetchall()
            if staff_out_rows:
                staff_att_by_id = self._load_public_attachments_by_ids_locked(
                    int(srow["attachment_id"])
                    for srow in staff_out_rows
                    if srow["attachment_id"] is not None
                )
                for srow in staff_out_rows:
                    content = str(srow["content"] or "").strip()
                    if not content and srow["attachment_id"] is None:
                        continue
                    rid = int(srow["reply_id"])
                    tkind = str(srow["trigger_kind"] or "").strip().lower()
                    tref = int(srow["trigger_ref_id"]) if srow["trigger_ref_id"] is not None else None
                    st = str(srow["status"] or "").strip().lower()
                    if st == "shadow":
                        continue
                    op = str(srow["operator_username"] or "").strip()
                    ts_epoch = float(srow["created_at_epoch"])
                    s_att_id = int(srow["attachment_id"]) if srow["attachment_id"] is not None else None
                    s_att = staff_att_by_id.get(s_att_id) if s_att_id is not None else None
                    s_msg_type = str(srow["msg_type"] or "").strip().lower()
                    if session_scope:
                        anchor = int(srow["event_seq"])
                    else:
                        anchor = (
                            tref
                            if (tkind in {"staff_dashboard_reply", "staff_feedback_receipt"} and tref is not None)
                            else _anchor_seq_for_time(ts_epoch)
                        )
                    if st == "sent" and not session_scope:
                        sent_staff_dedupe.append(
                            {
                                "content": content,
                                "op": op,
                                "ts": ts_epoch,
                                "attachment_id": s_att_id,
                                "used": False,
                            }
                        )
                    entries.append(
                        {
                            "role": "staff",
                            "seq": None,
                            "msg_type": s_msg_type if s_msg_type and s_msg_type != "text" else "",
                            "filter_category": "",
                            "filter_reason": "",
                            "link_meta": None,
                            "attachment": dict(s_att) if s_att is not None else None,
                            "content": content,
                            "created_at_epoch": ts_epoch,
                            "created_at_utc": str(srow["created_at_utc"] or ""),
                            "is_current": False,
                            "status": st,
                            "trigger_kind": tkind,
                            "operator_username": op,
                            "_anchor_seq": anchor,
                            "_role_order": 2,
                            "_tie_id": rid,
                        }
                    )

            for mrow in case_msg_rows:
                role_raw = str(mrow["sender_role"] or "").strip().lower()
                if role_raw not in ("staff", "librarian", "admin"):
                    continue
                content = str(mrow["content"] or "").strip()
                if not content:
                    continue
                op = str(mrow["operator_username"] or "").strip()
                ts_epoch = float(mrow["created_at_epoch"])
                m_att_id = int(mrow["attachment_id"]) if mrow["attachment_id"] is not None else None
                matched_outbound = False
                for cand in sent_staff_dedupe:
                    if cand["used"]:
                        continue
                    if (
                        cand["content"] == content
                        and cand["attachment_id"] == m_att_id
                        and (not cand["op"] or not op or cand["op"] == op)
                        and abs(cand["ts"] - ts_epoch) <= 10.0
                    ):
                        cand["used"] = True
                        matched_outbound = True
                        break
                if matched_outbound:
                    continue
                cid = int(mrow["case_id"])
                c_meta = case_rows_by_id[cid]
                # A case-only staff entry may be an internal note, even on an older ticket.
                if department is not None and c_meta["department"] != department:
                    continue
                is_close_note = (
                    str(c_meta.get("status") or "") == "closed"
                    and str(c_meta.get("resolution_note") or "").strip() == content
                )
                m_att = case_msg_att_by_id.get(m_att_id) if m_att_id is not None else None
                entries.append(
                    {
                        "role": "staff",
                        "seq": None,
                        "msg_type": "image" if m_att is not None else "",
                        "filter_category": "",
                        "filter_reason": "",
                        "link_meta": parse_link_metadata_json(mrow["link_meta_json"]),
                        "attachment": dict(m_att) if m_att is not None else None,
                        "content": content,
                        "created_at_epoch": ts_epoch,
                        "created_at_utc": str(mrow["created_at_utc"] or ""),
                        "is_current": False,
                        "status": "note" if is_close_note else "sent",
                        "trigger_kind": "staff_case_note" if is_close_note else "staff_case_reply",
                        "operator_username": op,
                        "_anchor_seq": _anchor_seq_for_time(ts_epoch),
                        "_role_order": 2,
                        "_tie_id": int(mrow["item_id"]),
                    }
                )

            entries.sort(
                key=lambda item: (
                    float(item["created_at_epoch"]),
                    int(item["_anchor_seq"]),
                    int(item["_role_order"]),
                    int(item["_tie_id"]),
                )
            )
            reader_message_count = sum(1 for item in entries if item["role"] == "reader")
            if session_scope:
                topic_kind = "session"
                is_new_topic = False
            elif case_info is not None:
                topic_kind = "staff_case"
                is_new_topic = reader_message_count <= 1 and not used_clarification
            elif used_clarification:
                topic_kind = "clarification"
                is_new_topic = False
            elif reader_message_count > 1:
                topic_kind = "merged_batch"
                is_new_topic = False
            else:
                topic_kind = "single"
                is_new_topic = True

            operator_profiles = self._operator_identity_profiles_locked(
                item.get("operator_username", "")
                for item in entries
                if item.get("role") in {"auto", "staff"}
            )
            for item in entries:
                profile = operator_profiles.get(
                    str(item.get("operator_username") or "").strip()
                )
                if profile is not None:
                    item.update(profile)

            cleaned_items: list[dict[str, Any]] = []
            for item in entries:
                cleaned = {
                        "role": item["role"],
                        "seq": item["seq"],
                        "msg_type": item["msg_type"],
                        "filter_category": item["filter_category"],
                        "filter_reason": item["filter_reason"],
                        "link_meta": item["link_meta"],
                        "attachment": item["attachment"],
                        "content": item["content"],
                        "created_at_utc": item["created_at_utc"],
                        "is_current": bool(item["is_current"]),
                        "status": item["status"],
                        "trigger_kind": item["trigger_kind"],
                        "operator_username": item["operator_username"],
                        "operator_display_name": str(item.get("operator_display_name") or ""),
                        "operator_department": str(item.get("operator_department") or ""),
                        "operator_profile_found": bool(item.get("operator_profile_found", False)),
                        "operator_deleted": bool(item.get("operator_deleted", False)),
                    }
                if "inbox_action" in item:
                    cleaned["inbox_action"] = item["inbox_action"]
                cleaned_items.append(cleaned)
            reply_quota = self._reader_reply_quota_locked(
                account_id,
                reader_id,
                now_epoch=now,
            )
            return {
                "seq": target_seq,
                "topic_kind": topic_kind,
                "is_new_topic": is_new_topic,
                "reader_message_count": reader_message_count,
                "total_items": len(cleaned_items),
                "case": case_info,
                "case_summary": case_summary,
                "reply_quota": reply_quota,
                "reader_event_snapshot": max(included_seqs, default=target_seq) if session_scope else target_seq,
                "items": cleaned_items,
            }

    def list_batches(self, *, limit: int = 20, status: str | None = None) -> list[dict[str, Any]]:
        bounded = max(1, min(limit, 200))
        where_sql = "WHERE status = ?" if status else ""
        params: tuple[Any, ...] = (status, bounded) if status else (bounded,)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM merge_batches {where_sql} ORDER BY batch_id DESC LIMIT ?",
                params,
            ).fetchall()
            return [self._row_to_batch(row).to_dict() for row in rows]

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

    def record_triage_run(
        self,
        *,
        batch_id: int,
        account_id: str,
        reader_id: str,
        generation: int,
        clarified_already: bool,
        stage_path: str,
        decision_route: str = "",
        decision_preset_id: str = "",
        decision_confidence: float | None = None,
        decision_duration_ms: int | None = None,
        preset_id: str = "",
        source_url: str = "",
        section_title: str = "",
        reply_preview: str = "",
        staff_case_id: int | None = None,
        learned_rule_id: int | None = None,
        now_epoch: float | None = None,
        outbound: tuple[str, int | None, int | None] | None = None,
        expected_maintenance_epoch: int | None = None,
    ) -> int:
        with self._lock:
            if expected_maintenance_epoch is not None and self._maintenance_epoch != expected_maintenance_epoch:
                return 0
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            now_utc = _utc_iso(now_val)
            with self._conn:
                cursor = self._conn.execute(
                    """
                    INSERT INTO triage_runs(
                        batch_id, account_id, reader_id, generation, clarified_already,
                        stage_path, decision_route, decision_preset_id, decision_confidence,
                        decision_duration_ms, preset_id, source_url, section_title,
                        reply_preview, staff_case_id, learned_rule_id, created_at_epoch, created_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        batch_id,
                        account_id or "default",
                        reader_id,
                        generation,
                        1 if clarified_already else 0,
                        stage_path,
                        decision_route,
                        decision_preset_id,
                        decision_confidence,
                        decision_duration_ms,
                        preset_id,
                        source_url,
                        section_title,
                        reply_preview,
                        staff_case_id,
                        learned_rule_id,
                        now_val,
                        now_utc,
                    ),
                )
                run_id = int(cursor.lastrowid)
                if outbound is not None:
                    batch = self._conn.execute(
                        """
                        SELECT account_id, reader_id, status, generation FROM merge_batches
                        WHERE batch_id = ?
                        """, (batch_id,),
                    ).fetchone()
                    if (batch is None or batch["account_id"] != (account_id or "default")
                        or batch["reader_id"] != reader_id or batch["status"] != "flushed"
                        or int(batch["generation"]) != int(generation)):
                        raise ValueError("stale_triage_generation")
                    trigger_kind, trigger_ref_id, event_seq = outbound
                    case = self._outbound_case_context_locked(account_id, reader_id, staff_case_id)
                    self._conn.execute(
                        """
                        INSERT INTO outbound_replies(
                            account_id, reader_id, trigger_kind, trigger_ref_id, content,
                            delivery_mode, status, created_at_epoch, created_at_utc,
                            outbox_run_id, outbox_event_seq, outbox_epoch, outbox_case_context
                        ) VALUES (?, ?, ?, ?, ?, 'direct_https', 'pending', ?, ?, ?, ?, ?, ?)
                        """,
                        (account_id or "default", reader_id, trigger_kind, trigger_ref_id, reply_preview,
                         now_val, now_utc, run_id, event_seq, self._maintenance_epoch,
                         json.dumps(tuple(case)) if case is not None else ""),
                    )
                return run_id

    def is_current_triage_source(
        self, outcome: FlushOutcome, expected_maintenance_epoch: int | None, *, now_epoch: float | None = None,
    ) -> bool:
        """Check that the precise batch generation and its events still await triage."""
        batch = outcome.batch
        if not outcome.event_seqs:
            return False
        account_id = batch.account_id or "default"
        with self._lock:
            if expected_maintenance_epoch is not None and self._maintenance_epoch != expected_maintenance_epoch:
                return False
            if self._conn.execute(
                f"""SELECT 1 FROM merge_batches AS mb
                    WHERE batch_id = ? AND account_id = ? AND reader_id = ? AND generation = ?
                      AND {_UNCOMMITTED_FLUSH_SQL}""",
                (batch.batch_id, account_id, batch.reader_id, batch.generation),
            ).fetchone() is None:
                return False
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            current_events = self._conn.execute(
                """SELECT ie.seq, ie.batch_id, ie.account_id, ie.reader_id, ie.staff_case_id,
                          ie.feedback_id, ie.ignored_at_epoch, ie.expires_at_epoch
                   FROM batch_messages AS bm JOIN inbound_events AS ie ON ie.seq = bm.event_seq
                   WHERE bm.batch_id = ? ORDER BY ie.seq""",
                (batch.batch_id,),
            ).fetchall()
            return tuple(int(event["seq"]) for event in current_events) == outcome.event_seqs and not any(
                event["batch_id"] != batch.batch_id or event["account_id"] != account_id
                or event["reader_id"] != batch.reader_id or event["staff_case_id"] is not None
                or event["feedback_id"] is not None or event["ignored_at_epoch"] is not None
                or (event["expires_at_epoch"] is not None and event["expires_at_epoch"] <= now_val)
                for event in current_events
            )

    def commit_triage_plan(
        self,
        *,
        outcome: FlushOutcome,
        plan: Any,
        expected_maintenance_epoch: int | None,
        stage_path: str,
        reply_preview: str,
        closed_reopen_window_seconds: float,
        persist_outbound: bool,
        shadow_reasons: dict[str, str | None],
        now_epoch: float | None = None,
    ) -> dict[str, Any] | None:
        """Commit one triage plan and its audit/outbox only for its live source generation."""
        batch_id = outcome.batch.batch_id
        account_id = outcome.batch.account_id or "default"
        reader_id = outcome.batch.reader_id
        generation = outcome.batch.generation
        event_seqs = outcome.event_seqs
        source_event_seq = event_seqs[-1] if event_seqs else None
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            if not self.is_current_triage_source(outcome, expected_maintenance_epoch, now_epoch=now_val):
                return None

            if plan.target_staff_case_id is not None and self._conn.execute(
                """SELECT 1 FROM staff_cases WHERE case_id = ? AND account_id = ? AND reader_id = ?
                   AND status IN ('open', 'replied', 'closed')""",
                (plan.target_staff_case_id, account_id, reader_id),
            ).fetchone() is None:
                if plan.append_to_staff_case or plan.campus_issue:
                    raise TriageTargetUnavailable(plan.target_staff_case_id)
                return None
            if reply_preview and plan.trigger_kind not in ("emergency", "feedback") and (
                self._session_human_case_locked(account_id, reader_id, source_event_seq, now_epoch=now_val) is not None
            ):
                reply_preview = ""
                plan = replace(plan, reply_text="", allow_closed_case_reopen=False)
                if (plan.trigger_kind != "greeting" and not plan.campus_issue
                        and plan.target_staff_case_id is None and not plan.create_staff_todo):
                    stage_path = "decision_staff"
                    plan = replace(plan, stage_path=stage_path, trigger_kind="fallback_staff", create_staff_todo=True)

            now_utc = _utc_iso(now_val)
            created_case_id = outcome.staff_case_id
            created_feedback_id: int | None = None
            reopened_existing = False
            ack_close_skipped = False
            if plan.campus_issue and plan.target_staff_case_id is not None and reader_id:
                case, already_appended = self._committed_campus_followup_locked(
                    plan.target_staff_case_id, account_id=account_id, reader_id=reader_id,
                    batch_id=batch_id, source_event_seq=source_event_seq,
                    expected_generation=generation, now_epoch=now_val,
                )
                if case is None:
                    return None
                if not already_appended:
                    self._append_followup_to_staff_case_locked(
                        plan.target_staff_case_id, merged_text=plan.combined_question,
                        source_batch_id=batch_id, source_event_seq=source_event_seq,
                        now_epoch=now_val, now_utc=now_utc,
                    )
                    if plan.campus is not None:
                        self._conn.execute(
                            "UPDATE staff_cases SET campus = ? WHERE case_id = ?",
                            (plan.campus, plan.target_staff_case_id),
                        )
                created_case_id = plan.target_staff_case_id
            elif plan.campus_issue and reader_id:
                if plan.campus not in (None, "sangpushan", "east_coast"):
                    raise ValueError("invalid campus case")
                created_case_id = self._create_staff_case_locked(
                    account_id=account_id, reader_id=reader_id,
                    summary=plan.combined_question[:120], latest_message=plan.combined_question,
                    source_batch_id=batch_id, source_event_seq=source_event_seq,
                    now_val=now_val, now_utc=now_utc,
                )
                self._conn.execute(
                    "UPDATE staff_cases SET campus = ?, needs_campus = 1 WHERE case_id = ?",
                    (plan.campus, created_case_id),
                )
            elif plan.close_case_on_ack and plan.target_staff_case_id is not None and reader_id:
                case = self._conn.execute(
                    """SELECT resolution_note FROM staff_cases WHERE case_id = ?
                       AND status IN ('open', 'replied') AND case_kind <> 'emergency'
                       AND NOT (needs_campus = 1 AND campus IS NULL)""",
                    (plan.target_staff_case_id,),
                ).fetchone()
                if case is None:
                    ack_close_skipped = True
                    created_case_id = plan.target_staff_case_id
                else:
                    self._conn.execute(
                        """UPDATE staff_cases SET status = 'closed', closed_at_utc = ?,
                               closed_by = 'auto:reader_ack', updated_at_epoch = ?, updated_at_utc = ?,
                               resolution_note = ? WHERE case_id = ? AND status IN ('open', 'replied')
                               AND case_kind <> 'emergency' AND NOT (needs_campus = 1 AND campus IS NULL)""",
                        (now_utc, now_val, now_utc,
                         str(case["resolution_note"] or '').strip() or "读者已确认问题解决，系统自动结案",
                         plan.target_staff_case_id),
                    )
                    if plan.combined_question.strip():
                        self._conn.execute(
                            """INSERT INTO staff_case_messages(
                                   case_id, batch_id, event_seq, sender_role, content,
                                   created_at_epoch, created_at_utc
                               ) VALUES (?, ?, ?, 'reader', ?, ?, ?)""",
                            (plan.target_staff_case_id, batch_id, source_event_seq,
                             plan.combined_question.strip(), now_val, now_utc),
                        )
                    self._conn.execute(
                        "UPDATE merge_batches SET staff_case_id = ? WHERE batch_id = ?",
                        (plan.target_staff_case_id, batch_id),
                    )
                    self._conn.execute(
                        "UPDATE inbound_events SET staff_case_id = ? WHERE batch_id = ?",
                        (plan.target_staff_case_id, batch_id),
                    )
                    created_case_id = plan.target_staff_case_id
            elif plan.append_to_staff_case and plan.target_staff_case_id is not None and reader_id:
                appended = self._append_followup_to_staff_case_locked(
                    plan.target_staff_case_id, merged_text=plan.combined_question,
                    source_batch_id=batch_id, source_event_seq=source_event_seq,
                    now_epoch=now_val, now_utc=now_utc,
                )
                created_case_id = appended.case_id if appended is not None else plan.target_staff_case_id
                reopened_existing = bool(plan.reply_text)
            elif plan.create_staff_todo and reader_id:
                reopened = None
                if plan.staff_case_kind == "staff_todo" and plan.allow_closed_case_reopen:
                    match_text = (outcome.batch.merged_text or "").strip() or plan.combined_question
                    matched = self._find_recent_closed_case_locked(
                        account_id=account_id, reader_id=reader_id,
                        merged_text=match_text, reopen_window_seconds=closed_reopen_window_seconds,
                        now_epoch=now_val,
                    )
                    if matched is not None:
                        reopened = self._append_followup_to_staff_case_locked(
                            matched[0], merged_text=plan.combined_question,
                            source_batch_id=batch_id, source_event_seq=source_event_seq,
                            now_epoch=now_val, now_utc=now_utc,
                        )
                if reopened is not None:
                    created_case_id = reopened.case_id
                    reopened_existing = True
                else:
                    created_case_id = self._create_staff_case_locked(
                        account_id=account_id, reader_id=reader_id,
                        summary=plan.staff_summary or plan.combined_question[:120],
                        latest_message=plan.combined_question, source_batch_id=batch_id,
                        source_event_seq=source_event_seq, case_kind=plan.staff_case_kind,
                        now_val=now_val, now_utc=now_utc,
                    )
            elif plan.target_staff_case_id is not None:
                created_case_id = plan.target_staff_case_id

            if plan.record_feedback and reader_id:
                created_feedback_id = self._create_feedback_record_locked(
                    account_id=account_id, reader_id=reader_id, content=plan.combined_question,
                    event_seq=source_event_seq, event_seqs=event_seqs,
                    now_epoch=now_val, now_utc=now_utc,
                )

            recorded_stage = (
                "decision_case_ack_not_closed" if ack_close_skipped else
                "reopened_closed_case_followup" if reopened_existing and plan.create_staff_todo
                and plan.stage_path != "reopened_closed_case_followup" else stage_path
            )
            effective_reply_preview = "" if ack_close_skipped or reopened_existing else reply_preview
            cursor = self._conn.execute(
                """INSERT INTO triage_runs(
                       batch_id, account_id, reader_id, generation, clarified_already,
                       stage_path, decision_route, decision_preset_id, decision_confidence,
                       decision_duration_ms, preset_id, source_url, section_title,
                       reply_preview, staff_case_id, learned_rule_id, created_at_epoch, created_at_utc
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (batch_id, account_id, reader_id, generation, int(bool(plan.clarified_already)), recorded_stage,
                 plan.decision_route, plan.decision_preset_id, plan.decision_confidence,
                 plan.decision_duration_ms, plan.preset_id, plan.source_url, plan.section_title,
                 effective_reply_preview, created_case_id, plan.learned_rule_id, now_val, now_utc),
            )
            run_id = int(cursor.lastrowid)
            delivery_trigger_kind = "staff_case_reopened" if reopened_existing else plan.trigger_kind
            trigger_ref_id = created_feedback_id or created_case_id or batch_id
            outbound_status: str | None = None
            reply_id: int | None = None
            effective_shadow_reason = shadow_reasons.get(delivery_trigger_kind)
            if persist_outbound and effective_reply_preview:
                if effective_shadow_reason is None:
                    quota = self._reader_reply_quota_locked(account_id, reader_id, now_epoch=now_val)
                    if not quota["can_reply"]:
                        effective_shadow_reason = str(quota["blocked_reason"] or "quota_exhausted")
                outbound_status = "shadow" if effective_shadow_reason is not None else "pending"
                current_case = self._outbound_case_context_locked(account_id, reader_id, created_case_id)
                result = self._conn.execute(
                    """INSERT INTO outbound_replies(
                           account_id, reader_id, trigger_kind, trigger_ref_id, content,
                           delivery_mode, status, created_at_epoch, created_at_utc,
                           outbox_run_id, outbox_event_seq, outbox_epoch, outbox_case_context
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (account_id, reader_id, delivery_trigger_kind, trigger_ref_id, effective_reply_preview,
                     "shadow" if outbound_status == "shadow" else "direct_https", outbound_status,
                     now_val, now_utc, run_id, source_event_seq, self._maintenance_epoch,
                     json.dumps(tuple(current_case)) if current_case is not None else ""),
                )
                reply_id = int(result.lastrowid)
            return {
                "run_id": run_id, "case_id": created_case_id, "feedback_id": created_feedback_id,
                "reopened_existing": reopened_existing, "ack_close_skipped": ack_close_skipped,
                "reply_preview": effective_reply_preview,
                "stage_path": recorded_stage, "delivery_trigger_kind": delivery_trigger_kind,
                "trigger_ref_id": trigger_ref_id, "outbound_status": outbound_status,
                "reply_id": reply_id, "shadow_reason": effective_shadow_reason,
            }

    def list_triage_runs(self, *, limit: int = 20) -> list[dict[str, Any]]:
        bounded = max(1, min(limit, 200))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT run_id, batch_id, account_id, reader_id, generation, clarified_already,
                       stage_path, decision_route, decision_preset_id, decision_confidence,
                       decision_duration_ms, preset_id, source_url, section_title,
                       reply_preview, staff_case_id, learned_rule_id, created_at_utc
                FROM triage_runs
                ORDER BY run_id DESC
                LIMIT ?
                """,
                (bounded,),
            ).fetchall()
            return [dict(row) for row in rows]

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

    def overview_metrics(self) -> dict[str, Any]:
        """Return aggregate operational counts without exposing raw messages or OpenIDs."""
        with self._lock:
            cat_rows = self._conn.execute(
                "SELECT filter_category, COUNT(*) AS cnt FROM inbound_events GROUP BY filter_category"
            ).fetchall()
            categories = {str(r["filter_category"]): int(r["cnt"]) for r in cat_rows}
            open_batches = int(
                self._conn.execute("SELECT COUNT(*) FROM merge_batches WHERE status = 'open'").fetchone()[0]
            )
            processing_batches = int(
                self._conn.execute("SELECT COUNT(*) FROM merge_batches WHERE status = 'processing'").fetchone()[0]
            )
            queued_batches = int(
                self._conn.execute("SELECT COUNT(*) FROM merge_batches WHERE status = 'queued'").fetchone()[0]
            )
            flushed_batches = int(
                self._conn.execute("SELECT COUNT(*) FROM merge_batches WHERE status = 'flushed'").fetchone()[0]
            )
            preempted_total = int(
                self._conn.execute("SELECT COALESCE(SUM(preempt_count), 0) FROM merge_batches").fetchone()[0]
            )
            multi_message_batches = int(
                self._conn.execute("SELECT COUNT(*) FROM merge_batches WHERE message_count > 1").fetchone()[0]
            )
            open_cases = int(
                self._conn.execute("SELECT COUNT(*) FROM staff_cases WHERE status = 'open'").fetchone()[0]
            )
            feedback_total = int(
                self._conn.execute("SELECT COUNT(*) FROM feedback_records").fetchone()[0]
            )
            reply_rows = self._conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM outbound_replies GROUP BY status"
            ).fetchall()
            reply_statuses = {str(r["status"]): int(r["cnt"]) for r in reply_rows}
            triage_rows = self._conn.execute(
                """SELECT tr.stage_path, COUNT(*) AS cnt FROM triage_runs AS tr
                   JOIN merge_batches AS mb ON mb.batch_id = tr.batch_id AND mb.generation = tr.generation
                   GROUP BY tr.stage_path"""
            ).fetchall()
            triage_stages = {str(r["stage_path"]): int(r["cnt"]) for r in triage_rows}
            dynamic_allowlist_count = int(
                self._conn.execute("SELECT COUNT(*) FROM auto_reply_allowlist").fetchone()[0]
            )
            return {
                "schema_version": SCHEMA_VERSION,
                "merge_enabled": self.merge_enabled,
                "max_preempts": self.max_preempts,
                "quiet_seconds": self.quiet_seconds,
                "max_wait_seconds": self.max_wait_seconds,
                "inbound_categories": categories,
                "open_batches": open_batches,
                "processing_batches": processing_batches,
                "queued_batches": queued_batches,
                "flushed_batches": flushed_batches,
                "preempted_total": preempted_total,
                "multi_message_batches": multi_message_batches,
                "open_staff_cases": open_cases,
                "dynamic_allowlist_count": dynamic_allowlist_count,
                "feedback_count": feedback_total,
                "triage_stages": triage_stages,
                "outbound_replies": reply_statuses,
            }

    def purge_expired_events(self, *, now_epoch: float | None = None) -> int:
        """Purge expired history outside active batches and retain failed media for retry."""
        failure: OSError | None = None
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            att_map = {
                int(row["attachment_id"]): str(row["storage_name"] or "")
                for row in self._conn.execute(
                    "SELECT attachment_id, storage_name FROM media_attachments WHERE fetch_error GLOB 'purge_pending:*'"
                )
            }
            if self.retention_seconds > 0:
                att_map.update({
                    int(row["attachment_id"]): str(row["storage_name"] or "")
                    for row in self._conn.execute(
                        """
                        SELECT ma.attachment_id, ma.storage_name
                        FROM media_attachments AS ma
                        LEFT JOIN inbound_events AS ie ON ie.seq = ma.event_seq
                        WHERE ma.expires_at_epoch IS NOT NULL
                          AND ma.expires_at_epoch <= ?
                          AND NOT EXISTS (
                              SELECT 1
                              FROM merge_batches AS mb
                              WHERE mb.batch_id IN (ma.batch_id, ie.batch_id)
                                AND mb.status IN ('open', 'processing', 'queued')
                          )
                          AND NOT EXISTS (
                              SELECT 1
                              FROM batch_messages AS bm
                              JOIN merge_batches AS mb ON mb.batch_id = bm.batch_id
                              WHERE bm.event_seq = ma.event_seq
                                AND mb.status IN ('open', 'processing', 'queued')
                          )
                        """,
                        (now_val,),
                    )
                })
            failed_names: set[str] = set()
            candidate_names: set[str] = set()
            if self.media_store is not None:
                candidate_names = {name for name in att_map.values() if name}
                if candidate_names:
                    for row in self._conn.execute(
                        "SELECT attachment_id, storage_name FROM media_attachments WHERE storage_name <> ''"
                    ):
                        if row["attachment_id"] not in att_map:
                            candidate_names.discard(row["storage_name"])
                        if not candidate_names:
                            break
                if candidate_names:
                    self._conn.executemany(
                        """
                        UPDATE media_attachments
                        SET fetch_error = 'purge_pending:' || fetch_error
                        WHERE attachment_id = ? AND fetch_error NOT GLOB 'purge_pending:*'
                        """,
                        ((att_id,) for att_id, name in att_map.items() if name in candidate_names),
                    )
                    # Commit retry state before unlinking, so interruption cannot orphan a still-ready attachment.
                    self._conn.commit()
                    failed_names, failure = self.media_store.delete_expired_files(sorted(candidate_names))
                    self._conn.execute("BEGIN IMMEDIATE")

            att_ids_to_delete = [att_id for att_id, name in att_map.items() if name not in failed_names]
            for start in range(0, len(att_ids_to_delete), _PURGE_CHUNK_SIZE):
                chunk = att_ids_to_delete[start : start + _PURGE_CHUNK_SIZE]
                placeholders = ",".join("?" for _ in chunk)
                self._conn.execute(
                    f"UPDATE staff_case_messages SET attachment_id = NULL WHERE attachment_id IN ({placeholders})",
                    chunk,
                )
                self._conn.execute(
                    f"UPDATE outbound_replies SET attachment_id = NULL WHERE attachment_id IN ({placeholders})",
                    chunk,
                )
                self._conn.execute(
                    f"DELETE FROM media_attachments WHERE attachment_id IN ({placeholders})",
                    chunk,
                )

            expired_seqs = []
            if self.retention_seconds > 0:
                expired_seqs = [
                    int(row["seq"])
                    for row in self._conn.execute(
                        """
                        SELECT ie.seq
                        FROM inbound_events AS ie
                        WHERE ie.expires_at_epoch IS NOT NULL
                          AND ie.expires_at_epoch <= ?
                          AND NOT EXISTS (
                              SELECT 1 FROM media_attachments AS ma WHERE ma.event_seq = ie.seq
                          )
                          AND NOT EXISTS (
                              SELECT 1
                              FROM batch_messages AS bm
                              JOIN merge_batches AS mb ON mb.batch_id = bm.batch_id
                              WHERE bm.event_seq = ie.seq
                                AND mb.status IN ('open', 'processing', 'queued')
                          )
                          AND NOT EXISTS (
                              SELECT 1
                              FROM merge_batches AS mb
                              WHERE mb.batch_id = ie.batch_id
                                AND mb.status IN ('open', 'processing', 'queued')
                          )
                        """,
                        (now_val,),
                    )
                ]
            if expired_seqs:
                has_preset_drafts = self._conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'preset_drafts'"
                ).fetchone() is not None
            deleted_total = 0
            for start in range(0, len(expired_seqs), _PURGE_CHUNK_SIZE):
                chunk = expired_seqs[start : start + _PURGE_CHUNK_SIZE]
                placeholders = ",".join("?" for _ in chunk)
                ignored_batches = {
                    int(row["batch_id"])
                    for row in self._conn.execute(
                        f"""
                        SELECT DISTINCT COALESCE(ie.batch_id, bm.batch_id) AS batch_id
                        FROM inbound_events AS ie
                        LEFT JOIN batch_messages AS bm ON bm.event_seq = ie.seq
                        WHERE ie.seq IN ({placeholders})
                          AND ie.ignored_at_epoch IS NOT NULL
                          AND COALESCE(ie.batch_id, bm.batch_id) IS NOT NULL
                        """,
                        chunk,
                    ).fetchall()
                }
                for batch_id in ignored_batches:
                    retained_texts = self._conn.execute(
                        """
                        SELECT bm.text_content
                        FROM batch_messages AS bm
                        JOIN inbound_events AS ie ON ie.seq = bm.event_seq
                        WHERE bm.batch_id = ? AND ie.ignored_at_epoch IS NULL
                        ORDER BY bm.received_at_epoch, bm.event_seq
                        """,
                        (batch_id,),
                    ).fetchall()
                    merged_text = "\n".join(
                        str(row["text_content"])
                        for row in retained_texts
                        if str(row["text_content"] or "").strip()
                    )
                    self._conn.execute(
                        "UPDATE merge_batches SET merged_text = ? WHERE batch_id = ?",
                        (merged_text, batch_id),
                    )
                if has_preset_drafts:
                    self._conn.execute(
                        f"""
                        UPDATE preset_drafts SET source_question = ''
                        WHERE source_event_seq IN (
                            SELECT seq FROM inbound_events
                            WHERE seq IN ({placeholders}) AND ignored_at_epoch IS NOT NULL
                        )
                        """,
                        chunk,
                    )
                self._conn.execute(
                    f"DELETE FROM batch_messages WHERE event_seq IN ({placeholders})",
                    chunk,
                )
                self._conn.execute(
                    f"UPDATE staff_case_messages SET event_seq = NULL WHERE event_seq IN ({placeholders})",
                    chunk,
                )
                cursor = self._conn.execute(
                    f"DELETE FROM inbound_events WHERE seq IN ({placeholders})",
                    chunk,
                )
                deleted_total += int(cursor.rowcount)
        if failure is not None:
            raise failure
        return deleted_total

    def _clear_legacy_clarifications_locked(self) -> None:
        # Old rows can reference merge_batches even though restores no longer import them.
        if self._conn.execute(
            "SELECT 1 FROM main.sqlite_master WHERE type = 'table' AND name = 'clarification_states'"
        ).fetchone():
            self._conn.execute("DELETE FROM main.clarification_states")

    def _history_table_counts_locked(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for table in OPERATIONAL_HISTORY_TABLES:
            row = self._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
            counts[table] = int(row[0]) if row is not None else 0
        return counts

    def history_table_counts(self) -> dict[str, int]:
        """Return current row counts for all operational conversation & triage history tables."""
        with self._lock:
            return self._history_table_counts_locked()

    def _write_next_maintenance_epoch_locked(self) -> int:
        row = self._conn.execute(
            """
            INSERT INTO schema_meta(key, value) VALUES ('maintenance_epoch', '1')
            ON CONFLICT(key) DO UPDATE SET value = CAST(schema_meta.value AS INTEGER) + 1
            RETURNING value
            """
        ).fetchone()
        return int(row[0])

    def history_clear_cleanup_epoch(self) -> int | None:
        """Return the committed clear generation with isolated files awaiting cleanup."""
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'history_clear_cleanup_epoch'"
            ).fetchone()
            return int(row[0]) if row is not None else None

    def clear_operational_history(self) -> dict[str, int]:
        """Clear operational history; isolated cleanup failures remain safely retryable."""
        counts, _, _ = self._clear_operational_history(None)
        return counts

    def clear_operational_history_with_relay(
        self, relay_store: object | None,
    ) -> tuple[dict[str, int], int, int | None]:
        """Stage the relay log and media before deleting history in one SQLite transaction."""
        return self._clear_operational_history(relay_store)

    def _clear_operational_history(
        self, relay_store: object | None,
    ) -> tuple[dict[str, int], int, int | None]:
        history_guard = getattr(relay_store, "history_guard", None)
        guard = history_guard() if callable(history_guard) else nullcontext()
        with guard, self._lock:
            pending_row = self._conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'history_clear_cleanup_epoch'"
            ).fetchone()
            if pending_row is not None:
                raise HistoryClearCleanupPending(int(pending_row[0]))

            next_epoch = self._maintenance_epoch + 1
            media_stage_attempted = False
            media_staged = False
            relay_stage_attempted = False
            relay_staged = False
            relay_cleared = 0
            try:
                if self.media_store is not None:
                    media_stage_attempted = True
                    self.media_store.stage_history_clear(
                        next_epoch, keep=self._shared_feedback_media_names_locked(),
                    )
                    media_staged = self.media_store.has_staged_history_clear(next_epoch)
                if relay_store is not None:
                    relay_methods = (
                        "stage_history_clear", "has_staged_history_clear", "restore_history_clear",
                        "commit_history_clear", "cleanup_staged_history_clear",
                    )
                    if not all(callable(getattr(relay_store, name, None)) for name in relay_methods):
                        raise RuntimeError("relay_history_clear_not_recoverable")
                    relay_stage_attempted = True
                    relay_cleared = int(relay_store.stage_history_clear(next_epoch) or 0)
                    relay_staged = bool(relay_store.has_staged_history_clear(next_epoch))

                with self._conn:
                    counts = self._history_table_counts_locked()
                    self._clear_legacy_clarifications_locked()
                    for table in OPERATIONAL_HISTORY_TABLES:
                        self._conn.execute(f"DELETE FROM {table}")
                    committed_epoch = self._write_next_maintenance_epoch_locked()
                    if committed_epoch != next_epoch:
                        raise RuntimeError("history_clear_epoch_changed")
                    if media_staged or relay_staged:
                        self._conn.execute(
                            "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('history_clear_cleanup_epoch', ?)",
                            (str(committed_epoch),),
                        )
            except BaseException:
                try:
                    if relay_stage_attempted:
                        relay_store.restore_history_clear(next_epoch)
                    if media_stage_attempted and self.media_store is not None:
                        self.media_store.restore_history_clear(next_epoch)
                except Exception as exc:
                    log_warning(
                        "storage", "history.clear_rollback_failed",
                        "历史清空未提交，暂存文件恢复失败",
                        detail={"epoch": next_epoch, "errno": getattr(exc, "errno", None)}, store=self,
                    )
                    raise RuntimeError("history_clear_rollback_failed") from exc
                raise

            self._maintenance_epoch = next_epoch
            pending_epoch = next_epoch if media_staged or relay_staged else None
            if pending_epoch is not None and self._finish_history_clear_locked(pending_epoch, relay_store):
                pending_epoch = None
            return counts, relay_cleared, pending_epoch

    def _finish_history_clear_locked(self, epoch: int, relay_store: object | None) -> bool:
        try:
            if relay_store is not None:
                relay_store.commit_history_clear(epoch)
                relay_store.cleanup_staged_history_clear(epoch)
            if self.media_store is not None:
                self.media_store.cleanup_staged_history_clear(epoch)
            with self._conn:
                self._conn.execute(
                    "DELETE FROM schema_meta WHERE key = 'history_clear_cleanup_epoch' AND value = ?",
                    (str(epoch),),
                )
            return True
        except Exception as exc:
            log_warning(
                "storage", "history.clear_cleanup_pending",
                "历史已清空，旧图片或中继日志仍隔离等待重试",
                detail={"epoch": epoch, "reason": type(exc).__name__}, store=self,
            )
            return False

    def retry_history_clear_cleanup(self, epoch: int, relay_store: object | None = None) -> bool | None:
        """Clean only an explicitly matching committed generation; return None for stale retries."""
        history_guard = getattr(relay_store, "history_guard", None)
        guard = history_guard() if callable(history_guard) else nullcontext()
        with guard, self._lock:
            row = self._conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'history_clear_cleanup_epoch'"
            ).fetchone()
            if row is None or str(row[0]) != str(epoch):
                return None
            if self._finish_history_clear_locked(epoch, relay_store):
                return True
            return False

    def _check_backup_size_locked(self, max_bytes: int) -> None:
        pages = self._conn.execute("PRAGMA page_count").fetchone()[0]
        page_size = self._conn.execute("PRAGMA page_size").fetchone()[0]
        if pages * page_size > max_bytes:
            raise ValueError("backup_too_large")

    def export_download_history(self, target: Path, *, max_bytes: int) -> dict[str, int]:
        """Copy only restorable data into a fresh file, including no unused source pages."""
        with self._lock:
            self._check_backup_size_locked(max_bytes)
            target.touch(mode=0o600, exist_ok=False)
            self._conn.execute("ATTACH DATABASE ? AS download", (str(target),))
            try:
                with self._conn:
                    self._conn.execute("BEGIN")
                    counts = self._history_table_counts_locked()
                    for table in OPERATIONAL_HISTORY_TABLES + RESTORABLE_CONFIG_TABLES:
                        columns = "*"
                        if table == "triage_runs":
                            columns = ", ".join(
                                '"' + row["name"].replace('"', '""') + '"'
                                for row in self._conn.execute("PRAGMA main.table_info(triage_runs)")
                                if row["name"] != "consumed_clarify_id"
                            )
                        self._conn.execute(
                            f'CREATE TABLE download."{table}" AS SELECT {columns} FROM main."{table}"'
                        )
                    self._conn.execute(
                        "CREATE TABLE download.schema_meta AS SELECT key, value FROM main.schema_meta "
                        "WHERE key IN ('schema_version', 'announcement_publish_seq')"
                    )
                return counts
            finally:
                self._conn.execute("DETACH DATABASE download")

    def export_sqlite_backup(self, dest_path: str | Path, *, max_bytes: int | None = None) -> dict[str, int]:
        """Write a WAL-safe snapshot, rejecting oversized downloads before copying."""
        target = Path(dest_path)
        with self._lock:
            if max_bytes is not None:
                self._check_backup_size_locked(max_bytes)
            counts = self._history_table_counts_locked()
            dst = sqlite3.connect(str(target))
            try:
                self._conn.backup(dst)
            finally:
                dst.close()
            try:
                os.chmod(target, 0o600)
            except OSError:
                pass
            return counts

    def restore_from_sqlite(
        self,
        source_path: str | Path,
        *,
        include_config: bool = False,
        media_files: Mapping[str, bytes] | None = None,
        sync_media: bool = False,
        media_stats: dict[str, int] | None = None,
        preserve_pending_work: bool = False,
        defer_media_cleanup: bool = False,
    ) -> dict[str, int]:
        """Validate and atomically restore operational history (and optional config/media) from a SQLite backup."""
        src_file = Path(source_path)
        if not src_file.is_file():
            raise ValueError("backup_file_missing")
        with src_file.open("rb") as fh:
            header = fh.read(len(_SQLITE_HEADER_MAGIC))
        if header != _SQLITE_HEADER_MAGIC:
            raise ValueError("invalid_sqlite_header")

        staged_restore_dir: Path | None = None
        src_conn = sqlite3.connect(str(src_file))
        try:
            src_conn.row_factory = sqlite3.Row
            src_conn.execute("PRAGMA query_only = ON;")
            qc = src_conn.execute("PRAGMA quick_check;").fetchone()
            if qc is None or str(qc[0]).strip().lower() != "ok":
                raise ValueError("corrupt_sqlite_backup")

            src_tables = {
                str(r[0])
                for r in src_conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            if not _REQUIRED_BACKUP_TABLES.issubset(src_tables):
                raise ValueError("invalid_backup_schema")
            for table, required_columns in _REQUIRED_BACKUP_COLUMNS.items():
                source_columns = {
                    str(row["name"])
                    for row in src_conn.execute(f'PRAGMA table_info("{table}")').fetchall()
                }
                if not required_columns.issubset(source_columns):
                    raise ValueError("invalid_backup_schema")

            src_announcement_publish_seq = 0
            if "schema_meta" in src_tables:
                ver_row = src_conn.execute(
                    "SELECT value FROM schema_meta WHERE key = 'schema_version'"
                ).fetchone()
                if ver_row is not None:
                    try:
                        src_ver = int(str(ver_row[0]).strip())
                    except ValueError as exc:
                        raise ValueError("invalid_backup_schema_version") from exc
                    if src_ver > SCHEMA_VERSION:
                        raise ValueError("unsupported_future_schema_version")
                if include_config:
                    src_ann_row = src_conn.execute(
                        "SELECT value FROM schema_meta WHERE key = 'announcement_publish_seq'"
                    ).fetchone()
                    if src_ann_row is not None:
                        try:
                            src_announcement_publish_seq = max(0, int(str(src_ann_row[0]).strip()))
                        except ValueError:
                            src_announcement_publish_seq = 0

            # Pending inbound work cascades away with live history and must not be imported.
            delete_order: list[str] = list(OPERATIONAL_HISTORY_TABLES)
            insert_order: list[str] = list(reversed(OPERATIONAL_HISTORY_TABLES))
            if include_config:
                delete_order.extend(RESTORABLE_CONFIG_TABLES)
                insert_order.extend(reversed(RESTORABLE_CONFIG_TABLES))

            should_sync_media = bool(sync_media or media_files is not None)
            restored_counts: dict[str, int] = {tbl: 0 for tbl in insert_order}
            media_restored = 0
            media_expired = 0
            media_pending = 0
            pending_expired = 0
            restored_media_names: dict[str, str] = {}
            with self._lock:
                live_media_names = (
                    {name.strip() for name in self.list_retained_media_storage_names()}
                    | self._shared_feedback_media_names_locked()
                    if self.media_store is not None and media_files
                    else set()
                )
                with self._conn:
                    prev_announcement_publish_seq = (
                        self._current_announcement_publish_seq_locked() if include_config else 0
                    )
                    prev_seq: dict[str, int] = {}
                    seq_exists = self._conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sqlite_sequence'"
                    ).fetchone()
                    if seq_exists is not None:
                        for srow in self._conn.execute("SELECT name, seq FROM sqlite_sequence").fetchall():
                            prev_seq[str(srow["name"])] = int(srow["seq"])

                    self._clear_legacy_clarifications_locked()
                    for tbl in delete_order:
                        self._conn.execute(f'DELETE FROM "{tbl}"')

                    for tbl in insert_order:
                        if tbl not in src_tables:
                            continue
                        main_cols = [
                            str(r["name"])
                            for r in self._conn.execute(f'PRAGMA table_info("{tbl}")').fetchall()
                        ]
                        src_cols = {
                            str(r["name"])
                            for r in src_conn.execute(f'PRAGMA table_info("{tbl}")').fetchall()
                        }
                        common_cols = [c for c in main_cols if c in src_cols]
                        if tbl == "triage_runs" and "consumed_clarify_id" in common_cols:
                            common_cols.remove("consumed_clarify_id")
                        if not common_cols:
                            continue
                        col_sql = ", ".join(f'"{c}"' for c in common_cols)
                        placeholders = ", ".join("?" for _ in common_cols)
                        select_cur = src_conn.execute(f'SELECT {col_sql} FROM "{tbl}"')
                        insert_sql = f'INSERT INTO "{tbl}" ({col_sql}) VALUES ({placeholders})'
                        tbl_count = 0
                        while True:
                            batch = select_cur.fetchmany(_PURGE_CHUNK_SIZE)
                            if not batch:
                                break
                            self._conn.executemany(insert_sql, [tuple(row) for row in batch])
                            tbl_count += len(batch)
                        restored_counts[tbl] = tbl_count

                    self._normalize_stored_case_kinds()
                    self._apply_history_retention()
                    self._backfill_daily_inbound_stats()
                    restored_counts["daily_inbound_stats"] = self._conn.execute(
                        "SELECT COUNT(*) FROM daily_inbound_stats"
                    ).fetchone()[0]

                    if preserve_pending_work and "pending_inbound_work" in src_tables:
                        pending_cursor = src_conn.execute(
                            "SELECT event_seq, reply_kind, reply_ref_id, attachment_id FROM pending_inbound_work"
                        )
                        while True:
                            pending_rows = pending_cursor.fetchmany(_PURGE_CHUNK_SIZE)
                            if not pending_rows:
                                break
                            self._conn.executemany(
                                "INSERT INTO pending_inbound_work(event_seq, reply_kind, reply_ref_id, attachment_id) "
                                "VALUES (?, ?, ?, ?)",
                                [tuple(row) for row in pending_rows],
                            )

                    if not preserve_pending_work:
                        # Pending replies belong to pre-restore work; sending delivery has unknown outcome.
                        self._conn.execute(
                            "UPDATE outbound_replies SET status = 'cancelled', errmsg = 'restored_from_backup' "
                            "WHERE status = 'pending'"
                        )
                        self._conn.execute(
                            "UPDATE outbound_replies SET status = 'unknown', errmsg = 'delivery_unconfirmed' "
                            "WHERE status = 'sending'"
                        )

                        # Neutralize active batches and pending downloads in ordinary restores.
                        self._conn.execute(
                            """
                            UPDATE merge_batches
                            SET status = 'flushed',
                                route_stage = CASE
                                    WHEN route_stage IN ('', 'pending', 'ready_for_triage') THEN 'restored_from_backup'
                                    ELSE route_stage
                                END
                            WHERE status IN ('open', 'processing', 'queued')
                            """
                        )
                        self._conn.execute(
                            """
                            UPDATE merge_batches
                            SET route_stage = 'restored_from_backup'
                            WHERE status = 'flushed'
                              AND route_stage = 'ready_for_triage'
                              AND staff_case_id IS NULL
                              AND NOT EXISTS (
                                  SELECT 1 FROM triage_runs AS tr
                                  WHERE tr.batch_id = merge_batches.batch_id
                              )
                            """
                        )

                        pending_cursor = self._conn.execute(
                            """
                            UPDATE media_attachments
                            SET fetch_status = 'expired',
                                storage_name = '',
                                fetch_error = 'not_in_backup'
                            WHERE fetch_status = 'pending'
                            """
                        )
                        pending_expired = max(0, int(pending_cursor.rowcount or 0))

                    # Keep AUTOINCREMENT sequences monotonic so active browser cursors never stall.
                    if prev_seq:
                        for tbl, old_seq in prev_seq.items():
                            if tbl not in restored_counts or old_seq <= 0:
                                continue
                            cur_row = self._conn.execute(
                                "SELECT seq FROM sqlite_sequence WHERE name = ?",
                                (tbl,),
                            ).fetchone()
                            if cur_row is None:
                                self._conn.execute(
                                    "INSERT INTO sqlite_sequence(name, seq) VALUES (?, ?)",
                                    (tbl, old_seq),
                                )
                            elif int(cur_row["seq"]) < old_seq:
                                self._conn.execute(
                                    "UPDATE sqlite_sequence SET seq = ? WHERE name = ?",
                                    (old_seq, tbl),
                                )
                    if include_config:
                        restored_ann_row = self._conn.execute(
                            "SELECT COALESCE(MAX(publish_seq), 0) AS max_seq FROM announcements"
                        ).fetchone()
                        restored_max_publish_seq = (
                            int(restored_ann_row["max_seq"]) if restored_ann_row is not None else 0
                        )
                        target_publish_seq = max(
                            prev_announcement_publish_seq,
                            restored_max_publish_seq,
                            src_announcement_publish_seq,
                        )
                        if target_publish_seq > 0:
                            self._conn.execute(
                                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES('announcement_publish_seq', ?)",
                                (str(target_publish_seq),),
                            )

                    if should_sync_media:
                        if self.media_store is not None and media_files:
                            restored_media_names, staged_restore_dir = self.media_store.stage_restore_files(
                                media_files, live_media_names,
                            )
                            media_restored = len(restored_media_names)
                        ready_expired = self._reconcile_media_attachments_with_files_locked(
                            restored_media_names,
                            reason="not_in_backup",
                            restored_names=restored_media_names,
                        )
                        media_expired = pending_expired + ready_expired
                    else:
                        media_expired = pending_expired
                    next_epoch = self._write_next_maintenance_epoch_locked()
                    if preserve_pending_work:
                        self._conn.execute(
                            "UPDATE outbound_replies SET outbox_epoch = ? WHERE status = 'pending'",
                            (next_epoch,),
                        )

                self._maintenance_epoch = next_epoch
                if should_sync_media and self.media_store is not None:
                    committed_media_names = set(self.list_retained_media_storage_names())
                    cleanup_media_names = committed_media_names | self._shared_feedback_media_names_locked()
                    if staged_restore_dir is not None:
                        try:
                            self.media_store.publish_staged_restore_files(
                                staged_restore_dir, committed_media_names,
                            )
                            staged_restore_dir = None
                        except OSError as exc:
                            media_pending = self.media_store.count_staged_restore_files(
                                staged_restore_dir, committed_media_names,
                            )
                            log_warning(
                                "storage", "history.restore_media_publish_failed",
                                "备份已恢复，图片仍在内部暂存并可读取，将在下次启动重试",
                                detail={"errno": exc.errno, "pending": media_pending}, store=self,
                            )
                    media_restored = max(0, media_restored - media_pending)
                    if not defer_media_cleanup:
                        try:
                            self.media_store.clear_all_files(keep=cleanup_media_names)
                        except OSError as exc:
                            log_warning(
                                "storage", "history.restore_media_cleanup_failed",
                                "备份已恢复，但旧图片文件清理失败",
                                detail={"errno": exc.errno}, store=self,
                            )
                if media_stats is not None:
                    media_stats["media_restored"] = media_restored
                    media_stats["media_expired"] = media_expired
                    if media_pending:
                        media_stats["media_pending"] = media_pending
                    else:
                        media_stats.pop("media_pending", None)
            return restored_counts
        except BaseException as exc:
            if staged_restore_dir is not None and self.media_store is not None:
                try:
                    with self._lock:
                        if self._conn.in_transaction:
                            self._conn.rollback()
                        current_media_names = set(self.list_retained_media_storage_names())
                    self.media_store.publish_staged_restore_files(
                        staged_restore_dir, current_media_names,
                    )
                except OSError as cleanup_error:
                    log_warning(
                        "storage", "history.restore_media_rollback_failed",
                        "数据库恢复失败，图片暂存清理失败，将在下次启动重试",
                        detail={"errno": cleanup_error.errno}, store=self,
                    )
            if isinstance(exc, sqlite3.DatabaseError):
                raise ValueError("corrupt_sqlite_backup") from exc
            raise
        finally:
            src_conn.close()

    def cleanup_restored_media(self, *, retry_staged: bool = True) -> None:
        """Remove unreferenced files after restore commits; optionally retry owned stages."""
        if self.media_store is None:
            return
        with self._lock:
            keep = set(self.list_retained_media_storage_names()) | self._shared_feedback_media_names_locked()
            if retry_staged:
                try:
                    self.media_store.recover_staged_restore_files(keep)
                except OSError as exc:
                    log_warning(
                        "storage", "history.restore_media_recovery_failed",
                        "恢复图片暂存清理失败，将在下次启动重试",
                        detail={"errno": exc.errno}, store=self,
                    )
            try:
                self.media_store.clear_all_files(keep=keep)
            except OSError as exc:
                log_warning(
                    "storage", "history.restore_media_cleanup_failed",
                    "备份已恢复，但旧图片文件清理失败",
                    detail={"errno": exc.errno}, store=self,
                )

    def export_feedbacks(
        self,
        *,
        limit: int = DEFAULT_FEEDBACK_EXPORT_LIMIT,
        include_notes: bool = True,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Export sanitized reader feedbacks (strictly omitting reader_id and account_id)."""
        bounded = max(1, min(int(limit), DEFAULT_FEEDBACK_EXPORT_LIMIT))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT feedback_id, created_at_epoch, created_at_utc, content, status,
                       CASE WHEN ? THEN staff_note ELSE '' END AS staff_note
                FROM feedback_records
                ORDER BY feedback_id DESC
                LIMIT ?
                """,
                (include_notes, bounded + 1),
            ).fetchall()
            truncated = len(rows) > bounded
            if truncated:
                rows = rows[:bounded]
            items = [
                {
                    "feedback_id": int(row["feedback_id"]),
                    "created_at_utc": str(row["created_at_utc"] or ""),
                    "created_at_utc8": _epoch_to_utc8(float(row["created_at_epoch"])).strftime(
                        "%Y-%m-%d %H:%M:%S"
                    ),
                    "content": str(row["content"] or ""),
                    "status": str(row["status"] or "recorded"),
                    "staff_note": str(row["staff_note"] or ""),
                }
                for row in rows
            ]
            return items, truncated

    def _audit_reply_text(self, row: sqlite3.Row, feedback_id: int | None) -> str:
        text = str(row["reply_preview"] or "")
        # Older runs kept only the first 160 characters. Never guess between different replies.
        if len(text) != 160:
            return text
        kinds = _FLOW_STAGE_PREFERRED_TRIGGER_KINDS.get(row["stage_path"])
        if not kinds:
            return text
        if kinds == ("feedback",):
            ref_id = feedback_id
        elif kinds[0] in _AUTO_REPLY_CASE_TRIGGER_KINDS:
            ref_id = row["staff_case_id"]
        else:
            ref_id = row["batch_id"]
        if ref_id is None:
            return text
        matches = self._conn.execute(
            f"""
            SELECT DISTINCT content FROM outbound_replies
            WHERE trigger_kind IN ({','.join('?' for _ in kinds)}) AND trigger_ref_id = ?
              AND account_id = ? AND reader_id = ? AND created_at_epoch >= ?
              AND msg_type = 'text' AND substr(content, 1, 160) = ?
            LIMIT 2
            """,
            (*kinds, ref_id, row["account_id"], row["reader_id"], row["created_at_epoch"], text),
        ).fetchall()
        return matches[0]["content"] if len(matches) == 1 else text

    def dashboard_admin_analytics(
        self, *, now_epoch: float | None = None, include_triage_content: bool = False
    ) -> dict[str, Any]:
        """Return UTC+8 operational analytics for the admin dashboard without exposing reader content or OpenIDs."""
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            now_dt = _epoch_to_utc8(now_val)
            today_start_dt = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
            today_start_epoch = today_start_dt.timestamp()
            tomorrow_start_epoch = (today_start_dt + timedelta(days=1)).timestamp()

            day_dts = [today_start_dt - timedelta(days=offset) for offset in range(6, -1, -1)]
            day0_dt = day_dts[0]
            day0_epoch = day0_dt.timestamp()
            prior_7d_start_dt = day0_dt - timedelta(days=7)
            day_keys = [dt.strftime("%Y-%m-%d") for dt in day_dts]
            prior_start_day = prior_7d_start_dt.strftime("%Y-%m-%d")
            prior_end_day = (day0_dt - timedelta(days=1)).strftime("%Y-%m-%d")

            day_counts: dict[str, int] = {dk: 0 for dk in day_keys}
            hour_counts: dict[int, int] = {}
            filter_counts: dict[str, int] = {
                "question": 0,
                "feedback": 0,
                "greeting": 0,
                "invalid": 0,
                "unsupported": 0,
                "emergency": 0,
                "human_request": 0,
                "gray_enroll": 0,
            }
            total_non_gray = 0
            menu_events_7d = 0
            menu_events_today = 0
            consultation_batches_7d: set[int] = set()
            consultation_batches_today: set[int] = set()
            single_consultations_7d = 0
            single_consultations_today = 0
            consultation_start_epoch = (
                max(day0_epoch, now_val - self.retention_seconds) if self.retention_seconds > 0 else day0_epoch
            )

            for row in self._conn.execute(
                """
                SELECT ie.received_at_epoch, ie.filter_category, ie.msg_type, ie.event,
                       ie.reader_id <> '' AS has_reader, ie.expires_at_epoch, mb.batch_id
                FROM inbound_events AS ie
                LEFT JOIN merge_batches AS mb ON mb.batch_id = ie.batch_id
                    AND mb.account_id = ie.account_id AND mb.reader_id = ie.reader_id
                WHERE ie.received_at_epoch >= ? AND ie.received_at_epoch < ?
                """,
                (day0_epoch, tomorrow_start_epoch),
            ):
                rec_epoch = float(row["received_at_epoch"])
                msg_type = str(row["msg_type"] or "").strip().lower()
                event_name = str(row["event"] or "").strip()
                is_today = today_start_epoch <= rec_epoch < tomorrow_start_epoch
                if msg_type == "event" or event_name:
                    menu_events_7d += 1
                    if is_today:
                        menu_events_today += 1
                    continue
                # Unlike historical raw totals, group counts use only retained inbox messages.
                if (
                    row["has_reader"] and rec_epoch >= consultation_start_epoch
                    and (row["expires_at_epoch"] is None or row["expires_at_epoch"] > now_val)
                ):
                    batch_id = row["batch_id"]
                    if batch_id is None:
                        single_consultations_7d += 1
                        if is_today:
                            single_consultations_today += 1
                    else:
                        consultation_batches_7d.add(batch_id)
                        if is_today:
                            consultation_batches_today.add(batch_id)
                rec_dt = _epoch_to_utc8(rec_epoch)
                day_key = rec_dt.strftime("%Y-%m-%d")
                if day_key in day_counts:
                    day_counts[day_key] += 1
                if is_today:
                    hour_counts[rec_dt.hour] = hour_counts.get(rec_dt.hour, 0) + 1
                cat = str(row["filter_category"])
                if cat in filter_counts:
                    filter_counts[cat] += 1
                if cat != "gray_enroll":
                    total_non_gray += 1

            stats_by_day: dict[str, int] = {
                str(srow["day_utc8"]): int(srow["total_count"])
                for srow in self._conn.execute(
                    "SELECT day_utc8, total_count FROM daily_inbound_stats"
                ).fetchall()
            }
            for dk in day_counts:
                if dk in stats_by_day:
                    day_counts[dk] = max(day_counts[dk], stats_by_day[dk])

            daily_inbound = [
                {
                    "date": dt.strftime("%Y-%m-%d"),
                    "label": f"{dt.day:02d}{_WEEKDAY_ZH[dt.weekday()]}",
                    "count": day_counts[dt.strftime("%Y-%m-%d")],
                }
                for dt in day_dts
            ]
            inbound_7d_total = sum(item["count"] for item in daily_inbound)
            inbound_7d_avg = round(inbound_7d_total / 7.0, 1)
            inbound_today_total = daily_inbound[-1]["count"]

            # Reconcile the two comparison windows without loading the entire message history.
            for row in self._conn.execute(
                """
                SELECT date(CAST(received_at_epoch AS INTEGER), 'unixepoch', '+8 hours') AS day, COUNT(*) AS cnt
                FROM inbound_events
                WHERE received_at_epoch >= ? AND received_at_epoch < ?
                  AND LOWER(msg_type) <> 'event' AND event = ''
                GROUP BY 1
                """,
                (prior_7d_start_dt.timestamp(), day0_epoch),
            ):
                stats_by_day[row["day"]] = max(stats_by_day.get(row["day"], 0), row["cnt"])
            stats_by_day.update(day_counts)
            inbound_all_total = sum(stats_by_day.values())
            prior_7d_total = sum(
                count for day, count in stats_by_day.items() if prior_start_day <= day <= prior_end_day
            )
            inbound_delta_pct = (
                round((inbound_7d_total - prior_7d_total) / prior_7d_total * 100.0, 1)
                if prior_7d_total > 0
                else None
            )

            active_hours = [h for h, cnt in hour_counts.items() if cnt > 0]
            cur_hour = now_dt.hour
            start_h = min(8, min(active_hours)) if active_hours else 8
            end_h = max(16, cur_hour, max(active_hours)) if active_hours else max(16, cur_hour)
            start_h = max(0, min(23, start_h))
            end_h = max(start_h, min(23, end_h))
            hourly_inbound_today = [
                {"hour": h, "label": f"{h:02d}", "count": hour_counts.get(h, 0)}
                for h in range(start_h, end_h + 1)
            ]
            hourly_range_label = f"{start_h:02d}–{end_h:02d}h"

            reply_statuses = {"sent", "shadow", "failed", "pending", "sending", "unknown", "cancelled"}
            replies_today = {"sent": 0, "shadow": 0, "failed": 0, "total": 0}
            for row in self._conn.execute(
                """
                SELECT status, COUNT(*) AS cnt
                FROM outbound_replies
                WHERE created_at_epoch >= ? AND created_at_epoch < ?
                GROUP BY status
                """,
                (today_start_epoch, tomorrow_start_epoch),
            ).fetchall():
                cnt = int(row["cnt"])
                status = str(row["status"])
                replies_today["total"] += cnt
                if status in reply_statuses:
                    replies_today[status] = cnt

            replies_all = {"sent": 0, "shadow": 0, "failed": 0, "total": 0}
            for row in self._conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM outbound_replies GROUP BY status"
            ).fetchall():
                cnt = int(row["cnt"])
                status = str(row["status"])
                replies_all["total"] += cnt
                if status in reply_statuses:
                    replies_all[status] = cnt

            filter_7d = {**filter_counts, "total_non_gray": total_non_gray}

            routing_7d: dict[str, Any] = {
                "tier1_preset": 0,
                "tier2_rag": 0,
                "clarify": 0,
                "staff_fallback": 0,
                "other": 0,
            }
            # Campus follow-ups can attach to a case without creating a triage run.
            for row in self._conn.execute(
                """
                SELECT stage_path, COUNT(*) AS cnt
                FROM triage_runs AS tr
                JOIN merge_batches AS mb ON mb.batch_id = tr.batch_id AND mb.generation = tr.generation
                WHERE tr.created_at_epoch >= ? AND tr.created_at_epoch < ?
                GROUP BY stage_path
                UNION ALL
                SELECT 'campus_followup',
                       COUNT(DISTINCT scm.batch_id)
                       + COUNT(DISTINCT ie.seq) FILTER (WHERE scm.batch_id IS NULL)
                FROM staff_case_messages AS scm
                JOIN inbound_events AS ie ON ie.seq = scm.event_seq
                WHERE scm.created_at_epoch >= ? AND scm.created_at_epoch < ?
                  AND scm.sender_role = 'reader' AND ie.filter_reason = 'campus_followup'
                  AND NOT EXISTS (
                      SELECT 1 FROM triage_runs AS tr
                      WHERE tr.batch_id = scm.batch_id
                        AND tr.stage_path IN ('campus_followup', 'staff_case_appended')
                  )
                """,
                (day0_epoch, tomorrow_start_epoch, day0_epoch, tomorrow_start_epoch),
            ).fetchall():
                stage_path = str(row["stage_path"])
                cnt = int(row["cnt"])
                if stage_path in _ROUTING_TIER1_PRESET:
                    routing_7d["tier1_preset"] += cnt
                elif stage_path in _ROUTING_TIER2_RAG:
                    routing_7d["tier2_rag"] += cnt
                elif stage_path in _ROUTING_CLARIFY:
                    routing_7d["clarify"] += cnt
                elif stage_path == "decision_unknown_fallback":
                    routing_7d["auto_template"] = cnt
                elif stage_path in _ROUTING_STAFF_FALLBACK:
                    routing_7d["staff_fallback"] += cnt
                else:
                    routing_7d["other"] += cnt
            routing_total = sum(routing_7d.values())
            routing_7d["total"] = routing_total
            routing_7d["auto_rate_pct"] = (
                round((routing_total - routing_7d["staff_fallback"]) / routing_total * 100.0, 1)
                if routing_total > 0
                else None
            )

            batch_counts = {"open": 0, "processing": 0, "queued": 0, "flushed": 0}
            for row in self._conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM merge_batches GROUP BY status"
            ).fetchall():
                status = str(row["status"])
                if status in batch_counts:
                    batch_counts[status] = int(row["cnt"])
            batches = {
                **batch_counts,
                "active_total": (
                    batch_counts["open"] + batch_counts["processing"] + batch_counts["queued"]
                ),
            }

            open_emergency_count = 0
            open_todo_count = 0
            for row in self._conn.execute(
                """
                SELECT case_kind, COUNT(*) AS cnt
                FROM staff_cases
                WHERE status = 'open'
                GROUP BY case_kind
                """
            ).fetchall():
                if str(row["case_kind"]) == "emergency":
                    open_emergency_count += int(row["cnt"])
                else:
                    open_todo_count += int(row["cnt"])
            open_cases = {
                "total": open_emergency_count + open_todo_count,
                "emergency": open_emergency_count,
                "staff_todo": open_todo_count,
            }

            alert_candidates: list[tuple[float, int, dict[str, str]]] = []
            for row in self._conn.execute(
                """
                SELECT reply_id, status, errcode, created_at_epoch, created_at_utc
                FROM outbound_replies
                WHERE status IN ('failed', 'unknown')
                ORDER BY created_at_epoch DESC, reply_id DESC
                LIMIT 5
                """
            ).fetchall():
                ep = float(row["created_at_epoch"])
                errcode = row["errcode"]
                err_suffix = f" ({int(errcode)})" if errcode else ""
                unconfirmed = row["status"] == "unknown"
                alert_candidates.append(
                    (
                        ep,
                        int(row["reply_id"]),
                        {
                            "time_hm": _epoch_to_utc8(ep).strftime("%H:%M"),
                            "time_iso": str(row["created_at_utc"]),
                            "kind": "reply_unknown" if unconfirmed else "reply_failed",
                            "badge": "发送结果未确认" if unconfirmed else "发信失败",
                            "severity": "ochre" if unconfirmed else "urgent",
                            "text": "请先核对微信端是否已发出" if unconfirmed else f"微信客服接口请求失败{err_suffix}",
                        },
                    )
                )
            for row in self._conn.execute(
                """
                SELECT sc.case_id, sc.created_at_epoch, sc.created_at_utc,
                       EXISTS (
                           SELECT 1 FROM outbound_replies AS o
                           WHERE o.trigger_kind = 'emergency' AND o.trigger_ref_id = sc.case_id
                             AND o.account_id = sc.account_id AND o.reader_id = sc.reader_id
                             AND o.status = 'sent'
                       ) AS contact_sent
                FROM staff_cases AS sc
                WHERE sc.case_kind = 'emergency'
                ORDER BY sc.created_at_epoch DESC, sc.case_id DESC
                LIMIT 5
                """
            ).fetchall():
                ep = float(row["created_at_epoch"])
                alert_candidates.append(
                    (
                        ep,
                        int(row["case_id"]),
                        {
                            "time_hm": _epoch_to_utc8(ep).strftime("%H:%M"),
                            "time_iso": str(row["created_at_utc"]),
                            "kind": "emergency",
                            "badge": "紧急事件",
                            "severity": "urgent",
                            "text": "收到紧急情况登记，已回复联系方式" if row["contact_sent"] else "收到紧急情况登记",
                        },
                    )
                )
            for row in self._conn.execute(
                """
                SELECT run_id, created_at_epoch, created_at_utc
                FROM triage_runs
                WHERE staff_case_id IS NOT NULL
                ORDER BY created_at_epoch DESC, run_id DESC
                LIMIT 5
                """
            ).fetchall():
                ep = float(row["created_at_epoch"])
                alert_candidates.append(
                    (
                        ep,
                        int(row["run_id"]),
                        {
                            "time_hm": _epoch_to_utc8(ep).strftime("%H:%M"),
                            "time_iso": str(row["created_at_utc"]),
                            "kind": "staff_fallback",
                            "badge": "馆员兜底",
                            "severity": "muted",
                            "text": "自动问答转人工待办处理",
                        },
                    )
                )
            alert_candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
            recent_alerts = [item[2] for item in alert_candidates[:5]]

            stage_meta: dict[str, tuple[str, str]] = {
                "exact_alias": ("Tier 1 精确别名", "good"),
                "learned_exact": ("自学习精确词", "good"),
                "learned_regex": ("自学习正则", "good"),
                "decision_preset": ("Tier 1 决策预设", "good"),
                "tier2_short": ("Tier 2 短答", "good"),
                "tier2_long": ("Tier 2 长答引文", "good"),
                "decision_clarify": ("Tier 1 澄清", "ochre"),
                "tier2_clarify": ("Tier 2 澄清", "ochre"),
                "decision_emergency": ("决策紧急上报", "urgent"),
                "tier2_emergency": ("检索紧急上报", "urgent"),
                "decision_staff": ("决策转人工", "ochre"),
                "tier2_staff": ("检索转人工", "ochre"),
                "staff_case_appended": ("追加已有待办", "muted"),
                "decision_case_followup": ("决策续接原工单", "ochre"),
                "decision_case_ack_close": ("决策致谢自动结案", "good"),
                "fallback_case_followup": ("降级续接原工单", "ochre"),
                "reopened_closed_case_followup": ("追问重开原工单", "ochre"),
                "clarify_limit_fallback": ("澄清上限兜底", "ochre"),
                "decision_feedback": ("决策意见反馈", "good"),
                "decision_greeting": ("智能问候", "good"),
                "decision_vague_complaint": ("模糊抱怨引导", "ochre"),
                "decision_unknown_fallback": ("超范围兜底", "ochre"),
                "tier2_fallback": ("检索无据兜底", "ochre"),
                "tier2_error_fallback": ("检索异常兜底", "urgent"),
                "tier2_unavailable_fallback": ("检索不可用", "urgent"),
            }
            triage_rows = self._conn.execute(
                """
                SELECT tr.run_id, tr.batch_id, tr.account_id, tr.reader_id, tr.clarified_already,
                       tr.stage_path, tr.decision_route, tr.decision_preset_id, tr.decision_confidence,
                       tr.decision_duration_ms, tr.preset_id, tr.source_url, tr.section_title, tr.reply_preview,
                       tr.staff_case_id, tr.created_at_epoch
                FROM triage_runs AS tr
                JOIN merge_batches AS mb ON mb.batch_id = tr.batch_id AND mb.generation = tr.generation
                ORDER BY tr.run_id DESC
                LIMIT 20
                """
            ).fetchall()

            triage_batch_ids = list({int(r["batch_id"]) for r in triage_rows if r["batch_id"] is not None})
            source_seq_by_batch: dict[int, int] = {}
            feedback_id_by_batch: dict[int, int] = {}
            if triage_batch_ids:
                b_placeholders = ",".join("?" for _ in triage_batch_ids)
                for brow in self._conn.execute(
                    f"""
                    SELECT bm.batch_id,
                           MIN(bm.event_seq) AS min_seq,
                           MAX(ie.feedback_id) AS max_fb_id
                    FROM batch_messages AS bm
                    LEFT JOIN inbound_events AS ie ON ie.seq = bm.event_seq
                    WHERE bm.batch_id IN ({b_placeholders})
                    GROUP BY bm.batch_id
                    """,
                    triage_batch_ids,
                ).fetchall():
                    bid_val = int(brow["batch_id"])
                    if brow["min_seq"] is not None:
                        source_seq_by_batch[bid_val] = int(brow["min_seq"])
                    if brow["max_fb_id"] is not None:
                        feedback_id_by_batch[bid_val] = int(brow["max_fb_id"])
                for ierow in self._conn.execute(
                    f"""
                    SELECT batch_id,
                           MIN(seq) AS min_seq,
                           MAX(feedback_id) AS max_fb_id
                    FROM inbound_events
                    WHERE batch_id IN ({b_placeholders})
                    GROUP BY batch_id
                    """,
                    triage_batch_ids,
                ).fetchall():
                    bid_val = int(ierow["batch_id"])
                    if bid_val not in source_seq_by_batch and ierow["min_seq"] is not None:
                        source_seq_by_batch[bid_val] = int(ierow["min_seq"])
                    if bid_val not in feedback_id_by_batch and ierow["max_fb_id"] is not None:
                        feedback_id_by_batch[bid_val] = int(ierow["max_fb_id"])
            reader_text_by_batch: dict[int, str] = {}
            if include_triage_content and triage_batch_ids:
                placeholders = ",".join("?" for _ in triage_batch_ids)
                msg_groups: dict[int, list[str]] = {bid: [] for bid in triage_batch_ids}
                for mrow in self._conn.execute(
                    f"""
                    SELECT batch_id, text_content
                    FROM batch_messages
                    WHERE batch_id IN ({placeholders})
                    ORDER BY received_at_epoch ASC, event_seq ASC
                    """,
                    triage_batch_ids,
                ).fetchall():
                    bid = int(mrow["batch_id"])
                    txt = str(mrow["text_content"] or "").strip()
                    if txt and bid in msg_groups:
                        msg_groups[bid].append(txt)
                for bid, texts in msg_groups.items():
                    if texts:
                        reader_text_by_batch[bid] = "\n".join(texts)
                missing_bids = [bid for bid in triage_batch_ids if not reader_text_by_batch.get(bid)]
                if missing_bids:
                    m_placeholders = ",".join("?" for _ in missing_bids)
                    for brow in self._conn.execute(
                        f"""
                        SELECT batch_id, merged_text
                        FROM merge_batches
                        WHERE batch_id IN ({m_placeholders})
                        """,
                        missing_bids,
                    ).fetchall():
                        merged = str(brow["merged_text"] or "").strip()
                        if merged:
                            reader_text_by_batch[int(brow["batch_id"])] = merged

            triage_run_ids = [int(r["run_id"]) for r in triage_rows]
            feedback_by_run: dict[int, dict[str, Any]] = {}
            if triage_run_ids:
                placeholders = ",".join("?" for _ in triage_run_ids)
                for frow in self._conn.execute(
                    f"""
                    SELECT run_id, expected_route, note, operator_username, updated_at_utc
                    FROM triage_feedback
                    WHERE run_id IN ({placeholders})
                    """,
                    triage_run_ids,
                ).fetchall():
                    feedback_by_run[int(frow["run_id"])] = {
                        "expected_route": str(frow["expected_route"] or ""),
                        "note": str(frow["note"] or ""),
                        "operator_username": str(frow["operator_username"] or ""),
                        "updated_at_utc": str(frow["updated_at_utc"] or ""),
                    }

            recent_triage_runs: list[dict[str, Any]] = []
            for row in triage_rows:
                rid = int(row["run_id"])
                bid = int(row["batch_id"])
                stage = str(row["stage_path"] or "")
                label, severity = stage_meta.get(stage, (stage or "未知路径", "muted"))
                ep = float(row["created_at_epoch"])
                conf_val = row["decision_confidence"]
                dur_val = row["decision_duration_ms"]
                triage_item: dict[str, Any] = {
                    "run_id": rid,
                    "batch_id": bid,
                    "time_utc8": _epoch_to_utc8(ep).strftime("%m-%d %H:%M"),
                    "stage_path": stage,
                    "stage_label": label,
                    "severity": severity,
                    "decision_route": str(row["decision_route"] or ""),
                    "decision_preset_id": str(row["decision_preset_id"] or ""),
                    "decision_confidence": round(float(conf_val), 2) if conf_val is not None else None,
                    "decision_duration_ms": int(dur_val) if dur_val is not None else None,
                    "preset_id": str(row["preset_id"] or ""),
                    "source_url": str(row["source_url"] or ""),
                    "section_title": str(row["section_title"] or ""),
                    "clarified_already": bool(row["clarified_already"]),
                    "staff_case_id": int(row["staff_case_id"]) if row["staff_case_id"] is not None else None,
                    "source_seq": source_seq_by_batch.get(bid),
                    "feedback_id": feedback_id_by_batch.get(bid),
                    "audit_feedback": feedback_by_run.get(rid),
                }
                if include_triage_content:
                    triage_item["reply_preview"] = self._audit_reply_text(row, feedback_id_by_batch.get(bid))
                    triage_item["reader_text"] = reader_text_by_batch.get(bid, "")
                recent_triage_runs.append(triage_item)

            return {
                "snapshot_at_utc8": now_dt.strftime("%Y-%m-%d %H:%M"),
                "snapshot_hm": now_dt.strftime("%H:%M"),
                "date_range_label": f"{day_dts[0].month:02d}/{day_dts[0].day:02d}–{day_dts[-1].month:02d}/{day_dts[-1].day:02d}",
                "daily_inbound": daily_inbound,
                "inbound_7d_total": inbound_7d_total,
                "inbound_7d_avg": inbound_7d_avg,
                "inbound_today_total": inbound_today_total,
                "inbound_all_total": inbound_all_total,
                "consultations_7d_total": single_consultations_7d + len(consultation_batches_7d),
                "consultations_today_total": single_consultations_today + len(consultation_batches_today),
                "inbound_delta_pct": inbound_delta_pct,
                "menu_events_7d": menu_events_7d,
                "menu_events_today": menu_events_today,
                "hourly_inbound_today": hourly_inbound_today,
                "hourly_range_label": hourly_range_label,
                "replies_today": replies_today,
                "replies_all": replies_all,
                "filter_7d": filter_7d,
                "routing_7d": routing_7d,
                "batches": batches,
                "open_cases": open_cases,
                "recent_alerts": recent_alerts,
                "recent_triage_runs": recent_triage_runs,
            }

    def get_triage_run(self, run_id: int) -> dict[str, Any] | None:
        """Fetch a single triage run with merged reader_text and audit feedback (no reader_id)."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT tr.run_id, tr.batch_id, tr.clarified_already, tr.stage_path, tr.decision_route,
                       tr.decision_preset_id, tr.decision_confidence, tr.decision_duration_ms,
                       tr.preset_id, tr.source_url, tr.section_title, tr.reply_preview,
                       tr.staff_case_id, tr.created_at_epoch, tr.created_at_utc, o.outbox_event_seq
                FROM triage_runs AS tr
                LEFT JOIN outbound_replies AS o ON o.outbox_run_id = tr.run_id
                    AND o.status = 'cancelled' AND o.errmsg = 'superseded_by_inbound'
                WHERE tr.run_id = ?
                """,
                (int(run_id),),
            ).fetchone()
            if row is None:
                return None
            bid = int(row["batch_id"])
            through_seq = row["outbox_event_seq"]
            scope = (bid, through_seq, through_seq)
            msg_rows = self._conn.execute(
                """SELECT text_content FROM batch_messages WHERE batch_id = ? AND (? IS NULL OR event_seq <= ?)
                   ORDER BY received_at_epoch ASC, event_seq ASC""",
                scope,
            ).fetchall()
            reader_text = "\n".join(
                str(m["text_content"] or "").strip() for m in msg_rows if str(m["text_content"] or "").strip()
            )
            if not reader_text and through_seq is None:
                mb_row = self._conn.execute(
                    "SELECT merged_text FROM merge_batches WHERE batch_id = ?",
                    (bid,),
                ).fetchone()
                if mb_row is not None and mb_row["merged_text"]:
                    reader_text = str(mb_row["merged_text"]).strip()
            fb_link_row = self._conn.execute(
                """
                SELECT MIN(bm.event_seq) AS min_seq,
                       MAX(ie.feedback_id) AS max_fb_id
                FROM batch_messages AS bm
                LEFT JOIN inbound_events AS ie ON ie.seq = bm.event_seq
                WHERE bm.batch_id = ? AND (? IS NULL OR bm.event_seq <= ?)
                """,
                scope,
            ).fetchone()
            source_seq = (
                int(fb_link_row["min_seq"])
                if fb_link_row is not None and fb_link_row["min_seq"] is not None
                else None
            )
            linked_fb_id = (
                int(fb_link_row["max_fb_id"])
                if fb_link_row is not None and fb_link_row["max_fb_id"] is not None
                else None
            )
            if source_seq is None or linked_fb_id is None:
                ie_link_row = self._conn.execute(
                    """
                    SELECT MIN(seq) AS min_seq,
                           MAX(feedback_id) AS max_fb_id
                    FROM inbound_events
                    WHERE batch_id = ? AND (? IS NULL OR seq <= ?)
                    """,
                    scope,
                ).fetchone()
                if ie_link_row is not None:
                    if source_seq is None and ie_link_row["min_seq"] is not None:
                        source_seq = int(ie_link_row["min_seq"])
                    if linked_fb_id is None and ie_link_row["max_fb_id"] is not None:
                        linked_fb_id = int(ie_link_row["max_fb_id"])
            fb_row = self._conn.execute(
                """
                SELECT expected_route, note, operator_username, updated_at_utc
                FROM triage_feedback
                WHERE run_id = ?
                """,
                (int(run_id),),
            ).fetchone()
            fb = (
                {
                    "expected_route": str(fb_row["expected_route"] or ""),
                    "note": str(fb_row["note"] or ""),
                    "operator_username": str(fb_row["operator_username"] or ""),
                    "updated_at_utc": str(fb_row["updated_at_utc"] or ""),
                }
                if fb_row is not None
                else None
            )
            return {
                "run_id": int(row["run_id"]),
                "batch_id": bid,
                "stage_path": str(row["stage_path"] or ""),
                "decision_route": str(row["decision_route"] or ""),
                "decision_preset_id": str(row["decision_preset_id"] or ""),
                "decision_confidence": row["decision_confidence"],
                "decision_duration_ms": row["decision_duration_ms"],
                "preset_id": str(row["preset_id"] or ""),
                "source_url": str(row["source_url"] or ""),
                "section_title": str(row["section_title"] or ""),
                "reply_preview": str(row["reply_preview"] or ""),
                "reader_text": reader_text,
                "clarified_already": bool(row["clarified_already"]),
                "staff_case_id": int(row["staff_case_id"]) if row["staff_case_id"] is not None else None,
                "source_seq": source_seq,
                "feedback_id": linked_fb_id,
                "created_at_utc": str(row["created_at_utc"] or ""),
                "audit_feedback": fb,
            }

    def list_flow_events(
        self,
        *,
        after_seq: int | None = None,
        after_run_id: int | None = None,
        through_seq: int | None = None,
        through_run_id: int | None = None,
        page_after_seq: int = 0,
        limit: int = 24,
        now_epoch: float | None = None,
        include_content: bool = True,
        include_counts: bool = True,
        department: str | None = None,
    ) -> dict[str, Any]:
        """Return sanitized recent or incremental inbound routing records for the live flow radar.

        Keep the original after-cursors and both upper bounds until the last page.
        Never returns raw ``reader_id`` (OpenID) or ``account_id``.
        """
        safe_limit = max(1, min(int(limit or 24), 40))
        incremental = after_seq is not None or after_run_id is not None
        reader_message = "LOWER(msg_type) <> 'event' AND event = ''"
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            now_dt = _epoch_to_utc8(now_val)
            latest_seq = through_seq if incremental else None
            if latest_seq is None:
                latest_seq = int(self._conn.execute(
                    f"SELECT COALESCE(MAX(seq), 0) FROM inbound_events WHERE {reader_message}"
                ).fetchone()[0])
            latest_run_id = through_run_id if incremental else None
            if latest_run_id is None:
                latest_run_id = int(self._conn.execute(
                    "SELECT COALESCE(MAX(run_id), 0) FROM triage_runs"
                ).fetchone()[0])

            active_batches = {"open": 0, "processing": 0, "queued": 0, "active_total": 0}
            for brow in self._conn.execute(
                """
                SELECT status, COUNT(*) AS cnt
                FROM merge_batches
                WHERE status IN ('open', 'processing', 'queued')
                GROUP BY status
                """
            ).fetchall():
                st = str(brow["status"])
                if st in active_batches:
                    active_batches[st] = int(brow["cnt"])
            active_batches["active_total"] = (
                active_batches["open"] + active_batches["processing"] + active_batches["queued"]
            )

            counts_7d: dict[str, dict[str, int]] = {}
            if include_counts:
                today_start_dt = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
                day0_epoch = (today_start_dt - timedelta(days=6)).timestamp()
                tomorrow_epoch = (today_start_dt + timedelta(days=1)).timestamp()
                filter_counts_7d = {
                    "question": 0,
                    "feedback": 0,
                    "greeting": 0,
                    "invalid": 0,
                    "unsupported": 0,
                    "emergency": 0,
                    "human_request": 0,
                    "gray_enroll": 0,
                }
                for frow in self._conn.execute(
                    f"""
                    SELECT filter_category, COUNT(*) AS cnt
                    FROM inbound_events
                    WHERE received_at_epoch >= ? AND received_at_epoch < ? AND {reader_message}
                    GROUP BY filter_category
                    """,
                    (day0_epoch, tomorrow_epoch),
                ).fetchall():
                    cat = str(frow["filter_category"] or "")
                    if cat in filter_counts_7d:
                        filter_counts_7d[cat] += int(frow["cnt"])

                stage_counts_7d: dict[str, int] = {}
                for srow in self._conn.execute(
                    """
                    SELECT tr.stage_path, COUNT(*) AS cnt
                    FROM triage_runs AS tr
                    JOIN merge_batches AS mb ON mb.batch_id = tr.batch_id AND mb.generation = tr.generation
                    WHERE tr.created_at_epoch >= ? AND tr.created_at_epoch < ?
                    GROUP BY tr.stage_path
                    """,
                    (day0_epoch, tomorrow_epoch),
                ).fetchall():
                    sp = str(srow["stage_path"] or "").strip()
                    if sp:
                        stage_counts_7d[sp] = int(srow["cnt"])
                counts_7d = {"filter_counts_7d": filter_counts_7d, "stage_counts_7d": stage_counts_7d}

            select_events = """
                SELECT seq, received_at_epoch, account_id, reader_id, msg_type, content,
                       filter_category, filter_reason, batch_id, staff_case_id, feedback_id
                FROM inbound_events
            """
            if not incremental:
                event_rows = self._conn.execute(
                    f"{select_events} WHERE {reader_message} ORDER BY seq DESC LIMIT ?",
                    (safe_limit,),
                ).fetchall()
            else:
                # Page over the union of new messages and old messages whose batch now has a run.
                candidates: list[str] = []
                params: list[int] = []
                if after_seq is not None and max(after_seq, page_after_seq) < latest_seq:
                    candidates.append(
                        f"SELECT seq FROM inbound_events WHERE seq > ? AND seq <= ? AND {reader_message}"
                    )
                    params.extend((max(after_seq, page_after_seq), latest_seq))
                if after_run_id is not None and after_run_id < latest_run_id and page_after_seq < latest_seq:
                    candidates.append(
                        f"""
                        SELECT e.seq FROM (
                            SELECT DISTINCT batch_id FROM triage_runs WHERE run_id > ? AND run_id <= ?
                        ) AS t
                        JOIN inbound_events AS e ON e.batch_id = t.batch_id
                        WHERE e.seq > ? AND e.seq <= ? AND {reader_message}
                        """
                    )
                    params.extend((after_run_id, latest_run_id, page_after_seq, latest_seq))
                event_rows = self._conn.execute(
                    f"{select_events} WHERE seq IN ({' UNION '.join(candidates)} ORDER BY seq LIMIT ?) ORDER BY seq",
                    (*params, safe_limit + 1),
                ).fetchall() if candidates else []

            has_more = len(event_rows) > safe_limit
            if has_more:
                event_rows.pop()
            batch_ids = sorted({int(r["batch_id"]) for r in event_rows if r["batch_id"] is not None})
            batches_by_id: dict[int, dict[str, Any]] = {}
            triage_by_batch: dict[int, dict[str, Any]] = {}
            if batch_ids:
                ph = ",".join("?" for _ in batch_ids)
                for brow in self._conn.execute(
                    f"""
                    SELECT batch_id, status, message_count, generation, preempt_count,
                           merged_text, route_stage, staff_case_id
                    FROM merge_batches
                    WHERE batch_id IN ({ph})
                    """,
                    batch_ids,
                ).fetchall():
                    batches_by_id[int(brow["batch_id"])] = {
                        "status": str(brow["status"] or ""),
                        "message_count": int(brow["message_count"] or 0),
                        "generation": int(brow["generation"] or 1),
                        "preempt_count": int(brow["preempt_count"] or 0),
                        "merged_text": str(brow["merged_text"] or ""),
                        "route_stage": str(brow["route_stage"] or ""),
                        "staff_case_id": int(brow["staff_case_id"])
                        if brow["staff_case_id"] is not None
                        else None,
                    }
                feedback_by_batch = {
                    r["batch_id"]: r["feedback_id"] for r in event_rows if r["feedback_id"] is not None
                }
                for trow in self._conn.execute(
                    f"""
                    SELECT t.run_id, t.batch_id, t.account_id, t.reader_id, t.clarified_already, t.stage_path,
                           t.decision_route, t.decision_preset_id, t.decision_confidence, t.decision_duration_ms,
                           t.preset_id, t.source_url, t.section_title, t.reply_preview,
                           t.staff_case_id, t.learned_rule_id, t.created_at_epoch,
                           o.status AS outbound_status, o.delivery_mode AS outbound_mode, o.content AS outbound_content
                    FROM triage_runs AS t
                    JOIN merge_batches AS mb ON mb.batch_id = t.batch_id AND mb.generation = t.generation
                    LEFT JOIN outbound_replies AS o ON o.outbox_run_id = t.run_id
                        AND o.account_id = t.account_id AND o.reader_id = t.reader_id
                    WHERE t.batch_id IN ({ph}) AND t.run_id <= ?
                    ORDER BY t.run_id ASC
                    """,
                    (*batch_ids, latest_run_id),
                ).fetchall():
                    # Ordered ASC so the latest run_id wins for each batch_id.
                    triage_by_batch[int(trow["batch_id"])] = {
                        "run_id": int(trow["run_id"]),
                        "clarified_already": bool(trow["clarified_already"]),
                        "stage_path": str(trow["stage_path"] or ""),
                        "decision_route": str(trow["decision_route"] or ""),
                        "decision_preset_id": str(trow["decision_preset_id"] or ""),
                        "decision_confidence": round(float(trow["decision_confidence"]), 2)
                        if trow["decision_confidence"] is not None
                        else None,
                        "decision_duration_ms": int(trow["decision_duration_ms"])
                        if trow["decision_duration_ms"] is not None
                        else None,
                        "preset_id": str(trow["preset_id"] or ""),
                        "source_url": str(trow["source_url"] or ""),
                        "section_title": str(trow["section_title"] or ""),
                        "reply_preview": self._audit_reply_text(trow, feedback_by_batch.get(trow["batch_id"]))
                        if include_content else str(trow["reply_preview"] or ""),
                        "outbound": {
                            "status": trow["outbound_status"],
                            "delivery_mode": trow["outbound_mode"],
                            "content": trow["outbound_content"],
                        } if trow["outbound_status"] is not None else None,
                        "staff_case_id": int(trow["staff_case_id"])
                        if trow["staff_case_id"] is not None
                        else None,
                        "learned_rule_id": int(trow["learned_rule_id"])
                        if trow["learned_rule_id"] is not None
                        else None,
                        "created_at_epoch": float(trow["created_at_epoch"]),
                    }

            # Batch-load outbound reply outcomes scoped by (account_id, reader_id, trigger_kind, trigger_ref_id)
            seq_refs = sorted({int(r["seq"]) for r in event_rows})
            fb_refs = sorted({int(r["feedback_id"]) for r in event_rows if r["feedback_id"] is not None})
            account_ids = sorted({str(r["account_id"] or "") for r in event_rows})
            reader_ids = sorted({str(r["reader_id"] or "") for r in event_rows if r["reader_id"]})
            case_refs_set: set[int] = set()
            for r in event_rows:
                if r["staff_case_id"] is not None:
                    case_refs_set.add(int(r["staff_case_id"]))
                bid = int(r["batch_id"]) if r["batch_id"] is not None else None
                if bid is not None:
                    b_info = batches_by_id.get(bid)
                    if b_info and b_info["staff_case_id"] is not None:
                        case_refs_set.add(int(b_info["staff_case_id"]))
                    t_info = triage_by_batch.get(bid)
                    if t_info and t_info["staff_case_id"] is not None:
                        case_refs_set.add(int(t_info["staff_case_id"]))
            all_refs = sorted(set(seq_refs) | set(fb_refs) | set(batch_ids) | case_refs_set)
            outbound_by_key: dict[tuple[str, str, str, int], list[dict[str, Any]]] = {}
            if all_refs and account_ids and reader_ids:
                aph = ",".join("?" for _ in account_ids)
                uph = ",".join("?" for _ in reader_ids)
                rph = ",".join("?" for _ in all_refs)
                for orow in self._conn.execute(
                    f"""
                    SELECT account_id, reader_id, trigger_kind, trigger_ref_id,
                           status, delivery_mode, content, created_at_epoch
                    FROM outbound_replies
                    WHERE account_id IN ({aph})
                      AND reader_id IN ({uph})
                      AND trigger_ref_id IN ({rph})
                      AND outbox_run_id IS NULL
                      AND trigger_kind NOT IN ('staff_dashboard_reply', 'staff_case_reply', 'staff_feedback_receipt')
                    ORDER BY reply_id ASC
                    """,
                    account_ids + reader_ids + all_refs,
                ).fetchall():
                    if orow["trigger_ref_id"] is None:
                        continue
                    tk = str(orow["trigger_kind"] or "")
                    key = (
                        str(orow["account_id"] or ""),
                        str(orow["reader_id"] or ""),
                        tk,
                        int(orow["trigger_ref_id"]),
                    )
                    outbound_by_key.setdefault(key, []).append(
                        {
                            "status": str(orow["status"] or ""),
                            "delivery_mode": str(orow["delivery_mode"] or ""),
                            "trigger_kind": tk,
                            "content": str(orow["content"] or ""),
                            "created_at_epoch": float(orow["created_at_epoch"]),
                        }
                    )

            # Identify seq==batch_id filter greetings so batch greeting lookup never steals entries[0]
            filter_greeting_keys: set[tuple[str, str, int]] = set()
            greeting_batch_refs = sorted(
                {ref_id for _, _, tk, ref_id in outbound_by_key if tk == "greeting" and ref_id in batches_by_id}
            )
            if greeting_batch_refs:
                gph = ",".join("?" for _ in greeting_batch_refs)
                for grow in self._conn.execute(
                    f"""
                    SELECT account_id, reader_id, seq
                    FROM inbound_events
                    WHERE seq IN ({gph})
                      AND filter_category = 'greeting'
                      AND batch_id IS NULL
                    """,
                    greeting_batch_refs,
                ).fetchall():
                    filter_greeting_keys.add(
                        (str(grow["account_id"] or ""), str(grow["reader_id"] or ""), int(grow["seq"]))
                    )

            cases_by_id: dict[int, dict[str, str]] = {}
            if case_refs_set:
                sorted_cases = sorted(case_refs_set)
                cph = ",".join("?" for _ in sorted_cases)
                for crow in self._conn.execute(
                    f"""
                    SELECT case_id, case_kind, status, summary
                    FROM staff_cases
                    WHERE case_id IN ({cph}) AND (? IS NULL OR department = ?)
                    """,
                    (*sorted_cases, department, department),
                ).fetchall():
                    cases_by_id[int(crow["case_id"])] = {
                        "case_kind": str(crow["case_kind"] or ""),
                        "status": str(crow["status"] or ""),
                        "summary": str(crow["summary"] or ""),
                    }

            def _ordered_kinds(base: tuple[str, ...], preferred: tuple[str, ...]) -> tuple[str, ...]:
                if not preferred:
                    return base
                head = tuple(k for k in preferred if k in base)
                if not head:
                    return base
                return head + tuple(k for k in base if k not in head)

            def _lookup_outbound(
                *,
                account_id: str,
                reader_id: str,
                seq_val: int,
                rec_ep: float,
                filter_cat: str,
                filter_reason: str,
                batch_val: int | None,
                case_val: int | None,
                fb_val: int | None,
                stage_path: str,
                triage_reply_empty: bool,
            ) -> dict[str, str]:
                empty = {"status": "", "delivery_mode": "", "trigger_kind": "", "content": ""}
                if not reader_id or filter_cat in ("invalid", "unsupported"):
                    return empty

                def _pick(
                    kinds: tuple[str, ...],
                    ref_id: int | None,
                    *,
                    min_epoch: float | None = None,
                    prefer_latest: bool = True,
                    batch_greeting_guard: bool = False,
                ) -> dict[str, str] | None:
                    if ref_id is None:
                        return None
                    for tk in kinds:
                        entries = outbound_by_key.get((account_id, reader_id, tk, ref_id))
                        if not entries:
                            continue
                        eff_min = min_epoch
                        if batch_greeting_guard and tk == "greeting":
                            if (account_id, reader_id, ref_id) in filter_greeting_keys:
                                entries = entries[1:]
                                if not entries:
                                    continue
                            if eff_min is None:
                                eff_min = rec_ep
                        if eff_min is not None:
                            matched = [e for e in entries if e["created_at_epoch"] >= eff_min]
                            if not matched:
                                continue
                        else:
                            matched = entries
                        chosen = matched[-1] if prefer_latest else matched[0]
                        return {
                            "status": chosen["status"],
                            "delivery_mode": chosen["delivery_mode"],
                            "trigger_kind": chosen["trigger_kind"],
                            "content": chosen["content"],
                        }
                    return None

                if filter_cat == "greeting":
                    return _pick(("greeting",), seq_val, prefer_latest=False) or empty
                if filter_cat == "gray_enroll":
                    return _pick(("gray_enroll",), seq_val) or empty
                if filter_cat == "feedback":
                    return _pick(("feedback",), fb_val) or empty
                if filter_cat == "emergency":
                    return _pick(("emergency",), case_val, min_epoch=rec_ep, prefer_latest=False) or empty
                if filter_cat == "human_request" and filter_reason == "explicit_human_request":
                    return _pick(("fallback_staff",), case_val, min_epoch=rec_ep, prefer_latest=False) or empty
                if filter_cat == "question":
                    if stage_path in ("learned_invalid", "staff_case_appended"):
                        return empty
                    preferred = _FLOW_STAGE_PREFERRED_TRIGGER_KINDS.get(stage_path, ())
                    # Batch-reply stages (even if failed outbound later escalated to a staff_case) own batch_val.
                    if preferred and all(k in _AUTO_REPLY_BATCH_TRIGGER_KIND_SET for k in preferred):
                        batch_kinds = _ordered_kinds(_AUTO_REPLY_BATCH_TRIGGER_KINDS, preferred)
                        return _pick(batch_kinds, batch_val, batch_greeting_guard=True) or empty
                    if case_val is not None:
                        if stage_path in _FLOW_STAGE_STRICT_CASE_STAGES:
                            if triage_reply_empty:
                                return empty
                            case_kinds = preferred
                        else:
                            case_kinds = _ordered_kinds(_AUTO_REPLY_CASE_TRIGGER_KINDS, preferred)
                        hit = _pick(case_kinds, case_val, min_epoch=rec_ep, prefer_latest=False)
                        if hit is not None or stage_path != "":
                            return hit or empty
                    if batch_val is not None:
                        batch_kinds = _ordered_kinds(_AUTO_REPLY_BATCH_TRIGGER_KINDS, preferred)
                        return _pick(batch_kinds, batch_val, batch_greeting_guard=True) or empty
                return empty

            items: list[dict[str, Any]] = []
            for row in event_rows:
                seq_val = int(row["seq"])
                rec_ep = float(row["received_at_epoch"])
                rec_dt = _epoch_to_utc8(rec_ep)
                acct_id = str(row["account_id"] or "")
                rdr_id = str(row["reader_id"] or "")
                fcat = str(row["filter_category"] or "").strip().lower()
                freason = str(row["filter_reason"] or "").strip()
                bid = int(row["batch_id"]) if row["batch_id"] is not None else None
                fb_id = int(row["feedback_id"]) if row["feedback_id"] is not None else None
                b_info = batches_by_id.get(bid) if bid is not None else None
                t_info = triage_by_batch.get(bid) if bid is not None else None

                case_id = (
                    t_info["staff_case_id"]
                    if t_info is not None and t_info["staff_case_id"] is not None
                    else (
                        b_info["staff_case_id"]
                        if b_info is not None and b_info["staff_case_id"] is not None
                        else (int(row["staff_case_id"]) if row["staff_case_id"] is not None else None)
                    )
                )
                out_info = (t_info["outbound"] if t_info is not None else None) or _lookup_outbound(
                    account_id=acct_id,
                    reader_id=rdr_id,
                    seq_val=seq_val,
                    rec_ep=rec_ep,
                    filter_cat=fcat,
                    filter_reason=freason,
                    batch_val=bid,
                    case_val=case_id,
                    fb_val=fb_id,
                    stage_path=(t_info["stage_path"] if t_info is not None else
                                "staff_case_appended" if b_info and b_info["route_stage"] == "staff_case_appended" else ""),
                    triage_reply_empty=bool(t_info is not None and not t_info["reply_preview"]),
                )

                if fcat == "gray_enroll":
                    raw_content = _GRAY_ENROLL_REDACTED_TEXT
                else:
                    raw_content = str(row["content"] or "").strip()
                    if not raw_content and b_info is not None:
                        raw_content = b_info["merged_text"]
                if include_content:
                    message_text = truncate_notification_text(raw_content, limit=400)
                    excerpt = truncate_notification_text(raw_content, limit=64)
                    reply_text = (
                        t_info["reply_preview"]
                        if (t_info is not None and t_info["reply_preview"])
                        else out_info.get("content", "")
                    )
                    reply_excerpt = truncate_notification_text(reply_text, limit=96)
                else:
                    message_text = ""
                    excerpt = ""
                    reply_text = ""
                    reply_excerpt = ""
                case_info = cases_by_id.get(case_id) if case_id is not None else None
                duration_ms: int | None = None
                if t_info is not None:
                    if t_info["decision_duration_ms"] is not None:
                        duration_ms = t_info["decision_duration_ms"]
                    else:
                        elapsed = int(round(max(0.0, (t_info["created_at_epoch"] - rec_ep) * 1000.0)))
                        duration_ms = elapsed if elapsed <= 60_000 else None

                items.append(
                    {
                        "seq": seq_val,
                        "received_at_epoch": rec_ep,
                        "time_hms": rec_dt.strftime("%H:%M:%S"),
                        "time_utc8": rec_dt.strftime("%m-%d %H:%M"),
                        "reader_tag": mask_reader_id(str(row["reader_id"] or "")),
                        "msg_type": str(row["msg_type"] or "text").strip().lower() or "text",
                        "message_text": message_text,
                        "excerpt": excerpt,
                        "reply_text": reply_text,
                        "reply_excerpt": reply_excerpt,
                        "filter_category": fcat,
                        "filter_reason": freason,
                        "batch_id": bid,
                        "batch_status": b_info["status"] if b_info is not None else "",
                        "batch_message_count": b_info["message_count"] if b_info is not None else 0,
                        "batch_generation": b_info["generation"] if b_info is not None else 1,
                        "batch_route_stage": b_info["route_stage"] if b_info is not None else "",
                        "run_id": t_info["run_id"] if t_info is not None else None,
                        "stage_path": t_info["stage_path"] if t_info is not None else "",
                        "decision_route": t_info["decision_route"] if t_info is not None else "",
                        "decision_preset_id": t_info["decision_preset_id"] if t_info is not None else "",
                        "decision_confidence": t_info["decision_confidence"] if t_info is not None else None,
                        "duration_ms": duration_ms,
                        "preset_id": t_info["preset_id"] if t_info is not None else "",
                        "source_url": t_info["source_url"] if t_info is not None else "",
                        "section_title": t_info["section_title"] if t_info is not None else "",
                        "learned_rule_id": t_info["learned_rule_id"] if t_info is not None else None,
                        "clarified_already": t_info["clarified_already"] if t_info is not None else False,
                        "staff_case_id": case_id if case_info is not None else None,
                        "case_kind": case_info["case_kind"] if case_info is not None else "",
                        "case_status": case_info["status"] if case_info is not None else "",
                        "case_summary": truncate_notification_text(case_info["summary"], limit=80)
                        if (include_content and case_info is not None and case_info["summary"])
                        else "",
                        "feedback_id": fb_id,
                        "outbound_status": out_info["status"],
                        "outbound_mode": out_info["delivery_mode"],
                    }
                )

            return {
                "snapshot_at_utc8": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "latest_seq": latest_seq,
                "latest_run_id": latest_run_id,
                "has_more": has_more,
                "next_page_after_seq": int(event_rows[-1]["seq"]) if has_more else None,
                "active_batches": active_batches,
                **counts_7d,
                "items": items,
            }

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

    def dashboard_librarian_analytics(
        self,
        now_epoch: float | None = None,
        include_closed: bool = False,
        *,
        department: str | None = None,
        page_size: int = 50,
        cases_page: int = 1,
        emergency_page: int = 1,
        closed_page: int = 1,
    ) -> dict[str, Any]:
        """Return one scoped page of queue data and complete, consistently scoped analytics."""
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            now_dt = _epoch_to_utc8(now_val)
            today_start_dt = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
            today_start_epoch = today_start_dt.timestamp()
            tomorrow_start_epoch = (today_start_dt + timedelta(days=1)).timestamp()
            page_size = max(1, min(100, int(page_size)))
            cases_page = max(1, int(cases_page))
            emergency_page = max(1, int(emergency_page))
            closed_page = max(1, int(closed_page))

            counts_row = self._conn.execute(
                """
                SELECT COUNT(*) AS total,
                       COALESCE(SUM(case_kind = 'emergency'), 0) AS emergency,
                       COALESCE(SUM(case_kind <> 'emergency'), 0) AS staff_todo,
                       COALESCE(SUM(case_kind <> 'emergency' AND created_at_epoch <= ?), 0) AS over_60m,
                       COALESCE(SUM(case_kind <> 'emergency' AND created_at_epoch > ?
                                    AND created_at_epoch <= ?), 0) AS m30_60,
                       COALESCE(SUM(case_kind <> 'emergency' AND created_at_epoch > ?), 0) AS under_30m
                FROM staff_cases
                WHERE status = 'open' AND (? IS NULL OR department = ?)
                """,
                (now_val - 3600, now_val - 3600, now_val - 1800, now_val - 1800, department, department),
            ).fetchone()
            open_counts = {
                "total": int(counts_row["total"]),
                "emergency": int(counts_row["emergency"]),
                "staff_todo": int(counts_row["staff_todo"]),
            }
            wait_buckets = {
                "emergency": open_counts["emergency"],
                "over_60m": int(counts_row["over_60m"]),
                "m30_60": int(counts_row["m30_60"]),
                "under_30m": int(counts_row["under_30m"]),
            }

            # Specialist desks keep a single unified queue; circulation and admins keep a separate emergency queue.
            split_emergency = department in (None, "circulation")
            if split_emergency:
                emergency_total = open_counts["emergency"]
                cases_total = open_counts["staff_todo"]
                emergency_page = min(emergency_page, max(1, (emergency_total + page_size - 1) // page_size))
                cases_page = min(cases_page, max(1, (cases_total + page_size - 1) // page_size))
                open_emerg_rows = self._conn.execute(
                    f"""
                    SELECT case_id, account_id, reader_id, case_kind, summary, latest_message, created_at_epoch,
                           department, campus, needs_campus, transfer_version, {_IGNORE_VERSION_SQL}
                    FROM staff_cases AS linked
                    WHERE status = 'open' AND case_kind = 'emergency' AND (? IS NULL OR department = ?)
                    ORDER BY created_at_epoch ASC, case_id ASC
                    LIMIT ? OFFSET ?
                    """,
                    (department, department, page_size, (emergency_page - 1) * page_size),
                ).fetchall()
                open_todo_rows = self._conn.execute(
                    """
                    SELECT case_id, account_id, reader_id, case_kind, summary, latest_message, created_at_epoch,
                           department, campus, needs_campus, transfer_version, NULL AS ignore_version
                    FROM staff_cases
                    WHERE status = 'open' AND case_kind <> 'emergency' AND (? IS NULL OR department = ?)
                    ORDER BY created_at_epoch ASC, case_id ASC
                    LIMIT ? OFFSET ?
                    """,
                    (department, department, page_size, (cases_page - 1) * page_size),
                ).fetchall()
            else:
                emergency_total = 0
                emergency_page = 1
                cases_total = open_counts["total"]
                cases_page = min(cases_page, max(1, (cases_total + page_size - 1) // page_size))
                open_emerg_rows = []
                open_todo_rows = self._conn.execute(
                    f"""
                    SELECT case_id, account_id, reader_id, case_kind, summary, latest_message, created_at_epoch,
                           department, campus, needs_campus, transfer_version, {_IGNORE_VERSION_SQL}
                    FROM staff_cases AS linked
                    WHERE status = 'open' AND (? IS NULL OR department = ?)
                    ORDER BY created_at_epoch ASC, case_id ASC
                    LIMIT ? OFFSET ?
                    """,
                    (department, department, page_size, (cases_page - 1) * page_size),
                ).fetchall()

            closed_total = 0
            closed_detail_rows = []
            if include_closed:
                closed_total = int(self._conn.execute(
                    """
                    SELECT COUNT(*) FROM staff_cases
                    WHERE status IN ('replied', 'closed', 'ignored') AND (? IS NULL OR department = ?)
                    """,
                    (department, department),
                ).fetchone()[0])
                closed_page = min(closed_page, max(1, (closed_total + page_size - 1) // page_size))
                closed_detail_rows = self._conn.execute(
                    f"""
                    SELECT case_id, account_id, reader_id, case_kind, status, summary, latest_message,
                           created_at_epoch, updated_at_epoch, closed_at_utc, resolution_note, closed_by,
                           department, campus, needs_campus, transfer_version, {_IGNORE_VERSION_SQL},
                           EXISTS (SELECT 1 FROM ({self._CONFIRMED_STAFF_TEXT_SQL}) AS reply
                                   WHERE reply.case_id = linked.case_id) AS has_confirmed_reply
                    FROM staff_cases AS linked
                    WHERE status IN ('replied', 'closed', 'ignored') AND (? IS NULL OR department = ?)
                    ORDER BY updated_at_epoch DESC, case_id DESC
                    LIMIT ? OFFSET ?
                    """,
                    (department, department, page_size, (closed_page - 1) * page_size),
                ).fetchall()

            else:
                closed_page = 1

            recent_closed_rows = self._conn.execute(
                """
                SELECT case_id, account_id, reader_id, case_kind, status, summary, latest_message,
                       created_at_epoch, updated_at_epoch, closed_at_utc, resolution_note, closed_by,
                       department, campus, needs_campus, transfer_version
                FROM staff_cases
                WHERE status = 'closed' AND (? IS NULL OR department = ?)
                ORDER BY updated_at_epoch DESC, case_id DESC
                LIMIT 20
                """,
                (department, department),
            ).fetchall()

            msg_case_ids = (
                [int(r["case_id"]) for r in open_emerg_rows]
                + [int(r["case_id"]) for r in open_todo_rows]
                + [int(r["case_id"]) for r in closed_detail_rows]
            )
            history_by_case: dict[int, int] = {}
            messages_by_case: dict[int, list[dict[str, Any]]] = {cid: [] for cid in msg_case_ids}
            transfers_by_case: dict[int, list[dict[str, Any]]] = {cid: [] for cid in msg_case_ids}
            if msg_case_ids:
                placeholders = ",".join("?" for _ in msg_case_ids)
                msg_rows = self._conn.execute(
                    f"""
                    SELECT m.case_id, m.sender_role, m.content, m.operator_username, m.created_at_epoch,
                           m.attachment_id, m.link_meta_json, e.seq AS history_seq
                    FROM staff_case_messages m
                    LEFT JOIN inbound_events e ON m.sender_role = 'reader'
                        AND e.seq = COALESCE(m.event_seq, (SELECT bm.event_seq FROM batch_messages bm
                            WHERE bm.batch_id = m.batch_id
                            ORDER BY bm.received_at_epoch DESC, bm.event_seq DESC LIMIT 1))
                        AND e.reader_id <> '' AND LOWER(e.msg_type) <> 'event' AND e.event = ''
                        AND (e.expires_at_epoch IS NULL OR e.expires_at_epoch > ?)
                        AND (? <= 0 OR e.received_at_epoch >= ?)
                    WHERE m.case_id IN ({placeholders}) AND m.sender_role <> 'transfer'
                    ORDER BY m.item_id ASC
                    """,
                    (now_val, self.retention_seconds, now_val - self.retention_seconds, *msg_case_ids),
                ).fetchall()
                operator_profiles = self._operator_identity_profiles_locked(
                    str(mrow["operator_username"] or "").strip() for mrow in msg_rows
                )
                for transfer in self._conn.execute(
                    f"""SELECT case_id, from_department, to_department, actor, reason, created_at_utc
                        FROM staff_case_transfers WHERE case_id IN ({placeholders}) ORDER BY transfer_id""",
                    msg_case_ids,
                ).fetchall():
                    transfers_by_case[int(transfer["case_id"])].append(dict(transfer))
                att_map = self._load_public_attachments_by_ids_locked(
                    int(mrow["attachment_id"])
                    for mrow in msg_rows
                    if mrow["attachment_id"] is not None
                )
                for mrow in msg_rows:
                    cid = int(mrow["case_id"])
                    if cid in messages_by_case:
                        if mrow["sender_role"] == "reader" and mrow["history_seq"] is not None:
                            history_by_case[cid] = int(mrow["history_seq"])
                        item_msg: dict[str, Any] = {
                            "sender_role": str(mrow["sender_role"]),
                            "content": str(mrow["content"]),
                            "created_hm": _epoch_to_utc8(float(mrow["created_at_epoch"])).strftime(
                                "%H:%M"
                            ),
                        }
                        op_user = str(mrow["operator_username"] or "").strip()
                        if op_user:
                            item_msg["operator_username"] = op_user
                            item_msg.update(operator_profiles.get(op_user, {}))
                        aid = mrow["attachment_id"]
                        if aid is not None and int(aid) in att_map:
                            item_msg["attachment"] = dict(att_map[int(aid)])
                        lmeta = parse_link_metadata_json(mrow["link_meta_json"])
                        if lmeta is not None:
                            item_msg["link_meta"] = lmeta
                        messages_by_case[cid].append(item_msg)

            quota_cache: dict[tuple[str, str], dict[str, Any]] = {}

            def _quota_for(acct: str, reader: str) -> dict[str, Any]:
                key = (acct, reader)
                if key not in quota_cache:
                    quota_cache[key] = self._reader_reply_quota_locked(
                        acct, reader, now_epoch=now_val
                    )
                return dict(quota_cache[key])

            previews = self._ignore_previews_locked({
                r["case_id"] for queue in (open_emerg_rows, open_todo_rows) for r in queue if r["ignore_version"]
            })

            def _build_open_case(row: sqlite3.Row) -> dict[str, Any]:
                cid = int(row["case_id"])
                created_epoch = float(row["created_at_epoch"])
                created_dt = _epoch_to_utc8(created_epoch)
                wait_minutes = max(0, int((now_val - created_epoch) // 60))
                return {
                    "case_id": cid,
                    "case_kind": str(row["case_kind"]),
                    "department": str(row["department"]),
                    "transfer_version": int(row["transfer_version"]),
                    "campus": row["campus"],
                    "needs_campus": bool(row["needs_campus"]),
                    "transfers": transfers_by_case.get(cid, []),
                    "summary": str(row["summary"]),
                    "latest_message": str(row["latest_message"]),
                    "created_at_utc8": created_dt.strftime("%Y-%m-%d %H:%M"),
                    "created_hm": created_dt.strftime("%H:%M"),
                    "wait_minutes": wait_minutes,
                    "ignore_version": row["ignore_version"],
                    "ignore_preview": previews.get(cid),
                    "history_seq": history_by_case.get(cid),
                    "messages": messages_by_case.get(cid, []),
                    "reply_quota": _quota_for(str(row["account_id"]), str(row["reader_id"])),
                }

            open_emergency = [_build_open_case(r) for r in open_emerg_rows]
            open_todo = [_build_open_case(r) for r in open_todo_rows]

            oldest_row = self._conn.execute(
                """
                SELECT case_id, summary, created_at_epoch
                FROM staff_cases
                WHERE status = 'open' AND (? IS NULL OR department = ?)
                ORDER BY created_at_epoch ASC, case_id ASC
                LIMIT 1
                """,
                (department, department),
            ).fetchone()
            if oldest_row is not None:
                oldest_epoch = float(oldest_row["created_at_epoch"])
                longest_wait = {
                    "minutes": max(0, int((now_val - oldest_epoch) // 60)),
                    "created_hm": _epoch_to_utc8(oldest_epoch).strftime("%H:%M"),
                    "summary": str(oldest_row["summary"]),
                }
            else:
                longest_wait = {"minutes": 0, "created_hm": "", "summary": ""}

            created_by_hour = [0] * 24
            closed_by_hour = [0] * 24
            created_today_rows = self._conn.execute(
                """
                SELECT created_at_epoch
                FROM staff_cases
                WHERE created_at_epoch >= ? AND created_at_epoch < ?
                  AND status <> 'ignored'
                  AND (? IS NULL OR department = ?)
                """,
                (today_start_epoch, tomorrow_start_epoch, department, department),
            ).fetchall()
            created_today_count = len(created_today_rows)
            for row in created_today_rows:
                created_by_hour[_epoch_to_utc8(float(row["created_at_epoch"])).hour] += 1

            closed_today_candidates = self._conn.execute(
                """
                SELECT case_id, created_at_epoch, updated_at_epoch, closed_at_utc
                FROM staff_cases
                WHERE status = 'closed' AND updated_at_epoch >= ? AND (? IS NULL OR department = ?)
                """,
                (today_start_epoch, department, department),
            ).fetchall()
            closed_today_samples: list[tuple[float, int, int]] = []
            for row in closed_today_candidates:
                closed_epoch = _parse_closed_epoch(row["closed_at_utc"], float(row["updated_at_epoch"]))
                if today_start_epoch <= closed_epoch < tomorrow_start_epoch:
                    closed_dt = _epoch_to_utc8(closed_epoch)
                    closed_by_hour[closed_dt.hour] += 1
                    duration_min = max(
                        0, int(round((closed_epoch - float(row["created_at_epoch"])) / 60.0))
                    )
                    closed_today_samples.append((closed_epoch, int(row["case_id"]), duration_min))

            closed_today_count = len(closed_today_samples)
            today_stats = {
                "created": created_today_count,
                "closed": closed_today_count,
                "close_rate_pct": (
                    round(closed_today_count / created_today_count * 100.0, 1)
                    if created_today_count > 0
                    else None
                ),
            }

            if closed_today_samples:
                sample_scope = "today"
                closed_today_samples.sort(key=lambda item: (item[0], item[1]))
                sample_durations = [item[2] for item in closed_today_samples]
            else:
                sample_scope = "recent"
                recent_20: list[tuple[float, int, int]] = []
                for row in recent_closed_rows[:20]:
                    closed_epoch = _parse_closed_epoch(
                        row["closed_at_utc"], float(row["updated_at_epoch"])
                    )
                    duration_min = max(
                        0, int(round((closed_epoch - float(row["created_at_epoch"])) / 60.0))
                    )
                    recent_20.append((closed_epoch, int(row["case_id"]), duration_min))
                recent_20.sort(key=lambda item: (item[0], item[1]))
                sample_durations = [item[2] for item in recent_20]

            response_stats = {
                "avg_minutes": (
                    round(sum(sample_durations) / len(sample_durations), 1)
                    if sample_durations
                    else None
                ),
                "recent_durations": sample_durations[-6:],
                "sample_count": len(sample_durations),
                "scope": sample_scope,
            }

            le_10m = sum(1 for d in sample_durations if d <= 10)
            m10_20 = sum(1 for d in sample_durations if 10 < d <= 20)
            m20_30 = sum(1 for d in sample_durations if 20 < d <= 30)
            gt_30m = sum(1 for d in sample_durations if d > 30)
            latency_total = len(sample_durations)
            latency_buckets = {
                "le_10m": le_10m,
                "m10_20": m10_20,
                "m20_30": m20_30,
                "gt_30m": gt_30m,
                "total": latency_total,
                "within_30m_pct": (
                    round((le_10m + m10_20 + m20_30) / latency_total * 100.0, 1)
                    if latency_total > 0
                    else None
                ),
                "scope": sample_scope,
            }

            active_hours = [
                h for h in range(24) if created_by_hour[h] > 0 or closed_by_hour[h] > 0
            ]
            start_h = min(9, min(active_hours)) if active_hours else 9
            end_h = max(16, now_dt.hour, max(active_hours)) if active_hours else max(16, now_dt.hour)
            start_h = max(0, min(23, start_h))
            end_h = max(start_h, min(23, end_h))
            hourly_pace_today = [
                {
                    "hour": h,
                    "label": f"{h:02d}:00",
                    "created": created_by_hour[h],
                    "closed": closed_by_hour[h],
                }
                for h in range(start_h, end_h + 1)
            ]
            hourly_range_label = f"{start_h:02d}–{end_h:02d}h"

            recent_closed = []
            for row in recent_closed_rows[:15]:
                closed_epoch = _parse_closed_epoch(row["closed_at_utc"], float(row["updated_at_epoch"]))
                closed_dt = _epoch_to_utc8(closed_epoch)
                duration_min = max(
                    0, int(round((closed_epoch - float(row["created_at_epoch"])) / 60.0))
                )
                recent_closed.append(
                    {
                        "case_id": int(row["case_id"]),
                        "case_kind": str(row["case_kind"]),
                        "summary": str(row["summary"]),
                        "closed_at_utc8": closed_dt.strftime("%Y-%m-%d %H:%M"),
                        "closed_hm": closed_dt.strftime("%H:%M"),
                        "resolution_note": str(row["resolution_note"]),
                        "duration_minutes": duration_min,
                    }
                )

            closed_cases: list[dict[str, Any]] = []
            for row in closed_detail_rows:
                cid = int(row["case_id"])
                created_epoch = float(row["created_at_epoch"])
                created_dt = _epoch_to_utc8(created_epoch)
                row_status = str(row["status"] or "closed")
                closed_epoch = _parse_closed_epoch(row["closed_at_utc"], float(row["updated_at_epoch"]))
                closed_dt = _epoch_to_utc8(closed_epoch)
                closed_cases.append(
                    {
                        "case_id": cid,
                        "history_seq": history_by_case.get(cid),
                        "case_kind": str(row["case_kind"]),
                        "department": str(row["department"]),
                        "transfer_version": int(row["transfer_version"]),
                        "campus": row["campus"],
                        "needs_campus": bool(row["needs_campus"]),
                        "transfers": transfers_by_case.get(cid, []),
                        "status": row_status,
                        "has_confirmed_reply": bool(row["has_confirmed_reply"]),
                        "ignore_version": row["ignore_version"],
                        "summary": str(row["summary"]),
                        "latest_message": str(row["latest_message"]),
                        "created_at_utc8": created_dt.strftime("%Y-%m-%d %H:%M"),
                        "created_hm": created_dt.strftime("%H:%M"),
                        "closed_at_utc8": closed_dt.strftime("%Y-%m-%d %H:%M"),
                        "closed_hm": closed_dt.strftime("%H:%M"),
                        "closed_by": str(row["closed_by"] or ""),
                        "resolution_note": str(row["resolution_note"]),
                        "messages": messages_by_case.get(cid, []),
                        "reply_quota": _quota_for(str(row["account_id"]), str(row["reader_id"])),
                    }
                )

            feedback_total = int(self._conn.execute("SELECT COUNT(*) FROM feedback_records").fetchone()[0])
            feedback_rows = self._conn.execute(
                """SELECT feedback_id, created_at_epoch, content, status,
                          CASE WHEN ? THEN staff_note ELSE '' END AS staff_note
                   FROM feedback_records ORDER BY feedback_id DESC LIMIT 20""",
                (department in (None, "circulation"),),
            ).fetchall()
            recent_feedbacks = [
                {
                    "feedback_id": int(row["feedback_id"]),
                    "created_at_utc8": _epoch_to_utc8(float(row["created_at_epoch"])).strftime(
                        "%Y-%m-%d %H:%M"
                    ),
                    "content": str(row["content"]),
                    "status": str(row["status"]),
                    "staff_note": str(row["staff_note"]),
                }
                for row in feedback_rows
            ]

            return {
                "snapshot_at_utc8": now_dt.strftime("%Y-%m-%d %H:%M"),
                "open_emergency": open_emergency,
                "open_todo": open_todo,
                "closed_cases": closed_cases,
                "open_counts": open_counts,
                "open_queue_total": cases_total,
                "emergency_queue_total": emergency_total,
                "closed_total": closed_total,
                "cases_page": cases_page,
                "emergency_page": emergency_page,
                "closed_page": closed_page,
                "wait_buckets": wait_buckets,
                "longest_wait": longest_wait,
                "today_stats": today_stats,
                "response_stats": response_stats,
                "latency_buckets": latency_buckets,
                "hourly_pace_today": hourly_pace_today,
                "hourly_range_label": hourly_range_label,
                "recent_closed": recent_closed,
                "recent_feedbacks": recent_feedbacks,
                "feedback_total": feedback_total,
            }

    # ------------------------------------------------------------------
    # Dashboard Users & Sessions (RBAC)
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_json_str_list(raw: Any) -> list[str]:
        if not isinstance(raw, str) or not raw.strip():
            return []
        try:
            parsed = json.loads(raw)
        except ValueError:
            return []
        if not isinstance(parsed, list):
            return []
        return [str(item).strip() for item in parsed if isinstance(item, str) and item.strip()]

    def _row_to_dashboard_user(self, row: sqlite3.Row) -> dict[str, Any]:
        perms = normalize_permissions(self._parse_json_str_list(row["permissions_json"]))
        return {
            "user_id": int(row["user_id"]),
            "username": str(row["username"]),
            "sso_username": row["sso_username"],
            "sso_email": row["sso_email"],
            "department": row["department"],
            "display_name": str(row["display_name"]),
            "role": str(row["role"]),
            "permissions": list(perms),
            "is_active": bool(row["is_active"]),
            "created_at_utc": str(row["created_at_utc"]),
            "updated_at_utc": str(row["updated_at_utc"]),
            "last_login_utc": row["last_login_utc"],
        }

    def _delete_user_sessions_locked(self, username: str) -> int:
        cursor = self._conn.execute(
            "DELETE FROM dashboard_sessions WHERE username = ?",
            (username,),
        )
        return int(cursor.rowcount)

    def _has_other_active_dashboard_admin_locked(self, username: str) -> bool:
        return self._conn.execute(
            "SELECT 1 FROM dashboard_users WHERE username != ? AND role = 'admin' "
            "AND is_active = 1 AND deleted_at_utc IS NULL LIMIT 1",
            (username,),
        ).fetchone() is not None

    def create_dashboard_user(
        self,
        *,
        username: str,
        password: str,
        display_name: str = "",
        role: str = "librarian",
        permissions: Iterable[str] | None = None,
        department: str | None = None,
        sso_username: str | None = None,
        is_active: bool = True,
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Create a dashboard user with PBKDF2-hashed password and normalized permissions."""
        clean_user = username.strip() if isinstance(username, str) else ""
        if not valid_username(clean_user):
            raise ValueError(f"invalid username: {username!r}")
        if not valid_password(password):
            raise ValueError("password must be 6..256 UTF-8 bytes and not whitespace-only")
        clean_role = role.strip() if isinstance(role, str) else ""
        if clean_role not in VALID_ROLES:
            raise ValueError(f"invalid role: {role!r}")
        if department not in (None, "") and department not in DEPARTMENT_LABELS:
            raise ValueError(f"invalid department: {department!r}")
        clean_sso = normalize_sso_username(sso_username)

        if permissions is None:
            norm_perms = (
                ALL_LIBRARIAN_PERMISSIONS if clean_role == "admin" else DEFAULT_LIBRARIAN_PERMISSIONS
            )
        else:
            norm_perms = normalize_permissions(permissions)
        perms_json = json.dumps(list(norm_perms), ensure_ascii=False, separators=(",", ":"))
        pw_hash = hash_password(password)
        clean_display = display_name.strip() if isinstance(display_name, str) else ""

        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            now_utc = _utc_iso(now_val)
            try:
                with self._conn:
                    cursor = self._conn.execute(
                        """
                        INSERT INTO dashboard_users(
                            username, display_name, password_hash, role, permissions_json,
                            is_active, created_at_epoch, created_at_utc,
                            updated_at_epoch, updated_at_utc, department, sso_username
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            clean_user,
                            clean_display,
                            pw_hash,
                            clean_role,
                            perms_json,
                            1 if is_active else 0,
                            now_val,
                            now_utc,
                            now_val,
                            now_utc,
                            department or None,
                            clean_sso,
                        ),
                    )
                    user_id = int(cursor.lastrowid)
            except sqlite3.IntegrityError as exc:
                if "dashboard_users.sso_username" in str(exc):
                    raise SSOUsernameError("SSO username already bound") from exc
                raise ValueError(f"username already exists: {clean_user}") from exc
            row = self._conn.execute(
                """
                SELECT user_id, username, display_name, role, permissions_json, is_active,
                       created_at_utc, updated_at_utc, last_login_utc, department, sso_username, sso_email
                FROM dashboard_users
                WHERE user_id = ?
                """,
                (user_id,),
            ).fetchone()
            assert row is not None
            return self._row_to_dashboard_user(row)

    def import_dashboard_staff(self, staff: Sequence[tuple[str, str, str | None]]) -> tuple[int, int]:
        """Import validated school-roster staff without changing existing email accounts."""
        normalized: list[tuple[str, str, str | None]] = []
        seen_emails: set[str] = set()
        for email, display_name, department in staff:
            clean_email = normalize_staff_email(email)
            if clean_email is None:
                raise ValueError("invalid staff email")
            if clean_email in seen_emails:
                raise ValueError("duplicate staff email")
            seen_emails.add(clean_email)
            normalized.append((clean_email, display_name, department))

        added = skipped = 0
        perms_json = json.dumps(DEFAULT_LIBRARIAN_PERMISSIONS, separators=(",", ":"))
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            pending = []
            for email, display_name, department in normalized:
                if self._conn.execute(
                    "SELECT 1 FROM dashboard_users WHERE sso_email = ? LIMIT 1", (email,)
                ).fetchone():
                    skipped += 1
                else:
                    pending.append((email, display_name, department))

            now_val = float(self._clock())
            now_utc = _utc_iso(now_val)
            for email, display_name, department in pending:
                username = f"stu_{uuid.uuid4().hex[:12]}"
                while self._conn.execute(
                    "SELECT 1 FROM dashboard_users WHERE username = ? COLLATE NOCASE "
                    "OR sso_username = ? COLLATE NOCASE LIMIT 1",
                    (username, username),
                ).fetchone():
                    username = f"stu_{uuid.uuid4().hex[:12]}"
                self._conn.execute(
                    """
                    INSERT INTO dashboard_users(
                        username, display_name, password_hash, role, permissions_json, is_active,
                        created_at_epoch, created_at_utc, updated_at_epoch, updated_at_utc,
                        department, sso_email
                    ) VALUES (?, ?, '', 'librarian', ?, 1, ?, ?, ?, ?, ?, ?)
                    """,
                    (username, display_name, perms_json, now_val, now_utc, now_val, now_utc, department, email),
                )
                added += 1
        return added, skipped

    def list_dashboard_users(self) -> list[dict[str, Any]]:
        """List all dashboard users without ever exposing password_hash."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT user_id, username, display_name, role, permissions_json, is_active,
                       created_at_utc, updated_at_utc, last_login_utc, department, sso_username, sso_email
                FROM dashboard_users
                WHERE deleted_at_utc IS NULL
                ORDER BY user_id ASC
                """
            ).fetchall()
            return [self._row_to_dashboard_user(row) for row in rows]

    def get_dashboard_user(self, username: str) -> dict[str, Any] | None:
        """Fetch one dashboard user by username without exposing password_hash."""
        clean_user = username.strip() if isinstance(username, str) else ""
        if not clean_user:
            return None
        with self._lock:
            row = self._conn.execute(
                """
                SELECT user_id, username, display_name, role, permissions_json, is_active,
                       created_at_utc, updated_at_utc, last_login_utc, department, sso_username, sso_email
                FROM dashboard_users
                WHERE username = ? AND deleted_at_utc IS NULL
                """,
                (clean_user,),
            ).fetchone()
            return self._row_to_dashboard_user(row) if row is not None else None

    def set_dashboard_user_department(
        self, username: str, department: str
    ) -> dict[str, Any] | None:
        """Set an active roster user's department and invalidate its sessions on change."""
        clean_user = username.strip() if isinstance(username, str) else ""
        if not clean_user:
            return None
        if not isinstance(department, str) or department not in DEPARTMENT_LABELS:
            raise ValueError(f"invalid department: {department!r}")
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                """
                SELECT user_id, username, display_name, role, permissions_json, is_active,
                       created_at_utc, updated_at_utc, last_login_utc, department,
                       sso_username, sso_email, deleted_at_utc
                FROM dashboard_users
                WHERE username = ? AND deleted_at_utc IS NULL
                """,
                (clean_user,),
            ).fetchone()
            if (
                row is None or not row["is_active"] or row["sso_email"] is None
                or row["role"] == "admin"
            ):
                return None
            if row["department"] == department:
                return self._row_to_dashboard_user(row)

            now_val = float(self._clock())
            now_utc = _utc_iso(now_val)
            self._conn.execute(
                """
                UPDATE dashboard_users
                SET department = ?, updated_at_epoch = ?, updated_at_utc = ?
                WHERE user_id = ? AND is_active = 1 AND deleted_at_utc IS NULL
                """,
                (department, now_val, now_utc, row["user_id"]),
            )
            self._delete_user_sessions_locked(clean_user)
            updated = self._conn.execute(
                """
                SELECT user_id, username, display_name, role, permissions_json, is_active,
                       created_at_utc, updated_at_utc, last_login_utc, department,
                       sso_username, sso_email
                FROM dashboard_users
                WHERE user_id = ?
                """,
                (row["user_id"],),
            ).fetchone()
            return self._row_to_dashboard_user(updated) if updated is not None else None

    def _operator_identity_profiles_locked(
        self, usernames: Iterable[str]
    ) -> dict[str, dict[str, Any]]:
        """Load current display identities for stored usernames in bounded batches."""
        names = sorted({str(username or "").strip() for username in usernames} - {""})
        profiles: dict[str, dict[str, Any]] = {}
        for offset in range(0, len(names), 500):
            batch = names[offset : offset + 500]
            placeholders = ",".join("?" for _ in batch)
            rows = self._conn.execute(
                f"""
                SELECT username, display_name, department, deleted_at_utc
                FROM dashboard_users
                WHERE username IN ({placeholders})
                """,
                batch,
            ).fetchall()
            for row in rows:
                profiles[str(row["username"])] = {
                    "operator_display_name": str(row["display_name"] or ""),
                    "operator_department": str(row["department"] or ""),
                    "operator_profile_found": True,
                    "operator_deleted": row["deleted_at_utc"] is not None,
                }
        return profiles

    def update_dashboard_user(
        self,
        username: str,
        *,
        display_name: str | None = None,
        role: str | None = None,
        permissions: Iterable[str] | None = None,
        department: str | None = None,
        sso_username: str | None = None,
        is_active: bool | None = None,
        now_epoch: float | None = None,
        has_bootstrap_admin: bool = False,
    ) -> dict[str, Any] | None:
        """Update dashboard user metadata/permissions and revoke sessions on access changes."""
        clean_user = username.strip() if isinstance(username, str) else ""
        if not clean_user:
            return None
        if role is not None:
            clean_role = role.strip() if isinstance(role, str) else ""
            if clean_role not in VALID_ROLES:
                raise ValueError(f"invalid role: {role!r}")
        else:
            clean_role = None
        if department not in (None, "") and department not in DEPARTMENT_LABELS:
            raise ValueError(f"invalid department: {department!r}")

        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            existing = self._conn.execute(
                """
                SELECT user_id, username, display_name, role, permissions_json, is_active,
                       department, sso_username, sso_email
                FROM dashboard_users
                WHERE username = ? AND deleted_at_utc IS NULL
                """,
                (clean_user,),
            ).fetchone()
            if existing is None:
                return None
            if existing["sso_email"] is not None:
                if sso_username is not None:
                    raise SSOUsernameError("roster SSO username is assigned by CAS login")
                if clean_role is not None and clean_role != "librarian":
                    raise ValueError("roster users cannot be promoted to admin")

            new_display = (
                display_name.strip() if isinstance(display_name, str) else str(existing["display_name"])
            )
            new_role = clean_role if clean_role is not None else str(existing["role"])
            if permissions is not None:
                norm_perms = normalize_permissions(permissions)
                new_perms_json = json.dumps(list(norm_perms), ensure_ascii=False, separators=(",", ":"))
            else:
                new_perms_json = str(existing["permissions_json"])
            new_active = (1 if is_active else 0) if is_active is not None else int(existing["is_active"])
            new_department = existing["department"] if department is None else department or None
            new_sso = existing["sso_username"] if sso_username is None else normalize_sso_username(sso_username)
            if (
                existing["role"] == "admin"
                and existing["is_active"]
                and (new_role != "admin" or not new_active)
                and not has_bootstrap_admin
                and not self._has_other_active_dashboard_admin_locked(clean_user)
            ):
                raise LastActiveAdminError("cannot update the last active database administrator")
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            now_utc = _utc_iso(now_val)

            try:
                self._conn.execute(
                    """
                    UPDATE dashboard_users
                    SET display_name = ?,
                        role = ?,
                        permissions_json = ?,
                        is_active = ?,
                        department = ?,
                        sso_username = ?,
                        updated_at_epoch = ?,
                        updated_at_utc = ?
                    WHERE username = ? AND deleted_at_utc IS NULL
                    """,
                    (new_display, new_role, new_perms_json, new_active, new_department, new_sso,
                     now_val, now_utc, clean_user),
                )
            except sqlite3.IntegrityError as exc:
                if "dashboard_users.sso_username" in str(exc):
                    raise SSOUsernameError("SSO username already bound") from exc
                raise
            if (
                is_active is False
                or new_role != str(existing["role"])
                or new_department != existing["department"]
                or new_sso != existing["sso_username"]
            ):
                self._delete_user_sessions_locked(clean_user)

            row = self._conn.execute(
                """
                SELECT user_id, username, display_name, role, permissions_json, is_active,
                       created_at_utc, updated_at_utc, last_login_utc, department, sso_username, sso_email
                FROM dashboard_users
                WHERE username = ?
                """,
                (clean_user,),
            ).fetchone()
            return self._row_to_dashboard_user(row) if row is not None else None

    def delete_dashboard_user(
        self, username: str, *, operator: str, has_bootstrap_admin: bool
    ) -> str:
        """Remove account access while retaining its identity for historical attribution."""
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                "SELECT role, is_active FROM dashboard_users WHERE username = ? AND deleted_at_utc IS NULL",
                (username,),
            ).fetchone()
            if row is None:
                return "not-found"
            if username == operator:
                return "self-protected"
            if (
                row["role"] == "admin"
                and row["is_active"]
                and not has_bootstrap_admin
                and not self._has_other_active_dashboard_admin_locked(username)
            ):
                return "last-admin"
            now_val = float(self._clock())
            now_utc = _utc_iso(now_val)
            self._conn.execute(
                "UPDATE dashboard_users SET is_active = 0, password_hash = '', permissions_json = '[]', "
                "sso_username = NULL, sso_email = NULL, deleted_at_utc = ?, deleted_by = ?, "
                "updated_at_epoch = ?, updated_at_utc = ? "
                "WHERE username = ? AND deleted_at_utc IS NULL",
                (now_utc, operator, now_val, now_utc, username),
            )
            self._delete_user_sessions_locked(username)
            return "deleted"

    def set_dashboard_user_password(
        self,
        username: str,
        new_password: str,
        *,
        now_epoch: float | None = None,
    ) -> bool:
        """Reset a dashboard user's password and invalidate all active sessions for that user."""
        if not valid_password(new_password):
            raise ValueError("password must be 6..256 UTF-8 bytes and not whitespace-only")
        clean_user = username.strip() if isinstance(username, str) else ""
        if not clean_user:
            return False
        pw_hash = hash_password(new_password)
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            now_utc = _utc_iso(now_val)
            with self._conn:
                cursor = self._conn.execute(
                    """
                    UPDATE dashboard_users
                    SET password_hash = ?, updated_at_epoch = ?, updated_at_utc = ?
                    WHERE username = ? AND deleted_at_utc IS NULL AND sso_email IS NULL
                    """,
                    (pw_hash, now_val, now_utc, clean_user),
                )
                if cursor.rowcount == 0:
                    return False
                self._delete_user_sessions_locked(clean_user)
                return True

    def change_dashboard_user_password(
        self,
        username: str,
        current_password: str,
        new_password: str,
        *,
        now_epoch: float | None = None,
    ) -> str:
        """Verify current password for an active DB user, update hash atomically, and revoke all sessions.

        Returns one of ``"ok"``, ``"wrong_current"``, ``"same_password"``, or ``"not_found"``.
        Raises ``ValueError`` if ``new_password`` violates password policy.
        """
        if not valid_password(new_password):
            raise ValueError("password must be 6..256 UTF-8 bytes and not whitespace-only")
        clean_user = username.strip() if isinstance(username, str) else ""
        if not clean_user:
            return "not_found"
        if not isinstance(current_password, str) or not current_password:
            return "wrong_current"

        with self._lock:
            row = self._conn.execute(
                """
                SELECT user_id, password_hash, is_active, sso_email
                FROM dashboard_users
                WHERE username = ?
                """,
                (clean_user,),
            ).fetchone()
            snapshot = (
                (
                    int(row["user_id"]),
                    str(row["password_hash"]),
                    bool(row["is_active"]),
                    row["sso_email"] is not None,
                )
                if row is not None
                else None
            )

        if snapshot is None or not snapshot[2] or snapshot[3]:
            verify_password(current_password, DUMMY_PASSWORD_HASH)
            return "not_found"

        user_id, password_hash, _, _ = snapshot
        if not verify_password(current_password, password_hash):
            return "wrong_current"
        if new_password == current_password:
            return "same_password"

        new_hash = hash_password(new_password)
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            now_utc = _utc_iso(now_val)
            with self._conn:
                cursor = self._conn.execute(
                    """
                    UPDATE dashboard_users
                    SET password_hash = ?, updated_at_epoch = ?, updated_at_utc = ?
                    WHERE user_id = ? AND is_active = 1 AND deleted_at_utc IS NULL
                      AND sso_email IS NULL AND password_hash = ?
                    """,
                    (new_hash, now_val, now_utc, user_id, password_hash),
                )
                if cursor.rowcount == 0:
                    fresh = self._conn.execute(
                        "SELECT is_active FROM dashboard_users WHERE user_id = ?",
                        (user_id,),
                    ).fetchone()
                    if fresh is None or not bool(fresh["is_active"]):
                        return "not_found"
                    return "wrong_current"
                self._delete_user_sessions_locked(clean_user)
                return "ok"

    def verify_dashboard_user(
        self,
        username: str,
        password: str,
        *,
        now_epoch: float | None = None,
    ) -> DashboardPrincipal | None:
        """Authenticate an active DB dashboard user."""
        verified = self.verify_dashboard_credentials(username, password, now_epoch=now_epoch)
        return verified.principal if verified is not None else None

    def verify_dashboard_credentials(
        self,
        username: str,
        password: str,
        *,
        now_epoch: float | None = None,
    ) -> VerifiedDashboardCredentials | None:
        """Authenticate outside the DB lock and carry the exact verified credential to session creation."""
        clean_user = username.strip() if isinstance(username, str) else ""
        if not clean_user or not isinstance(password, str):
            return None
        with self._lock:
            snapshot = self._conn.execute(
                """
                SELECT user_id, password_hash, is_active
                FROM dashboard_users
                WHERE username = ?
                """,
                (clean_user,),
            ).fetchone()

        if snapshot is None or not snapshot["is_active"]:
            verify_password(password, DUMMY_PASSWORD_HASH)
            return None
        user_id = int(snapshot["user_id"])
        password_hash = str(snapshot["password_hash"])
        if not verify_password(password, password_hash):
            return None

        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            now_utc = _utc_iso(now_val)
            with self._conn:
                cursor = self._conn.execute(
                    """
                    UPDATE dashboard_users
                    SET last_login_utc = ?
                    WHERE user_id = ? AND is_active = 1 AND password_hash = ?
                    """,
                    (now_utc, user_id, password_hash),
                )
                if cursor.rowcount == 0:
                    return None
            fresh = self._conn.execute(
                """
                SELECT username, display_name, role, permissions_json, department
                FROM dashboard_users
                WHERE user_id = ? AND is_active = 1 AND password_hash = ?
                """,
                (user_id, password_hash),
            ).fetchone()
        if fresh is None:
            return None
        return VerifiedDashboardCredentials(self._dashboard_principal_from_row(fresh), password_hash)

    def _dashboard_principal_from_row(self, row: sqlite3.Row) -> DashboardPrincipal:
        role = str(row["role"])
        perms = (
            frozenset(ALL_LIBRARIAN_PERMISSIONS)
            if role == "admin"
            else frozenset(normalize_permissions(self._parse_json_str_list(row["permissions_json"])))
        )
        return DashboardPrincipal(
            username=str(row["username"]),
            display_name=str(row["display_name"]),
            role=role,
            permissions=perms,
            department=row["department"],
            source="roster" if "sso_email" in row.keys() and row["sso_email"] is not None else "db",
        )

    def create_dashboard_sso_session(
        self, sso_username: str, *, ttl_seconds: float, email: str | None = None
    ) -> tuple[DashboardPrincipal, str] | None:
        """Issue a session only for an explicit binding or a verified roster email."""
        try:
            clean_sso = normalize_sso_username(sso_username)
        except SSOUsernameError:
            return None
        if clean_sso is None:
            return None
        clean_email = normalize_staff_email(email) if email is not None else None
        if email is not None and clean_email is None:
            return None

        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            fields = (
                "user_id, username, display_name, role, permissions_json, department, "
                "sso_email, sso_username, is_active, deleted_at_utc"
            )
            username_row = self._conn.execute(
                f"SELECT {fields} FROM dashboard_users WHERE sso_username = ?",
                (clean_sso,),
            ).fetchone()
            email_row = (
                self._conn.execute(
                    f"SELECT {fields} FROM dashboard_users WHERE sso_email = ?",
                    (clean_email,),
                ).fetchone()
                if clean_email is not None
                else None
            )
            if (
                username_row is not None and email_row is not None
                and username_row["user_id"] != email_row["user_id"]
            ):
                return None
            row = email_row or username_row
            if (
                row is None or not row["is_active"] or row["deleted_at_utc"] is not None
                or str(row["username"]).lower() in RESERVED_BOOTSTRAP_USERNAMES
            ):
                return None

            is_roster = row["sso_email"] is not None
            if is_roster:
                if clean_email != row["sso_email"]:
                    return None
                if row["sso_username"] is not None and row["sso_username"] != clean_sso:
                    return None
                if row["sso_username"] is None:
                    self._conn.execute(
                        "UPDATE dashboard_users SET sso_username = ? "
                        "WHERE user_id = ? AND sso_username IS NULL",
                        (clean_sso, row["user_id"]),
                    )
            elif username_row is None or username_row["user_id"] != row["user_id"]:
                return None

            principal = self._dashboard_principal_from_row(row)
            now_val = float(self._clock())
            self._conn.execute(
                "UPDATE dashboard_users SET last_login_utc = ? WHERE user_id = ?",
                (_utc_iso(now_val), row["user_id"]),
            )
            token = self._create_dashboard_session_locked(
                principal.username, principal.role, now_epoch=now_val, ttl_seconds=ttl_seconds
            )
            assert token is not None
            return principal, token

    def create_dashboard_session(
        self,
        username: str,
        role: str,
        *,
        ttl_seconds: float = 12 * 3600,
        now_epoch: float | None = None,
        expected_password_hash: str | None = None,
    ) -> str | None:
        """Issue a session unless the verified DB credential is no longer active."""
        clean_user = username.strip() if isinstance(username, str) else ""
        if not clean_user:
            raise ValueError("username must be non-empty")
        clean_role = role.strip() if isinstance(role, str) else ""
        if clean_role not in VALID_ROLES:
            raise ValueError(f"invalid role: {role!r}")

        with self._lock, self._conn:
            return self._create_dashboard_session_locked(
                clean_user,
                clean_role,
                ttl_seconds=ttl_seconds,
                now_epoch=float(self._clock() if now_epoch is None else now_epoch),
                expected_password_hash=expected_password_hash,
            )

    def _create_dashboard_session_locked(
        self,
        username: str,
        role: str,
        *,
        ttl_seconds: float,
        now_epoch: float,
        expected_password_hash: str | None = None,
    ) -> str | None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        token = generate_session_token()
        expires_at = now_epoch + float(ttl_seconds)
        cursor = self._conn.execute(
            """
            INSERT INTO dashboard_sessions(
                token_hash, username, role, created_at_epoch, expires_at_epoch, last_seen_epoch
            ) SELECT ?, ?, ?, ?, ?, ?
            WHERE ? IS NULL OR EXISTS (
                SELECT 1 FROM dashboard_users
                WHERE username = ? AND is_active = 1 AND password_hash = ?
            )
            """,
            (
                hash_session_token(token), username, role, now_epoch, expires_at, now_epoch,
                expected_password_hash, username, expected_password_hash,
            ),
        )
        return token if cursor.rowcount else None

    def get_dashboard_session(
        self, token: str, *, now_epoch: float | None = None
    ) -> dict[str, Any] | None:
        """Look up a session by raw token; deletes and returns None if expired."""
        if not isinstance(token, str) or not token.strip():
            return None
        token_hash = hash_session_token(token)
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            row = self._conn.execute(
                """
                SELECT token_hash, username, role, expires_at_epoch
                FROM dashboard_sessions
                WHERE token_hash = ?
                """,
                (token_hash,),
            ).fetchone()
            if row is None:
                return None
            expires_at = float(row["expires_at_epoch"])
            if expires_at <= now_val:
                with self._conn:
                    self._conn.execute(
                        "DELETE FROM dashboard_sessions WHERE token_hash = ?",
                        (token_hash,),
                    )
                return None
            return {
                "username": str(row["username"]),
                "role": str(row["role"]),
                "expires_at_epoch": expires_at,
            }

    def delete_dashboard_session(self, token: str) -> None:
        """Delete one session by raw token."""
        if not isinstance(token, str) or not token:
            return
        token_hash = hash_session_token(token)
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "DELETE FROM dashboard_sessions WHERE token_hash = ?",
                    (token_hash,),
                )

    def purge_expired_sessions(self, now_epoch: float | None = None) -> int:
        """Delete all expired sessions and return deleted row count."""
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            with self._conn:
                cursor = self._conn.execute(
                    "DELETE FROM dashboard_sessions WHERE expires_at_epoch <= ?",
                    (now_val,),
                )
                return int(cursor.rowcount)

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

    # ------------------------------------------------------------------
    # Preset Drafts CRUD
    # ------------------------------------------------------------------

    @staticmethod
    def _clean_string_sequence(items: Sequence[str] | Iterable[str], *, deduplicate: bool = False) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in items:
            if not isinstance(item, str):
                continue
            val = item.strip()
            if not val:
                continue
            if deduplicate:
                if val in seen:
                    continue
                seen.add(val)
            cleaned.append(val)
        return cleaned

    def _row_to_preset_draft(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "draft_id": int(row["draft_id"]),
            "source_case_id": int(row["source_case_id"]) if row["source_case_id"] is not None else None,
            "source_event_seq": int(row["source_event_seq"]) if row["source_event_seq"] is not None else None,
            "source_question": str(row["source_question"]),
            "staff_reply": str(row["staff_reply"]),
            "mode": str(row["mode"]),
            "target_preset_id": str(row["target_preset_id"]),
            "preset_id": str(row["preset_id"]),
            "title": str(row["title"]),
            "aliases": self._parse_json_str_list(row["aliases_json"]),
            "applicability": str(row["applicability"]),
            "body": str(row["body"]),
            "revision_note": str(row["revision_note"]),
            "ai_generation_note": str(row["ai_generation_note"]),
            "ai_review_status": str(row["ai_review_status"]),
            "ai_review_reasons": self._parse_json_str_list(row["ai_review_reasons_json"]),
            "ai_review_suggestion": str(row["ai_review_suggestion"]),
            "status": str(row["status"]),
            "created_by": str(row["created_by"]),
            "reviewed_by": str(row["reviewed_by"]),
            "created_at_epoch": float(row["created_at_epoch"]),
            "created_at_utc": str(row["created_at_utc"]),
            "updated_at_epoch": float(row["updated_at_epoch"]),
            "updated_at_utc": str(row["updated_at_utc"]),
            "published_at_utc": row["published_at_utc"],
        }

    def create_preset_draft(
        self,
        *,
        source_case_id: int | None = None,
        source_event_seq: int | None = None,
        source_question: str = "",
        staff_reply: str = "",
        mode: str = "create",
        target_preset_id: str = "",
        preset_id: str = "",
        title: str = "",
        aliases: Sequence[str] = (),
        applicability: str = "",
        body: str = "",
        revision_note: str = "",
        ai_generation_note: str = "",
        created_by: str = "",
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Persist a newly generated `1.` preset template draft."""
        clean_mode = mode.strip() if isinstance(mode, str) else "create"
        if clean_mode not in ("create", "merge"):
            raise ValueError(f"invalid draft mode: {mode!r}")
        aliases_list = self._clean_string_sequence(aliases, deduplicate=True)
        aliases_json = json.dumps(aliases_list, ensure_ascii=False, separators=(",", ":"))
        clean_revision_note = (
            revision_note.replace("\r\n", "\n").replace("\r", "\n").strip()
            if isinstance(revision_note, str)
            else ""
        )

        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            now_utc = _utc_iso(now_val)
            with self._conn:
                cursor = self._conn.execute(
                    """
                    INSERT INTO preset_drafts(
                        source_case_id, source_event_seq, source_question, staff_reply,
                        mode, target_preset_id, preset_id, title, aliases_json,
                        applicability, body, revision_note, ai_generation_note,
                        ai_review_status, ai_review_reasons_json, ai_review_suggestion,
                        status, created_by, reviewed_by,
                        created_at_epoch, created_at_utc, updated_at_epoch, updated_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', '[]', '', 'draft', ?, '', ?, ?, ?, ?)
                    """,
                    (
                        source_case_id,
                        source_event_seq,
                        source_question.strip(),
                        staff_reply.strip(),
                        clean_mode,
                        target_preset_id.strip(),
                        preset_id.strip(),
                        title.strip(),
                        aliases_json,
                        applicability.strip(),
                        body.strip(),
                        clean_revision_note,
                        ai_generation_note.strip(),
                        created_by.strip(),
                        now_val,
                        now_utc,
                        now_val,
                        now_utc,
                    ),
                )
                draft_id = int(cursor.lastrowid)
            row = self._conn.execute(
                "SELECT * FROM preset_drafts WHERE draft_id = ?",
                (draft_id,),
            ).fetchone()
            assert row is not None
            return self._row_to_preset_draft(row)

    def _has_preset_draft_locked(
        self,
        *,
        source_case_id: int | None = None,
        source_event_seq: int | None = None,
        source_question_key: str | None = None,
        statuses: Sequence[str] = _PRESET_DRAFT_DEDUPE_STATUSES,
    ) -> bool:
        clean_statuses = tuple(s.strip() for s in statuses if isinstance(s, str) and s.strip())
        if not clean_statuses:
            return False
        placeholders = ", ".join("?" for _ in clean_statuses)
        if source_case_id is not None:
            row = self._conn.execute(
                f"SELECT 1 FROM preset_drafts WHERE status IN ({placeholders}) AND source_case_id = ? LIMIT 1",
                (*clean_statuses, int(source_case_id)),
            ).fetchone()
            if row is not None:
                return True
        if source_event_seq is not None:
            row = self._conn.execute(
                f"SELECT 1 FROM preset_drafts WHERE status IN ({placeholders}) AND source_event_seq = ? LIMIT 1",
                (*clean_statuses, int(source_event_seq)),
            ).fetchone()
            if row is not None:
                return True
        clean_q_key = normalize_alias_text(source_question_key) if source_question_key else ""
        if clean_q_key:
            cursor = self._conn.execute(
                f"SELECT source_question FROM preset_drafts WHERE status IN ({placeholders}) AND source_question <> ''",
                clean_statuses,
            )
            try:
                for row in cursor:
                    if normalize_alias_text(str(row["source_question"] or "")) == clean_q_key:
                        return True
            finally:
                cursor.close()
        return False

    def has_preset_draft(
        self,
        *,
        source_case_id: int | None = None,
        source_event_seq: int | None = None,
        source_question_key: str | None = None,
        statuses: Sequence[str] = _PRESET_DRAFT_DEDUPE_STATUSES,
    ) -> bool:
        """Return True if any preset draft in ``statuses`` matches case, event, or normalized question."""
        with self._lock:
            return self._has_preset_draft_locked(
                source_case_id=source_case_id,
                source_event_seq=source_event_seq,
                source_question_key=source_question_key,
                statuses=statuses,
            )

    def create_preset_draft_if_absent(
        self,
        *,
        source_case_id: int | None = None,
        source_event_seq: int | None = None,
        source_question_key: str | None = None,
        dedupe_statuses: Sequence[str] = _PRESET_DRAFT_DEDUPE_STATUSES,
        source_question: str = "",
        staff_reply: str = "",
        mode: str = "create",
        target_preset_id: str = "",
        preset_id: str = "",
        title: str = "",
        aliases: Sequence[str] = (),
        applicability: str = "",
        body: str = "",
        revision_note: str = "",
        ai_generation_note: str = "",
        created_by: str = "",
        now_epoch: float | None = None,
    ) -> dict[str, Any] | None:
        """Atomically verify no matching draft exists across ``dedupe_statuses``, then insert."""
        with self._lock:
            if self._has_preset_draft_locked(
                source_case_id=source_case_id,
                source_event_seq=source_event_seq,
                source_question_key=source_question_key,
                statuses=dedupe_statuses,
            ):
                return None
            return self.create_preset_draft(
                source_case_id=source_case_id,
                source_event_seq=source_event_seq,
                source_question=source_question,
                staff_reply=staff_reply,
                mode=mode,
                target_preset_id=target_preset_id,
                preset_id=preset_id,
                title=title,
                aliases=aliases,
                applicability=applicability,
                body=body,
                revision_note=revision_note,
                ai_generation_note=ai_generation_note,
                created_by=created_by,
                now_epoch=now_epoch,
            )

    def get_preset_draft(self, draft_id: int) -> dict[str, Any] | None:
        """Fetch one preset draft by ID."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM preset_drafts WHERE draft_id = ?",
                (int(draft_id),),
            ).fetchone()
            return self._row_to_preset_draft(row) if row is not None else None

    def list_preset_drafts(
        self, *, status: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        """List preset drafts ordered by most recently updated."""
        bounded = max(1, min(limit, 200))
        where_sql = "WHERE status = ?" if status else ""
        params: tuple[Any, ...] = (status, bounded) if status else (bounded,)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM preset_drafts
                {where_sql}
                ORDER BY updated_at_epoch DESC, draft_id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
            return [self._row_to_preset_draft(row) for row in rows]

    def count_preset_drafts_by_status(self) -> dict[str, int]:
        """Return total preset draft counts per status (`draft`, `published`, `rejected`)."""
        counts: dict[str, int] = {"draft": 0, "published": 0, "rejected": 0}
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM preset_drafts GROUP BY status"
            ).fetchall()
        for row in rows:
            st = str(row["status"] or "")
            if st:
                counts[st] = int(row["cnt"] or 0)
        return counts

    def update_preset_draft(
        self,
        draft_id: int,
        *,
        mode: str | None = None,
        target_preset_id: str | None = None,
        preset_id: str | None = None,
        title: str | None = None,
        aliases: Sequence[str] | None = None,
        applicability: str | None = None,
        body: str | None = None,
        revision_note: str | None = None,
        expected_updated_at_epoch: float | None = None,
        now_epoch: float | None = None,
    ) -> dict[str, Any] | None:
        """Edit preset draft fields and reset ai_review_status to 'pending' whenever content changes."""
        if mode is not None:
            clean_mode = mode.strip() if isinstance(mode, str) else ""
            if clean_mode not in ("create", "merge"):
                raise ValueError(f"invalid draft mode: {mode!r}")
        else:
            clean_mode = None

        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM preset_drafts WHERE draft_id = ?",
                (int(draft_id),),
            ).fetchone()
            if existing is None or str(existing["status"]) != "draft":
                return None

            new_mode = clean_mode if clean_mode is not None else str(existing["mode"])
            new_target = (
                target_preset_id.strip() if target_preset_id is not None else str(existing["target_preset_id"])
            )
            new_preset_id = preset_id.strip() if preset_id is not None else str(existing["preset_id"])
            new_title = title.strip() if title is not None else str(existing["title"])
            if aliases is not None:
                new_aliases_list = self._clean_string_sequence(aliases, deduplicate=True)
                new_aliases_json = json.dumps(new_aliases_list, ensure_ascii=False, separators=(",", ":"))
            else:
                new_aliases_json = str(existing["aliases_json"])
            new_applicability = (
                applicability.strip() if applicability is not None else str(existing["applicability"])
            )
            new_body = body.strip() if body is not None else str(existing["body"])
            new_revision_note = (
                revision_note.replace("\r\n", "\n").replace("\r", "\n").strip()
                if revision_note is not None
                else str(existing["revision_note"])
            )

            content_changed = (
                new_mode != str(existing["mode"])
                or new_target != str(existing["target_preset_id"])
                or new_preset_id != str(existing["preset_id"])
                or new_title != str(existing["title"])
                or new_aliases_json != str(existing["aliases_json"])
                or new_applicability != str(existing["applicability"])
                or new_body != str(existing["body"])
                or new_revision_note != str(existing["revision_note"])
            )
            new_review_status = "pending" if content_changed else str(existing["ai_review_status"])
            new_review_reasons = "[]" if content_changed else str(existing["ai_review_reasons_json"])
            new_review_suggestion = "" if content_changed else str(existing["ai_review_suggestion"])

            prev = float(existing["updated_at_epoch"])
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            if now_val <= prev:
                now_val = math.nextafter(prev, math.inf)
            now_utc = _utc_iso(now_val)
            where_sql = "WHERE draft_id = ? AND status = 'draft'"
            params: list[Any] = [
                new_mode,
                new_target,
                new_preset_id,
                new_title,
                new_aliases_json,
                new_applicability,
                new_body,
                new_revision_note,
                new_review_status,
                new_review_reasons,
                new_review_suggestion,
                now_val,
                now_utc,
                int(draft_id),
            ]
            if expected_updated_at_epoch is not None:
                where_sql += " AND updated_at_epoch = ?"
                params.append(float(expected_updated_at_epoch))
            with self._conn:
                cursor = self._conn.execute(
                    f"""
                    UPDATE preset_drafts
                    SET mode = ?,
                        target_preset_id = ?,
                        preset_id = ?,
                        title = ?,
                        aliases_json = ?,
                        applicability = ?,
                        body = ?,
                        revision_note = ?,
                        ai_review_status = ?,
                        ai_review_reasons_json = ?,
                        ai_review_suggestion = ?,
                        updated_at_epoch = ?,
                        updated_at_utc = ?
                    {where_sql}
                    """,
                    tuple(params),
                )
            if cursor.rowcount == 0:
                return None
            row = self._conn.execute(
                "SELECT * FROM preset_drafts WHERE draft_id = ?",
                (int(draft_id),),
            ).fetchone()
            return self._row_to_preset_draft(row) if row is not None else None

    def set_preset_draft_review(
        self,
        draft_id: int,
        *,
        ai_review_status: str,
        reasons: Sequence[str],
        suggestion: str,
        reviewed_by: str = "",
        expected_updated_at_epoch: float | None = None,
        now_epoch: float | None = None,
    ) -> dict[str, Any] | None:
        """Persist deterministic/AI review outcome on a preset draft."""
        clean_status = ai_review_status.strip() if isinstance(ai_review_status, str) else ""
        if not clean_status:
            raise ValueError("ai_review_status must be non-empty")
        reasons_json = json.dumps(
            self._clean_string_sequence(reasons), ensure_ascii=False, separators=(",", ":")
        )
        clean_suggestion = suggestion.strip() if isinstance(suggestion, str) else ""
        clean_reviewer = reviewed_by.strip() if isinstance(reviewed_by, str) else ""
        with self._lock:
            existing = self._conn.execute(
                "SELECT status, reviewed_by, updated_at_epoch FROM preset_drafts WHERE draft_id = ?",
                (int(draft_id),),
            ).fetchone()
            if existing is None or str(existing["status"]) != "draft":
                return None
            final_reviewer = clean_reviewer or str(existing["reviewed_by"])
            prev = float(existing["updated_at_epoch"])
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            if now_val <= prev:
                now_val = math.nextafter(prev, math.inf)
            now_utc = _utc_iso(now_val)
            where_sql = "WHERE draft_id = ? AND status = 'draft'"
            params: list[Any] = [
                clean_status,
                reasons_json,
                clean_suggestion,
                final_reviewer,
                now_val,
                now_utc,
                int(draft_id),
            ]
            if expected_updated_at_epoch is not None:
                where_sql += " AND updated_at_epoch = ?"
                params.append(float(expected_updated_at_epoch))
            with self._conn:
                cursor = self._conn.execute(
                    f"""
                    UPDATE preset_drafts
                    SET ai_review_status = ?,
                        ai_review_reasons_json = ?,
                        ai_review_suggestion = ?,
                        reviewed_by = ?,
                        updated_at_epoch = ?,
                        updated_at_utc = ?
                    {where_sql}
                    """,
                    tuple(params),
                )
            if cursor.rowcount == 0:
                return None
            row = self._conn.execute(
                "SELECT * FROM preset_drafts WHERE draft_id = ?",
                (int(draft_id),),
            ).fetchone()
            return self._row_to_preset_draft(row) if row is not None else None

    def mark_preset_draft_published(
        self,
        draft_id: int,
        *,
        reviewed_by: str = "",
        expected_updated_at_epoch: float | None = None,
        now_epoch: float | None = None,
    ) -> dict[str, Any] | None:
        """Mark a preset draft as published and record published_at_utc."""
        clean_reviewer = reviewed_by.strip() if isinstance(reviewed_by, str) else ""
        with self._lock:
            existing = self._conn.execute(
                "SELECT status, reviewed_by, updated_at_epoch FROM preset_drafts WHERE draft_id = ?",
                (int(draft_id),),
            ).fetchone()
            if existing is None or str(existing["status"]) != "draft":
                return None
            final_reviewer = clean_reviewer or str(existing["reviewed_by"])
            prev = float(existing["updated_at_epoch"])
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            if now_val <= prev:
                now_val = math.nextafter(prev, math.inf)
            now_utc = _utc_iso(now_val)
            where_sql = "WHERE draft_id = ? AND status = 'draft'"
            params: list[Any] = [final_reviewer, now_utc, now_val, now_utc, int(draft_id)]
            if expected_updated_at_epoch is not None:
                where_sql += " AND updated_at_epoch = ?"
                params.append(float(expected_updated_at_epoch))
            with self._conn:
                cursor = self._conn.execute(
                    f"""
                    UPDATE preset_drafts
                    SET status = 'published',
                        reviewed_by = ?,
                        published_at_utc = ?,
                        updated_at_epoch = ?,
                        updated_at_utc = ?
                    {where_sql}
                    """,
                    tuple(params),
                )
            if cursor.rowcount == 0:
                return None
            row = self._conn.execute(
                "SELECT * FROM preset_drafts WHERE draft_id = ?",
                (int(draft_id),),
            ).fetchone()
            return self._row_to_preset_draft(row) if row is not None else None

    def reject_preset_draft(
        self,
        draft_id: int,
        *,
        reviewed_by: str = "",
        reason: str = "",
        expected_updated_at_epoch: float | None = None,
        now_epoch: float | None = None,
    ) -> dict[str, Any] | None:
        """Mark a preset draft as rejected and optionally append a rejection reason."""
        clean_reviewer = reviewed_by.strip() if isinstance(reviewed_by, str) else ""
        clean_reason = reason.strip() if isinstance(reason, str) else ""
        with self._lock:
            existing = self._conn.execute(
                "SELECT status, reviewed_by, ai_review_reasons_json, updated_at_epoch FROM preset_drafts WHERE draft_id = ?",
                (int(draft_id),),
            ).fetchone()
            if existing is None or str(existing["status"]) != "draft":
                return None
            final_reviewer = clean_reviewer or str(existing["reviewed_by"])
            reasons = self._parse_json_str_list(existing["ai_review_reasons_json"])
            if clean_reason and clean_reason not in reasons:
                reasons.append(clean_reason)
            reasons_json = json.dumps(reasons, ensure_ascii=False, separators=(",", ":"))
            prev = float(existing["updated_at_epoch"])
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            if now_val <= prev:
                now_val = math.nextafter(prev, math.inf)
            now_utc = _utc_iso(now_val)
            where_sql = "WHERE draft_id = ? AND status = 'draft'"
            params: list[Any] = [final_reviewer, reasons_json, now_val, now_utc, int(draft_id)]
            if expected_updated_at_epoch is not None:
                where_sql += " AND updated_at_epoch = ?"
                params.append(float(expected_updated_at_epoch))
            with self._conn:
                cursor = self._conn.execute(
                    f"""
                    UPDATE preset_drafts
                    SET status = 'rejected',
                        reviewed_by = ?,
                        ai_review_reasons_json = ?,
                        updated_at_epoch = ?,
                        updated_at_utc = ?
                    {where_sql}
                    """,
                    tuple(params),
                )
            if cursor.rowcount == 0:
                return None
            row = self._conn.execute(
                "SELECT * FROM preset_drafts WHERE draft_id = ?",
                (int(draft_id),),
            ).fetchone()
            return self._row_to_preset_draft(row) if row is not None else None

    # ------------------------------------------------------------------
    # Service / API health-check persistence & monitor snapshots
    # ------------------------------------------------------------------

    def record_cloud_heartbeat(self) -> None:
        """Persist a heartbeat using the relay's clock."""
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO schema_meta(key, value) VALUES ('cloud_heartbeat_epoch', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                WHERE CAST(excluded.value AS REAL) > CAST(schema_meta.value AS REAL)
                """,
                (str(self._clock()),),
            )

    def cloud_activity_epochs(self) -> tuple[float, float]:
        """Return the latest heartbeat and retained cloud inbound times, or zero for either missing value."""
        with self._lock:
            heartbeat, inbound = self._conn.execute(
                """
                SELECT COALESCE((SELECT value FROM schema_meta WHERE key = 'cloud_heartbeat_epoch'), 0.0),
                       COALESCE((SELECT received_at_epoch FROM inbound_events
                                 WHERE transport = 'cloud' ORDER BY received_at_epoch DESC LIMIT 1), 0.0)
                """
            ).fetchone()
        return float(heartbeat), float(inbound)

    @staticmethod
    def _row_to_health_check(row: sqlite3.Row) -> ServiceHealthCheckSnapshot:
        raw_detail = row["detail_json"] if "detail_json" in row.keys() else "{}"
        detail: dict[str, Any] = {}
        if isinstance(raw_detail, str) and raw_detail.strip():
            try:
                parsed = json.loads(raw_detail)
                if isinstance(parsed, dict):
                    detail = parsed
            except ValueError:
                detail = {}
        raw_latency = row["latency_ms"]
        raw_http = row["http_status"]
        return ServiceHealthCheckSnapshot(
            check_id=int(row["check_id"]),
            service_key=str(row["service_key"]),
            probe_mode=str(row["probe_mode"]),
            status=str(row["status"]),
            latency_ms=int(raw_latency) if raw_latency is not None else None,
            http_status=int(raw_http) if raw_http is not None else None,
            error_code=str(row["error_code"] or ""),
            summary=str(row["summary"] or ""),
            detail=detail,
            checked_at_epoch=float(row["checked_at_epoch"]),
            checked_at_utc=str(row["checked_at_utc"]),
        )

    def record_service_health_checks(
        self,
        items: Sequence[dict[str, Any]],
    ) -> list[ServiceHealthCheckSnapshot]:
        """Persist a batch of health probe outcomes atomically."""
        if not items:
            return []
        saved: list[ServiceHealthCheckSnapshot] = []
        with self._lock:
            with self._conn:
                for item in items:
                    clean_key = str(item.get("service_key", "")).strip()
                    clean_status = str(item.get("status", "")).strip().lower()
                    clean_mode = str(item.get("probe_mode", "light")).strip().lower()
                    if not clean_key:
                        raise ValueError("service_key must be non-empty")
                    if clean_status not in VALID_HEALTH_STATUSES:
                        raise ValueError(f"unsupported health status: {clean_status!r}")
                    if clean_mode not in VALID_PROBE_MODES:
                        raise ValueError(f"unsupported probe mode: {clean_mode!r}")
                    raw_epoch = item.get("checked_at_epoch")
                    now_val = float(self._clock() if raw_epoch is None else raw_epoch)
                    now_utc = _utc_iso(now_val)
                    raw_lat = item.get("latency_ms")
                    safe_latency = max(0, int(raw_lat)) if raw_lat is not None else None
                    raw_http = item.get("http_status")
                    safe_http = int(raw_http) if raw_http is not None else None
                    clean_err = str(item.get("error_code", "") or "").strip()[:120]
                    clean_summary = str(item.get("summary", "") or "").strip()[:500]
                    detail_val = item.get("detail")
                    detail_dict = detail_val if isinstance(detail_val, dict) else {}
                    detail_json = json.dumps(detail_dict, ensure_ascii=False, separators=(",", ":"))
                    cur = self._conn.execute(
                        """
                        INSERT INTO service_health_checks (
                            service_key, probe_mode, status, latency_ms, http_status,
                            error_code, summary, detail_json, checked_at_epoch, checked_at_utc
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            clean_key,
                            clean_mode,
                            clean_status,
                            safe_latency,
                            safe_http,
                            clean_err,
                            clean_summary,
                            detail_json,
                            now_val,
                            now_utc,
                        ),
                    )
                    saved.append(
                        ServiceHealthCheckSnapshot(
                            check_id=int(cur.lastrowid),
                            service_key=clean_key,
                            probe_mode=clean_mode,
                            status=clean_status,
                            latency_ms=safe_latency,
                            http_status=safe_http,
                            error_code=clean_err,
                            summary=clean_summary,
                            detail=dict(detail_dict),
                            checked_at_epoch=now_val,
                            checked_at_utc=now_utc,
                        )
                    )
        return saved

    def purge_expired_health_checks(
        self,
        *,
        retention_seconds: float = DEFAULT_HEALTH_CHECK_RETENTION_SECONDS,
        now_epoch: float | None = None,
    ) -> int:
        """Delete health check records older than `retention_seconds`."""
        now_val = float(self._clock() if now_epoch is None else now_epoch)
        cutoff = now_val - max(60.0, float(retention_seconds))
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    "DELETE FROM service_health_checks WHERE checked_at_epoch < ?",
                    (cutoff,),
                )
                return int(cur.rowcount or 0)

    def quick_health_check(self, *, deep: bool = False) -> dict[str, Any]:
        """Verify SQLite read/write access, file sizes, and optional PRAGMA quick_check."""
        started = time.monotonic()
        with self._lock:
            one = self._conn.execute("SELECT 1").fetchone()
            journal_mode = str(self._conn.execute("PRAGMA journal_mode").fetchone()[0])
            integrity = "skipped"
            if deep:
                check_row = self._conn.execute("PRAGMA quick_check(1)").fetchone()
                integrity = str(check_row[0]) if check_row is not None else "unknown"
            schema_ver_row = self._conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'schema_version'"
            ).fetchone()
            schema_ver = str(schema_ver_row["value"]) if schema_ver_row is not None else str(SCHEMA_VERSION)
            self._conn.execute("SAVEPOINT monitor_write_probe")
            try:
                self._conn.execute("INSERT INTO main.schema_meta VALUES ('_monitor_write_probe', '')")
            finally:
                # SQLite may already roll back the transaction on a write error.
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK TO monitor_write_probe")
                    self._conn.execute("RELEASE monitor_write_probe")
        duration_ms = round((time.monotonic() - started) * 1000)
        db_bytes = self.db_path.stat().st_size if self.db_path.exists() else 0
        wal_path = Path(f"{self.db_path}-wal")
        wal_bytes = wal_path.stat().st_size if wal_path.exists() else 0
        ok = bool(one is not None and one[0] == 1 and (not deep or integrity.lower() == "ok"))
        return {
            "ok": ok,
            "latency_ms": duration_ms,
            "journal_mode": journal_mode,
            "integrity": integrity,
            "schema_version": schema_ver,
            "db_size_bytes": db_bytes,
            "wal_size_bytes": wal_bytes,
        }

    def dashboard_service_monitor_snapshot(
        self,
        service_keys: Sequence[str],
        *,
        history_limit: int = 36,
        window_seconds: float = 86400.0,
        recent_limit: int = 40,
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Aggregate per-service latest status, recent history strip, 24h uptime/latency, and live runtime errors."""
        now_val = float(self._clock() if now_epoch is None else now_epoch)
        cutoff = now_val - max(60.0, float(window_seconds))
        hist_lim = max(1, min(int(history_limit), 120))
        rec_lim = max(1, min(int(recent_limit), 200))

        latest_by_service: dict[str, dict[str, Any] | None] = {}
        history_by_service: dict[str, list[dict[str, Any]]] = {}
        stats_24h_by_service: dict[str, dict[str, Any]] = {}

        with self._lock:
            for key in service_keys:
                clean_key = str(key).strip()
                if not clean_key:
                    continue
                hist_rows = self._conn.execute(
                    """
                    SELECT * FROM service_health_checks
                    WHERE service_key = ?
                    ORDER BY checked_at_epoch DESC, check_id DESC
                    LIMIT ?
                    """,
                    (clean_key, hist_lim),
                ).fetchall()
                hist_items = [self._row_to_health_check(r).to_dict() for r in hist_rows]
                latest_by_service[clean_key] = hist_items[0] if hist_items else None
                hist_items.reverse()
                history_by_service[clean_key] = hist_items

                win_rows = self._conn.execute(
                    """
                    SELECT status, latency_ms FROM service_health_checks
                    WHERE service_key = ? AND checked_at_epoch >= ?
                    """,
                    (clean_key, cutoff),
                ).fetchall()
                counts = {"ok": 0, "degraded": 0, "down": 0, "unconfigured": 0}
                latencies: list[int] = []
                for wr in win_rows:
                    st = str(wr["status"])
                    if st in counts:
                        counts[st] += 1
                    lat = wr["latency_ms"]
                    if lat is not None and st != "unconfigured":
                        latencies.append(int(lat))
                active_total = counts["ok"] + counts["degraded"] + counts["down"]
                uptime_pct = (
                    round((counts["ok"] + counts["degraded"]) * 100.0 / active_total, 2)
                    if active_total > 0
                    else None
                )
                latencies.sort()
                n_lat = len(latencies)
                avg_lat = round(sum(latencies) / n_lat) if n_lat else None
                min_lat = latencies[0] if n_lat else None
                max_lat = latencies[-1] if n_lat else None
                if n_lat == 0:
                    p50_lat = None
                elif n_lat % 2 == 1:
                    p50_lat = latencies[n_lat // 2]
                else:
                    p50_lat = round((latencies[n_lat // 2 - 1] + latencies[n_lat // 2]) / 2)
                stats_24h_by_service[clean_key] = {
                    "total": len(win_rows),
                    "active_total": active_total,
                    "ok": counts["ok"],
                    "degraded": counts["degraded"],
                    "down": counts["down"],
                    "unconfigured": counts["unconfigured"],
                    "uptime_pct": uptime_pct,
                    "avg_latency_ms": avg_lat,
                    "min_latency_ms": min_lat,
                    "max_latency_ms": max_lat,
                    "p50_latency_ms": p50_lat,
                }

            recent_rows = self._conn.execute(
                """
                SELECT * FROM service_health_checks
                ORDER BY checked_at_epoch DESC, check_id DESC
                LIMIT ?
                """,
                (rec_lim,),
            ).fetchall()
            recent_checks = [self._row_to_health_check(r).to_dict() for r in recent_rows]

            incident_rows = self._conn.execute(
                """
                SELECT * FROM service_health_checks
                WHERE status IN ('down', 'degraded')
                ORDER BY checked_at_epoch DESC, check_id DESC
                LIMIT ?
                """,
                (rec_lim,),
            ).fetchall()
            recent_incidents = [self._row_to_health_check(r).to_dict() for r in incident_rows]

            outbound_anomalies = {
                row["status"]: int(row["cnt"])
                for row in self._conn.execute(
                    """
                    SELECT status, COUNT(*) AS cnt FROM outbound_replies
                    WHERE status IN ('failed', 'unknown') AND created_at_epoch BETWEEN ? AND ?
                    GROUP BY status
                    """,
                    (cutoff, now_val),
                )
            }
            outbound_failed_24h = outbound_anomalies.get("failed", 0)
            outbound_unknown_24h = outbound_anomalies.get("unknown", 0)
            placeholders = ",".join("?" for _ in _RUNTIME_INFRA_STAGE_PATHS)
            triage_err_row = self._conn.execute(
                f"""
                SELECT
                    COALESCE(SUM(CASE WHEN stage_path IN ({placeholders}) THEN 1 ELSE 0 END), 0) AS triage_infra,
                    COALESCE(
                        SUM(
                            CASE
                                WHEN decision_route IN ('error', 'timeout') OR decision_route LIKE 'error:%' THEN 1
                                ELSE 0
                            END
                        ),
                        0
                    ) AS decision_err,
                    COUNT(*) AS combined_err
                FROM triage_runs
                WHERE created_at_epoch >= ?
                  AND (
                      stage_path IN ({placeholders})
                      OR decision_route IN ('error', 'timeout')
                      OR decision_route LIKE 'error:%'
                  )
                """,
                (*_RUNTIME_INFRA_STAGE_PATHS, cutoff, *_RUNTIME_INFRA_STAGE_PATHS),
            ).fetchone()
            triage_infra_24h = int(triage_err_row["triage_infra"]) if triage_err_row is not None else 0
            decision_error_24h = int(triage_err_row["decision_err"]) if triage_err_row is not None else 0
            triage_combined_24h = int(triage_err_row["combined_err"]) if triage_err_row is not None else 0

        return {
            "generated_at_epoch": now_val,
            "generated_at_utc": _utc_iso(now_val),
            "window_seconds": float(window_seconds),
            "latest_by_service": latest_by_service,
            "history_by_service": history_by_service,
            "stats_24h_by_service": stats_24h_by_service,
            "recent_checks": recent_checks,
            "recent_incidents": recent_incidents,
            "runtime_errors_24h": {
                "outbound_failed_24h": outbound_failed_24h,
                "outbound_unknown_24h": outbound_unknown_24h,
                "triage_infra_fallback_24h": triage_infra_24h,
                "decision_errors_24h": decision_error_24h,
                "total_runtime_errors_24h": outbound_failed_24h + outbound_unknown_24h + triage_combined_24h,
            },
        }

    def get_open_case_counts(self, *, department: str | None = None) -> dict[str, int]:
        """Return lightweight counts of currently open manual-reply cases (zero PII)."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS open_total,
                    COALESCE(SUM(CASE WHEN case_kind = 'emergency' THEN 1 ELSE 0 END), 0) AS open_emergency
                FROM staff_cases
                WHERE status = 'open' AND (? IS NULL OR department = ?)
                """,
                (department, department),
            ).fetchone()
            total = int(row["open_total"]) if row is not None else 0
            emergency = int(row["open_emergency"]) if row is not None else 0
            return {
                "open_count": total,
                "emergency_count": emergency,
                "todo_count": max(0, total - emergency),
            }

    def get_librarian_case_queue_position(
        self, case_id: int, *, department: str | None = None, page_size: int = 50
    ) -> dict[str, int | str] | None:
        """Return an accessible case's queue and one-based page in queue order."""
        case_id = int(case_id)
        page_size = max(1, min(100, int(page_size)))
        with self._lock:
            row = self._conn.execute(
                """SELECT status, case_kind, created_at_epoch, updated_at_epoch FROM staff_cases
                   WHERE case_id = ? AND (? IS NULL OR department = ?)""",
                (case_id, department, department),
            ).fetchone()
            if row is None:
                return None

            if row["status"] in ("replied", "closed", "ignored"):
                updated = row["updated_at_epoch"]
                rank = self._conn.execute(
                    """SELECT COUNT(*) FROM staff_cases
                       WHERE status IN ('replied', 'closed', 'ignored') AND (? IS NULL OR department = ?)
                         AND (updated_at_epoch > ? OR (updated_at_epoch = ? AND case_id >= ?))""",
                    (department, department, updated, updated, case_id),
                ).fetchone()[0]
                return {"queue": "closed", "page": (rank - 1) // page_size + 1}
            if row["status"] != "open":
                return None

            split_emergency = department in (None, "circulation")
            is_emergency = row["case_kind"] == "emergency"
            queue = "emergency" if split_emergency and is_emergency else "cases"
            where_kind = (
                " AND case_kind = 'emergency'" if queue == "emergency"
                else " AND case_kind <> 'emergency'" if split_emergency
                else ""
            )
            rank = int(self._conn.execute(
                f"""SELECT COUNT(*) FROM staff_cases
                    WHERE status = 'open' AND (? IS NULL OR department = ?){where_kind}
                      AND (created_at_epoch < ? OR (created_at_epoch = ? AND case_id <= ?))""",
                (department, department, row["created_at_epoch"], row["created_at_epoch"], case_id),
            ).fetchone()[0])
            return {"queue": queue, "page": (rank - 1) // page_size + 1}

    def poll_department_notifications(
        self, department: str, *, after_id: int | None = None, limit: int = 20,
    ) -> dict[str, Any]:
        """Return only current department cases, including transfers since the cursor."""
        limit = max(1, min(50, int(limit)))
        with self._lock:
            now_dt = _epoch_to_utc8(float(self._clock()))
            counts = self._conn.execute(
                """SELECT COUNT(*) AS total,
                          COALESCE(SUM(case_kind = 'emergency'), 0) AS emergency
                   FROM staff_cases WHERE department = ? AND status = 'open'""",
                (department,),
            ).fetchone()
            latest = int(self._conn.execute(
                "SELECT COALESCE(MAX(item_id), 0) FROM staff_case_messages"
            ).fetchone()[0])
            rows = []
            if after_id is not None:
                rows = self._conn.execute(
                    """SELECT m.item_id, m.case_id, m.event_seq, m.content, m.sender_role,
                              m.created_at_epoch, m.created_at_utc, c.case_kind, c.summary, c.status
                       FROM staff_case_messages m JOIN staff_cases c ON c.case_id = m.case_id
                       WHERE m.item_id > ? AND c.department = ?
                         AND ((m.sender_role = 'reader' AND c.status = 'open')
                              OR (m.sender_role = 'transfer' AND m.content = ?))
                       ORDER BY m.item_id LIMIT ?""",
                    (max(0, int(after_id)), department, department, limit + 1),
                ).fetchall()
            has_more = len(rows) > limit
            items = []
            for row in rows[:limit]:
                transferred = row["sender_role"] == "transfer"
                case_id = int(row["case_id"])
                case_kind = str(row["case_kind"])
                reason_code, reason_label = ("transferred", "工单转入") if transferred else ("followup", "读者留言")
                reason_hint = ""
                if department == "circulation" and case_kind == "emergency" and row["status"] == "open":
                    reason_code, label, reason_hint = classify_notification_reason(case_kind=case_kind)
                    reason_label = f"{label} · {reason_label}"
                items.append({
                    "notification_id": int(row["item_id"]),
                    "case_id": case_id,
                    "event_seq": int(row["event_seq"]) if row["event_seq"] is not None else None,
                    "case_kind": case_kind,
                    "reason_code": reason_code,
                    "reason_label": reason_label,
                    "reason_hint": reason_hint,
                    "stage_path": "",
                    "summary": truncate_notification_text(str(row["summary"]), limit=80),
                    "message_preview": truncate_notification_text(str(row["summary"] if transferred else row["content"] or row["summary"]), limit=120),
                    "created_hm": _epoch_to_utc8(float(row["created_at_epoch"])).strftime("%H:%M"),
                    "created_at_utc": str(row["created_at_utc"]),
                    "target_url": build_case_target_url(case_id),
                })
            if has_more and items:
                latest = items[-1]["notification_id"]
            total = int(counts["total"])
            emergency = int(counts["emergency"])
            return {
                "latest_id": latest, "has_more": has_more, "open_count": total,
                "emergency_count": emergency, "todo_count": total - emergency,
                "server_time_utc8": now_dt.strftime("%H:%M:%S"), "items": items,
            }

    def poll_manual_reply_notifications(
        self,
        *,
        after_id: int | None = None,
        limit: int = 20,
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Return incremental manual-reply alert items (fallback/staff/emergency/followup) with zero PII.

        When `after_id` is None, initializes the client cursor (`latest_id`) and current open counts
        without returning historical items. When `after_id` is an integer, returns reader messages
        with `staff_case_messages.item_id > after_id` whose associated `staff_cases.status` is still
        `'open'`.
        """
        clamped_limit = max(1, min(50, int(limit)))
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            now_dt = _epoch_to_utc8(now_val)
            counts_row = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS open_total,
                    COALESCE(SUM(CASE WHEN case_kind = 'emergency' THEN 1 ELSE 0 END), 0) AS open_emergency
                FROM staff_cases
                WHERE status = 'open'
                """
            ).fetchone()
            open_count = int(counts_row["open_total"]) if counts_row is not None else 0
            emergency_count = int(counts_row["open_emergency"]) if counts_row is not None else 0
            todo_count = max(0, open_count - emergency_count)

            latest_row = self._conn.execute(
                """
                SELECT COALESCE(MAX(item_id), 0) AS latest_id
                FROM staff_case_messages
                WHERE sender_role = 'reader'
                """
            ).fetchone()
            latest_id = int(latest_row["latest_id"]) if latest_row is not None else 0

            items: list[dict[str, Any]] = []
            has_more = False
            if after_id is not None:
                cursor_val = max(0, int(after_id))
                rows = self._conn.execute(
                    """
                    SELECT
                        scm.item_id,
                        scm.case_id,
                        scm.batch_id,
                        scm.event_seq,
                        scm.content,
                        scm.created_at_epoch,
                        scm.created_at_utc,
                        sc.case_kind,
                        sc.summary,
                        (
                            SELECT COUNT(*)
                            FROM staff_case_messages prev
                            WHERE prev.case_id = scm.case_id
                              AND prev.sender_role = 'reader'
                              AND prev.item_id <= scm.item_id
                        ) AS reader_msg_index,
                        COALESCE(
                            (
                                SELECT tr.stage_path
                                FROM triage_runs tr
                                WHERE scm.batch_id IS NOT NULL AND tr.batch_id = scm.batch_id
                                ORDER BY tr.run_id DESC
                                LIMIT 1
                            ),
                            (
                                SELECT tr.stage_path
                                FROM triage_runs tr
                                WHERE tr.staff_case_id = scm.case_id
                                ORDER BY tr.run_id DESC
                                LIMIT 1
                            ),
                            ''
                        ) AS stage_path
                    FROM staff_case_messages scm
                    JOIN staff_cases sc ON sc.case_id = scm.case_id
                    WHERE scm.item_id > ?
                      AND scm.sender_role = 'reader'
                      AND sc.status = 'open'
                    ORDER BY scm.item_id ASC
                    LIMIT ?
                    """,
                    (cursor_val, clamped_limit + 1),
                ).fetchall()
                has_more = len(rows) > clamped_limit
                rows = rows[:clamped_limit]
                for row in rows:
                    case_id = int(row["case_id"])
                    case_kind = str(row["case_kind"] or "staff_todo")
                    stage_path = str(row["stage_path"] or "")
                    reader_msg_index = int(row["reader_msg_index"] or 1)
                    reason_code, reason_label, reason_hint = classify_notification_reason(
                        case_kind=case_kind,
                        stage_path=stage_path,
                        reader_msg_index=reader_msg_index,
                    )
                    created_dt = _epoch_to_utc8(float(row["created_at_epoch"]))
                    items.append(
                        {
                            "notification_id": int(row["item_id"]),
                            "case_id": case_id,
                            "event_seq": int(row["event_seq"]) if row["event_seq"] is not None else None,
                            "case_kind": case_kind,
                            "reason_code": reason_code,
                            "reason_label": reason_label,
                            "reason_hint": reason_hint,
                            "stage_path": stage_path,
                            "summary": truncate_notification_text(str(row["summary"] or ""), limit=80),
                            "message_preview": truncate_notification_text(
                                str(row["content"] or row["summary"] or ""),
                                limit=120,
                            ),
                            "created_hm": created_dt.strftime("%H:%M"),
                            "created_at_utc": str(row["created_at_utc"] or ""),
                            "target_url": build_case_target_url(case_id),
                        }
                    )
                if has_more and items:
                    latest_id = items[-1]["notification_id"]

        return {
            "latest_id": latest_id,
            "has_more": has_more,
            "open_count": open_count,
            "emergency_count": emergency_count,
            "todo_count": todo_count,
            "server_time_utc8": now_dt.strftime("%H:%M:%S"),
            "items": items,
        }

    def poll_inbound_message_notifications(
        self,
        *,
        department: str | None = None,
        after_seq: int | None = None,
        limit: int = 20,
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Return incremental reader inbound messages for Level-1 notifications with zero PII.

        Excludes WeChat non-message event pushes (e.g., menu VIEW) and masks `gray_enroll`
        passphrase content identically to the librarian inbox.
        """
        clamped_limit = max(1, min(50, int(limit)))
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            base_clauses = [
                "ie.reader_id <> ''",
                "LOWER(ie.msg_type) <> 'event'",
                "ie.event = ''",
                "(ie.expires_at_epoch IS NULL OR ie.expires_at_epoch > ?)",
            ]
            base_params: list[Any] = [now_val]
            if self.retention_seconds > 0:
                base_clauses.append("ie.received_at_epoch >= ?")
                base_params.append(now_val - self.retention_seconds)
            if department is not None:
                base_clauses.append(
                    """COALESCE((SELECT c.department FROM staff_cases c
                       WHERE c.case_id = COALESCE(ie.staff_case_id,
                           (SELECT mb.staff_case_id FROM merge_batches mb WHERE mb.batch_id = ie.batch_id),
                           (SELECT m.case_id FROM staff_case_messages m WHERE m.event_seq = ie.seq ORDER BY m.item_id DESC LIMIT 1),
                           (SELECT sc.case_id FROM staff_cases sc WHERE sc.source_event_seq = ie.seq ORDER BY sc.case_id DESC LIMIT 1)
                       )), 'circulation') = ?"""
                )
                base_params.append(department)
            where_base = " AND ".join(base_clauses)

            latest_row = self._conn.execute(
                f"""
                SELECT ie.seq
                FROM inbound_events AS ie
                WHERE {where_base}
                ORDER BY ie.seq DESC
                LIMIT 1
                """,
                tuple(base_params),
            ).fetchone()
            latest_seq = int(latest_row["seq"]) if latest_row is not None else 0

            items: list[dict[str, Any]] = []
            has_more = False
            if after_seq is not None:
                cursor_val = max(0, int(after_seq))
                rows = self._conn.execute(
                    f"""
                    SELECT
                        ie.seq,
                        ie.msg_type,
                        ie.content,
                        ie.filter_category,
                        ie.filter_reason,
                        ie.link_meta_json,
                        ie.staff_case_id,
                        ie.received_at_epoch,
                        ie.received_at_utc
                    FROM inbound_events AS ie
                    WHERE ie.seq > ?
                      AND {where_base}
                    ORDER BY ie.seq ASC
                    LIMIT ?
                    """,
                    (cursor_val, *base_params, clamped_limit + 1),
                ).fetchall()
                has_more = len(rows) > clamped_limit
                rows = rows[:clamped_limit]
                for row in rows:
                    seq = int(row["seq"])
                    msg_type = str(row["msg_type"] or "text")
                    filter_category = str(row["filter_category"] or "")
                    filter_reason = str(row["filter_reason"] or "").strip()
                    staff_case_id = (
                        int(row["staff_case_id"]) if row["staff_case_id"] is not None else None
                    )
                    reason_code, reason_label, preview = classify_inbound_notification(
                        msg_type=msg_type,
                        filter_category=filter_category,
                        content=str(row["content"] or ""),
                        filter_reason=filter_reason,
                    )
                    mtype_lower = msg_type.strip().lower()
                    if filter_reason == "wechat_unsupported_placeholder":
                        preview = "表情包或微信暂不支持的消息"
                    elif mtype_lower == "link":
                        lmeta = parse_link_metadata_json(row["link_meta_json"])
                        ltitle = (lmeta.get("title") or "").strip() if lmeta else ""
                        preview = (
                            truncate_notification_text(f"[链接] {ltitle}", limit=120)
                            if ltitle
                            else "[链接消息]"
                        )
                    elif mtype_lower == "image":
                        preview = "[图片消息]"
                    received_dt = _epoch_to_utc8(float(row["received_at_epoch"]))
                    items.append(
                        {
                            "seq": seq,
                            "msg_type": msg_type,
                            "filter_category": filter_category,
                            "staff_case_id": staff_case_id,
                            "reason_code": reason_code,
                            "reason_label": reason_label,
                            "message_preview": preview,
                            "received_hm": received_dt.strftime("%H:%M"),
                            "received_at_utc": str(row["received_at_utc"] or ""),
                            "target_url": (
                                build_case_target_url(staff_case_id)
                                if staff_case_id is not None
                                else build_inbox_target_url(seq)
                            ),
                        }
                    )
                if has_more and items:
                    latest_seq = items[-1]["seq"]

        return {
            "latest_seq": latest_seq,
            "has_more": has_more,
            "items": items,
        }

    @staticmethod
    def _is_uncovered_down(status: Any, raw_detail: Any) -> bool:
        if str(status or "").strip().lower() != "down":
            return False
        if isinstance(raw_detail, str) and raw_detail.strip():
            try:
                parsed = json.loads(raw_detail)
                if isinstance(parsed, dict) and parsed.get("has_fallback"):
                    return False
            except ValueError:
                pass
        return True

    def poll_service_down_notifications(
        self,
        *,
        after_check_id: int | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        """Return incremental service-down alerts (transitions into `down` without fallback).

        - Only `status = 'down'` emits alerts; `degraded` / `ok` / `unconfigured` never notify.
        - Checks with `detail.has_fallback == True` are skipped (fallback covers the outage).
        - Only an ongoing uncovered outage can notify, once at the start of its streak.
        """
        clamped_limit = max(1, min(20, int(limit)))
        service_names = {
            "wechat_api": "微信公众平台 API",
            "decision_api": "决策路由 API",
            "rag_llm_api": "RAG 问答模型 API",
            "rag_embedding_api": "RAG Embedding API",
            "cloud_hosting": "微信云托管转发服务",
            "sqlite_store": "SQLite 存储",
            "rag_index": "RAG 向量索引",
            "relay_pipeline": "消息合批与调度管道",
        }
        with self._lock:
            latest_row = self._conn.execute(
                "SELECT COALESCE(MAX(check_id), 0) AS latest_check_id FROM service_health_checks"
            ).fetchone()
            latest_check_id = int(latest_row["latest_check_id"]) if latest_row is not None else 0

            items: list[dict[str, Any]] = []
            has_more = False
            if after_check_id is not None:
                scan_cursor = max(0, int(after_check_id))
                batch_size = 500
                prev_uncovered_down: dict[str, bool] = {}
                active_alerts: dict[str, sqlite3.Row] = {}
                while scan_cursor < latest_check_id:
                    rows = self._conn.execute(
                        """
                        SELECT
                            check_id,
                            service_key,
                            status,
                            error_code,
                            summary,
                            detail_json,
                            checked_at_epoch,
                            checked_at_utc
                        FROM service_health_checks
                        WHERE check_id > ?
                          AND check_id <= ?
                        ORDER BY check_id ASC
                        LIMIT ?
                        """,
                        (scan_cursor, latest_check_id, batch_size),
                    ).fetchall()
                    if not rows:
                        break
                    for row in rows:
                        check_id = int(row["check_id"])
                        scan_cursor = check_id
                        service_key = str(row["service_key"] or "").strip()
                        is_uncovered_down = self._is_uncovered_down(row["status"], row["detail_json"])
                        if not is_uncovered_down:
                            prev_uncovered_down[service_key] = False
                            active_alerts.pop(service_key, None)
                            continue
                        if service_key not in prev_uncovered_down:
                            # Seed prior alertable state once per service_key to avoid per-row O(N^2) lookups.
                            prev_row = self._conn.execute(
                                """
                                SELECT status, detail_json
                                FROM service_health_checks
                                WHERE service_key = ? AND check_id < ?
                                ORDER BY check_id DESC
                                LIMIT 1
                                """,
                                (service_key, check_id),
                            ).fetchone()
                            prev_uncovered_down[service_key] = (
                                self._is_uncovered_down(prev_row["status"], prev_row["detail_json"])
                                if prev_row is not None
                                else False
                            )
                        if not prev_uncovered_down[service_key]:
                            active_alerts[service_key] = row
                            prev_uncovered_down[service_key] = True
                    if len(rows) < batch_size:
                        break

                # Paginate only after later checks have had a chance to cancel stale alerts.
                has_more = len(active_alerts) > clamped_limit
                for service_key, row in active_alerts.items():
                    if len(items) == clamped_limit:
                        break
                    checked_dt = _epoch_to_utc8(float(row["checked_at_epoch"]))
                    svc_name = service_names.get(service_key, service_key or "未知服务")
                    summary = truncate_notification_text(
                        str(row["summary"] or row["error_code"] or f"{svc_name} 不可用"),
                        limit=120,
                    )
                    items.append(
                        {
                            "check_id": int(row["check_id"]),
                            "service_key": service_key,
                            "service_name": svc_name,
                            "error_code": str(row["error_code"] or ""),
                            "summary": summary,
                            "checked_hm": checked_dt.strftime("%H:%M"),
                            "checked_at_utc": str(row["checked_at_utc"] or ""),
                            "target_url": "/dashboard/admin/monitor",
                        }
                    )
                if has_more:
                    latest_check_id = items[-1]["check_id"]

        return {
            "latest_check_id": latest_check_id,
            "has_more": has_more,
            "items": items,
        }

    # --- Structured 4-level runtime system logs ---

    @staticmethod
    def _row_to_system_log(row: sqlite3.Row) -> SystemLogSnapshot:
        raw_detail = row["detail_json"] if "detail_json" in row.keys() else "{}"
        detail: dict[str, Any] = {}
        if isinstance(raw_detail, str) and raw_detail.strip():
            try:
                parsed = json.loads(raw_detail, parse_constant=lambda _: None)
                if isinstance(parsed, dict):
                    detail = parsed
            except ValueError:
                detail = {}
        return SystemLogSnapshot(
            log_id=int(row["log_id"]),
            level=str(row["level"]),
            component=str(row["component"]),
            event=str(row["event"]),
            flow_stage=str(row["flow_stage"] or ""),
            summary=str(row["summary"] or ""),
            detail=detail,
            seq=int(row["seq"]) if row["seq"] is not None else None,
            batch_id=int(row["batch_id"]) if row["batch_id"] is not None else None,
            case_id=int(row["case_id"]) if row["case_id"] is not None else None,
            reply_id=int(row["reply_id"]) if row["reply_id"] is not None else None,
            trace_id=str(row["trace_id"] or ""),
            duration_ms=int(row["duration_ms"]) if row["duration_ms"] is not None else None,
            created_at_epoch=float(row["created_at_epoch"]),
            created_at_utc=str(row["created_at_utc"]),
        )

    def record_system_log(
        self,
        *,
        level: str,
        component: str,
        event: str,
        summary: str,
        flow_stage: str = "",
        detail: dict[str, Any] | None = None,
        seq: int | None = None,
        batch_id: int | None = None,
        case_id: int | None = None,
        reply_id: int | None = None,
        trace_id: str = "",
        duration_ms: int | None = None,
        created_at_epoch: float | None = None,
    ) -> SystemLogSnapshot:
        """Persist one structured operational log record into SQLite WAL."""
        clean_level = str(level or "").strip().lower()
        if clean_level not in VALID_LOG_LEVELS:
            raise ValueError(f"unsupported log level: {clean_level!r}")
        clean_component = str(component or "system").strip().lower()[:32] or "system"
        clean_event = str(event or "runtime.event").strip()[:80] or "runtime.event"
        clean_flow = str(flow_stage or "").strip()[:120]
        clean_summary = str(summary or clean_event).strip()[:500]
        clean_trace = str(trace_id or "").strip()[:64]
        detail_dict = _sanitize_json_floats(detail) if isinstance(detail, dict) else {}
        detail_json = json.dumps(detail_dict, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        if len(detail_json.encode("utf-8")) > 4096:
            trimmed = {"_truncated": True, "preview": detail_json[:1800]}
            detail_dict = trimmed
            detail_json = json.dumps(trimmed, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        safe_seq = int(seq) if seq is not None else None
        safe_batch = int(batch_id) if batch_id is not None else None
        safe_case = int(case_id) if case_id is not None else None
        safe_reply = int(reply_id) if reply_id is not None else None
        safe_duration = (
            max(0, int(duration_ms))
            if duration_ms is not None
            and not isinstance(duration_ms, bool)
            and (not isinstance(duration_ms, float) or math.isfinite(duration_ms))
            else None
        )
        now_val = float(self._clock() if created_at_epoch is None else created_at_epoch)
        now_utc = _utc_iso(now_val)
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    """
                    INSERT INTO system_logs (
                        level, component, event, flow_stage, summary, detail_json,
                        seq, batch_id, case_id, reply_id, trace_id, duration_ms,
                        created_at_epoch, created_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        clean_level,
                        clean_component,
                        clean_event,
                        clean_flow,
                        clean_summary,
                        detail_json,
                        safe_seq,
                        safe_batch,
                        safe_case,
                        safe_reply,
                        clean_trace,
                        safe_duration,
                        now_val,
                        now_utc,
                    ),
                )
                log_id = int(cur.lastrowid)
        return SystemLogSnapshot(
            log_id=log_id,
            level=clean_level,
            component=clean_component,
            event=clean_event,
            flow_stage=clean_flow,
            summary=clean_summary,
            detail=dict(detail_dict),
            seq=safe_seq,
            batch_id=safe_batch,
            case_id=safe_case,
            reply_id=safe_reply,
            trace_id=clean_trace,
            duration_ms=safe_duration,
            created_at_epoch=now_val,
            created_at_utc=now_utc,
        )

    @staticmethod
    def _escape_like(term: str) -> str:
        return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    def _build_system_logs_filters(
        self,
        *,
        level: str = "",
        component: str = "",
        q: str = "",
        seq: int | None = None,
        batch_id: int | None = None,
        case_id: int | None = None,
        reply_id: int | None = None,
        trace_id: str = "",
        since_epoch: float | None = None,
        after_id: int | None = None,
        before_id: int | None = None,
    ) -> tuple[list[str], list[Any], list[str], list[Any]]:
        clean_level = str(level or "").strip().lower()
        if clean_level not in VALID_LOG_LEVELS:
            clean_level = ""
        clean_component = str(component or "").strip().lower()
        if clean_component == "all":
            clean_component = ""
        clean_q = str(q or "").strip()[:120]
        clean_trace = str(trace_id or "").strip()[:64]

        base_clauses: list[str] = []
        base_params: list[Any] = []
        if clean_component:
            base_clauses.append("component = ?")
            base_params.append(clean_component)
        if seq is not None:
            base_clauses.append("seq = ?")
            base_params.append(int(seq))
        if batch_id is not None:
            base_clauses.append("batch_id = ?")
            base_params.append(int(batch_id))
        if case_id is not None:
            base_clauses.append("case_id = ?")
            base_params.append(int(case_id))
        if reply_id is not None:
            base_clauses.append("reply_id = ?")
            base_params.append(int(reply_id))
        if clean_trace:
            base_clauses.append("trace_id = ?")
            base_params.append(clean_trace)
        if since_epoch is not None:
            base_clauses.append("created_at_epoch >= ?")
            base_params.append(float(since_epoch))
        if clean_q:
            like_pat = f"%{self._escape_like(clean_q)}%"
            base_clauses.append(
                "(summary LIKE ? ESCAPE '\\' OR event LIKE ? ESCAPE '\\' "
                "OR flow_stage LIKE ? ESCAPE '\\' OR component LIKE ? ESCAPE '\\' "
                "OR trace_id LIKE ? ESCAPE '\\' OR detail_json LIKE ? ESCAPE '\\')"
            )
            base_params.extend([like_pat] * 6)

        item_clauses = list(base_clauses)
        item_params = list(base_params)
        if clean_level:
            item_clauses.append("level = ?")
            item_params.append(clean_level)
        if after_id is not None:
            item_clauses.append("log_id > ?")
            item_params.append(int(after_id))
        if before_id is not None:
            item_clauses.append("log_id < ?")
            item_params.append(int(before_id))
        return base_clauses, base_params, item_clauses, item_params

    def query_system_logs(
        self,
        *,
        level: str = "",
        component: str = "",
        q: str = "",
        seq: int | None = None,
        batch_id: int | None = None,
        case_id: int | None = None,
        reply_id: int | None = None,
        trace_id: str = "",
        since_epoch: float | None = None,
        after_id: int | None = None,
        before_id: int | None = None,
        limit: int = 50,
        offset: int = 0,
        order: str = "desc",
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Query persisted system logs with level/component/search/trace filters and level counts."""
        clamped_limit = max(1, min(int(limit), 200))
        clamped_offset = max(0, int(offset))
        sort_dir = "ASC" if str(order or "").strip().lower() == "asc" else "DESC"
        now_val = float(self._clock() if now_epoch is None else now_epoch)
        cutoff_24h = now_val - 24 * 3600.0

        base_clauses, base_params, item_clauses, item_params = self._build_system_logs_filters(
            level=level,
            component=component,
            q=q,
            seq=seq,
            batch_id=batch_id,
            case_id=case_id,
            reply_id=reply_id,
            trace_id=trace_id,
            since_epoch=since_epoch,
            after_id=after_id,
            before_id=before_id,
        )

        base_where = f"WHERE {' AND '.join(base_clauses)}" if base_clauses else ""
        item_where = f"WHERE {' AND '.join(item_clauses)}" if item_clauses else ""

        with self._lock:
            latest_row = self._conn.execute(
                "SELECT COALESCE(MAX(log_id), 0) AS max_id FROM system_logs"
            ).fetchone()
            latest_log_id = int(latest_row["max_id"]) if latest_row is not None else 0

            counts_by_level = {"debug": 0, "info": 0, "warning": 0, "error": 0}
            for row in self._conn.execute(
                f"SELECT level, COUNT(*) AS cnt FROM system_logs {base_where} GROUP BY level",
                base_params,
            ).fetchall():
                lv = str(row["level"])
                if lv in counts_by_level:
                    counts_by_level[lv] = int(row["cnt"] or 0)
            counts_by_level["all"] = sum(
                counts_by_level[k] for k in ("debug", "info", "warning", "error")
            )

            counts_24h = {"debug": 0, "info": 0, "warning": 0, "error": 0}
            for row in self._conn.execute(
                """
                SELECT level, COUNT(*) AS cnt
                FROM system_logs
                WHERE created_at_epoch >= ?
                GROUP BY level
                """,
                (cutoff_24h,),
            ).fetchall():
                lv = str(row["level"])
                if lv in counts_24h:
                    counts_24h[lv] = int(row["cnt"] or 0)
            counts_24h["all"] = sum(
                counts_24h[k] for k in ("debug", "info", "warning", "error")
            )

            comp_rows = self._conn.execute(
                """
                SELECT component, COUNT(*) AS cnt
                FROM system_logs
                GROUP BY component
                ORDER BY cnt DESC, component ASC
                """
            ).fetchall()
            component_counts = {str(r["component"]): int(r["cnt"] or 0) for r in comp_rows}

            total_row = self._conn.execute(
                f"SELECT COUNT(*) AS cnt FROM system_logs {item_where}",
                item_params,
            ).fetchone()
            total = int(total_row["cnt"] or 0) if total_row is not None else 0

            rows = self._conn.execute(
                f"""
                SELECT
                    log_id, level, component, event, flow_stage, summary, detail_json,
                    seq, batch_id, case_id, reply_id, trace_id, duration_ms,
                    created_at_epoch, created_at_utc
                FROM system_logs
                {item_where}
                ORDER BY log_id {sort_dir}
                LIMIT ? OFFSET ?
                """,
                [*item_params, clamped_limit, clamped_offset],
            ).fetchall()

        items = [self._row_to_system_log(row) for row in rows]
        return {
            "items": items,
            "total": total,
            "counts_by_level": counts_by_level,
            "counts_24h": counts_24h,
            "component_counts": component_counts,
            "latest_log_id": latest_log_id,
            "has_more": (clamped_offset + len(items)) < total,
        }

    def export_system_logs(
        self,
        *,
        level: str = "",
        component: str = "",
        q: str = "",
        seq: int | None = None,
        batch_id: int | None = None,
        case_id: int | None = None,
        reply_id: int | None = None,
        trace_id: str = "",
        since_epoch: float | None = None,
        order: str = "desc",
        limit: int = DEFAULT_LOG_EXPORT_LIMIT,
    ) -> tuple[list[SystemLogSnapshot], bool]:
        """Fetch bounded matching system logs for download export; returns `(items, truncated)`."""
        clamped_limit = max(1, min(int(limit), DEFAULT_LOG_EXPORT_LIMIT))
        sort_dir = "ASC" if str(order or "").strip().lower() == "asc" else "DESC"
        _, _, item_clauses, item_params = self._build_system_logs_filters(
            level=level,
            component=component,
            q=q,
            seq=seq,
            batch_id=batch_id,
            case_id=case_id,
            reply_id=reply_id,
            trace_id=trace_id,
            since_epoch=since_epoch,
        )
        item_where = f"WHERE {' AND '.join(item_clauses)}" if item_clauses else ""

        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT
                    log_id, level, component, event, flow_stage, summary, detail_json,
                    seq, batch_id, case_id, reply_id, trace_id, duration_ms,
                    created_at_epoch, created_at_utc
                FROM system_logs
                {item_where}
                ORDER BY log_id {sort_dir}
                LIMIT ?
                """,
                [*item_params, clamped_limit + 1],
            ).fetchall()

        truncated = len(rows) > clamped_limit
        items = [self._row_to_system_log(row) for row in rows[:clamped_limit]]
        return items, truncated

    def purge_expired_system_logs(
        self,
        *,
        retention_seconds: float = DEFAULT_LOG_RETENTION_SECONDS,
        debug_retention_seconds: float = DEFAULT_LOG_DEBUG_RETENTION_SECONDS,
        max_rows: int = DEFAULT_LOG_MAX_ROWS,
        now_epoch: float | None = None,
    ) -> int:
        """Delete expired system logs (shorter TTL for debug) and enforce bounded total row cap."""
        now_val = float(self._clock() if now_epoch is None else now_epoch)
        cutoff_all = now_val - max(60.0, float(retention_seconds))
        cutoff_debug = now_val - max(60.0, float(debug_retention_seconds))
        row_cap = max(100, int(max_rows))
        deleted = 0
        with self._lock:
            with self._conn:
                cur1 = self._conn.execute(
                    "DELETE FROM system_logs WHERE created_at_epoch < ?",
                    (cutoff_all,),
                )
                deleted += int(cur1.rowcount or 0)
                cur2 = self._conn.execute(
                    "DELETE FROM system_logs WHERE level = 'debug' AND created_at_epoch < ?",
                    (cutoff_debug,),
                )
                deleted += int(cur2.rowcount or 0)
                cnt_row = self._conn.execute("SELECT COUNT(*) AS cnt FROM system_logs").fetchone()
                current_cnt = int(cnt_row["cnt"] or 0) if cnt_row is not None else 0
                if current_cnt > row_cap:
                    overflow = current_cnt - row_cap
                    cur3 = self._conn.execute(
                        """
                        DELETE FROM system_logs
                        WHERE log_id IN (
                            SELECT log_id FROM system_logs
                            ORDER BY log_id ASC
                            LIMIT ?
                        )
                        """,
                        (overflow,),
                    )
                    deleted += int(cur3.rowcount or 0)
        return deleted

    def clear_system_logs(self, *, level: str | None = None) -> int:
        """Clear all system logs or logs matching a specific level (e.g. `debug`)."""
        clean_level = str(level or "").strip().lower()
        with self._lock:
            with self._conn:
                if clean_level:
                    if clean_level not in VALID_LOG_LEVELS:
                        raise ValueError(f"unsupported log level: {clean_level!r}")
                    cur = self._conn.execute(
                        "DELETE FROM system_logs WHERE level = ?",
                        (clean_level,),
                    )
                else:
                    cur = self._conn.execute("DELETE FROM system_logs")
                return int(cur.rowcount or 0)

    # ------------------------------------------------------------------
    # Feedback-enhancement learned routing rules
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_learned_rule(row: sqlite3.Row) -> LearnedRule:
        return LearnedRule(
            rule_id=int(row["rule_id"]),
            target_kind=str(row["target_kind"] or ""),
            target_id=str(row["target_id"] or ""),
            match_type=str(row["match_type"] or "exact"),
            normalized_pattern=str(row["normalized_pattern"] or ""),
            raw_example=str(row["raw_example"] or ""),
            status=str(row["status"] or "candidate"),
            source=str(row["source"] or "captured"),
            min_confidence=float(row["min_confidence"]) if row["min_confidence"] is not None else None,
            max_confidence=float(row["max_confidence"]) if row["max_confidence"] is not None else None,
            capture_count=int(row["capture_count"] or 0),
            distinct_readers_count=int(row["distinct_readers_count"] or 0),
            hit_count=int(row["hit_count"] or 0),
            last_hit_at_epoch=(
                float(row["last_hit_at_epoch"]) if row["last_hit_at_epoch"] is not None else None
            ),
            created_at_epoch=float(row["created_at_epoch"] or 0.0),
            promoted_at_epoch=(
                float(row["promoted_at_epoch"]) if row["promoted_at_epoch"] is not None else None
            ),
            updated_by=str(row["updated_by"] or ""),
            revoke_reason=str(row["revoke_reason"] or ""),
        )

    def record_learned_rule_candidate(
        self,
        *,
        target_kind: str,
        target_id: str,
        normalized_pattern: str,
        raw_example: str,
        reader_hash: str,
        confidence: float | None,
        auto_eligible: bool,
        auto_min_readers: int = DEFAULT_LEARN_AUTO_MIN_READERS,
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Upsert a learned exact-rule candidate, enforcing conflict denylist and quorum auto-promotion."""
        clean_kind = str(target_kind or "").strip().lower()
        clean_target = str(target_id or "").strip()
        clean_pattern = normalize_learned_pattern(normalized_pattern)
        clean_example = " ".join(str(raw_example or "").split()).strip()[:32]
        clean_hash = str(reader_hash or "").strip()[:32]
        if clean_kind not in VALID_LEARNED_TARGET_KINDS or not clean_target or not clean_pattern:
            return {"action": "ignored", "reason": "invalid_input", "promoted": False, "rule": None}
        if clean_kind == "onsite":
            ok, reason, example_pattern = validate_exact_candidate(
                raw_example or normalized_pattern, target_kind=clean_kind, target_id=clean_target
            )
            if not ok or example_pattern != clean_pattern:
                return {
                    "action": "ignored",
                    "reason": reason if not ok else "example_pattern_mismatch",
                    "promoted": False,
                    "rule": None,
                }
            auto_eligible = False

        quorum = max(1, int(auto_min_readers))
        now_val = float(self._clock() if now_epoch is None else now_epoch)
        now_utc = _utc_iso(now_val)
        conf_val = float(confidence) if confidence is not None else None

        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM learned_routing_rules WHERE normalized_pattern = ?",
                (clean_pattern,),
            ).fetchone()

            if existing is None:
                hashes = [clean_hash] if clean_hash else []
                eligible_hashes = hashes if auto_eligible else []
                distinct_cnt = len(hashes)
                should_promote = len(eligible_hashes) >= quorum
                status = "active" if should_promote else "candidate"
                source = "auto_promoted" if should_promote else "captured"
                promoted_epoch = now_val if should_promote else None
                promoted_utc = now_utc if should_promote else None
                updated_by = "system:auto" if should_promote else ""
                with self._conn:
                    cur = self._conn.execute(
                        """
                        INSERT INTO learned_routing_rules(
                            target_kind, target_id, match_type, normalized_pattern, raw_example,
                            status, source, min_confidence, max_confidence,
                            capture_count, distinct_readers_count, reader_hashes_json,
                            eligible_reader_hashes_json, hit_count, created_at_epoch, created_at_utc,
                            promoted_at_epoch, promoted_at_utc,
                            updated_at_epoch, updated_at_utc, updated_by
                        ) VALUES (?, ?, 'exact', ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            clean_kind,
                            clean_target,
                            clean_pattern,
                            clean_example,
                            status,
                            source,
                            conf_val,
                            conf_val,
                            distinct_cnt,
                            json.dumps(hashes, ensure_ascii=False),
                            json.dumps(eligible_hashes, ensure_ascii=False),
                            now_val,
                            now_utc,
                            promoted_epoch,
                            promoted_utc,
                            now_val,
                            now_utc,
                            updated_by,
                        ),
                    )
                    rule_id = int(cur.lastrowid)
                row = self._conn.execute(
                    "SELECT * FROM learned_routing_rules WHERE rule_id = ?",
                    (rule_id,),
                ).fetchone()
                return {
                    "action": "auto_promoted" if should_promote else "created_candidate",
                    "promoted": should_promote,
                    "rule": self._row_to_learned_rule(row) if row is not None else None,
                }

            rule_id = int(existing["rule_id"])
            cur_status = str(existing["status"] or "")
            if cur_status in ("denylisted", "revoked"):
                return {
                    "action": "blocked",
                    "reason": cur_status,
                    "promoted": False,
                    "rule": self._row_to_learned_rule(existing),
                }

            if (
                str(existing["target_kind"] or "") != clean_kind
                or str(existing["target_id"] or "") != clean_target
            ):
                with self._conn:
                    self._conn.execute(
                        """
                        UPDATE learned_routing_rules
                        SET status = 'denylisted',
                            updated_at_epoch = ?,
                            updated_at_utc = ?,
                            updated_by = 'system:conflict',
                            revoke_reason = ?
                        WHERE rule_id = ?
                        """,
                        (
                            now_val,
                            now_utc,
                            f"target_conflict:{clean_kind}:{clean_target}",
                            rule_id,
                        ),
                    )
                row = self._conn.execute(
                    "SELECT * FROM learned_routing_rules WHERE rule_id = ?",
                    (rule_id,),
                ).fetchone()
                return {
                    "action": "conflict_denylisted",
                    "promoted": False,
                    "demoted": cur_status == "active",
                    "rule": self._row_to_learned_rule(row) if row is not None else None,
                }

            try:
                stored_hashes = json.loads(str(existing["reader_hashes_json"] or "[]"))
                if not isinstance(stored_hashes, list):
                    stored_hashes = []
            except ValueError:
                stored_hashes = []
            stored_hashes = list(dict.fromkeys(h for h in stored_hashes if isinstance(h, str) and h))
            del stored_hashes[MAX_STORED_READER_HASHES:]
            try:
                eligible_hashes = json.loads(str(existing["eligible_reader_hashes_json"] or "[]"))
                if not isinstance(eligible_hashes, list):
                    eligible_hashes = []
            except ValueError:
                eligible_hashes = []
            eligible_hashes = list(dict.fromkeys(
                h for h in eligible_hashes if isinstance(h, str) and h in stored_hashes
            ))
            if clean_hash and clean_hash not in stored_hashes:
                if len(stored_hashes) < MAX_STORED_READER_HASHES:
                    stored_hashes.append(clean_hash)
                elif auto_eligible and len(eligible_hashes) < MAX_STORED_READER_HASHES:
                    # Keep the shared privacy cap while retaining verifiable promotion evidence.
                    replace_hash = next(h for h in stored_hashes if h not in eligible_hashes)
                    stored_hashes[stored_hashes.index(replace_hash)] = clean_hash
            if auto_eligible and clean_hash in stored_hashes and clean_hash not in eligible_hashes:
                eligible_hashes.append(clean_hash)
            # Older captures can overcount readers whose hashes were not retained.
            distinct_cnt = len(stored_hashes)

            capture_cnt = int(existing["capture_count"] or 0) + 1
            old_min = float(existing["min_confidence"]) if existing["min_confidence"] is not None else None
            old_max = float(existing["max_confidence"]) if existing["max_confidence"] is not None else None
            new_min = conf_val if old_min is None else (min(old_min, conf_val) if conf_val is not None else old_min)
            new_max = conf_val if old_max is None else (max(old_max, conf_val) if conf_val is not None else old_max)

            should_promote = (
                cur_status == "candidate"
                and str(existing["match_type"] or "exact") == "exact"
                and bool(auto_eligible)
                and len(eligible_hashes) >= quorum
            )
            new_status = "active" if should_promote else cur_status
            new_source = "auto_promoted" if should_promote else str(existing["source"] or "captured")
            promoted_epoch = now_val if should_promote else existing["promoted_at_epoch"]
            promoted_utc = now_utc if should_promote else existing["promoted_at_utc"]
            updated_by = "system:auto" if should_promote else str(existing["updated_by"] or "")

            with self._conn:
                self._conn.execute(
                    """
                    UPDATE learned_routing_rules
                    SET status = ?,
                        source = ?,
                        min_confidence = ?,
                        max_confidence = ?,
                        capture_count = ?,
                        distinct_readers_count = ?,
                        reader_hashes_json = ?,
                        eligible_reader_hashes_json = ?,
                        promoted_at_epoch = ?,
                        promoted_at_utc = ?,
                        updated_at_epoch = ?,
                        updated_at_utc = ?,
                        updated_by = ?
                    WHERE rule_id = ?
                    """,
                    (
                        new_status,
                        new_source,
                        new_min,
                        new_max,
                        capture_cnt,
                        distinct_cnt,
                        json.dumps(stored_hashes, ensure_ascii=False),
                        json.dumps(eligible_hashes, ensure_ascii=False),
                        promoted_epoch,
                        promoted_utc,
                        now_val,
                        now_utc,
                        updated_by,
                        rule_id,
                    ),
                )
            row = self._conn.execute(
                "SELECT * FROM learned_routing_rules WHERE rule_id = ?",
                (rule_id,),
            ).fetchone()
            return {
                "action": "auto_promoted" if should_promote else "updated_candidate",
                "promoted": should_promote,
                "rule": self._row_to_learned_rule(row) if row is not None else None,
            }

    def list_active_learned_rules(self) -> list[LearnedRule]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM learned_routing_rules
                WHERE status = 'active'
                ORDER BY CASE match_type WHEN 'exact' THEN 0 ELSE 1 END, rule_id ASC
                """
            ).fetchall()
            return [self._row_to_learned_rule(row) for row in rows]

    def list_learned_rules(
        self,
        *,
        status: str | None = None,
        target_kind: str | None = None,
        target_id: str | None = None,
        limit: int = 200,
    ) -> list[LearnedRule]:
        bounded = max(1, min(int(limit), 500))
        clauses: list[str] = []
        params: list[Any] = []
        if status and status in VALID_LEARNED_STATUSES:
            clauses.append("status = ?")
            params.append(status)
        if target_kind and target_kind in VALID_LEARNED_TARGET_KINDS:
            clauses.append("target_kind = ?")
            params.append(target_kind)
        if target_id and str(target_id).strip():
            clauses.append("target_id = ?")
            params.append(str(target_id).strip())
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(bounded)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM learned_routing_rules
                {where_sql}
                ORDER BY
                    CASE status WHEN 'candidate' THEN 0 WHEN 'active' THEN 1 ELSE 2 END,
                    updated_at_epoch DESC,
                    rule_id DESC
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()
            return [self._row_to_learned_rule(row) for row in rows]

    def get_learned_rule(self, rule_id: int) -> LearnedRule | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM learned_routing_rules WHERE rule_id = ?",
                (int(rule_id),),
            ).fetchone()
            return self._row_to_learned_rule(row) if row is not None else None

    def approve_learned_rule(
        self,
        rule_id: int,
        *,
        operator_username: str = "",
        match_type: str | None = None,
        normalized_pattern: str | None = None,
        target_kind: str | None = None,
        target_id: str | None = None,
        existing_preset_aliases: Mapping[str, str] | None = None,
        gray_enroll_keyword: str = "",
        filter_rule_catalog: Any = None,
        policy_catalog: Any = None,
        now_epoch: float | None = None,
    ) -> LearnedRule | None:
        """Approve a rule, optionally editing pattern/match_type or rebinding to another template."""
        clean_op = str(operator_username or "").strip()[:64]
        now_val = float(self._clock() if now_epoch is None else now_epoch)
        now_utc = _utc_iso(now_val)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM learned_routing_rules WHERE rule_id = ?",
                (int(rule_id),),
            ).fetchone()
            if row is None:
                return None
            eff_kind = str(target_kind or row["target_kind"] or "").strip().lower()
            eff_target_id = str(target_id or row["target_id"] or "").strip()
            if eff_kind not in VALID_LEARNED_TARGET_KINDS or not eff_target_id:
                raise ValueError(f"unsupported target: {eff_kind!r}:{eff_target_id!r}")
            eff_type = str(match_type or row["match_type"] or "exact").strip().lower()
            if eff_type not in VALID_LEARNED_MATCH_TYPES:
                raise ValueError(f"unsupported match_type: {eff_type!r}")
            raw_input = str(normalized_pattern or "")
            provided_pattern = raw_input.strip()
            old_pattern = str(row["normalized_pattern"] or "")
            eff_pattern = provided_pattern or old_pattern
            eff_raw_example = str(row["raw_example"] or "")
            if eff_kind == "onsite":
                if eff_type != "exact":
                    raise ValueError("onsite_requires_exact")
                if provided_pattern:
                    eff_raw_example = raw_input
                elif normalize_learned_pattern(eff_raw_example) != old_pattern:
                    eff_raw_example = old_pattern
                ok, reason, eff_pattern = validate_exact_candidate(
                    eff_raw_example,
                    target_kind=eff_kind,
                    target_id=eff_target_id,
                    existing_preset_aliases=existing_preset_aliases,
                    gray_enroll_keyword=gray_enroll_keyword,
                    filter_rule_catalog=filter_rule_catalog,
                    policy_catalog=policy_catalog,
                )
                if not ok:
                    raise ValueError(reason)
                eff_raw_example = " ".join(eff_raw_example.split())
            elif eff_type == "exact":
                eff_pattern = normalize_learned_pattern(eff_pattern)
                if not eff_pattern:
                    raise ValueError("empty exact pattern")
                if provided_pattern and (
                    eff_pattern != old_pattern or normalize_learned_pattern(eff_raw_example) != eff_pattern
                ):
                    eff_raw_example = " ".join(provided_pattern.split())
            else:
                ok, reason = validate_regex_pattern(eff_pattern, policy_catalog=policy_catalog)
                if not ok:
                    raise ValueError(f"invalid regex pattern: {reason}")
            _validate_learned_rule_privacy(eff_pattern, eff_raw_example, policy_catalog=policy_catalog)
            try:
                with self._conn:
                    self._conn.execute(
                        """
                        UPDATE learned_routing_rules
                        SET status = 'active',
                            source = 'human_approved',
                            target_kind = ?,
                            target_id = ?,
                            match_type = ?,
                            normalized_pattern = ?,
                            raw_example = ?,
                            promoted_at_epoch = ?,
                            promoted_at_utc = ?,
                            updated_at_epoch = ?,
                            updated_at_utc = ?,
                            updated_by = ?,
                            revoke_reason = ''
                        WHERE rule_id = ?
                        """,
                        (
                            eff_kind,
                            eff_target_id,
                            eff_type,
                            eff_pattern,
                            eff_raw_example[:32],
                            now_val,
                            now_utc,
                            now_val,
                            now_utc,
                            clean_op or "admin",
                            int(rule_id),
                        ),
                    )
            except sqlite3.IntegrityError as exc:
                raise ValueError("duplicate_pattern") from exc
            updated = self._conn.execute(
                "SELECT * FROM learned_routing_rules WHERE rule_id = ?",
                (int(rule_id),),
            ).fetchone()
            return self._row_to_learned_rule(updated) if updated is not None else None

    def create_manual_learned_rule(
        self,
        *,
        target_kind: str,
        target_id: str,
        match_type: str = "exact",
        pattern: str,
        operator_username: str = "",
        existing_preset_aliases: Mapping[str, str] | None = None,
        gray_enroll_keyword: str = "",
        filter_rule_catalog: Any = None,
        policy_catalog: Any = None,
        now_epoch: float | None = None,
    ) -> LearnedRule:
        """Manually add (or reactivate for same template) an active keyword or anchored regex rule."""
        clean_kind = str(target_kind or "").strip().lower()
        clean_target = str(target_id or "").strip()
        clean_type = str(match_type or "exact").strip().lower()
        clean_op = str(operator_username or "").strip()[:64]
        raw_pattern = str(pattern or "")
        raw_input = " ".join(raw_pattern.split()).strip()
        if clean_kind not in VALID_LEARNED_TARGET_KINDS or not clean_target:
            raise ValueError("invalid_target")
        if clean_type not in VALID_LEARNED_MATCH_TYPES:
            raise ValueError("invalid_match_type")
        if clean_kind == "onsite":
            if clean_type != "exact":
                raise ValueError("onsite_requires_exact")
            ok, reason, eff_pattern = validate_exact_candidate(
                raw_pattern,
                target_kind=clean_kind,
                target_id=clean_target,
                existing_preset_aliases=existing_preset_aliases,
                gray_enroll_keyword=gray_enroll_keyword,
                filter_rule_catalog=filter_rule_catalog,
                policy_catalog=policy_catalog,
            )
            if not ok:
                raise ValueError(reason)
        elif clean_type == "exact":
            eff_pattern = normalize_learned_pattern(raw_input)
            if not eff_pattern or len(eff_pattern) > 24:
                raise ValueError("invalid_exact_pattern")
        else:
            eff_pattern = raw_input
            ok, reason = validate_regex_pattern(eff_pattern, policy_catalog=policy_catalog)
            if not ok:
                raise ValueError(f"invalid_regex:{reason}")
        _validate_learned_rule_privacy(eff_pattern, raw_input, policy_catalog=policy_catalog)

        now_val = float(self._clock() if now_epoch is None else now_epoch)
        now_utc = _utc_iso(now_val)
        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM learned_routing_rules WHERE normalized_pattern = ?",
                (eff_pattern,),
            ).fetchone()
            if existing is not None:
                if (
                    str(existing["target_kind"] or "") != clean_kind
                    or str(existing["target_id"] or "") != clean_target
                ):
                    raise ValueError("duplicate_pattern")
                rule_id = int(existing["rule_id"])
                with self._conn:
                    self._conn.execute(
                        """
                        UPDATE learned_routing_rules
                        SET status = 'active',
                            source = 'human_approved',
                            match_type = ?,
                            raw_example = ?,
                            promoted_at_epoch = ?,
                            promoted_at_utc = ?,
                            updated_at_epoch = ?,
                            updated_at_utc = ?,
                            updated_by = ?,
                            revoke_reason = ''
                        WHERE rule_id = ?
                        """,
                        (
                            clean_type,
                            raw_input[:32],
                            now_val,
                            now_utc,
                            now_val,
                            now_utc,
                            clean_op or "admin",
                            rule_id,
                        ),
                    )
                row = self._conn.execute(
                    "SELECT * FROM learned_routing_rules WHERE rule_id = ?",
                    (rule_id,),
                ).fetchone()
                assert row is not None
                return self._row_to_learned_rule(row)

            with self._conn:
                cur = self._conn.execute(
                    """
                    INSERT INTO learned_routing_rules(
                        target_kind, target_id, match_type, normalized_pattern, raw_example,
                        status, source, capture_count, distinct_readers_count, reader_hashes_json,
                        hit_count, created_at_epoch, created_at_utc,
                        promoted_at_epoch, promoted_at_utc,
                        updated_at_epoch, updated_at_utc, updated_by
                    ) VALUES (?, ?, ?, ?, ?, 'active', 'human_approved', 0, 0, '[]', 0, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        clean_kind,
                        clean_target,
                        clean_type,
                        eff_pattern,
                        raw_input[:32],
                        now_val,
                        now_utc,
                        now_val,
                        now_utc,
                        now_val,
                        now_utc,
                        clean_op or "admin",
                    ),
                )
                rule_id = int(cur.lastrowid)
            row = self._conn.execute(
                "SELECT * FROM learned_routing_rules WHERE rule_id = ?",
                (rule_id,),
            ).fetchone()
            assert row is not None
            return self._row_to_learned_rule(row)

    def set_learned_rule_status(
        self,
        rule_id: int,
        *,
        status: str,
        operator_username: str = "",
        reason: str = "",
        now_epoch: float | None = None,
    ) -> LearnedRule | None:
        """Transition a learned rule to `revoked` or `denylisted`."""
        clean_status = str(status or "").strip().lower()
        if clean_status not in ("revoked", "denylisted"):
            raise ValueError(f"unsupported terminal status: {clean_status!r}")
        clean_op = str(operator_username or "").strip()[:64]
        clean_reason = str(reason or "").strip()[:200]
        now_val = float(self._clock() if now_epoch is None else now_epoch)
        now_utc = _utc_iso(now_val)
        with self._lock:
            exists = self._conn.execute(
                "SELECT 1 FROM learned_routing_rules WHERE rule_id = ?",
                (int(rule_id),),
            ).fetchone()
            if exists is None:
                return None
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE learned_routing_rules
                    SET status = ?,
                        updated_at_epoch = ?,
                        updated_at_utc = ?,
                        updated_by = ?,
                        revoke_reason = ?
                    WHERE rule_id = ?
                    """,
                    (clean_status, now_val, now_utc, clean_op or "admin", clean_reason, int(rule_id)),
                )
            updated = self._conn.execute(
                "SELECT * FROM learned_routing_rules WHERE rule_id = ?",
                (int(rule_id),),
            ).fetchone()
            return self._row_to_learned_rule(updated) if updated is not None else None

    def record_learned_rule_hit(
        self,
        rule_id: int,
        *,
        now_epoch: float | None = None,
    ) -> None:
        now_val = float(self._clock() if now_epoch is None else now_epoch)
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE learned_routing_rules
                    SET hit_count = hit_count + 1,
                        last_hit_at_epoch = ?
                    WHERE rule_id = ?
                    """,
                    (now_val, int(rule_id)),
                )

    def learned_rules_summary(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT status, COUNT(*) AS cnt, COALESCE(SUM(hit_count), 0) AS hits
                FROM learned_routing_rules
                GROUP BY status
                """
            ).fetchall()
            counts = {"candidate": 0, "active": 0, "revoked": 0, "denylisted": 0, "total_hits": 0}
            for row in rows:
                st = str(row["status"] or "")
                if st in counts:
                    counts[st] = int(row["cnt"] or 0)
                counts["total_hits"] += int(row["hits"] or 0)
            return counts

    def get_builtin_template_overrides(self) -> dict[str, str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT template_id, body FROM builtin_template_overrides"
            ).fetchall()
            return {
                str(row["template_id"]): str(row["body"])
                for row in rows
                if str(row["template_id"] or "").strip() and str(row["body"] or "").strip()
            }

    def set_builtin_template_override(
        self,
        template_id: str,
        body: str,
        *,
        operator_username: str = "",
        now_epoch: float | None = None,
    ) -> str:
        clean_id = str(template_id or "").strip().lower()
        if clean_id not in ("greeting", "vague_complaint", "unknown"):
            raise ValueError(f"unsupported builtin template_id: {clean_id!r}")
        clean_body = str(body or "").replace("\r\n", "\n").strip()
        if not clean_body:
            raise ValueError("empty template body")
        if len(clean_body.encode("utf-8")) > 1800:
            raise ValueError("template body exceeds 1800 UTF-8 bytes")
        clean_op = str(operator_username or "").strip()[:64]
        now_val = float(self._clock() if now_epoch is None else now_epoch)
        now_utc = _utc_iso(now_val)
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO builtin_template_overrides(
                        template_id, body, updated_at_epoch, updated_at_utc, updated_by
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(template_id) DO UPDATE SET
                        body = excluded.body,
                        updated_at_epoch = excluded.updated_at_epoch,
                        updated_at_utc = excluded.updated_at_utc,
                        updated_by = excluded.updated_by
                    """,
                    (clean_id, clean_body, now_val, now_utc, clean_op or "admin"),
                )
        return clean_body

    def reset_builtin_template_override(self, template_id: str) -> bool:
        clean_id = str(template_id or "").strip().lower()
        if clean_id not in ("greeting", "vague_complaint", "unknown"):
            raise ValueError(f"unsupported builtin template_id: {clean_id!r}")
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    "DELETE FROM builtin_template_overrides WHERE template_id = ?",
                    (clean_id,),
                )
                return int(cur.rowcount or 0) > 0

    # ------------------------------------------------------------------
    # Bulletin board (announcements)
    # ------------------------------------------------------------------

    def _current_announcement_publish_seq_locked(self) -> int:
        meta_row = self._conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'announcement_publish_seq'"
        ).fetchone()
        meta_seq = 0
        if meta_row is not None:
            try:
                meta_seq = max(0, int(str(meta_row["value"]).strip()))
            except ValueError:
                meta_seq = 0
        max_row = self._conn.execute(
            "SELECT COALESCE(MAX(publish_seq), 0) AS max_seq FROM announcements"
        ).fetchone()
        max_seq = int(max_row["max_seq"]) if max_row is not None else 0
        return max(meta_seq, max_seq, 0)

    def _next_announcement_publish_seq_locked(self) -> int:
        next_seq = self._current_announcement_publish_seq_locked() + 1
        self._conn.execute(
            "INSERT OR REPLACE INTO schema_meta(key, value) VALUES('announcement_publish_seq', ?)",
            (str(next_seq),),
        )
        return next_seq

    def _row_to_announcement(self, row: sqlite3.Row) -> dict[str, Any]:
        created_epoch = float(row["created_at_epoch"])
        updated_epoch = float(row["updated_at_epoch"])
        published_epoch = float(row["published_at_epoch"])
        send_count = int(row["send_count"] or 1)
        created_dt = _epoch_to_utc8(created_epoch)
        updated_dt = _epoch_to_utc8(updated_epoch)
        published_dt = _epoch_to_utc8(published_epoch)
        edited_after_send = updated_epoch > (published_epoch + 1e-6)
        is_resent = send_count > 1
        return {
            "announcement_id": int(row["announcement_id"]),
            "title": str(row["title"] or ""),
            "content": str(row["content"] or ""),
            "is_pinned": bool(row["is_pinned"]),
            "pinned_at_epoch": (
                float(row["pinned_at_epoch"]) if row["pinned_at_epoch"] is not None else None
            ),
            "author_username": str(row["author_username"] or ""),
            "author_display_name": str(row["author_display_name"] or ""),
            "created_at_epoch": created_epoch,
            "created_at_utc": str(row["created_at_utc"] or ""),
            "created_at_utc8": created_dt.strftime("%Y-%m-%d %H:%M"),
            "updated_by": str(row["updated_by"] or ""),
            "updated_by_display_name": str(row["updated_by_display_name"] or ""),
            "updated_at_epoch": updated_epoch,
            "updated_at_utc": str(row["updated_at_utc"] or ""),
            "updated_at_utc8": updated_dt.strftime("%Y-%m-%d %H:%M"),
            "last_sent_by": str(row["last_sent_by"] or ""),
            "last_sent_by_display_name": str(row["last_sent_by_display_name"] or ""),
            "published_at_epoch": published_epoch,
            "published_at_utc": str(row["published_at_utc"] or ""),
            "published_at_utc8": published_dt.strftime("%Y-%m-%d %H:%M"),
            "published_hm": published_dt.strftime("%H:%M"),
            "publish_seq": int(row["publish_seq"]),
            "send_count": send_count,
            "is_resent": is_resent,
            "edited_after_send": edited_after_send,
            "is_edited": is_resent or edited_after_send,
        }

    def create_announcement(
        self,
        *,
        title: str,
        content: str,
        is_pinned: bool = False,
        author_username: str,
        author_display_name: str = "",
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Create and publish a new bulletin board announcement with monotonic publish_seq."""
        clean_title, clean_content = _normalize_announcement_fields(title, content)
        clean_author = str(author_username or "").strip()[:64]
        clean_display = str(author_display_name or "").strip()[:64] or clean_author
        pinned_flag = bool(is_pinned)
        now_val = float(self._clock() if now_epoch is None else now_epoch)
        now_utc = _utc_iso(now_val)
        pinned_epoch = now_val if pinned_flag else None

        with self._lock:
            with self._conn:
                publish_seq = self._next_announcement_publish_seq_locked()
                cur = self._conn.execute(
                    """
                    INSERT INTO announcements(
                        title, content, is_pinned, pinned_at_epoch,
                        author_username, author_display_name,
                        created_at_epoch, created_at_utc,
                        updated_by, updated_by_display_name,
                        updated_at_epoch, updated_at_utc,
                        last_sent_by, last_sent_by_display_name,
                        published_at_epoch, published_at_utc,
                        publish_seq, send_count
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                    """,
                    (
                        clean_title,
                        clean_content,
                        1 if pinned_flag else 0,
                        pinned_epoch,
                        clean_author,
                        clean_display,
                        now_val,
                        now_utc,
                        clean_author,
                        clean_display,
                        now_val,
                        now_utc,
                        clean_author,
                        clean_display,
                        now_val,
                        now_utc,
                        publish_seq,
                    ),
                )
                aid = int(cur.lastrowid)
            row = self._conn.execute(
                "SELECT * FROM announcements WHERE announcement_id = ?",
                (aid,),
            ).fetchone()
            assert row is not None
            return self._row_to_announcement(row)

    def update_announcement(
        self,
        announcement_id: int,
        *,
        title: str,
        content: str,
        is_pinned: bool,
        operator_username: str,
        operator_display_name: str = "",
        resend: bool = True,
        now_epoch: float | None = None,
    ) -> dict[str, Any] | None:
        """Edit an existing announcement, optionally republishing with a fresh publish_seq."""
        clean_title, clean_content = _normalize_announcement_fields(title, content)
        clean_op = str(operator_username or "").strip()[:64]
        clean_display = str(operator_display_name or "").strip()[:64] or clean_op
        pinned_flag = bool(is_pinned)
        aid = int(announcement_id)
        now_val = float(self._clock() if now_epoch is None else now_epoch)
        now_utc = _utc_iso(now_val)

        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM announcements WHERE announcement_id = ?",
                (aid,),
            ).fetchone()
            if existing is None:
                return None

            if not pinned_flag:
                pinned_epoch: float | None = None
            elif resend or not bool(existing["is_pinned"]) or existing["pinned_at_epoch"] is None:
                pinned_epoch = now_val
            else:
                pinned_epoch = float(existing["pinned_at_epoch"])

            with self._conn:
                if resend:
                    self._advance_announcement_order_revision_locked()
                    next_seq = self._next_announcement_publish_seq_locked()
                    next_send_count = int(existing["send_count"] or 1) + 1
                    self._conn.execute(
                        "DELETE FROM announcement_version_reads WHERE publish_seq = ?",
                        (existing["publish_seq"],),
                    )
                    self._conn.execute(
                        """
                        UPDATE announcements
                        SET title = ?,
                            content = ?,
                            is_pinned = ?,
                            pinned_at_epoch = ?,
                            updated_by = ?,
                            updated_by_display_name = ?,
                            updated_at_epoch = ?,
                            updated_at_utc = ?,
                            last_sent_by = ?,
                            last_sent_by_display_name = ?,
                            published_at_epoch = ?,
                            published_at_utc = ?,
                            publish_seq = ?,
                            send_count = ?
                        WHERE announcement_id = ?
                        """,
                        (
                            clean_title,
                            clean_content,
                            1 if pinned_flag else 0,
                            pinned_epoch,
                            clean_op,
                            clean_display,
                            now_val,
                            now_utc,
                            clean_op,
                            clean_display,
                            now_val,
                            now_utc,
                            next_seq,
                            next_send_count,
                            aid,
                        ),
                    )
                else:
                    if pinned_epoch != existing["pinned_at_epoch"]:
                        self._advance_announcement_order_revision_locked()
                    self._conn.execute(
                        """
                        UPDATE announcements
                        SET title = ?,
                            content = ?,
                            is_pinned = ?,
                            pinned_at_epoch = ?,
                            updated_by = ?,
                            updated_by_display_name = ?,
                            updated_at_epoch = ?,
                            updated_at_utc = ?
                        WHERE announcement_id = ?
                        """,
                        (
                            clean_title,
                            clean_content,
                            1 if pinned_flag else 0,
                            pinned_epoch,
                            clean_op,
                            clean_display,
                            now_val,
                            now_utc,
                            aid,
                        ),
                    )
            row = self._conn.execute(
                "SELECT * FROM announcements WHERE announcement_id = ?",
                (aid,),
            ).fetchone()
            return self._row_to_announcement(row) if row is not None else None

    def set_announcement_pinned(
        self,
        announcement_id: int,
        *,
        is_pinned: bool,
        operator_username: str = "",
        operator_display_name: str = "",
        now_epoch: float | None = None,
    ) -> dict[str, Any] | None:
        """Toggle announcement pin status without altering publish_seq, send_count, or updated_at_*."""
        aid = int(announcement_id)
        pinned_flag = bool(is_pinned)
        now_val = float(self._clock() if now_epoch is None else now_epoch)
        pinned_epoch = now_val if pinned_flag else None

        with self._lock:
            existing = self._conn.execute(
                "SELECT is_pinned, pinned_at_epoch FROM announcements WHERE announcement_id = ?",
                (aid,),
            ).fetchone()
            if existing is None:
                return None
            with self._conn:
                if (bool(existing["is_pinned"]), existing["pinned_at_epoch"]) != (pinned_flag, pinned_epoch):
                    self._advance_announcement_order_revision_locked()
                self._conn.execute(
                    """
                    UPDATE announcements
                    SET is_pinned = ?, pinned_at_epoch = ?
                    WHERE announcement_id = ?
                    """,
                    (1 if pinned_flag else 0, pinned_epoch, aid),
                )
            row = self._conn.execute(
                "SELECT * FROM announcements WHERE announcement_id = ?",
                (aid,),
            ).fetchone()
            return self._row_to_announcement(row) if row is not None else None

    def _advance_announcement_order_revision_locked(self) -> None:
        self._conn.execute(
            """
            INSERT INTO schema_meta(key, value) VALUES ('announcement_order_revision', '1')
            ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1
            """
        )

    def delete_announcement(self, announcement_id: int) -> bool:
        """Delete an announcement by ID without rewinding schema_meta.announcement_publish_seq."""
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    "DELETE FROM announcements WHERE announcement_id = ?",
                    (int(announcement_id),),
                )
                return int(cur.rowcount or 0) > 0

    def get_announcement(self, announcement_id: int) -> dict[str, Any] | None:
        """Fetch a single announcement by ID."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM announcements WHERE announcement_id = ?",
                (int(announcement_id),),
            ).fetchone()
            return self._row_to_announcement(row) if row is not None else None

    def list_announcements(
        self,
        *,
        pinned_only: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """List announcements ordered by pinned status/time then publish time descending."""
        safe_limit = max(1, min(int(limit), 500))
        safe_offset = max(0, int(offset))
        where_sql = "WHERE is_pinned = 1" if pinned_only else ""
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM announcements
                {where_sql}
                ORDER BY is_pinned DESC, COALESCE(pinned_at_epoch, 0) DESC, published_at_epoch DESC, announcement_id DESC
                LIMIT ? OFFSET ?
                """,
                (safe_limit, safe_offset),
            ).fetchall()
            return [self._row_to_announcement(row) for row in rows]

    def count_announcements(self) -> dict[str, int]:
        """Return total and pinned announcement counts."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    COALESCE(SUM(CASE WHEN is_pinned = 1 THEN 1 ELSE 0 END), 0) AS pinned
                FROM announcements
                """
            ).fetchone()
            return {
                "total": int(row["total"] or 0) if row is not None else 0,
                "pinned": int(row["pinned"] or 0) if row is not None else 0,
            }

    def _announcement_read_seq_locked(self, username: str) -> int:
        clean_user = str(username or "").strip()
        if not clean_user:
            return 0
        row = self._conn.execute(
            "SELECT last_read_publish_seq FROM announcement_reads WHERE username = ?",
            (clean_user,),
        ).fetchone()
        return max(0, int(row[0])) if row is not None else 0

    def get_announcement_read_seq(self, username: str) -> int:
        """Return the last read announcement publish_seq for `username`."""
        with self._lock:
            return self._announcement_read_seq_locked(username)

    def _set_announcement_read_seq_locked(
        self, username: str, target: int, now_epoch: float | None = None
    ) -> None:
        now_val = self.now() if now_epoch is None else float(now_epoch)
        self._conn.execute(
            """
            INSERT INTO announcement_reads(username, last_read_publish_seq, read_at_epoch, read_at_utc)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(username) DO UPDATE SET
                last_read_publish_seq = MAX(last_read_publish_seq, excluded.last_read_publish_seq),
                read_at_epoch = excluded.read_at_epoch,
                read_at_utc = excluded.read_at_utc
            """,
            (username, target, now_val, _utc_iso(now_val)),
        )
        self._conn.execute(
            "DELETE FROM announcement_version_reads WHERE username = ? AND publish_seq <= ?",
            (username, target),
        )

    def mark_announcements_read(
        self,
        username: str,
        *,
        up_to_seq: int | None = None,
        now_epoch: float | None = None,
        max_prefix: int | None = None,
    ) -> int:
        """Advance the read cursor up to `up_to_seq`, clamped to current max."""
        clean_user = str(username or "").strip()
        if not clean_user:
            raise ValueError("username required")
        with self._lock, self._conn:
            current_latest = self._current_announcement_publish_seq_locked()
            # Clamp to current_latest so a client can never pre-suppress future announcements.
            target = current_latest if up_to_seq is None else max(0, min(int(up_to_seq), current_latest))
            if max_prefix is not None and target > max_prefix:
                raise ValueError("announcement versions required")
            self._set_announcement_read_seq_locked(clean_user, target, now_epoch)
            return self._announcement_read_seq_locked(clean_user)

    def mark_displayed_announcements_read(
        self, username: str, publish_seqs: list[int]
    ) -> dict[str, Any]:
        """Acknowledge only the supplied versions, then compact the contiguous read prefix."""
        clean_user = str(username or "").strip()
        if not clean_user or not publish_seqs:
            raise ValueError("username and announcement versions required")
        placeholders = ", ".join("?" for _ in publish_seqs)
        with self._lock, self._conn:
            self._conn.execute(
                f"""
                INSERT OR IGNORE INTO announcement_version_reads(username, publish_seq)
                SELECT ?, publish_seq FROM announcements
                WHERE publish_seq IN ({placeholders}) AND publish_seq > COALESCE((
                    SELECT last_read_publish_seq FROM announcement_reads WHERE username = ?
                ), 0)
                """,
                (clean_user, *publish_seqs, clean_user),
            )
            last_read_seq = self._announcement_read_seq_locked(clean_user)
            first_unread = self._conn.execute(
                """
                SELECT a.publish_seq FROM announcements AS a
                LEFT JOIN announcement_version_reads AS r ON r.username = ? AND r.publish_seq = a.publish_seq
                WHERE a.publish_seq > ? AND r.publish_seq IS NULL
                ORDER BY a.publish_seq ASC LIMIT 1
                """,
                (clean_user, last_read_seq),
            ).fetchone()
            target = int(first_unread[0]) - 1 if first_unread else self._current_announcement_publish_seq_locked()
            if target > last_read_seq:
                self._set_announcement_read_seq_locked(clean_user, target)
            return self.get_announcement_status_summary(clean_user)

    def _latest_unread_announcement_meta_locked(
        self, username: str, last_read_seq: int
    ) -> tuple[int | None, str]:
        row = self._conn.execute(
            """
            SELECT a.announcement_id, a.title FROM announcements AS a
            LEFT JOIN announcement_version_reads AS r ON r.username = ? AND r.publish_seq = a.publish_seq
            WHERE a.publish_seq > ? AND r.publish_seq IS NULL
            ORDER BY a.publish_seq DESC LIMIT 1
            """,
            (username.strip(), last_read_seq),
        ).fetchone()
        if row is None:
            return (None, "")
        return (int(row["announcement_id"]), str(row["title"] or ""))


    def get_announcement_unread_status(self, username: str) -> dict[str, int]:
        """Return announcement counts, latest_seq, user's last_read_seq, and unread_count."""
        with self._lock:
            counts = self.count_announcements()
            latest_seq = self._current_announcement_publish_seq_locked()
            last_read_seq = self._announcement_read_seq_locked(username)
            unread_row = self._conn.execute(
                """
                SELECT COUNT(*) FROM announcements AS a
                LEFT JOIN announcement_version_reads AS r ON r.username = ? AND r.publish_seq = a.publish_seq
                WHERE a.publish_seq > ? AND r.publish_seq IS NULL
                """,
                (username.strip(), last_read_seq),
            ).fetchone()
            unread_count = int(unread_row[0]) if unread_row is not None else 0
            return {
                "total": counts["total"],
                "pinned": counts["pinned"],
                "latest_seq": latest_seq,
                "last_read_seq": last_read_seq,
                "unread_count": unread_count,
            }

    def get_announcement_status_summary(self, username: str) -> dict[str, Any]:
        """Return unread counts plus latest unread announcement id/title for lightweight polling."""
        with self._lock:
            status = self.get_announcement_unread_status(username)
            latest_id: int | None = None
            latest_title = ""
            if status["unread_count"] > 0:
                latest_id, latest_title = self._latest_unread_announcement_meta_locked(
                    username, status["last_read_seq"]
                )
            return {
                **status,
                "latest_id": latest_id,
                "latest_title": latest_title,
            }

    def list_announcements_for_user(
        self,
        username: str,
        *,
        limit: int = 100,
        offset: int = 0,
        cursor: tuple[int, int, str, int, float, float, int] | None = None,
        focus_id: int | None = None,
    ) -> dict[str, Any]:
        """Browse a publication snapshot in pinned-first order and annotate read state."""
        safe_limit = max(1, min(int(limit), 500))
        safe_offset = max(0, int(offset)) if cursor is None and focus_id is None else 0
        order = ("a.is_pinned", "COALESCE(a.pinned_at_epoch, 0)", "a.published_at_epoch", "a.announcement_id")
        order_key = ", ".join(order)
        with self._lock:
            status = self.get_announcement_unread_status(username)
            rev_row = self._conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'announcement_order_revision'"
            ).fetchone()
            revision = int(rev_row[0]) if rev_row is not None else 0
            snapshot = status["latest_seq"]
            anchor = None
            reverse = False
            inclusive = False
            if cursor is not None:
                cursor_revision, snapshot, direction, pin, pin_time, published, aid = cursor
                if cursor_revision != revision:
                    raise ValueError("announcement order changed")
                anchor = (pin, pin_time, published, aid)
                reverse = direction == "prev"
            elif focus_id is not None:
                focus = self._conn.execute(
                    f"SELECT {order_key} FROM announcements AS a WHERE a.announcement_id = ?",
                    (focus_id,),
                ).fetchone()
                if focus is not None:
                    anchor = tuple(focus)
                    inclusive = True

            def _page_rows() -> list[sqlite3.Row]:
                comparison = ">" if reverse else ("<=" if inclusive else "<")
                where = f"AND ({order_key}) {comparison} (?, ?, ?, ?)" if anchor is not None else ""
                sort = ", ".join(f"{column} {'ASC' if reverse else 'DESC'}" for column in order)
                return self._conn.execute(
                    f"""
                    SELECT a.*, COALESCE(a.pinned_at_epoch, 0) AS pin_sort,
                           (a.publish_seq > ? AND r.publish_seq IS NULL) AS is_unread
                    FROM announcements AS a
                    LEFT JOIN announcement_version_reads AS r ON r.username = ? AND r.publish_seq = a.publish_seq
                    WHERE a.publish_seq <= ? {where}
                    ORDER BY {sort} LIMIT ? OFFSET ?
                    """,
                    (status["last_read_seq"], username.strip(), snapshot, *(anchor or ()), safe_limit + 1, safe_offset),
                ).fetchall()

            rows = _page_rows()
            if not rows and anchor is not None:
                # The remaining page may have been deleted or republished since we served the cursor.
                anchor = None
                reverse = False
                rows = _page_rows()
            more = len(rows) > safe_limit
            if more:
                rows.pop()
            if reverse:
                rows.reverse()

            def _page_cursor(row: sqlite3.Row, direction: str) -> str | None:
                key = (row["is_pinned"], row["pin_sort"], row["published_at_epoch"], row["announcement_id"])
                comparison = ">" if direction == "prev" else "<"
                if not self._conn.execute(
                    f"""
                    SELECT 1 FROM announcements AS a
                    WHERE a.publish_seq <= ? AND ({order_key}) {comparison} (?, ?, ?, ?) LIMIT 1
                    """,
                    (snapshot, *key),
                ).fetchone():
                    return None
                return ":".join(map(str, (revision, snapshot, direction, *key)))

            items = []
            for row in rows:
                item = self._row_to_announcement(row)
                item["is_unread"] = bool(row["is_unread"])
                item["sender_name"] = (
                    item["last_sent_by_display_name"].strip()
                    or item["last_sent_by"].strip()
                    or item["author_display_name"].strip()
                    or item["author_username"].strip()
                    or "管理员"
                )
                items.append(item)
            return {
                **status,
                "snapshot_seq": snapshot,
                "items": items,
                "previous_cursor": _page_cursor(rows[0], "prev") if rows and (reverse and more or not reverse and anchor) else None,
                "next_cursor": _page_cursor(rows[-1], "next") if rows and (not reverse and more or reverse) else None,
            }

    def poll_announcement_notifications(
        self,
        *,
        after_seq: int | None = None,
        limit: int = 20,
        exclude_operator: str = "",
        reader_username: str = "",
    ) -> dict[str, Any]:
        """Return incremental admin announcement notifications ordered by publish_seq ASC."""
        safe_limit = max(1, min(50, int(limit)))
        clean_exclude = str(exclude_operator or "").strip()
        clean_reader = str(reader_username or "").strip()
        with self._lock:
            if clean_reader:
                status = self.get_announcement_status_summary(clean_reader)
                last_read_seq = status["last_read_seq"]
                latest_seq = status["latest_seq"]
                total_count = status["total"]
                unread_count = status["unread_count"]
                latest_unread_id = status["latest_id"]
                latest_unread_title = status["latest_title"]
            else:
                last_read_seq = 0
                latest_seq = self._current_announcement_publish_seq_locked()
                total_count = self._conn.execute("SELECT COUNT(*) FROM announcements").fetchone()[0]
                unread_count = 0
                latest_unread_id = None
                latest_unread_title = ""
            if after_seq is None or (clean_reader and not unread_count):
                return {
                    "latest_seq": latest_seq,
                    "has_more": False,
                    "items": [],
                    "unread_count": unread_count,
                    "total_count": total_count,
                    "latest_id": latest_unread_id,
                    "latest_title": latest_unread_title,
                }
            # A refreshed tab's notification cursor can lag behind its read receipts.
            cursor_val = max(int(after_seq), last_read_seq)
            rows = self._conn.execute(
                """
                SELECT a.* FROM announcements AS a
                LEFT JOIN announcement_version_reads AS r ON r.username = ? AND r.publish_seq = a.publish_seq
                WHERE a.publish_seq > ? AND r.publish_seq IS NULL
                  AND (? = '' OR a.last_sent_by <> ?)
                ORDER BY a.publish_seq ASC
                LIMIT ?
                """,
                (clean_reader, cursor_val, clean_exclude, clean_exclude, safe_limit + 1),
            ).fetchall()
            has_more = len(rows) > safe_limit
            rows = rows[:safe_limit]
            items: list[dict[str, Any]] = []
            for row in rows:
                aid = int(row["announcement_id"])
                send_count = int(row["send_count"] or 1)
                published_dt = _epoch_to_utc8(float(row["published_at_epoch"]))
                sender_name = (
                    str(row["last_sent_by_display_name"] or "").strip()
                    or str(row["last_sent_by"] or "").strip()
                    or str(row["author_display_name"] or "").strip()
                    or str(row["author_username"] or "").strip()
                    or "管理员"
                )
                items.append(
                    {
                        "announcement_id": aid,
                        "publish_seq": int(row["publish_seq"]),
                        "title": str(row["title"] or ""),
                        "content_preview": truncate_notification_text(
                            str(row["content"] or ""), limit=120
                        ),
                        "is_pinned": bool(row["is_pinned"]),
                        "send_count": send_count,
                        "is_resent": send_count > 1,
                        "sender_name": sender_name,
                        "published_hm": published_dt.strftime("%H:%M"),
                        "published_at_utc8": published_dt.strftime("%Y-%m-%d %H:%M"),
                        "target_url": build_announcement_target_url(aid),
                    }
                )
            if has_more and items:
                latest_seq = items[-1]["publish_seq"]
            return {
                "latest_seq": latest_seq,
                "has_more": has_more,
                "items": items,
                "unread_count": unread_count,
                "total_count": total_count,
                "latest_id": latest_unread_id,
                "latest_title": latest_unread_title,
            }

    # ------------------------------------------------------------------
    # Librarian-to-Admin Feedback (staff_feedback_items)
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_staff_feedback_attachment(row: sqlite3.Row) -> dict[str, Any]:
        aid = int(row["attachment_id"])
        return {
            "attachment_id": aid,
            "feedback_id": int(row["feedback_id"]),
            "kind": str(row["kind"] or "file"),
            "original_filename": str(row["original_filename"] or ""),
            "mime_type": str(row["mime_type"] or ""),
            "byte_size": int(row["byte_size"] or 0),
            "storage_name": str(row["storage_name"] or ""),
            "sha256": str(row["sha256"] or ""),
            "created_at_epoch": float(row["created_at_epoch"]),
            "created_at_utc": str(row["created_at_utc"] or ""),
            "url": f"/dashboard/staff-feedback/attachments/{aid}",
        }

    @staticmethod
    def _row_to_staff_feedback(
        row: sqlite3.Row,
        *,
        attachments: Sequence[dict[str, Any]] = (),
    ) -> dict[str, Any]:
        created_epoch = float(row["created_at_epoch"])
        updated_epoch = float(row["updated_at_epoch"])
        handled_epoch = (
            float(row["handled_at_epoch"]) if row["handled_at_epoch"] is not None else None
        )
        created_dt = _epoch_to_utc8(created_epoch)
        updated_dt = _epoch_to_utc8(updated_epoch)
        handled_dt = _epoch_to_utc8(handled_epoch) if handled_epoch is not None else None
        att_list = list(attachments)
        return {
            "feedback_id": int(row["feedback_id"]),
            "category": str(row["category"] or "other"),
            "title": str(row["title"] or ""),
            "content": str(row["content"] or ""),
            "page_context": str(row["page_context"] or ""),
            "status": str(row["status"] or "open"),
            "submitter_username": str(row["submitter_username"] or ""),
            "submitter_display_name": str(row["submitter_display_name"] or ""),
            "created_at_epoch": created_epoch,
            "created_at_utc": str(row["created_at_utc"] or ""),
            "created_at_utc8": created_dt.strftime("%Y-%m-%d %H:%M"),
            "created_hm": created_dt.strftime("%H:%M"),
            "updated_at_epoch": updated_epoch,
            "updated_at_utc": str(row["updated_at_utc"] or ""),
            "updated_at_utc8": updated_dt.strftime("%Y-%m-%d %H:%M"),
            "admin_reply": str(row["admin_reply"] or ""),
            "handled_by": str(row["handled_by"] or ""),
            "handled_by_display_name": str(row["handled_by_display_name"] or ""),
            "handled_at_epoch": handled_epoch,
            "handled_at_utc": str(row["handled_at_utc"] or "") if row["handled_at_utc"] else "",
            "handled_at_utc8": handled_dt.strftime("%Y-%m-%d %H:%M") if handled_dt else "",
            "submitter_unread_reply": bool(row["submitter_unread_reply"]),
            "attachments": att_list,
        }

    def _hydrate_staff_feedback_rows_locked(
        self,
        rows: Sequence[sqlite3.Row],
    ) -> list[dict[str, Any]]:
        if not rows:
            return []
        ids = [int(r["feedback_id"]) for r in rows]
        placeholders = ", ".join("?" for _ in ids)
        att_rows = self._conn.execute(
            f"""
            SELECT * FROM staff_feedback_attachments
            WHERE feedback_id IN ({placeholders})
            ORDER BY attachment_id ASC
            """,
            tuple(ids),
        ).fetchall()
        by_fb: dict[int, list[dict[str, Any]]] = {}
        for arow in att_rows:
            att = self._row_to_staff_feedback_attachment(arow)
            by_fb.setdefault(att["feedback_id"], []).append(att)
        return [
            self._row_to_staff_feedback(r, attachments=by_fb.get(int(r["feedback_id"]), ()))
            for r in rows
        ]

    def create_staff_feedback(
        self,
        *,
        category: str,
        title: str,
        content: str,
        page_context: str = "",
        submitter_username: str,
        submitter_display_name: str = "",
        attachments: Sequence[Mapping[str, Any]] = (),
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Persist a librarian feedback submission and any validated attachments."""
        clean_cat = str(category or "").strip().lower()
        if clean_cat not in STAFF_FEEDBACK_CATEGORIES:
            raise ValueError("invalid_staff_feedback_category")
        clean_title = " ".join(str(title or "").split()).strip()
        if not clean_title or len(clean_title) > STAFF_FEEDBACK_TITLE_MAX_LEN:
            raise ValueError("invalid_staff_feedback_title")
        clean_content = str(content or "").strip()
        if not clean_content or len(clean_content) > STAFF_FEEDBACK_CONTENT_MAX_LEN:
            raise ValueError("invalid_staff_feedback_content")
        clean_context = " ".join(str(page_context or "").split()).strip()
        if len(clean_context) > STAFF_FEEDBACK_CONTEXT_MAX_LEN:
            clean_context = clean_context[:STAFF_FEEDBACK_CONTEXT_MAX_LEN]
        clean_user = str(submitter_username or "").strip()[:64]
        if not clean_user:
            raise ValueError("invalid_staff_feedback_submitter")
        clean_display = str(submitter_display_name or "").strip()[:64] or clean_user

        now_val = float(self._clock() if now_epoch is None else now_epoch)
        now_utc = _utc_iso(now_val)
        att_rows_to_insert: list[tuple[str, str, str, int, str, str, float, str]] = []
        for entry in attachments:
            if not isinstance(entry, Mapping):
                raise ValueError("invalid_staff_feedback_attachment")
            kind = str(entry.get("kind") or "").strip().lower()
            if kind not in {"image", "video", "file"}:
                raise ValueError("invalid_staff_feedback_attachment_kind")
            orig_name = str(entry.get("original_filename") or "").strip()[:120]
            mime = str(entry.get("mime_type") or "").strip().lower()[:120]
            byte_size = max(0, int(entry.get("byte_size") or 0))
            storage_name = str(entry.get("storage_name") or "").strip()
            sha256 = str(entry.get("sha256") or "").strip()[:64]
            if not mime or not storage_name:
                raise ValueError("invalid_staff_feedback_attachment")
            att_rows_to_insert.append(
                (kind, orig_name, mime, byte_size, storage_name, sha256, now_val, now_utc)
            )

        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    """
                    INSERT INTO staff_feedback_items(
                        category, title, content, page_context, status,
                        submitter_username, submitter_display_name,
                        created_at_epoch, created_at_utc,
                        updated_at_epoch, updated_at_utc,
                        submitter_unread_reply
                    ) VALUES (?, ?, ?, ?, 'open', ?, ?, ?, ?, ?, ?, 0)
                    """,
                    (
                        clean_cat,
                        clean_title,
                        clean_content,
                        clean_context,
                        clean_user,
                        clean_display,
                        now_val,
                        now_utc,
                        now_val,
                        now_utc,
                    ),
                )
                fid = int(cur.lastrowid)
                for row_vals in att_rows_to_insert:
                    self._conn.execute(
                        """
                        INSERT INTO staff_feedback_attachments(
                            feedback_id, kind, original_filename, mime_type,
                            byte_size, storage_name, sha256, created_at_epoch, created_at_utc
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (fid, *row_vals),
                    )
                item_row = self._conn.execute(
                    "SELECT * FROM staff_feedback_items WHERE feedback_id = ?",
                    (fid,),
                ).fetchone()
                assert item_row is not None
                return self._hydrate_staff_feedback_rows_locked([item_row])[0]

    def get_staff_feedback(self, feedback_id: int) -> dict[str, Any] | None:
        """Return a single staff feedback item with attachments, or None if not found."""
        fid = int(feedback_id)
        if fid < 1:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM staff_feedback_items WHERE feedback_id = ?",
                (fid,),
            ).fetchone()
            if row is None:
                return None
            return self._hydrate_staff_feedback_rows_locked([row])[0]

    def list_staff_feedback_media_storage_names(self) -> list[str]:
        """Return distinct storage names referenced by staff feedback attachments."""
        with self._lock:
            return [
                str(row[0]) for row in self._conn.execute(
                    "SELECT DISTINCT storage_name FROM staff_feedback_attachments"
                )
            ]

    def get_staff_feedback_attachment(self, attachment_id: int) -> dict[str, Any] | None:
        """Return attachment metadata joined with parent feedback submitter and status."""
        aid = int(attachment_id)
        if aid < 1:
            return None
        with self._lock:
            row = self._conn.execute(
                """
                SELECT a.*, i.submitter_username, i.status AS feedback_status
                FROM staff_feedback_attachments AS a
                JOIN staff_feedback_items AS i ON i.feedback_id = a.feedback_id
                WHERE a.attachment_id = ?
                """,
                (aid,),
            ).fetchone()
            if row is None:
                return None
            out = self._row_to_staff_feedback_attachment(row)
            out["submitter_username"] = str(row["submitter_username"] or "")
            out["feedback_status"] = str(row["feedback_status"] or "")
            return out

    @staticmethod
    def _staff_feedback_where(
        status: str, category: str, submitter_username: str | None,
    ) -> tuple[str, list[str]]:
        clauses: list[str] = []
        params: list[str] = []
        if status in STAFF_FEEDBACK_STATUSES:
            clauses.append("status = ?")
            params.append(status)
        if category in STAFF_FEEDBACK_CATEGORIES:
            clauses.append("category = ?")
            params.append(category)
        if submitter_username is not None:
            clauses.append("submitter_username = ?")
            params.append(str(submitter_username).strip())
        return (f"WHERE {' AND '.join(clauses)}" if clauses else "WHERE 1"), params

    def _list_staff_feedback_locked(
        self, where_sql: str, params: Sequence[str], limit: int, offset: int,
    ) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            f"""
            SELECT * FROM staff_feedback_items
            {where_sql}
            ORDER BY created_at_epoch DESC, feedback_id DESC
            LIMIT ? OFFSET ?
            """,
            (*params, limit, offset),
        ).fetchall()
        return self._hydrate_staff_feedback_rows_locked(rows)

    def list_staff_feedback(
        self,
        *,
        status: str = "all",
        category: str = "all",
        submitter_username: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """List staff feedback items filtered by status, category, and optional submitter."""
        where_sql, params = self._staff_feedback_where(
            str(status or "all").strip().lower(),
            str(category or "all").strip().lower(),
            submitter_username,
        )
        with self._lock:
            return self._list_staff_feedback_locked(
                where_sql, params, max(1, min(int(limit), 500)), max(0, int(offset)),
            )

    def load_staff_feedback_page(
        self,
        *,
        status: str,
        category: str,
        submitter_username: str | None,
        page: int,
        focus_id: int | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, int], int, int]:
        """Read one filtered page, its pagination, and counts from the same snapshot."""
        page_size = 200
        where_sql, params = self._staff_feedback_where(status, category, submitter_username)
        with self._lock, self._conn:
            self._conn.execute("BEGIN")
            counts = self.count_staff_feedback(submitter_username=submitter_username)
            if category in STAFF_FEEDBACK_CATEGORIES:
                total = self._conn.execute(
                    f"SELECT COUNT(*) FROM staff_feedback_items {where_sql}", params,
                ).fetchone()[0]
            else:
                total = counts[status if status in STAFF_FEEDBACK_STATUSES else "total"]
            page_count = max(1, (total + page_size - 1) // page_size)
            page = min(max(1, page), page_count)
            if focus_id is not None:
                target = self._conn.execute(
                    f"SELECT created_at_epoch, feedback_id FROM staff_feedback_items {where_sql} AND feedback_id = ?",
                    (*params, focus_id),
                ).fetchone()
                if target is not None:
                    preceding = self._conn.execute(
                        f"SELECT COUNT(*) FROM staff_feedback_items {where_sql}"
                        " AND (created_at_epoch, feedback_id) > (?, ?)",
                        (*params, *target),
                    ).fetchone()[0]
                    page = preceding // page_size + 1

            rows = self._list_staff_feedback_locked(where_sql, params, page_size, (page - 1) * page_size)
            return rows, counts, page, page_count

    def count_staff_feedback(
        self,
        *,
        submitter_username: str | None = None,
    ) -> dict[str, int]:
        """Return staff feedback status and unread-reply counts globally or for one submitter."""
        where_sql = ""
        params: tuple[Any, ...] = ()
        if submitter_username is not None:
            where_sql = "WHERE submitter_username = ?"
            params = (str(submitter_username).strip(),)
        with self._lock:
            row = self._conn.execute(
                f"""
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN status = 'open' THEN 1 ELSE 0 END) AS open_cnt,
                    SUM(CASE WHEN status = 'in_progress' THEN 1 ELSE 0 END) AS in_progress_cnt,
                    SUM(CASE WHEN status = 'resolved' THEN 1 ELSE 0 END) AS resolved_cnt,
                    SUM(CASE WHEN status = 'closed' THEN 1 ELSE 0 END) AS closed_cnt,
                    SUM(CASE WHEN submitter_unread_reply = 1 THEN 1 ELSE 0 END) AS unread_reply_cnt
                FROM staff_feedback_items
                {where_sql}
                """,
                params,
            ).fetchone()
            total = int(row["total"] or 0) if row is not None else 0
            open_cnt = int(row["open_cnt"] or 0) if row is not None else 0
            in_prog = int(row["in_progress_cnt"] or 0) if row is not None else 0
            resolved = int(row["resolved_cnt"] or 0) if row is not None else 0
            closed = int(row["closed_cnt"] or 0) if row is not None else 0
            unread_reply = int(row["unread_reply_cnt"] or 0) if row is not None else 0
            return {
                "total": total,
                "open": open_cnt,
                "in_progress": in_prog,
                "resolved": resolved,
                "closed": closed,
                "active": open_cnt + in_prog,
                "unread_reply": unread_reply,
            }

    def update_staff_feedback_admin(
        self,
        feedback_id: int,
        *,
        status: str,
        admin_reply: str,
        operator_username: str,
        operator_display_name: str = "",
        now_epoch: float | None = None,
    ) -> dict[str, Any] | None:
        """Update status and administrator reply on a staff feedback item."""
        fid = int(feedback_id)
        if fid < 1:
            return None
        clean_status = str(status or "").strip().lower()
        if clean_status not in STAFF_FEEDBACK_STATUSES:
            raise ValueError("invalid_staff_feedback_status")
        clean_reply = str(admin_reply or "").strip()
        if len(clean_reply) > STAFF_FEEDBACK_REPLY_MAX_LEN:
            raise ValueError("invalid_staff_feedback_reply")
        clean_op = str(operator_username or "").strip()[:64]
        clean_display = str(operator_display_name or "").strip()[:64] or clean_op
        now_val = float(self._clock() if now_epoch is None else now_epoch)
        now_utc = _utc_iso(now_val)

        with self._lock:
            with self._conn:
                existing = self._conn.execute(
                    "SELECT * FROM staff_feedback_items WHERE feedback_id = ?",
                    (fid,),
                ).fetchone()
                if existing is None:
                    return None
                prev_status = str(existing["status"] or "")
                prev_reply = str(existing["admin_reply"] or "")
                submitter = str(existing["submitter_username"] or "")
                if clean_status == prev_status and clean_reply == prev_reply:
                    return self._hydrate_staff_feedback_rows_locked([existing])[0]
                prev_unread = int(existing["submitter_unread_reply"] or 0)
                changed_for_submitter = (clean_op != submitter) and (
                    (clean_reply != prev_reply and clean_reply != "")
                    or (clean_status != prev_status)
                )
                next_unread = 1 if changed_for_submitter else prev_unread
                self._conn.execute(
                    """
                    UPDATE staff_feedback_items
                    SET status = ?,
                        admin_reply = ?,
                        handled_by = ?,
                        handled_by_display_name = ?,
                        handled_at_epoch = ?,
                        handled_at_utc = ?,
                        updated_at_epoch = ?,
                        updated_at_utc = ?,
                        submitter_unread_reply = ?
                    WHERE feedback_id = ?
                    """,
                    (
                        clean_status,
                        clean_reply,
                        clean_op,
                        clean_display,
                        now_val,
                        now_utc,
                        now_val,
                        now_utc,
                        next_unread,
                        fid,
                    ),
                )
                updated = self._conn.execute(
                    "SELECT * FROM staff_feedback_items WHERE feedback_id = ?",
                    (fid,),
                ).fetchone()
                assert updated is not None
                return self._hydrate_staff_feedback_rows_locked([updated])[0]

    def staff_feedback_updates(self, username: str) -> dict[str, int]:
        """Return only the submitter's counters and last update, never reply text."""
        with self._lock:
            row = self._conn.execute(
                """SELECT SUM(submitter_unread_reply), MAX(handled_at_epoch)
                   FROM staff_feedback_items WHERE submitter_username = ?""",
                (username,),
            ).fetchone()
            return {
                "staff_feedback_unread_reply_count": int(row[0] or 0),
                "staff_feedback_revision": int((row[1] or 0) * 1_000_000),
            }

    @staticmethod
    def staff_feedback_reply_revision(row: Mapping[str, Any] | sqlite3.Row) -> str:
        """Identify the displayed admin update, including changes at the same timestamp."""
        fields = (
            row["handled_at_epoch"], row["handled_by"], row["handled_by_display_name"],
            row["status"], row["admin_reply"],
        )
        return hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()[:32]

    def mark_staff_feedback_replies_seen(
        self, submitter_username: str, revisions: Mapping[int, str],
    ) -> int:
        """Acknowledge only the submitter's unread updates that match the page they saw."""
        if not revisions:
            return 0
        owner_scope = "submitter_username = ? AND submitter_unread_reply = 1"
        placeholders = ",".join("?" for _ in revisions)
        with self._lock, self._conn:
            # Keep the revision check and update atomic across database connections.
            self._conn.execute("BEGIN IMMEDIATE")
            rows = self._conn.execute(
                "SELECT feedback_id, handled_at_epoch, handled_by, handled_by_display_name, status, admin_reply"
                f" FROM staff_feedback_items WHERE {owner_scope} AND feedback_id IN ({placeholders})",
                (submitter_username, *revisions),
            )
            seen = [
                row["feedback_id"] for row in rows
                if revisions[row["feedback_id"]] == self.staff_feedback_reply_revision(row)
            ]
            if not seen:
                return 0
            return self._conn.execute(
                "UPDATE staff_feedback_items SET submitter_unread_reply = 0"
                f" WHERE {owner_scope} AND feedback_id IN ({','.join('?' for _ in seen)})",
                (submitter_username, *seen),
            ).rowcount

    def _staff_feedback_storage_names_locked(self, feedback_id: int) -> list[str]:
        return [row[0] for row in self._conn.execute(
            "SELECT storage_name FROM staff_feedback_attachments WHERE feedback_id = ? ORDER BY attachment_id",
            (feedback_id,),
        )]

    def _recover_staff_feedback_deletes(self, feedback_id: int | None = None) -> None:
        media = self.staff_feedback_media_store
        if media is None:
            return
        failure: OSError | sqlite3.Error | None = None
        try:
            with self._lock:
                # Hold SQLite's writer lock while deciding whether staged files belong to a committed delete.
                self._conn.execute("BEGIN IMMEDIATE")
                try:
                    if feedback_id is None:
                        ids = media.staged_delete_ids()
                        ids.update(int(row[0][len(_STAFF_FEEDBACK_DELETE_KEY_PREFIX):]) for row in self._conn.execute(
                            "SELECT key FROM schema_meta WHERE key GLOB ?",
                            (_STAFF_FEEDBACK_DELETE_KEY_PREFIX + "*",),
                        ))
                    else:
                        ids = (feedback_id,)
                    changed = False
                    for fid in ids:
                        key = f"{_STAFF_FEEDBACK_DELETE_KEY_PREFIX}{fid}"
                        record = self._conn.execute("SELECT value FROM schema_meta WHERE key = ?", (key,)).fetchone()
                        names = json.loads(record[0]) if record else self._staff_feedback_storage_names_locked(fid)
                        try:
                            if names:
                                media.finish_staged_delete(fid, names, committed=record is not None)
                        except OSError as exc:
                            if failure is None:
                                failure = exc
                            continue
                        if record is not None:
                            changed |= self._conn.execute("DELETE FROM schema_meta WHERE key = ?", (key,)).rowcount > 0
                    if changed:
                        self._conn.commit()
                    else:
                        self._conn.rollback()
                except BaseException:
                    if self._conn.in_transaction:
                        self._conn.rollback()
                    raise
        except (OSError, sqlite3.Error) as exc:
            failure = exc
        if failure is not None:
            log_warning(
                "storage", "staff_feedback.delete_recovery_failed",
                "馆员反馈附件暂存处理失败，将在重试删除或下次启动时继续处理",
                detail={"feedback_id": feedback_id, "errno": getattr(failure, "errno", None)}, store=self,
            )

    def delete_staff_feedback(
        self,
        feedback_id: int,
        *,
        only_if_submitter: str | None = None,
        only_if_open: bool = False,
    ) -> tuple[bool, list[str]]:
        """Stage attachments, commit feedback deletion, then clean up the staged files."""
        fid = int(feedback_id)
        if fid < 1:
            return False, []
        storage_names: list[str] = []
        with self._lock:
            try:
                with self._conn:
                    self._conn.execute("BEGIN IMMEDIATE")
                    row = self._conn.execute(
                        "SELECT submitter_username, status FROM staff_feedback_items WHERE feedback_id = ?",
                        (fid,),
                    ).fetchone()
                    if row is not None:
                        if only_if_submitter is not None and row["submitter_username"] != only_if_submitter.strip():
                            return False, []
                        if only_if_open and row["status"] != "open":
                            return False, []
                        storage_names = self._staff_feedback_storage_names_locked(fid)
                        if storage_names:
                            media = self.staff_feedback_media_store
                            if media is None:
                                raise OSError("staff_feedback_media_store_unavailable")
                            media.stage_delete(fid, storage_names)
                            self._conn.execute(
                                "INSERT INTO schema_meta(key, value) VALUES (?, ?)",
                                (f"{_STAFF_FEEDBACK_DELETE_KEY_PREFIX}{fid}", json.dumps(storage_names)),
                            )
                        self._conn.execute("DELETE FROM staff_feedback_items WHERE feedback_id = ?", (fid,))
            except BaseException:
                if storage_names:
                    self._recover_staff_feedback_deletes(fid)
                raise
            if storage_names or row is None:
                self._recover_staff_feedback_deletes(fid)
        return row is not None, storage_names

    def poll_staff_feedback_notifications(
        self,
        *,
        after_id: int | None = None,
        limit: int = 20,
        exclude_submitter: str = "",
    ) -> dict[str, Any]:
        """Poll incremental librarian feedback submissions for administrator desktop/toast alerts."""
        safe_limit = max(1, min(int(limit), 50))
        clean_exclude = str(exclude_submitter or "").strip()
        with self._lock:
            max_row = self._conn.execute(
                "SELECT COALESCE(MAX(feedback_id), 0) AS max_id FROM staff_feedback_items"
            ).fetchone()
            latest_id = int(max_row["max_id"]) if max_row is not None else 0
            open_row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM staff_feedback_items WHERE status = 'open'"
            ).fetchone()
            open_count = int(open_row["cnt"]) if open_row is not None else 0
            if after_id is None:
                return {
                    "latest_id": latest_id,
                    "open_count": open_count,
                    "has_more": False,
                    "items": [],
                }
            cursor_val = max(0, int(after_id))
            if clean_exclude:
                rows = self._conn.execute(
                    """
                    SELECT * FROM staff_feedback_items
                    WHERE feedback_id > ? AND submitter_username <> ?
                    ORDER BY feedback_id ASC
                    LIMIT ?
                    """,
                    (cursor_val, clean_exclude, safe_limit + 1),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM staff_feedback_items
                    WHERE feedback_id > ?
                    ORDER BY feedback_id ASC
                    LIMIT ?
                    """,
                    (cursor_val, safe_limit + 1),
                ).fetchall()
            has_more = len(rows) > safe_limit
            rows = rows[:safe_limit]
            hydrated = self._hydrate_staff_feedback_rows_locked(rows)
            items: list[dict[str, Any]] = []
            for item in hydrated:
                fid = int(item["feedback_id"])
                atts = item.get("attachments") or []
                video_cnt = sum(1 for a in atts if a.get("kind") == "video")
                image_cnt = sum(1 for a in atts if a.get("kind") == "image")
                submitter_name = (
                    str(item.get("submitter_display_name") or "").strip()
                    or str(item.get("submitter_username") or "").strip()
                    or "馆员"
                )
                items.append(
                    {
                        "feedback_id": fid,
                        "category": str(item.get("category") or "other"),
                        "title": str(item.get("title") or ""),
                        "content_preview": truncate_notification_text(
                            str(item.get("content") or ""),
                            limit=120,
                        ),
                        "submitter_name": submitter_name,
                        "created_hm": str(item.get("created_hm") or ""),
                        "attachment_count": len(atts),
                        "video_count": video_cnt,
                        "image_count": image_cnt,
                        "target_url": build_staff_feedback_target_url(fid),
                    }
                )
            if has_more and items:
                latest_id = int(items[-1]["feedback_id"])
            return {
                "latest_id": latest_id,
                "open_count": open_count,
                "has_more": has_more,
                "items": items,
            }
