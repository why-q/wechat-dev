"""Staff feedback operations for the SQLite support store."""

from __future__ import annotations

from collections.abc import Mapping
import hashlib
import json
import sqlite3
from typing import Any, Sequence
from .notifications import build_staff_feedback_target_url, truncate_notification_text
from .runtime_logs import log_warning
from .schema import utc_iso as _utc_iso
from .db_common import (
    STAFF_FEEDBACK_CATEGORIES,
    STAFF_FEEDBACK_STATUSES,
    STAFF_FEEDBACK_TITLE_MAX_LEN,
    STAFF_FEEDBACK_CONTENT_MAX_LEN,
    STAFF_FEEDBACK_CONTEXT_MAX_LEN,
    STAFF_FEEDBACK_REPLY_MAX_LEN,
    _STAFF_FEEDBACK_DELETE_KEY_PREFIX,
    _epoch_to_utc8,
)


class StaffFeedback:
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
