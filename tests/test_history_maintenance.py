"""Tests for admin history clear, one-click backup, and sanitized feedback document export."""

from __future__ import annotations

import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import csv
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import unittest
from unittest.mock import patch
from urllib.parse import quote, unquote, urlencode
import zipfile

from fastapi import FastAPI

import relay_receiver
from support_backend import SupportPipeline, SupportStore
from support_backend import dashboard as dashboard_module
from support_backend import dashboard_backup
from support_backend.auth import PERM_CLOSE_CASE, PERM_VIEW_WORKBENCH
from support_backend.dashboard import CLEAR_HISTORY_CONFIRM_PHRASE, create_dashboard_router
from support_backend.db import OPERATIONAL_HISTORY_TABLES
from support_backend.filters import FilterDecision
from tests.test_dashboard import _ASGIClient, _basic_auth
from tests.test_history_restore_transaction import _write_asset_manifest


def _seed_full_store(store: SupportStore) -> dict[str, int]:
    """Populate every operational history table plus every preserved config/auth/log table."""
    # 1. Operational history tables
    q_res = store.ingest_event(
        {
            "to_user": "official-acct",
            "from_user": "openid-secret-reader-1",
            "msg_type": "text",
            "msg_id": "msg-q-1",
            "content": "请问图书馆几点闭馆？",
        },
        FilterDecision(category="question", reason="normal", normalized_text="请问图书馆几点闭馆"),
    )
    assert q_res.batch is not None
    batch_id = q_res.batch.batch_id

    em_res = store.ingest_event(
        {
            "to_user": "official-acct",
            "from_user": "openid-secret-reader-2",
            "msg_type": "text",
            "msg_id": "msg-em-1",
            "content": "三楼漏水了非常紧急",
        },
        FilterDecision(category="emergency", reason="urgent", normalized_text="三楼漏水了非常紧急"),
    )
    assert em_res.staff_case_id is not None
    case_id = em_res.staff_case_id

    fb_res = store.ingest_event(
        {
            "to_user": "official-acct",
            "from_user": "openid-secret-reader-3",
            "msg_type": "text",
            "msg_id": "msg-fb-1",
            "content": "建议增加东海岸馆自习区插座\n另外空调温度偏低",
        },
        FilterDecision(
            category="feedback",
            reason="suggestion",
            normalized_text="建议增加东海岸馆自习区插座\n另外空调温度偏低",
        ),
    )
    assert fb_res.feedback_id is not None

    run_id = store.record_triage_run(
        batch_id=batch_id,
        account_id="official-acct",
        reader_id="openid-secret-reader-1",
        generation=1,
        clarified_already=False,
        stage_path="tier2_short",
        decision_route="tier2",
        decision_confidence=0.91,
        reply_preview="主馆闭馆时间为 22:30。",
        staff_case_id=case_id,
    )
    store.upsert_triage_feedback(
        run_id=run_id,
        expected_route="tier1_preset",
        note="应命中开馆时间模板",
        operator_username="admin",
    )
    reply_id = store.record_outbound_reply(
        account_id="official-acct",
        reader_id="openid-secret-reader-1",
        trigger_kind="tier2_short",
        trigger_ref_id=batch_id,
        content="主馆每日开放至 22:30。",
        delivery_mode="direct_https",
        status="sent",
    )
    store.create_outbound_image_attachment(
        account_id="official-acct",
        reader_id="openid-secret-reader-1",
        mime_type="image/png",
        byte_size=64,
        storage_name="a" * 32 + ".png",
        sha256="b" * 64,
        case_id=case_id,
        reply_id=reply_id,
    )

    # 2. Preserved tables (must survive history clear)
    store.enroll_allowlist(account_id="official-acct", reader_id="openid-allow-1", source="admin")
    store.create_dashboard_user(
        username="lib_keep",
        password="keep-pass-123",
        display_name="保留馆员",
        role="librarian",
        permissions=[PERM_VIEW_WORKBENCH],
    )
    store.create_dashboard_session("lib_keep", "librarian")
    store.create_preset_draft(
        source_case_id=case_id,
        source_event_seq=q_res.seq,
        source_question="续借怎么操作",
        staff_reply="登录微信菜单续借",
        preset_id="keep_preset",
        title="保留草稿",
        body="正文",
        created_by="admin",
    )
    store.create_manual_learned_rule(
        target_kind="greeting",
        target_id="greeting",
        match_type="exact",
        pattern="早安呀",
        operator_username="admin",
    )
    store.set_builtin_template_override("greeting", "您好，图书馆智能客服为您服务！", operator_username="admin")
    store.record_service_health_checks(
        [
            {
                "service_key": "sqlite",
                "probe_mode": "light",
                "status": "ok",
                "latency_ms": 2,
                "summary": "SQLite 正常",
            }
        ]
    )
    store.record_system_log(
        level="info",
        component="system",
        event="seed.ready",
        summary="测试保留日志",
    )
    return {
        "max_seq": fb_res.seq,
        "max_run_id": run_id,
        "case_id": case_id,
    }


class HistoryMaintenanceStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.store = SupportStore(self.root / "support.sqlite")

    def tearDown(self) -> None:
        self.store.close()
        self.tempdir.cleanup()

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

    def test_restore_media_keeps_live_bytes_on_failure_and_retries_name_collision(self) -> None:
        media = self.store.media_store
        assert media is not None
        png_header = b"\x89PNG\r\n\x1a\n"
        live_png, backup_png, extra_png = (png_header + value * 32 for value in (b"L", b"B", b"E"))
        live = media.save_bytes(live_png)
        live_id = self.store.create_outbound_image_attachment(
            account_id="official-acct", reader_id="live-reader", mime_type=live.mime_type,
            byte_size=live.byte_size, storage_name=live.storage_name, sha256=live.sha256,
        )
        backup_path = self.root / "media-backup.sqlite"
        with SupportStore(self.root / "backup-source" / "support.sqlite") as source:
            source_media = source.media_store
            assert source_media is not None
            backup = source_media.save_bytes(backup_png, storage_name=live.storage_name)
            extra = source_media.save_bytes(extra_png)
            for saved in (backup, extra):
                source.create_outbound_image_attachment(
                    account_id="official-acct", reader_id="backup-reader", mime_type=saved.mime_type,
                    byte_size=saved.byte_size, storage_name=saved.storage_name, sha256=saved.sha256,
                )
            source.export_sqlite_backup(backup_path)
        media_files = {backup.storage_name: backup_png, extra.storage_name: extra_png}
        old_epoch = self.store.maintenance_epoch

        fsync = os.fsync
        files_synced = 0

        def fail_second_file(fd: int) -> None:
            nonlocal files_synced
            if stat.S_ISREG(os.fstat(fd).st_mode):
                files_synced += 1
                if files_synced == 2:
                    raise OSError("disk write failed")
            fsync(fd)

        unrelated = media.save_bytes(png_header + b"U" * 32)
        original_paths = {media.root_dir / saved.storage_name for saved in (live, unrelated)}

        def assert_live_history(store: SupportStore) -> None:
            self.assertEqual(store.get_media_attachment(live_id)["reader_id"], "live-reader")
            self.assertEqual(media.read_bytes(live.storage_name), live_png)
            self.assertEqual(media.read_bytes(unrelated.storage_name), png_header + b"U" * 32)
            self.assertEqual(store.maintenance_epoch, old_epoch)

        with self.subTest(failure="file write"):
            with patch("support_backend.media.os.fsync", side_effect=fail_second_file):
                with self.assertRaisesRegex(OSError, "disk write failed"):
                    self.store.restore_from_sqlite(backup_path, media_files=media_files)
            assert_live_history(self.store)
            self.assertCountEqual(media.root_dir.iterdir(), original_paths)

        def deny_commit(action: int, operation: str, *_: object) -> int:
            if action == sqlite3.SQLITE_TRANSACTION and operation == "COMMIT":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        with self.subTest(failure="commit refused"):
            self.store._conn.set_authorizer(deny_commit)
            try:
                with self.assertRaisesRegex(ValueError, "corrupt_sqlite_backup"):
                    self.store.restore_from_sqlite(backup_path, media_files=media_files)
            finally:
                self.store._conn.set_authorizer(None)
                if self.store._conn.in_transaction:
                    self.store._conn.rollback()
            assert_live_history(self.store)
            self.assertCountEqual(media.root_dir.iterdir(), original_paths)

        with self.subTest(failure="process exit before commit"):
            self._exit_during_media_restore(backup_path, media_files, "before")
            replaced = media.root_dir / extra.storage_name
            replacement_png = png_header + b"R" * 32
            replaced.write_bytes(replacement_png)
            for _ in range(2):
                with SupportStore(self.store.db_path) as reopened:
                    assert_live_history(reopened)
                    self.assertEqual(media.read_bytes(extra.storage_name), replacement_png)
                    self.assertCountEqual(media.root_dir.iterdir(), original_paths | {replaced})
            replaced.unlink()

        for attempt in range(2):
            with self.subTest(attempt=attempt):
                stats: dict[str, int] = {}
                self.store.restore_from_sqlite(backup_path, media_files=media_files, media_stats=stats)
                restored = self.store.get_media_attachment(live_id)
                self.assertEqual(restored["reader_id"], "backup-reader")
                self.assertEqual(restored["fetch_status"], "ready")
                name = restored["storage_name"]
                if attempt == 0:
                    self.assertNotEqual(name, live.storage_name)
                self.assertEqual(media.read_bytes(name), backup_png)
                other = self.store.get_media_attachment(live_id + 1)["storage_name"]
                self.assertEqual(media.read_bytes(other), extra_png)
            self.assertCountEqual(media.list_existing_files(), [name, other])
            self.assertEqual(stats, {"media_restored": 2, "media_expired": 0})

    def _exit_during_media_restore(
        self, backup_path: Path, media_files: dict[str, bytes], when: str,
    ) -> None:
        crashed = subprocess.run(
            [sys.executable, "-c", """
import json
import os
import sqlite3
import sys
from support_backend.db import SupportStore

def exit_before_commit(action, operation, *_):
    if action == sqlite3.SQLITE_TRANSACTION and operation == 'COMMIT':
        os._exit(76)
    return sqlite3.SQLITE_OK
def exit_after_commit(*_args, **_kwargs):
    os._exit(77)

with SupportStore(sys.argv[1]) as store:
    if sys.argv[4] == 'before':
        store._conn.set_authorizer(exit_before_commit)
    else:
        store.media_store.publish_staged_restore_files = exit_after_commit
    files = {name: bytes.fromhex(payload) for name, payload in json.loads(sys.argv[3]).items()}
    store.restore_from_sqlite(sys.argv[2], media_files=files)
""", str(self.store.db_path), str(backup_path),
             json.dumps({name: payload.hex() for name, payload in media_files.items()}), when],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(crashed.returncode, 76 if when == "before" else 77, crashed.stderr)

    def test_restore_media_reopen_keeps_committed_images_and_removes_unreferenced_writes(self) -> None:
        media = self.store.media_store
        assert media is not None
        png = b"\x89PNG\r\n\x1a\n" + b"P" * 32
        unrelated = media.save_bytes(png)
        backup_path = self.root / "media-backup.sqlite"
        name, extra = "1" * 32 + ".png", "2" * 32 + ".png"
        with SupportStore(self.root / "backup-source" / "support.sqlite") as source:
            saved = source.media_store.save_bytes(png, storage_name=name)
            attachment = source.create_outbound_image_attachment(
                account_id="official-acct", reader_id="backup-reader", mime_type=saved.mime_type,
                byte_size=saved.byte_size, storage_name=saved.storage_name, sha256=saved.sha256,
            )
            source.export_sqlite_backup(backup_path)

        old_epoch = self.store.maintenance_epoch
        self._exit_during_media_restore(backup_path, {name: png, extra: png}, "after")
        self.assertIsNone(media.read_bytes(extra))
        for _ in range(2):
            with SupportStore(self.store.db_path) as reopened:
                row = reopened.get_media_attachment(attachment)
                self.assertEqual(row["fetch_status"], "ready")
                self.assertEqual(row["storage_name"], name)
                self.assertEqual(reopened.maintenance_epoch, old_epoch + 1)
                self.assertEqual(media.read_bytes(name), png)
                self.assertEqual(media.read_bytes(unrelated.storage_name), png)
                self.assertCountEqual(media.root_dir.iterdir(), [media.root_dir / key for key in (name, unrelated.storage_name)])

    def test_clear_history_reports_failed_unlink_and_retries_owned_files(self) -> None:
        media = self.store.media_store
        assert media is not None
        saved = media.save_bytes(b"\x89PNG\r\n\x1a\n" + b"P" * 32)
        self.store.create_outbound_image_attachment(
            account_id="official-acct", reader_id="image-reader", mime_type=saved.mime_type,
            byte_size=saved.byte_size, storage_name=saved.storage_name, sha256=saved.sha256,
        )
        stale = media.root_dir / (".tmp-" + "1" * 32)
        stale.write_bytes(b"aborted reader image")
        unrelated = media.root_dir / ".tmp-administrator-note"
        unrelated.write_bytes(b"keep")
        other_name = media.root_dir / ("2" * 32 + ".png\n")
        other_name.write_bytes(b"keep")
        nested = media.root_dir / ("3" * 32 + ".png")
        nested.mkdir()
        external = self.root / "other-file"
        external.write_bytes(b"outside")
        linked = media.root_dir / (".tmp-" + "4" * 32)
        linked.symlink_to(external)

        unlink = Path.unlink

        def fail_unlink(path: Path, missing_ok: bool = False) -> None:
            if path.name == stale.name:
                raise PermissionError("temporary image is locked")
            unlink(path, missing_ok=missing_ok)

        with patch.object(Path, "unlink", fail_unlink):
            self.store.clear_operational_history()
        self.assertEqual(self.store.history_table_counts()["media_attachments"], 0)
        self.assertFalse(media.exists(saved.storage_name))
        pending_epoch = self.store.history_clear_cleanup_epoch()
        self.assertIsNotNone(pending_epoch)
        staged = media.root_dir / f".history-clear-{pending_epoch}"
        self.assertTrue((staged / stale.name).is_file())
        self.assertTrue(unrelated.is_file())
        self.assertTrue(other_name.is_file())
        self.assertTrue(nested.is_dir())
        self.assertTrue(linked.is_symlink())

        assert pending_epoch is not None
        self.assertTrue(self.store.retry_history_clear_cleanup(pending_epoch))
        self.assertCountEqual(media.root_dir.iterdir(), [unrelated, other_name, nested, linked])
        self.assertEqual(external.read_bytes(), b"outside")

    def test_reconcile_media_attachments_with_files_marks_missing_ready_rows_expired(self) -> None:
        keep_name = "1" * 32 + ".png"
        miss_name = "2" * 32 + ".png"
        keep_id = self.store.create_outbound_image_attachment(
            account_id="official-acct",
            reader_id="openid-reconcile",
            mime_type="image/png",
            byte_size=32,
            storage_name=keep_name,
            sha256="c" * 64,
            fetch_status="ready",
        )
        miss_id = self.store.create_outbound_image_attachment(
            account_id="official-acct",
            reader_id="openid-reconcile",
            mime_type="image/png",
            byte_size=32,
            storage_name=miss_name,
            sha256="d" * 64,
            fetch_status="ready",
        )
        pending_id = self.store.create_outbound_image_attachment(
            account_id="official-acct",
            reader_id="openid-reconcile",
            mime_type="image/png",
            byte_size=0,
            storage_name="",
            sha256="",
            fetch_status="pending",
        )

        expired_count = self.store.reconcile_media_attachments_with_files([keep_name])
        self.assertEqual(expired_count, 1)

        keep_att = self.store.get_media_attachment(keep_id)
        miss_att = self.store.get_media_attachment(miss_id)
        pending_att = self.store.get_media_attachment(pending_id)
        assert keep_att is not None and miss_att is not None and pending_att is not None
        self.assertEqual(keep_att["fetch_status"], "ready")
        self.assertEqual(keep_att["storage_name"], keep_name)
        self.assertEqual(miss_att["fetch_status"], "expired")
        self.assertEqual(miss_att["storage_name"], "")
        self.assertEqual(miss_att["fetch_error"], "not_in_backup")
        self.assertEqual(pending_att["fetch_status"], "pending")

    def test_restore_neutralizes_uncommitted_flushed_batches_for_recovery_and_media_binding(self) -> None:
        now = [1_760_000_000.0]
        store = SupportStore(
            self.root / "r3_01.sqlite",
            merge_enabled=True,
            context_media_window_seconds=180.0,
            clock=lambda: now[0],
        )
        try:
            # 1) Uncommitted flushed batch (ready_for_triage, no triage_runs, no staff_case_id)
            r_uncommitted = store.ingest_event(
                {
                    "to_user": "official-acct",
                    "from_user": "openid-uncommitted",
                    "msg_type": "text",
                    "msg_id": "msg-r301-uncommitted",
                    "content": "请问馆际互借怎么申请？",
                },
                FilterDecision(category="question", reason="normal", normalized_text="请问馆际互借怎么申请"),
            )
            assert r_uncommitted.batch is not None
            uncommitted_batch_id = r_uncommitted.batch.batch_id
            flushed_uncommitted = store.flush_batch(uncommitted_batch_id)
            assert flushed_uncommitted is not None
            self.assertEqual(flushed_uncommitted.route_stage, "ready_for_triage")

            # 2) Completed flushed batch (has triage_runs -> route_stage should stay intact)
            r_done = store.ingest_event(
                {
                    "to_user": "official-acct",
                    "from_user": "openid-done",
                    "msg_type": "text",
                    "msg_id": "msg-r301-done",
                    "content": "图书馆几点开门？",
                },
                FilterDecision(category="question", reason="normal", normalized_text="图书馆几点开门"),
            )
            assert r_done.batch is not None
            done_batch_id = r_done.batch.batch_id
            store.flush_batch(done_batch_id)
            store.record_triage_run(
                batch_id=done_batch_id,
                account_id="official-acct",
                reader_id="openid-done",
                generation=1,
                clarified_already=False,
                stage_path="exact_alias",
                decision_route="tier1_preset",
            )

            # 3) Active processing batch with route_stage='ready_for_triage'
            r_active = store.ingest_event(
                {
                    "to_user": "official-acct",
                    "from_user": "openid-active",
                    "msg_type": "text",
                    "msg_id": "msg-r301-active",
                    "content": "查论文怎么用校外访问？",
                },
                FilterDecision(category="question", reason="normal", normalized_text="查论文怎么用校外访问"),
            )
            assert r_active.batch is not None
            active_batch_id = r_active.batch.batch_id
            with store._lock:
                with store._conn:
                    store._conn.execute(
                        "UPDATE merge_batches SET status = 'processing', route_stage = 'ready_for_triage' WHERE batch_id = ?",
                        (active_batch_id,),
                    )

            # Sanity check before backup: uncommitted batch IS recovered
            pre_recovered = store.recover_uncommitted_flushed_batches()
            self.assertEqual([o.batch.batch_id for o in pre_recovered], [uncommitted_batch_id])

            backup_path = self.root / "r3_01_backup.sqlite"
            store.export_sqlite_backup(backup_path)
            store.clear_operational_history()
            store.restore_from_sqlite(backup_path)

            # After restore: startup recovery must NOT pick up restored uncommitted flushed batches
            self.assertEqual(store.recover_uncommitted_flushed_batches(), [])
            restored_uncommitted = store.get_batch(uncommitted_batch_id)
            restored_done = store.get_batch(done_batch_id)
            restored_active = store.get_batch(active_batch_id)
            assert restored_uncommitted is not None and restored_done is not None and restored_active is not None
            self.assertEqual(restored_uncommitted.status, "flushed")
            self.assertEqual(restored_uncommitted.route_stage, "restored_from_backup")
            self.assertEqual(restored_active.status, "flushed")
            self.assertEqual(restored_active.route_stage, "restored_from_backup")
            self.assertEqual(restored_done.route_stage, "ready_for_triage")

            # Media arriving shortly after restore must NOT be hijacked by the neutralized batch
            now[0] += 5.0
            img_res = store.ingest_event(
                {
                    "to_user": "official-acct",
                    "from_user": "openid-uncommitted",
                    "msg_type": "image",
                    "msg_id": "msg-r301-img",
                    "media_id": "wx-r301-img",
                    "pic_url": "https://mmbiz.qpic.cn/r301/0",
                },
                FilterDecision(category="unsupported", reason="image_message", normalized_text=""),
            )
            assert img_res.pending_media_attachment_id is not None
            att = store.get_media_attachment(img_res.pending_media_attachment_id)
            assert att is not None
            self.assertIsNone(att["batch_id"])
        finally:
            store.close()

    def test_inflight_inbound_media_download_cancelled_and_cannot_overwrite_restored_or_leak_files(
        self,
    ) -> None:
        png_reader_b = b"\x89PNG\r\n\x1a\n" + b"B" * 40
        jpeg_reader_a = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"

        # Build a backup where attachment_id=1 belongs to Reader B with fetch_status='ready'
        backup_path = self.root / "reader_b_backup.sqlite"
        b_store = SupportStore(self.root / "reader_b_src.sqlite")
        try:
            assert b_store.media_store is not None
            b_stored = b_store.media_store.save_bytes(png_reader_b)
            b_ing = b_store.ingest_event(
                {
                    "to_user": "official-acct",
                    "from_user": "openid-reader-b",
                    "msg_type": "image",
                    "msg_id": "msg-reader-b-1",
                    "media_id": "wx-reader-b-media",
                    "pic_url": "https://mmbiz.qpic.cn/reader-b/0",
                },
                FilterDecision(category="unsupported", reason="image_message", normalized_text=""),
            )
            assert b_ing.pending_media_attachment_id == 1
            self.assertTrue(
                b_store.update_media_attachment_fetched(
                    1,
                    status="ready",
                    mime_type=b_stored.mime_type,
                    byte_size=b_stored.byte_size,
                    storage_name=b_stored.storage_name,
                    sha256=b_stored.sha256,
                )
            )
            b_store.export_sqlite_backup(backup_path)
        finally:
            b_store.close()

        # Part A: Fresh deployment where Reader A also gets attachment_id=1 while download is in-flight
        live_store = SupportStore(self.root / "live_r302.sqlite")
        try:
            assert live_store.media_store is not None
            fetch_started = threading.Event()
            allow_finish = threading.Event()

            def _blocking_fetch(_mid: str, _url: str) -> bytes:
                fetch_started.set()
                allow_finish.wait(timeout=5.0)
                return jpeg_reader_a

            pipeline = SupportPipeline(live_store, fetch_media_fn=_blocking_fetch)
            payload_a = {
                "to_user": "official-acct",
                "from_user": "openid-reader-a",
                "msg_type": "image",
                "msg_id": "msg-reader-a-1",
                "media_id": "wx-reader-a-media",
                "pic_url": "https://mmbiz.qpic.cn/reader-a/0",
            }
            res_a = pipeline.ingest_sync(payload_a)
            self.assertEqual(res_a.pending_media_attachment_id, 1)

            async def _run_restore_race() -> None:
                bg_task = asyncio.create_task(pipeline.process_ingest_side_effects(res_a, payload_a))
                await asyncio.to_thread(fetch_started.wait, 5.0)
                self.assertEqual(len(pipeline._media_tasks), 1)
                await pipeline.restore_from_sqlite(
                    backup_path,
                    media_files={b_stored.storage_name: png_reader_b},
                    sync_media=True,
                )
                self.assertEqual(pipeline._media_tasks, set())
                allow_finish.set()
                await bg_task

            asyncio.run(_run_restore_race())

            att1 = live_store.get_media_attachment(1)
            assert att1 is not None
            self.assertEqual(att1["reader_id"], "openid-reader-b")
            self.assertEqual(att1["wechat_media_id"], "wx-reader-b-media")
            self.assertEqual(att1["storage_name"], b_stored.storage_name)
            self.assertEqual(att1["sha256"], b_stored.sha256)
            self.assertEqual(live_store.media_store.list_existing_files(), [b_stored.storage_name])

            # Part B: Direct store.clear_operational_history() during download (without task cancel) leaks 0 files
            fetch_started.clear()
            allow_finish.clear()
            payload_c = {
                "to_user": "official-acct",
                "from_user": "openid-reader-c",
                "msg_type": "image",
                "msg_id": "msg-reader-c-1",
                "media_id": "wx-reader-c-media",
                "pic_url": "https://mmbiz.qpic.cn/reader-c/0",
            }
            res_c = pipeline.ingest_sync(payload_c)
            assert res_c.pending_media_attachment_id is not None

            async def _run_clear_race() -> None:
                bg_task = asyncio.create_task(pipeline.process_ingest_side_effects(res_c, payload_c))
                await asyncio.to_thread(fetch_started.wait, 5.0)
                await asyncio.to_thread(live_store.clear_operational_history)
                allow_finish.set()
                await bg_task

            asyncio.run(_run_clear_race())
            self.assertEqual(live_store.history_table_counts()["media_attachments"], 0)
            self.assertEqual(live_store.media_store.list_existing_files(), [])
        finally:
            live_store.close()

    def test_clear_and_restore_hold_lock_during_media_sync_and_neutralize_pending_rows(self) -> None:
        png_backup = b"\x89PNG\r\n\x1a\n" + b"K" * 40
        png_live_clear = b"\x89PNG\r\n\x1a\n" + b"C" * 40
        png_live_restore = b"\x89PNG\r\n\x1a\n" + b"R" * 40
        assert self.store.media_store is not None

        # Seed one ready image (included in backup), one ready image (omitted), and one pending image
        keep_stored = self.store.media_store.save_bytes(png_backup)
        keep_id = self.store.create_outbound_image_attachment(
            account_id="official-acct",
            reader_id="openid-r303",
            mime_type=keep_stored.mime_type,
            byte_size=keep_stored.byte_size,
            storage_name=keep_stored.storage_name,
            sha256=keep_stored.sha256,
            fetch_status="ready",
        )
        omitted_id = self.store.create_outbound_image_attachment(
            account_id="official-acct",
            reader_id="openid-r303",
            mime_type="image/png",
            byte_size=32,
            storage_name="9" * 32 + ".png",
            sha256="9" * 64,
            fetch_status="ready",
        )
        pending_inb = self.store.ingest_event(
            {
                "to_user": "official-acct",
                "from_user": "openid-r303-pending",
                "msg_type": "image",
                "msg_id": "msg-r303-pending",
                "media_id": "wx-r303-pending",
            },
            FilterDecision(category="unsupported", reason="image_message", normalized_text=""),
        )
        assert pending_inb.pending_media_attachment_id is not None
        pending_id = pending_inb.pending_media_attachment_id

        backup_path = self.root / "r303_backup.sqlite"
        self.store.export_sqlite_backup(backup_path)

        # Invalid media_files during atomic restore must roll back DB and leave existing files untouched
        with self.assertRaises(ValueError):
            self.store.restore_from_sqlite(
                backup_path,
                media_files={"a" * 32 + ".png": b"not-a-valid-png"},
                sync_media=True,
            )
        self.assertTrue(self.store.media_store.exists(keep_stored.storage_name))
        self.assertEqual(self.store.get_media_attachment(pending_id)["fetch_status"], "pending")  # type: ignore[index]

        # 1) Concurrent live staff image during clear_operational_history() must NOT be wiped
        live_clear_result: dict[str, Any] = {}
        live_clear_thread: list[threading.Thread] = []
        orig_clear = self.store.media_store.stage_history_clear

        def _spawn_live_image_save(payload_bytes: bytes, out: dict[str, Any]) -> None:
            with self.store._lock:
                saved = self.store.media_store.save_bytes(payload_bytes, outbound_wechat_only=True)  # type: ignore[union-attr]
                att_id = self.store.create_outbound_image_attachment(
                    account_id="official-acct",
                    reader_id="openid-live-concurrent",
                    mime_type=saved.mime_type,
                    byte_size=saved.byte_size,
                    storage_name=saved.storage_name,
                    sha256=saved.sha256,
                    fetch_status="ready",
                )
                out["att_id"] = att_id
                out["storage_name"] = saved.storage_name

        def _hooked_clear(epoch: int, **kwargs: Any) -> int:
            t = threading.Thread(target=_spawn_live_image_save, args=(png_live_clear, live_clear_result))
            live_clear_thread.append(t)
            t.start()
            time.sleep(0.05)
            return orig_clear(epoch, **kwargs)

        with patch.object(self.store.media_store, "stage_history_clear", side_effect=_hooked_clear):
            self.store.clear_operational_history()
        for t in live_clear_thread:
            t.join(timeout=5.0)
        self.assertIn("att_id", live_clear_result)
        live_after_clear = self.store.get_media_attachment(live_clear_result["att_id"])
        assert live_after_clear is not None
        self.assertEqual(live_after_clear["fetch_status"], "ready")
        self.assertTrue(self.store.media_store.exists(live_clear_result["storage_name"]))

        # 2) Concurrent live staff outbound image reply during restore_from_sqlite(..., sync_media=True)
        #    must NOT be wiped or falsely expired, and restored pending attachment must become expired ('not_in_backup')
        live_restore_result: dict[str, Any] = {}
        live_restore_thread: list[threading.Thread] = []
        orig_stage_restore = self.store.media_store.stage_restore_files
        live_pipeline = SupportPipeline(
            self.store,
            send_image_fn=lambda _r, _b, _f, _m: {
                "ok": True,
                "errcode": 0,
                "errmsg": "ok",
                "wechat_media_id": "wx-live-restore",
                "duration_ms": 5,
            },
        )

        def _spawn_live_outbound_reply() -> None:
            res = asyncio.run(
                live_pipeline.deliver_staff_image_reply(
                    account_id="official-acct",
                    reader_id="openid-live-concurrent",
                    trigger_ref_id=None,
                    image_bytes=png_live_restore,
                    filename="live.png",
                    operator_username="lib1",
                )
            )
            live_restore_result.update(res)

        def _hooked_stage_restore(*args: Any, **kwargs: Any) -> tuple[dict[str, str], Path | None]:
            t = threading.Thread(target=_spawn_live_outbound_reply)
            live_restore_thread.append(t)
            t.start()
            time.sleep(0.05)
            return orig_stage_restore(*args, **kwargs)

        media_stats: dict[str, int] = {}
        with patch.object(self.store.media_store, "stage_restore_files", side_effect=_hooked_stage_restore):
            self.store.restore_from_sqlite(
                backup_path,
                media_files={keep_stored.storage_name: png_backup},
                sync_media=True,
                media_stats=media_stats,
            )
        for t in live_restore_thread:
            t.join(timeout=5.0)

        self.assertEqual(media_stats["media_restored"], 1)
        self.assertEqual(media_stats["media_expired"], 2)  # 1 pending + 1 omitted ready

        # Restored backup attachments
        keep_att = self.store.get_media_attachment(keep_id)
        omitted_att = self.store.get_media_attachment(omitted_id)
        pending_att = self.store.get_media_attachment(pending_id)
        assert keep_att is not None and omitted_att is not None and pending_att is not None
        self.assertEqual(keep_att["fetch_status"], "ready")
        self.assertTrue(self.store.media_store.exists(keep_stored.storage_name))
        self.assertEqual(omitted_att["fetch_status"], "expired")
        self.assertEqual(omitted_att["fetch_error"], "not_in_backup")
        self.assertEqual(pending_att["fetch_status"], "expired")
        self.assertEqual(pending_att["storage_name"], "")
        self.assertEqual(pending_att["fetch_error"], "not_in_backup")

        # Concurrent live staff outbound image committed after restore lock released stays ready and intact on disk
        self.assertTrue(live_restore_result.get("ok"))
        self.assertIsNotNone(live_restore_result.get("attachment_id"))
        live_after_restore = self.store.get_media_attachment(live_restore_result["attachment_id"])
        assert live_after_restore is not None
        self.assertEqual(live_after_restore["fetch_status"], "ready")
        self.assertTrue(live_after_restore["storage_name"])
        self.assertTrue(self.store.media_store.exists(live_after_restore["storage_name"]))

    def test_purge_expired_events_holds_lock_during_media_delete_against_restore(self) -> None:
        now = [1_760_000_000.0]
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"P" * 40
        store = SupportStore(
            self.root / "r5_02_purge_restore.sqlite",
            retention_seconds=10.0,
            clock=lambda: now[0],
        )
        try:
            assert store.media_store is not None
            stored = store.media_store.save_bytes(png_bytes)
            att_id = store.create_outbound_image_attachment(
                account_id="official-acct",
                reader_id="openid-r502",
                mime_type=stored.mime_type,
                byte_size=stored.byte_size,
                storage_name=stored.storage_name,
                sha256=stored.sha256,
                fetch_status="ready",
            )
            backup_path = self.root / "r5_02_backup.sqlite"
            store.export_sqlite_backup(backup_path)

            # Expire the attachment so purge_expired_events deletes the DB row and unlinks stored.storage_name
            now[0] += 20.0

            restore_started = threading.Event()
            restore_completed = threading.Event()
            restore_errors: list[BaseException] = []
            restore_threads: list[threading.Thread] = []
            completed_during_delete = [False]
            orig_delete_files = store.media_store.delete_files

            def _spawn_restore() -> None:
                restore_started.set()
                try:
                    store.restore_from_sqlite(
                        backup_path,
                        media_files={stored.storage_name: png_bytes},
                        sync_media=True,
                    )
                except BaseException as exc:  # pragma: no cover - surfaced by assertion below
                    restore_errors.append(exc)
                finally:
                    restore_completed.set()

            def _hooked_delete_files(storage_names: Any) -> int:
                t = threading.Thread(target=_spawn_restore)
                restore_threads.append(t)
                t.start()
                restore_started.wait(timeout=5.0)
                completed_during_delete[0] = restore_completed.wait(timeout=0.15)
                return orig_delete_files(storage_names)

            with patch.object(store.media_store, "delete_files", side_effect=_hooked_delete_files):
                store.purge_expired_events()

            for t in restore_threads:
                t.join(timeout=5.0)

            self.assertEqual(len(restore_threads), 1)
            self.assertEqual(restore_errors, [])
            self.assertFalse(completed_during_delete[0])

            restored_att = store.get_media_attachment(att_id)
            assert restored_att is not None
            self.assertEqual(restored_att["fetch_status"], "ready")
            self.assertEqual(restored_att["storage_name"], stored.storage_name)
            self.assertTrue(store.media_store.exists(stored.storage_name))
            self.assertEqual(store.media_store.read_bytes(stored.storage_name), png_bytes)
        finally:
            store.close()

    def test_clear_and_restore_cancel_mid_dispatch_do_not_spawn_promoted_queued_batch(self) -> None:
        async def _run_case(mode: str) -> None:
            case_store = SupportStore(
                self.root / f"promoted_cancel_{mode}.sqlite",
                merge_enabled=False,
                max_preempts=0,
            )
            backup_path = self.root / f"promoted_backup_{mode}.sqlite"
            backup_counts: dict[str, int] = {}
            if mode == "restore":
                b_src = SupportStore(
                    self.root / f"promoted_backup_src_{mode}.sqlite",
                    merge_enabled=False,
                    max_preempts=0,
                )
                try:
                    b_src.ingest_event(
                        {
                            "to_user": "official-acct",
                            "from_user": "openid-backup-only",
                            "msg_type": "text",
                            "msg_id": "msg-backup-1",
                            "content": "备份里的历史问题",
                        },
                        FilterDecision(category="question", reason="normal", normalized_text="备份里的历史问题"),
                    )
                    backup_counts = b_src.export_sqlite_backup(backup_path)
                finally:
                    b_src.close()

            triage1_entered = asyncio.Event()
            release_triage1 = asyncio.Event()
            dispatch1_entered = asyncio.Event()
            release_dispatch1 = asyncio.Event()
            batch2_triaged: list[str] = []
            sent_replies: list[tuple[str, str]] = []

            async def staged_triage(outcome: Any) -> str:
                text = outcome.batch.merged_text or ""
                if text == "第一条在途消息":
                    triage1_entered.set()
                    await release_triage1.wait()
                else:
                    batch2_triaged.append(text)
                return text

            async def staged_commit(outcome: Any, plan: Any) -> None:
                if plan == "第一条在途消息":
                    dispatch1_entered.set()
                    await release_dispatch1.wait()
                    return
                await pipeline.deliver_reply(
                    account_id=outcome.batch.account_id,
                    reader_id=outcome.batch.reader_id,
                    trigger_kind="tier2_short",
                    trigger_ref_id=outcome.batch.batch_id,
                    content=f"回复：{plan}",
                    batch_id=outcome.batch.batch_id,
                )
                case_store.record_triage_run(
                    batch_id=outcome.batch.batch_id,
                    account_id=outcome.batch.account_id,
                    reader_id=outcome.batch.reader_id,
                    generation=outcome.batch.generation,
                    clarified_already=False,
                    stage_path="tier2_short",
                )
                case_store.create_staff_case(
                    account_id=outcome.batch.account_id,
                    reader_id=outcome.batch.reader_id,
                    summary=str(plan),
                    latest_message=str(plan),
                    source_batch_id=outcome.batch.batch_id,
                )

            pipeline = SupportPipeline(
                case_store,
                send_text_fn=lambda rid, txt: (
                    sent_replies.append((rid, txt)) or {"ok": True, "errcode": 0, "errmsg": "ok"}
                ),
                auto_reply_enabled=True,
                triage_fn=staged_triage,
                commit_handler=staged_commit,
                purge_interval_seconds=0.0,
                stale_recovery_interval_seconds=0.0,
            )
            await pipeline.start()
            try:
                p1 = {
                    "to_user": "official-acct",
                    "from_user": "openid-r501",
                    "msg_type": "text",
                    "msg_id": f"msg-r501-{mode}-1",
                    "content": "第一条在途消息",
                }
                p2 = {
                    "to_user": "official-acct",
                    "from_user": "openid-r501",
                    "msg_type": "text",
                    "msg_id": f"msg-r501-{mode}-2",
                    "content": "第二条排队消息",
                }
                r1 = pipeline.ingest_sync(p1)
                await pipeline.process_ingest_side_effects(r1, p1)
                await asyncio.wait_for(triage1_entered.wait(), timeout=2.0)

                r2 = pipeline.ingest_sync(p2)
                assert r2.batch is not None
                self.assertEqual(r2.batch.status, "queued")
                await pipeline.process_ingest_side_effects(r2, p2)

                release_triage1.set()
                await asyncio.wait_for(dispatch1_entered.wait(), timeout=2.0)
                batch2_after_promote = case_store.get_batch(r2.batch.batch_id)
                assert batch2_after_promote is not None
                self.assertEqual(batch2_after_promote.status, "processing")
                self.assertIn(r2.batch.batch_id, pipeline._pending_promoted_batches)

                if mode == "clear":
                    orig_clear = case_store.clear_operational_history

                    def _slow_clear() -> dict[str, int]:
                        time.sleep(0.05)
                        return orig_clear()

                    with patch.object(case_store, "clear_operational_history", side_effect=_slow_clear):
                        await pipeline.clear_operational_history()
                elif mode == "restore":
                    orig_restore = case_store.restore_from_sqlite

                    def _slow_restore(*args: Any, **kwargs: Any) -> dict[str, int]:
                        time.sleep(0.05)
                        return orig_restore(*args, **kwargs)

                    with patch.object(case_store, "restore_from_sqlite", side_effect=_slow_restore):
                        await pipeline.restore_from_sqlite(backup_path)
                else:
                    await asyncio.to_thread(case_store.clear_operational_history)
                    release_dispatch1.set()
                    await pipeline.wait_for_idle(timeout=2.0)

                await asyncio.sleep(0.05)
                self.assertEqual(batch2_triaged, [], f"mode={mode}: promoted batch must not run")
                self.assertEqual(sent_replies, [], f"mode={mode}: promoted batch must not send WeChat reply")
                self.assertEqual(pipeline._active_tasks, {})
                self.assertEqual(pipeline._draining_tasks, set())
                self.assertEqual(pipeline._pending_promoted_batches, set())
                promoted_logs = [
                    item
                    for item in case_store.query_system_logs(limit=200)["items"]
                    if item.event == "batch.queued_promoted"
                ]
                self.assertEqual(promoted_logs, [], f"mode={mode}: must not log batch.queued_promoted")
                if mode in ("clear", "direct_clear"):
                    self.assertEqual(sum(case_store.history_table_counts().values()), 0)
                else:
                    self.assertEqual(case_store.history_table_counts(), backup_counts)
            finally:
                await pipeline.stop()
                case_store.close()

        for case_mode in ("clear", "restore", "direct_clear"):
            with self.subTest(mode=case_mode):
                asyncio.run(_run_case(case_mode))

    def test_cancel_inflight_tasks_cancels_tasks_spawned_during_cancellation(self) -> None:
        _seed_full_store(self.store)
        pipeline = SupportPipeline(self.store)

        async def _run() -> None:
            parent_started = asyncio.Event()
            child_completed = [False]
            child_holder: list[asyncio.Task[None]] = []

            async def _child() -> None:
                await asyncio.sleep(0.02)
                child_completed[0] = True

            async def _parent() -> None:
                parent_started.set()
                try:
                    await asyncio.sleep(60)
                finally:
                    child_task = asyncio.create_task(_child())
                    child_holder.append(child_task)
                    pipeline._active_tasks[1002] = (1, child_task)

            parent_task = asyncio.create_task(_parent())
            await parent_started.wait()
            pipeline._active_tasks[1001] = (1, parent_task)

            await pipeline.clear_operational_history()
            await asyncio.sleep(0.05)

            self.assertTrue(parent_task.cancelled())
            self.assertEqual(len(child_holder), 1)
            self.assertTrue(child_holder[0].cancelled())
            self.assertFalse(child_completed[0])
            self.assertEqual(pipeline._active_tasks, {})
            self.assertEqual(pipeline._draining_tasks, set())

        asyncio.run(_run())


class HistoryMaintenanceRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.store = SupportStore(self.root / "support.sqlite")
        self.pipeline = SupportPipeline(self.store)
        self.relay_store = relay_receiver.RelayEventStore(self.root / "relay-events.jsonl")
        self.relay_store.record_event(
            {"msg_id": "relay-1", "msg_type": "text", "from_user": "openid-r1", "content": "hello"},
            client_ip="127.0.0.1",
        )
        _seed_full_store(self.store)

        self.app = FastAPI()
        self.app.include_router(
            create_dashboard_router(
                admin_password="admin-test-password",
                librarian_password="librarian-test-password",
                public_origin="https://dashboard.example",
            )
        )
        self.app.state.support_pipeline = self.pipeline
        self.app.state.relay_store = self.relay_store
        self.client = _ASGIClient(self.app)

    def tearDown(self) -> None:
        self.store.close()
        self.tempdir.cleanup()

    def _admin_headers(self, *, same_origin: bool = False) -> dict[str, str]:
        headers = {"authorization": _basic_auth("admin", "admin-test-password")}
        if same_origin:
            headers["origin"] = "https://dashboard.example"
            headers["sec-fetch-site"] = "same-origin"
            headers["content-type"] = "application/x-www-form-urlencoded"
        return headers

    def _librarian_headers(self, *, same_origin: bool = False) -> dict[str, str]:
        headers = {"authorization": _basic_auth("librarian", "librarian-test-password")}
        if same_origin:
            headers["origin"] = "https://dashboard.example"
            headers["sec-fetch-site"] = "same-origin"
            headers["content-type"] = "application/x-www-form-urlencoded"
        return headers

    def test_staff_send_history_rejects_request_started_before_maintenance_finishes(self) -> None:
        question = "三楼漏水，请协助处理"
        event = self.store.ingest_event(
            {"to_user": "library", "from_user": "reader", "msg_type": "text", "msg_id": "restore-case", "content": question},
            FilterDecision(category="emergency", reason="urgent", normalized_text=question),
        )
        assert event.staff_case_id is not None
        backup = self.root / "restore-case.sqlite"
        self.store.export_sqlite_backup(backup)
        sends: list[str] = []

        def send_text(_reader: str, content: str) -> dict[str, bool]:
            sends.append(content)
            return {"ok": True}

        self.pipeline.send_text_fn = send_text
        path = f"/dashboard/librarian/cases/{event.staff_case_id}/reply"
        headers = {**self._admin_headers(same_origin=True), "accept": "application/json"}
        parse = dashboard_module._parse_librarian_reply_submission

        async def run() -> None:
            loop = asyncio.get_running_loop()
            restored = asyncio.Event()
            finish_restore = threading.Event()
            parsed = asyncio.Event()
            resume_request = threading.Event()

            def restore() -> None:
                self.store.restore_from_sqlite(backup)
                loop.call_soon_threadsafe(restored.set)
                if not finish_restore.wait(3):
                    raise TimeoutError("test did not finish restore")

            async def pause_submission(*args: Any, **kwargs: Any) -> Any:
                result = await parse(*args, **kwargs)
                loop.call_soon_threadsafe(parsed.set)
                if not await asyncio.to_thread(resume_request.wait, 3):
                    raise TimeoutError("test did not resume reply request")
                return result

            with patch.object(dashboard_module, "_parse_librarian_reply_submission", side_effect=pause_submission):
                maintenance = asyncio.create_task(self.pipeline._run_history_maintenance(restore))
                request = None
                try:
                    await asyncio.wait_for(restored.wait(), 2)
                    request = asyncio.create_task(asyncio.to_thread(
                        self.client.request, "POST", path,
                        body=urlencode({"reply_text": "stale", "reader_event_snapshot": event.seq}).encode(),
                        headers=headers,
                    ))
                    await asyncio.wait_for(parsed.wait(), 2)
                    finish_restore.set()
                    await asyncio.wait_for(maintenance, 2)
                finally:
                    finish_restore.set()
                    resume_request.set()
                    if request is not None:
                        result = await asyncio.wait_for(request, 2)
                self.assertEqual(result.status_code, 404, result.text)
                self.assertEqual(sends, [])

            fresh = await asyncio.to_thread(
                self.client.request, "POST", path,
                body=urlencode({"reply_text": "fresh", "reader_event_snapshot": event.seq}).encode(),
                headers=headers,
            )
            self.assertEqual(fresh.status_code, 200, fresh.text)
            self.assertEqual(sends, ["fresh"])

        asyncio.run(run())

    def test_staff_send_history_rejects_all_dashboard_requests_started_before_restore(self) -> None:
        attrs = {"account_id": "library", "reader_id": "reader"}
        question = "请问周末开放时间"
        event = self.store.ingest_event(
            {"to_user": "library", "from_user": "reader", "msg_type": "text", "msg_id": "restore-target", "content": question},
            FilterDecision(category="question", reason="normal", normalized_text=question),
        )
        case = self.store.create_staff_case(**attrs, summary=question, source_event_seq=event.seq)
        assert event.batch is not None
        reply_id = self.store.record_outbound_reply(
            **attrs, trigger_kind="preset_exact", trigger_ref_id=event.batch.batch_id,
            content="周末 22:00 闭馆。", delivery_mode="shadow", status="shadow",
        )
        self.assertIsNotNone(self.store.get_inbox_shadow_reply_target(event.seq, reply_id))
        backup = self.root / "same-targets.sqlite"
        self.store.export_sqlite_backup(backup)
        sends: list[tuple[str, str]] = []

        def send_text(reader: str, content: str) -> dict[str, bool]:
            sends.append((reader, content))
            return {"ok": True}

        self.pipeline.send_text_fn = send_text
        routes = (
            (
                f"cases/{case.case_id}/reply",
                {"reply_text": "case reply", "reader_event_snapshot": event.seq},
                "_parse_librarian_reply_submission",
            ),
            (f"inbox/{event.seq}/reply", {"reply_text": "inbox reply"}, "_parse_librarian_reply_submission"),
            (f"inbox/{event.seq}/shadow/{reply_id}/send", {"confirm": "yes"}, "_read_form"),
            (f"inbox/{event.seq}/to-feedback", {"send_receipt": "yes"}, "_read_form"),
        )

        async def run() -> None:
            loop = asyncio.get_running_loop()
            headers = self._admin_headers(same_origin=True)
            headers["accept"] = "application/json"
            for path, fields, parser_name in routes:
                with self.subTest(path=path):
                    parsed = asyncio.Event()
                    resume = threading.Event()
                    parser = getattr(dashboard_module, parser_name)

                    async def pause(*args: Any, **kwargs: Any) -> Any:
                        result = await parser(*args, **kwargs)
                        loop.call_soon_threadsafe(parsed.set)
                        if not await asyncio.to_thread(resume.wait, 3):
                            raise TimeoutError("test did not resume request")
                        return result

                    with patch.object(dashboard_module, parser_name, side_effect=pause):
                        request = asyncio.create_task(asyncio.to_thread(
                            self.client.request, "POST", f"/dashboard/librarian/{path}",
                            body=urlencode(fields).encode(), headers=headers,
                        ))
                        try:
                            await asyncio.wait_for(parsed.wait(), 2)
                            await self.pipeline.restore_from_sqlite(backup)
                        finally:
                            resume.set()
                            result = await asyncio.wait_for(request, 2)
                    if path.endswith("/reply"):
                        self.assertEqual(result.status_code, 404, result.text)
                        self.assertEqual(json.loads(result.content)["result"], "not-found")
                    else:
                        self.assertEqual(result.status_code, 303)
                        self.assertIn("result=not-found", result.headers["location"])
                    self.assertEqual(sends, [])

            fresh = await asyncio.to_thread(
                self.client.request, "POST", f"/dashboard/librarian/cases/{case.case_id}/reply",
                body=urlencode({"reply_text": "fresh reply", "reader_event_snapshot": event.seq}).encode(),
                headers=headers,
            )
            self.assertEqual(fresh.status_code, 200, fresh.text)
            self.assertEqual(sends, [("reader", "fresh reply")])

        asyncio.run(run())

    def test_admin_page_renders_maintenance_panel_and_phrase(self) -> None:
        resp = self.client.request("GET", "/dashboard/admin", headers=self._admin_headers())
        self.assertEqual(resp.status_code, 200)
        self.assertIn('id="history-maintenance"', resp.text)
        self.assertIn("不含馆员反馈附件", resp.text)
        self.assertIn('name="include_media"', resp.text)
        self.assertIn("/dashboard/admin/history/backup", resp.text)
        self.assertIn("/dashboard/admin/history/restore", resp.text)
        self.assertIn('id="history-restore-details"', resp.text)
        self.assertIn("/dashboard/admin/history/clear", resp.text)
        self.assertIn("/dashboard/feedback/export?format=md", resp.text)
        self.assertIn(CLEAR_HISTORY_CONFIRM_PHRASE, resp.text)
        self.assertIn('id="history-clear-submit" type="submit" disabled', resp.text)

    def test_clear_history_rbac_csrf_phrase_validation_and_execution(self) -> None:
        valid_body = urlencode(
            {"confirm": "yes", "confirm_phrase": CLEAR_HISTORY_CONFIRM_PHRASE}
        ).encode("utf-8")

        # 1) Librarian strictly forbidden (403)
        lib_resp = self.client.request(
            "POST",
            "/dashboard/admin/history/clear",
            body=valid_body,
            headers=self._librarian_headers(same_origin=True),
        )
        self.assertEqual(lib_resp.status_code, 403)
        self.assertGreater(self.store.history_table_counts()["inbound_events"], 0)

        # 2) Cross-origin admin rejected (403)
        bad_origin_headers = self._admin_headers(same_origin=True)
        bad_origin_headers["origin"] = "https://evil.example"
        csrf_resp = self.client.request(
            "POST",
            "/dashboard/admin/history/clear",
            body=valid_body,
            headers=bad_origin_headers,
        )
        self.assertEqual(csrf_resp.status_code, 403)

        # 3) Missing confirm checkbox rejected
        no_chk = self.client.request(
            "POST",
            "/dashboard/admin/history/clear",
            body=urlencode({"confirm_phrase": CLEAR_HISTORY_CONFIRM_PHRASE}).encode("utf-8"),
            headers=self._admin_headers(same_origin=True),
        )
        self.assertEqual(no_chk.status_code, 303)
        self.assertIn("result=history-clear-invalid", no_chk.headers["location"])
        self.assertGreater(self.store.history_table_counts()["inbound_events"], 0)

        # 4) Wrong / partial phrase rejected
        bad_phrase = self.client.request(
            "POST",
            "/dashboard/admin/history/clear",
            body=urlencode({"confirm": "yes", "confirm_phrase": "我明白此操作不可逆"}).encode("utf-8"),
            headers=self._admin_headers(same_origin=True),
        )
        self.assertEqual(bad_phrase.status_code, 303)
        self.assertIn("result=history-clear-invalid", bad_phrase.headers["location"])
        self.assertGreater(self.store.history_table_counts()["inbound_events"], 0)

        # 5) Valid admin + same-origin + checkbox + exact phrase clears history & relay log
        ok_resp = self.client.request(
            "POST",
            "/dashboard/admin/history/clear",
            body=valid_body,
            headers=self._admin_headers(same_origin=True),
        )
        self.assertEqual(ok_resp.status_code, 303)
        loc = ok_resp.headers["location"]
        self.assertIn("result=history-cleared", loc)
        self.assertIn("relay=1", loc)

        # Operational history & relay log empty; config & audit logs preserved
        self.assertEqual(sum(self.store.history_table_counts().values()), 0)
        self.assertEqual(self.relay_store.recent_events(), [])
        self.assertEqual(len(self.store.list_allowlist()), 1)
        self.assertIsNotNone(self.store.get_dashboard_user("lib_keep"))
        logs = self.store.query_system_logs(q="清空全部历史记录")["items"]
        self.assertTrue(any(item.event == "history.cleared" for item in logs))

        # Redirect target renders success notice
        after_page = self.client.request("GET", loc, headers=self._admin_headers())
        self.assertEqual(after_page.status_code, 200)
        self.assertIn("已永久清空全部对话与分流历史记录", after_page.text)

    def _post_history_clear(self, **overrides: str) -> Any:
        form = {"confirm": "yes", "confirm_phrase": CLEAR_HISTORY_CONFIRM_PHRASE, **overrides}
        return self.client.request(
            "POST", "/dashboard/admin/history/clear",
            body=urlencode(form).encode("utf-8"), headers=self._admin_headers(same_origin=True),
        )

    def test_clear_history_preserves_data_on_io_failure(self) -> None:
        media = self.store.media_store
        assert media is not None
        png = b"\x89PNG\r\n\x1a\n" + b"P" * 32
        saved = media.save_bytes(png)
        before = self.store.history_table_counts()
        epoch = self.store.maintenance_epoch
        relay_before = self.relay_store.snapshot_bytes()
        replace = Path.replace

        def fail_log_move(path: Path, target: Path) -> Path:
            if path == self.relay_store.log_path:
                raise OSError("injected relay rename failure")
            return replace(path, target)

        for attr in ("replace", "_fsync_log_parent"):
            with self.subTest(failure=attr):
                if attr == "replace":
                    with patch.object(Path, "replace", fail_log_move):
                        response = self._post_history_clear()
                else:
                    with patch.object(
                        self.relay_store, attr, side_effect=OSError("injected relay I/O failure")
                    ):
                        response = self._post_history_clear()
                self.assertIn("result=history-clear-failed", response.headers["location"])
                self.assertEqual(self.store.history_table_counts(), before)
                self.assertEqual(self.store.maintenance_epoch, epoch)
                self.assertEqual(media.read_bytes(saved.storage_name), png)
                self.assertEqual(self.relay_store.snapshot_bytes(), relay_before)
                self.assertEqual(self.relay_store.get_event(1)["msg_id"], "relay-1")
                self.assertEqual([event["msg_id"] for event in self.relay_store.recent_events()], ["relay-1"])

    def test_clear_history_preserves_data_on_database_commit_failure(self) -> None:
        media = self.store.media_store
        assert media is not None
        png = b"\x89PNG\r\n\x1a\n" + b"P" * 32
        saved = media.save_bytes(png)
        before = self.store.history_table_counts()
        epoch = self.store.maintenance_epoch
        relay_before = self.relay_store.snapshot_bytes()
        self.store._conn.executescript("""
            CREATE TABLE clear_guard_parent (id INTEGER PRIMARY KEY);
            CREATE TABLE clear_guard_child (
                id INTEGER REFERENCES clear_guard_parent(id) DEFERRABLE INITIALLY DEFERRED
            );
            CREATE TRIGGER deny_clear_at_commit AFTER DELETE ON inbound_events
            BEGIN INSERT INTO clear_guard_child VALUES (1); END;
        """)

        response = self._post_history_clear()

        self.assertIn("result=history-clear-failed", response.headers["location"])
        self.assertEqual(self.store.history_table_counts(), before)
        self.assertEqual(self.store.maintenance_epoch, epoch)
        self.assertEqual(media.read_bytes(saved.storage_name), png)
        self.assertEqual(self.relay_store.snapshot_bytes(), relay_before)
        self.assertEqual(self.relay_store.get_event(1)["msg_id"], "relay-1")
        _, seq = self.relay_store.record_event({"msg_id": "relay-after-failure"}, client_ip="127.0.0.1")
        self.assertGreater(seq, 1)

    def test_clear_history_preserves_data_on_partial_media_move_failure(self) -> None:
        media = self.store.media_store
        assert media is not None
        png = b"\x89PNG\r\n\x1a\n" + b"P" * 32
        names = [media.save_bytes(png).storage_name for _ in range(2)]
        before = self.store.history_table_counts()
        relay_before = self.relay_store.snapshot_bytes()
        replace = Path.replace
        moved = 0

        def fail_second_move(path: Path, target: Path) -> Path:
            nonlocal moved
            if path.parent == media.root_dir and path.name in names:
                moved += 1
                if moved == 2:
                    raise PermissionError("injected second media move failure")
            return replace(path, target)

        with patch.object(Path, "replace", fail_second_move):
            response = self._post_history_clear()

        self.assertIn("result=history-clear-failed", response.headers["location"])
        self.assertEqual(self.store.history_table_counts(), before)
        self.assertEqual(self.relay_store.snapshot_bytes(), relay_before)
        self.assertCountEqual(media.list_existing_files(), names)
        for name in names:
            self.assertEqual(media.read_bytes(name), png)

    def test_clear_history_cleanup_retry_keeps_new_messages(self) -> None:
        media = self.store.media_store
        assert media is not None
        png = b"\x89PNG\r\n\x1a\n" + b"P" * 32
        removable = media.save_bytes(png)
        blocked = media.save_bytes(png)
        epoch = str(self.store.maintenance_epoch + 1)
        unlink = Path.unlink
        remaining: list[Path] = []

        def fail_unlink(path: Path, missing_ok: bool = False) -> None:
            if path.name == blocked.storage_name:
                remaining.append(path)
                raise PermissionError("injected old image unlink failure")
            unlink(path, missing_ok=missing_ok)

        with patch.object(Path, "unlink", fail_unlink):
            response = self._post_history_clear(epoch=epoch)

        self.assertIn("result=history-clear-cleanup-pending", response.headers["location"])
        self.assertTrue(remaining and remaining[0].is_file())
        self.assertFalse(media.exists(blocked.storage_name))
        self.assertFalse(media.exists(removable.storage_name))
        self.assertEqual(self.relay_store.snapshot_bytes(), b"")
        self.assertEqual(self.relay_store.recent_events(), [])
        self.assertIsNone(self.relay_store.get_event(1))
        self.assertEqual(sum(self.store.history_table_counts().values()), 0)

        self.store.close()
        self.store = SupportStore(self.root / "support.sqlite")
        self.pipeline = SupportPipeline(self.store)
        self.relay_store = relay_receiver.RelayEventStore(self.root / "relay-events.jsonl")
        self.app.state.support_pipeline = self.pipeline
        self.app.state.relay_store = self.relay_store
        media = self.store.media_store
        assert media is not None
        page = self.client.request("GET", response.headers["location"], headers=self._admin_headers())
        self.assertIn("仅清理上次残留", page.text)
        new_png = png + b"new"
        media.save_bytes(new_png, storage_name=blocked.storage_name)
        payload = {"msg_id": "relay-1", "msg_type": "text", "from_user": "reader-new",
                   "to_user": "library", "content": "清空后新消息"}
        duplicate, seq, ingested, _ = self.relay_store.record_and_ingest(
            self.pipeline, payload, client_ip="127.0.0.1",
        )
        self.assertFalse(duplicate)
        self.assertGreater(seq, 1)
        self.assertIsNotNone(ingested)
        counts = self.store.history_table_counts()
        self.assertEqual(counts["inbound_events"], 1)
        new_log = self.relay_store.snapshot_bytes()

        for form, result in (
            ({"cleanup_epoch": epoch}, "history-clear-cleanup-done"),
            ({"cleanup_epoch": epoch}, "history-clear-stale"),
        ):
            retry = self._post_history_clear(**form)
            self.assertIn(f"result={result}", retry.headers["location"])
            self.assertEqual(self.store.history_table_counts(), counts)
            self.assertEqual(self.relay_store.snapshot_bytes(), new_log)
            self.assertEqual(media.read_bytes(blocked.storage_name), new_png)
        self.assertFalse(remaining[0].exists())

    def test_stale_cleanup_retry_does_not_cancel_live_reader_work(self) -> None:
        async def during_reply(scope, receive, send):
            finish = asyncio.Event()
            task = asyncio.create_task(finish.wait())
            self.pipeline._active_tasks[1] = (1, task)
            try:
                await self.app(scope, receive, send)
                finish.set()
                self.assertTrue(await task)
            finally:
                self.pipeline._active_tasks.pop(1, None)
                finish.set()

        response = _ASGIClient(during_reply).request(
            "POST", "/dashboard/admin/history/clear", body=b"cleanup_epoch=1",
            headers=self._admin_headers(same_origin=True),
        )
        self.assertIn("result=history-clear-stale", response.headers["location"])

    def test_clear_history_removes_old_data(self) -> None:
        media = self.store.media_store
        assert media is not None
        saved = media.save_bytes(b"\x89PNG\r\n\x1a\n" + b"P" * 32)
        temp_image = media.root_dir / (".tmp-" + "a" * 32)
        temp_image.write_bytes(b"interrupted image write")
        unrelated = media.root_dir / "keep.txt"
        unrelated.write_bytes(b"outside managed image names")

        response = self._post_history_clear()

        self.assertIn("result=history-cleared", response.headers["location"])
        self.assertEqual(sum(self.store.history_table_counts().values()), 0)
        self.assertEqual(self.relay_store.snapshot_bytes(), b"")
        self.assertEqual(stat.S_IMODE(self.relay_store.log_path.stat().st_mode), 0o600)
        self.assertIsNone(self.relay_store.get_event(1))
        self.assertFalse(media.exists(saved.storage_name))
        self.assertCountEqual(media.root_dir.iterdir(), [unrelated])
        self.assertEqual(unrelated.read_bytes(), b"outside managed image names")

    def test_admin_one_click_backup_zip_contents_and_rbac(self) -> None:
        # Librarian forbidden
        lib_resp = self.client.request(
            "POST",
            "/dashboard/admin/history/backup",
            headers=self._librarian_headers(same_origin=True),
        )
        self.assertEqual(lib_resp.status_code, 403)

        # Cross-origin forbidden
        bad_headers = self._admin_headers(same_origin=True)
        bad_headers["origin"] = "https://evil.example"
        self.assertEqual(
            self.client.request("POST", "/dashboard/admin/history/backup", headers=bad_headers).status_code,
            403,
        )

        # Admin backup succeeds with valid zip containing sqlite, manifest, and relay log
        with self.store._conn as live:
            live.execute("INSERT INTO dashboard_sessions VALUES ('private-session-hash', 'admin', 'admin', 1, 4102444800, 1)")
            live.execute("INSERT INTO schema_meta VALUES ('private_key', 'private-meta-value')")
        resp = self.client.request(
            "POST",
            "/dashboard/admin/history/backup",
            headers=self._admin_headers(same_origin=True),
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers["content-type"], "application/zip")
        self.assertEqual(resp.headers["cache-control"], "no-store")
        self.assertIn("attachment; filename=\"wechat-support-backup-", resp.headers["content-disposition"])

        with zipfile.ZipFile(io.BytesIO(resp.content), "r") as zf:
            names = set(zf.namelist())
            self.assertEqual(names, {"support.sqlite", "backup-manifest.json", "relay-events.jsonl"})
            manifest = json.loads(zf.read("backup-manifest.json").decode("utf-8"))
            self.assertEqual(manifest["operator"], "admin")
            self.assertTrue(manifest["includes_relay_log"])
            self.assertFalse(manifest["includes_media"])
            self.assertEqual(manifest["media_file_count"], 0)
            self.assertGreater(manifest["history_total_rows"], 0)

            extracted_db = self.root / "restored.sqlite"
            snapshot = zf.read("support.sqlite")
            self.assertNotIn(b"private-session-hash", snapshot)
            self.assertNotIn(b"private-meta-value", snapshot)
            extracted_db.write_bytes(snapshot)
            conn = sqlite3.connect(str(extracted_db))
            try:
                tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                self.assertTrue({"dashboard_users", "dashboard_sessions"}.isdisjoint(tables))
                self.assertIn("announcements", tables)
                self.assertIsNotNone(conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone())
                fb_cnt = int(conn.execute("SELECT COUNT(*) FROM feedback_records").fetchone()[0])
            finally:
                conn.close()
            self.assertEqual(fb_cnt, 1)

        logs = self.store.query_system_logs(q="一键备份")["items"]
        self.assertTrue(any(item.event == "history.backed_up" for item in logs))

    @staticmethod
    def _multipart_body(
        fields: dict[str, str],
        file_field: tuple[str, str, bytes] | None = None,
    ) -> tuple[bytes, str]:
        boundary = "----WechatBackupTestBoundary7788"
        parts: list[bytes] = []
        for k, v in fields.items():
            parts.append(
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{k}"\r\n\r\n'
                f"{v}\r\n".encode("utf-8")
            )
        if file_field is not None:
            fname_key, filename, data = file_field
            parts.append(
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{fname_key}"; filename="{filename}"\r\n'
                "Content-Type: application/octet-stream\r\n\r\n".encode("utf-8")
                + data
                + b"\r\n"
            )
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))
        return b"".join(parts), f"multipart/form-data; boundary={boundary}"

    def test_history_maintenance_and_callback_use_one_storage_boundary(self) -> None:
        self.app.add_api_route("/relay/wechat", relay_receiver.receive_forwarded_wechat, methods=["POST"])
        headers = self._admin_headers(same_origin=True)
        backup = self.client.request("POST", "/dashboard/admin/history/backup", headers=headers)
        self.assertEqual(backup.status_code, 200)
        restore_body, restore_type = self._multipart_body(
            {"confirm": "yes"}, ("backup_file", "history.zip", backup.content)
        )
        clear_body = urlencode({"confirm": "yes", "confirm_phrase": CLEAR_HISTORY_CONFIRM_PHRASE}).encode()
        hook_names = {
            "backup": "snapshot_bytes", "clear": "stage_history_clear", "restore": "publish_history_restore",
        }
        record = self.relay_store.record_and_ingest
        retained = {"msg_id": "live-before-rollback", "msg_type": "text", "from_user": "live-reader"}

        for action in ("backup", "clear", "restore", "rollback"):
            with self.subTest(action=action):
                route = "restore" if action == "rollback" else action
                if action == "rollback":
                    record(self.pipeline, retained, client_ip="127.0.0.1")
                hook_name = hook_names[route]
                original = getattr(self.relay_store, hook_name)
                at_boundary = threading.Event()
                release_maintenance = threading.Event()
                callback_at_gate = threading.Event()
                payload = {"msg_id": f"during-{action}", "msg_type": "text", "from_user": "new-reader"}

                def pause_between_stores(*args: Any, **kwargs: Any) -> Any:
                    if at_boundary.is_set():
                        return original(*args, **kwargs)
                    if action == "backup":
                        snapshot = original(*args, **kwargs)
                    at_boundary.set()
                    self.assertTrue(release_maintenance.wait(5))
                    if action == "backup":
                        return snapshot
                    result = original(*args, **kwargs)
                    if action == "rollback":
                        raise OSError("interrupted after replacing the relay log")
                    return result

                def observe_callback(*args: Any, **kwargs: Any) -> Any:
                    # Let maintenance proceed once the callback either contends or has committed.
                    lock = self.relay_store._lock
                    if lock.acquire(blocking=False):
                        lock.release()
                    else:
                        callback_at_gate.set()
                    try:
                        return record(*args, **kwargs)
                    finally:
                        callback_at_gate.set()

                with (
                    patch.object(self.relay_store, hook_name, side_effect=pause_between_stores),
                    patch.object(self.relay_store, "record_and_ingest", side_effect=observe_callback),
                    patch.multiple(
                        relay_receiver, _INGEST_TOKEN="history-test-ingest", _DIRECT_ECHO_TEXT="",
                        _CLOUD_EXPECTED_SOURCE="", _CLOUD_EXPECTED_ENV="", _CLOUD_EXPECTED_APPID="",
                    ),
                    ThreadPoolExecutor(max_workers=2) as workers,
                ):
                    form_headers = {**headers, "content-type": restore_type} if route == "restore" else headers
                    body = {"backup": b"", "clear": clear_body, "restore": restore_body}[route]
                    maintenance = workers.submit(
                        self.client.request, "POST", f"/dashboard/admin/history/{route}",
                        headers=form_headers, body=body,
                    )
                    try:
                        self.assertTrue(at_boundary.wait(5))
                        callback = workers.submit(
                            self.client.request, "POST", "/relay/wechat", body=json.dumps(payload).encode(),
                            headers={"authorization": "Bearer history-test-ingest", "content-type": "application/json"},
                        )
                        self.assertTrue(callback_at_gate.wait(5))
                    finally:
                        release_maintenance.set()
                    response = maintenance.result(timeout=5)
                    accepted = callback.result(timeout=5)

                self.assertEqual(accepted.status_code, 200, accepted.text)
                self.assertTrue(json.loads(accepted.content)["accepted"])
                if action == "backup":
                    self.assertEqual(response.status_code, 200)
                    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
                        archived_db = self.root / "concurrent-backup.sqlite"
                        archived_db.write_bytes(archive.read("support.sqlite"))
                        archived_ids = {
                            json.loads(line)["msg_id"] for line in archive.read("relay-events.jsonl").splitlines()
                        }
                    with closing(sqlite3.connect(archived_db)) as conn:
                        self.assertIsNone(conn.execute(
                            "SELECT 1 FROM inbound_events WHERE msg_id = ?", (payload["msg_id"],)
                        ).fetchone())
                    self.assertNotIn(payload["msg_id"], archived_ids)
                else:
                    self.assertEqual(response.status_code, 303)
                    expected = {"clear": "cleared", "restore": "restored", "rollback": "restore-failed"}[action]
                    self.assertIn(f"result=history-{expected}", response.headers["location"])

                live_ids = {
                    json.loads(line)["msg_id"] for line in self.relay_store.log_path.read_bytes().splitlines()
                }
                self.assertIn(payload["msg_id"], live_ids)
                self.assertIsNotNone(self.store.find_inbound_message(payload))
                if action == "rollback":
                    self.assertIn(retained["msg_id"], live_ids)
                    self.assertIsNotNone(self.store.find_inbound_message(retained))

    def test_zip_restore_recovers_relay_logs_after_process_exit(self) -> None:
        archived = {
            "msg_id": "archived", "msg_type": "text", "from_user": "archived-reader",
            "content": "第一行\u2028第二行\u2029第三行\u0085结束",
        }
        archived_only = {**archived, "msg_id": "archived-log-only", "content": "only in relay"}
        live = {"msg_id": "live", "msg_type": "text", "from_user": "live-reader"}
        pending = {**live, "msg_id": "live-pending"}
        archive_root = self.root / "archive"
        archive_path = self.root / "history.zip"
        archive_relay = relay_receiver.RelayEventStore(archive_root / "relay.jsonl")
        archive_db = archive_root / "snapshot.sqlite"
        with SupportStore(archive_root / "support.sqlite") as source:
            archive_relay.record_and_ingest(SupportPipeline(source), archived, client_ip="127.0.0.1")
            archive_relay.record_event(archived_only, client_ip="127.0.0.1")
            source.export_sqlite_backup(archive_db)
        archived_log = archive_relay.log_path.read_bytes()
        with zipfile.ZipFile(archive_path, "w") as backup:
            backup.write(archive_db, "support.sqlite")
            backup.writestr("relay-events.jsonl", archived_log)

        for boundary in ("before_commit", "after_commit", "after_rename", "after_rollback_commit", "after_rollback_rename"):
            with self.subTest(boundary=boundary):
                root = self.root / boundary
                db_path = root / "support.sqlite"
                relay = relay_receiver.RelayEventStore(root / "relay.jsonl")
                with SupportStore(db_path) as store:
                    pipeline = SupportPipeline(store)
                    relay.record_and_ingest(pipeline, live, client_ip="127.0.0.1")
                    with patch.object(pipeline, "ingest_sync", side_effect=sqlite3.OperationalError("busy")):
                        with self.assertRaises(sqlite3.OperationalError):
                            relay.record_and_ingest(pipeline, pending, client_ip="127.0.0.1")
                live_log = relay.log_path.read_bytes()

                crashed = subprocess.run(
                    [sys.executable, "-c", """
import os
from pathlib import Path
import sqlite3
import sys
from fastapi import FastAPI
import relay_receiver
from support_backend import SupportPipeline, SupportStore
from support_backend.dashboard import create_dashboard_router
from tests.test_dashboard import _ASGIClient, _basic_auth
from tests.test_history_maintenance import HistoryMaintenanceRouteTests

root, archive, boundary = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
app = FastAPI()
app.include_router(create_dashboard_router(admin_password="admin-test-password",
                                           public_origin="https://dashboard.example"))
relay = relay_receiver.RelayEventStore(root / "relay.jsonl")
app.state.relay_store = relay
replace = os.replace
renames = 0

def intercept_rename(src, dst, *args, **kwargs):
    global renames
    replace(src, dst, *args, **kwargs)
    if Path(dst) != relay.log_path:
        return
    renames += 1
    if (renames == 1 and boundary == "after_rename") or (renames == 2 and boundary == "after_rollback_rename"):
        os._exit(76)

publish = relay.publish_history_restore

def intercept_publish(epoch):
    count = publish(epoch)
    if boundary in {"after_rollback_commit", "after_rollback_rename"}:
        raise OSError("restore interrupted after publication")
    return count

with SupportStore(root / "support.sqlite") as store:
    app.state.support_pipeline = SupportPipeline(store)
    restore = store.restore_from_sqlite
    commits = 0

    def intercept_restore(*args, **kwargs):
        global commits
        if boundary == "before_commit":
            def on_transaction(action, operation, *_):
                if action == sqlite3.SQLITE_TRANSACTION and operation == "COMMIT":
                    os._exit(76)
                return sqlite3.SQLITE_OK
            store._conn.set_authorizer(on_transaction)
        result = restore(*args, **kwargs)
        commits += 1
        if boundary == "after_commit" or (boundary == "after_rollback_commit" and commits == 2):
            os._exit(76)
        return result

    store.restore_from_sqlite = intercept_restore
    relay.publish_history_restore = intercept_publish
    os.replace = intercept_rename
    body, content_type = HistoryMaintenanceRouteTests._multipart_body(
        {"confirm": "yes"}, ("backup_file", "history.zip", archive.read_bytes())
    )
    response = _ASGIClient(app).request("POST", "/dashboard/admin/history/restore", headers={
        "authorization": _basic_auth("admin", "admin-test-password"),
        "origin": "https://dashboard.example", "sec-fetch-site": "same-origin",
        "content-type": content_type,
    }, body=body)
    raise AssertionError(response.headers)
""", str(root), str(archive_path), boundary],
                    capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(crashed.returncode, 76, crashed.stderr)
                restored_archive = boundary in {"after_commit", "after_rename"}
                expected_log = archived_log if restored_archive else live_log
                messages = (archived, archived_only) if restored_archive else (live, pending)
                expected_ids = ["archived"] if restored_archive else ["live", "live-pending"]
                epoch = 1 if restored_archive else (0 if boundary == "before_commit" else 2)

                async def check_restarts() -> None:
                    app = FastAPI()
                    for _ in range(2):
                        async with relay_receiver._lifespan(app):
                            pipeline = app.state.support_pipeline
                            relay_store = app.state.relay_store
                            self.assertEqual(pipeline.store.maintenance_epoch, epoch)
                            self.assertCountEqual([row["msg_id"] for row in pipeline.store.list_events()], expected_ids)
                            self.assertEqual(relay_store.log_path.read_bytes(), expected_log)
                            if restored_archive:
                                events = relay_store.recent_events()
                                self.assertEqual(
                                    [(event["msg_id"], event["content"]) for event in events],
                                    [("archived-log-only", "only in relay"), ("archived", archived["content"])],
                                )
                            for restore_stage in relay_store._history_restore_paths():
                                self.assertFalse(restore_stage.exists())
                            for seq, payload in enumerate(messages, 1):
                                duplicate, recovered_seq, result, _ = relay_store.record_and_ingest(
                                    pipeline, payload, client_ip="127.0.0.1",
                                )
                                self.assertEqual((duplicate, recovered_seq, result), (True, seq, None))
                            self.assertEqual(relay_store.log_path.read_bytes(), expected_log)

                with (
                    patch.multiple(
                        relay_receiver, _LOG_PATH=relay.log_path, _SUPPORT_DB_PATH_RAW=str(db_path),
                        _SUPPORT_CORPUS_DIR_RAW=str(root / "corpus-static"),
                        _SUPPORT_ARTICLES_DIR_RAW=str(root / "articles"),
                        _SUPPORT_MEDIA_DIR_RAW=str(root / "media"),
                        _SUPPORT_STAFF_FEEDBACK_MEDIA_DIR_RAW=str(root / "staff-media"),
                        _SUPPORT_INDEX_DIR_RAW=str(root / "index-static"),
                        _SUPPORT_TIER2_ENABLED=False, _SUPPORT_MONITOR_ENABLED=False,
                        _SUPPORT_AUTO_REPLY_ENABLED=False, _INGEST_TOKEN="history-test-ingest",
                    ),
                    patch.dict(os.environ, {"SUPPORT_SEED_ASSETS_DIR": str(root / "empty-seed")}),
                ):
                    asyncio.run(check_restarts())

    def test_partial_template_restore_preserves_local_seed_state(self) -> None:
        self._assert_partial_template_restore_seed_state(interrupted=False)

    def test_partial_template_restore_replay_preserves_local_seed_state(self) -> None:
        self._assert_partial_template_restore_seed_state(interrupted=True)

    def _assert_partial_template_restore_seed_state(self, *, interrupted: bool) -> None:
        from support_backend import assets_migration
        from support_backend.templates import render_template_markdown

        root = self.root / "runtime"
        db_path = root / "support.sqlite"
        static_corpus = root / "static-corpus"
        static_corpus.mkdir(parents=True)
        source_document = static_corpus / "0.retired.md"
        source_document.write_text("# 已删除的语料\n", encoding="utf-8")
        assets_migration.migrate_runtime_assets(runtime_root=root, static_corpus_dir=static_corpus, categories=("corpus",))
        retired_document = root / "corpus" / source_document.name
        retired_document.unlink()
        seed_path = root / ".seed-state.json"
        local_state = json.loads(seed_path.read_bytes())
        local_corpus = local_state["seeded_categories"]["corpus"]

        archive_db = self.root / "partial-assets-archive.sqlite"
        with SupportStore(self.root / "partial-assets-source.sqlite") as source:
            source.export_sqlite_backup(archive_db)
        greeting = "备份问候文案"
        template = render_template_markdown(
            template_id="greeting", title="问候", slot="greeting", required=True, enabled=True, body=greeting,
        )
        archived_template = {"seeded": True, "source": "archive"}
        backup_state = {
            "snapshot": "备份",
            "seeded_categories": {"templates": archived_template, "eval": {"seeded": True}},
        }
        expected_categories = {"templates": archived_template, "corpus": local_corpus}
        restored_at = "2000-01-01T00:00:00+08:00"
        app = FastAPI()
        app.include_router(create_dashboard_router(
            admin_password="admin-test-password", public_origin="https://dashboard.example",
        ))
        client = _ASGIClient(app)

        def restore(seed_text: str):
            archive = io.BytesIO()
            with zipfile.ZipFile(archive, "w") as backup:
                backup.write(archive_db, "support.sqlite")
                backup.writestr("assets/templates/greeting.md", template)
                backup.writestr("assets/.seed-state.json", seed_text)
                _write_asset_manifest(backup)
            body, content_type = self._multipart_body(
                {"confirm": "yes", "restore_assets": "yes"}, ("backup_file", "history.zip", archive.getvalue()),
            )
            return client.request("POST", "/dashboard/admin/history/restore", body=body, headers={
                **self._admin_headers(same_origin=True), "content-type": content_type,
            })

        async def check_restart() -> None:
            restarted = FastAPI()
            async with relay_receiver._lifespan(restarted):
                catalog = restarted.state.support_responder.get_template_catalog()
                self.assertEqual(catalog.get_reply("greeting"), greeting)
                self.assertFalse(retired_document.exists())
                state = json.loads(seed_path.read_bytes())
                self.assertEqual(state["snapshot"], backup_state["snapshot"])
                self.assertEqual(state["seeded_categories"]["corpus"], local_corpus)
                template_seed = state["seeded_categories"]["templates"]
                if interrupted:
                    self.assertIs(template_seed["seeded"], True)
                    self.assertEqual(template_seed["seeded_at"], restored_at)
                else:
                    self.assertEqual(template_seed, archived_template)
                self.assertNotIn("eval", state["seeded_categories"])

        with (
            patch.dict(os.environ, {"SUPPORT_SEED_ASSETS_DIR": str(root / "empty-seed")}, clear=True),
            patch.object(assets_migration, "_now_iso", return_value=restored_at) as clock,
        ):
            with SupportStore(db_path) as store:
                app.state.support_pipeline = SupportPipeline(store)
                if interrupted:
                    class Interrupted(BaseException):
                        pass

                    del backup_state["seeded_categories"]["templates"]
                    with (
                        patch.object(dashboard_module, "_write_validated_backup_assets", side_effect=Interrupted),
                        self.assertRaises(Interrupted),
                    ):
                        restore(json.dumps(backup_state))
                    self.assertEqual(store.maintenance_epoch, 1)
                    self.assertFalse((root / "templates" / "greeting.md").exists())
                    self.assertEqual(json.loads(seed_path.read_bytes()), local_state)
                    local_state["seeded_categories"]["corpus"] = {**local_corpus, "changed_after_interrupt": True}
                    seed_path.write_text(json.dumps(local_state), encoding="utf-8")
                    clock.return_value = "2000-01-02T00:00:00+08:00"
                else:
                    response = restore(json.dumps(backup_state))
                    self.assertIn("result=history-restored", response.headers["location"])
                    self.assertEqual(json.loads(seed_path.read_bytes()), {
                        **backup_state, "seeded_categories": expected_categories,
                    })
                    unchanged_text = "  " + json.dumps({
                        **backup_state, "seeded_categories": expected_categories,
                    }, ensure_ascii=False) + " \n"
                    response = restore(unchanged_text)
                    self.assertIn("result=history-restored", response.headers["location"])
                    self.assertEqual(seed_path.read_bytes(), unchanged_text.encode("utf-8"))

            with patch.multiple(
                relay_receiver, _LOG_PATH=root / "relay.jsonl", _SUPPORT_DB_PATH_RAW=str(db_path),
                _SUPPORT_CORPUS_DIR_RAW=str(static_corpus), _SUPPORT_ARTICLES_DIR_RAW=str(root / "articles"),
                _SUPPORT_MEDIA_DIR_RAW=str(root / "media"), _SUPPORT_STAFF_FEEDBACK_MEDIA_DIR_RAW=str(root / "staff-media"),
                _SUPPORT_INDEX_DIR_RAW=str(root / "index-static"), _SUPPORT_TIER2_ENABLED=False,
                _SUPPORT_MONITOR_ENABLED=False, _SUPPORT_AUTO_REPLY_ENABLED=False, _INGEST_TOKEN="history-test-ingest",
                _APP_ID="", _APP_SECRET="",
            ):
                asyncio.run(check_restart())

    def test_zip_restore_recovers_assets_after_process_exit(self) -> None:
        from support_backend.templates import render_template_markdown

        def template(template_id: str, body: str) -> str:
            return render_template_markdown(
                template_id=template_id, title=template_id,
                slot="greeting" if template_id == "greeting" else "custom",
                required=template_id == "greeting", enabled=True, body=body,
            )

        live_greeting, archived_greeting = "在线问候文案", "备份问候文案"
        archive_path = self.root / "asset-history.zip"
        archive_db = self.root / "asset-archive.sqlite"
        with SupportStore(self.root / "asset-source.sqlite") as source:
            SupportPipeline(source).ingest_sync(
                {"msg_id": "archived", "msg_type": "text", "from_user": "archived-reader"}, client_ip="127.0.0.1",
            )
            source.export_sqlite_backup(archive_db)
        with zipfile.ZipFile(archive_path, "w") as backup:
            backup.write(archive_db, "support.sqlite")
            backup.writestr("assets/templates/greeting.md", template("greeting", archived_greeting))
            backup.writestr("assets/templates/zz_archive.md", template("zz_archive", "备份新增模板"))
            backup.writestr("assets/.seed-state.json", '{"snapshot":"archive"}')
            _write_asset_manifest(backup)

        for boundary, use_archive in (
            ("before_commit", False), ("after_commit", True), ("mid_assets", True),
            ("mid_rollback", True), ("after_rollback_commit", False), ("after_failed_asset_undo", False),
        ):
            with self.subTest(boundary=boundary):
                root = self.root / boundary
                templates = root / "external" / "templates"
                templates.mkdir(parents=True)
                db_path = root / "support.sqlite"
                greeting = templates / "greeting.md"
                retired = templates / "retired.md"
                new_template = templates / "zz_archive.md"
                seed_state = root / ".seed-state.json"
                greeting.write_text(template("greeting", live_greeting), encoding="utf-8")
                retired.write_text(template("retired", "旧模板"), encoding="utf-8")
                seed_state.write_text('{"snapshot":"live","seeded_categories":{"templates":{"seeded":true}}}', encoding="utf-8")
                with SupportStore(db_path) as store:
                    SupportPipeline(store).ingest_sync(
                        {"msg_id": "live", "msg_type": "text", "from_user": "live-reader"}, client_ip="127.0.0.1",
                    )

                crashed = subprocess.run(
                    [sys.executable, "-c", """
import os
from pathlib import Path
import sqlite3
import sys
from fastapi import FastAPI
from support_backend import SupportPipeline, SupportStore
from support_backend.dashboard import create_dashboard_router
from tests.test_dashboard import _ASGIClient, _basic_auth
from tests.test_history_maintenance import HistoryMaintenanceRouteTests

root, archive, boundary = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
app = FastAPI()
app.include_router(create_dashboard_router(admin_password="admin-test-password",
                                           public_origin="https://dashboard.example"))
templates = root / "external" / "templates"
replace = os.replace
greeting_writes = 0

def intercept_rename(src, dst, *args, **kwargs):
    global greeting_writes
    is_greeting = Path(dst) == templates / "greeting.md"
    if is_greeting:
        greeting_writes += 1
        if boundary == "after_failed_asset_undo" and greeting_writes == 2:
            raise OSError("old asset could not be written back")
    replace(src, dst, *args, **kwargs)
    if is_greeting and (boundary == "mid_assets" or (boundary == "mid_rollback" and greeting_writes == 2)):
        os._exit(76)
    if Path(dst) == templates / "zz_archive.md" and boundary in {
        "mid_rollback", "after_rollback_commit", "after_failed_asset_undo",
    }:
        raise OSError("asset write failed")

with SupportStore(root / "support.sqlite") as store:
    app.state.support_pipeline = SupportPipeline(store)
    restore = store.restore_from_sqlite
    commits = 0

    def intercept_restore(*args, **kwargs):
        global commits
        if boundary == "before_commit":
            def on_transaction(action, operation, *_):
                if action == sqlite3.SQLITE_TRANSACTION and operation == "COMMIT":
                    os._exit(76)
                return sqlite3.SQLITE_OK
            store._conn.set_authorizer(on_transaction)
        result = restore(*args, **kwargs)
        commits += 1
        if boundary == "after_commit" or (boundary in {"after_rollback_commit", "after_failed_asset_undo"} and commits == 2):
            os._exit(76)
        return result

    store.restore_from_sqlite = intercept_restore
    os.environ["SUPPORT_TEMPLATES_DIR"] = str(templates)
    os.replace = intercept_rename
    body, content_type = HistoryMaintenanceRouteTests._multipart_body(
        {"confirm": "yes", "restore_assets": "yes"}, ("backup_file", "history.zip", archive.read_bytes())
    )
    response = _ASGIClient(app).request("POST", "/dashboard/admin/history/restore", headers={
        "authorization": _basic_auth("admin", "admin-test-password"),
        "origin": "https://dashboard.example", "sec-fetch-site": "same-origin",
        "content-type": content_type,
    }, body=body)
    raise AssertionError(response.headers)
""", str(root), str(archive_path), boundary], capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(crashed.returncode, 76, crashed.stderr)

                async def check_restarts() -> None:
                    app = FastAPI()
                    if boundary == "mid_assets":
                        class Interrupted(BaseException):
                            pass

                        replace = os.replace

                        def interrupt_recovery(src, dst, *args, **kwargs):
                            replace(src, dst, *args, **kwargs)
                            if Path(dst) == greeting:
                                raise Interrupted

                        with patch.object(os, "replace", interrupt_recovery), self.assertRaises(Interrupted):
                            async with relay_receiver._lifespan(app):
                                self.fail("startup loaded assets before recovery completed")

                    expected_greeting = archived_greeting if use_archive else live_greeting
                    for attempt in range(2):
                        async with relay_receiver._lifespan(app):
                            rows = app.state.support_pipeline.store.list_events()
                            self.assertEqual([row["msg_id"] for row in rows], ["archived" if use_archive else "live"])
                            catalog = app.state.support_responder.get_template_catalog()
                            self.assertEqual(catalog.get_reply("greeting"), expected_greeting)
                            self.assertEqual(new_template.is_file(), use_archive)
                            self.assertEqual(retired.is_file(), not use_archive)
                            self.assertEqual(json.loads(seed_state.read_bytes())["snapshot"], "archive" if use_archive else "live")
                        if attempt == 0:
                            expected_greeting = "重启后修改的问候文案"
                            greeting.write_text(template("greeting", expected_greeting), encoding="utf-8")

                with (
                    patch.multiple(
                        relay_receiver, _LOG_PATH=root / "relay.jsonl", _SUPPORT_DB_PATH_RAW=str(db_path),
                        _SUPPORT_CORPUS_DIR_RAW=str(root / "corpus-static"),
                        _SUPPORT_ARTICLES_DIR_RAW=str(root / "articles"),
                        _SUPPORT_MEDIA_DIR_RAW=str(root / "media"),
                        _SUPPORT_STAFF_FEEDBACK_MEDIA_DIR_RAW=str(root / "staff-media"),
                        _SUPPORT_INDEX_DIR_RAW=str(root / "index-static"),
                        _SUPPORT_TIER2_ENABLED=False, _SUPPORT_MONITOR_ENABLED=False,
                        _SUPPORT_AUTO_REPLY_ENABLED=False, _INGEST_TOKEN="history-test-ingest",
                    ),
                    patch.dict(os.environ, {
                        "SUPPORT_TEMPLATES_DIR": str(templates),
                        "SUPPORT_SEED_ASSETS_DIR": str(root / "empty-seed"),
                    }),
                ):
                    asyncio.run(check_restarts())

    def test_sqlite_restore_leaves_relay_history_unchanged(self) -> None:
        backup = self.root / "history.sqlite"
        archived = {"msg_id": "sqlite-archived", "msg_type": "text", "from_user": "archived-reader"}
        with SupportStore(self.root / "sqlite-source" / "support.sqlite") as store:
            SupportPipeline(store).ingest_sync(archived, client_ip="127.0.0.1")
            store.export_sqlite_backup(backup)
        live = self.relay_store.log_path.read_bytes()
        body, content_type = self._multipart_body({"confirm": "yes"}, ("backup_file", backup.name, backup.read_bytes()))
        headers = {**self._admin_headers(same_origin=True), "content-type": content_type}
        response = self.client.request("POST", "/dashboard/admin/history/restore", body=body, headers=headers)
        self.assertIn("result=history-restored", response.headers["location"])
        self.assertEqual([row["msg_id"] for row in self.store.list_events()], ["sqlite-archived"])
        duplicate, seq, result, _ = self.relay_store.record_and_ingest(
            self.pipeline, {"msg_id": "relay-1"}, client_ip="127.0.0.1",
        )
        self.assertEqual((duplicate, seq, result), (True, 1, None))
        self.assertEqual(self.relay_store.log_path.read_bytes(), live)

    def test_admin_restore_from_backup_zip_and_sqlite_rbac_csrf_and_validation(self) -> None:
        before_counts = self.store.history_table_counts()
        content = "第一行\u2028第二行\u2029第三行\u0085结束"
        self.relay_store.clear_all()
        self.relay_store.record_event({"msg_id": "relay-2", "content": content}, client_ip="127.0.0.1")
        # 1) Create a real backup ZIP via the backup endpoint
        backup_resp = self.client.request(
            "POST",
            "/dashboard/admin/history/backup",
            headers=self._admin_headers(same_origin=True),
        )
        self.assertEqual(backup_resp.status_code, 200)
        backup_zip = backup_resp.content

        body_ok, ctype_ok = self._multipart_body(
            {"confirm": "yes"},
            ("backup_file", "wechat-support-backup.zip", backup_zip),
        )

        # Librarian forbidden (403)
        lib_headers = self._librarian_headers(same_origin=True)
        lib_headers["content-type"] = ctype_ok
        self.assertEqual(
            self.client.request("POST", "/dashboard/admin/history/restore", body=body_ok, headers=lib_headers).status_code,
            403,
        )

        # Cross-origin forbidden (403)
        bad_origin = self._admin_headers(same_origin=True)
        bad_origin["origin"] = "https://evil.example"
        bad_origin["content-type"] = ctype_ok
        self.assertEqual(
            self.client.request("POST", "/dashboard/admin/history/restore", body=body_ok, headers=bad_origin).status_code,
            403,
        )

        # Missing confirm checkbox rejected
        body_no_chk, ctype_no_chk = self._multipart_body(
            {},
            ("backup_file", "wechat-support-backup.zip", backup_zip),
        )
        h_no_chk = self._admin_headers(same_origin=True)
        h_no_chk["content-type"] = ctype_no_chk
        r_no_chk = self.client.request("POST", "/dashboard/admin/history/restore", body=body_no_chk, headers=h_no_chk)
        self.assertEqual(r_no_chk.status_code, 303)
        self.assertIn("result=history-restore-invalid", r_no_chk.headers["location"])

        # Corrupt ZIP / path traversal ZIP rejected cleanly without touching DB
        bad_zip_buf = io.BytesIO()
        with zipfile.ZipFile(bad_zip_buf, "w") as zf:
            zf.writestr("../escape.sqlite", b"SQLite format 3\x00bad")
        body_trav, ctype_trav = self._multipart_body(
            {"confirm": "yes"},
            ("backup_file", "evil.zip", bad_zip_buf.getvalue()),
        )
        h_trav = self._admin_headers(same_origin=True)
        h_trav["content-type"] = ctype_trav
        r_trav = self.client.request("POST", "/dashboard/admin/history/restore", body=body_trav, headers=h_trav)
        self.assertEqual(r_trav.status_code, 303)
        self.assertIn("result=history-restore-corrupt", r_trav.headers["location"])
        self.assertEqual(self.store.history_table_counts(), before_counts)

        # Clear all operational history & relay log first
        self.store.clear_operational_history()
        self.relay_store.clear_all()
        self.assertEqual(sum(self.store.history_table_counts().values()), 0)
        self.assertEqual(self.relay_store.recent_events(), [])

        # 2) Restore from the exported ZIP -> full operational history + relay log recovered!
        h_ok = self._admin_headers(same_origin=True)
        h_ok["content-type"] = ctype_ok
        r_ok = self.client.request("POST", "/dashboard/admin/history/restore", body=body_ok, headers=h_ok)
        self.assertEqual(r_ok.status_code, 303)
        loc = r_ok.headers["location"]
        self.assertIn("result=history-restored", loc)
        self.assertIn("relay=1", loc)
        self.assertEqual(self.store.history_table_counts(), before_counts)
        self.assertEqual([event["content"] for event in self.relay_store.recent_events()], [content])

        page = self.client.request("GET", loc, headers=self._admin_headers())
        self.assertEqual(page.status_code, 200)
        self.assertIn("已从备份成功导入历史数据", page.text)

        restore_logs = self.store.query_system_logs(q="导入备份恢复历史数据")["items"]
        self.assertTrue(any(item.event == "history.restored" for item in restore_logs))

        # 3) Standalone .sqlite file restore also works
        with zipfile.ZipFile(io.BytesIO(backup_zip), "r") as zf:
            raw_sqlite = zf.read("support.sqlite")
        self.store.clear_operational_history()
        body_sql, ctype_sql = self._multipart_body(
            {"confirm": "yes"},
            ("backup_file", "support.sqlite", raw_sqlite),
        )
        h_sql = self._admin_headers(same_origin=True)
        h_sql["content-type"] = ctype_sql
        r_sql = self.client.request("POST", "/dashboard/admin/history/restore", body=body_sql, headers=h_sql)
        self.assertEqual(r_sql.status_code, 303)
        self.assertIn("result=history-restored", r_sql.headers["location"])
        self.assertEqual(self.store.history_table_counts(), before_counts)

    def test_admin_restore_quoted_boundary_rfc2231_filename_and_truncated_multipart_rejected(
        self,
    ) -> None:
        before_counts = self.store.history_table_counts()
        backup_resp = self.client.request(
            "POST",
            "/dashboard/admin/history/backup",
            headers=self._admin_headers(same_origin=True),
        )
        self.assertEqual(backup_resp.status_code, 200)
        backup_zip = backup_resp.content

        boundary = "---Backup;Quoted=Boundary88"
        rfc2231_zip_name = quote("历史备份 2026.zip", safe="")
        quoted_body = (
            f"--{boundary}\r\n".encode("ascii")
            + b'Content-Disposition: form-data; name="confirm"\r\n\r\n'
            + b"yes\r\n"
            + f"--{boundary}\r\n".encode("ascii")
            + f"Content-Disposition: form-data; name=\"backup_file\"; filename*=UTF-8''{rfc2231_zip_name}\r\n".encode("ascii")
            + b"Content-Type: application/zip\r\n\r\n"
            + backup_zip
            + b"\r\n"
            + f"--{boundary}--\r\n".encode("ascii")
        )
        quoted_ct = f'multipart/form-data; boundary="{boundary}"'

        self.store.clear_operational_history()
        self.assertEqual(sum(self.store.history_table_counts().values()), 0)

        h_ok = self._admin_headers(same_origin=True)
        h_ok["content-type"] = quoted_ct
        r_ok = self.client.request(
            "POST",
            "/dashboard/admin/history/restore",
            body=quoted_body,
            headers=h_ok,
        )
        self.assertEqual(r_ok.status_code, 303)
        self.assertIn("result=history-restored", r_ok.headers["location"])
        self.assertEqual(self.store.history_table_counts(), before_counts)

        # Truncated multipart upload (missing closing --boundary--) rejected with 400 without mutating DB
        truncated_body = quoted_body.rsplit(f"\r\n--{boundary}--".encode("ascii"), 1)[0] + b"\r\n"
        r_trunc = self.client.request(
            "POST",
            "/dashboard/admin/history/restore",
            body=truncated_body,
            headers=h_ok,
        )
        self.assertEqual(r_trunc.status_code, 400)
        self.assertEqual(self.store.history_table_counts(), before_counts)

    def test_backup_rejects_relay_log_exceeding_uncompressed_import_limit(self) -> None:
        with patch.object(dashboard_backup, "MAX_BACKUP_RELAY_BYTES", 1):
            response = self.client.request(
                "POST", "/dashboard/admin/history/backup", headers=self._admin_headers(same_origin=True)
            )
        self.assertEqual(response.status_code, 413)
        self.assertNotIn("content-disposition", response.headers)

    def test_media_backup_counts_missing_files_and_never_bundles_a_new_generation(self) -> None:
        media = self.store.media_store
        assert media is not None
        # The seeded attachment has a ready row but no file on disk.
        (storage_name,) = self.store.list_retained_media_storage_names()
        write = zipfile.ZipFile.write

        def clear_after_snapshot(archive, *args, **kwargs):
            write(archive, *args, **kwargs)
            self.store.clear_operational_history()
            media.save_bytes(b"\x89PNG\r\n\x1a\n" + b"N" * 32, storage_name=storage_name)

        for mode in ("missing", "cleared"):
            with self.subTest(mode=mode), patch.object(
                zipfile.ZipFile, "write", clear_after_snapshot if mode == "cleared" else write,
            ):
                response = self.client.request(
                    "POST", "/dashboard/admin/history/backup", body=b"include_media=yes",
                    headers=self._admin_headers(same_origin=True),
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["x-backup-media-truncated"], "1")
                with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
                    self.assertNotIn(f"media/{storage_name}", archive.namelist())
                    manifest = json.loads(archive.read("backup-manifest.json"))
                    self.assertEqual(manifest["history_table_counts"]["media_attachments"], 1)
                    self.assertEqual(manifest["media_omitted_count"], 1)

    def test_backup_with_media_enforces_restore_upload_ceiling_and_roundtrips(self) -> None:
        assert self.store.media_store is not None
        self.assertLessEqual(
            dashboard_backup._MAX_BACKUP_MEDIA_TOTAL_BYTES,
            dashboard_backup.MAX_BACKUP_UPLOAD_BYTES,
        )

        case = self.store.create_staff_case(
            account_id="official-acct", reader_id="openid-media-cap", summary="图片转派测试"
        )
        for department in ("circulation", "technology"):
            self.store.create_dashboard_user(
                username=department, password="media-test-password", department=department,
                permissions=[PERM_VIEW_WORKBENCH],
            )

        # Save three distinct ~24 KiB PNG files and register ready attachment rows
        att_ids: list[tuple[int, str, bytes]] = []
        for idx in range(3):
            raw_png = b"\x89PNG\r\n\x1a\n" + bytes([65 + idx]) * (24 * 1024 - 8)
            stored = self.store.media_store.save_bytes(raw_png)
            att_id = self.store.create_outbound_image_attachment(
                account_id="official-acct",
                reader_id="openid-media-cap",
                case_id=case.case_id,
                mime_type=stored.mime_type,
                byte_size=stored.byte_size,
                storage_name=stored.storage_name,
                sha256=stored.sha256,
                fetch_status="ready",
            )
            att_ids.append((att_id, stored.storage_name, raw_png))

        self.store.transfer_staff_case(
            case.case_id, expected_department="circulation", target_department="technology", actor="circulation"
        )

        # Tight upload ceiling where 2 images + SQLite + relay fit, but all 3 (~72 KiB) exceed the cap
        tight_limit = 80 * 1024
        with patch.object(dashboard_backup, "MAX_BACKUP_UPLOAD_BYTES", tight_limit):
            backup_resp = self.client.request(
                "POST",
                "/dashboard/admin/history/backup",
                body=urlencode({"include_media": "yes"}).encode("utf-8"),
                headers=self._admin_headers(same_origin=True),
            )
            self.assertEqual(backup_resp.status_code, 200)
            zip_bytes = backup_resp.content
            self.assertLessEqual(
                len(zip_bytes),
                tight_limit - dashboard_backup._BACKUP_MULTIPART_HEADROOM_BYTES,
            )

            with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
                manifest = json.loads(zf.read("backup-manifest.json").decode("utf-8"))
                bundled_media = {
                    name.split("/", 1)[1]
                    for name in zf.namelist()
                    if name.startswith("media/")
                }

            self.assertTrue(manifest["includes_media"])
            self.assertEqual(manifest["media_file_count"], len(bundled_media))
            self.assertGreaterEqual(manifest["media_file_count"], 1)
            self.assertLess(manifest["media_file_count"], 3)
            self.assertTrue(manifest["media_truncated"])
            # One seeded file is missing, in addition to the files over budget.
            self.assertEqual(manifest["media_omitted_count"], 1 + len(att_ids) - len(bundled_media))
            self.assertEqual(
                backup_resp.headers["x-backup-media-truncated"],
                str(manifest["media_omitted_count"]),
            )

            # Clear state, then verify the exported ZIP round-trips through restore under the exact same limit
            self.store.clear_operational_history()
            body, ctype = self._multipart_body(
                {"confirm": "yes"},
                ("backup_file", "partial-media-backup.zip", zip_bytes),
            )
            self.assertLessEqual(len(body), tight_limit)
            h_restore = self._admin_headers(same_origin=True)
            h_restore["content-type"] = ctype
            restore_resp = self.client.request(
                "POST",
                "/dashboard/admin/history/restore",
                body=body,
                headers=h_restore,
            )

        self.assertEqual(restore_resp.status_code, 303)
        loc = restore_resp.headers["location"]
        self.assertIn("result=history-restored", loc)
        self.assertIn(f"media={len(bundled_media)}", loc)

        # Included images stay ready and serve HTTP 200; omitted images transition cleanly to expired
        for att_id, storage_name, raw_png in att_ids:
            att = self.store.get_media_attachment(att_id)
            assert att is not None
            media_resp = self.client.request(
                "GET",
                f"/dashboard/media/{att_id}",
                headers={"authorization": _basic_auth("technology", "media-test-password")},
            )
            if storage_name in bundled_media:
                previous_owner = self.client.request(
                    "GET",
                    f"/dashboard/media/{att_id}",
                    headers={"authorization": _basic_auth("circulation", "media-test-password")},
                )
                self.assertEqual(previous_owner.status_code, 404)
                self.assertEqual(att["fetch_status"], "ready")
                self.assertEqual(att["storage_name"], storage_name)
                self.assertEqual(media_resp.status_code, 200)
                self.assertEqual(media_resp.content, raw_png)
            else:
                self.assertEqual(att["fetch_status"], "expired")
                self.assertEqual(att["storage_name"], "")
                self.assertEqual(att["fetch_error"], "not_in_backup")
                self.assertEqual(media_resp.status_code, 404)

    def test_restore_db_only_backup_reconciles_ready_media_to_unavailable_placeholder(self) -> None:
        assert self.store.media_store is not None
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
        stored = self.store.media_store.save_bytes(png_bytes)
        inb = self.store.ingest_event(
            {
                "to_user": "official-acct",
                "from_user": "openid-dbonly-img",
                "msg_type": "image",
                "msg_id": "msg-img-dbonly-1",
                "content": "[图片消息]",
                "media_id": "wx-media-dbonly-1",
            },
            FilterDecision(category="question", reason="normal", normalized_text=""),
        )
        assert inb.pending_media_attachment_id is not None
        att_id = inb.pending_media_attachment_id
        self.store.update_media_attachment_fetched(
            att_id,
            status="ready",
            mime_type=stored.mime_type,
            byte_size=stored.byte_size,
            storage_name=stored.storage_name,
            sha256=stored.sha256,
        )

        # Before backup/restore: media serves 200 and history reports ready
        pre_media = self.client.request("GET", f"/dashboard/media/{att_id}", headers=self._librarian_headers())
        self.assertEqual(pre_media.status_code, 200)
        pre_hist = self.client.request(
            "GET",
            f"/dashboard/librarian/inbox/{inb.seq}/history",
            headers=self._librarian_headers(),
        )
        self.assertEqual(pre_hist.status_code, 200)
        pre_items = json.loads(pre_hist.text)["items"]
        self.assertTrue(any(it.get("attachment", {}).get("fetch_status") == "ready" for it in pre_items))

        # Default DB-only backup omits media files
        backup_resp = self.client.request(
            "POST",
            "/dashboard/admin/history/backup",
            headers=self._admin_headers(same_origin=True),
        )
        self.assertEqual(backup_resp.status_code, 200)
        self.assertEqual(backup_resp.headers["x-backup-media-truncated"], "0")

        # Restore default DB-only backup -> wipes disk media and reconciles ready rows to expired
        body, ctype = self._multipart_body(
            {"confirm": "yes"},
            ("backup_file", "db-only-backup.zip", backup_resp.content),
        )
        h_restore = self._admin_headers(same_origin=True)
        h_restore["content-type"] = ctype
        restore_resp = self.client.request(
            "POST",
            "/dashboard/admin/history/restore",
            body=body,
            headers=h_restore,
        )
        self.assertEqual(restore_resp.status_code, 303)
        self.assertIn("result=history-restored", restore_resp.headers["location"])
        self.assertEqual(self.store.media_store.list_existing_files(), [])

        # Restored attachment row must no longer be 'ready'
        att_after = self.store.get_media_attachment(att_id)
        assert att_after is not None
        self.assertEqual(att_after["fetch_status"], "expired")
        self.assertEqual(att_after["storage_name"], "")
        self.assertEqual(att_after["fetch_error"], "not_in_backup")

        # Media endpoint returns 404, history JSON reports 'expired', and workbench renders unavailable placeholder (no broken img)
        post_media = self.client.request("GET", f"/dashboard/media/{att_id}", headers=self._librarian_headers())
        self.assertEqual(post_media.status_code, 404)
        post_hist = self.client.request(
            "GET",
            f"/dashboard/librarian/inbox/{inb.seq}/history",
            headers=self._librarian_headers(),
        )
        self.assertEqual(post_hist.status_code, 200)
        post_items = json.loads(post_hist.text)["items"]
        self.assertTrue(any(it.get("attachment", {}).get("fetch_status") == "expired" for it in post_items))

        workbench = self.client.request(
            "GET",
            "/dashboard/librarian?view=inbox",
            headers=self._librarian_headers(),
        )
        self.assertEqual(workbench.status_code, 200)
        self.assertNotIn(f'src="/dashboard/media/{att_id}"', workbench.text)
        self.assertIn("图片暂不可查看", workbench.text)

    def test_admin_restore_route_neutralizes_pending_backup_attachments_and_syncs_atomically(self) -> None:
        assert self.store.media_store is not None
        pending_inb = self.store.ingest_event(
            {
                "to_user": "official-acct",
                "from_user": "openid-route-pending",
                "msg_type": "image",
                "msg_id": "msg-route-pending-1",
                "media_id": "wx-route-pending-1",
            },
            FilterDecision(category="unsupported", reason="image_message", normalized_text=""),
        )
        assert pending_inb.pending_media_attachment_id is not None
        pending_id = pending_inb.pending_media_attachment_id

        backup_resp = self.client.request(
            "POST",
            "/dashboard/admin/history/backup",
            headers=self._admin_headers(same_origin=True),
        )
        self.assertEqual(backup_resp.status_code, 200)

        body, ctype = self._multipart_body(
            {"confirm": "yes"},
            ("backup_file", "pending-backup.zip", backup_resp.content),
        )
        h_restore = self._admin_headers(same_origin=True)
        h_restore["content-type"] = ctype
        restore_resp = self.client.request(
            "POST",
            "/dashboard/admin/history/restore",
            body=body,
            headers=h_restore,
        )
        self.assertEqual(restore_resp.status_code, 303)
        self.assertIn("result=history-restored", restore_resp.headers["location"])

        att = self.store.get_media_attachment(pending_id)
        assert att is not None
        self.assertEqual(att["fetch_status"], "expired")
        self.assertEqual(att["storage_name"], "")
        self.assertEqual(att["fetch_error"], "not_in_backup")

    def test_feedback_export_markdown_and_csv_sanitized_full_count_and_rbac(self) -> None:
        # Seed 24 additional feedbacks (total 25 > 20 dashboard display cap) including formula payload
        for idx in range(24):
            text = "=CMD|'/C calc'!A0" if idx == 0 else f"第 {idx + 1} 条馆舍建议"
            self.store.ingest_event(
                {
                    "to_user": "official-acct",
                    "from_user": f"openid-hidden-fb-{idx}",
                    "msg_type": "text",
                    "msg_id": f"msg-fb-extra-{idx}",
                    "content": text,
                },
                FilterDecision(category="feedback", reason="suggestion", normalized_text=text),
            )

        # User without view_workbench permission is rejected (403)
        self.store.create_dashboard_user(
            username="no_wb_user",
            password="pass-no-wb-123",
            role="librarian",
            permissions=[PERM_CLOSE_CASE],
        )
        no_wb_resp = self.client.request(
            "GET",
            "/dashboard/feedback/export?format=md",
            headers={"authorization": _basic_auth("no_wb_user", "pass-no-wb-123")},
        )
        self.assertEqual(no_wb_resp.status_code, 403)

        # Cross-site fetch rejected
        cross = self.client.request(
            "GET",
            "/dashboard/feedback/export?format=md",
            headers={**self._librarian_headers(), "sec-fetch-site": "cross-site"},
        )
        self.assertEqual(cross.status_code, 403)

        # Invalid format rejected
        bad_fmt = self.client.request(
            "GET",
            "/dashboard/feedback/export?format=docx",
            headers=self._librarian_headers(),
        )
        self.assertEqual(bad_fmt.status_code, 400)

        # Markdown export by librarian returns all 25 feedbacks, zero OpenIDs
        md_resp = self.client.request(
            "GET",
            "/dashboard/feedback/export?format=md",
            headers=self._librarian_headers(),
        )
        self.assertEqual(md_resp.status_code, 200)
        self.assertIn("text/markdown", md_resp.headers["content-type"])
        self.assertEqual(md_resp.headers["cache-control"], "no-store")
        self.assertEqual(md_resp.headers["x-export-count"], "25")
        self.assertIn('attachment; filename="library-feedback-', md_resp.headers["content-disposition"])
        self.assertIn("# 图书馆智能客服 · 读者意见反馈文档", md_resp.text)
        self.assertIn("> 建议增加东海岸馆自习区插座", md_resp.text)
        self.assertIn("> 另外空调温度偏低", md_resp.text)
        self.assertIn("第 24 条馆舍建议", md_resp.text)
        self.assertNotIn("openid-secret-reader", md_resp.text)
        self.assertNotIn("openid-hidden-fb", md_resp.text)
        self.assertNotIn("official-acct", md_resp.text)

        # CSV export includes UTF-8 BOM, sanitizes spreadsheet formulas, zero OpenIDs
        csv_resp = self.client.request(
            "GET",
            "/dashboard/feedback/export?format=csv",
            headers=self._admin_headers(),
        )
        self.assertEqual(csv_resp.status_code, 200)
        self.assertIn("text/csv", csv_resp.headers["content-type"])
        self.assertTrue(csv_resp.content.startswith(b"\xef\xbb\xbf"))
        csv_text = csv_resp.content.decode("utf-8-sig")
        self.assertIn("反馈编号,提交时间(UTC+8),状态,反馈内容,馆员备注", csv_text)
        self.assertIn("'=CMD|'/C calc'!A0", csv_text)
        self.assertNotIn("openid-hidden-fb", csv_text)

        # Librarian workbench renders feedback export links and full total chip
        lib_page = self.client.request("GET", "/dashboard/librarian", headers=self._librarian_headers())
        self.assertEqual(lib_page.status_code, 200)
        self.assertIn("/dashboard/feedback/export?format=md", lib_page.text)
        self.assertIn("/dashboard/feedback/export?format=csv", lib_page.text)
        self.assertIn(f"每次最多导出最新 {dashboard_module.DEFAULT_FEEDBACK_EXPORT_LIMIT} 条", lib_page.text)
        self.assertIn("反馈正文和馆员备注可能含个人信息，分享前请人工核对", lib_page.text)
        self.assertIn("只省略单独存储的读者标识和账号标识", lib_page.text)
        self.assertIn("近期 20 / 共 25 条", lib_page.text)

        export_logs = self.store.query_system_logs(q="意见反馈文档")["items"]
        self.assertTrue(any(item.event == "feedback.exported" for item in export_logs))

    def test_feedback_export_distinguishes_exact_limit_from_truncation(self) -> None:
        content = "合成反馈：请联系 TEST-READER\n此处保留换行"
        note = "合成馆员备注，包含 TEST-NOTE"
        with closing(sqlite3.connect(self.root / "support.sqlite")) as conn, conn:
            conn.executemany(
                """INSERT INTO feedback_records
                    (feedback_id, account_id, reader_id, created_at_epoch, created_at_utc, content, staff_note)
                    VALUES (?, 'hidden-export-account', 'hidden-export-reader', 0, '1970-01-01', ?, ?)""",
                ((i, content, note) for i in range(2, 10_002)),
            )
            conn.execute("DELETE FROM feedback_records WHERE feedback_id = 10001")

        for total in (10_000, 10_001):
            truncated = total > 10_000
            if truncated:
                with closing(sqlite3.connect(self.root / "support.sqlite")) as conn, conn:
                    conn.execute(
                        """INSERT INTO feedback_records
                            (feedback_id, account_id, reader_id, created_at_epoch, created_at_utc, content, staff_note)
                            SELECT 10001, account_id, reader_id, created_at_epoch, created_at_utc, content, staff_note
                            FROM feedback_records WHERE feedback_id = 10000"""
                    )
            for fmt in ("csv", "md"):
                with self.subTest(total=total, fmt=fmt):
                    resp = self.client.request(
                        "GET", f"/dashboard/feedback/export?format={fmt}", headers=self._admin_headers(),
                    )
                    self.assertEqual(resp.status_code, 200)
                    self.assertEqual(resp.headers["x-export-count"], "10000")
                    self.assertEqual(resp.headers["x-export-truncated"], str(truncated).lower())
                    self.assertNotIn("hidden-export-", resp.text)
                    if fmt == "csv":
                        disposition = unquote(resp.headers["content-disposition"])
                        if truncated:
                            self.assertIn("-truncated-latest-10000.csv", disposition)
                            self.assertIn("filename*=UTF-8''已截断-仅最新10000条-", disposition)
                        else:
                            self.assertNotIn("truncated", disposition)
                            self.assertNotIn("已截断", disposition)
                        rows = csv.reader(io.StringIO(resp.content.decode("utf-8-sig"), newline=""))
                        self.assertEqual(next(rows), ["反馈编号", "提交时间(UTC+8)", "状态", "反馈内容", "馆员备注"])
                        newest = next(rows)
                        self.assertEqual(newest, [str(total), "1970-01-01 08:00:00", "已记录", content, note])
                        self.assertEqual([row[0] for row in rows if len(row) == 5],
                                         [str(i) for i in range(total - 1, total - 10_000, -1)])
                    else:
                        self.assertEqual(resp.text.count("\n## "), 10_000)
                        self.assertIn(f"## 1. 反馈 #{total}（", resp.text)
                        self.assertIn(f"## 10000. 反馈 #{total - 9_999}（", resp.text)
                        self.assertIn("只省略单独存储的读者标识和账号标识", resp.text)
                        self.assertIn("反馈正文和馆员备注可能含个人信息，分享前请人工核对", resp.text)
                        self.assertIn("> 合成反馈：请联系 TEST-READER\n> 此处保留换行", resp.text)
                        self.assertIn(f"- **馆员备注**：{note}", resp.text)
                        warning = (
                            "**导出已截断**：超出每次 10000 条上限，"
                            "仅导出最新 10000 条，更早的记录未导出。"
                        )
                        if truncated:
                            self.assertIn(warning, resp.text.partition("\n## ")[0])
                        else:
                            self.assertNotIn("导出已截断", resp.text)

    def test_admin_inline_script_phrase_unlock_logic_and_csp(self) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node not available")
        # Verify CSP header embeds exact SHA-256 of _ADMIN_ALLOWLIST_SCRIPT
        resp = self.client.request("GET", "/dashboard/admin", headers=self._admin_headers())
        self.assertIn(f"'sha256-{dashboard_module._ADMIN_SCRIPT_SHA256}'", resp.headers["content-security-policy"])

        harness = f"""
const fs = require('fs');
const src = fs.readFileSync(0, 'utf8');
function mkInput(attrs) {{
  const listeners = {{}};
  return {{
    checked: false,
    value: '',
    disabled: true,
    textContent: '',
    classList: {{ map: {{}}, toggle(k, v) {{ this.map[k] = Boolean(v); }} }},
    getAttribute(k) {{ return attrs[k] || null; }},
    addEventListener(ev, fn) {{ (listeners[ev] = listeners[ev] || []).push(fn); }},
    fire(ev) {{ (listeners[ev] || []).forEach((fn) => fn()); }},
  }};
}}
const expected = {json.dumps(CLEAR_HISTORY_CONFIRM_PHRASE, ensure_ascii=False)};
const chk = mkInput({{}});
const phrase = mkInput({{ 'data-expected': expected }});
const submit = mkInput({{}});
const hint = mkInput({{}});
const byId = {{
  'history-clear-check': chk,
  'history-clear-phrase': phrase,
  'history-clear-submit': submit,
  'history-clear-hint': hint,
}};
global.document = {{
  getElementById(id) {{ return byId[id] || null; }},
  querySelectorAll() {{ return []; }},
}};
eval(src);
const states = [];
states.push({{ step: 'init', disabled: submit.disabled, ready: !!hint.classList.map['is-ready'] }});
chk.checked = true; chk.fire('change');
states.push({{ step: 'checked_only', disabled: submit.disabled, ready: !!hint.classList.map['is-ready'] }});
phrase.value = '我明白此操作不可逆'; phrase.fire('input');
states.push({{ step: 'partial_phrase', disabled: submit.disabled, ready: !!hint.classList.map['is-ready'] }});
phrase.value = '  ' + expected + '  '; phrase.fire('input');
states.push({{ step: 'matched', disabled: submit.disabled, ready: !!hint.classList.map['is-ready'] }});
chk.checked = false; chk.fire('change');
states.push({{ step: 'unchecked', disabled: submit.disabled, ready: !!hint.classList.map['is-ready'] }});
console.log(JSON.stringify(states));
"""
        raw = subprocess.run(
            [node_bin, "-e", harness],
            input=dashboard_module._ADMIN_ALLOWLIST_SCRIPT,
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        ).stdout
        states = {row["step"]: row for row in json.loads(raw)}
        self.assertTrue(states["init"]["disabled"])
        self.assertTrue(states["checked_only"]["disabled"])
        self.assertTrue(states["partial_phrase"]["disabled"])
        self.assertFalse(states["matched"]["disabled"])
        self.assertTrue(states["matched"]["ready"])
        self.assertTrue(states["unchecked"]["disabled"])


if __name__ == "__main__":
    unittest.main()
