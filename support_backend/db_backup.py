"""Transfer of SQLite history and related backups."""

from __future__ import annotations

from collections.abc import Mapping
import os
from pathlib import Path
import sqlite3
from typing import Any
from .runtime_logs import log_warning
from .schema import SCHEMA_VERSION
from .db_common import (
    DEFAULT_FEEDBACK_EXPORT_LIMIT,
    OPERATIONAL_HISTORY_TABLES,
    RESTORABLE_CONFIG_TABLES,
    _REQUIRED_BACKUP_TABLES,
    _REQUIRED_BACKUP_COLUMNS,
    _SQLITE_HEADER_MAGIC,
    _PURGE_CHUNK_SIZE,
    _epoch_to_utc8,
)


class HistoryBackup:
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
