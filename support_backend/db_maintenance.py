"""Maintenance operations for the SQLite support store."""

from __future__ import annotations

from contextlib import nullcontext
from .runtime_logs import log_warning
from .db_common import OPERATIONAL_HISTORY_TABLES, _PURGE_CHUNK_SIZE, HistoryClearCleanupPending


class HistoryMaintenance:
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
