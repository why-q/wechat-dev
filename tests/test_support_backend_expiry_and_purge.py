from __future__ import annotations

import asyncio
import json
import unittest
from pathlib import Path
from unittest.mock import patch
import relay_receiver
from support_backend import SupportPipeline, SupportStore, classify_message

if __package__:
    from tests._support_backend_fixtures import (
        FakeClock,
        _ExpiryPurgeAndDashboardAnalyticsTestsSupport,
        _async_asgi_request,
    )
else:
    from _support_backend_fixtures import (
        FakeClock,
        _ExpiryPurgeAndDashboardAnalyticsTestsSupport,
        _async_asgi_request,
    )

class ExpiryPurgeAndDashboardAnalyticsTests(_ExpiryPurgeAndDashboardAnalyticsTestsSupport):
    def test_purge_expired_events_fk_cleanup_and_active_batch_protection(self):
        t0 = self._epoch_utc8(2026, 11, 20, 10, 0)
        clock = FakeClock(t0)
        store = SupportStore(
            self.db_path,
            quiet_seconds=3.0,
            max_wait_seconds=10.0,
            merge_enabled=True,
            retention_seconds=7 * 24 * 3600,
            clock=clock,
        )
        try:
            # 1. Expired question in a flushed batch -> batch_messages + inbound_events deleted.
            r_flushed = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_flushed", "msg_type": "text", "msg_id": "exp_flushed", "content": "借书怎么续借"},
                classify_message("text", "借书怎么续借"),
            )
            clock.advance(4.0)
            flushed = store.flush_due_batches()
            self.assertEqual(len(flushed), 1)

            # 2. Expired emergency linked to staff_case_messages -> event deleted, message kept with event_seq=NULL.
            r_emerg = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_emerg", "msg_type": "text", "msg_id": "exp_emerg", "content": "我被锁在图书馆了"},
                classify_message("text", "我被锁在图书馆了"),
            )
            self.assertIsNotNone(r_emerg.staff_case_id)

            # 3. Expired question still in an OPEN batch -> MUST be protected.
            r_open = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_open", "msg_type": "text", "msg_id": "exp_open", "content": "开馆时间"},
                classify_message("text", "开馆时间"),
            )
            self.assertEqual(r_open.batch.status, "open")

            # 4. Expired questions in PROCESSING and QUEUED batches -> MUST be protected.
            store.merge_enabled = False
            store.max_preempts = 0
            r_proc = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_imm", "msg_type": "text", "msg_id": "exp_proc", "content": "无线网怎么连"},
                classify_message("text", "无线网怎么连"),
            )
            r_queued = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_imm", "msg_type": "text", "msg_id": "exp_queued", "content": "还有账号密码"},
                classify_message("text", "还有账号密码"),
            )
            self.assertEqual(r_proc.batch.status, "processing")
            self.assertEqual(r_queued.batch.status, "queued")
            store.merge_enabled = True

            # 5. Unexpired row (received 5 days later) -> MUST NOT be purged at day 7 + 1h.
            clock.now = t0 + 5 * 24 * 3600
            r_fresh = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_fresh", "msg_type": "text", "msg_id": "fresh_1", "content": "座位怎么预约"},
                classify_message("text", "座位怎么预约"),
            )

            # 6. Event with NULL expires_at_epoch -> MUST NOT be purged.
            store.retention_seconds = 0.0
            r_forever = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_forever", "msg_type": "text", "msg_id": "forever_1", "content": "你好"},
                classify_message("text", "你好"),
            )
            store.retention_seconds = 7 * 24 * 3600

            # Advance past 7-day expiry of the first wave.
            purge_time = t0 + 7 * 24 * 3600 + 3600
            deleted = store.purge_expired_events(now_epoch=purge_time)
            self.assertEqual(deleted, 2)  # r_flushed + r_emerg

            # Second call with no remaining eligible rows returns 0.
            self.assertEqual(store.purge_expired_events(now_epoch=purge_time), 0)

            remaining_seqs = {
                int(r["seq"])
                for r in store._conn.execute("SELECT seq FROM inbound_events").fetchall()
            }
            self.assertNotIn(r_flushed.seq, remaining_seqs)
            self.assertNotIn(r_emerg.seq, remaining_seqs)
            self.assertIn(r_open.seq, remaining_seqs)
            self.assertIn(r_proc.seq, remaining_seqs)
            self.assertIn(r_queued.seq, remaining_seqs)
            self.assertIn(r_fresh.seq, remaining_seqs)
            self.assertIn(r_forever.seq, remaining_seqs)

            # Flushed batch's batch_messages row was removed, while open/processing/queued remain.
            bm_seqs = {
                int(r["event_seq"])
                for r in store._conn.execute("SELECT event_seq FROM batch_messages").fetchall()
            }
            self.assertNotIn(r_flushed.seq, bm_seqs)
            self.assertEqual(bm_seqs, {r_open.seq, r_proc.seq, r_queued.seq, r_fresh.seq})

            # staff_case_messages preserved with event_seq = NULL.
            scm_rows = store._conn.execute(
                "SELECT case_id, event_seq, content FROM staff_case_messages WHERE case_id = ?",
                (r_emerg.staff_case_id,),
            ).fetchall()
            self.assertEqual(len(scm_rows), 1)
            self.assertIsNone(scm_rows[0]["event_seq"])
            self.assertEqual(scm_rows[0]["content"], "我被锁在图书馆了")
        finally:
            store.close()

    def test_pipeline_startup_and_periodic_expiry_purge(self):
        # 1. Startup purge + error resilience.
        t0 = self._epoch_utc8(2026, 11, 20, 9, 0)
        clock = FakeClock(t0)
        store = SupportStore(
            self.db_path,
            merge_enabled=False,
            retention_seconds=60.0,
            clock=clock,
        )
        store.ingest_event(
            {"to_user": "gh_lib", "from_user": "o_old", "msg_type": "text", "msg_id": "old_1", "content": "你好"},
            classify_message("text", "你好"),
        )
        clock.advance(120.0)
        pipeline = SupportPipeline(store, purge_interval_seconds=3600.0)

        async def run_startup():
            await pipeline.start()
            try:
                self.assertEqual(store.list_events(limit=10), [])
            finally:
                await pipeline.stop()

        asyncio.run(run_startup())

        # Startup error logs warning and does not crash start().
        with patch.object(store, "purge_expired_events", side_effect=RuntimeError("boom")):
            async def run_startup_error():
                with self.assertLogs("uvicorn.error", level="WARNING") as captured:
                    await pipeline.start()
                await pipeline.stop()
                self.assertTrue(any("startup expiry purge failed" in line for line in captured.output))

            asyncio.run(run_startup_error())
        store.close()

        # 2. Periodic purge triggers in _scheduler_loop even when NO open batches exist.
        db2 = Path(self.tmpdir.name) / "periodic.db"
        store2 = SupportStore(db2, merge_enabled=True, retention_seconds=0.04)
        pipeline2 = SupportPipeline(store2, purge_interval_seconds=0.05)

        async def run_periodic():
            await pipeline2.start()
            try:
                store2.ingest_event(
                    {"to_user": "gh_lib", "from_user": "o_p", "msg_type": "text", "msg_id": "per_1", "content": "你好"},
                    classify_message("text", "你好"),
                )
                self.assertEqual(len(store2.list_events(limit=10)), 1)
                self.assertIsNone(store2.next_open_deadline())
                await asyncio.sleep(0.16)
                self.assertEqual(store2.list_events(limit=10), [])
            finally:
                await pipeline2.stop()
                store2.close()

        asyncio.run(run_periodic())

        # 3. Disabled periodic purge (<=0) allows manual purge_expired_now().
        db3 = Path(self.tmpdir.name) / "manual.db"
        clock3 = FakeClock(t0)
        store3 = SupportStore(db3, merge_enabled=False, retention_seconds=10.0, clock=clock3)
        pipeline3 = SupportPipeline(store3, purge_interval_seconds=0.0)

        async def run_manual():
            await pipeline3.start()
            try:
                store3.ingest_event(
                    {"to_user": "gh_lib", "from_user": "o_m", "msg_type": "text", "msg_id": "man_1", "content": "你好"},
                    classify_message("text", "你好"),
                )
                clock3.advance(20.0)
                pipeline3.notify_scheduler()
                await asyncio.sleep(0.03)
                # Periodic purge disabled -> still present until manual call.
                self.assertEqual(len(store3.list_events(limit=10)), 1)
                purged = await pipeline3.purge_expired_now()
                self.assertEqual(purged, 1)
                self.assertEqual(store3.list_events(limit=10), [])
            finally:
                await pipeline3.stop()
                store3.close()

        asyncio.run(run_manual())

    def test_http_purge_expired_preserves_messages_and_prunes_sessions_and_logs(self):
        token = "purge-http-token"
        auth = {"authorization": f"Bearer {token}"}

        async def run_http():
            with (
                patch.object(relay_receiver, "_AUTH_TOKEN", token),
                patch.object(relay_receiver, "_INGEST_TOKEN", ""),
                patch.object(relay_receiver, "_ADMIN_TOKEN", ""),
                patch.object(relay_receiver, "_LOG_PATH", self.log_path),
                patch.object(relay_receiver, "_SUPPORT_DB_PATH_RAW", str(self.db_path)),
                patch.object(relay_receiver, "_SUPPORT_MERGE_ENABLED", False),
                patch.object(relay_receiver, "_SUPPORT_AUTO_REPLY_ENABLED", False),
                patch.object(relay_receiver, "_SUPPORT_MONITOR_ENABLED", False),
                patch.object(relay_receiver, "_SUPPORT_TIER2_ENABLED", False),
            ):
                async with relay_receiver._lifespan(relay_receiver.app):
                    unauth_code, _ = await _async_asgi_request(
                        relay_receiver.app, "POST", "/relay/support/purge-expired"
                    )
                    self.assertEqual(unauth_code, 401)

                    pipeline = relay_receiver.app.state.support_pipeline
                    store = pipeline.store
                    now = store.now()
                    old_epoch = now - (8 * 24 * 3600)
                    store.ingest_event(
                        {"to_user": "gh_lib", "from_user": "o_old", "msg_type": "text", "msg_id": "hp1", "content": "你好"},
                        classify_message("text", "你好"),
                        received_at_epoch=old_epoch,
                    )
                    store.ingest_event(
                        {"to_user": "gh_lib", "from_user": "o_new", "msg_type": "text", "msg_id": "hp2", "content": "你好"},
                        classify_message("text", "你好"),
                    )
                    expired_session = store.create_dashboard_session(
                        "old-admin", "admin", now_epoch=old_epoch
                    )
                    active_session = store.create_dashboard_session("active-admin", "admin")
                    store.record_system_log(
                        level="info", component="system", event="test.retention.old",
                        summary="retention-probe old",
                        created_at_epoch=old_epoch - pipeline.log_retention_seconds,
                    )
                    fresh_log = store.record_system_log(
                        level="info", component="system", event="test.retention.fresh",
                        summary="retention-probe fresh", created_at_epoch=now,
                    )

                    code, body = await _async_asgi_request(
                        relay_receiver.app,
                        "POST",
                        "/relay/support/purge-expired",
                        headers=auth,
                    )
                    self.assertEqual(code, 200)
                    self.assertEqual(json.loads(body), {"ok": True, "purged_events": 0})
                    self.assertEqual({event["msg_id"] for event in store.list_events()}, {"hp1", "hp2"})
                    self.assertIsNone(store.get_dashboard_session(expired_session, now_epoch=old_epoch))
                    self.assertIsNotNone(store.get_dashboard_session(active_session))
                    logs = store.query_system_logs(q="retention-probe")["items"]
                    self.assertEqual([entry.log_id for entry in logs], [fresh_log.log_id])

        asyncio.run(run_http())

if __name__ == "__main__":
    unittest.main()
