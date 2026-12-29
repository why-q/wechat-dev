"""Attachments operations for the SQLite support store."""

from __future__ import annotations

from collections.abc import Mapping
import os
import sqlite3
from typing import Any, Iterable
from .schema import utc_iso as _utc_iso
from .db_common import _PURGE_CHUNK_SIZE


class Attachments:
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
