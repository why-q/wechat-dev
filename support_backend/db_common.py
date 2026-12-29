"""Shared values and helpers for SQLite support storage."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import math
import re
from typing import Any, Callable
import unicodedata
from .eval_export import redact_eval_text
from .policies import PolicyCatalog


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
