"""Announcements operations for the SQLite support store."""

from __future__ import annotations

import sqlite3
from typing import Any
from .notifications import build_announcement_target_url, truncate_notification_text
from .schema import utc_iso as _utc_iso
from .db_common import _epoch_to_utc8, _normalize_announcement_fields


class Announcements:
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
