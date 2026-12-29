from __future__ import annotations

import asyncio
import json
import sqlite3
import stat
import unittest
from unittest.mock import patch
import relay_receiver
from support_backend import (
    EMERGENCY_CONTACT_REPLY,
    FEEDBACK_RECEIVED_REPLY,
    SupportPipeline,
    SupportStore,
    classify_message,
)
from support_backend.db import SCHEMA_VERSION

if __package__:
    from tests._support_backend_fixtures import (
        FakeClock,
        _AsyncPipelineAndHttpTestsSupport,
        _async_asgi_request,
    )
else:
    from _support_backend_fixtures import (
        FakeClock,
        _AsyncPipelineAndHttpTestsSupport,
        _async_asgi_request,
    )

class AsyncPipelineAndHttpTests(_AsyncPipelineAndHttpTestsSupport):
    def test_restart_recovery_flushes_overdue_and_reschedules_pending(self):
        clock = FakeClock()
        store1 = SupportStore(self.db_path, quiet_seconds=3.0, max_wait_seconds=10.0, merge_enabled=True, clock=clock)
        store1.ingest_event(
            {"to_user": "gh_lib", "from_user": "o_past", "msg_type": "text", "msg_id": "p1", "content": "过期批次"},
            classify_message("text", "过期批次"),
        )
        clock.advance(2.5)
        store1.ingest_event(
            {"to_user": "gh_lib", "from_user": "o_future", "msg_type": "text", "msg_id": "p2", "content": "未到期批次"},
            classify_message("text", "未到期批次"),
        )
        store1.close()

        # Simulate downtime of 1.0s (past=3.5s expired; future=1.0s into 3s window -> 2.0s left).
        clock.advance(1.0)
        flushed_texts: list[str] = []

        async def on_flush(outcome):
            flushed_texts.append(outcome.batch.merged_text or "")

        store2 = SupportStore(self.db_path, quiet_seconds=3.0, max_wait_seconds=10.0, merge_enabled=True, clock=clock)
        pipeline = SupportPipeline(store2, on_batch_flushed=on_flush)

        async def scenario():
            recovered = await pipeline.start()
            try:
                self.assertEqual(len(recovered), 1)
                self.assertEqual(recovered[0].batch.merged_text, "过期批次")
                self.assertEqual(store2.overview_metrics()["open_batches"], 1)
                clock.advance(2.1)
                pipeline.notify_scheduler()
                await asyncio.sleep(0.05)
                self.assertEqual(store2.overview_metrics()["open_batches"], 0)
            finally:
                await pipeline.stop()
                store2.close()

        asyncio.run(scenario())
        self.assertEqual(flushed_texts, ["过期批次", "未到期批次"])

    def test_real_timer_reschedules_and_delivers_emergency_and_feedback(self):
        sent_calls: list[tuple[str, str]] = []
        flushed: list[str] = []

        def fake_send(to_user: str, content: str) -> dict[str, object]:
            sent_calls.append((to_user, content))
            return {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 9, "mode": "direct_https"}

        store = SupportStore(self.db_path, quiet_seconds=0.12, max_wait_seconds=0.35, merge_enabled=True)
        pipeline = SupportPipeline(
            store,
            send_text_fn=fake_send,
            auto_reply_enabled=True,
            on_batch_flushed=lambda out: flushed.append(out.batch.merged_text or ""),
        )

        async def run():
            await pipeline.start()
            try:
                for idx, (reader, content) in enumerate(
                    [
                        ("o_emerg", "我被锁在图书馆了。"),
                        ("o_fb", "建议二楼多加电源插座"),
                        ("o_q", "第一句"),
                    ],
                    start=1,
                ):
                    p = {"to_user": "gh_lib", "from_user": reader, "msg_type": "text", "msg_id": f"r{idx}", "content": content}
                    res = pipeline.ingest_sync(p)
                    await pipeline.process_ingest_side_effects(res, p)

                await asyncio.sleep(0.06)
                # Still before 0.12s quiet window -> extend timer with second fragment.
                p2 = {"to_user": "gh_lib", "from_user": "o_q", "msg_type": "text", "msg_id": "r4", "content": "第二句"}
                res2 = pipeline.ingest_sync(p2)
                await pipeline.process_ingest_side_effects(res2, p2)

                self.assertEqual(flushed, [])
                await asyncio.sleep(0.22)
            finally:
                await pipeline.stop()
                store.close()

        asyncio.run(run())
        self.assertEqual(sent_calls[0], ("o_emerg", EMERGENCY_CONTACT_REPLY))
        self.assertEqual(sent_calls[1], ("o_fb", FEEDBACK_RECEIVED_REPLY))
        self.assertEqual(flushed, ["第一句\n第二句"])

    def test_http_relay_wechat_and_support_endpoints_via_lifespan(self):
        token = "step2-http-token"
        auth = {"authorization": f"Bearer {token}"}

        async def run_http():
            with (
                patch.object(relay_receiver, "_AUTH_TOKEN", token),
                patch.object(relay_receiver, "_LOG_PATH", self.log_path),
                patch.object(relay_receiver, "_SUPPORT_DB_PATH_RAW", str(self.db_path)),
                patch.object(relay_receiver, "_SUPPORT_MERGE_ENABLED", True),
                patch.object(relay_receiver, "_SUPPORT_QUIET_SECONDS", 3.0),
                patch.object(relay_receiver, "_SUPPORT_MAX_WAIT_SECONDS", 10.0),
                patch.object(relay_receiver, "_SUPPORT_AUTO_REPLY_ENABLED", False),
            ):
                async with relay_receiver._lifespan(relay_receiver.app):
                    self.assertEqual(stat.S_IMODE(self.db_path.stat().st_mode), 0o600)

                    # Unauthorized check.
                    unauth_code, _ = await _async_asgi_request(
                        relay_receiver.app, "GET", "/relay/support/overview"
                    )
                    self.assertEqual(unauth_code, 401)

                    with self.assertLogs("uvicorn.error", level="INFO") as captured:
                        for idx, body in enumerate(
                            [
                                {"msg_type": "event", "event": "VIEW", "from_user": "o_u1", "to_user": "gh_1"},
                                {"msg_type": "text", "msg_id": "m_fb", "from_user": "o_u1", "to_user": "gh_1", "content": "建议三楼增加饮水机"},
                                {"msg_type": "text", "msg_id": "m_q1", "from_user": "o_u2", "to_user": "gh_1", "content": "预约的书在哪里取"},
                            ],
                            start=1,
                        ):
                            code, text = await _async_asgi_request(
                                relay_receiver.app,
                                "POST",
                                "/relay/wechat",
                                body=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                headers=auth,
                            )
                            self.assertEqual(code, 200)
                            self.assertEqual(
                                json.loads(text),
                                {"ok": True, "accepted": True, "duplicate": False, "seq": idx},
                            )

                    logs_joined = "\n".join(captured.output)
                    self.assertNotIn("o_u1", logs_joined)
                    self.assertNotIn("o_u2", logs_joined)
                    self.assertNotIn("预约的书在哪里取", logs_joined)

                    _, ov_text = await _async_asgi_request(
                        relay_receiver.app, "GET", "/relay/support/overview", headers=auth
                    )
                    overview = json.loads(ov_text)
                    self.assertEqual(overview["inbound_categories"]["unsupported"], 1)
                    self.assertEqual(overview["inbound_categories"]["feedback"], 1)
                    self.assertEqual(overview["inbound_categories"]["question"], 1)
                    self.assertEqual(overview["open_batches"], 1)
                    self.assertEqual(overview["outbound_replies"]["shadow"], 1)

                    _, fb_text = await _async_asgi_request(
                        relay_receiver.app, "GET", "/relay/support/feedbacks", headers=auth
                    )
                    feedbacks = json.loads(fb_text)
                    self.assertEqual(feedbacks["count"], 1)
                    self.assertEqual(feedbacks["feedbacks"][0]["content"], "建议三楼增加饮水机")

                    # Create & close staff case through HTTP API (empty JSON close body also supported).
                    _, created_text = await _async_asgi_request(
                        relay_receiver.app,
                        "POST",
                        "/relay/support/cases",
                        body=json.dumps({"account_id": "gh_1", "reader_id": "o_u2", "summary": "借书扣费异常"}).encode("utf-8"),
                        headers=auth,
                    )
                    created = json.loads(created_text)
                    case_id = created["case"]["case_id"]
                    _, closed_text = await _async_asgi_request(
                        relay_receiver.app,
                        "POST",
                        f"/relay/support/cases/{case_id}/close",
                        body=b"",
                        headers=auth,
                    )
                    closed = json.loads(closed_text)
                    self.assertEqual(closed["case"]["status"], "closed")

                    _, rep_text = await _async_asgi_request(
                        relay_receiver.app, "GET", "/relay/support/replies", headers=auth
                    )
                    replies = json.loads(rep_text)
                    self.assertEqual(replies["count"], 1)
                    self.assertEqual(replies["replies"][0]["status"], "shadow")

        asyncio.run(run_http())
        self.assertIsNone(relay_receiver.app.state.support_pipeline)

    def test_http_support_cases_pagination(self):
        auth = {"authorization": "Bearer cases-test-token"}
        clock = FakeClock(1_792_000_000.25)

        async def run_http(store):
            async def get_cases(query=""):
                code, text = await _async_asgi_request(
                    relay_receiver.app, "GET", "/relay/support/cases", headers=auth, query=query
                )
                self.assertEqual(code, 200)
                return json.loads(text)

            def create_case(reader_id, now_epoch=None):
                return store.create_staff_case(
                    account_id="synthetic", reader_id=reader_id, summary="case",
                    latest_message=reader_id, now_epoch=now_epoch,
                ).case_id

            tied_ids = [create_case(f"reader-{idx}") for idx in range(22)]
            older_id = create_case("older", now_epoch=clock.now - 1)
            store.close_staff_case(create_case("closed"))

            legacy = await get_cases("status=open")
            self.assertEqual(legacy["count"], 20)
            self.assertEqual([item["case_id"] for item in legacy["cases"]], tied_ids[:1:-1])

            create_case("inserted-between-pages")
            second = await get_cases(f"status=open&limit=2&cursor={legacy['next_cursor']}")
            self.assertEqual(second["count"], 2)
            self.assertEqual([item["case_id"] for item in second["cases"]], tied_ids[1::-1])
            self.assertEqual(second["cases"][0]["messages"][0]["content"], "reader-1")

            last = await get_cases(f"status=open&limit=1&cursor={second['next_cursor']}")
            self.assertEqual(last["count"], 1)
            self.assertEqual(last["cases"][0]["case_id"], older_id)
            self.assertIsNone(last["next_cursor"])
            self.assertEqual(
                await get_cases("status=ignored"), {"count": 0, "cases": [], "next_cursor": None}
            )

            for query in (
                "cursor=", "cursor=unparseable", "cursor=1:2:3", "cursor=1:invalid",
                "cursor=NaN:1", "cursor=1e309:1", "cursor=1:0", "cursor=1:9223372036854775808",
                "limit=0", "limit=201", "limit=invalid",
            ):
                with self.subTest(query=query):
                    code, _ = await _async_asgi_request(
                        relay_receiver.app, "GET", "/relay/support/cases", headers=auth, query=query
                    )
                    self.assertEqual(code, 422)

        with SupportStore(self.db_path, clock=clock) as store:
            with (
                patch.object(relay_receiver, "_ADMIN_TOKEN", "cases-test-token"),
                patch.object(relay_receiver.app.state, "support_pipeline", SupportPipeline(store), create=True),
            ):
                asyncio.run(run_http(store))

    def test_schema_v1_to_v2_migration_preserves_existing_rows(self):
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE feedback_records (
                feedback_id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id TEXT NOT NULL, reader_id TEXT NOT NULL, event_seq INTEGER,
                created_at_epoch REAL NOT NULL, created_at_utc TEXT NOT NULL,
                content TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'recorded',
                staff_note TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE staff_cases (
                case_id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id TEXT NOT NULL, reader_id TEXT NOT NULL,
                source_batch_id INTEGER, source_event_seq INTEGER,
                case_kind TEXT NOT NULL DEFAULT 'staff_todo', status TEXT NOT NULL DEFAULT 'open',
                summary TEXT NOT NULL, latest_message TEXT NOT NULL,
                created_at_epoch REAL NOT NULL, created_at_utc TEXT NOT NULL,
                updated_at_epoch REAL NOT NULL, updated_at_utc TEXT NOT NULL,
                closed_at_utc TEXT, resolution_note TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE merge_batches (
                batch_id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id TEXT NOT NULL, reader_id TEXT NOT NULL, status TEXT NOT NULL,
                first_received_at_epoch REAL NOT NULL, last_received_at_epoch REAL NOT NULL,
                quiet_deadline_epoch REAL NOT NULL, max_deadline_epoch REAL NOT NULL,
                flush_at_epoch REAL NOT NULL, message_count INTEGER NOT NULL DEFAULT 0,
                merged_text TEXT, flushed_at_epoch REAL,
                route_stage TEXT NOT NULL DEFAULT 'pending', staff_case_id INTEGER
            );
            CREATE UNIQUE INDEX idx_merge_open_reader ON merge_batches(account_id, reader_id) WHERE status = 'open';
            INSERT INTO schema_meta(key, value) VALUES('schema_version', '1');
            INSERT INTO merge_batches(
                account_id, reader_id, status, first_received_at_epoch, last_received_at_epoch,
                quiet_deadline_epoch, max_deadline_epoch, flush_at_epoch, message_count
            ) VALUES ('gh_v1', 'o_v1', 'open', 100.0, 100.0, 103.0, 110.0, 103.0, 1);
            """
        )
        conn.commit()
        conn.close()

        store = SupportStore(self.db_path, merge_enabled=False)
        try:
            b = store.get_batch(1)
            self.assertIsNotNone(b)
            self.assertEqual((b.generation, b.preempt_count, b.preempt_locked), (1, 0, False))
            self.assertEqual(store.overview_metrics()["schema_version"], SCHEMA_VERSION)
        finally:
            store.close()

if __name__ == "__main__":
    unittest.main()
