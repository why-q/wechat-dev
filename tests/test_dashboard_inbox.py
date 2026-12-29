from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path
from support_backend.dashboard_inbox import format_inbox_history_payload, render_inbox
from support_backend.db import SupportStore
from support_backend.filters import classify_message

if __package__:
    from tests._dashboard_inbox_fixtures import (
        _InboxProjectionTestsSupport,
        _inbox_row_count,
        _row_li,
    )
else:
    from _dashboard_inbox_fixtures import (
        _InboxProjectionTestsSupport,
        _inbox_row_count,
        _row_li,
    )

class InboxProjectionTests(_InboxProjectionTestsSupport):
    def test_inbox_polling_reuses_counts_and_keeps_last_page_exact(self):
        with tempfile.TemporaryDirectory() as temp, SupportStore(Path(temp) / "inbox.db") as store:
            for index in range(52):
                store.ingest_event(
                    {"msg_type": "text", "msg_id": str(index), "from_user": f"reader-{index}", "content": "你好"},
                    classify_message(msg_type="text", content="你好"),
                )

            def count_work():
                steps = 0

                def tick():
                    nonlocal steps
                    steps += 1
                    return 0

                store._conn.set_progress_handler(tick, 1)
                try:
                    counts = (
                        store.count_librarian_inbox(group_sessions=True),
                        store.count_librarian_inbox(group_sessions=True, hide_auto_replied=True),
                        store.count_librarian_inbox(group_sessions=True, inbox_filter="hide_replied"),
                    )
                finally:
                    store._conn.set_progress_handler(None, 0)
                self.assertEqual(counts, (52, 52, 52))
                return steps

            initial_work = count_work()
            store.record_system_log(level="info", component="test", event="poll", summary="poll")
            self.assertLess(count_work() * 4, initial_work)
            last_page = render_inbox(store, page=999, inbox_filter="hide_replied")
            self.assertIn('data-inbox-total="52"', last_page)
            self.assertIn("第 2 / 2 页（共 52 个会话）", last_page)
            self.assertEqual(_inbox_row_count(last_page), 2)

    def test_inbox_count_tracks_replies_ignore_clear_and_restore(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "inbox.db"
            backup = Path(temp) / "backup.db"
            with SupportStore(path) as store, SupportStore(path) as writer:
                def counts():
                    return tuple(store.count_librarian_inbox(inbox_filter=mode)
                                 for mode in ("all", "unreplied", "hide_replied"))

                self.assertEqual(counts(), (0, 0, 0))
                seqs = []
                for index in range(3):
                    payload = {"msg_type": "text", "msg_id": str(index), "from_user": "reader", "content": "你好"}
                    decision = classify_message(msg_type="text", content="你好")
                    seqs.append(writer.ingest_event(payload, decision).seq)
                    self.assertTrue(writer.ingest_event(payload, decision).duplicate)
                self.assertEqual(counts(), (3, 3, 3))

                writer.record_outbound_reply(
                    account_id="default", reader_id="reader", trigger_kind="greeting",
                    trigger_ref_id=seqs[0], content="您好", delivery_mode="direct_https", status="sent",
                )
                self.assertEqual(counts(), (3, 2, 2))
                store.record_outbound_reply(
                    account_id="default", reader_id="reader", trigger_kind="staff_dashboard_reply",
                    trigger_ref_id=seqs[1], content="您好", delivery_mode="direct_https", status="sent",
                )
                self.assertEqual(counts(), (3, 2, 1))

                with self.assertRaisesRegex(RuntimeError, "rollback"), store._conn:
                    store._conn.execute(
                        "UPDATE inbound_events SET ignored_at_epoch = 1 WHERE seq = ?", (seqs[2],)
                    )
                    self.assertEqual(counts(), (3, 1, 0))
                    raise RuntimeError("rollback")
                writer.record_outbound_reply(
                    account_id="default", reader_id="reader", trigger_kind="staff_dashboard_reply",
                    trigger_ref_id=seqs[2], content="您好", delivery_mode="direct_https", status="failed",
                )
                self.assertEqual(counts(), (3, 2, 1))
                store.export_sqlite_backup(backup)

                store.ignore_inbox_event(seqs[2], ignored_by="alice")
                self.assertEqual(counts(), (3, 1, 0))
                store.clear_operational_history()
                self.assertEqual(counts(), (0, 0, 0))
                store.restore_from_sqlite(backup)
                self.assertEqual(counts(), (3, 2, 1))

    def test_inbox_count_observes_expiry_and_retention_boundaries_without_writes(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "inbox.db"
            start = 1_800_000_000.0
            now = [start]
            with (
                SupportStore(path, clock=lambda: now[0]) as unbounded,
                SupportStore(path, clock=lambda: now[0], retention_seconds=10) as bounded,
            ):
                decision = classify_message(msg_type="text", content="你好")
                payload = {"msg_type": "text", "from_user": "reader", "content": "你好"}
                old = unbounded.ingest_event(payload, decision)
                self.assertEqual(unbounded.count_librarian_inbox(), 1)
                recent = bounded.ingest_event(payload, decision)
                for age, expected_unbounded, expected_bounded in (
                    (9.5, [recent.seq, old.seq], [recent.seq, old.seq]),
                    (10, [old.seq], [old.seq]),
                    (10.5, [old.seq], []),
                ):
                    now[0] = start + age
                    for store, expected in ((unbounded, expected_unbounded), (bounded, expected_bounded)):
                        self.assertEqual(store.count_librarian_inbox(), len(expected))
                        self.assertEqual([row["seq"] for row in store.list_librarian_inbox()], expected)

    def test_projects_reader_messages_and_pages_by_sequence(self):
        now = [1_800_000_000.0]
        with tempfile.TemporaryDirectory() as temp:
            store = SupportStore(Path(temp) / "inbox.db", merge_enabled=True, clock=lambda: now[0])
            try:
                seqs = []
                private_id = "o_private_<unique>&"
                for index in range(52):
                    content = "<reader> & private"
                    payload = {
                        "transport": "cloud", "msg_type": "text", "event": "",
                        "msg_id": str(index), "from_user": f"{private_id}-{index}", "to_user": "library",
                        "content": content, "create_time": "1800000000",
                    }
                    result = store.ingest_event(payload, classify_message(msg_type="text", content=content), client_ip="")
                    seqs.append(result.seq)
                    store.flush_batch(result.batch.batch_id)
                callback = {"transport": "cloud", "msg_type": "event", "event": "subscribe", "from_user": "reader", "to_user": "library", "content": "", "create_time": "1800000000"}
                store.ingest_event(callback, classify_message(msg_type="event", content="", event="subscribe"), client_ip="")
                no_sender = {"transport": "cloud", "msg_type": "text", "event": "", "from_user": "", "to_user": "library", "content": "synthetic", "create_time": "1800000000"}
                store.ingest_event(no_sender, classify_message(msg_type="text", content="synthetic"), client_ip="")
                first = render_inbox(store)
                self.assertEqual(_inbox_row_count(first), 50)
                self.assertIn("更早私信", first)
                self.assertIn("&lt;reader&gt; &amp; private", first)
                self.assertNotIn(private_id, first)
                self.assertNotIn("o_private_&lt;unique&gt;&amp;", first)
                older = render_inbox(store, before=seqs[2])
                self.assertEqual(_inbox_row_count(older), 2)
                self.assertNotIn("更早私信", older)
                self.assertIn("返回最新", older)
                now[0] += 8 * 24 * 3600
                self.assertEqual(_inbox_row_count(render_inbox(store, before=seqs[2])), 2)
                history = store.get_inbox_message_history(seqs[0])
                self.assertIsNotNone(history)
                formatted = format_inbox_history_payload(history)
                self.assertEqual([item["seq"] for item in formatted["items"] if item["is_current"]], [seqs[0]])
            finally:
                store.close()

    def test_projects_mixed_message_kinds_without_exposing_gray_keyword(self):
        with tempfile.TemporaryDirectory() as temp:
            store = SupportStore(Path(temp) / "mixed.db", clock=lambda: 1_800_000_000.0)
            try:
                keyword = "PRIVATE_ENROLL_TOKEN_73"
                samples = [
                    ("text", "有人晕倒", "emergency"),
                    ("image", "", "unsupported"),
                    ("text", "https://example.invalid/path", "unsupported"),
                    ("text", "建议增加自习室座位", "feedback"),
                    ("text", keyword, "gray_enroll"),
                    ("text", "<b>markup & text</b>", "question"),
                ]
                for index, (kind, text, expected) in enumerate(samples):
                    payload = {
                        "transport": "cloud", "msg_type": kind, "event": "",
                        "msg_id": f"mixed-{index}", "from_user": f"reader-{index}",
                        "to_user": "library", "content": text, "create_time": "1800000000",
                    }
                    decision = classify_message(msg_type=kind, content=text, gray_enroll_keyword=keyword)
                    self.assertEqual(decision.category, expected)
                    store.ingest_event(payload, decision, client_ip="")
                rendered = render_inbox(store)
                self.assertIn("紧急消息", rendered)
                self.assertIn("未回复", rendered)
                self.assertIn("图片消息", rendered)
                self.assertIn("https://example.invalid/path", rendered)
                self.assertIn("建议增加自习室座位", rendered)
                self.assertIn("测试名单口令消息", rendered)
                self.assertNotIn("文本消息", rendered)
                self.assertNotIn(keyword, rendered)
                self.assertIn("&lt;b&gt;markup &amp; text&lt;/b&gt;", rendered)
                self.assertNotIn("<b>markup & text</b>", rendered)
            finally:
                store.close()

    def test_can_reply_opens_same_history_as_message_and_shows_quota_and_staff_log(self):
        now = [1_800_000_000.0]
        with tempfile.TemporaryDirectory() as temp:
            store = SupportStore(Path(temp) / "reply_inbox.db", clock=lambda: now[0])
            try:
                secret_reader = "o_secret_inbox_reader_42"
                payload = {
                    "transport": "cloud",
                    "msg_type": "text",
                    "event": "",
                    "msg_id": "reply-1",
                    "from_user": secret_reader,
                    "to_user": "library",
                    "content": "请问开馆时间是几点？",
                    "create_time": "1800000000",
                }
                res = store.ingest_event(
                    payload,
                    classify_message(msg_type="text", content=payload["content"]),
                    client_ip="",
                )
                store.record_outbound_reply(
                    account_id="library",
                    reader_id=secret_reader,
                    trigger_kind="staff_dashboard_reply",
                    trigger_ref_id=res.seq,
                    content="每天 8:00-22:00 开放。<script>alert(1)</script>",
                    delivery_mode="live",
                    status="sent",
                    operator_username="alice<b>",
                    now_epoch=now[0] + 60,
                )
                now[0] += 3600  # 1 hour elapsed -> 47h left, 1/5 sent

                rendered = render_inbox(store, can_reply=True, active_view="inbox")
                self.assertIn('class="case-row case-row--compact"', rendered)
                self.assertIn('class="inbox-reply-log"', rendered)
                self.assertIn("已回复（alice&lt;b&gt;", rendered)
                self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", rendered)
                row = _row_li(rendered, res.seq)
                history_target = f'data-inbox-history-seq="{res.seq}"'
                self.assertIn(f'class="inbox-text inbox-text--trigger" {history_target}', row)
                self.assertIn(f'{history_target} data-history-reply><span>回复</span>', row)
                self.assertIn('title="剩 47小时 · 已用 1/5 条">剩47小时 · 1/5</span>', row)
                self.assertNotIn('popovertarget=', row)
                self.assertNotIn(f'action="/dashboard/librarian/inbox/{res.seq}/reply"', row)
                self.assertNotIn('name="reply_text"', row)
                self.assertNotIn("文本消息", rendered)
                self.assertNotIn(secret_reader, rendered)
                self.assertNotIn("<script>", rendered)
                self.assertIsNone(re.search(r"\bon[a-z]+\s*=", rendered, re.IGNORECASE))
            finally:
                store.close()

    def test_reply_opens_readonly_history_for_expired_window_and_exhausted_quota(self):
        now = [1_800_000_000.0]
        with tempfile.TemporaryDirectory() as temp:
            store = SupportStore(Path(temp) / "blocked_inbox.db", clock=lambda: now[0])
            try:
                # Reader A: older than 48h
                res_old = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "old-1",
                        "from_user": "o_secret_old_reader",
                        "to_user": "library",
                        "content": "两天前的留言",
                        "create_time": "1800000000",
                    },
                    classify_message(msg_type="text", content="两天前的留言"),
                    client_ip="",
                )
                now[0] += 49 * 3600  # 49h later -> Reader A expired
                # Reader B: fresh message but 5 sent replies -> quota exhausted
                res_full = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "full-1",
                        "from_user": "o_secret_full_reader",
                        "to_user": "library",
                        "content": "刚刚的留言",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="刚刚的留言"),
                    client_ip="",
                )
                for idx in range(5):
                    store.record_outbound_reply(
                        account_id="library",
                        reader_id="o_secret_full_reader",
                        trigger_kind="staff_dashboard_reply",
                        trigger_ref_id=res_full.seq,
                        content=f"回复 #{idx + 1}",
                        delivery_mode="live",
                        status="sent",
                        operator_username="bob",
                        now_epoch=now[0] + idx + 1,
                    )

                rendered = render_inbox(store, can_reply=True)
                for event, compact_quota, quota in (
                    (res_old, "超48小时 · 0/5", "超48小时 · 已用 0/5 条"),
                    (res_full, "已达上限 · 5/5", "已达上限 · 已用 5/5 条"),
                ):
                    row = _row_li(rendered, event.seq)
                    self.assertIn(f'data-inbox-history-seq="{event.seq}" data-history-reply', row)
                    self.assertIn(f'title="{quota}">{compact_quota}</span>', row)
                    self.assertNotIn(f'id="inbox-operation-{event.seq}-reply"', row)
                    history = store.get_inbox_message_history(event.seq)
                    assert history is not None
                    reply = format_inbox_history_payload(history, can_reply=True)["reply"]
                    self.assertTrue(reply["permitted"])
                    self.assertFalse(reply["can_reply"])
                    self.assertIn("请前往微信公众号后台回复", reply["blocked_note"])
                self.assertNotIn("o_secret_", rendered)
            finally:
                store.close()

if __name__ == "__main__":
    from test_dashboard_inbox_auto_reply_filters import InboxProjectionTestsAutoReplyFilters as _InboxProjectionTestsAutoReplyFilters
    from test_dashboard_inbox_paging_and_readonly import InboxProjectionTestsPagingAndReadonly as _InboxProjectionTestsPagingAndReadonly
    from test_dashboard_inbox_shadow_replies import InboxProjectionTestsShadowReplies as _InboxProjectionTestsShadowReplies
    from test_dashboard_inbox_handoff_and_sensitive_cases import InboxProjectionTestsHandoffAndSensitiveCases as _InboxProjectionTestsHandoffAndSensitiveCases
    from test_dashboard_inbox_history_chains import InboxProjectionTestsHistoryChains as _InboxProjectionTestsHistoryChains
    from test_dashboard_inbox_history_routes import InboxProjectionTestsHistoryRoutes as _InboxProjectionTestsHistoryRoutes
    from test_dashboard_inbox_history_permissions import InboxProjectionTestsHistoryPermissions as _InboxProjectionTestsHistoryPermissions
    unittest.main()
