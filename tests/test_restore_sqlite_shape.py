"""Restore must validate core backup tables before replacing operational history."""

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from support_backend import SupportStore
from support_backend.filters import FilterDecision


class RestoreSqliteShapeTests(unittest.TestCase):
    def setUp(self) -> None:
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        root = Path(tempdir.name)
        self.backup = root / "backup.sqlite"
        self.store = SupportStore(root / "live.sqlite")
        self.addCleanup(self.store.close)
        self.store.export_sqlite_backup(self.backup)
        self.case_id = self._add_case("live-message", "Synthetic live case")

    def _add_case(self, message_id: str, text: str) -> int:
        result = self.store.ingest_event(
            {
                "to_user": "test-account",
                "from_user": "test-reader",
                "msg_type": "text",
                "msg_id": message_id,
                "content": text,
            },
            FilterDecision(category="emergency", reason="urgent", normalized_text=text),
        )
        assert result.staff_case_id is not None
        return result.staff_case_id

    def test_shell_tables_cannot_replace_live_history(self) -> None:
        shell = self.backup.with_name("shell.sqlite")
        with closing(sqlite3.connect(shell)) as conn:
            conn.executescript(
                "CREATE TABLE inbound_events (seq INTEGER PRIMARY KEY);"
                "CREATE TABLE merge_batches (batch_id INTEGER PRIMARY KEY);"
                "CREATE TABLE staff_cases (case_id INTEGER PRIMARY KEY);"
            )

        with self.assertRaisesRegex(ValueError, "^invalid_backup_schema$"):
            self.store.restore_from_sqlite(shell)

        case = self.store.get_staff_case_with_messages(self.case_id)
        self.assertIsNotNone(case)
        self.assertEqual(case["latest_message"], "Synthetic live case")
        self.assertEqual(self.store.history_table_counts()["inbound_events"], 1)

    def test_incomplete_core_table_cannot_replace_live_history(self) -> None:
        with closing(sqlite3.connect(self.backup)) as conn, conn:
            conn.execute("ALTER TABLE staff_cases RENAME COLUMN source_event_seq TO unrelated")

        with self.assertRaisesRegex(ValueError, "^invalid_backup_schema$"):
            self.store.restore_from_sqlite(self.backup)

        self.assertIsNotNone(self.store.get_staff_case_with_messages(self.case_id))

    def test_structurally_valid_empty_backup_replaces_live_history(self) -> None:
        restored = self.store.restore_from_sqlite(self.backup)

        self.assertEqual(restored["staff_cases"], 0)
        self.assertIsNone(self.store.get_staff_case_with_messages(self.case_id))

    def test_legacy_backup_can_omit_columns_added_by_migrations(self) -> None:
        legacy = self.backup.with_name("legacy.sqlite")
        self.store.export_sqlite_backup(legacy)
        with closing(sqlite3.connect(legacy)) as conn, conn:
            conn.execute("ALTER TABLE inbound_events DROP COLUMN ignored_by")
            conn.execute("UPDATE schema_meta SET value = '9' WHERE key = 'schema_version'")
        self.store.clear_operational_history()

        restored = self.store.restore_from_sqlite(legacy)

        self.assertEqual(restored["inbound_events"], 1)
        case = self.store.get_staff_case_with_messages(self.case_id)
        self.assertIsNotNone(case)
        self.assertEqual(case["latest_message"], "Synthetic live case")
