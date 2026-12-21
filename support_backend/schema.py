"""SQLite schema DDL, serializable snapshots, and coercion helpers for SupportStore."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from typing import Any

from .filters import FilterDecision, default_same_case_matcher

SCHEMA_VERSION = 21


def utc_iso(epoch_seconds: float) -> str:
    """Format a UTC timestamp as an ISO-8601 second-resolution string."""
    return datetime.fromtimestamp(epoch_seconds, tz=timezone.utc).isoformat(timespec="seconds")


def coerce_str(value: Any) -> str:
    return value if isinstance(value, str) else ""


def coerce_msg_id(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if type(value) is int:
        return str(value)
    return ""


def coerce_headers_json(value: Any) -> str:
    if not isinstance(value, dict):
        return "{}"
    cleaned = {
        str(k): str(v)
        for k, v in value.items()
        if isinstance(k, str) and isinstance(v, str)
    }
    return json.dumps(cleaned, ensure_ascii=False, separators=(",", ":"))


def default_same_case_adapter(
    merged_text: str, open_case: dict[str, Any], now_epoch: float
) -> tuple[bool, str]:
    return default_same_case_matcher(merged_text, open_case, now_epoch=now_epoch)


@dataclass(frozen=True, slots=True)
class StaffCaseSnapshot:
    """Serializable summary of an open or closed staff case / to-do."""

    case_id: int
    account_id: str
    reader_id: str
    case_kind: str
    status: str
    summary: str
    latest_message: str
    created_at_utc: str
    updated_at_utc: str
    updated_at_epoch: float
    closed_at_utc: str | None = None
    resolution_note: str = ""
    closed_by: str = ""
    department: str = "circulation"
    campus: str | None = None
    needs_campus: bool = False
    campus_asked_at_epoch: float | None = None
    transfer_version: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "account_id": self.account_id,
            "reader_id": self.reader_id,
            "case_kind": self.case_kind,
            "status": self.status,
            "summary": self.summary,
            "latest_message": self.latest_message,
            "created_at_utc": self.created_at_utc,
            "updated_at_utc": self.updated_at_utc,
            "updated_at_epoch": self.updated_at_epoch,
            "closed_at_utc": self.closed_at_utc,
            "resolution_note": self.resolution_note,
            "closed_by": self.closed_by,
            "department": self.department,
            "campus": self.campus,
            "needs_campus": self.needs_campus,
            "campus_asked_at_epoch": self.campus_asked_at_epoch,
            "transfer_version": self.transfer_version,
        }


@dataclass(frozen=True, slots=True)
class BatchSnapshot:
    """Current state of one merge batch."""

    batch_id: int
    account_id: str
    reader_id: str
    status: str
    first_received_at_epoch: float
    last_received_at_epoch: float
    quiet_deadline_epoch: float
    max_deadline_epoch: float
    flush_at_epoch: float
    message_count: int
    merged_text: str | None
    flushed_at_epoch: float | None
    route_stage: str
    staff_case_id: int | None
    generation: int = 1
    preempt_count: int = 0
    preempt_locked: bool = False
    maintenance_epoch: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "account_id": self.account_id,
            "reader_id": self.reader_id,
            "status": self.status,
            "first_received_at_epoch": self.first_received_at_epoch,
            "last_received_at_epoch": self.last_received_at_epoch,
            "quiet_deadline_epoch": self.quiet_deadline_epoch,
            "max_deadline_epoch": self.max_deadline_epoch,
            "flush_at_epoch": self.flush_at_epoch,
            "message_count": self.message_count,
            "merged_text": self.merged_text,
            "flushed_at_epoch": self.flushed_at_epoch,
            "route_stage": self.route_stage,
            "staff_case_id": self.staff_case_id,
            "generation": self.generation,
            "preempt_count": self.preempt_count,
            "preempt_locked": self.preempt_locked,
        }


@dataclass(frozen=True, slots=True)
class FlushOutcome:
    """Result returned whenever a merge batch finishes flushing."""

    batch: BatchSnapshot
    event_seqs: tuple[int, ...]
    route_stage: str
    staff_case_id: int | None = None
    same_case_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch": self.batch.to_dict(),
            "event_seqs": list(self.event_seqs),
            "route_stage": self.route_stage,
            "staff_case_id": self.staff_case_id,
            "same_case_reason": self.same_case_reason,
        }


@dataclass(frozen=True, slots=True)
class IngestResult:
    """Outcome of recording an inbound event and running Filter + Merge enqueue."""

    duplicate: bool
    seq: int
    received_at_epoch: float
    filter_decision: FilterDecision
    batch: BatchSnapshot | None = None
    feedback_id: int | None = None
    staff_case_id: int | None = None
    pre_flushed: tuple[FlushOutcome, ...] = ()
    preempted_batch_id: int | None = None
    queued_behind_batch_id: int | None = None
    allowlist_enrolled: bool | None = None
    pending_media_attachment_id: int | None = None
    pending_media_wechat_id: str = ""
    pending_media_pic_url: str = ""
    maintenance_epoch: int = 0
    pending_direct_reply: bool = False


@dataclass(frozen=True, slots=True)
class MediaAttachmentSnapshot:
    """Serializable metadata record for an inbound or outbound media attachment."""

    attachment_id: int
    direction: str
    account_id: str
    reader_id: str
    event_seq: int | None = None
    batch_id: int | None = None
    case_id: int | None = None
    reply_id: int | None = None
    wechat_media_id: str = ""
    source_url: str = ""
    mime_type: str = ""
    byte_size: int = 0
    storage_name: str = ""
    sha256: str = ""
    fetch_status: str = "pending"
    fetch_error: str = ""
    created_at_epoch: float = 0.0
    created_at_utc: str = ""
    expires_at_epoch: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "attachment_id": self.attachment_id,
            "direction": self.direction,
            "account_id": self.account_id,
            "reader_id": self.reader_id,
            "event_seq": self.event_seq,
            "batch_id": self.batch_id,
            "case_id": self.case_id,
            "reply_id": self.reply_id,
            "wechat_media_id": self.wechat_media_id,
            "source_url": self.source_url,
            "mime_type": self.mime_type,
            "byte_size": self.byte_size,
            "storage_name": self.storage_name,
            "sha256": self.sha256,
            "fetch_status": self.fetch_status,
            "fetch_error": self.fetch_error,
            "created_at_epoch": self.created_at_epoch,
            "created_at_utc": self.created_at_utc,
            "expires_at_epoch": self.expires_at_epoch,
        }


@dataclass(frozen=True, slots=True)
class ClarificationSnapshot:
    """Active or historical single-turn clarification record for a reader."""

    clarify_id: int
    account_id: str
    reader_id: str
    status: str
    original_batch_id: int | None
    original_question: str
    clarify_prompt: str
    attempt_count: int
    asked_at_epoch: float
    asked_at_utc: str
    expires_at_epoch: float
    consumed_at_utc: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "clarify_id": self.clarify_id,
            "account_id": self.account_id,
            "reader_id": self.reader_id,
            "status": self.status,
            "original_batch_id": self.original_batch_id,
            "original_question": self.original_question,
            "clarify_prompt": self.clarify_prompt,
            "attempt_count": self.attempt_count,
            "asked_at_epoch": self.asked_at_epoch,
            "asked_at_utc": self.asked_at_utc,
            "expires_at_epoch": self.expires_at_epoch,
            "consumed_at_utc": self.consumed_at_utc,
        }


@dataclass(frozen=True, slots=True)
class ServiceHealthCheckSnapshot:
    """Recorded result of a single built-in service or API health probe."""

    check_id: int
    service_key: str
    probe_mode: str
    status: str
    latency_ms: int | None
    http_status: int | None
    error_code: str
    summary: str
    detail: dict[str, Any]
    checked_at_epoch: float
    checked_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "check_id": self.check_id,
            "service_key": self.service_key,
            "probe_mode": self.probe_mode,
            "status": self.status,
            "latency_ms": self.latency_ms,
            "http_status": self.http_status,
            "error_code": self.error_code,
            "summary": self.summary,
            "detail": dict(self.detail),
            "checked_at_epoch": self.checked_at_epoch,
            "checked_at_utc": self.checked_at_utc,
        }


@dataclass(frozen=True, slots=True)
class SystemLogSnapshot:
    """Structured operational log record persisted for the admin logs console."""

    log_id: int
    level: str
    component: str
    event: str
    flow_stage: str
    summary: str
    detail: dict[str, Any]
    seq: int | None = None
    batch_id: int | None = None
    case_id: int | None = None
    reply_id: int | None = None
    trace_id: str = ""
    duration_ms: int | None = None
    created_at_epoch: float = 0.0
    created_at_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "log_id": self.log_id,
            "level": self.level,
            "component": self.component,
            "event": self.event,
            "flow_stage": self.flow_stage,
            "summary": self.summary,
            "detail": dict(self.detail),
            "seq": self.seq,
            "batch_id": self.batch_id,
            "case_id": self.case_id,
            "reply_id": self.reply_id,
            "trace_id": self.trace_id,
            "duration_ms": self.duration_ms,
            "created_at_epoch": self.created_at_epoch,
            "created_at_utc": self.created_at_utc,
        }


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS feedback_records (
    feedback_id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL,
    reader_id TEXT NOT NULL,
    event_seq INTEGER,
    created_at_epoch REAL NOT NULL,
    created_at_utc TEXT NOT NULL,
    content TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'recorded',
    staff_note TEXT NOT NULL DEFAULT ''  -- rendered in dashboard_librarian.py; kept for prod DB compatibility
);

CREATE TABLE IF NOT EXISTS staff_cases (
    case_id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL,
    reader_id TEXT NOT NULL,
    source_batch_id INTEGER,
    source_event_seq INTEGER,
    case_kind TEXT NOT NULL DEFAULT 'staff_todo',
    status TEXT NOT NULL DEFAULT 'open',
    summary TEXT NOT NULL,
    latest_message TEXT NOT NULL,
    created_at_epoch REAL NOT NULL,
    created_at_utc TEXT NOT NULL,
    updated_at_epoch REAL NOT NULL,
    updated_at_utc TEXT NOT NULL,
    closed_at_utc TEXT,
    resolution_note TEXT NOT NULL DEFAULT '',
    closed_by TEXT NOT NULL DEFAULT '',
    department TEXT NOT NULL DEFAULT 'circulation',
    campus TEXT,
    needs_campus INTEGER NOT NULL DEFAULT 0,
    campus_asked_at_epoch REAL,
    transfer_version INTEGER NOT NULL DEFAULT 0,
    ignore_revision INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS staff_case_transfers (
    transfer_id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id INTEGER NOT NULL REFERENCES staff_cases(case_id) ON DELETE CASCADE,
    from_department TEXT NOT NULL,
    to_department TEXT NOT NULL,
    actor TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    created_at_epoch REAL NOT NULL,
    created_at_utc TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_staff_case_transfers_case
    ON staff_case_transfers(case_id, transfer_id);

CREATE INDEX IF NOT EXISTS idx_staff_cases_open_reader
    ON staff_cases(account_id, reader_id, status, updated_at_epoch);

CREATE INDEX IF NOT EXISTS idx_staff_cases_status_updated
    ON staff_cases(status, updated_at_epoch DESC, case_id DESC);

CREATE INDEX IF NOT EXISTS idx_staff_cases_created
    ON staff_cases(created_at_epoch);

CREATE INDEX IF NOT EXISTS idx_staff_cases_source_event
    ON staff_cases(source_event_seq) WHERE source_event_seq IS NOT NULL;

CREATE TABLE IF NOT EXISTS merge_batches (
    batch_id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL,
    reader_id TEXT NOT NULL,
    status TEXT NOT NULL,
    first_received_at_epoch REAL NOT NULL,
    last_received_at_epoch REAL NOT NULL,
    quiet_deadline_epoch REAL NOT NULL,
    max_deadline_epoch REAL NOT NULL,
    flush_at_epoch REAL NOT NULL,
    message_count INTEGER NOT NULL DEFAULT 0,
    merged_text TEXT,
    flushed_at_epoch REAL,
    route_stage TEXT NOT NULL DEFAULT 'pending',
    staff_case_id INTEGER REFERENCES staff_cases(case_id),
    generation INTEGER NOT NULL DEFAULT 1,
    preempt_count INTEGER NOT NULL DEFAULT 0,
    preempt_locked INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_merge_status_flush
    ON merge_batches(status, flush_at_epoch);

CREATE TABLE IF NOT EXISTS inbound_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    dedup_key TEXT UNIQUE,
    transport TEXT NOT NULL,
    received_at_epoch REAL NOT NULL,
    received_at_utc TEXT NOT NULL,
    create_time TEXT NOT NULL,
    account_id TEXT NOT NULL,
    reader_id TEXT NOT NULL,
    msg_type TEXT NOT NULL,
    event TEXT NOT NULL,
    msg_id TEXT,
    content TEXT NOT NULL,
    filter_category TEXT NOT NULL,
    filter_reason TEXT NOT NULL,
    batch_id INTEGER REFERENCES merge_batches(batch_id),
    staff_case_id INTEGER REFERENCES staff_cases(case_id),
    feedback_id INTEGER REFERENCES feedback_records(feedback_id),
    client_ip TEXT NOT NULL,
    wx_headers_json TEXT NOT NULL,
    raw_body TEXT NOT NULL,
    expires_at_epoch REAL,
    link_meta_json TEXT NOT NULL DEFAULT '',
    context_consumed_at_epoch REAL,
    ignored_at_epoch REAL,
    ignored_by TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_inbound_reader_time
    ON inbound_events(account_id, reader_id, received_at_epoch);

CREATE INDEX IF NOT EXISTS idx_inbound_category
    ON inbound_events(filter_category, seq);

CREATE INDEX IF NOT EXISTS idx_inbound_expires
    ON inbound_events(expires_at_epoch)
    WHERE expires_at_epoch IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_inbound_received
    ON inbound_events(received_at_epoch);

CREATE INDEX IF NOT EXISTS idx_inbound_batch
    ON inbound_events(batch_id)
    WHERE batch_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS daily_inbound_stats (
    day_utc8 TEXT PRIMARY KEY,
    total_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS batch_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL REFERENCES merge_batches(batch_id),
    event_seq INTEGER NOT NULL UNIQUE REFERENCES inbound_events(seq),
    received_at_epoch REAL NOT NULL,
    text_content TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_batch_messages_order
    ON batch_messages(batch_id, received_at_epoch, event_seq);

CREATE TABLE IF NOT EXISTS staff_case_messages (
    item_id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id INTEGER NOT NULL REFERENCES staff_cases(case_id),
    batch_id INTEGER REFERENCES merge_batches(batch_id),
    event_seq INTEGER REFERENCES inbound_events(seq),
    sender_role TEXT NOT NULL,
    content TEXT NOT NULL,
    operator_username TEXT NOT NULL DEFAULT '',
    created_at_epoch REAL NOT NULL,
    created_at_utc TEXT NOT NULL,
    attachment_id INTEGER,
    link_meta_json TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_staff_case_messages_case_item
    ON staff_case_messages(case_id, item_id);

CREATE INDEX IF NOT EXISTS idx_staff_case_messages_event_seq
    ON staff_case_messages(event_seq)
    WHERE event_seq IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_staff_case_messages_sender_item
    ON staff_case_messages(sender_role, item_id);

CREATE TABLE IF NOT EXISTS outbound_replies (
    reply_id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL,
    reader_id TEXT NOT NULL,
    trigger_kind TEXT NOT NULL,
    trigger_ref_id INTEGER,
    content TEXT NOT NULL,
    delivery_mode TEXT NOT NULL,
    status TEXT NOT NULL,
    errcode INTEGER,
    errmsg TEXT NOT NULL DEFAULT '',
    duration_ms INTEGER,
    operator_username TEXT NOT NULL DEFAULT '',
    created_at_epoch REAL NOT NULL,
    created_at_utc TEXT NOT NULL,
    msg_type TEXT NOT NULL DEFAULT 'text',
    attachment_id INTEGER,
    outbox_run_id INTEGER,
    outbox_event_seq INTEGER,
    outbox_epoch INTEGER,
    outbox_case_context TEXT NOT NULL DEFAULT '',
    outbox_case_id INTEGER,
    outbox_expected_department TEXT,
    outbox_clear_ignored_seq INTEGER,
    outbox_reader_event_seq INTEGER
);

CREATE TABLE IF NOT EXISTS media_attachments (
    attachment_id INTEGER PRIMARY KEY AUTOINCREMENT,
    direction TEXT NOT NULL,
    account_id TEXT NOT NULL,
    reader_id TEXT NOT NULL,
    event_seq INTEGER REFERENCES inbound_events(seq),
    batch_id INTEGER REFERENCES merge_batches(batch_id),
    case_id INTEGER REFERENCES staff_cases(case_id),
    reply_id INTEGER REFERENCES outbound_replies(reply_id),
    wechat_media_id TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',
    mime_type TEXT NOT NULL DEFAULT '',
    byte_size INTEGER NOT NULL DEFAULT 0,
    storage_name TEXT NOT NULL DEFAULT '',
    sha256 TEXT NOT NULL DEFAULT '',
    fetch_status TEXT NOT NULL DEFAULT 'pending',
    fetch_error TEXT NOT NULL DEFAULT '',
    created_at_epoch REAL NOT NULL,
    created_at_utc TEXT NOT NULL,
    expires_at_epoch REAL
);

CREATE TABLE IF NOT EXISTS pending_inbound_work (
    event_seq INTEGER PRIMARY KEY REFERENCES inbound_events(seq) ON DELETE CASCADE,
    reply_kind TEXT NOT NULL,
    reply_ref_id INTEGER,
    attachment_id INTEGER REFERENCES media_attachments(attachment_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_media_attachments_event_seq
    ON media_attachments(event_seq);

CREATE INDEX IF NOT EXISTS idx_media_attachments_pending_inbound
    ON media_attachments(event_seq)
    WHERE direction = 'inbound' AND fetch_status = 'pending';

CREATE INDEX IF NOT EXISTS idx_media_attachments_batch_id
    ON media_attachments(batch_id);

CREATE INDEX IF NOT EXISTS idx_media_attachments_case_id
    ON media_attachments(case_id);

CREATE INDEX IF NOT EXISTS idx_media_attachments_reply_id
    ON media_attachments(reply_id);

CREATE INDEX IF NOT EXISTS idx_media_attachments_expires
    ON media_attachments(expires_at_epoch);

CREATE INDEX IF NOT EXISTS idx_outbound_reader_time
    ON outbound_replies(account_id, reader_id, created_at_epoch);

CREATE INDEX IF NOT EXISTS idx_outbound_trigger
    ON outbound_replies(trigger_kind, trigger_ref_id);

CREATE INDEX IF NOT EXISTS idx_outbound_status_created
    ON outbound_replies(status, created_at_epoch DESC);

CREATE TABLE IF NOT EXISTS clarification_states (
    clarify_id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL,
    reader_id TEXT NOT NULL,
    status TEXT NOT NULL,
    original_batch_id INTEGER REFERENCES merge_batches(batch_id),
    original_question TEXT NOT NULL,
    clarify_prompt TEXT NOT NULL,
    attempt_count INTEGER NOT NULL DEFAULT 1,  -- exposed on ClarificationSnapshot; kept for prod DB compatibility
    asked_at_epoch REAL NOT NULL,
    asked_at_utc TEXT NOT NULL,
    expires_at_epoch REAL NOT NULL,
    consumed_at_utc TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_clarify_active_reader
    ON clarification_states(account_id, reader_id)
    WHERE status = 'awaiting_reply';

CREATE TABLE IF NOT EXISTS triage_runs (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL REFERENCES merge_batches(batch_id),
    account_id TEXT NOT NULL,
    reader_id TEXT NOT NULL,
    generation INTEGER NOT NULL DEFAULT 1,
    clarified_already INTEGER NOT NULL DEFAULT 0,
    stage_path TEXT NOT NULL,
    decision_route TEXT NOT NULL DEFAULT '',
    decision_preset_id TEXT NOT NULL DEFAULT '',
    decision_confidence REAL,
    decision_duration_ms INTEGER,
    preset_id TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',
    section_title TEXT NOT NULL DEFAULT '',
    reply_preview TEXT NOT NULL DEFAULT '',
    staff_case_id INTEGER REFERENCES staff_cases(case_id),
    learned_rule_id INTEGER,
    consumed_clarify_id INTEGER,
    created_at_epoch REAL NOT NULL,
    created_at_utc TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_triage_runs_created
    ON triage_runs(created_at_epoch DESC);

CREATE INDEX IF NOT EXISTS idx_triage_runs_batch
    ON triage_runs(batch_id, run_id DESC);

CREATE INDEX IF NOT EXISTS idx_triage_runs_case
    ON triage_runs(staff_case_id, run_id DESC)
    WHERE staff_case_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS static_allowlist_opt_out (
    account_id TEXT NOT NULL,
    reader_id TEXT NOT NULL,
    PRIMARY KEY (account_id, reader_id)
);

CREATE TABLE IF NOT EXISTS auto_reply_allowlist (
    account_id TEXT NOT NULL,
    reader_id TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'keyword',
    created_at_epoch REAL NOT NULL,
    created_at_utc TEXT NOT NULL,
    updated_at_epoch REAL NOT NULL,
    updated_at_utc TEXT NOT NULL,
    PRIMARY KEY (account_id, reader_id)
);

CREATE TABLE IF NOT EXISTS dashboard_users (
    user_id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL DEFAULT '',
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'librarian',
    permissions_json TEXT NOT NULL DEFAULT '[]',
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at_epoch REAL NOT NULL,
    created_at_utc TEXT NOT NULL,
    updated_at_epoch REAL NOT NULL,
    updated_at_utc TEXT NOT NULL,
    last_login_utc TEXT,
    department TEXT,
    deleted_at_utc TEXT,
    deleted_by TEXT
);

CREATE TABLE IF NOT EXISTS dashboard_sessions (
    token_hash TEXT PRIMARY KEY,
    username TEXT NOT NULL,
    role TEXT NOT NULL,
    created_at_epoch REAL NOT NULL,
    expires_at_epoch REAL NOT NULL,
    last_seen_epoch REAL NOT NULL DEFAULT 0  -- kept for prod DB compatibility; read path does not update it
);

CREATE INDEX IF NOT EXISTS idx_dashboard_sessions_expires
    ON dashboard_sessions(expires_at_epoch);

CREATE TABLE IF NOT EXISTS preset_drafts (
    draft_id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_case_id INTEGER,
    source_event_seq INTEGER,
    source_question TEXT NOT NULL DEFAULT '',
    staff_reply TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL DEFAULT 'create',
    target_preset_id TEXT NOT NULL DEFAULT '',
    preset_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    aliases_json TEXT NOT NULL DEFAULT '[]',
    applicability TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    revision_note TEXT NOT NULL DEFAULT '',
    ai_generation_note TEXT NOT NULL DEFAULT '',
    ai_review_status TEXT NOT NULL DEFAULT 'pending',
    ai_review_reasons_json TEXT NOT NULL DEFAULT '[]',
    ai_review_suggestion TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'draft',
    created_by TEXT NOT NULL DEFAULT '',
    reviewed_by TEXT NOT NULL DEFAULT '',
    created_at_epoch REAL NOT NULL,
    created_at_utc TEXT NOT NULL,
    updated_at_epoch REAL NOT NULL,
    updated_at_utc TEXT NOT NULL,
    published_at_utc TEXT
);

CREATE INDEX IF NOT EXISTS idx_preset_drafts_status
    ON preset_drafts(status, updated_at_epoch DESC);

CREATE TABLE IF NOT EXISTS triage_feedback (
    feedback_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL UNIQUE REFERENCES triage_runs(run_id) ON DELETE CASCADE,
    expected_route TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    operator_username TEXT NOT NULL DEFAULT '',
    created_at_epoch REAL NOT NULL,
    created_at_utc TEXT NOT NULL,
    updated_at_epoch REAL NOT NULL,
    updated_at_utc TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_triage_feedback_updated
    ON triage_feedback(updated_at_epoch DESC);

CREATE TABLE IF NOT EXISTS service_health_checks (
    check_id INTEGER PRIMARY KEY AUTOINCREMENT,
    service_key TEXT NOT NULL,
    probe_mode TEXT NOT NULL DEFAULT 'light',
    status TEXT NOT NULL,
    latency_ms INTEGER,
    http_status INTEGER,
    error_code TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    detail_json TEXT NOT NULL DEFAULT '{}',
    checked_at_epoch REAL NOT NULL,
    checked_at_utc TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_health_checks_service_time
    ON service_health_checks(service_key, checked_at_epoch DESC, check_id DESC);

CREATE INDEX IF NOT EXISTS idx_health_checks_time
    ON service_health_checks(checked_at_epoch DESC, check_id DESC);

CREATE TABLE IF NOT EXISTS system_logs (
    log_id INTEGER PRIMARY KEY AUTOINCREMENT,
    level TEXT NOT NULL,
    component TEXT NOT NULL,
    event TEXT NOT NULL,
    flow_stage TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}',
    seq INTEGER,
    batch_id INTEGER,
    case_id INTEGER,
    reply_id INTEGER,
    trace_id TEXT NOT NULL DEFAULT '',
    duration_ms INTEGER,
    created_at_epoch REAL NOT NULL,
    created_at_utc TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_system_logs_created
    ON system_logs(created_at_epoch DESC, log_id DESC);

CREATE INDEX IF NOT EXISTS idx_system_logs_level_id
    ON system_logs(level, log_id DESC);

CREATE INDEX IF NOT EXISTS idx_system_logs_component_id
    ON system_logs(component, log_id DESC);

CREATE INDEX IF NOT EXISTS idx_system_logs_batch_id
    ON system_logs(batch_id, log_id DESC)
    WHERE batch_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_system_logs_case_id
    ON system_logs(case_id, log_id DESC)
    WHERE case_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_system_logs_seq_id
    ON system_logs(seq, log_id DESC)
    WHERE seq IS NOT NULL;

CREATE TABLE IF NOT EXISTS learned_routing_rules (
    rule_id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_kind TEXT NOT NULL,
    target_id TEXT NOT NULL,
    match_type TEXT NOT NULL DEFAULT 'exact',
    normalized_pattern TEXT NOT NULL UNIQUE,
    raw_example TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'candidate',
    source TEXT NOT NULL DEFAULT 'captured',
    min_confidence REAL,
    max_confidence REAL,
    capture_count INTEGER NOT NULL DEFAULT 1,
    distinct_readers_count INTEGER NOT NULL DEFAULT 1,
    reader_hashes_json TEXT NOT NULL DEFAULT '[]',
    eligible_reader_hashes_json TEXT NOT NULL DEFAULT '[]',
    hit_count INTEGER NOT NULL DEFAULT 0,
    last_hit_at_epoch REAL,
    created_at_epoch REAL NOT NULL,
    created_at_utc TEXT NOT NULL,
    promoted_at_epoch REAL,
    promoted_at_utc TEXT,
    updated_at_epoch REAL NOT NULL,
    updated_at_utc TEXT NOT NULL,
    updated_by TEXT NOT NULL DEFAULT '',
    revoke_reason TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_learned_rules_status
    ON learned_routing_rules(status, updated_at_epoch DESC);

CREATE INDEX IF NOT EXISTS idx_learned_rules_target
    ON learned_routing_rules(target_kind, target_id, status);

CREATE TABLE IF NOT EXISTS builtin_template_overrides (
    template_id TEXT PRIMARY KEY,
    body TEXT NOT NULL,
    updated_at_epoch REAL NOT NULL,
    updated_at_utc TEXT NOT NULL,
    updated_by TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS announcements (
    announcement_id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    is_pinned INTEGER NOT NULL DEFAULT 0,
    pinned_at_epoch REAL,
    author_username TEXT NOT NULL DEFAULT '',
    author_display_name TEXT NOT NULL DEFAULT '',
    created_at_epoch REAL NOT NULL,
    created_at_utc TEXT NOT NULL,
    updated_by TEXT NOT NULL DEFAULT '',
    updated_by_display_name TEXT NOT NULL DEFAULT '',
    updated_at_epoch REAL NOT NULL,
    updated_at_utc TEXT NOT NULL,
    last_sent_by TEXT NOT NULL DEFAULT '',
    last_sent_by_display_name TEXT NOT NULL DEFAULT '',
    published_at_epoch REAL NOT NULL,
    published_at_utc TEXT NOT NULL,
    publish_seq INTEGER NOT NULL UNIQUE,
    send_count INTEGER NOT NULL DEFAULT 1
);

CREATE INDEX IF NOT EXISTS idx_announcements_order
    ON announcements(is_pinned DESC, pinned_at_epoch DESC, published_at_epoch DESC, announcement_id DESC);

CREATE INDEX IF NOT EXISTS idx_announcements_publish_seq
    ON announcements(publish_seq DESC);

CREATE TABLE IF NOT EXISTS announcement_reads (
    username TEXT PRIMARY KEY,
    last_read_publish_seq INTEGER NOT NULL DEFAULT 0,
    read_at_epoch REAL NOT NULL,
    read_at_utc TEXT NOT NULL
);

-- Versions seen ahead of a reader's contiguous read cursor.
CREATE TABLE IF NOT EXISTS announcement_version_reads (
    username TEXT NOT NULL,
    publish_seq INTEGER NOT NULL REFERENCES announcements(publish_seq) ON DELETE CASCADE,
    PRIMARY KEY (username, publish_seq)
);
CREATE INDEX IF NOT EXISTS idx_announcement_version_reads_seq
    ON announcement_version_reads(publish_seq);

CREATE TABLE IF NOT EXISTS staff_feedback_items (
    feedback_id INTEGER PRIMARY KEY AUTOINCREMENT,
    category TEXT NOT NULL DEFAULT 'other',
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    page_context TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',
    submitter_username TEXT NOT NULL,
    submitter_display_name TEXT NOT NULL DEFAULT '',
    created_at_epoch REAL NOT NULL,
    created_at_utc TEXT NOT NULL,
    updated_at_epoch REAL NOT NULL,
    updated_at_utc TEXT NOT NULL,
    admin_reply TEXT NOT NULL DEFAULT '',
    handled_by TEXT NOT NULL DEFAULT '',
    handled_by_display_name TEXT NOT NULL DEFAULT '',
    handled_at_epoch REAL,
    handled_at_utc TEXT,
    submitter_unread_reply INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_staff_feedback_status_created
    ON staff_feedback_items(status, created_at_epoch DESC, feedback_id DESC);

CREATE INDEX IF NOT EXISTS idx_staff_feedback_submitter
    ON staff_feedback_items(submitter_username, created_at_epoch DESC, feedback_id DESC);

CREATE INDEX IF NOT EXISTS idx_staff_feedback_category
    ON staff_feedback_items(category, created_at_epoch DESC, feedback_id DESC);

CREATE TABLE IF NOT EXISTS staff_feedback_attachments (
    attachment_id INTEGER PRIMARY KEY AUTOINCREMENT,
    feedback_id INTEGER NOT NULL REFERENCES staff_feedback_items(feedback_id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    original_filename TEXT NOT NULL DEFAULT '',
    mime_type TEXT NOT NULL,
    byte_size INTEGER NOT NULL DEFAULT 0,
    storage_name TEXT NOT NULL UNIQUE,
    sha256 TEXT NOT NULL DEFAULT '',
    created_at_epoch REAL NOT NULL,
    created_at_utc TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_staff_feedback_att_feedback
    ON staff_feedback_attachments(feedback_id, attachment_id ASC);
"""
