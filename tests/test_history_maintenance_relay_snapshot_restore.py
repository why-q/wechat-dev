from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
import unittest
from unittest.mock import patch
import relay_receiver
from support_backend import SupportPipeline, SupportStore
from support_backend.auth import PERM_VIEW_WORKBENCH
from support_backend.filters import FilterDecision

if __package__:
    from tests._history_maintenance_fixtures import (
        _HistoryMaintenanceStoreTestsSupport,
        _seed_full_store,
    )
else:
    from _history_maintenance_fixtures import (
        _HistoryMaintenanceStoreTestsSupport,
        _seed_full_store,
    )

class HistoryMaintenanceStoreTestsRelaySnapshotRestore(_HistoryMaintenanceStoreTestsSupport):
    def test_relay_event_store_snapshot_and_clear_all_keeps_seq_monotonic(self) -> None:
        log_path = self.root / "relay-events.jsonl"
        rstore = relay_receiver.RelayEventStore(log_path)
        self.assertIsNone(rstore.snapshot_bytes())
        dup1, seq1 = rstore.record_event({"msg_id": "m1", "msg_type": "text", "content": "hi"}, client_ip="127.0.0.1")
        dup2, seq2 = rstore.record_event({"msg_id": "m2", "msg_type": "text", "content": "yo"}, client_ip="127.0.0.1")
        self.assertFalse(dup1)
        self.assertFalse(dup2)
        self.assertEqual(seq2, 2)
        snap = rstore.snapshot_bytes()
        assert snap is not None
        self.assertIn(b'"msg_id":"m1"', snap)
        self.assertEqual(rstore.snapshot_bytes(max_bytes=len(snap)), snap)
        with self.assertRaisesRegex(ValueError, "backup_too_large"):
            rstore.snapshot_bytes(max_bytes=len(snap) - 1)

        cleared = rstore.clear_all()
        self.assertEqual(cleared, 2)
        self.assertEqual(log_path.read_text(encoding="utf-8"), "")
        self.assertEqual(rstore.recent_events(), [])

        # Same msg_id after clear is accepted fresh with strictly higher seq
        dup3, seq3 = rstore.record_event({"msg_id": "m1", "msg_type": "text", "content": "again"}, client_ip="127.0.0.1")
        self.assertFalse(dup3)
        self.assertEqual(seq3, 3)

        # Restore from snapshot keeps seq monotonic (>= 3) while restoring records
        restored_n = rstore.restore_bytes(snap)
        self.assertEqual(restored_n, 2)
        self.assertEqual(len(rstore.recent_events()), 2)
        dup4, seq4 = rstore.record_event({"msg_id": "m-new", "msg_type": "text", "content": "post"}, client_ip="127.0.0.1")
        self.assertFalse(dup4)
        self.assertGreater(seq4, 3)

        # Malformed JSONL rejected without modifying existing file
        with self.assertRaises(ValueError):
            rstore.restore_bytes(b"not-valid-json\n")
        self.assertEqual(len(rstore.recent_events()), 3)

    def test_relay_restore_without_log_recovers_pending_only_on_rollback(self) -> None:
        archived = {"msg_id": "archived", "msg_type": "text", "from_user": "archive-reader"}
        pending = {"msg_id": "live-pending", "msg_type": "text", "from_user": "live-reader"}
        backup = self.root / "history.sqlite"
        SupportPipeline(self.store).ingest_sync(archived, client_ip="127.0.0.1")
        self.store.export_sqlite_backup(backup)

        for outcome in ("uncommitted", "committed", "finished", "rolled_back", "superseded"):
            with self.subTest(outcome=outcome):
                root = self.root / outcome
                relay = relay_receiver.RelayEventStore(root / "relay.jsonl")
                db_path = root / "support.sqlite"
                previous = root / "previous.sqlite"
                with SupportStore(db_path) as store:
                    pipeline = SupportPipeline(store)
                    with patch.object(pipeline, "ingest_sync", side_effect=sqlite3.OperationalError("busy")):
                        with self.assertRaises(sqlite3.OperationalError):
                            relay.record_and_ingest(pipeline, pending, client_ip="127.0.0.1")
                    live_log = relay.log_path.read_bytes()
                    store.export_sqlite_backup(previous)
                    epoch = store.maintenance_epoch + 1
                    relay.stage_history_restore(epoch, None)
                    if outcome != "uncommitted":
                        store.restore_from_sqlite(backup)
                    if outcome in {"rolled_back", "superseded"}:
                        relay.mark_history_restore_rollback(epoch, epoch + 1)
                        store.restore_from_sqlite(previous)
                        if outcome == "superseded":
                            store.restore_from_sqlite(backup)
                    elif outcome == "finished":
                        relay.finish_history_restore(epoch)

                with SupportStore(db_path) as store:
                    pipeline = SupportPipeline(store)
                    relay = relay_receiver.RelayEventStore(relay.log_path, restore_epoch=store.maintenance_epoch)
                    relay.recover_pending(pipeline)
                    expected_id = "live-pending" if outcome in {"uncommitted", "rolled_back"} else "archived"
                    self.assertEqual([row["msg_id"] for row in store.list_events()], [expected_id])
                    duplicate, seq, result, _ = relay.record_and_ingest(pipeline, pending, client_ip="127.0.0.1")
                    self.assertEqual((duplicate, seq, result), (True, 1, None))
                    self.assertEqual(relay.log_path.read_bytes(), live_log)
                    relay.record_and_ingest(pipeline, {**pending, "msg_id": "fresh"}, client_ip="127.0.0.1")
                    self.assertCountEqual([row["msg_id"] for row in store.list_events()], [expected_id, "fresh"])

    def test_relay_restore_recovers_pending_from_legacy_rollback_journal(self) -> None:
        relay = relay_receiver.RelayEventStore(self.root / "relay.jsonl")
        pipeline = SupportPipeline(self.store)
        pending = {"msg_id": "live-pending", "msg_type": "text", "from_user": "live-reader"}
        with patch.object(pipeline, "ingest_sync", side_effect=sqlite3.OperationalError("busy")):
            with self.assertRaises(sqlite3.OperationalError):
                relay.record_and_ingest(pipeline, pending, client_ip="127.0.0.1")
        live_log = relay.log_path.read_bytes()
        backup = self.root / "history.sqlite"
        self.store.export_sqlite_backup(backup)
        manifest, target, previous = relay._history_restore_paths()
        target.write_bytes(b"")
        previous.write_bytes(live_log)
        manifest.write_text(json.dumps({
            "epoch": 1, "state": "rollback", "previous_exists": True, "rollback_epoch": 2,
        }), encoding="utf-8")
        self.store.restore_from_sqlite(backup)
        self.store.restore_from_sqlite(backup)

        relay = relay_receiver.RelayEventStore(relay.log_path, restore_epoch=self.store.maintenance_epoch)
        relay.recover_pending(pipeline)
        self.assertEqual(relay.log_path.read_bytes(), live_log)
        duplicate, seq, result, _ = relay.record_and_ingest(pipeline, pending, client_ip="127.0.0.1")
        self.assertEqual((duplicate, seq, result), (True, 1, None))
        self.assertEqual([row["msg_id"] for row in self.store.list_events()], ["live-pending"])

    def test_store_restore_roundtrip_neutralizes_active_batches_and_validates_schema(self) -> None:
        seeded = _seed_full_store(self.store)
        before_counts = self.store.history_table_counts()
        backup_path = self.root / "backup.sqlite"
        self.store.export_sqlite_backup(backup_path)

        # Clear history and advance monotonic seq with one new event, plus add a new user/allowlist entry
        self.store.clear_operational_history()
        self.store.create_dashboard_user(
            username="post_clear_user",
            password="user-pass-999",
            role="librarian",
            permissions=[PERM_VIEW_WORKBENCH],
        )
        self.store.enroll_allowlist(account_id="official-acct", reader_id="openid-new-allow", source="admin")
        bump = self.store.ingest_event(
            {
                "to_user": "official-acct",
                "from_user": "openid-bump",
                "msg_type": "text",
                "msg_id": "msg-bump-seq",
                "content": "临时消息",
            },
            FilterDecision(category="question", reason="normal", normalized_text="临时消息"),
        )
        self.assertGreater(bump.seq, seeded["max_seq"])

        # 1) History-only restore restores all 11 history tables, preserves newer user & allowlist, neutralizes open batches
        restored = self.store.restore_from_sqlite(backup_path, include_config=False)
        self.assertEqual(restored, before_counts)
        self.assertEqual(self.store.history_table_counts(), before_counts)
        self.assertIsNotNone(self.store.get_dashboard_user("post_clear_user"))
        self.assertEqual(len(self.store.list_allowlist()), 2)

        # Active batch from backup must be neutralized so scheduler won't re-send auto-replies
        with self.store._lock:
            active_cnt = int(
                self.store._conn.execute(
                    "SELECT COUNT(*) FROM merge_batches WHERE status IN ('open', 'processing', 'queued')"
                ).fetchone()[0]
            )
        self.assertEqual(active_cnt, 0)

        # Sequence floor stays >= bump.seq so active browser cursors never stall
        after_restore = self.store.ingest_event(
            {
                "to_user": "official-acct",
                "from_user": "openid-after",
                "msg_type": "text",
                "msg_id": "msg-after-restore",
                "content": "恢复后的新提问",
            },
            FilterDecision(category="question", reason="normal", normalized_text="恢复后的新提问"),
        )
        self.assertGreater(after_restore.seq, bump.seq)

        # 2) Restore with include_config=True restores allowlist/rules/drafts/templates while keeping post_clear_user
        self.store.restore_from_sqlite(backup_path, include_config=True)
        self.assertEqual(len(self.store.list_allowlist()), 1)
        self.assertIsNotNone(self.store.get_dashboard_user("post_clear_user"))

        # 3) Reject invalid files without touching existing data
        garbage = self.root / "garbage.sqlite"
        garbage.write_bytes(b"not a sqlite db at all")
        with self.assertRaises(ValueError):
            self.store.restore_from_sqlite(garbage)

        unrelated = self.root / "unrelated.sqlite"
        uconn = sqlite3.connect(str(unrelated))
        try:
            uconn.execute("CREATE TABLE foo (id INTEGER PRIMARY KEY)")
            uconn.commit()
        finally:
            uconn.close()
        with self.assertRaises(ValueError):
            self.store.restore_from_sqlite(unrelated)

        future_db = self.root / "future.sqlite"
        shutil.copy2(backup_path, future_db)
        fconn = sqlite3.connect(str(future_db))
        try:
            fconn.execute("UPDATE schema_meta SET value = '999' WHERE key = 'schema_version'")
            fconn.commit()
        finally:
            fconn.close()
        with self.assertRaises(ValueError):
            self.store.restore_from_sqlite(future_db)

        self.assertEqual(self.store.history_table_counts(), before_counts)

    def test_pipeline_restore_reloads_responder_when_include_config(self) -> None:
        _seed_full_store(self.store)
        backup_path = self.root / "pipe-backup.sqlite"
        self.store.export_sqlite_backup(backup_path)
        self.store.clear_operational_history()

        reloaded: list[str] = []

        class _DummyResponder:
            def reload_learned_rules(self) -> int:
                reloaded.append("learned")
                return 1

            def reload_builtin_templates(self) -> int:
                reloaded.append("builtin")
                return 1

        pipeline = SupportPipeline(self.store, responder=_DummyResponder())
        restored = asyncio.run(pipeline.restore_from_sqlite(backup_path, include_config=True))
        self.assertGreater(restored["inbound_events"], 0)
        self.assertEqual(reloaded, ["learned", "builtin"])

if __name__ == "__main__":
    unittest.main()
