"""Tests for admin history clear, one-click backup, and sanitized feedback document export."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import stat
import threading
from typing import Any
import unittest
from unittest.mock import patch
from support_backend import SupportPipeline
from support_backend.db import OPERATIONAL_HISTORY_TABLES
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

class HistoryMaintenanceStoreTests(_HistoryMaintenanceStoreTestsSupport):
    def test_clear_operational_history_wipes_all_history_preserves_config_and_monotonic_ids(self) -> None:
        seeded = _seed_full_store(self.store)
        self.store.transfer_staff_case(seeded["case_id"], expected_department="circulation", target_department="office", actor="admin")
        before = self.store.history_table_counts()
        for table in OPERATIONAL_HISTORY_TABLES:
            self.assertGreater(before[table], 0, f"expected non-zero seed rows in {table}")

        deleted = self.store.clear_operational_history()
        self.assertEqual(deleted, before)

        after = self.store.history_table_counts()
        for table in OPERATIONAL_HISTORY_TABLES:
            self.assertEqual(after[table], 0, f"expected 0 rows after clear in {table}")

        # Preserved tables must remain completely intact
        self.assertEqual(len(self.store.list_allowlist()), 1)
        self.assertIsNotNone(self.store.get_dashboard_user("lib_keep"))
        self.assertEqual(len(self.store.list_preset_drafts()), 1)
        self.assertEqual(len(self.store.list_learned_rules()), 1)
        self.assertIn("greeting", self.store.get_builtin_template_overrides())
        self.assertGreaterEqual(self.store.query_system_logs()["total"], 1)
        with self.store._lock:
            hc_cnt = int(self.store._conn.execute("SELECT COUNT(*) FROM service_health_checks").fetchone()[0])
            sess_cnt = int(self.store._conn.execute("SELECT COUNT(*) FROM dashboard_sessions").fetchone()[0])
        self.assertEqual(hc_cnt, 1)
        self.assertEqual(sess_cnt, 1)

        # Sequences must remain strictly monotonic (no cursor stalls for flow radar / notifications)
        post_res = self.store.ingest_event(
            {
                "to_user": "official-acct",
                "from_user": "openid-post-1",
                "msg_type": "text",
                "msg_id": "msg-post-1",
                "content": "清空后的新提问",
            },
            FilterDecision(category="question", reason="normal", normalized_text="清空后的新提问"),
        )
        self.assertGreater(post_res.seq, seeded["max_seq"])
        assert post_res.batch is not None
        post_run = self.store.record_triage_run(
            batch_id=post_res.batch.batch_id,
            account_id="official-acct",
            reader_id="openid-post-1",
            generation=1,
            clarified_already=False,
            stage_path="tier2_short",
        )
        self.assertGreater(post_run, seeded["max_run_id"])

    def test_export_sqlite_backup_and_export_feedbacks_sanitized(self) -> None:
        _seed_full_store(self.store)
        backup_path = self.root / "snapshot.sqlite"
        counts = self.store.export_sqlite_backup(backup_path)
        self.assertGreater(counts["inbound_events"], 0)
        self.assertTrue(backup_path.is_file())
        self.assertEqual(stat.S_IMODE(os.stat(backup_path).st_mode), 0o600)

        conn = sqlite3.connect(str(backup_path))
        try:
            in_cnt = int(conn.execute("SELECT COUNT(*) FROM inbound_events").fetchone()[0])
            user_cnt = int(conn.execute("SELECT COUNT(*) FROM dashboard_users").fetchone()[0])
        finally:
            conn.close()
        self.assertEqual(in_cnt, counts["inbound_events"])
        self.assertEqual(user_cnt, 1)

        items, truncated = self.store.export_feedbacks(limit=10)
        self.assertFalse(truncated)
        self.assertEqual(len(items), 1)
        self.assertNotIn("reader_id", items[0])
        self.assertNotIn("account_id", items[0])
        self.assertIn("东海岸馆", items[0]["content"])

    def test_delayed_callback_does_not_reply_after_clear_or_restore(self) -> None:
        sent = []
        pipeline = SupportPipeline(self.store, auto_reply_enabled=True,
                                   send_text_fn=lambda *args: sent.append(args) or {"ok": True})
        backup = self.root / "empty.sqlite"
        self.store.export_sqlite_backup(backup)

        async def run() -> None:
            for action in ("clear", "restore", "current"):
                payload = {"msg_id": action, "to_user": "lib", "from_user": "reader",
                           "msg_type": "text", "content": "人工"}
                result = pipeline.ingest_sync(payload)
                if action == "clear":
                    await pipeline.clear_operational_history()
                elif action == "restore":
                    await pipeline.restore_from_sqlite(backup)
                await pipeline.process_ingest_side_effects(result, payload)
                expected = int(action == "current")
                self.assertEqual(len(sent), expected)
                self.assertEqual(self.store.history_table_counts()["outbound_replies"], expected)

        asyncio.run(run())

    def test_late_wechat_result_does_not_repopulate_cleared_history(self) -> None:
        def send(reader, text):
            self.store.clear_operational_history()
            return {"ok": True}

        pipeline = SupportPipeline(self.store, auto_reply_enabled=True, send_text_fn=send)
        payload = {"msg_id": "late", "to_user": "lib", "from_user": "reader",
                   "msg_type": "text", "content": "人工"}
        asyncio.run(pipeline.process_ingest_side_effects(pipeline.ingest_sync(payload), payload))
        self.assertEqual(sum(self.store.history_table_counts().values()), 0)

    def test_pipeline_clear_operational_history_cancels_inflight_tasks(self) -> None:
        _seed_full_store(self.store)
        pipeline = SupportPipeline(self.store)

        async def _run() -> dict[str, int]:
            started = asyncio.Event()

            async def _hang() -> None:
                started.set()
                await asyncio.sleep(60)

            dummy_task = asyncio.create_task(_hang())
            await started.wait()
            pipeline._active_tasks[999] = (1, dummy_task)
            deleted = await pipeline.clear_operational_history()
            self.assertTrue(dummy_task.cancelled())
            self.assertEqual(pipeline._active_tasks, {})
            return deleted

        deleted = asyncio.run(_run())
        self.assertGreater(deleted["inbound_events"], 0)
        self.assertEqual(sum(self.store.history_table_counts().values()), 0)

    def test_failed_send_worker_is_removed_from_history_maintenance_waits(self) -> None:
        pipeline = SupportPipeline(self.store)

        async def run() -> None:
            def fail() -> None:
                raise OSError("send failed")

            with self.assertRaisesRegex(OSError, "send failed"):
                await pipeline.run_staff_action_in_thread(fail)
            self.assertEqual(pipeline._pending_staff_sends, {})

        asyncio.run(run())

    def test_history_maintenance_waits_for_active_automatic_send_worker(self) -> None:
        pipeline = SupportPipeline(self.store)

        async def run() -> None:
            loop = asyncio.get_running_loop()
            started = asyncio.Event()
            release = threading.Event()
            maintenance_started = asyncio.Event()

            def send_before_claim(_reader: str, _content: str) -> dict[str, bool]:
                loop.call_soon_threadsafe(started.set)
                if not release.wait(3):
                    raise TimeoutError("test did not release automatic send")
                return {"ok": True}

            pipeline.send_text_fn = send_before_claim
            task = asyncio.create_task(pipeline.run_staff_action_in_thread(send_before_claim, "reader", "hello"))
            try:
                await asyncio.wait_for(started.wait(), 2)
                cancel = pipeline._cancel_inflight_tasks_locked
                clear = self.store.clear_operational_history
                clear_started = threading.Event()

                def observe_clear() -> dict[str, int]:
                    clear_started.set()
                    return clear()

                async def observe_cancel() -> None:
                    await cancel()
                    maintenance_started.set()

                with (
                    patch.object(pipeline, "_cancel_inflight_tasks_locked", side_effect=observe_cancel),
                    patch.object(self.store, "clear_operational_history", side_effect=observe_clear),
                ):
                    maintenance = asyncio.create_task(pipeline.clear_operational_history())
                    await asyncio.wait_for(maintenance_started.wait(), 2)
                    await asyncio.sleep(0.05)
                    self.assertFalse(clear_started.is_set())
                    self.assertFalse(maintenance.done())
                    release.set()
                    await asyncio.wait_for(task, 2)
                    await asyncio.wait_for(maintenance, 2)
                    self.assertEqual(sum(self.store.history_table_counts().values()), 0)
            finally:
                release.set()
                if not task.done():
                    await asyncio.gather(task, return_exceptions=True)

        asyncio.run(run())

    def test_staff_send_history_waits_for_multimodal_and_other_readers_can_send(self) -> None:
        backup = self.root / "before-replies.sqlite"
        self.store.export_sqlite_backup(backup)
        png = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00" * 16

        async def run(action: str) -> None:
            loop = asyncio.get_running_loop()
            started = asyncio.Event()
            release = threading.Event()
            maintenance_entered = asyncio.Event()
            statuses_at_maintenance: list[str] = []

            def send_text(reader: str, _content: str) -> dict[str, bool]:
                if reader == "reader-a":
                    loop.call_soon_threadsafe(started.set)
                    if not release.wait(3):
                        raise TimeoutError("test did not release send")
                return {"ok": True}

            pipeline = SupportPipeline(self.store, send_text_fn=send_text, send_image_fn=lambda *_: {"ok": True})
            cancel_inflight = pipeline._cancel_inflight_tasks_locked

            async def at_maintenance() -> None:
                await cancel_inflight()
                maintenance_entered.set()

            operation_name = "clear_operational_history" if action == "clear" else "restore_from_sqlite"
            operation = getattr(self.store, operation_name)

            def observe_history(*args: Any, **kwargs: Any) -> dict[str, int]:
                statuses_at_maintenance.extend(reply["status"] for reply in self.store.list_outbound_replies())
                return operation(*args, **kwargs)

            with (
                patch.object(pipeline, "_cancel_inflight_tasks_locked", side_effect=at_maintenance),
                patch.object(self.store, operation_name, side_effect=observe_history),
            ):
                first = asyncio.create_task(pipeline.deliver_staff_multimodal_reply(
                    account_id="library", reader_id="reader-a", trigger_ref_id=None,
                    text="first", images=[("reply.png", png)],
                ))
                maintenance = None
                try:
                    await asyncio.wait_for(started.wait(), 2)
                    other = await asyncio.wait_for(pipeline.deliver_staff_reply(
                        account_id="library", reader_id="reader-b", trigger_ref_id=None, content="parallel",
                    ), 2)
                    self.assertTrue(other["ok"], other)
                    args = () if action == "clear" else (backup,)
                    maintenance = asyncio.create_task(getattr(pipeline, operation_name)(*args))
                    await asyncio.wait_for(maintenance_entered.wait(), 2)
                    blocked = await pipeline.deliver_staff_reply(
                        account_id="library", reader_id="reader-b", trigger_ref_id=None, content="during maintenance",
                    )
                    self.assertFalse(blocked["ok"], blocked)
                finally:
                    release.set()
                    reply = await asyncio.wait_for(first, 2)
                    if maintenance is not None:
                        await asyncio.wait_for(maintenance, 2)
            self.assertEqual(reply["sent_count"], 2)
            self.assertEqual(statuses_at_maintenance, ["sent", "sent", "sent"])
            self.assertEqual(self.store.list_outbound_replies(), [])

        for action in ("clear", "restore"):
            with self.subTest(action=action):
                asyncio.run(run(action))

    def test_staff_send_history_rejects_queued_reply_after_restore(self) -> None:
        backup = self.root / "before-queued-reply.sqlite"
        self.store.export_sqlite_backup(backup)
        sends: list[str] = []

        def send(_reader: str, content: str) -> dict[str, bool]:
            sends.append(content)
            return {"ok": True}

        pipeline = SupportPipeline(self.store, send_text_fn=send)

        async def run() -> None:
            queued = asyncio.Event()

            async def reply(content: str) -> dict[str, Any]:
                queued.set()
                return await pipeline.deliver_staff_reply(
                    account_id="library", reader_id="reader-a", trigger_ref_id=None, content=content,
                )

            async with pipeline.reader_reply_locks.acquire("library", "reader-a"):
                old = asyncio.create_task(reply("queued before restore"))
                await asyncio.wait_for(queued.wait(), 2)
                await pipeline.restore_from_sqlite(backup)
            result = await asyncio.wait_for(old, 2)
            self.assertEqual(result["errmsg"], "stale_reply_context")
            self.assertTrue((await reply("started after restore"))["ok"])
            self.assertEqual(sends, ["started after restore"])

        asyncio.run(run())

    def test_staff_send_history_waits_for_cancelled_shadow_transport(self) -> None:
        async def run() -> None:
            loop = asyncio.get_running_loop()
            started = asyncio.Event()
            release = threading.Event()
            maintenance_entered = asyncio.Event()
            observed: list[tuple[str, bool]] = []

            def send_text(_reader: str, content: str) -> dict[str, bool]:
                if content == "draft":
                    loop.call_soon_threadsafe(started.set)
                    if not release.wait(3):
                        raise TimeoutError("test did not release send")
                return {"ok": True}

            pipeline = SupportPipeline(self.store, send_text_fn=send_text)
            draft = {"account_id": "library", "reader_id": "reader-a", "trigger_kind": "preset_exact", "content": "draft"}
            reply_id = self.store.record_outbound_reply(
                **draft, trigger_ref_id=None, delivery_mode="shadow", status="shadow",
            )
            operation = self.store.clear_operational_history
            cancel_inflight = pipeline._cancel_inflight_tasks_locked

            async def at_maintenance() -> None:
                await cancel_inflight()
                maintenance_entered.set()

            def observe_history() -> dict[str, int]:
                observed.append((self.store.list_outbound_replies()[0]["status"], release.is_set()))
                return operation()

            with (
                patch.object(pipeline, "_cancel_inflight_tasks_locked", side_effect=at_maintenance),
                patch.object(self.store, "clear_operational_history", side_effect=observe_history),
            ):
                staff = asyncio.create_task(pipeline.deliver_shadow_reply(**draft, reply_id=reply_id))
                maintenance = None
                try:
                    await asyncio.wait_for(started.wait(), 2)
                    staff.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await staff
                    self.assertEqual(self.store.list_outbound_replies()[0]["status"], "unknown")
                    maintenance = asyncio.create_task(pipeline.clear_operational_history())
                    await asyncio.wait_for(maintenance_entered.wait(), 2)
                    blocked = await pipeline.deliver_staff_reply(
                        account_id="library", reader_id="reader-b", trigger_ref_id=None, content="during maintenance",
                    )
                    self.assertFalse(blocked["ok"], blocked)
                finally:
                    release.set()
                    if maintenance is not None:
                        await asyncio.wait_for(maintenance, 2)
            self.assertEqual(observed, [("unknown", True)])
            self.assertEqual(self.store.list_outbound_replies(), [])

        asyncio.run(run())

if __name__ == "__main__":
    from test_history_maintenance_relay_snapshot_restore import HistoryMaintenanceStoreTestsRelaySnapshotRestore as _HistoryMaintenanceStoreTestsRelaySnapshotRestore
    from test_history_maintenance_media_restore_and_cleanup import HistoryMaintenanceStoreTestsMediaRestoreAndCleanup as _HistoryMaintenanceStoreTestsMediaRestoreAndCleanup
    from test_history_maintenance_purge_and_dispatch import HistoryMaintenanceStoreTestsPurgeAndDispatch as _HistoryMaintenanceStoreTestsPurgeAndDispatch
    from test_history_maintenance_request_guards_and_clear import HistoryMaintenanceRouteTests as _HistoryMaintenanceRouteTests
    from test_history_maintenance_backup_and_recovery import HistoryMaintenanceRouteTestsBackupAndRecovery as _HistoryMaintenanceRouteTestsBackupAndRecovery
    from test_history_maintenance_partial_asset_restore import HistoryMaintenanceRouteTestsPartialAssetRestore as _HistoryMaintenanceRouteTestsPartialAssetRestore
    from test_history_maintenance_restore_and_exports import HistoryMaintenanceRouteTestsRestoreAndExports as _HistoryMaintenanceRouteTestsRestoreAndExports
    unittest.main()
