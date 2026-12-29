"""SQLite WAL persistence layer for WeChat library support intake, merging, and staff cases."""

from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import stat
import threading
import time
from typing import Any, Callable
from .auth import (
    DUMMY_PASSWORD_HASH,
    VerifiedDashboardCredentials,
    generate_session_token,
    hash_password,
    hash_session_token,
    valid_password,
    verify_password,
)
from .media import DEFAULT_CONTEXT_MEDIA_WINDOW_SECONDS, MediaStore, StaffFeedbackMediaStore
from .runtime_logs import log_warning
from .schema import (
    SCHEMA_VERSION,
    BatchSnapshot,
    FlushOutcome,
    IngestResult,
    MediaAttachmentSnapshot,
    ServiceHealthCheckSnapshot,
    StaffCaseSnapshot,
    SystemLogSnapshot,
    coerce_msg_id as _coerce_msg_id,
    coerce_str as _coerce_str,
    default_same_case_adapter as _default_same_case_adapter,
    utc_iso as _utc_iso,
)
from .db_common import (
    DEFAULT_QUIET_SECONDS,
    DEFAULT_MAX_WAIT_SECONDS,
    DEFAULT_MERGE_ENABLED,
    DEFAULT_MAX_PREEMPTS,
    DEFAULT_RETENTION_SECONDS,
    DEFAULT_AUTO_CLOSE_REPLIED_SECONDS,
    DEFAULT_CLOSED_REOPEN_WINDOW_SECONDS,
    DEFAULT_HEALTH_CHECK_RETENTION_SECONDS,
    DEFAULT_LOG_RETENTION_SECONDS,
    DEFAULT_LOG_DEBUG_RETENTION_SECONDS,
    DEFAULT_LOG_MAX_ROWS,
    DEFAULT_LOG_EXPORT_LIMIT,
    DEFAULT_FEEDBACK_EXPORT_LIMIT,
    ANNOUNCEMENT_TITLE_MAX_LEN,
    ANNOUNCEMENT_CONTENT_MAX_LEN,
    STAFF_FEEDBACK_CATEGORIES,
    STAFF_FEEDBACK_STATUSES,
    STAFF_FEEDBACK_TITLE_MAX_LEN,
    STAFF_FEEDBACK_CONTENT_MAX_LEN,
    STAFF_FEEDBACK_CONTEXT_MAX_LEN,
    STAFF_FEEDBACK_REPLY_MAX_LEN,
    OPERATIONAL_HISTORY_TABLES,
    RESTORABLE_CONFIG_TABLES,
    WECHAT_INTERACTION_WINDOW_SECONDS,
    WECHAT_INTERACTION_QUOTA_LIMIT,
    VALID_HEALTH_STATUSES,
    VALID_PROBE_MODES,
    VALID_LOG_LEVELS,
    INBOX_FILTER_ALL,
    INBOX_FILTER_HIDE_AUTO,
    INBOX_FILTER_HIDE_REPLIED,
    VALID_INBOX_FILTERS,
    normalize_inbox_filter,
    SameCaseMatcher,
    IgnoreConfirmationRequired,
    StaleIgnoreConfirmation,
    TriageTargetUnavailable,
    LastActiveAdminError,
    HistoryClearCleanupPending,
)
from .db_schema_migrations import SchemaMigrations
from .db_ingest import InboundEvents
from .db_message_context import MessageContext
from .db_allowlist import ReaderAllowlist
from .db_batch_queue import BatchQueue
from .db_batch_dispatch import BatchDispatch
from .db_case_routing import CaseRouting
from .db_case_continuity import CaseContinuity
from .db_case_lifecycle import CaseLifecycle
from .db_inbox_actions import InboxActions
from .db_outbound import OutboundReplies
from .db_attachments import Attachments
from .db_inbox import InboxQueries
from .db_message_history import MessageHistory
from .db_inbox_history import InboxHistory
from .db_triage import TriageRuns
from .db_maintenance import HistoryMaintenance
from .db_backup import HistoryBackup
from .db_admin_analytics import AdminAnalytics
from .db_flow import FlowEvents
from .db_feedback import ReaderFeedback
from .db_case_access import CaseAccess
from .db_librarian_analytics import LibrarianAnalytics
from .db_users import DashboardUsers
from .db_sessions import DashboardSessions
from .db_preset_drafts import PresetDrafts
from .db_health import ServiceHealth
from .db_notifications import DashboardNotifications
from .db_logs import SystemLogs
from .db_learned_rules import LearnedRouting
from .db_announcements import Announcements
from .db_staff_feedback import StaffFeedback


class SupportStore(
    SchemaMigrations,
    InboundEvents,
    MessageContext,
    ReaderAllowlist,
    BatchQueue,
    BatchDispatch,
    CaseRouting,
    CaseContinuity,
    CaseLifecycle,
    InboxActions,
    OutboundReplies,
    Attachments,
    InboxQueries,
    MessageHistory,
    InboxHistory,
    TriageRuns,
    HistoryMaintenance,
    HistoryBackup,
    AdminAnalytics,
    FlowEvents,
    ReaderFeedback,
    CaseAccess,
    LibrarianAnalytics,
    DashboardUsers,
    DashboardSessions,
    PresetDrafts,
    ServiceHealth,
    DashboardNotifications,
    SystemLogs,
    LearnedRouting,
    Announcements,
    StaffFeedback,
):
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
