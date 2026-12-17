"""Cloud relay activity survives restarts and follows restored inbound history."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
from threading import Barrier
import unittest

from support_backend.db import SupportStore
from support_backend.filters import FilterDecision


def _ingest(store: SupportStore, msg_id: str, transport: str, received_at: float) -> None:
    store.ingest_event(
        {
            "to_user": "library",
            "from_user": "test-reader",
            "msg_type": "text",
            "msg_id": msg_id,
            "content": "Synthetic inbound",
            "create_time": "9999999999",
            "transport": transport,
        },
        FilterDecision(category="emergency", reason="urgent", normalized_text="Synthetic inbound"),
        received_at_epoch=received_at,
    )


class CloudActivityStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "relay.sqlite"

    def test_legacy_database_uses_latest_cloud_receive_time(self) -> None:
        with SupportStore(self.path) as store:
            self.assertEqual(store.cloud_activity_epochs(), (0.0, 0.0))
            _ingest(store, "local", "local", 300.5)
            self.assertEqual(store.cloud_activity_epochs(), (0.0, 0.0))
            _ingest(store, "newer-cloud", "cloud", 200.5)
            _ingest(store, "older-cloud", "cloud", 100.5)

        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("DROP INDEX IF EXISTS idx_inbound_cloud_received")

        with SupportStore(self.path) as reopened:
            self.assertEqual(reopened.cloud_activity_epochs(), (0.0, 200.5))
            self.assertEqual(reopened.history_table_counts()["inbound_events"], 3)

    def test_concurrent_heartbeats_keep_latest_value_after_reopen(self) -> None:
        ready = Barrier(2)

        def record(store: SupportStore) -> None:
            ready.wait(timeout=5)
            store.record_cloud_heartbeat()

        with (
            SupportStore(self.path, clock=lambda: 99.5) as older,
            SupportStore(self.path, clock=lambda: 100.25) as newer,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            list(pool.map(record, (older, newer)))
            older.record_cloud_heartbeat()
            self.assertEqual(older.cloud_activity_epochs(), (100.25, 0.0))

        with SupportStore(self.path) as reopened:
            self.assertEqual(reopened.cloud_activity_epochs(), (100.25, 0.0))

    def test_restore_replaces_inbound_without_importing_or_resetting_live_heartbeat(self) -> None:
        backup = self.path.with_name("backup.sqlite")
        history = self.path.with_name("history.sqlite")
        with SupportStore(self.path.with_name("source.sqlite"), clock=lambda: 400.5) as source:
            source.record_cloud_heartbeat()
            _ingest(source, "backup-cloud", "cloud", 100.25)
            source.export_sqlite_backup(backup)
            source.export_download_history(history, max_bytes=10 * 1024 * 1024)

        with SupportStore(self.path, clock=lambda: 300.5) as live:
            live.record_cloud_heartbeat()
            for snapshot in (backup, history):
                with self.subTest(snapshot=snapshot.name):
                    _ingest(live, "live-cloud", "cloud", 200.5)
                    self.assertEqual(live.cloud_activity_epochs(), (300.5, 200.5))
                    restored = live.restore_from_sqlite(snapshot, include_config=True)
                    self.assertEqual(restored["inbound_events"], 1)
                    self.assertEqual(live.cloud_activity_epochs(), (300.5, 100.25))

            live.clear_operational_history()
            self.assertEqual(live.cloud_activity_epochs(), (300.5, 0.0))

    def test_failed_restore_keeps_live_cloud_activity(self) -> None:
        history = self.path.with_name("invalid-history.sqlite")
        with SupportStore(self.path, clock=lambda: 300.5) as live:
            live.record_cloud_heartbeat()
            _ingest(live, "live-cloud", "cloud", 200.5)
            live.export_download_history(history, max_bytes=10 * 1024 * 1024)
            with closing(sqlite3.connect(history)) as conn, conn:
                conn.execute("UPDATE inbound_events SET received_at_epoch = NULL")

            with self.assertRaisesRegex(ValueError, "^corrupt_sqlite_backup$"):
                live.restore_from_sqlite(history)

            self.assertEqual(live.cloud_activity_epochs(), (300.5, 200.5))
            self.assertEqual(live.history_table_counts()["inbound_events"], 1)
