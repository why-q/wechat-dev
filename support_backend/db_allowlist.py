"""Allowlist operations for the SQLite support store."""

from __future__ import annotations

from typing import Any
from .schema import utc_iso as _utc_iso


class ReaderAllowlist:
    def _enroll_allowlist_locked(
        self,
        *,
        account_id: str,
        reader_id: str,
        source: str,
        now_epoch: float,
        now_utc: str,
    ) -> bool:
        acct = account_id or "default"
        self._conn.execute(
            "DELETE FROM static_allowlist_opt_out WHERE account_id = ? AND reader_id = ?", (acct, reader_id)
        )
        existing = self._conn.execute(
            "SELECT 1 FROM auto_reply_allowlist WHERE account_id = ? AND reader_id = ?",
            (acct, reader_id),
        ).fetchone()
        if existing is None:
            self._conn.execute(
                """
                INSERT INTO auto_reply_allowlist(
                    account_id, reader_id, source,
                    created_at_epoch, created_at_utc, updated_at_epoch, updated_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (acct, reader_id, source, now_epoch, now_utc, now_epoch, now_utc),
            )
            return True
        self._conn.execute(
            """
            UPDATE auto_reply_allowlist
            SET source = ?, updated_at_epoch = ?, updated_at_utc = ?
            WHERE account_id = ? AND reader_id = ?
            """,
            (source, now_epoch, now_utc, acct, reader_id),
        )
        return False

    def enroll_allowlist(
        self,
        *,
        account_id: str,
        reader_id: str,
        source: str = "keyword",
        now_epoch: float | None = None,
    ) -> bool:
        """Persist a dynamic allowlist reader and return True iff newly added."""
        clean_reader = reader_id.strip()
        if not clean_reader:
            raise ValueError("reader_id must be non-empty")
        with self._lock:
            now_val = float(self._clock() if now_epoch is None else now_epoch)
            now_utc = _utc_iso(now_val)
            with self._conn:
                return self._enroll_allowlist_locked(
                    account_id=account_id.strip() or "default",
                    reader_id=clean_reader,
                    source=source,
                    now_epoch=now_val,
                    now_utc=now_utc,
                )

    def is_allowlisted(self, account_id: str, reader_id: str, *, static_member: bool = False) -> bool:
        if not reader_id:
            return False
        with self._lock:
            key = (account_id or "default", reader_id)
            if static_member:
                return self._conn.execute(
                    "SELECT 1 FROM static_allowlist_opt_out WHERE account_id = ? AND reader_id = ?", key
                ).fetchone() is None
            return self._conn.execute(
                "SELECT 1 FROM auto_reply_allowlist WHERE account_id = ? AND reader_id = ?", key
            ).fetchone() is not None

    def active_static_readers(self, configured: frozenset[str]) -> frozenset[str]:
        if not configured:
            return configured
        with self._lock:
            rows = self._conn.execute("SELECT DISTINCT reader_id FROM static_allowlist_opt_out")
            return configured.difference(row[0] for row in rows)

    def allowlist_reader_ids(self) -> frozenset[str]:
        """Return distinct reader IDs enrolled in the dynamic allowlist."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT reader_id FROM auto_reply_allowlist"
            ).fetchall()
            return frozenset(str(row["reader_id"]) for row in rows)

    def list_allowlist(self, *, limit: int = 200) -> list[dict[str, Any]]:
        """List dynamic allowlist entries ordered by most recent enrollment/refresh."""
        bounded = max(1, min(limit, 200))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT account_id, reader_id, source, created_at_utc, updated_at_utc
                FROM auto_reply_allowlist
                ORDER BY updated_at_epoch DESC, reader_id ASC
                LIMIT ?
                """,
                (bounded,),
            ).fetchall()
            return [dict(row) for row in rows]

    def remove_allowlist(self, reader_id: str, *, account_id: str | None = None) -> int:
        """Remove a reader from the dynamic allowlist and return deleted row count."""
        clean_reader = reader_id.strip()
        if not clean_reader:
            return 0
        with self._lock:
            with self._conn:
                if account_id is not None and account_id.strip():
                    cursor = self._conn.execute(
                        "DELETE FROM auto_reply_allowlist WHERE account_id = ? AND reader_id = ?",
                        (account_id.strip(), clean_reader),
                    )
                else:
                    cursor = self._conn.execute(
                        "DELETE FROM auto_reply_allowlist WHERE reader_id = ?",
                        (clean_reader,),
                    )
                return int(cursor.rowcount)

    def clear_allowlist(self) -> int:
        """Remove all readers from the dynamic allowlist and return deleted row count."""
        with self._lock:
            with self._conn:
                cursor = self._conn.execute("DELETE FROM auto_reply_allowlist")
                return int(cursor.rowcount)
