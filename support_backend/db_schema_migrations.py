"""SQLite schema setup and migrations."""

from __future__ import annotations

from .schema import SCHEMA_SQL as _SCHEMA_SQL, SCHEMA_VERSION
from .db_common import _canonical_case_kind


class SchemaMigrations:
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
