"""Tests for Step 2 Filter rules, SQLite merge store, recovery, and relay support APIs."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import stat
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("WECHAT_TOKEN", "test-only-token")

import relay_receiver
from support_backend import (
    EMERGENCY_CONTACT_REPLY,
    FEEDBACK_RECEIVED_REPLY,
    GRAY_ENROLL_ADDED_REPLY,
    GRAY_ENROLL_REMOVED_REPLY,
    PresetCatalog,
    SupportPipeline,
    SupportResponder,
    SupportStore,
    classify_message,
)
from support_backend.db import SCHEMA_VERSION


async def _async_asgi_request(
    application,
    method: str,
    path: str,
    *,
    query: str = "",
    body: bytes = b"",
    headers: dict[str, str] | None = None,
) -> tuple[int, str]:
    raw_headers = [
        (key.lower().encode("latin-1"), value.encode("latin-1"))
        for key, value in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": query.encode("latin-1"),
        "headers": raw_headers,
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 80),
        "state": {},
    }
    delivered = False
    status_code = 500
    chunks: list[bytes] = []

    async def receive():
        nonlocal delivered
        if delivered:
            return {"type": "http.disconnect"}
        delivered = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = message["status"]
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    await application(scope, receive, send)
    return status_code, b"".join(chunks).decode("utf-8")


class FakeClock:
    def __init__(self, start: float = 1_792_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


class FilterClassificationTests(unittest.TestCase):
    def test_unsupported_events_media_and_bare_urls(self):
        view = classify_message("event", event="VIEW")
        self.assertEqual((view.category, view.reason), ("unsupported", "wechat_event:VIEW"))

        image = classify_message("image")
        self.assertEqual((image.category, image.reason), ("unsupported", "media:image"))

        bare_url = classify_message("text", " https://mp.weixin.qq.com/s/test123 ")
        self.assertEqual((bare_url.category, bare_url.reason), ("unsupported", "text_only_url"))

        mixed = classify_message("text", "这个链接打不开 https://www.lib.stu.edu.cn/article-1.html")
        self.assertEqual(mixed.category, "question")

    def test_invalid_noise_and_bare_greetings(self):
        for content in ("", "   ", "？", "...", "[微笑]", "/::)", "1", "测试", "嗯"):
            decision = classify_message("text", content)
            self.assertEqual(decision.category, "invalid", f"expected invalid for {content!r}")

        for content in ("你好", "您好", "在吗", "hello", "Hi!", "哈喽"):
            decision = classify_message("text", content)
            self.assertEqual(
                (decision.category, decision.reason),
                ("greeting", "reader_greeting"),
                f"expected greeting for {content!r}",
            )

        greet_with_question = classify_message("text", "你好，请问图书馆几点关门？")
        self.assertEqual(greet_with_question.category, "question")

    def test_emergency_vs_account_or_locker_lock_guards(self):
        trapped = classify_message("text", "我被锁在图书馆了。")
        self.assertEqual(trapped.category, "emergency")

        medical = classify_message("text", "三楼阅览室有人晕倒了")
        self.assertEqual(medical.category, "emergency")

        locker = classify_message("text", "怎么锁定储物柜")
        self.assertEqual(locker.category, "question")

        card_lock = classify_message("text", "我的借阅账号被锁定了怎么办")
        self.assertEqual(card_lock.category, "question")

    def test_feedback_vs_purchase_recommendation_and_complaints(self):
        suggestion = classify_message("text", "建议二楼多加几个电源插座")
        self.assertEqual(suggestion.category, "feedback")

        praise = classify_message("text", "表扬服务台的馆员老师，非常耐心")
        self.assertEqual(praise.category, "feedback")

        recommend_book = classify_message("text", "如何向图书馆推荐购买新书？")
        self.assertEqual(recommend_book.category, "question")

        complaint = classify_message("text", "投诉 国际生在安静区大声喧哗，没人管吗")
        self.assertEqual(complaint.category, "question")

        cooling_q = classify_message("text", "白天图书馆好热啊，能不能调低一点空调？")
        self.assertEqual(cooling_q.category, "question")

    def test_gray_enroll_keyword_classification_and_default_disabled(self):
        test_kw = "灰度测试暗号"
        # Disabled by default when no keyword is configured.
        self.assertEqual(classify_message("text", test_kw).category, "question")
        self.assertEqual(classify_message("text", test_kw, gray_enroll_keyword="").category, "question")

        for text in (test_kw, f"  {test_kw}！ ", f"「{test_kw}」", f"[微笑] {test_kw}。"):
            decision = classify_message("text", text, gray_enroll_keyword=test_kw)
            self.assertEqual(
                (decision.category, decision.reason),
                ("gray_enroll", "gray_allowlist_keyword"),
                f"expected gray_enroll for {text!r}",
            )

        for non_command in (f"请问{test_kw}是什么意思", f"{test_kw}怎么用", "灰度 测试暗号"):
            decision = classify_message("text", non_command, gray_enroll_keyword=test_kw)
            self.assertEqual(decision.category, "question", f"unexpected enroll for {non_command!r}")


class SupportStoreAndMergeTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "state" / "support.db"
        self.clock = FakeClock()
        self.store = SupportStore(
            self.db_path,
            quiet_seconds=3.0,
            max_wait_seconds=10.0,
            merge_enabled=True,
            clock=self.clock,
        )

    def tearDown(self):
        self.store.close()
        self.tmpdir.cleanup()

    def _msg(self, msg_id: str | None, content: str, *, msg_type: str = "text", event: str = "", reader: str = "o_reader_1", account: str = "gh_lib"):
        payload = {
            "transport": "cloud",
            "msg_type": msg_type,
            "event": event,
            "msg_id": msg_id,
            "from_user": reader,
            "to_user": account,
            "content": content,
            "create_time": str(int(self.clock.now)),
        }
        decision = classify_message(msg_type=msg_type, content=content, event=event)
        return payload, self.store.ingest_event(payload, decision, client_ip="127.0.0.1")

    def test_wal_commits_are_synchronous_for_acknowledged_callbacks(self):
        self.assertEqual(self.store._conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(self.store._conn.execute("PRAGMA synchronous").fetchone()[0], 2)

    def test_restrictive_permissions_and_account_scoped_dedup(self):
        self.assertEqual(stat.S_IMODE(self.db_path.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.db_path.stat().st_mode), 0o600)

        _, first = self._msg("m-1", "续借怎么操作", account="gh_a")
        self.clock.advance(2.0)
        _, dup = self._msg("m-1", "续借怎么操作", account="gh_a")
        _, other_acc = self._msg("m-1", "续借怎么操作", account="gh_b")

        self.assertFalse(first.duplicate)
        self.assertTrue(dup.duplicate)
        self.assertEqual(dup.seq, first.seq)
        # Duplicate retry must NOT reset the 3s quiet timer.
        self.assertEqual(dup.batch.quiet_deadline_epoch, first.batch.quiet_deadline_epoch)
        self.assertFalse(other_acc.duplicate)
        self.assertNotEqual(other_acc.batch.batch_id, first.batch.batch_id)

    def test_book_question_and_continuous_burst(self):
        self.store.close()
        self.store = SupportStore(self.db_path, clock=self.clock)
        start = self.clock.now
        self._msg("book", "《继述堂祖谱》")
        self.clock.advance(4.72)
        self._msg("ask", "请问有没有这一本书？")
        self.clock.advance(4.99)
        self.assertEqual(self.store.flush_due_batches(), [])
        self.clock.now = start + 9.72
        outcome, = self.store.flush_due_batches()
        self.assertEqual(outcome.batch.merged_text, "《继述堂祖谱》\n请问有没有这一本书？")

        start = self.clock.now
        for i in range(4):
            self.clock.now = start + 4 * i
            self._msg(f"part{i}", f"第{i}册")
        self.clock.now = start + 14.99
        self.assertEqual(self.store.flush_due_batches(), [])
        self.clock.now = start + 15
        outcome, = self.store.flush_due_batches()
        self.assertEqual(outcome.batch.merged_text, "第0册\n第1册\n第2册\n第3册")

    def test_quiet_3s_reset_and_10s_hard_cap(self):
        t0 = self.clock.now
        _, r1 = self._msg("q1", "你好，我借的书快到期了")
        self.assertEqual(r1.batch.flush_at_epoch, t0 + 3.0)

        # Arrival at +2s extends flush_at to +5s.
        self.clock.advance(2.0)
        _, r2 = self._msg("q2", "但是在微信里点续借")
        self.assertEqual(r2.batch.batch_id, r1.batch.batch_id)
        self.assertEqual(r2.batch.message_count, 2)
        self.assertEqual(r2.batch.flush_at_epoch, t0 + 5.0)

        # Unrelated VIEW event and greeting noise do NOT enter batch or push deadline.
        self.clock.advance(0.5)
        self._msg(None, "", msg_type="event", event="VIEW")
        self._msg("inv1", "你好")
        batch_still = self.store.get_batch(r1.batch.batch_id)
        self.assertEqual(batch_still.message_count, 2)
        self.assertEqual(batch_still.flush_at_epoch, t0 + 5.0)

        # Burst at +4.5s -> +7.5s, then +7.0s -> +10.0s, then +8.5s -> still capped at t0 + 10.0s!
        self.clock.advance(2.0)  # +4.5s
        self._msg("q3", "提示不能续借")
        self.clock.advance(2.5)  # +7.0s
        self._msg("q4", "请问是不是有人预约了")
        self.clock.advance(1.5)  # +8.5s
        _, r5 = self._msg("q5", "书名是深度学习")
        self.assertEqual(r5.batch.quiet_deadline_epoch, t0 + 11.5)
        self.assertEqual(r5.batch.max_deadline_epoch, t0 + 10.0)
        self.assertEqual(r5.batch.flush_at_epoch, t0 + 10.0)

        # Before t0 + 10.0s, nothing flushes.
        self.clock.advance(1.4)  # +9.9s
        self.assertEqual(self.store.flush_due_batches(), [])

        # At t0 + 10.0s, batch flushes all 5 in exact receipt order.
        self.clock.advance(0.1)  # +10.0s
        outcomes = self.store.flush_due_batches()
        self.assertEqual(len(outcomes), 1)
        self.assertEqual(
            outcomes[0].batch.merged_text,
            "你好，我借的书快到期了\n但是在微信里点续借\n提示不能续借\n请问是不是有人预约了\n书名是深度学习",
        )
        self.assertEqual(outcomes[0].route_stage, "ready_for_triage")

    def test_overdue_open_batch_auto_flushes_before_accepting_new_question(self):
        _, r1 = self._msg("a1", "第一批消息")
        self.clock.advance(3.5)
        _, r2 = self._msg("a2", "第二批消息")
        self.assertEqual(len(r2.pre_flushed), 1)
        self.assertEqual(r2.pre_flushed[0].batch.batch_id, r1.batch.batch_id)
        self.assertEqual(r2.pre_flushed[0].batch.merged_text, "第一批消息")
        self.assertNotEqual(r2.batch.batch_id, r1.batch.batch_id)
        self.assertEqual(r2.batch.message_count, 1)

    def test_same_unresolved_staff_case_appends_until_closed(self):
        case = self.store.create_staff_case(
            account_id="gh_lib",
            reader_id="o_reader_1",
            summary="读者储物柜人脸识别无法打开",
            latest_message="储物柜扫不了我的人脸",
        )
        # Follow-up appends to unresolved case.
        _, f1 = self._msg("s1", "试过了还是扫不了人脸")
        self.clock.advance(3.0)
        out1 = self.store.flush_due_batches()
        self.assertEqual(len(out1), 1)
        self.assertEqual(out1[0].route_stage, "staff_case_appended")
        self.assertEqual(out1[0].staff_case_id, case.case_id)

        cases = self.store.list_staff_cases(status="open")
        self.assertEqual(cases[0]["latest_message"], "试过了还是扫不了人脸")
        self.assertEqual(len(cases[0]["messages"]), 2)

        # Clearly distinct new topic still routes normally.
        _, f2 = self._msg("s2", "请问图书馆几点关门？")
        self.clock.advance(3.0)
        out2 = self.store.flush_due_batches()
        self.assertEqual(out2[0].route_stage, "ready_for_triage")
        self.assertIsNone(out2[0].staff_case_id)

        # Closing the staff case allows subsequent questions to take normal flow.
        closed = self.store.close_staff_case(case.case_id, resolution_note="已在后台联系馆员人工开柜")
        self.assertEqual(closed.status, "closed")
        _, f3 = self._msg("s3", "试过了还是不行")
        self.clock.advance(3.0)
        out3 = self.store.flush_due_batches()
        self.assertEqual(out3[0].route_stage, "ready_for_triage")


class AsyncPipelineAndHttpTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "pipeline.db"
        self.log_path = Path(self.tmpdir.name) / "events.jsonl"

    def tearDown(self):
        self.tmpdir.cleanup()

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

    def test_preflushed_snapshot_skips_triage_after_explicit_handoff(self):
        clock = FakeClock()
        store = SupportStore(
            self.db_path,
            quiet_seconds=3.0,
            max_wait_seconds=10.0,
            merge_enabled=True,
            clock=clock,
        )
        triaged: list[int] = []

        async def triage(outcome):
            triaged.append(outcome.batch.batch_id)

        pipeline = SupportPipeline(store, triage_fn=triage)

        async def scenario():
            await pipeline.start()
            try:
                first_payload = {"to_user": "gh_lib", "from_user": "late_handoff", "msg_type": "text", "msg_id": "late-q1", "content": "第一条未处理问题"}
                first = pipeline.ingest_sync(first_payload)
                clock.advance(3.5)

                second_payload = {"to_user": "gh_lib", "from_user": "late_handoff", "msg_type": "text", "msg_id": "late-q2", "content": "第二条待处理问题"}
                second = pipeline.ingest_sync(second_payload)
                self.assertEqual(len(second.pre_flushed), 1)
                self.assertEqual(second.pre_flushed[0].route_stage, "ready_for_triage")

                handoff_payload = {"to_user": "gh_lib", "from_user": "late_handoff", "msg_type": "text", "msg_id": "late-handoff", "content": "人工"}
                handoff = pipeline.ingest_sync(handoff_payload)
                self.assertEqual(handoff.filter_decision.category, "human_request")
                self.assertEqual(store.get_batch(first.batch.batch_id).route_stage, "staff_case_appended")
                self.assertEqual(store.get_batch(second.batch.batch_id).route_stage, "staff_case_appended")

                await pipeline.process_ingest_side_effects(second, second_payload)
                await pipeline.process_ingest_side_effects(handoff, handoff_payload)
                self.assertEqual(triaged, [])
                self.assertEqual(len(store.list_staff_cases(status="open")), 1)
            finally:
                await pipeline.stop()
                store.close()

        asyncio.run(scenario())

    def test_preflush_respects_history_maintenance(self):
        from support_backend.responder import TriagePlan

        async def scenario(store, clock, mode, backup):
            responder = SupportResponder(store=store, preset_catalog=PresetCatalog([]), auto_learn_enabled=False)
            commit_started = asyncio.Event()
            release_commit = asyncio.Event()
            maintenance_started = asyncio.Event()
            sent = []

            async def commit(outcome, plan):
                if outcome.batch.reader_id == "old_reader":
                    commit_started.set()
                    await release_commit.wait()
                await responder.apply_committed_plan(
                    outcome,
                    TriagePlan(
                        stage_path="staff_fallback", clarified_already=False,
                        combined_question=outcome.batch.merged_text or "",
                        reply_text="已登记，等待馆员跟进", create_staff_todo=True,
                    ),
                    deliver_reply_fn=pipeline.deliver_reply,
                )

            pipeline = SupportPipeline(
                store, commit_handler=commit, gray_enroll_keyword="", auto_reply_enabled=True,
                send_text_fn=lambda reader, _text: sent.append((reader, store.maintenance_epoch)) or {"ok": True},
            )

            async def maintain():
                maintenance_started.set()
                if mode == "clear":
                    await pipeline.clear_operational_history()
                else:
                    await pipeline.restore_from_sqlite(backup)

            first = {"to_user": "lib", "from_user": "old_reader", "msg_type": "text",
                     "msg_id": "old-1", "content": "第一条未解决的问题"}
            pipeline.ingest_sync(first)
            clock.advance(6)
            second = {**first, "msg_id": "old-2", "content": "第二条未解决的问题"}
            result = pipeline.ingest_sync(second)
            callback = asyncio.create_task(pipeline.process_ingest_side_effects(result, second))
            maintenance = None
            try:
                await asyncio.wait_for(commit_started.wait(), 2)
                maintenance = asyncio.create_task(maintain())
                await maintenance_started.wait()
                await asyncio.wait((maintenance,), timeout=0.3)
                self.assertFalse(maintenance.done())
            finally:
                release_commit.set()
                await asyncio.wait_for(callback, 2)
                if maintenance is not None:
                    await asyncio.wait_for(maintenance, 2)

            self.assertEqual({case["summary"] for case in store.list_staff_cases()},
                             {"备份中的工单"} if mode == "restore" else set())
            self.assertEqual(store.list_triage_runs(), [])
            self.assertEqual(store.list_outbound_replies(), [])
            self.assertEqual(sent, [("old_reader", result.maintenance_epoch)])

            fresh = {**first, "from_user": "new_reader", "msg_id": "new", "content": "维护后的新问题"}
            pipeline.ingest_sync(fresh)
            clock.advance(6)
            await asyncio.wait_for(pipeline.flush_due_now(), 2)
            self.assertEqual(sent[-1], ("new_reader", store.maintenance_epoch))
            self.assertEqual([run["reader_id"] for run in store.list_triage_runs()], ["new_reader"])

        for mode in ("clear", "restore"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                clock = FakeClock()
                with SupportStore(Path(tmp) / "live.db", clock=clock) as store:
                    backup = Path(tmp) / "backup.db"
                    if mode == "restore":
                        store.create_staff_case(account_id="lib", reader_id="backup_reader", summary="备份中的工单")
                        store.export_sqlite_backup(backup)
                    asyncio.run(scenario(store, clock, mode, backup))

    def test_due_batches_dispatch_across_readers(self):
        async def scenario(store, clock, startup):
            started = asyncio.Queue()
            first_release = asyncio.Event()
            second_release = asyncio.Event()
            committed = []

            async def triage(outcome):
                reader = outcome.batch.reader_id
                started.put_nowait(reader)
                if reader == "first":
                    await first_release.wait()
                elif reader == "second":
                    await second_release.wait()

            def commit(outcome, _plan):
                committed.append(outcome.batch.reader_id)

            pipeline = SupportPipeline(store, triage_fn=triage, commit_handler=commit, max_concurrent_triage=2)
            for reader in ("first", "second", "third"):
                pipeline.ingest_sync({"to_user": "lib", "from_user": reader, "msg_type": "text",
                                      "msg_id": reader, "content": "请问静音舱怎么预约"})
            clock.advance(6)
            flush = asyncio.create_task(pipeline.start() if startup else pipeline.flush_due_now())
            try:
                self.assertEqual({await asyncio.wait_for(started.get(), 2) for _ in range(2)}, {"first", "second"})
                self.assertTrue(started.empty())
                second_release.set()
                self.assertEqual(await asyncio.wait_for(started.get(), 2), "third")
                self.assertIn("second", committed)
                self.assertNotIn("first", committed)
            finally:
                first_release.set()
                second_release.set()
                try:
                    outcomes = await asyncio.wait_for(flush, 2)
                finally:
                    if startup:
                        await pipeline.stop()
            self.assertEqual([outcome.batch.reader_id for outcome in outcomes], ["first", "second", "third"])
            self.assertCountEqual(committed, ["first", "second", "third"])

        for startup in (False, True):
            with self.subTest(startup=startup), tempfile.TemporaryDirectory() as tmp:
                clock = FakeClock()
                with SupportStore(Path(tmp) / "due.db", clock=clock) as store:
                    asyncio.run(scenario(store, clock, startup))

    def test_due_batches_keep_reader_order(self):
        async def scenario(store, clock):
            release_first = asyncio.Event()
            first_started = asyncio.Event()
            other_committed = asyncio.Event()
            seen_case = []
            committed = []

            async def triage(outcome):
                text = outcome.batch.merged_text
                if text == "第一条消息":
                    first_started.set()
                    await release_first.wait()
                elif text == "后来的补充问题":
                    seen_case.append(store.get_latest_active_staff_case("lib", "reader") is not None)
                return text

            def commit(outcome, text):
                if text == "第一条消息":
                    store.create_staff_case(account_id="lib", reader_id="reader", summary=text,
                                            source_batch_id=outcome.batch.batch_id)
                committed.append(text)
                if outcome.batch.reader_id == "other":
                    other_committed.set()

            pipeline = SupportPipeline(store, triage_fn=triage, commit_handler=commit, max_concurrent_triage=2)
            first = {"to_user": "lib", "from_user": "reader", "msg_type": "text",
                     "msg_id": "first", "content": "第一条消息"}
            pipeline.ingest_sync(first)
            clock.advance(6)
            second = {**first, "msg_id": "second", "content": "后来的补充问题"}
            delayed = pipeline.ingest_sync(second)
            preflush = asyncio.create_task(pipeline.process_ingest_side_effects(delayed, second))
            try:
                await asyncio.wait_for(first_started.wait(), 2)
                pipeline.ingest_sync({**first, "from_user": "other", "msg_id": "other", "content": "其他读者的问题"})
                clock.advance(6)
                flush = asyncio.create_task(pipeline.flush_due_now())
                await asyncio.wait_for(other_committed.wait(), 2)
                self.assertEqual(seen_case, [])
            finally:
                release_first.set()
                await asyncio.wait_for(preflush, 2)
                if "flush" in locals():
                    await asyncio.wait_for(flush, 2)
            # A busy reader can be skipped until the next scheduler pass.
            await pipeline.flush_due_now()
            self.assertEqual(seen_case, [True])
            self.assertEqual(committed, ["其他读者的问题", "第一条消息", "后来的补充问题"])

        clock = FakeClock()
        with SupportStore(self.db_path, clock=clock, defer_case_routing_to_triage=True) as store:
            asyncio.run(scenario(store, clock))

    def test_due_batch_failure_preserves_other_readers(self):
        async def scenario(store, clock):
            async def triage(outcome):
                if outcome.batch.reader_id == "triage_error":
                    raise RuntimeError("synthetic triage failure")
                return outcome.batch.merged_text

            async def commit(outcome, plan):
                if outcome.batch.reader_id == "commit_error":
                    raise RuntimeError("synthetic commit failure")
                if plan is not None:
                    await pipeline.deliver_reply(
                        account_id="lib", reader_id=outcome.batch.reader_id, trigger_kind="tier1_preset",
                        trigger_ref_id=outcome.batch.batch_id, content=plan, batch_id=outcome.batch.batch_id,
                    )

            pipeline = SupportPipeline(store, triage_fn=triage, commit_handler=commit, max_concurrent_triage=2)
            for reader in ("triage_error", "commit_error", "healthy"):
                pipeline.ingest_sync({"to_user": "lib", "from_user": reader, "msg_type": "text",
                                      "msg_id": reader, "content": "请问静音舱怎么预约"})
            clock.advance(6)
            await asyncio.wait_for(pipeline.flush_due_now(), 2)
            self.assertEqual({case["reader_id"] for case in store.list_staff_cases()}, {"triage_error", "commit_error"})
            self.assertEqual({reply["reader_id"]: reply["trigger_kind"] for reply in store.list_outbound_replies()}, {
                "triage_error": "fallback_tier2_error", "commit_error": "fallback_tier2_error", "healthy": "tier1_preset",
            })

        clock = FakeClock()
        with SupportStore(self.db_path, clock=clock) as store:
            asyncio.run(scenario(store, clock))

    def test_handoff_arriving_before_reply_delivery_suppresses_ai_reply(self):
        from support_backend.responder import TriagePlan

        clock = FakeClock()
        store = SupportStore(self.db_path, quiet_seconds=3.0, merge_enabled=True, clock=clock)
        try:
            payload = {"to_user": "gh_lib", "from_user": "reply_handoff", "msg_type": "text", "msg_id": "reply-q1", "content": "请问几点开门"}
            store.ingest_event(payload, classify_message("text", payload["content"]))
            clock.advance(3.5)
            outcome = store.flush_due_batches()[0]
            responder = SupportResponder(
                store=store,
                preset_catalog=PresetCatalog.from_corpus_dir(Path("rag-poc/corpus")),
            )
            responder.auto_learn_enabled = False
            delivered: list[dict[str, object]] = []

            async def fake_deliver(**kwargs):
                delivered.append(kwargs)
                return 1

            commit_triage_plan = store.commit_triage_plan

            def commit_then_handoff(*args, **kwargs):
                committed = commit_triage_plan(*args, **kwargs)
                handoff = {"to_user": "gh_lib", "from_user": "reply_handoff", "msg_type": "text", "msg_id": "reply-handoff", "content": "人工"}
                store.ingest_event(handoff, classify_message("text", handoff["content"]))
                return committed

            with patch.object(store, "commit_triage_plan", side_effect=commit_then_handoff):
                asyncio.run(
                    responder.apply_committed_plan(
                        outcome,
                        TriagePlan(
                            stage_path="tier2_short",
                            clarified_already=False,
                            combined_question="请问几点开门",
                            reply_text="AI answer",
                        ),
                        deliver_reply_fn=fake_deliver,
                    )
                )

            self.assertTrue(store.session_has_human_case("gh_lib", "reply_handoff", outcome.event_seqs[-1]))
            self.assertEqual(delivered, [])
        finally:
            store.close()
    def test_explicit_handoff_preempts_queued_batches_and_appends_followups_silently(self):
        started = asyncio.Event()
        cancelled = asyncio.Event()
        triaged: list[int] = []
        sent: list[tuple[str, str]] = []

        async def slow_triage(outcome):
            triaged.append(outcome.batch.batch_id)
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        catalog = PresetCatalog.from_corpus_dir(Path("rag-poc/corpus"))
        store = SupportStore(self.db_path, merge_enabled=False, max_preempts=0, defer_case_routing_to_triage=True)
        pipeline = SupportPipeline(
            store,
            send_text_fn=lambda user, text: sent.append((user, text)) or {"ok": True, "errcode": 0},
            auto_reply_enabled=True,
            auto_reply_allowlist={"reader_handoff"},
            triage_fn=slow_triage,
        )

        async def scenario():
            await pipeline.start()
            try:
                p1 = {"to_user": "gh_lib", "from_user": "reader_handoff", "msg_type": "text", "msg_id": "handoff-q1", "content": "续借遇到问题"}
                r1 = pipeline.ingest_sync(p1)
                await pipeline.process_ingest_side_effects(r1, p1)
                await asyncio.wait_for(started.wait(), 2)

                p2 = {"to_user": "gh_lib", "from_user": "reader_handoff", "msg_type": "text", "msg_id": "handoff-q2", "content": "还想问开放时间"}
                r2 = pipeline.ingest_sync(p2)
                self.assertEqual(r2.batch.status, "queued")
                await pipeline.process_ingest_side_effects(r2, p2)
                stale_outcome = store.prepare_immediate_generation(r1.batch.batch_id, r1.batch.generation)
                self.assertIsNotNone(stale_outcome)

                handoff_payload = {"to_user": "gh_lib", "from_user": "reader_handoff", "msg_type": "text", "msg_id": "handoff-command", "content": "人工"}
                handoff = pipeline.ingest_sync(handoff_payload)
                self.assertEqual(handoff.filter_decision.category, "human_request")
                self.assertIsNone(handoff.batch)
                await pipeline.process_ingest_side_effects(handoff, handoff_payload)
                await asyncio.wait_for(cancelled.wait(), 2)
                await pipeline.wait_for_idle(timeout=2)

                self.assertEqual(triaged, [r1.batch.batch_id])
                cases = store.list_staff_cases(status="open")
                self.assertEqual(len(cases), 1)
                case_id = handoff.staff_case_id
                self.assertEqual(cases[0]["case_id"], case_id)
                for batch_id in (r1.batch.batch_id, r2.batch.batch_id):
                    batch = store.get_batch(batch_id)
                    self.assertEqual((batch.status, batch.route_stage, batch.staff_case_id), ("flushed", "staff_case_appended", case_id))
                stale_commit, promoted = store.commit_batch_generation(r1.batch.batch_id, r1.batch.generation, route_stage="ready_for_triage")
                self.assertIsNone(stale_commit)
                self.assertIsNone(promoted)

                responder = SupportResponder(store=store, preset_catalog=catalog)
                runs_before = store.list_triage_runs(limit=10)
                await responder.apply_committed_plan(stale_outcome, None, deliver_reply_fn=pipeline.deliver_reply)
                self.assertEqual(store.list_triage_runs(limit=10), runs_before)

                followup_payload = {"to_user": "gh_lib", "from_user": "reader_handoff", "msg_type": "text", "msg_id": "handoff-followup", "content": "人工"}
                followup = pipeline.ingest_sync(followup_payload)
                self.assertEqual(followup.filter_decision.category, "human_request")
                self.assertEqual(followup.staff_case_id, case_id)
                await pipeline.process_ingest_side_effects(followup, followup_payload)

                pipeline.triage_fn = responder.triage
                pipeline.commit_handler = lambda outcome, plan: responder.apply_committed_plan(
                    outcome, plan, deliver_reply_fn=pipeline.deliver_reply,
                )
                detail_payload = {"to_user": "gh_lib", "from_user": "reader_handoff", "msg_type": "text", "msg_id": "handoff-detail", "content": "补充说明：系统显示仍可续借"}
                detail = pipeline.ingest_sync(detail_payload)
                self.assertEqual(detail.filter_decision.category, "question")
                self.assertIsNotNone(detail.batch)
                await pipeline.process_ingest_side_effects(detail, detail_payload)
                await pipeline.wait_for_idle(timeout=2)
                self.assertEqual(store.get_staff_case_target(case_id)["latest_message"], detail_payload["content"])
                self.assertEqual(len(store.list_staff_cases(status="open")), 1)
                self.assertTrue(all("不经过 AI 分诊" in text for user, text in sent if user == "reader_handoff"))
                self.assertEqual(
                    sum("不经过 AI 分诊" in text for user, text in sent if user == "reader_handoff"),
                    1,
                )
                self.assertEqual(triaged, [r1.batch.batch_id])

                store.create_staff_case(account_id="gh_lib", reader_id="ordinary_reader", summary="普通待办")
                ordinary_payload = {"to_user": "gh_lib", "from_user": "ordinary_reader", "msg_type": "text", "msg_id": "ordinary-followup", "content": "另一个普通问题"}
                ordinary = pipeline.ingest_sync(ordinary_payload)
                self.assertEqual(ordinary.filter_decision.category, "question")
                self.assertIsNotNone(ordinary.batch)
            finally:
                await pipeline.stop()
                store.close()

        asyncio.run(scenario())

    def test_immediate_mode_preemption_barrier_cap_and_restart_recovery(self):
        clock = FakeClock()
        store = SupportStore(
            self.db_path,
            quiet_seconds=3.0,
            max_wait_seconds=10.0,
            merge_enabled=False,
            max_preempts=2,
            clock=clock,
        )
        r1 = store.ingest_event(
            {"to_user": "gh_lib", "from_user": "o_r1", "msg_type": "text", "msg_id": "i1", "content": "你好请问"},
            classify_message("text", "你好请问"),
        )
        self.assertEqual((r1.batch.status, r1.batch.generation, r1.batch.preempt_count), ("processing", 1, 0))

        # Second message preempts generation 1 before commit.
        clock.advance(0.5)
        r2 = store.ingest_event(
            {"to_user": "gh_lib", "from_user": "o_r1", "msg_type": "text", "msg_id": "i2", "content": "几点关门"},
            classify_message("text", "几点关门"),
        )
        self.assertEqual(r2.preempted_batch_id, r1.batch.batch_id)
        self.assertEqual((r2.batch.generation, r2.batch.preempt_count), (2, 1))

        # Stale generation 1 commit barrier MUST reject.
        stale_commit, _ = store.commit_batch_generation(r1.batch.batch_id, 1, route_stage="ready_for_triage")
        self.assertIsNone(stale_commit)
        self.assertEqual(store.get_batch(r1.batch.batch_id).status, "processing")

        # Duplicate retry of i2 must NOT trigger a 2nd preempt.
        r2_dup = store.ingest_event(
            {"to_user": "gh_lib", "from_user": "o_r1", "msg_type": "text", "msg_id": "i2", "content": "几点关门"},
            classify_message("text", "几点关门"),
        )
        self.assertTrue(r2_dup.duplicate)
        self.assertEqual(store.get_batch(r1.batch.batch_id).preempt_count, 1)

        # Third message hits preempt_count=2, fourth locks batch 1 and queues into batch 2.
        r3 = store.ingest_event(
            {"to_user": "gh_lib", "from_user": "o_r1", "msg_type": "text", "msg_id": "i3", "content": "东海岸校区"},
            classify_message("text", "东海岸校区"),
        )
        self.assertEqual((r3.batch.generation, r3.batch.preempt_count), (3, 2))
        r4 = store.ingest_event(
            {"to_user": "gh_lib", "from_user": "o_r1", "msg_type": "text", "msg_id": "i4", "content": "另外明天开馆吗"},
            classify_message("text", "另外明天开馆吗"),
        )
        self.assertEqual(r4.queued_behind_batch_id, r1.batch.batch_id)
        self.assertEqual(r4.batch.status, "queued")
        self.assertTrue(store.get_batch(r1.batch.batch_id).preempt_locked)

        # Commit batch 1 gen 3 -> atomically promotes queued batch 2 to processing.
        committed1, promoted = store.commit_batch_generation(r1.batch.batch_id, 3, route_stage="ready_for_triage")
        self.assertEqual(committed1.batch.merged_text, "你好请问\n几点关门\n东海岸校区")
        self.assertIsNotNone(promoted)
        self.assertEqual((promoted.batch_id, promoted.status, promoted.merged_text), (r4.batch.batch_id, "processing", "另外明天开馆吗"))
        store.close()

        # Simulate process restart with unfinished batch 2 still in processing status.
        flushed_texts: list[str] = []
        store2 = SupportStore(self.db_path, merge_enabled=False, max_preempts=2, clock=clock)
        pipeline2 = SupportPipeline(store2, on_batch_flushed=lambda out: flushed_texts.append(out.batch.merged_text or ""))

        async def finish_recovery():
            await pipeline2.start()
            try:
                await pipeline2.wait_for_idle(timeout=2.0)
            finally:
                await pipeline2.stop()
                store2.close()

        asyncio.run(finish_recovery())
        self.assertEqual(flushed_texts, ["另外明天开馆吗"])

    def test_immediate_unlimited_preemption_survives_legacy_count_and_time_caps(self):
        clock = FakeClock()
        parts = ("图书馆几点开门", "想问东海岸校区", "我周六过去", "要预约座位吗")
        received = []
        with SupportStore(self.db_path, merge_enabled=False, max_preempts=None, clock=clock) as store:
            for msg_id, text in enumerate(parts, start=1):
                received.append(store.ingest_event({
                    "to_user": "gh_lib", "from_user": "o_r1", "msg_type": "text",
                    "msg_id": str(msg_id), "content": text,
                }, classify_message("text", text)))
                clock.advance(16)

            first, newest = received[0].batch, received[-1].batch
            self.assertEqual(newest.batch_id, first.batch_id)
            self.assertEqual(newest.status, "processing")
            stale, _ = store.commit_batch_generation(first.batch_id, first.generation, route_stage="ready_for_triage")
            self.assertIsNone(stale)
            prepared = store.prepare_immediate_generation(newest.batch_id, newest.generation)
            self.assertEqual(prepared.event_seqs, tuple(event.seq for event in received))
            self.assertEqual(prepared.batch.merged_text, "\n".join(parts))

    def test_immediate_async_preempt_cancels_slow_triage_and_delivers_once(self):
        triage_started: list[str] = []
        cancelled_runs: list[str] = []
        committed_texts: list[str] = []

        async def slow_triage(outcome):
            text = outcome.batch.merged_text or ""
            triage_started.append(text)
            try:
                await asyncio.sleep(0.12)
            except asyncio.CancelledError:
                cancelled_runs.append(text)
                raise

        store = SupportStore(self.db_path, merge_enabled=False, max_preempts=2)
        pipeline = SupportPipeline(
            store,
            triage_fn=slow_triage,
            on_batch_flushed=lambda out: committed_texts.append(out.batch.merged_text or ""),
        )

        async def scenario():
            await pipeline.start()
            try:
                p1 = {"to_user": "gh_lib", "from_user": "o_imm", "msg_type": "text", "msg_id": "imm1", "content": "第一句"}
                res1 = pipeline.ingest_sync(p1)
                await pipeline.process_ingest_side_effects(res1, p1)
                await asyncio.sleep(0.03)

                p2 = {"to_user": "gh_lib", "from_user": "o_imm", "msg_type": "text", "msg_id": "imm2", "content": "第二句"}
                res2 = pipeline.ingest_sync(p2)
                await pipeline.process_ingest_side_effects(res2, p2)

                await pipeline.wait_for_idle(timeout=2.0)
            finally:
                await pipeline.stop()
                store.close()

        asyncio.run(scenario())
        self.assertEqual(triage_started, ["第一句", "第一句\n第二句"])
        self.assertEqual(cancelled_runs, ["第一句"])
        self.assertEqual(committed_texts, ["第一句\n第二句"])

    def test_http_relay_wechat_with_merge_disabled_switch(self):
        token = "immediate-http-token"
        auth = {"authorization": f"Bearer {token}"}

        async def run_http():
            with (
                patch.object(relay_receiver, "_AUTH_TOKEN", token),
                patch.object(relay_receiver, "_LOG_PATH", self.log_path),
                patch.object(relay_receiver, "_SUPPORT_DB_PATH_RAW", str(self.db_path)),
                patch.object(relay_receiver, "_SUPPORT_MERGE_ENABLED", False),
                patch.object(relay_receiver, "_SUPPORT_IMMEDIATE_MAX_PREEMPTS", 2),
                patch.object(relay_receiver, "_SUPPORT_AUTO_REPLY_ENABLED", False),
            ):
                async with relay_receiver._lifespan(relay_receiver.app):
                    p = {"msg_type": "text", "msg_id": "hi1", "from_user": "o_fast", "to_user": "gh_1", "content": "怎么借书"}
                    code, _ = await _async_asgi_request(
                        relay_receiver.app,
                        "POST",
                        "/relay/wechat",
                        body=json.dumps(p, ensure_ascii=False).encode("utf-8"),
                        headers=auth,
                    )
                    self.assertEqual(code, 200)
                    await relay_receiver.app.state.support_pipeline.wait_for_idle(timeout=2.0)

                    _, ov_text = await _async_asgi_request(
                        relay_receiver.app, "GET", "/relay/support/overview", headers=auth
                    )
                    overview = json.loads(ov_text)
                    self.assertFalse(overview["merge_enabled"])
                    self.assertEqual(overview["max_preempts"], 2)
                    self.assertEqual(overview["open_batches"], 0)
                    self.assertEqual(overview["flushed_batches"], 1)

        asyncio.run(run_http())

    def test_auto_reply_allowlist_sends_only_to_allowed_readers_and_shadows_others(self):
        sent_calls: list[tuple[str, str]] = []

        def fake_send(to_user: str, content: str) -> dict[str, object]:
            sent_calls.append((to_user, content))
            return {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 8, "mode": "direct_https"}

        store = SupportStore(self.db_path, merge_enabled=False)
        pipeline = SupportPipeline(
            store,
            send_text_fn=fake_send,
            auto_reply_enabled=True,
            auto_reply_allowlist=["o_allowed_tester"],
        )

        async def scenario():
            await pipeline.start()
            try:
                for mid, reader, content in [
                    ("a1", "o_allowed_tester", "建议三楼增加电源"),
                    ("a2", "o_regular_reader", "建议四楼增加座位"),
                ]:
                    payload = {
                        "to_user": "gh_lib",
                        "from_user": reader,
                        "msg_type": "text",
                        "msg_id": mid,
                        "content": content,
                    }
                    res = pipeline.ingest_sync(payload)
                    await pipeline.process_ingest_side_effects(res, payload)
                await pipeline.wait_for_idle(timeout=2.0)
            finally:
                await pipeline.stop()

        asyncio.run(scenario())
        self.assertEqual(len(sent_calls), 1)
        self.assertEqual(sent_calls[0][0], "o_allowed_tester")
        replies = store.list_outbound_replies(limit=10)
        statuses_by_reader = {r["reader_id"]: r["status"] for r in replies}
        self.assertEqual(statuses_by_reader["o_allowed_tester"], "sent")
        self.assertEqual(statuses_by_reader["o_regular_reader"], "shadow")
        store.close()

    def test_http_templates_sends_fixed_answers_inside_and_outside_allowlist(self):
        token = "allowlist-http-token"
        auth = {"authorization": f"Bearer {token}"}
        sent_calls: list[tuple[str, str]] = []

        def fake_send(to_user: str, content: str) -> dict[str, object]:
            sent_calls.append((to_user, content))
            return {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 11, "mode": "direct_https"}

        async def run_http():
            parsed = relay_receiver._parse_allowlist("o_tester_vip, o_tester_2")
            self.assertEqual(parsed, frozenset({"o_tester_vip", "o_tester_2"}))
            with (
                patch.object(relay_receiver, "_AUTH_TOKEN", token),
                patch.object(relay_receiver, "_LOG_PATH", self.log_path),
                patch.object(relay_receiver, "_SUPPORT_DB_PATH_RAW", str(self.db_path)),
                patch.object(relay_receiver, "_SUPPORT_MERGE_ENABLED", False),
                patch.object(relay_receiver, "_SUPPORT_AUTO_REPLY_ENABLED", True),
                patch.object(relay_receiver, "_SUPPORT_AUTO_REPLY_SHADOW_LEVEL", "templates"),
                patch.object(relay_receiver, "_SUPPORT_AUTO_REPLY_ALLOWLIST", parsed),
                patch.object(relay_receiver._DIRECT_CLIENT, "send_text", side_effect=fake_send),
            ):
                async with relay_receiver._lifespan(relay_receiver.app):
                    with self.assertLogs("uvicorn.error", level="INFO") as captured:
                        for mid, reader, text in [
                            ("vip1", "o_tester_vip", "开馆时间？"),
                            ("reg1", "o_public_user", "开馆时间？"),
                        ]:
                            await _asgi_req_payload(mid, reader, text)
                        await relay_receiver.app.state.support_pipeline.wait_for_idle(timeout=2.0)

                    logs_joined = "\n".join(captured.output)
                    self.assertNotIn("o_tester_vip", logs_joined)
                    self.assertNotIn("o_public_user", logs_joined)

                    _, ov_text = await _async_asgi_request(
                        relay_receiver.app, "GET", "/relay/support/overview", headers=auth
                    )
                    self.assertNotIn("o_tester_vip", ov_text)
                    overview = json.loads(ov_text)
                    self.assertTrue(overview["auto_reply_enabled"])
                    self.assertEqual(overview["auto_reply_shadow_level"], "templates")
                    self.assertEqual(overview["auto_reply_allowlist_count"], 2)
                    self.assertEqual(overview["outbound_replies"], {"sent": 2})

        async def _asgi_req_payload(mid: str, reader: str, text: str):
            body = json.dumps(
                {"msg_type": "text", "msg_id": mid, "from_user": reader, "to_user": "gh_lib", "content": text},
                ensure_ascii=False,
            ).encode("utf-8")
            code, _ = await _async_asgi_request(relay_receiver.app, "POST", "/relay/wechat", body=body, headers=auth)
            self.assertEqual(code, 200)

        asyncio.run(run_http())
        self.assertCountEqual([reader for reader, _ in sent_calls], ["o_tester_vip", "o_public_user"])

    def test_gray_enroll_keyword_persists_allowlist_and_unlocks_live_replies(self):
        sent_calls: list[tuple[str, str]] = []

        def fake_send(to_user: str, content: str) -> dict[str, object]:
            sent_calls.append((to_user, content))
            return {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 6, "mode": "direct_https"}

        test_kw = "灰度测试暗号"
        catalog = PresetCatalog.from_corpus_dir(Path("rag-poc/corpus"))
        store1 = SupportStore(self.db_path, merge_enabled=False)
        try:
            responder1 = SupportResponder(store=store1, preset_catalog=catalog)
            pipeline1 = SupportPipeline(
                store1,
                send_text_fn=fake_send,
                auto_reply_enabled=True,
                auto_reply_allowlist=["o_static_admin"],
                gray_enroll_keyword=test_kw,
                triage_fn=responder1.triage,
            )
            pipeline1.commit_handler = lambda outcome, plan: responder1.apply_committed_plan(
                outcome, plan, deliver_reply_fn=pipeline1.deliver_reply
            )

            async def run_phase1():
                await pipeline1.start()
                try:
                    # Before enrolling, o_guest stays in shadow mode.
                    p_before = {
                        "to_user": "gh_lib",
                        "from_user": "o_guest",
                        "msg_type": "text",
                        "msg_id": "g1",
                        "content": "开馆时间？",
                    }
                    res_before = pipeline1.ingest_sync(p_before)
                    await pipeline1.process_ingest_side_effects(res_before, p_before)
                    await pipeline1.wait_for_idle(timeout=2.0)

                    store1.create_staff_case(
                        account_id="gh_lib",
                        reader_id="o_guest",
                        summary="读者储物柜故障",
                        latest_message="储物柜打不开",
                    )
                    store1.set_active_clarification(
                        account_id="gh_lib",
                        reader_id="o_guest",
                        original_batch_id=None,
                        original_question="预约",
                        clarify_prompt="请问预约什么？",
                    )

                    for mid, reader, content in [
                        ("g2", "o_guest", f"「{test_kw}」"),
                        ("g2", "o_guest", f"「{test_kw}」"),  # duplicate MsgId retry ignored
                        ("g3", "o_guest", f"{test_kw}！"),
                        ("g3", "o_guest", f"{test_kw}！"),
                        ("g3-off", "o_guest", "你好"),
                        ("g3-on", "o_guest", test_kw),
                        ("g4", "o_static_admin", test_kw),
                        ("g4-off", "o_static_admin", "你好"),
                    ]:
                        payload = {
                            "to_user": "gh_lib",
                            "from_user": reader,
                            "msg_type": "text",
                            "msg_id": mid,
                            "content": content,
                        }
                        res = pipeline1.ingest_sync(payload)
                        await pipeline1.process_ingest_side_effects(res, payload)
                    await pipeline1.wait_for_idle(timeout=2.0)

                    # Backdoor command must neither append to open staff case nor consume active clarification.
                    open_cases = store1.list_staff_cases(status="open")
                    self.assertEqual(len(open_cases[0]["messages"]), 1)
                    self.assertIsNotNone(store1.get_active_clarification("gh_lib", "o_guest"))
                    store1.close_staff_case(open_cases[0]["case_id"], resolution_note="测试结案")

                    for mid, reader, content in [
                        ("g5", "o_guest", "开馆时间？"),
                        ("g6", "o_bystander", "开馆时间？"),
                    ]:
                        payload = {
                            "to_user": "gh_lib",
                            "from_user": reader,
                            "msg_type": "text",
                            "msg_id": mid,
                            "content": content,
                        }
                        res = pipeline1.ingest_sync(payload)
                        await pipeline1.process_ingest_side_effects(res, payload)
                    await pipeline1.wait_for_idle(timeout=2.0)
                finally:
                    await pipeline1.stop()

            asyncio.run(run_phase1())
            self.assertEqual(
                sent_calls,
                [
                    ("o_guest", GRAY_ENROLL_ADDED_REPLY),
                    ("o_guest", GRAY_ENROLL_REMOVED_REPLY),
                    ("o_guest", GRAY_ENROLL_ADDED_REPLY),
                    ("o_static_admin", GRAY_ENROLL_REMOVED_REPLY),
                    ("o_guest", catalog.get_by_id("preset_opening_hours").body),
                ],
            )
        finally:
            store1.close()

        # Re-open SQLite across restart and verify dynamic allowlist survives.
        sent_after_restart: list[tuple[str, str]] = []

        def fake_send_2(to_user: str, content: str) -> dict[str, object]:
            sent_after_restart.append((to_user, content))
            return {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 5, "mode": "direct_https"}

        store2 = SupportStore(self.db_path, merge_enabled=False)
        try:
            responder2 = SupportResponder(store=store2, preset_catalog=catalog)
            pipeline2 = SupportPipeline(
                store2,
                send_text_fn=fake_send_2,
                auto_reply_enabled=True,
                auto_reply_allowlist=["o_static_admin"],
                triage_fn=responder2.triage,
            )
            pipeline2.commit_handler = lambda outcome, plan: responder2.apply_committed_plan(
                outcome, plan, deliver_reply_fn=pipeline2.deliver_reply
            )

            self.assertFalse(store2.is_allowlisted("gh_lib", "o_static_admin", static_member=True))
            self.assertTrue(store2.is_allowlisted("other", "o_static_admin", static_member=True))
            self.assertFalse(store2.active_static_readers(pipeline2.auto_reply_allowlist))

            async def run_phase2():
                await pipeline2.start()
                try:
                    p = {
                        "to_user": "gh_lib",
                        "from_user": "o_guest",
                        "msg_type": "text",
                        "msg_id": "g7",
                        "content": "图书续借？",
                    }
                    res = pipeline2.ingest_sync(p)
                    await pipeline2.process_ingest_side_effects(res, p)
                    await pipeline2.wait_for_idle(timeout=2.0)
                finally:
                    await pipeline2.stop()

            asyncio.run(run_phase2())
            self.assertEqual(
                sent_after_restart,
                [("o_guest", catalog.get_by_id("preset_book_renewal").body)],
            )
        finally:
            store2.close()

    def test_http_gray_enroll_overview_list_and_remove(self):
        token = "gray-enroll-http-token"
        auth = {"authorization": f"Bearer {token}"}
        sent_calls: list[tuple[str, str]] = []
        test_kw = "test-gray-passphrase"

        def fake_send(to_user: str, content: str) -> dict[str, object]:
            sent_calls.append((to_user, content))
            return {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 7, "mode": "direct_https"}

        async def run_default_disabled():
            with (
                patch.object(relay_receiver, "_AUTH_TOKEN", token),
                patch.object(relay_receiver, "_LOG_PATH", self.log_path),
                patch.object(relay_receiver, "_SUPPORT_DB_PATH_RAW", str(self.db_path)),
                patch.object(relay_receiver, "_SUPPORT_CORPUS_DIR_RAW", "rag-poc/corpus"),
                patch.object(relay_receiver, "_SUPPORT_INDEX_DIR_RAW", str(Path(self.tmpdir.name) / "no_index")),
                patch.dict(os.environ, {"SUPPORT_DECISION_BASE_URL": "", "SUPPORT_DECISION_API_KEY": ""}, clear=False),
                patch.object(relay_receiver, "_SUPPORT_MERGE_ENABLED", False),
                patch.object(relay_receiver, "_SUPPORT_AUTO_REPLY_ENABLED", True),
                patch.object(relay_receiver, "_SUPPORT_AUTO_REPLY_ALLOWLIST", frozenset({"o_admin"})),
            ):
                async with relay_receiver._lifespan(relay_receiver.app):
                    self.assertEqual(relay_receiver._SUPPORT_GRAY_ENROLL_KEYWORD, "")
                    _, ov_text = await _async_asgi_request(
                        relay_receiver.app, "GET", "/relay/support/overview", headers=auth
                    )
                    ov = json.loads(ov_text)
                    self.assertFalse(ov["gray_enroll_enabled"])
                    self.assertEqual(ov["dynamic_allowlist_count"], 0)

        asyncio.run(run_default_disabled())

        async def run_http():
            with (
                patch.object(relay_receiver, "_AUTH_TOKEN", token),
                patch.object(relay_receiver, "_LOG_PATH", self.log_path),
                patch.object(relay_receiver, "_SUPPORT_DB_PATH_RAW", str(self.db_path)),
                patch.object(relay_receiver, "_SUPPORT_CORPUS_DIR_RAW", "rag-poc/corpus"),
                patch.object(relay_receiver, "_SUPPORT_INDEX_DIR_RAW", str(Path(self.tmpdir.name) / "no_index")),
                patch.dict(os.environ, {"SUPPORT_DECISION_BASE_URL": "", "SUPPORT_DECISION_API_KEY": ""}, clear=False),
                patch.object(relay_receiver, "_SUPPORT_MERGE_ENABLED", False),
                patch.object(relay_receiver, "_SUPPORT_AUTO_REPLY_ENABLED", True),
                patch.object(relay_receiver, "_SUPPORT_AUTO_REPLY_ALLOWLIST", frozenset({"o_admin"})),
                patch.object(relay_receiver, "_SUPPORT_GRAY_ENROLL_KEYWORD", test_kw),
                patch.object(relay_receiver._DIRECT_CLIENT, "send_text", side_effect=fake_send),
            ):
                async with relay_receiver._lifespan(relay_receiver.app):
                    with self.assertLogs("uvicorn.error", level="INFO") as captured:
                        for mid, reader, content in [
                            ("h1", "o_tester_new", test_kw),
                            ("h2", "o_tester_new", "开馆时间？"),
                        ]:
                            code, _ = await _async_asgi_request(
                                relay_receiver.app,
                                "POST",
                                "/relay/wechat",
                                body=json.dumps(
                                    {
                                        "msg_type": "text",
                                        "msg_id": mid,
                                        "from_user": reader,
                                        "to_user": "gh_lib",
                                        "content": content,
                                    },
                                    ensure_ascii=False,
                                ).encode("utf-8"),
                                headers=auth,
                            )
                            self.assertEqual(code, 200)
                        await relay_receiver.app.state.support_pipeline.wait_for_idle(timeout=2.0)

                    logs_joined = "\n".join(captured.output)
                    self.assertNotIn("o_tester_new", logs_joined)
                    self.assertNotIn(test_kw, logs_joined)

                    _, ov_text = await _async_asgi_request(
                        relay_receiver.app, "GET", "/relay/support/overview", headers=auth
                    )
                    self.assertNotIn("o_tester_new", ov_text)
                    self.assertNotIn(test_kw, ov_text)
                    ov = json.loads(ov_text)
                    self.assertEqual(ov["auto_reply_allowlist_count"], 2)
                    self.assertEqual(ov["dynamic_allowlist_count"], 1)
                    self.assertTrue(ov["gray_enroll_enabled"])
                    self.assertEqual(ov["inbound_categories"]["gray_enroll"], 1)

                    _, al_text = await _async_asgi_request(
                        relay_receiver.app, "GET", "/relay/support/allowlist", headers=auth
                    )
                    al = json.loads(al_text)
                    self.assertEqual(al["static_count"], 1)
                    self.assertEqual(al["count"], 1)
                    self.assertEqual(al["entries"][0]["reader_id"], "o_tester_new")

                    rm_code, rm_text = await _async_asgi_request(
                        relay_receiver.app,
                        "POST",
                        "/relay/support/allowlist/remove",
                        body=json.dumps({"reader_id": "o_tester_new"}).encode("utf-8"),
                        headers=auth,
                    )
                    self.assertEqual(rm_code, 200)
                    self.assertEqual(json.loads(rm_text), {"removed": 1})

                    # Once removed, subsequent messages go back to shadow mode.
                    code3, _ = await _async_asgi_request(
                        relay_receiver.app,
                        "POST",
                        "/relay/wechat",
                        body=json.dumps(
                            {
                                "msg_type": "text",
                                "msg_id": "h3",
                                "from_user": "o_tester_new",
                                "to_user": "gh_lib",
                                "content": "开馆时间？",
                            },
                            ensure_ascii=False,
                        ).encode("utf-8"),
                        headers=auth,
                    )
                    self.assertEqual(code3, 200)
                    await relay_receiver.app.state.support_pipeline.wait_for_idle(timeout=2.0)

                    # Re-enroll and verify clear removes all entries.
                    await _async_asgi_request(
                        relay_receiver.app,
                        "POST",
                        "/relay/wechat",
                        body=json.dumps(
                            {
                                "msg_type": "text",
                                "msg_id": "h4",
                                "from_user": "o_tester_new",
                                "to_user": "gh_lib",
                                "content": test_kw,
                            },
                            ensure_ascii=False,
                        ).encode("utf-8"),
                        headers=auth,
                    )
                    await relay_receiver.app.state.support_pipeline.wait_for_idle(timeout=2.0)
                    clr_code, clr_text = await _async_asgi_request(
                        relay_receiver.app, "POST", "/relay/support/allowlist/clear", body=b"", headers=auth
                    )
                    self.assertEqual(clr_code, 200)
                    self.assertEqual(json.loads(clr_text), {"removed": 1})

        asyncio.run(run_http())
        self.assertEqual(len(sent_calls), 3)
        self.assertEqual(sent_calls[0][1], GRAY_ENROLL_ADDED_REPLY)

    def test_empty_static_allowlist_still_gates_when_gray_enroll_keyword_set(self):
        sent_calls: list[tuple[str, str]] = []
        test_kw = "test-empty-static-passphrase"

        def fake_send(to_user: str, content: str) -> dict[str, object]:
            sent_calls.append((to_user, content))
            return {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 5, "mode": "direct_https"}

        catalog = PresetCatalog.from_corpus_dir(Path("rag-poc/corpus"))
        store = SupportStore(self.db_path, merge_enabled=False)
        try:
            responder = SupportResponder(store=store, preset_catalog=catalog)
            pipeline = SupportPipeline(
                store,
                send_text_fn=fake_send,
                auto_reply_enabled=True,
                auto_reply_allowlist=[],
                gray_enroll_keyword=test_kw,
                triage_fn=responder.triage,
            )
            pipeline.commit_handler = lambda outcome, plan: responder.apply_committed_plan(
                outcome, plan, deliver_reply_fn=pipeline.deliver_reply
            )

            async def run():
                await pipeline.start()
                try:
                    for mid, reader, content in [
                        ("e1", "o_user_1", "开馆时间？"),
                        ("e2", "o_stranger", "开馆时间？"),
                    ]:
                        p = {"to_user": "gh_lib", "from_user": reader, "msg_type": "text", "msg_id": mid, "content": content}
                        res = pipeline.ingest_sync(p)
                        await pipeline.process_ingest_side_effects(res, p)
                    await pipeline.wait_for_idle(timeout=2.0)
                    self.assertEqual(sent_calls, [])

                    for mid, reader, content in [
                        ("e3", "o_user_1", test_kw),
                        ("e4", "o_user_1", "开馆时间？"),
                        ("e5", "o_stranger", "开馆时间？"),
                    ]:
                        p = {"to_user": "gh_lib", "from_user": reader, "msg_type": "text", "msg_id": mid, "content": content}
                        res = pipeline.ingest_sync(p)
                        await pipeline.process_ingest_side_effects(res, p)
                    await pipeline.wait_for_idle(timeout=2.0)
                finally:
                    await pipeline.stop()

            asyncio.run(run())
            self.assertEqual(
                sent_calls,
                [
                    ("o_user_1", GRAY_ENROLL_ADDED_REPLY),
                    ("o_user_1", catalog.get_by_id("preset_opening_hours").body),
                ],
            )
            replies = store.list_outbound_replies(limit=10)
            shadow_readers = [r["reader_id"] for r in replies if r["status"] == "shadow"]
            self.assertEqual(shadow_readers.count("o_stranger"), 2)
            self.assertEqual(shadow_readers.count("o_user_1"), 1)
        finally:
            store.close()


class ExpiryPurgeAndDashboardAnalyticsTests(unittest.TestCase):
    _UTC8 = timezone(timedelta(hours=8))

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "analytics.db"
        self.log_path = Path(self.tmpdir.name) / "events.jsonl"

    def tearDown(self):
        self.tmpdir.cleanup()

    def _epoch_utc8(self, year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> float:
        return datetime(year, month, day, hour, minute, tzinfo=self._UTC8).timestamp()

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

    def test_dashboard_admin_analytics_empty_and_populated(self):
        # Saturday 2026-11-28 14:35 UTC+8
        now_ep = self._epoch_utc8(2026, 11, 28, 14, 35)
        clock = FakeClock(now_ep)
        store = SupportStore(self.db_path, merge_enabled=True, clock=clock)
        try:
            empty = store.dashboard_admin_analytics(now_epoch=now_ep)
            self.assertEqual(empty["snapshot_at_utc8"], "2026-11-28 14:35")
            self.assertEqual(empty["snapshot_hm"], "14:35")
            self.assertEqual(empty["date_range_label"], "11/22–11/28")
            self.assertEqual(len(empty["daily_inbound"]), 7)
            self.assertEqual(empty["daily_inbound"][0], {"date": "2026-11-22", "label": "22日", "count": 0})
            self.assertEqual(empty["daily_inbound"][-1], {"date": "2026-11-28", "label": "28六", "count": 0})
            self.assertEqual(empty["inbound_7d_total"], 0)
            self.assertEqual(empty["inbound_7d_avg"], 0.0)
            self.assertEqual(empty["inbound_today_total"], 0)
            self.assertEqual(empty["inbound_all_total"], 0)
            self.assertIsNone(empty["inbound_delta_pct"])
            self.assertEqual(empty["hourly_range_label"], "08–16h")
            self.assertEqual([h["hour"] for h in empty["hourly_inbound_today"]], list(range(8, 17)))
            self.assertEqual(empty["replies_today"], {"sent": 0, "shadow": 0, "failed": 0, "total": 0})
            self.assertEqual(empty["replies_all"], {"sent": 0, "shadow": 0, "failed": 0, "total": 0})
            self.assertEqual(
                empty["filter_7d"],
                {
                    "question": 0,
                    "feedback": 0,
                    "greeting": 0,
                    "invalid": 0,
                    "unsupported": 0,
                    "emergency": 0,
                    "gray_enroll": 0,
                    "human_request": 0,
                    "total_non_gray": 0,
                },
            )
            self.assertEqual(
                empty["routing_7d"],
                {
                    "tier1_preset": 0,
                    "tier2_rag": 0,
                    "clarify": 0,
                    "staff_fallback": 0,
                    "other": 0,
                    "total": 0,
                    "auto_rate_pct": None,
                },
            )
            self.assertEqual(
                empty["batches"],
                {"open": 0, "processing": 0, "queued": 0, "flushed": 0, "active_total": 0},
            )
            self.assertEqual(empty["open_cases"], {"total": 0, "emergency": 0, "staff_todo": 0})
            self.assertEqual(empty["recent_alerts"], [])

            # Populate prior 7-day window (2 events on 11/18 and 11/21).
            for idx, ep in enumerate(
                [self._epoch_utc8(2026, 11, 18, 10, 0), self._epoch_utc8(2026, 11, 21, 23, 30)],
                start=1,
            ):
                store.ingest_event(
                    {"to_user": "gh_lib", "from_user": f"o_prior_{idx}", "msg_type": "text", "msg_id": f"pr{idx}", "content": "你好"},
                    classify_message("text", "你好"),
                    received_at_epoch=ep,
                )

            # Populate last 7 days:
            # 11/22: question (flushed)
            r_q1 = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_secret_u1", "msg_type": "text", "msg_id": "d1", "content": "保密问题一"},
                classify_message("text", "保密问题一"),
                received_at_epoch=self._epoch_utc8(2026, 11, 22, 11, 0),
            )
            store.flush_batch(r_q1.batch.batch_id, now_epoch=self._epoch_utc8(2026, 11, 22, 11, 1))

            # 11/25: feedback + unsupported
            store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_secret_u2", "msg_type": "text", "msg_id": "d2", "content": "建议增加座位"},
                classify_message("text", "建议增加座位"),
                received_at_epoch=self._epoch_utc8(2026, 11, 25, 15, 0),
            )
            store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_secret_u2", "msg_type": "image", "msg_id": "d3", "content": ""},
                classify_message("image", ""),
                received_at_epoch=self._epoch_utc8(2026, 11, 25, 16, 0),
            )

            # 11/28 (today):
            # - 06:15 invalid (extends hourly start to 06)
            store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_secret_u3", "msg_type": "text", "msg_id": "t1", "content": "你好"},
                classify_message("text", "你好"),
                received_at_epoch=self._epoch_utc8(2026, 11, 28, 6, 15),
            )
            # - 10:20 emergency (creates open emergency case + alert)
            r_em = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_secret_emerg", "msg_type": "text", "msg_id": "t2", "content": "绝密紧急求助内容我被锁在图书馆了"},
                classify_message("text", "绝密紧急求助内容我被锁在图书馆了"),
                received_at_epoch=self._epoch_utc8(2026, 11, 28, 10, 20),
            )
            # - 14:10 gray_enroll
            store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_secret_gray", "msg_type": "text", "msg_id": "t3", "content": "暗号"},
                classify_message("text", "暗号", gray_enroll_keyword="暗号"),
                received_at_epoch=self._epoch_utc8(2026, 11, 28, 14, 10),
            )
            # - 19:05 question (stays open batch, extends hourly end to 19)
            store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_secret_open", "msg_type": "text", "msg_id": "t4", "content": "绝密读者问题"},
                classify_message("text", "绝密读者问题"),
                received_at_epoch=self._epoch_utc8(2026, 11, 28, 19, 5),
            )

            # Staff todo case (open) for open_cases split & triage fallback alert.
            todo_case = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_secret_todo",
                summary="绝密待办摘要",
                latest_message="绝密待办正文",
                now_epoch=self._epoch_utc8(2026, 11, 28, 11, 0),
            )

            # Outbound replies: 1 yesterday (sent), 3 today (sent, shadow, failed with errcode 45015, failed without errcode).
            store.record_outbound_reply(
                account_id="gh_lib",
                reader_id="o_secret_u1",
                trigger_kind="triage",
                trigger_ref_id=r_q1.batch.batch_id,
                content="yesterday",
                delivery_mode="direct_https",
                status="sent",
                now_epoch=self._epoch_utc8(2026, 11, 27, 12, 0),
            )
            store.record_outbound_reply(
                account_id="gh_lib",
                reader_id="o_secret_u1",
                trigger_kind="triage",
                trigger_ref_id=r_q1.batch.batch_id,
                content="today sent",
                delivery_mode="direct_https",
                status="sent",
                now_epoch=self._epoch_utc8(2026, 11, 28, 9, 0),
            )
            store.record_outbound_reply(
                account_id="gh_lib",
                reader_id="o_secret_u2",
                trigger_kind="triage",
                trigger_ref_id=r_q1.batch.batch_id,
                content="today shadow",
                delivery_mode="shadow",
                status="shadow",
                now_epoch=self._epoch_utc8(2026, 11, 28, 9, 30),
            )
            store.record_outbound_reply(
                account_id="gh_lib",
                reader_id="o_secret_fail1",
                trigger_kind="triage",
                trigger_ref_id=r_q1.batch.batch_id,
                content="绝密失败回复1",
                delivery_mode="direct_https",
                status="failed",
                errcode=45015,
                errmsg="response time out",
                now_epoch=self._epoch_utc8(2026, 11, 28, 12, 5),
            )
            store.record_outbound_reply(
                account_id="gh_lib",
                reader_id="o_secret_fail2",
                trigger_kind="triage",
                trigger_ref_id=r_q1.batch.batch_id,
                content="绝密失败回复2",
                delivery_mode="direct_https",
                status="failed",
                errcode=None,
                errmsg="TimeoutError",
                now_epoch=self._epoch_utc8(2026, 11, 28, 13, 15),
            )

            # Triage runs across all 5 routing buckets + 3 fallback runs to verify alert cap=5.
            triage_specs = [
                ("exact_alias", None, self._epoch_utc8(2026, 11, 23, 10, 0)),
                ("decision_preset", None, self._epoch_utc8(2026, 11, 24, 10, 0)),
                ("tier2_short", None, self._epoch_utc8(2026, 11, 25, 10, 0)),
                ("tier2_long", None, self._epoch_utc8(2026, 11, 26, 10, 0)),
                ("decision_clarify", None, self._epoch_utc8(2026, 11, 27, 10, 0)),
                ("tier2_staff", todo_case.case_id, self._epoch_utc8(2026, 11, 28, 11, 10)),
                ("clarify_limit_fallback", todo_case.case_id, self._epoch_utc8(2026, 11, 28, 12, 30)),
                ("staff_case_appended", todo_case.case_id, self._epoch_utc8(2026, 11, 28, 14, 0)),
                ("custom_experimental", None, self._epoch_utc8(2026, 11, 28, 14, 15)),
                # Outside 7d window -> excluded from routing_7d.
                ("exact_alias", None, self._epoch_utc8(2026, 11, 19, 10, 0)),
            ]
            for stage, cid, ep in triage_specs:
                store.record_triage_run(
                    batch_id=r_q1.batch.batch_id,
                    account_id="gh_lib",
                    reader_id="o_secret_triage",
                    generation=1,
                    clarified_already=False,
                    stage_path=stage,
                    reply_preview="绝密回复预览",
                    staff_case_id=cid,
                    now_epoch=ep,
                )

            # Menu event pushes (Event=VIEW) must be excluded from reader message charts and counted separately.
            for idx in range(3):
                store.ingest_event(
                    {"to_user": "gh_lib", "from_user": f"o_secret_menu_{idx}", "msg_type": "event", "event": "VIEW", "content": ""},
                    classify_message("event", "", event="VIEW"),
                    received_at_epoch=self._epoch_utc8(2026, 11, 28, 12, idx),
                )

            data = store.dashboard_admin_analytics(now_epoch=now_ep)
            self.assertEqual(data["inbound_7d_total"], 7)
            self.assertEqual(data["inbound_7d_avg"], 1.0)
            self.assertEqual(data["inbound_today_total"], 4)
            self.assertEqual(data["inbound_all_total"], 9)
            self.assertEqual(data["menu_events_7d"], 3)
            self.assertEqual(data["menu_events_today"], 3)
            self.assertEqual(len(data["recent_triage_runs"]), 10)
            self.assertEqual(data["recent_triage_runs"][0]["stage_path"], "exact_alias")
            self.assertEqual(data["recent_triage_runs"][0]["stage_label"], "Tier 1 精确别名")
            # (7 - 2) / 2 * 100 = 250.0
            self.assertEqual(data["inbound_delta_pct"], 250.0)
            self.assertEqual(data["hourly_range_label"], "06–19h")
            hourly_map = {item["hour"]: item["count"] for item in data["hourly_inbound_today"]}
            self.assertEqual(hourly_map[6], 1)
            self.assertEqual(hourly_map[10], 1)
            self.assertEqual(hourly_map[14], 1)
            self.assertEqual(hourly_map[19], 1)
            self.assertEqual(hourly_map[8], 0)

            self.assertEqual(data["replies_today"], {"sent": 1, "shadow": 1, "failed": 2, "total": 4})
            self.assertEqual(data["replies_all"], {"sent": 2, "shadow": 1, "failed": 2, "total": 5})

            self.assertEqual(
                data["filter_7d"],
                {
                    "question": 2,
                    "feedback": 1,
                    "greeting": 1,
                    "invalid": 0,
                    "unsupported": 1,
                    "emergency": 1,
                    "gray_enroll": 1,
                    "human_request": 0,
                    "total_non_gray": 6,
                },
            )
            # 9 triage runs in 7d: tier1=2, tier2=2, clarify=1, staff_fallback=3, other=1 -> auto_rate = (9-3)/9 = 66.7
            self.assertEqual(
                data["routing_7d"],
                {
                    "tier1_preset": 2,
                    "tier2_rag": 2,
                    "clarify": 1,
                    "staff_fallback": 3,
                    "other": 1,
                    "total": 9,
                    "auto_rate_pct": 66.7,
                },
            )
            self.assertEqual(
                data["batches"],
                {"open": 1, "processing": 0, "queued": 0, "flushed": 1, "active_total": 1},
            )
            self.assertEqual(data["open_cases"], {"total": 2, "emergency": 1, "staff_todo": 1})

            # Recent alerts capped at 5 newest, ordered newest first:
            # 14:00 staff_fallback, 13:15 reply_failed (no errcode), 12:30 staff_fallback, 12:05 reply_failed (45015), 11:10 staff_fallback
            # (10:20 emergency is 6th oldest so pushed out; verify exact order & text)
            self.assertEqual(len(data["recent_alerts"]), 5)
            self.assertEqual(
                [(a["time_hm"], a["kind"], a["badge"], a["severity"], a["text"]) for a in data["recent_alerts"]],
                [
                    ("14:00", "staff_fallback", "馆员兜底", "muted", "自动问答转人工待办处理"),
                    ("13:15", "reply_failed", "发信失败", "urgent", "微信客服接口请求失败"),
                    ("12:30", "staff_fallback", "馆员兜底", "muted", "自动问答转人工待办处理"),
                    ("12:05", "reply_failed", "发信失败", "urgent", "微信客服接口请求失败 (45015)"),
                    ("11:10", "staff_fallback", "馆员兜底", "muted", "自动问答转人工待办处理"),
                ],
            )
            # An unconfirmed emergency reply still shows only the incident registration.
            unconfirmed_epoch = self._epoch_utc8(2026, 11, 28, 14, 29)
            unconfirmed_emergency = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_secret_emerg_unknown", "msg_type": "text", "msg_id": "t_em_unknown", "content": "有人晕倒了"},
                classify_message("text", "有人晕倒了"),
                received_at_epoch=unconfirmed_epoch,
            )
            store.record_outbound_reply(
                account_id="gh_lib", reader_id="o_secret_emerg_unknown", trigger_kind="emergency",
                trigger_ref_id=unconfirmed_emergency.staff_case_id, content="紧急联系方式", delivery_mode="direct_https",
                status="unknown", now_epoch=unconfirmed_epoch,
            )
            unconfirmed = store.dashboard_admin_analytics(now_epoch=now_ep)["recent_alerts"]
            self.assertEqual(next(alert for alert in unconfirmed if alert["kind"] == "emergency")["text"], "收到紧急情况登记")

            # A newer emergency with a confirmed reply retains the existing alert wording.
            emergency = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_secret_emerg2", "msg_type": "text", "msg_id": "t_em2", "content": "三楼有人晕倒了"},
                classify_message("text", "三楼有人晕倒了"),
                received_at_epoch=self._epoch_utc8(2026, 11, 28, 14, 30),
            )
            store.record_outbound_reply(
                account_id="gh_lib", reader_id="o_secret_emerg2", trigger_kind="emergency",
                trigger_ref_id=emergency.staff_case_id, content="紧急联系方式", delivery_mode="direct_https",
                status="sent", now_epoch=self._epoch_utc8(2026, 11, 28, 14, 30),
            )
            data2 = store.dashboard_admin_analytics(now_epoch=now_ep)
            self.assertEqual(data2["recent_alerts"][0]["kind"], "emergency")
            self.assertEqual(data2["recent_alerts"][0]["badge"], "紧急事件")
            self.assertEqual(data2["recent_alerts"][0]["severity"], "urgent")
            self.assertEqual(data2["recent_alerts"][0]["text"], "收到紧急情况登记，已回复联系方式")

            # Strict sanitization check: no OpenID or raw reader text anywhere in admin analytics.
            serialized = json.dumps(data2, ensure_ascii=False)
            for forbidden in (
                "o_secret_",
                "保密问题一",
                "绝密紧急求助内容",
                "绝密读者问题",
                "绝密待办",
                "绝密失败回复",
                "绝密回复预览",
                "三楼有人晕倒了",
            ):
                self.assertNotIn(forbidden, serialized)
        finally:
            store.close()

    def test_dashboard_librarian_analytics_empty_populated_and_no_reader_id(self):
        now_ep = self._epoch_utc8(2026, 11, 28, 14, 30)
        clock = FakeClock(now_ep)
        store = SupportStore(self.db_path, merge_enabled=True, clock=clock)
        try:
            empty = store.dashboard_librarian_analytics(now_epoch=now_ep)
            self.assertEqual(empty["snapshot_at_utc8"], "2026-11-28 14:30")
            self.assertEqual(empty["open_emergency"], [])
            self.assertEqual(empty["open_todo"], [])
            self.assertEqual(empty["open_counts"], {"total": 0, "emergency": 0, "staff_todo": 0})
            self.assertEqual(
                empty["wait_buckets"],
                {"emergency": 0, "over_60m": 0, "m30_60": 0, "under_30m": 0},
            )
            self.assertEqual(empty["longest_wait"], {"minutes": 0, "created_hm": "", "summary": ""})
            self.assertEqual(empty["today_stats"], {"created": 0, "closed": 0, "close_rate_pct": None})
            self.assertEqual(
                empty["response_stats"],
                {"avg_minutes": None, "recent_durations": [], "sample_count": 0, "scope": "recent"},
            )
            self.assertEqual(
                empty["latency_buckets"],
                {
                    "le_10m": 0,
                    "m10_20": 0,
                    "m20_30": 0,
                    "gt_30m": 0,
                    "total": 0,
                    "within_30m_pct": None,
                    "scope": "recent",
                },
            )
            self.assertEqual(empty["hourly_range_label"], "09–16h")
            self.assertEqual([h["label"] for h in empty["hourly_pace_today"]], [f"{h:02d}:00" for h in range(9, 17)])
            self.assertEqual(empty["recent_closed"], [])
            self.assertEqual(empty["recent_feedbacks"], [])

            # Yesterday closed case -> test fallback to scope="recent" before any case is closed today.
            c_old = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_hidden_old",
                summary="昨日工单",
                latest_message="昨日问题",
                now_epoch=self._epoch_utc8(2026, 11, 27, 10, 0),
            )
            store.close_staff_case(
                c_old.case_id,
                resolution_note="昨日处理完成",
                now_epoch=self._epoch_utc8(2026, 11, 27, 10, 25),
            )
            recent_fallback = store.dashboard_librarian_analytics(now_epoch=now_ep)
            self.assertEqual(recent_fallback["response_stats"]["scope"], "recent")
            self.assertEqual(recent_fallback["response_stats"]["avg_minutes"], 25.0)
            self.assertEqual(recent_fallback["response_stats"]["recent_durations"], [25])
            self.assertEqual(recent_fallback["latency_buckets"]["scope"], "recent")
            self.assertEqual(recent_fallback["latency_buckets"]["m20_30"], 1)
            self.assertEqual(recent_fallback["latency_buckets"]["within_30m_pct"], 100.0)

            # Open emergency (waiting 85m, created 13:05).
            store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_hidden_emerg", "msg_type": "text", "msg_id": "le1", "content": "我被锁在图书馆了"},
                classify_message("text", "我被锁在图书馆了"),
                received_at_epoch=self._epoch_utc8(2026, 11, 28, 13, 5),
            )

            # Open todo cases across wait buckets:
            # - created 12:30 -> 120m (>=60m) - oldest overall!
            store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_hidden_t1",
                summary="最久等待工单",
                latest_message="储物柜异常",
                now_epoch=self._epoch_utc8(2026, 11, 28, 12, 30),
            )
            # - created 13:45 -> 45m (30..60m)
            store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_hidden_t2",
                summary="中等等待工单",
                latest_message="扣费疑问",
                now_epoch=self._epoch_utc8(2026, 11, 28, 13, 45),
            )
            # - created 14:15 -> 15m (<30m)
            store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_hidden_t3",
                summary="新近工单",
                latest_message="借阅证补办",
                now_epoch=self._epoch_utc8(2026, 11, 28, 14, 15),
            )

            # Closed cases today covering all 4 latency buckets: 8m, 15m, 25m, 40m
            # Also one created at 08:10 (extends hourly_pace_today start to 08).
            closed_specs = [
                (8, 10, 8, 18, "快速处理"),   # 8m (<=10)
                (9, 0, 9, 15, "一般处理"),    # 15m (10..20)
                (10, 0, 10, 25, "中速处理"),  # 25m (20..30)
                (11, 0, 11, 40, "复杂处理"),  # 40m (>30)
            ]
            for idx, (ch, cm, clh, clm, note) in enumerate(closed_specs, start=1):
                c = store.create_staff_case(
                    account_id="gh_lib",
                    reader_id=f"o_hidden_c{idx}",
                    summary=f"今日结案{idx}",
                    latest_message=f"内容{idx}",
                    now_epoch=self._epoch_utc8(2026, 11, 28, ch, cm),
                )
                store.close_staff_case(
                    c.case_id,
                    resolution_note=note,
                    now_epoch=self._epoch_utc8(2026, 11, 28, clh, clm),
                )

            # Feedback record.
            store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_hidden_fb", "msg_type": "text", "msg_id": "lfb1", "content": "建议增加充电口"},
                classify_message("text", "建议增加充电口"),
                received_at_epoch=self._epoch_utc8(2026, 11, 28, 14, 0),
            )

            lib = store.dashboard_librarian_analytics(now_epoch=now_ep)
            self.assertEqual(lib["open_counts"], {"total": 4, "emergency": 1, "staff_todo": 3})
            self.assertEqual(
                lib["wait_buckets"],
                {"emergency": 1, "over_60m": 1, "m30_60": 1, "under_30m": 1},
            )
            # Longest waiting first within open_todo: 120m, 45m, 15m.
            self.assertEqual([c["wait_minutes"] for c in lib["open_todo"]], [120, 45, 15])
            self.assertEqual(lib["open_emergency"][0]["wait_minutes"], 85)
            self.assertEqual(lib["open_emergency"][0]["created_hm"], "13:05")
            self.assertEqual(
                lib["open_emergency"][0]["messages"],
                [{"sender_role": "reader", "content": "我被锁在图书馆了", "created_hm": "13:05"}],
            )
            self.assertEqual(
                lib["longest_wait"],
                {"minutes": 120, "created_hm": "12:30", "summary": "最久等待工单"},
            )

            # Today created = 1 emergency + 3 open todo + 4 closed today = 8; closed today = 4 -> 50.0%
            self.assertEqual(lib["today_stats"], {"created": 8, "closed": 4, "close_rate_pct": 50.0})
            self.assertEqual(
                lib["response_stats"],
                {
                    "avg_minutes": 22.0,
                    "recent_durations": [8, 15, 25, 40],
                    "sample_count": 4,
                    "scope": "today",
                },
            )
            self.assertEqual(
                lib["latency_buckets"],
                {
                    "le_10m": 1,
                    "m10_20": 1,
                    "m20_30": 1,
                    "gt_30m": 1,
                    "total": 4,
                    "within_30m_pct": 75.0,
                    "scope": "today",
                },
            )
            self.assertEqual(lib["hourly_range_label"], "08–16h")
            pace_by_hour = {item["hour"]: item for item in lib["hourly_pace_today"]}
            self.assertEqual((pace_by_hour[8]["created"], pace_by_hour[8]["closed"]), (1, 1))
            self.assertEqual((pace_by_hour[11]["created"], pace_by_hour[11]["closed"]), (1, 1))
            self.assertEqual((pace_by_hour[14]["created"], pace_by_hour[14]["closed"]), (1, 0))

            self.assertEqual(len(lib["recent_closed"]), 5)  # 4 today + 1 yesterday
            self.assertEqual(lib["recent_closed"][0]["summary"], "今日结案4")
            self.assertEqual(lib["recent_closed"][0]["duration_minutes"], 40)
            self.assertEqual(lib["recent_closed"][0]["closed_hm"], "11:40")
            self.assertEqual(len(lib["recent_feedbacks"]), 1)
            self.assertEqual(lib["recent_feedbacks"][0]["content"], "建议增加充电口")
            self.assertEqual(lib["recent_feedbacks"][0]["created_at_utc8"], "2026-11-28 14:00")

            # Strict privacy assertion: NO "reader_id" key and NO reader OpenID anywhere in serialized output.
            serialized = json.dumps(lib, ensure_ascii=False)
            self.assertNotIn("reader_id", serialized)
            self.assertNotIn("o_hidden_", serialized)
        finally:
            store.close()

    def test_cross_reader_reply_isolation_and_batch_case_id_collision_guard(self):
        t0 = self._epoch_utc8(2026, 11, 28, 10, 0)
        clock = FakeClock(t0)
        with SupportStore(self.db_path, merge_enabled=True, clock=clock) as store:
            # Create 4 filler events + 1 target event for Reader A -> Reader A gets seq=5
            for idx in range(4):
                store.ingest_event(
                    {"to_user": "gh_lib", "from_user": "o_filler", "msg_type": "text", "msg_id": f"f{idx}", "content": "你好"},
                    classify_message("text", "你好"),
                )
            ev_a = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_reader_a", "msg_type": "text", "msg_id": "a5", "content": "Reader A 消息"},
                classify_message("text", "Reader A 消息"),
            )
            self.assertEqual(ev_a.seq, 5)

            # Create 5 staff cases so Reader B gets case_id=5!
            for idx in range(4):
                store.create_staff_case(
                    account_id="gh_lib", reader_id=f"o_other_{idx}", summary=f"case {idx}", latest_message="m"
                )
            ev_b = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_reader_b", "msg_type": "text", "msg_id": "b6", "content": "Reader B 工单问题"},
                classify_message("text", "Reader B 工单问题"),
            )
            case_b = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_reader_b",
                summary="Reader B 工单",
                latest_message="Reader B 工单问题",
                source_event_seq=ev_b.seq,
            )
            self.assertEqual(case_b.case_id, 5)

            # Staff sends BOTH staff_case_reply and staff_dashboard_reply to Reader B with trigger_ref_id=5
            clock.advance(30)
            store.record_outbound_reply(
                account_id="gh_lib",
                reader_id="o_reader_b",
                trigger_kind="staff_case_reply",
                trigger_ref_id=case_b.case_id,
                content="给 Reader B 的工单回复",
                delivery_mode="live",
                status="sent",
                operator_username="lib_b",
            )
            store.record_outbound_reply(
                account_id="gh_lib",
                reader_id="o_reader_b",
                trigger_kind="staff_dashboard_reply",
                trigger_ref_id=5,
                content="Reader B 误撞 ref=5",
                delivery_mode="live",
                status="sent",
                operator_username="lib_b",
            )

            inbox_all = {item["seq"]: item for item in store.list_librarian_inbox(limit=20)}
            # Reader A's seq=5 MUST NOT receive Reader B's replies!
            self.assertEqual(inbox_all[ev_a.seq]["staff_replies"], [])
            self.assertEqual(inbox_all[ev_a.seq]["auto_replies"], [])
            self.assertFalse(inbox_all[ev_a.seq]["auto_replied"])

            # Reader B's ev_b (linked to staff_case_id=5) receives staff_case_reply in staff_replies, NOT auto_replies!
            self.assertEqual(
                [r["content"] for r in inbox_all[ev_b.seq]["staff_replies"]],
                ["给 Reader B 的工单回复"],
            )
            self.assertEqual(inbox_all[ev_b.seq]["auto_replies"], [])
            self.assertFalse(inbox_all[ev_b.seq]["auto_replied"])
            # hide_auto_replied=True must NOT hide ev_b because staff_case_reply is manual staff reply, not auto-reply!
            unreplied_seqs = {item["seq"] for item in store.list_librarian_inbox(limit=20, hide_auto_replied=True)}
            self.assertIn(ev_b.seq, unreplied_seqs)

            # Same-reader batch_id vs case_id collision guard in _INBOX_AUTO_REPLY_MATCH_SQL:
            # Reader C has case_id == batch_id, a separate non-case message with that batch_id must NOT match case fallback reply!
            ev_c_noncase = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_reader_c", "msg_type": "text", "msg_id": "c1", "content": "普通问题未转工单"},
                classify_message("text", "普通问题未转工单"),
            )
            assert ev_c_noncase.batch is not None
            target_bid = ev_c_noncase.batch.batch_id
            # Create cases until Reader C owns a staff_case whose case_id equals target_bid (or test via direct case with same id)
            # First ensure a fresh store where batch_id=1 and case_id=1 for same reader collide cleanly:
        with SupportStore(Path(self.tmpdir.name) / "collision.db", merge_enabled=True, clock=clock) as store2:
            ev_m1 = store2.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_same", "msg_type": "text", "msg_id": "s1", "content": "未建工单批次一"},
                classify_message("text", "未建工单批次一"),
            )
            assert ev_m1.batch is not None and ev_m1.batch.batch_id == 1
            store2.flush_batch(1)
            # Separate emergency/todo case for the same reader gets case_id = 1
            case_1 = store2.create_staff_case(
                account_id="gh_lib",
                reader_id="o_same",
                summary="独立工单",
                latest_message="独立工单消息",
            )
            self.assertEqual(case_1.case_id, 1)
            # Fallback reply referencing case_id=1
            store2.record_outbound_reply(
                account_id="gh_lib",
                reader_id="o_same",
                trigger_kind="fallback_staff",
                trigger_ref_id=1,
                content="工单兜底提示",
                delivery_mode="live",
                status="sent",
            )
            inbox_c = {item["seq"]: item for item in store2.list_librarian_inbox(limit=10)}
            # ev_m1 has staff_case_id IS NULL and batch_id=1, but staff_cases(case_id=1) exists for same reader -> MUST NOT collide!
            self.assertEqual(inbox_c[ev_m1.seq]["auto_replies"], [])
            self.assertFalse(inbox_c[ev_m1.seq]["auto_replied"])

    def test_daily_inbound_stats_survives_7day_purge_and_triage_content_fallback(self):
        now_ep = self._epoch_utc8(2026, 11, 28, 14, 0)
        clock = FakeClock(now_ep)
        with SupportStore(self.db_path, merge_enabled=True, retention_seconds=7 * 24 * 3600, clock=clock) as store:
            # 2 prior-7d messages (11/19, 11/20) -> older than 7d retention so purge deletes them!
            for idx, day in enumerate((19, 20), start=1):
                store.ingest_event(
                    {"to_user": "gh_lib", "from_user": f"o_p{idx}", "msg_type": "text", "msg_id": f"p{idx}", "content": "你好"},
                    classify_message("text", "你好"),
                    received_at_epoch=self._epoch_utc8(2026, 11, day, 10, 0),
                )
            # 1 event on 11/20 with uppercase msg_type="EVENT" -> MUST NOT increment daily_inbound_stats!
            store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_ev", "msg_type": "EVENT", "event": "VIEW", "content": ""},
                classify_message("event", "", event="VIEW"),
                received_at_epoch=self._epoch_utc8(2026, 11, 20, 12, 0),
            )
            # 4 messages in current 7d window, including a flushed batch whose batch_messages we will purge
            r_old_q = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_q1", "msg_type": "TEXT", "msg_id": "q1", "content": "已归档批次原文"},
                classify_message("text", "已归档批次原文"),
                received_at_epoch=self._epoch_utc8(2026, 11, 20, 15, 0),  # expires before 11/28 14:00
            )
            assert r_old_q.batch is not None
            store.flush_batch(r_old_q.batch.batch_id, now_epoch=self._epoch_utc8(2026, 11, 20, 15, 1))
            run_id = store.record_triage_run(
                batch_id=r_old_q.batch.batch_id,
                account_id="gh_lib",
                reader_id="o_q1",
                generation=1,
                clarified_already=False,
                stage_path="decision_case_followup",
                reply_preview="已补充到原工单",
                now_epoch=self._epoch_utc8(2026, 11, 27, 10, 0),
            )
            store.record_triage_run(
                batch_id=r_old_q.batch.batch_id,
                account_id="gh_lib",
                reader_id="o_q1",
                generation=1,
                clarified_already=False,
                stage_path="fallback_case_followup",
                reply_preview="降级追加",
                now_epoch=self._epoch_utc8(2026, 11, 28, 10, 0),
            )
            for idx in range(6):
                store.ingest_event(
                    {"to_user": "gh_lib", "from_user": f"o_cur{idx}", "msg_type": "text", "msg_id": f"c{idx}", "content": "本周消息"},
                    classify_message("text", "本周消息"),
                    received_at_epoch=self._epoch_utc8(2026, 11, 26, 10, idx),
                )

            # Purge expired (>7d) events: wipes prior 3 non-event messages + 1 event + r_old_q's batch_messages!
            purged = store.purge_expired_events(now_epoch=now_ep)
            self.assertEqual(purged, 4)

            # Default include_triage_content=False omits reader_text & reply_preview, yet preserves prior_7d delta!
            # Prior 7d had 3 non-event messages (2 + r_old_q), current 7d has 6 -> delta = (6-3)/3*100 = 100.0%
            anon = store.dashboard_admin_analytics(now_epoch=now_ep)
            self.assertEqual(anon["inbound_7d_total"], 6)
            self.assertEqual(anon["inbound_all_total"], 9)
            self.assertEqual(anon["inbound_delta_pct"], 100.0)
            # Both decision_case_followup and fallback_case_followup map to staff_fallback
            self.assertEqual(anon["routing_7d"]["staff_fallback"], 2)
            self.assertEqual(anon["routing_7d"]["other"], 0)
            self.assertNotIn("reader_text", anon["recent_triage_runs"][0])
            self.assertNotIn("reply_preview", anon["recent_triage_runs"][0])

            # include_triage_content=True AND get_triage_run() fall back to merge_batches.merged_text after batch_messages purge!
            full = store.dashboard_admin_analytics(now_epoch=now_ep, include_triage_content=True)
            self.assertEqual(full["recent_triage_runs"][0]["reader_text"], "已归档批次原文")
            self.assertEqual(full["recent_triage_runs"][0]["reply_preview"], "降级追加")
            single = store.get_triage_run(run_id)
            assert single is not None
            self.assertEqual(single["reader_text"], "已归档批次原文")

    def test_notifications_pagination_cursor_never_skips_overflow_items(self):
        clock = FakeClock(1_800_000_000.0)
        with SupportStore(self.db_path, clock=clock) as store:
            boot = store.poll_manual_reply_notifications(after_id=None)
            self.assertFalse(boot["has_more"])
            cursor = boot["latest_id"]

            created_ids = []
            for idx in range(5):
                clock.advance(1)
                c = store.create_staff_case(
                    account_id="gh_lib",
                    reader_id=f"o_notif_{idx}",
                    summary=f"工单 {idx}",
                    latest_message=f"内容 {idx}",
                )
                created_ids.append(c.case_id)

            seen_case_ids: list[int] = []
            page1 = store.poll_manual_reply_notifications(after_id=cursor, limit=2)
            self.assertTrue(page1["has_more"])
            self.assertEqual(len(page1["items"]), 2)
            self.assertEqual(page1["latest_id"], page1["items"][-1]["notification_id"])
            seen_case_ids.extend(item["case_id"] for item in page1["items"])

            page2 = store.poll_manual_reply_notifications(after_id=page1["latest_id"], limit=2)
            self.assertTrue(page2["has_more"])
            self.assertEqual(len(page2["items"]), 2)
            self.assertEqual(page2["latest_id"], page2["items"][-1]["notification_id"])
            seen_case_ids.extend(item["case_id"] for item in page2["items"])

            page3 = store.poll_manual_reply_notifications(after_id=page2["latest_id"], limit=2)
            self.assertFalse(page3["has_more"])
            self.assertEqual(len(page3["items"]), 1)
            seen_case_ids.extend(item["case_id"] for item in page3["items"])

            self.assertEqual(seen_case_ids, created_ids)
            page4 = store.poll_manual_reply_notifications(after_id=page3["latest_id"], limit=2)
            self.assertFalse(page4["has_more"])
            self.assertEqual(page4["items"], [])

    def test_indexes_case_with_messages_schema_downgrade_recovery_and_inbox_retention(self):
        clock = FakeClock(1_800_000_000.0)
        with SupportStore(self.db_path, merge_enabled=True, retention_seconds=3600.0, clock=clock) as store:
            # 1. Verify all 12 new indexes exist
            indexes = {
                str(r["name"])
                for r in store._conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()
            }
            for expected_idx in (
                "idx_staff_case_messages_case_item",
                "idx_staff_case_messages_event_seq",
                "idx_staff_case_messages_sender_item",
                "idx_triage_runs_created",
                "idx_triage_runs_batch",
                "idx_triage_runs_case",
                "idx_staff_cases_status_updated",
                "idx_staff_cases_created",
                "idx_inbound_expires",
                "idx_inbound_received",
                "idx_inbound_batch",
                "idx_outbound_status_created",
            ):
                self.assertIn(expected_idx, indexes)

            # 2. get_staff_case_with_messages + list_staff_cases batch loading
            c1 = store.create_staff_case(account_id="gh_lib", reader_id="o_1", summary="s1", latest_message="m1")
            store.append_staff_case_reply(c1.case_id, "r1", operator_username="op1")
            fetched = store.get_staff_case_with_messages(c1.case_id)
            self.assertIsNotNone(fetched)
            assert fetched is not None
            self.assertEqual(len(fetched["messages"]), 2)
            self.assertEqual(fetched["messages"][1]["content"], "r1")
            self.assertIsNone(store.get_staff_case_with_messages(999999))

            # 3. msg_type normalized to lowercase on ingest
            ev_upper = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_case", "msg_type": "TEXT", "msg_id": "up1", "content": "大写类型消息"},
                classify_message("text", "大写类型消息"),
            )
            self.assertEqual(store.list_events(limit=1)[0]["msg_type"], "text")
            self.assertEqual(store.count_librarian_inbox(), 1)

            # 4. Inbox honors custom retention_seconds (3600s) and omits cutoff when <= 0
            clock.advance(4000.0)
            self.assertEqual(store.count_librarian_inbox(), 0)
            self.assertEqual(store.list_librarian_inbox(), [])

            # 5. The startup recovery page keeps queued batches behind an open batch for the same reader.
            # Create open batch in debounce mode + manually insert a queued batch for same reader
            store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_rec", "msg_type": "text", "msg_id": "rec1", "content": "开放批次"},
                classify_message("text", "开放批次"),
            )
            with store._conn:
                store._conn.execute(
                    """
                    INSERT INTO merge_batches(
                        account_id, reader_id, status,
                        first_received_at_epoch, last_received_at_epoch,
                        quiet_deadline_epoch, max_deadline_epoch, flush_at_epoch,
                        message_count, merged_text, route_stage, generation, preempt_count, preempt_locked
                    ) VALUES ('gh_lib', 'o_rec', 'queued', ?, ?, ?, ?, ?, 1, '排队批次', 'pending', 1, 0, 0)
                    """,
                    (clock.now, clock.now, clock.now, clock.now + 10.0, clock.now),
                )
            recovered = SupportPipeline(store)._load_immediate_page(store.maintenance_epoch, 0, None, (), 4)
            self.assertEqual(recovered, [])
            queued_still = store.list_batches(status="queued")
            self.assertEqual(len(queued_still), 1)
            self.assertEqual(ev_upper.seq, 1)

        # 6. retention_seconds <= 0 omits received_at cutoff in inbox
        with SupportStore(Path(self.tmpdir.name) / "noret.db", retention_seconds=0.0, clock=clock) as store_noret:
            store_noret.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_forever", "msg_type": "text", "msg_id": "nr1", "content": "永久保留消息"},
                classify_message("text", "永久保留消息"),
            )
            clock.advance(30 * 24 * 3600)
            self.assertEqual(store_noret.count_librarian_inbox(), 1)
            self.assertEqual(len(store_noret.list_librarian_inbox()), 1)

        # 7. Schema downgrade guard refuses opening a DB newer than SCHEMA_VERSION
        future_db = Path(self.tmpdir.name) / "future.db"
        conn = sqlite3.connect(future_db)
        conn.execute("CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("INSERT INTO schema_meta(key, value) VALUES('schema_version', ?)", (str(SCHEMA_VERSION + 1),))
        conn.commit()
        conn.close()
        with self.assertRaisesRegex(RuntimeError, "newer than supported version"):
            SupportStore(future_db)
        # Verify version was NOT overwritten!
        conn2 = sqlite3.connect(future_db)
        ver = conn2.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()[0]
        conn2.close()
        self.assertEqual(int(ver), SCHEMA_VERSION + 1)

    def test_permissions_existing_parent_and_no_per_ingest_chmod_syscalls(self):
        existing_dir = Path(self.tmpdir.name) / "preexisting_dir"
        existing_dir.mkdir(mode=0o755)
        os.chmod(existing_dir, 0o755)
        self.assertEqual(stat.S_IMODE(existing_dir.stat().st_mode), 0o755)

        db_file = existing_dir / "support.db"
        clock = FakeClock()
        with SupportStore(db_file, clock=clock) as store:
            # Pre-existing parent directory permissions must NOT be altered; only DB files get 0600.
            self.assertEqual(stat.S_IMODE(existing_dir.stat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE(db_file.stat().st_mode), 0o600)

            # Trigger one write so WAL/SHM definitely exist and lazy check completes.
            store.ingest_event(
                {
                    "to_user": "gh_lib",
                    "from_user": "o_perm_1",
                    "msg_type": "text",
                    "msg_id": "perm-0",
                    "content": "首条消息触发WAL",
                },
                classify_message("text", "首条消息触发WAL"),
            )
            self.assertTrue(store._wal_perms_checked)

            # Subsequent inbound messages must NOT call os.chmod on every ingest_event().
            with patch("support_backend.db.os.chmod") as mock_chmod:
                for idx in range(1, 5):
                    store.ingest_event(
                        {
                            "to_user": "gh_lib",
                            "from_user": f"o_perm_{idx}",
                            "msg_type": "text",
                            "msg_id": f"perm-{idx}",
                            "content": f"测试消息{idx}",
                        },
                        classify_message("text", f"测试消息{idx}"),
                    )
                self.assertEqual(mock_chmod.call_count, 0)

        # Newly created parent directory DOES receive restrictive 0700 mode.
        new_dir = Path(self.tmpdir.name) / "brand_new_state_dir"
        self.assertFalse(new_dir.exists())
        with SupportStore(new_dir / "support.db", clock=clock):
            self.assertEqual(stat.S_IMODE(new_dir.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((new_dir / "support.db").stat().st_mode), 0o600)

    def test_service_monitor_p50_latency_even_and_odd_counts(self):
        now = 1_764_500_000.0
        with SupportStore(Path(self.tmpdir.name) / "p50.db", clock=lambda: now) as store:
            # Even count [100, 5000] -> midpoint average 2550
            store.record_service_health_checks(
                [
                    {
                        "service_key": "wechat_api",
                        "status": "ok",
                        "latency_ms": 100,
                        "checked_at_epoch": now - 120,
                    },
                    {
                        "service_key": "wechat_api",
                        "status": "down",
                        "latency_ms": 5000,
                        "checked_at_epoch": now - 60,
                    },
                ]
            )
            snap_even2 = store.dashboard_service_monitor_snapshot(["wechat_api"], now_epoch=now)
            self.assertEqual(snap_even2["stats_24h_by_service"]["wechat_api"]["p50_latency_ms"], 2550)

            # Odd count [100, 300, 5000] -> exact middle 300
            store.record_service_health_checks(
                [
                    {
                        "service_key": "wechat_api",
                        "status": "ok",
                        "latency_ms": 300,
                        "checked_at_epoch": now - 30,
                    }
                ]
            )
            snap_odd3 = store.dashboard_service_monitor_snapshot(["wechat_api"], now_epoch=now)
            self.assertEqual(snap_odd3["stats_24h_by_service"]["wechat_api"]["p50_latency_ms"], 300)

            # Even count [100, 300, 400, 5000] -> midpoint average 350
            store.record_service_health_checks(
                [
                    {
                        "service_key": "wechat_api",
                        "status": "ok",
                        "latency_ms": 400,
                        "checked_at_epoch": now - 10,
                    }
                ]
            )
            snap_even4 = store.dashboard_service_monitor_snapshot(["wechat_api"], now_epoch=now)
            self.assertEqual(snap_even4["stats_24h_by_service"]["wechat_api"]["p50_latency_ms"], 350)

    def test_daily_inbound_stats_pre_upgrade_backfill_and_mixed_window_per_day_max(self):
        now_ep = self._epoch_utc8(2026, 11, 28, 14, 0)
        clock = FakeClock(now_ep)
        db_file = Path(self.tmpdir.name) / "backfill_mixed.db"

        # 1) Simulate a pre-upgrade DB: inbound_events exist across days, daily_inbound_stats empty, no backfill flag.
        with SupportStore(db_file, clock=clock) as store:
            for idx, (day, hour) in enumerate(((18, 9), (18, 15), (19, 10), (27, 11)), start=1):
                store.ingest_event(
                    {"to_user": "gh_lib", "from_user": f"o_bf_{idx}", "msg_type": "text", "msg_id": f"bf{idx}", "content": "历史消息"},
                    classify_message("text", "历史消息"),
                    received_at_epoch=self._epoch_utc8(2026, 11, day, hour, 0),
                )
            # Event row must NOT be counted during backfill
            store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_ev", "msg_type": "EVENT", "event": "CLICK", "content": ""},
                classify_message("event", "", event="CLICK"),
                received_at_epoch=self._epoch_utc8(2026, 11, 18, 16, 0),
            )
            with store._conn:
                store._conn.execute("DELETE FROM daily_inbound_stats")
                # Seed a higher historical count on 2026-11-19 to verify MAX() preservation on backfill
                store._conn.execute(
                    "INSERT INTO daily_inbound_stats(day_utc8, total_count) VALUES ('2026-11-19', 5)"
                )
                store._conn.execute("DELETE FROM schema_meta WHERE key = 'daily_inbound_stats_backfilled'")

        # Reopen -> one-time idempotent backfill runs automatically
        with SupportStore(db_file, clock=clock) as store2:
            flag = store2._conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'daily_inbound_stats_backfilled'"
            ).fetchone()
            self.assertIsNotNone(flag)
            self.assertEqual(str(flag["value"]), "1")
            stats_rows = {
                str(r["day_utc8"]): int(r["total_count"])
                for r in store2._conn.execute("SELECT day_utc8, total_count FROM daily_inbound_stats").fetchall()
            }
            self.assertEqual(stats_rows["2026-11-18"], 2)
            self.assertEqual(stats_rows["2026-11-19"], 5)  # MAX(5, 1) preserved
            self.assertEqual(stats_rows["2026-11-27"], 1)

            # 2) Mixed-window per-day max:
            # Prior 7d window for 2026-11-28 is 2026-11-15..2026-11-21.
            # Set stats=10 on 11/16 (0 live) and remove stats on 11/20 while inserting 4 live events on 11/20.
            # Per-day max across prior 7d: 11/16=10, 11/18=2, 11/19=5, 11/20=4 -> 21 (NOT max(live_sum=7, stats_sum=17)=17!)
            with store2._conn:
                store2._conn.execute(
                    "INSERT OR REPLACE INTO daily_inbound_stats(day_utc8, total_count) VALUES ('2026-11-16', 10)"
                )
            for idx in range(4):
                store2.ingest_event(
                    {"to_user": "gh_lib", "from_user": f"o_mix_{idx}", "msg_type": "text", "msg_id": f"mix{idx}", "content": "混合窗口"},
                    classify_message("text", "混合窗口"),
                    received_at_epoch=self._epoch_utc8(2026, 11, 20, 10, idx),
                )
            with store2._conn:
                store2._conn.execute("DELETE FROM daily_inbound_stats WHERE day_utc8 = '2026-11-20'")

            analytics = store2.dashboard_admin_analytics(now_epoch=now_ep)
            # Current 7d (11/22..11/28): 11/27 has 1
            self.assertEqual(analytics["inbound_7d_total"], 1)
            # Prior 7d (11/15..11/21): 10 + 2 + 5 + 4 = 21
            # inbound_delta_pct = round((1 - 21) / 21 * 100.0, 1) = -95.2
            self.assertEqual(analytics["inbound_delta_pct"], round((1 - 21) / 21 * 100.0, 1))
            # All-time total = 21 + 1 = 22
            self.assertEqual(analytics["inbound_all_total"], 22)

    def test_inbox_older_closed_case_collision_visibility_and_two_turn_reply_scoping(self):
        t0 = self._epoch_utc8(2026, 11, 28, 10, 0)
        clock = FakeClock(t0)
        db_file = Path(self.tmpdir.name) / "inbox_scoping.db"
        with SupportStore(db_file, merge_enabled=True, clock=clock) as store:
            # 1) Older closed case has case_id=1 (created t0, closed t0+60).
            old_case = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_scoping",
                summary="旧工单",
                latest_message="旧工单问题",
            )
            self.assertEqual(old_case.case_id, 1)
            clock.advance(60)
            store.close_staff_case(old_case.case_id, resolution_note="旧工单已结案", closed_by="lib_a")
            # Old reply tied to old_case before newer message arrives
            store.record_outbound_reply(
                account_id="gh_lib",
                reader_id="o_scoping",
                trigger_kind="fallback_staff",
                trigger_ref_id=1,
                content="旧工单历史兜底提示",
                delivery_mode="live",
                status="sent",
            )

            # Later at t0+3600, reader sends a new message that gets batch_id=1 (staff_case_id IS NULL)
            # and receives a newer legitimate batch-level fallback reply (trigger_ref_id=1).
            clock.advance(3540)
            ev_new = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_scoping", "msg_type": "text", "msg_id": "new_b1", "content": "新批次独立消息"},
                classify_message("text", "新批次独立消息"),
            )
            assert ev_new.batch is not None and ev_new.batch.batch_id == 1
            store.flush_batch(1)
            clock.advance(5)
            store.record_outbound_reply(
                account_id="gh_lib",
                reader_id="o_scoping",
                trigger_kind="fallback_unsupported",
                trigger_ref_id=1,
                content="新批次兜底回复",
                delivery_mode="live",
                status="sent",
            )

            inbox_map = {item["seq"]: item for item in store.list_librarian_inbox(limit=20)}
            # Newer legitimate batch fallback reply MUST be visible (NOT hidden by older closed case_id=1!),
            # and older reply created before ev_new MUST NOT leak onto ev_new.
            self.assertEqual(
                [r["content"] for r in inbox_map[ev_new.seq]["auto_replies"]],
                ["新批次兜底回复"],
            )
            self.assertTrue(inbox_map[ev_new.seq]["auto_replied"])

            # 2) Two-turn staff_case_reply non-duplication (including 2 merged messages in Turn 1):
            clock.advance(60)
            ev_t1a = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_2turn", "msg_type": "text", "msg_id": "t1a", "content": "第一轮消息A"},
                classify_message("text", "第一轮消息A"),
            )
            clock.advance(1)
            ev_t1b = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_2turn", "msg_type": "text", "msg_id": "t1b", "content": "第一轮消息B"},
                classify_message("text", "第一轮消息B"),
            )
            assert ev_t1a.batch is not None and ev_t1b.batch is not None
            self.assertEqual(ev_t1a.batch.batch_id, ev_t1b.batch.batch_id)
            store.flush_batch(ev_t1a.batch.batch_id)
            case_2t = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_2turn",
                summary="多轮工单",
                latest_message="第一轮消息A 第一轮消息B",
                source_batch_id=ev_t1a.batch.batch_id,
            )

            # Staff sends Turn-1 reply
            clock.advance(30)
            store.record_outbound_reply(
                account_id="gh_lib",
                reader_id="o_2turn",
                trigger_kind="staff_case_reply",
                trigger_ref_id=case_2t.case_id,
                content="第一轮馆员回复",
                delivery_mode="live",
                status="sent",
                operator_username="lib_1",
            )
            store.mark_staff_case_replied(case_2t.case_id, "第一轮馆员回复", operator_username="lib_1")

            # Reader sends Turn-2 follow-up in a distinct batch attached to same case
            clock.advance(120)
            ev_t2 = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_2turn", "msg_type": "text", "msg_id": "t2", "content": "还是不行，补充追问"},
                classify_message("text", "还是不行，补充追问"),
            )
            assert ev_t2.batch is not None
            self.assertNotEqual(ev_t2.batch.batch_id, ev_t1a.batch.batch_id)
            store.flush_batch(ev_t2.batch.batch_id)
            store.append_followup_to_staff_case(
                case_2t.case_id,
                merged_text="还是不行，补充追问",
                source_batch_id=ev_t2.batch.batch_id,
            )

            # Staff sends Turn-2 reply
            clock.advance(30)
            store.record_outbound_reply(
                account_id="gh_lib",
                reader_id="o_2turn",
                trigger_kind="staff_case_reply",
                trigger_ref_id=case_2t.case_id,
                content="第二轮馆员回复",
                delivery_mode="live",
                status="sent",
                operator_username="lib_2",
            )

            inbox_2t = {item["seq"]: item for item in store.list_librarian_inbox(limit=20)}
            # Turn-1 merged messages both see ONLY Turn-1 reply (Turn-2 reply must NOT duplicate onto Turn-1!)
            self.assertEqual([r["content"] for r in inbox_2t[ev_t1a.seq]["staff_replies"]], ["第一轮馆员回复"])
            self.assertEqual([r["content"] for r in inbox_2t[ev_t1b.seq]["staff_replies"]], ["第一轮馆员回复"])
            # Turn-2 message sees ONLY Turn-2 reply
            self.assertEqual([r["content"] for r in inbox_2t[ev_t2.seq]["staff_replies"]], ["第二轮馆员回复"])

    def test_decision_emergency_excluded_from_auto_rate_and_labeled_urgent(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            now_ep = self._epoch_utc8(2026, 11, 28, 16, 0)
            store = SupportStore(Path(tmpdir) / "emg_analytics.db", clock=lambda: now_ep)
            self.addCleanup(store.close)

            ev = store.ingest_event(
                {
                    "to_user": "gh_lib",
                    "from_user": "o_reader_emg_dec",
                    "msg_type": "text",
                    "msg_id": "m_emg_dec_1",
                    "content": "四楼天井好像有焦味，工作人员快来看看",
                },
                classify_message("text", "四楼天井好像有焦味，工作人员快来看看"),
                received_at_epoch=now_ep - 120,
            )
            assert ev.batch is not None
            store.flush_batch(ev.batch.batch_id, now_epoch=now_ep - 100)
            emg_case = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_reader_emg_dec",
                summary="四楼天井有焦味",
                latest_message="四楼天井好像有焦味，工作人员快来看看",
                case_kind="emergency",
                now_epoch=now_ep - 90,
            )
            store.record_triage_run(
                batch_id=ev.batch.batch_id,
                account_id="gh_lib",
                reader_id="o_reader_emg_dec",
                generation=1,
                clarified_already=False,
                stage_path="exact_alias",
                decision_route="skipped",
                reply_preview="每日 08:00-22:30 开放。",
                now_epoch=now_ep - 200,
            )
            store.record_triage_run(
                batch_id=ev.batch.batch_id,
                account_id="gh_lib",
                reader_id="o_reader_emg_dec",
                generation=1,
                clarified_already=False,
                stage_path="decision_emergency",
                decision_route="emergency",
                decision_confidence=0.96,
                reply_preview="已记录您的紧急情况，请拨打总服务台电话。",
                staff_case_id=emg_case.case_id,
                now_epoch=now_ep - 90,
            )

            analytics = store.dashboard_admin_analytics(now_epoch=now_ep)
            self.assertEqual(analytics["routing_7d"]["tier1_preset"], 1)
            self.assertEqual(analytics["routing_7d"]["staff_fallback"], 1)
            self.assertEqual(analytics["routing_7d"]["other"], 0)
            self.assertEqual(analytics["routing_7d"]["total"], 2)
            self.assertEqual(analytics["routing_7d"]["auto_rate_pct"], 50.0)
            latest_run = analytics["recent_triage_runs"][0]
            self.assertEqual(latest_run["stage_path"], "decision_emergency")
            self.assertEqual(latest_run["stage_label"], "决策紧急上报")
            self.assertEqual(latest_run["severity"], "urgent")

    def test_pipeline_limits_concurrent_live_triage_executions(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                store = SupportStore(Path(tmp) / "conc.db", merge_enabled=False)
                active = 0
                peak = 0
                completed = 0

                async def slow_triage(outcome):
                    nonlocal active, peak, completed
                    active += 1
                    peak = max(peak, active)
                    await asyncio.sleep(0.05)
                    active -= 1
                    completed += 1
                    return {"ok": True}

                pipeline = SupportPipeline(
                    store,
                    triage_fn=slow_triage,
                    max_concurrent_triage=2,
                )
                await pipeline.start()
                try:
                    for i in range(6):
                        payload = {
                            "to_user": "gh_lib",
                            "from_user": f"o_reader_burst_{i}",
                            "msg_type": "text",
                            "msg_id": f"m_burst_{i}",
                            "content": f"请问静音舱怎么预约 {i}",
                        }
                        res = pipeline.ingest_sync(payload)
                        await pipeline.process_ingest_side_effects(res, payload)
                    await pipeline.wait_for_idle(timeout=5.0)
                finally:
                    await pipeline.stop()
                    store.close()

                self.assertEqual(completed, 6)
                self.assertLessEqual(peak, 2)

        asyncio.run(_run())

    def test_immediate_triage_bounded_backlog_recovers_after_restart(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                db_path = Path(tmp) / "bounded_immediate.db"
                store = SupportStore(db_path, merge_enabled=False)
                first_started = asyncio.Event()
                release_first = asyncio.Event()
                first_starts = 0

                async def blocked_triage(_outcome):
                    nonlocal first_starts
                    first_starts += 1
                    if first_starts == 2:
                        first_started.set()
                    await release_first.wait()

                pipeline = SupportPipeline(store, triage_fn=blocked_triage, max_concurrent_triage=2)
                await pipeline.start()
                try:
                    for i in range(10):
                        payload = {
                            "to_user": "gh_lib",
                            "from_user": f"o_immediate_burst_{i}",
                            "msg_type": "text",
                            "msg_id": f"immediate_burst_{i}",
                            "content": f"即时积压消息 {i}",
                        }
                        result = pipeline.ingest_sync(payload)
                        await pipeline.process_ingest_side_effects(result, payload)
                    await asyncio.wait_for(first_started.wait(), timeout=2.0)
                    self.assertEqual(first_starts, 2)
                    self.assertEqual(len(pipeline._immediate_tasks), 2)
                    self.assertLessEqual(len(pipeline._active_tasks), 2)
                    self.assertEqual(
                        sum(batch["status"] == "processing" for batch in store.list_batches(limit=20)),
                        10,
                    )
                finally:
                    await pipeline.stop(drain_timeout_seconds=0.0)
                    store.close()

                store = SupportStore(db_path, merge_enabled=False)
                recovered_started = asyncio.Event()
                release_recovered = asyncio.Event()
                recovered_starts = 0

                async def recovered_triage(_outcome):
                    nonlocal recovered_starts
                    recovered_starts += 1
                    if recovered_starts == 2:
                        recovered_started.set()
                    await release_recovered.wait()

                pipeline = SupportPipeline(store, triage_fn=recovered_triage, max_concurrent_triage=2)
                await pipeline.start()
                try:
                    await asyncio.wait_for(recovered_started.wait(), timeout=2.0)
                    self.assertEqual(len(pipeline._immediate_tasks), 2)
                    self.assertLessEqual(len(pipeline._active_tasks), 2)
                    release_recovered.set()
                    await pipeline.wait_for_idle(timeout=5.0)
                    self.assertEqual(recovered_starts, 10)
                    batches = store.list_batches(limit=20)
                    self.assertEqual(len(batches), 10)
                    self.assertTrue(all(batch["status"] == "flushed" for batch in batches))
                finally:
                    release_first.set()
                    release_recovered.set()
                    await pipeline.stop()
                    store.close()

        asyncio.run(scenario())

    def test_immediate_triage_cancelled_generation_is_recovered(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                store = SupportStore(Path(tmp) / "cancelled_immediate.db", merge_enabled=False)
                started = asyncio.Event()
                retry_started = asyncio.Event()
                calls = 0

                async def triage(_outcome):
                    nonlocal calls
                    calls += 1
                    if calls == 1:
                        started.set()
                        await asyncio.Future()
                    retry_started.set()

                pipeline = SupportPipeline(store, triage_fn=triage, max_concurrent_triage=1)
                await pipeline.start()
                try:
                    payload = {
                        "to_user": "gh_lib",
                        "from_user": "o_immediate_cancel",
                        "msg_type": "text",
                        "msg_id": "immediate_cancel",
                        "content": "取消后仍须处理",
                    }
                    result = pipeline.ingest_sync(payload)
                    await pipeline.process_ingest_side_effects(result, payload)
                    await asyncio.wait_for(started.wait(), timeout=2.0)
                    pipeline._cancel_batch_task(result.batch.batch_id)
                    await asyncio.wait_for(retry_started.wait(), timeout=2.0)
                    await pipeline.wait_for_idle(timeout=2.0)
                    self.assertEqual(calls, 2)
                    self.assertEqual(store.get_batch(result.batch.batch_id).status, "flushed")
                finally:
                    await pipeline.stop()
                    store.close()

        asyncio.run(scenario())

    def test_immediate_triage_maintenance_does_not_resurrect_cleared_batches(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                store = SupportStore(Path(tmp) / "cleared_immediate.db", merge_enabled=False)
                started = asyncio.Event()

                async def triage(_outcome):
                    started.set()
                    await asyncio.Future()

                pipeline = SupportPipeline(store, triage_fn=triage, max_concurrent_triage=1)
                await pipeline.start()
                try:
                    payload = {
                        "to_user": "gh_lib",
                        "from_user": "o_immediate_clear",
                        "msg_type": "text",
                        "msg_id": "immediate_clear",
                        "content": "清理后不得复活",
                    }
                    result = pipeline.ingest_sync(payload)
                    await pipeline.process_ingest_side_effects(result, payload)
                    await asyncio.wait_for(started.wait(), timeout=2.0)
                    await pipeline.clear_operational_history()
                    await pipeline.wait_for_idle(timeout=2.0)
                    self.assertEqual(store.history_table_counts()["merge_batches"], 0)
                    self.assertEqual(pipeline._immediate_tasks, set())
                    self.assertIsNone(pipeline._immediate_backlog)
                finally:
                    await pipeline.stop()
                    store.close()

        asyncio.run(scenario())

    def test_followup_reads_committed_case_without_blocking_other_readers(self):
        async def scenario(store):
            committing = asyncio.Event()
            release = asyncio.Event()
            other_done = asyncio.Event()
            followup_started = asyncio.Event()
            seen = []

            async def triage(outcome):
                if outcome.batch.merged_text == "补充说明":
                    followup_started.set()
                    seen.append(store.get_latest_active_staff_case("gh_lib", "reader") is not None)
                return outcome.batch.merged_text

            async def commit(outcome, text):
                if text == "第一条消息":
                    committing.set()
                    await release.wait()
                    store.create_staff_case(account_id="gh_lib", reader_id="reader", summary=text,
                                            source_batch_id=outcome.batch.batch_id)
                elif text == "其他读者的问题":
                    other_done.set()

            pipeline = SupportPipeline(store, triage_fn=triage, commit_handler=commit)

            async def send(reader, text):
                payload = {"to_user": "gh_lib", "from_user": reader, "msg_type": "text",
                           "msg_id": text, "content": text}
                await pipeline.process_ingest_side_effects(pipeline.ingest_sync(payload), payload)

            await pipeline.start()
            try:
                await send("reader", "第一条消息")
                await asyncio.wait_for(committing.wait(), timeout=2)
                await send("reader", "补充说明")
                await send("other", "其他读者的问题")
                await asyncio.wait_for(other_done.wait(), timeout=2)
                with self.assertRaises(asyncio.TimeoutError):
                    await asyncio.wait_for(followup_started.wait(), timeout=0.1)
                release.set()
                await pipeline.wait_for_idle(timeout=2)
                self.assertEqual(seen, [True])
            finally:
                release.set()
                await pipeline.stop()

        with SupportStore(self.db_path, merge_enabled=False, defer_case_routing_to_triage=True) as store:
            asyncio.run(scenario(store))

    def test_recover_stale_processing_skips_pending_promoted_batch_during_commit_dispatch(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                clock = FakeClock()
                store = SupportStore(
                    Path(tmp) / "promoted_race.db",
                    merge_enabled=False,
                    max_preempts=0,
                    clock=clock,
                )
                triage1_entered = asyncio.Event()
                release_triage1 = asyncio.Event()
                dispatch1_entered = asyncio.Event()
                release_dispatch1 = asyncio.Event()
                batch2_triage_count = [0]
                batch2_saw_case: list[bool] = []
                committed_order: list[str] = []

                async def staged_triage(outcome):
                    text = outcome.batch.merged_text or ""
                    if text == "第一条消息":
                        triage1_entered.set()
                        await release_triage1.wait()
                    elif text == "第二条排队消息":
                        batch2_triage_count[0] += 1
                        active_case = store.get_latest_active_staff_case("gh_lib", "o_prom_race")
                        batch2_saw_case.append(active_case is not None)
                    return text

                async def staged_commit(outcome, plan):
                    if plan == "第一条消息":
                        dispatch1_entered.set()
                        await release_dispatch1.wait()
                        store.create_staff_case(
                            account_id="gh_lib",
                            reader_id="o_prom_race",
                            summary="第一条工单",
                            latest_message="第一条消息",
                            source_batch_id=outcome.batch.batch_id,
                        )
                    committed_order.append(str(plan))

                pipeline = SupportPipeline(
                    store,
                    triage_fn=staged_triage,
                    commit_handler=staged_commit,
                    stale_processing_grace_seconds=5.0,
                    purge_interval_seconds=0.0,
                )
                await pipeline.start()
                try:
                    p1 = {
                        "to_user": "gh_lib",
                        "from_user": "o_prom_race",
                        "msg_type": "text",
                        "msg_id": "prom_r1",
                        "content": "第一条消息",
                    }
                    p2 = {
                        "to_user": "gh_lib",
                        "from_user": "o_prom_race",
                        "msg_type": "text",
                        "msg_id": "prom_r2",
                        "content": "第二条排队消息",
                    }
                    r1 = pipeline.ingest_sync(p1)
                    await pipeline.process_ingest_side_effects(r1, p1)
                    await asyncio.wait_for(triage1_entered.wait(), timeout=2.0)

                    r2 = pipeline.ingest_sync(p2)
                    self.assertEqual(r2.batch.status, "queued")
                    await pipeline.process_ingest_side_effects(r2, p2)

                    # Advance clock well past stale_processing_grace_seconds before Batch #1 commits.
                    clock.advance(30.0)
                    release_triage1.set()
                    await asyncio.wait_for(dispatch1_entered.wait(), timeout=2.0)

                    # Batch #2 is now `processing` in SQLite, but guarded by _pending_promoted_batches.
                    self.assertEqual(store.get_batch(r2.batch.batch_id).status, "processing")
                    self.assertIn(r2.batch.batch_id, pipeline._pending_promoted_batches)

                    # Stale recovery running mid-dispatch MUST skip the pending promoted batch!
                    respawned = await pipeline.recover_stale_processing_now()
                    self.assertEqual(respawned, 0)
                    await asyncio.sleep(0.03)
                    self.assertEqual(batch2_triage_count[0], 0)

                    # Release Batch #1 dispatch -> Batch #2 spawns once AFTER Batch #1 commits and sees its state.
                    release_dispatch1.set()
                    await pipeline.wait_for_idle(timeout=2.0)
                    self.assertEqual(committed_order, ["第一条消息", "第二条排队消息"])
                    self.assertEqual(batch2_triage_count[0], 1)
                    self.assertEqual(batch2_saw_case, [True])
                    self.assertEqual(pipeline._pending_promoted_batches, set())

                    # Verify stop() clears _pending_promoted_batches even if populated.
                    pipeline._pending_promoted_batches.add(999999)
                finally:
                    await pipeline.stop()
                    self.assertEqual(pipeline._pending_promoted_batches, set())
                    store.close()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
