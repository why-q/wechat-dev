"""Reject oversized history downloads before copying the SQLite database."""

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from support_backend import SupportStore
from support_backend import dashboard_backup


class BackupSizeLimitTests(unittest.TestCase):
    def test_download_rejects_oversized_database_before_copy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = SupportStore(Path(directory) / "history.sqlite")
            connection = store._conn
            proxy = Mock(wraps=connection)
            proxy.backup.side_effect = AssertionError("oversized database was copied")
            try:
                with patch.object(store, "_conn", proxy), patch.object(dashboard_backup, "MAX_BACKUP_SQLITE_BYTES", 1):
                    with self.assertRaisesRegex(ValueError, "backup_too_large"):
                        dashboard_backup.build_history_backup_zip(
                            store, relay_store=None, operator="admin", now_epoch=0,
                        )
                proxy.backup.assert_not_called()
            finally:
                store.close()

    def test_export_accepts_exact_limit_and_keeps_unlimited_internal_backup(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = SupportStore(root / "history.sqlite")
            try:
                pages = store._conn.execute("PRAGMA page_count").fetchone()[0]
                page_size = store._conn.execute("PRAGMA page_size").fetchone()[0]
                size = pages * page_size
                expected = store.history_table_counts()
                bounded = root / "bounded.sqlite"
                self.assertEqual(store.export_sqlite_backup(bounded, max_bytes=size), expected)
                with closing(sqlite3.connect(bounded)) as backup:
                    self.assertEqual(backup.execute("PRAGMA quick_check").fetchone()[0], "ok")
                rejected = root / "rejected.sqlite"
                with self.assertRaisesRegex(ValueError, "backup_too_large"):
                    store.export_sqlite_backup(rejected, max_bytes=size - 1)
                self.assertFalse(rejected.exists())
                unlimited = root / "internal.sqlite"
                self.assertEqual(store.export_sqlite_backup(unlimited), expected)
                self.assertEqual(unlimited.stat().st_size, size)
            finally:
                store.close()
