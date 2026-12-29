"""SQLite schema DDL, serializable snapshots, and coercion helpers for SupportStore."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from typing import Any

from .filters import FilterDecision, default_same_case_matcher
from ._schema_sql import SCHEMA_SQL as SCHEMA_SQL


SCHEMA_VERSION = 24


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
