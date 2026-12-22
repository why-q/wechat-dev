from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path

from support_backend.dashboard_inbox import format_inbox_history_payload, render_inbox
from support_backend.db import SupportStore
from support_backend.filters import classify_message


def _inbox_row_count(html: str) -> int:
    return len(re.findall(r'<li\b(?=[^>]*\bdata-inbox-seq="\d+")', html))


def _row_li(html: str, seq: int) -> str:
    match = re.search(rf'<li\b[^>]*id="inbox-{seq}"[^>]*>.*?</li>', html, re.S)
    assert match is not None, f"Missing inbox row for seq={seq}"
    return match.group(0)


class InboxProjectionTests(unittest.TestCase):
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

    def test_auto_reply_badge_record_and_filter(self):
        now = [1_800_000_000.0]
        with tempfile.TemporaryDirectory() as temp:
            store = SupportStore(Path(temp) / "auto_inbox.db", clock=lambda: now[0])
            try:
                # 1) Tier 2 RAG sent reply (batch_id ref)
                res_rag = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "auto-rag",
                        "from_user": "o_secret_rag_reader",
                        "to_user": "library",
                        "content": "图书可以续借几次？",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="图书可以续借几次？"),
                    client_ip="",
                )
                assert res_rag.batch is not None
                store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_secret_rag_reader",
                    trigger_kind="tier2_short",
                    trigger_ref_id=res_rag.batch.batch_id,
                    content="普通图书可续借 1 次。<script>bad()</script>",
                    delivery_mode="direct_https",
                    status="sent",
                    now_epoch=now[0] + 5,
                )

                # 2) Fallback-to-staff sent reply (staff_case_id ref)
                now[0] += 10
                res_handoff = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "auto-handoff",
                        "from_user": "o_secret_handoff_reader",
                        "to_user": "library",
                        "content": "请帮我核实我的借阅异常记录",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="请帮我核实我的借阅异常记录"),
                    client_ip="",
                )
                assert res_handoff.batch is not None
                case = store.create_staff_case(
                    account_id="library",
                    reader_id="o_secret_handoff_reader",
                    summary="核实借阅异常",
                    latest_message="请帮我核实我的借阅异常记录",
                    source_batch_id=res_handoff.batch.batch_id,
                    source_event_seq=res_handoff.seq,
                )
                store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_secret_handoff_reader",
                    trigger_kind="fallback_staff",
                    trigger_ref_id=case.case_id,
                    content="已为您转交馆员人工处理。",
                    delivery_mode="direct_https",
                    status="sent",
                    now_epoch=now[0] + 5,
                )

                # 3) Shadow reply (NOT sent -> must NOT be marked replied or filtered out)
                now[0] += 10
                res_shadow = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "auto-shadow",
                        "from_user": "o_secret_shadow_reader",
                        "to_user": "library",
                        "content": "影子模式下提问闭馆时间",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="影子模式下提问闭馆时间"),
                    client_ip="",
                )
                assert res_shadow.batch is not None
                store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_secret_shadow_reader",
                    trigger_kind="preset_exact",
                    trigger_ref_id=res_shadow.batch.batch_id,
                    content="闭馆时间为 22:00（影子拟回复）。",
                    delivery_mode="shadow",
                    status="shadow",
                    now_epoch=now[0] + 5,
                )

                # 4) Failed auto reply (NOT sent -> must remain when filtering)
                now[0] += 10
                res_failed = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "auto-failed",
                        "from_user": "o_secret_failed_reader",
                        "to_user": "library",
                        "content": "发送失败的提问内容",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="发送失败的提问内容"),
                    client_ip="",
                )
                assert res_failed.batch is not None
                store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_secret_failed_reader",
                    trigger_kind="tier2_long",
                    trigger_ref_id=res_failed.batch.batch_id,
                    content="发送失败的正文记录。",
                    delivery_mode="direct_https",
                    status="failed",
                    now_epoch=now[0] + 5,
                )

                # 5) Unreplied reader message
                now[0] += 10
                store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "auto-unreplied",
                        "from_user": "o_secret_plain_reader",
                        "to_user": "library",
                        "content": "这条消息还没有智能客服回复",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="这条消息还没有智能客服回复"),
                    client_ip="",
                )

                # 6) Feedback auto ack (feedback_id ref)
                now[0] += 10
                res_fb = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "auto-feedback",
                        "from_user": "o_secret_fb_reader",
                        "to_user": "library",
                        "content": "建议三楼增加饮水机",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="建议三楼增加饮水机"),
                    client_ip="",
                )
                store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_secret_fb_reader",
                    trigger_kind="feedback",
                    trigger_ref_id=res_fb.feedback_id,
                    content="感谢您的建议，已记录反馈。",
                    delivery_mode="direct_https",
                    status="sent",
                    now_epoch=now[0] + 5,
                )

                # All view shows badges, records, and filter toggle
                rendered_all = render_inbox(store, can_reply=False, active_view="inbox")
                self.assertIn("全部私信", rendered_all)
                self.assertIn("隐藏智能客服已回复", rendered_all)
                self.assertIn("inbox_filter=unreplied", rendered_all)
                self.assertIn('data-inbox-filter-toggle="1"', rendered_all)
                self.assertIn('data-inbox-filter="all"', rendered_all)
                self.assertIn('data-inbox-filter="unreplied"', rendered_all)
                self.assertIn('data-inbox-count="6"', rendered_all)
                self.assertEqual(rendered_all.count('data-auto-replied="1"'), 2)
                self.assertEqual(rendered_all.count('data-auto-replied="0"'), 4)
                self.assertIn('<summary class="badge good case-state inbox-reply-toggle">智能客服已回复</summary>', rendered_all)
                self.assertIn('<summary class="badge ochre case-state inbox-reply-toggle">智能客服已回复·转人工</summary>', rendered_all)
                self.assertIn('<span class="badge teal case-state">未回复</span>', rendered_all)
                self.assertNotIn("查看智能客服回复", rendered_all)
                self.assertIn("智能客服 · 知识库回答", rendered_all)
                self.assertIn("普通图书可续借 1 次。&lt;script&gt;bad()&lt;/script&gt;", rendered_all)
                self.assertIn("已为您转交馆员人工处理。", rendered_all)
                self.assertIn("智能客服（参考草稿 · 未发送） · 常用模板", rendered_all)
                self.assertIn("闭馆时间为 22:00（影子拟回复）。", rendered_all)
                self.assertIn("智能客服（发送失败） · 知识库详细回答", rendered_all)
                self.assertIn("感谢您的建议，已记录反馈。", rendered_all)
                for seq in (res_rag.seq, res_handoff.seq, res_failed.seq, res_fb.seq):
                    row = re.search(rf'<li\b[^>]*id="inbox-{seq}"[^>]*>.*?</li>', rendered_all, re.S).group(0)
                    self.assertIn(f'<details class="inbox-auto-reply-details" data-inbox-toggle-key="auto-{seq}">', row)
                    self.assertLess(row.index('class="inbox-auto-reply-details"'), row.index('class="inbox-auto-reply-body"'))
                for seq in (res_rag.seq, res_handoff.seq, res_fb.seq):
                    row = re.search(rf'<li\b[^>]*id="inbox-{seq}"[^>]*>.*?</li>', rendered_all, re.S).group(0)
                    self.assertEqual(row.count("智能客服已回复"), 1)
                failed_row = re.search(rf'<li\b[^>]*id="inbox-{res_failed.seq}"[^>]*>.*?</li>', rendered_all, re.S).group(0)
                self.assertIn('inbox-reply-toggle">智能客服发送失败</summary>', failed_row)
                self.assertIn('inbox-reply-toggle">智能客服参考草稿</summary>', rendered_all)
                self.assertNotIn("<script>bad()</script>", rendered_all)
                self.assertNotIn("o_secret_", rendered_all)

                # A handoff notice is visible but does not answer the underlying question.
                rendered_unreplied = render_inbox(
                    store,
                    can_reply=True,
                    active_view="inbox",
                    hide_auto_replied=True,
                )
                self.assertNotIn("图书可以续借几次？", rendered_unreplied)
                handoff_row = re.search(rf'<li\b[^>]*id="inbox-{res_handoff.seq}"[^>]*>.*?</li>', rendered_unreplied, re.S).group(0)
                self.assertIn("请帮我核实我的借阅异常记录", handoff_row)
                self.assertIn("已为您转交馆员人工处理。", handoff_row)
                self.assertIn('data-handled="0"', handoff_row)
                self.assertNotIn("建议三楼增加饮水机", rendered_unreplied)
                self.assertIn("影子模式下提问闭馆时间", rendered_unreplied)
                self.assertIn("发送失败的提问内容", rendered_unreplied)
                self.assertIn("这条消息还没有智能客服回复", rendered_unreplied)
                self.assertIn('data-inbox-count="4"', rendered_unreplied)
                self.assertEqual(rendered_unreplied.count('data-auto-replied="1"'), 0)
                self.assertEqual(rendered_unreplied.count('data-auto-replied="0"'), 4)
                self.assertIn('<input type="hidden" name="inbox_filter" value="unreplied">', rendered_unreplied)
                self.assertNotIn("o_secret_", rendered_unreplied)
            finally:
                store.close()

    def test_hide_auto_replied_filters_in_sql_before_page_limit(self):
        now = [1_800_000_000.0]
        with tempfile.TemporaryDirectory() as temp:
            store = SupportStore(Path(temp) / "sql_filter.db", clock=lambda: now[0])
            try:
                # 3 older unreplied messages
                for idx in range(3):
                    now[0] += 1
                    store.ingest_event(
                        {
                            "transport": "cloud",
                            "msg_type": "text",
                            "event": "",
                            "msg_id": f"unrep-{idx}",
                            "from_user": f"reader-unrep-{idx}",
                            "to_user": "library",
                            "content": f"未回复私信 #{idx}",
                            "create_time": str(int(now[0])),
                        },
                        classify_message(msg_type="text", content=f"未回复私信 #{idx}"),
                        client_ip="",
                    )
                # 52 newer AI-replied messages (exceeds PAGE_SIZE=50)
                for idx in range(52):
                    now[0] += 1
                    res = store.ingest_event(
                        {
                            "transport": "cloud",
                            "msg_type": "text",
                            "event": "",
                            "msg_id": f"rep-{idx}",
                            "from_user": f"reader-rep-{idx}",
                            "to_user": "library",
                            "content": f"已回复私信 #{idx}",
                            "create_time": str(int(now[0])),
                        },
                        classify_message(msg_type="text", content=f"已回复私信 #{idx}"),
                        client_ip="",
                    )
                    assert res.batch is not None
                    store.record_outbound_reply(
                        account_id="library",
                        reader_id=f"reader-rep-{idx}",
                        trigger_kind="preset_exact",
                        trigger_ref_id=res.batch.batch_id,
                        content="标准回答正文",
                        delivery_mode="direct_https",
                        status="sent",
                        now_epoch=now[0] + 1,
                    )

                filtered = store.list_librarian_inbox(limit=50, hide_auto_replied=True)
                self.assertEqual(len(filtered), 3)
                self.assertEqual(
                    [row["content"] for row in filtered],
                    ["未回复私信 #2", "未回复私信 #1", "未回复私信 #0"],
                )
            finally:
                store.close()

    def test_hide_replied_filter_hides_auto_staff_and_ignored_while_keeping_unreplied_and_followups(self):
        now = [1_800_000_000.0]
        with tempfile.TemporaryDirectory() as temp:
            store = SupportStore(Path(temp) / "hide_replied.db", merge_enabled=True, clock=lambda: now[0])
            try:
                def _ingest(msg_id: str, reader_id: str, content: str):
                    now[0] += 1
                    return store.ingest_event(
                        {
                            "transport": "cloud",
                            "msg_type": "text",
                            "event": "",
                            "msg_id": msg_id,
                            "from_user": reader_id,
                            "to_user": "library",
                            "content": content,
                            "create_time": str(int(now[0])),
                        },
                        classify_message(msg_type="text", content=content),
                        client_ip="",
                    )

                # 1) Sent auto-reply (hidden by both unreplied and hide_replied)
                ev_auto = _ingest("hr-auto", "o_hr_auto", "自动回复消息")
                assert ev_auto.batch is not None
                store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_hr_auto",
                    trigger_kind="preset_exact",
                    trigger_ref_id=ev_auto.batch.batch_id,
                    content="已自动解答。",
                    delivery_mode="direct_https",
                    status="sent",
                    now_epoch=now[0] + 1,
                )

                # 2) Direct staff_dashboard_reply (kept by unreplied, hidden by hide_replied)
                ev_staff = _ingest("hr-staff", "o_hr_staff", "馆员直接回复的消息")
                store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_hr_staff",
                    trigger_kind="staff_dashboard_reply",
                    trigger_ref_id=ev_staff.seq,
                    content="馆员已直接回复。",
                    delivery_mode="direct_https",
                    status="sent",
                    operator_username="alice",
                    now_epoch=now[0] + 1,
                )

                # 3) Merged batch sibling where only sibling received staff_dashboard_reply (both hidden)
                ev_b1 = _ingest("hr-b1", "o_hr_batch", "合批第一句")
                ev_b2 = _ingest("hr-b2", "o_hr_batch", "合批第二句")
                assert ev_b1.batch is not None and ev_b2.batch is not None
                self.assertEqual(ev_b1.batch.batch_id, ev_b2.batch.batch_id)
                store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_hr_batch",
                    trigger_kind="staff_dashboard_reply",
                    trigger_ref_id=ev_b2.seq,
                    content="统一回复合批消息。",
                    delivery_mode="direct_https",
                    status="sent",
                    operator_username="alice",
                    now_epoch=now[0] + 1,
                )

                # 4) Multi-turn staff case: earlier turns hidden after staff_case_reply, newer follow-up stays visible
                ev_c1 = _ingest("hr-c1", "o_hr_case", "工单首问")
                assert ev_c1.batch is not None
                store.flush_batch(ev_c1.batch.batch_id)
                case = store.create_staff_case(
                    account_id="library",
                    reader_id="o_hr_case",
                    summary="工单首问",
                    latest_message="工单首问",
                    source_batch_id=ev_c1.batch.batch_id,
                    source_event_seq=ev_c1.seq,
                    now_epoch=now[0] + 1,
                )
                now[0] += 5
                store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_hr_case",
                    trigger_kind="staff_case_reply",
                    trigger_ref_id=case.case_id,
                    content="工单已人工回复。",
                    delivery_mode="direct_https",
                    status="sent",
                    operator_username="bob",
                    now_epoch=now[0],
                )
                now[0] += 10
                ev_c2 = _ingest("hr-c2", "o_hr_case", "工单回复后的新追问")
                assert ev_c2.batch is not None
                store.flush_batch(ev_c2.batch.batch_id)
                store.append_followup_to_staff_case(
                    case.case_id,
                    merged_text="工单回复后的新追问",
                    source_batch_id=ev_c2.batch.batch_id,
                    source_event_seq=ev_c2.seq,
                    now_epoch=now[0] + 1,
                )

                # 5) Ignored message (hidden by both unreplied and hide_replied)
                ev_ign = _ingest("hr-ign", "o_hr_ign", "被忽略的消息")
                self.assertIsNotNone(store.ignore_inbox_event(ev_ign.seq, ignored_by="alice"))

                # 6) Shadow-only message (must stay visible)
                ev_shadow = _ingest("hr-shadow", "o_hr_shadow", "仅影子草稿未发送")
                assert ev_shadow.batch is not None
                store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_hr_shadow",
                    trigger_kind="preset_exact",
                    trigger_ref_id=ev_shadow.batch.batch_id,
                    content="影子草稿",
                    delivery_mode="shadow",
                    status="shadow",
                    now_epoch=now[0] + 1,
                )

                # 7) Failed-only staff reply (must stay visible)
                ev_failed = _ingest("hr-failed", "o_hr_failed", "馆员回复失败的消息")
                store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_hr_failed",
                    trigger_kind="staff_dashboard_reply",
                    trigger_ref_id=ev_failed.seq,
                    content="发送失败记录",
                    delivery_mode="direct_https",
                    status="failed",
                    operator_username="alice",
                    now_epoch=now[0] + 1,
                )

                # 8) Plain unreplied message (must stay visible)
                ev_plain = _ingest("hr-plain", "o_hr_plain", "完全未回复的私信")

                # Cross-reader collision guard: staff_dashboard_reply for another reader with trigger_ref_id=ev_plain.seq
                store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_hr_other_reader",
                    trigger_kind="staff_dashboard_reply",
                    trigger_ref_id=ev_plain.seq,
                    content="其他读者的回复",
                    delivery_mode="direct_https",
                    status="sent",
                    operator_username="alice",
                    now_epoch=now[0] + 1,
                )

                # All view renders all 3 filter pills and staff-replied data attributes
                html_all = render_inbox(store, can_reply=True, active_view="inbox")
                self.assertIn("全部私信", html_all)
                self.assertIn("隐藏智能客服已回复", html_all)
                self.assertIn("隐藏已回复", html_all)
                self.assertIn('data-inbox-filter="all" aria-current="true"', html_all)
                self.assertIn('data-inbox-filter="unreplied"', html_all)
                self.assertIn('data-inbox-filter="hide_replied"', html_all)
                self.assertIn("inbox_filter=hide_replied", html_all)
                self.assertIn('data-staff-replied="1"', html_all)
                self.assertIn('data-staff-replied="0"', html_all)

                # unreplied keeps manual staff replies
                unreplied_seqs = {row["seq"] for row in store.list_librarian_inbox(limit=50, inbox_filter="unreplied")}
                self.assertEqual(
                    unreplied_seqs,
                    {ev_staff.seq, ev_b1.seq, ev_b2.seq, ev_c1.seq, ev_c2.seq, ev_shadow.seq, ev_failed.seq, ev_plain.seq},
                )

                # hide_replied hides auto + staff + ignored, keeps follow-up + shadow + failed + plain
                expected_visible = {ev_c2.seq, ev_shadow.seq, ev_failed.seq, ev_plain.seq}
                hide_replied_rows = store.list_librarian_inbox(limit=50, inbox_filter="hide_replied")
                self.assertEqual({row["seq"] for row in hide_replied_rows}, expected_visible)
                self.assertEqual(store.count_librarian_inbox(inbox_filter="hide_replied"), len(expected_visible))

                html_hide_replied = render_inbox(store, can_reply=True, active_view="inbox", inbox_filter="hide_replied")
                self.assertIn('data-inbox-filter="hide_replied" aria-current="true"', html_hide_replied)
                self.assertIn('data-inbox-count="4"', html_hide_replied)
                self.assertIn('<input type="hidden" name="inbox_filter" value="hide_replied">', html_hide_replied)
                self.assertNotIn("自动回复消息", html_hide_replied)
                self.assertNotIn("馆员直接回复的消息", html_hide_replied)
                self.assertNotIn("合批第一句", html_hide_replied)
                self.assertNotIn("合批第二句", html_hide_replied)
                self.assertIn("工单首问", html_hide_replied)
                self.assertNotIn(f'data-inbox-seq="{ev_c1.seq}"', html_hide_replied)
                self.assertNotIn("被忽略的消息", html_hide_replied)
                self.assertIn("工单回复后的新追问", html_hide_replied)
                self.assertIn("仅影子草稿未发送", html_hide_replied)
                self.assertIn("馆员回复失败的消息", html_hide_replied)
                self.assertIn("完全未回复的私信", html_hide_replied)

                # Empty state when everything is replied
                for seq_id, rid in (
                    (ev_c2.seq, "o_hr_case"),
                    (ev_shadow.seq, "o_hr_shadow"),
                    (ev_failed.seq, "o_hr_failed"),
                    (ev_plain.seq, "o_hr_plain"),
                ):
                    store.record_outbound_reply(
                        account_id="library",
                        reader_id=rid,
                        trigger_kind="staff_dashboard_reply",
                        trigger_ref_id=seq_id,
                        content="全部已回复",
                        delivery_mode="direct_https",
                        status="sent",
                        operator_username="alice",
                        now_epoch=now[0] + 20,
                    )
                html_empty = render_inbox(store, active_view="inbox", inbox_filter="hide_replied")
                self.assertIn("当前没有未回复的读者私信。", html_empty)
                self.assertIn('data-inbox-total="0"', html_empty)
            finally:
                store.close()

    def test_hide_replied_filters_in_sql_before_page_limit(self):
        now = [1_800_000_000.0]
        with tempfile.TemporaryDirectory() as temp:
            store = SupportStore(Path(temp) / "sql_hide_replied.db", clock=lambda: now[0])
            try:
                for idx in range(7):
                    now[0] += 1
                    store.ingest_event(
                        {
                            "transport": "cloud",
                            "msg_type": "text",
                            "event": "",
                            "msg_id": f"hr-old-{idx}",
                            "from_user": f"reader-hr-old-{idx}",
                            "to_user": "library",
                            "content": f"旧未回复私信 #{idx}",
                            "create_time": str(int(now[0])),
                        },
                        classify_message(msg_type="text", content=f"旧未回复私信 #{idx}"),
                        client_ip="",
                    )
                for idx in range(52):
                    now[0] += 1
                    res = store.ingest_event(
                        {
                            "transport": "cloud",
                            "msg_type": "text",
                            "event": "",
                            "msg_id": f"hr-new-{idx}",
                            "from_user": f"reader-hr-new-{idx}",
                            "to_user": "library",
                            "content": f"新馆员已回复私信 #{idx}",
                            "create_time": str(int(now[0])),
                        },
                        classify_message(msg_type="text", content=f"新馆员已回复私信 #{idx}"),
                        client_ip="",
                    )
                    store.record_outbound_reply(
                        account_id="library",
                        reader_id=f"reader-hr-new-{idx}",
                        trigger_kind="staff_dashboard_reply",
                        trigger_ref_id=res.seq,
                        content="已由馆员回复",
                        delivery_mode="direct_https",
                        status="sent",
                        operator_username="alice",
                        now_epoch=now[0] + 1,
                    )

                self.assertEqual(store.count_librarian_inbox(inbox_filter="hide_replied"), 7)
                filtered = store.list_librarian_inbox(limit=50, inbox_filter="hide_replied")
                self.assertEqual(
                    [row["content"] for row in filtered],
                    [f"旧未回复私信 #{idx}" for idx in range(6, -1, -1)],
                )
                paged_html = render_inbox(store, page=1, page_size=5, inbox_filter="hide_replied")
                self.assertIn("inbox_filter=hide_replied", paged_html)
                self.assertIn("inbox_page=2", paged_html)
            finally:
                store.close()

    def test_inbox_paging_survives_new_inbound_messages(self):
        import json
        from html import unescape
        from urllib.parse import urlsplit

        from fastapi import FastAPI

        from support_backend import SupportPipeline
        from support_backend.dashboard import create_dashboard_router
        from tests.test_dashboard import _ASGIClient, _basic_auth

        def row_seqs(html):
            return [int(seq) for seq in re.findall(r'<li\b[^>]*data-inbox-seq="(\d+)"', html)]

        def paging_link(html, label):
            nav = re.search(r'<nav class="inbox-paging"[^>]*>(.*?)</nav>', html, re.S)
            self.assertIsNotNone(nav)
            link = re.search(rf'<a href="([^"]+)">{re.escape(label)}</a>', nav.group(1))
            self.assertIsNotNone(link, label)
            return unescape(link.group(1))

        endpoints = (
            "/dashboard/librarian",
            "/dashboard/librarian/inbox-fragment",
            "/dashboard/librarian/lists-fragment",
        )
        for endpoint in endpoints:
            for mode in ("all", "unreplied", "hide_replied"):
                with self.subTest(endpoint=endpoint, inbox_filter=mode), tempfile.TemporaryDirectory() as temp:
                    with SupportStore(Path(temp) / "paging.db") as store:
                        app = FastAPI()
                        app.state.support_pipeline = SupportPipeline(store, auto_reply_enabled=False)
                        app.include_router(create_dashboard_router(
                            admin_password="paging-password", public_origin="https://dashboard.example",
                        ))
                        client = _ASGIClient(app)
                        headers = {"authorization": _basic_auth("admin", "paging-password")}

                        def request(target):
                            parsed = urlsplit(target)
                            response = client.request("GET", endpoint + "?" + parsed.query, headers=headers)
                            self.assertEqual(response.status_code, 200, response.text)
                            if endpoint.endswith("lists-fragment"):
                                return json.loads(response.text)["inbox_html"]
                            return response.text

                        def ingest(message_id):
                            content = "你好" if message_id == "5" else "分页消息 " + message_id
                            return store.ingest_event(
                                {
                                    "msg_type": "text", "msg_id": message_id,
                                    "to_user": "library", "from_user": "reader-" + message_id,
                                    "content": content,
                                },
                                classify_message(msg_type="text", content=content),
                            ).seq

                        original = [ingest(str(index)) for index in range(14)]
                        store.ignore_inbox_event(original[2], ignored_by="admin")
                        for index, kind in ((5, "greeting"), (9, "staff_dashboard_reply")):
                            store.record_outbound_reply(
                                account_id="library", reader_id=f"reader-{index}", trigger_kind=kind,
                                trigger_ref_id=original[index], content="已回复", delivery_mode="direct_https",
                                status="sent",
                            )
                        hidden = set()
                        if mode != "all":
                            hidden.update((original[2], original[5]))
                        if mode == "hide_replied":
                            hidden.add(original[9])
                        # Successful replies move their conversations above older incoming messages.
                        ordered = [original[9], original[5], *(s for s in reversed(original) if s not in (original[9], original[5]))]
                        expected = [seq for seq in ordered if seq not in hidden]
                        initial_url = f"/dashboard/librarian?view=inbox&show=all&page_size=5&inbox_filter={mode}"
                        html = request(initial_url)
                        visited = []
                        newest = []
                        for page_index in range((len(expected) + 4) // 5):
                            current = expected[page_index * 5:(page_index + 1) * 5]
                            self.assertEqual(row_seqs(html), current)
                            self.assertIn(f'data-inbox-total="{len(expected)}"', html)
                            visited.extend(row_seqs(html))
                            if page_index:
                                previous = request(paging_link(html, "上一页"))
                                previous_seqs = expected[(page_index - 1) * 5:page_index * 5]
                                if page_index == 1:
                                    previous_seqs = [*reversed(newest), *expected][:5]
                                self.assertEqual(row_seqs(previous), previous_seqs)
                            if (page_index + 1) * 5 < len(expected):
                                next_url = paging_link(html, "下一页（更早私信）")
                                newest.extend(ingest(f"new-{page_index}-{index}") for index in range(3))
                                html = request(next_url)
                        self.assertEqual(visited, expected)
                        self.assertNotIn("下一页（更早私信）", html)
                        latest = request(paging_link(html, "返回最新"))
                        self.assertEqual(row_seqs(latest), list(reversed(newest))[:5])
                        self.assertEqual(row_seqs(request(initial_url)), list(reversed(newest))[:5])
                        self.assertIn(f'data-inbox-total="{len(expected) + len(newest)}"', latest)
                        filter_url = re.search(r'<a href="([^"]+)"[^>]*data-inbox-filter="all"', html)
                        self.assertIsNotNone(filter_url)
                        self.assertEqual(row_seqs(request(unescape(filter_url.group(1)))), list(reversed(newest))[:5])

    def test_inbox_first_page_keeps_rows_and_count_at_same_sequence_bound(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "paging.db"
            with SupportStore(path) as store, SupportStore(path) as writer:
                def ingest(index):
                    return writer.ingest_event(
                        {"msg_type": "text", "msg_id": str(index), "from_user": f"reader-{index}", "content": "你好"},
                        classify_message(msg_type="text", content="你好"),
                    ).seq

                original = [ingest(index) for index in range(5)]
                count_inbox = store.count_librarian_inbox

                def count_then_receive(**kwargs):
                    total = count_inbox(**kwargs)
                    ingest(5)
                    return total

                with patch.object(store, "count_librarian_inbox", side_effect=count_then_receive):
                    first = render_inbox(store, page_size=5)
                self.assertEqual(
                    re.findall(r'<li\b[^>]*data-inbox-seq="(\d+)"', first),
                    [str(seq) for seq in reversed(original)],
                )
                self.assertIn('data-inbox-total="5"', first)

                refreshed = render_inbox(store, page_size=5)
                self.assertIn('data-inbox-total="6"', refreshed)
                self.assertIn("下一页（更早私信）", refreshed)
                self.assertNotIn(f'data-inbox-seq="{original[0]}"', refreshed)

    def test_custom_page_size_and_page_navigation(self):
        now = [1_800_000_000.0]
        with tempfile.TemporaryDirectory() as temp:
            store = SupportStore(Path(temp) / "paging_inbox.db", clock=lambda: now[0])
            try:
                for idx in range(55):
                    now[0] += 1
                    store.ingest_event(
                        {
                            "transport": "cloud",
                            "msg_type": "text",
                            "event": "",
                            "msg_id": f"pg-{idx}",
                            "from_user": f"reader-pg-{idx}",
                            "to_user": "library",
                            "content": f"私信消息 #{idx:02d}",
                            "create_time": str(int(now[0])),
                        },
                        classify_message(msg_type="text", content=f"私信消息 #{idx:02d}"),
                        client_ip="",
                    )

                p1 = render_inbox(store, page=1, page_size=20)
                self.assertEqual(_inbox_row_count(p1), 20)
                self.assertIn("第 1 / 3 页（共 55 个会话）", p1)
                self.assertIn("私信消息 #54", p1)
                self.assertNotIn("私信消息 #34", p1)
                self.assertIn("inbox_page=2", p1)
                self.assertIn("page_size=20", p1)
                self.assertNotIn("上一页", p1)

                p2 = render_inbox(store, page=2, page_size=20)
                self.assertEqual(_inbox_row_count(p2), 20)
                self.assertIn("第 2 / 3 页（共 55 个会话）", p2)
                self.assertIn("私信消息 #34", p2)
                self.assertIn("上一页", p2)
                self.assertIn("下一页（更早私信）", p2)

                p3 = render_inbox(store, page=3, page_size=20)
                self.assertEqual(_inbox_row_count(p3), 15)
                self.assertIn("第 3 / 3 页（共 55 个会话）", p3)
                self.assertIn("私信消息 #00", p3)
                self.assertNotIn("下一页（更早私信）", p3)

                p100 = render_inbox(store, page=1, page_size=100)
                self.assertEqual(_inbox_row_count(p100), 55)
                self.assertNotIn('aria-label="私信分页"', p100)

                # Clamping below min (5)
                p_min = render_inbox(store, page=1, page_size=1)
                self.assertEqual(_inbox_row_count(p_min), 5)
            finally:
                store.close()

    def test_unconfirmed_and_unsent_replies_are_not_labeled_as_sent(self):
        for status, label in (("pending", "待发送"), ("sending", "发送中"),
                              ("cancelled", "已取消发送"), ("unknown", "发送结果未确认")):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as temp, SupportStore(Path(temp) / "inbox.db") as store:
                event = store.ingest_event(
                    {"msg_type": "text", "msg_id": "1", "to_user": "lib", "from_user": "reader", "content": "你好"},
                    classify_message(msg_type="text", content="你好"),
                )
                for kind in ("greeting", "staff_dashboard_reply"):
                    store.record_outbound_reply(
                        account_id="lib", reader_id="reader", trigger_kind=kind, trigger_ref_id=event.seq,
                        content="您好！", delivery_mode="direct_https", status=status,
                    )
                html = render_inbox(store, can_reply=False)
                self.assertIn("智能客服" + label, html)
                self.assertIn(label + "（", html)
                self.assertNotIn("已回复（", html)
                history = format_inbox_history_payload(store.get_inbox_message_history(event.seq))
                by_role = {entry["role"]: entry for entry in history["items"]}
                self.assertIn(label, by_role["auto"]["role_label"])
                self.assertEqual(by_role["staff"]["sub_label"], label)

    def test_readonly_shows_history_and_staff_replies_and_handles_malformed_timestamp_and_total_count(self):
        from unittest import mock

        now = [1_800_000_000.0]
        with tempfile.TemporaryDirectory() as temp:
            store = SupportStore(Path(temp) / "inbox_edge.db", clock=lambda: now[0])
            try:
                res = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "edge-1",
                        "from_user": "o_secret_edge_reader",
                        "to_user": "library",
                        "content": "请问借书卡密码怎么改？",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="请问借书卡密码怎么改？"),
                    client_ip="",
                )
                store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_secret_edge_reader",
                    trigger_kind="staff_dashboard_reply",
                    trigger_ref_id=res.seq,
                    content="请携带证件到总服务台重置。",
                    delivery_mode="live",
                    status="sent",
                    operator_username="alice",
                    now_epoch=now[0] + 60,
                )

                readonly_html = render_inbox(store, can_reply=False)
                self.assertIn("已回复（alice", readonly_html)
                self.assertIn("请携带证件到总服务台重置。", readonly_html)
                self.assertIn(f'class="inbox-text inbox-text--trigger" data-inbox-history-seq="{res.seq}"', readonly_html)
                self.assertNotIn('data-history-reply', readonly_html)

                # Passing total_count skips duplicate count_librarian_inbox() query
                with mock.patch.object(
                    store, "count_librarian_inbox", side_effect=AssertionError("should not be called")
                ):
                    reused = render_inbox(store, can_reply=False, total_count=1)
                self.assertIn('data-inbox-total="1"', reused)

                # Malformed activity time falls back cleanly instead of raising ValueError.
                bad_rows = store.list_librarian_inbox(limit=10, group_sessions=True)
                bad_rows[0]["session_activity"] = "not-a-timestamp"
                with mock.patch.object(store, "list_librarian_inbox", return_value=bad_rows):
                    safe_html = render_inbox(store, can_reply=False, total_count=1)
                self.assertIn("not-a-timestamp", safe_html)
            finally:
                store.close()

    def test_shadow_drafts_follow_their_own_message_in_a_shared_batch(self):
        now = [1_800_000_000.0]
        with tempfile.TemporaryDirectory() as temp:
            store = SupportStore(Path(temp) / 'drafts.db', merge_enabled=True, clock=lambda: now[0])
            self.addCleanup(store.close)
            events, drafts = [], []
            for index, text in enumerate(('哪里可以充电？', '自习区有插座吗？')):
                event = store.ingest_event(
                    {'msg_type': 'text', 'msg_id': str(index), 'from_user': 'reader',
                     'to_user': 'library', 'content': text, 'create_time': str(int(now[0]))},
                    classify_message(msg_type='text', content=text), client_ip='',
                )
                events.append(event)
                drafts.append(store.record_outbound_reply(
                    account_id='library', reader_id='reader', trigger_kind='tier2_short',
                    trigger_ref_id=event.batch.batch_id, content=f'草稿{index}',
                    delivery_mode='shadow', status='shadow',
                ))
                now[0] += 1
            self.assertEqual(events[0].batch.batch_id, events[1].batch.batch_id)
            for index, event in enumerate(events):
                row = store.list_librarian_inbox(limit=1, offset=1-index)[0]
                self.assertEqual(row['seq'], event.seq)
                self.assertEqual([r['reply_id'] for r in row['auto_replies']], [drafts[index]])
                self.assertIsNone(store.get_inbox_shadow_reply_target(event.seq, drafts[1-index]))
                self.assertIsNotNone(store.get_inbox_shadow_reply_target(event.seq, drafts[index]))

    def test_shadow_reply_controls_visibility_and_promoted_rendering(self):
        now = [1_800_000_000.0]
        with tempfile.TemporaryDirectory() as temp:
            store = SupportStore(Path(temp) / "shadow_controls.db", clock=lambda: now[0])
            try:
                # 1) Expired (>48h) reader with a shadow reply -> must NOT show send/fill controls
                old_ts = now[0] - (50 * 3600)
                live_ts = now[0]
                now[0] = old_ts
                res_old = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "sh-old",
                        "from_user": "o_secret_old_shadow",
                        "to_user": "library",
                        "content": "两天前的影子提问",
                        "create_time": str(int(old_ts)),
                    },
                    classify_message(msg_type="text", content="两天前的影子提问"),
                    client_ip="",
                )
                assert res_old.batch is not None
                old_reply_id = store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_secret_old_shadow",
                    trigger_kind="preset_exact",
                    trigger_ref_id=res_old.batch.batch_id,
                    content="过期窗口内的影子拟回复。",
                    delivery_mode="shadow",
                    status="shadow",
                    now_epoch=old_ts + 2,
                )

                # 2) Active (within 48h) reader with a shadow reply -> MUST show send/fill controls when can_reply=True
                now[0] = live_ts
                res_live = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "sh-live",
                        "from_user": "o_secret_live_shadow",
                        "to_user": "library",
                        "content": "闭馆时间是几点？",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="闭馆时间是几点？"),
                    client_ip="",
                )
                assert res_live.batch is not None
                live_reply_id = store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_secret_live_shadow",
                    trigger_kind="preset_exact",
                    trigger_ref_id=res_live.batch.batch_id,
                    content="闭馆时间为 22:00。",
                    delivery_mode="shadow",
                    status="shadow",
                    now_epoch=now[0] + 2,
                )

                # Read-only view never renders shadow action controls
                ro_html = render_inbox(store, can_reply=False, active_view="inbox")
                self.assertNotIn("采用并发送", ro_html)
                self.assertNotIn('data-fill-shadow="1"', ro_html)

                # Writable view renders shadow action controls ONLY for active-quota shadow reply
                rw_html = render_inbox(store, can_reply=True, active_view="inbox")
                expected_action = (
                    f'action="/dashboard/librarian/inbox/{res_live.seq}/shadow/{live_reply_id}/send"'
                )
                expired_action = (
                    f'action="/dashboard/librarian/inbox/{res_old.seq}/shadow/{old_reply_id}/send"'
                )
                self.assertIn(expected_action, rw_html)
                self.assertNotIn(expired_action, rw_html)
                self.assertIn('class="shadow-send-details"', rw_html)
                self.assertIn('<input type="hidden" name="confirm" value="yes">', rw_html)
                self.assertEqual(rw_html.count("采用并发送"), 1)
                self.assertEqual(rw_html.count("确认发送"), 1)
                self.assertEqual(rw_html.count('data-fill-shadow="1"'), 1)

                # Target lookup binds strictly to matching event_seq
                self.assertIsNone(store.get_inbox_shadow_reply_target(res_old.seq, live_reply_id))
                target = store.get_inbox_shadow_reply_target(res_live.seq, live_reply_id)
                assert target is not None
                self.assertEqual(target["status"], "shadow")
                self.assertEqual(target["content"], "闭馆时间为 22:00。")

                # Promoting shadow -> sent updates UI, operator audit tag, and hide_auto_replied filter
                self.assertTrue(
                    store.mark_shadow_reply_sent(
                        live_reply_id,
                        delivery_mode="direct_https",
                        errcode=0,
                        duration_ms=42,
                        operator_username="alice",
                        now_epoch=now[0] + 30,
                    )
                )
                # Second promote is a no-op
                self.assertFalse(
                    store.mark_shadow_reply_sent(
                        live_reply_id,
                        delivery_mode="direct_https",
                        errcode=0,
                        operator_username="bob",
                        now_epoch=now[0] + 35,
                    )
                )

                after_html = render_inbox(store, can_reply=True, active_view="inbox")
                self.assertIn("智能客服（alice 确认发送） · 常用模板", after_html)
                self.assertNotIn(expected_action, after_html)
                self.assertEqual(after_html.count("采用并发送"), 0)
                self.assertEqual(after_html.count('data-auto-replied="1"'), 1)

                filtered_html = render_inbox(
                    store,
                    can_reply=True,
                    active_view="inbox",
                    hide_auto_replied=True,
                )
                self.assertNotIn("闭馆时间是几点？", filtered_html)
                self.assertIn("两天前的影子提问", filtered_html)
            finally:
                store.close()

    def test_preset_learned_inbox_rendering_filter_and_shadow_release(self):
        now = [1_800_000_000.0]
        with tempfile.TemporaryDirectory() as temp:
            store = SupportStore(Path(temp) / "preset_learned.db", clock=lambda: now[0])
            try:
                # 1) Whitelisted reader: sent preset_learned reply (batch_id ref)
                res_sent = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "learned-sent",
                        "from_user": "o_secret_learned_sent",
                        "to_user": "library",
                        "content": "请问周末几点开门？",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="请问周末几点开门？"),
                    client_ip="",
                )
                assert res_sent.batch is not None
                store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_secret_learned_sent",
                    trigger_kind="preset_learned",
                    trigger_ref_id=res_sent.batch.batch_id,
                    content="周末 8:00 准时开馆。",
                    delivery_mode="direct_https",
                    status="sent",
                    now_epoch=now[0] + 2,
                )

                # 2) Non-whitelisted reader: shadow preset_learned reply (batch_id ref)
                now[0] += 10
                res_shadow = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "learned-shadow",
                        "from_user": "o_secret_learned_shadow",
                        "to_user": "library",
                        "content": "自习室晚上几点关门？",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="自习室晚上几点关门？"),
                    client_ip="",
                )
                assert res_shadow.batch is not None
                shadow_reply_id = store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_secret_learned_shadow",
                    trigger_kind="preset_learned",
                    trigger_ref_id=res_shadow.batch.batch_id,
                    content="自习室 22:00 闭馆。",
                    delivery_mode="shadow",
                    status="shadow",
                    now_epoch=now[0] + 2,
                )

                # All view renders both sent and shadow preset_learned replies with "快捷词库"
                all_html = render_inbox(store, can_reply=True, active_view="inbox")
                expected_action = (
                    f'action="/dashboard/librarian/inbox/{res_shadow.seq}/shadow/{shadow_reply_id}/send"'
                )
                self.assertIn("智能客服 · 快捷词库", all_html)
                self.assertIn("周末 8:00 准时开馆。", all_html)
                self.assertIn("智能客服（参考草稿 · 未发送） · 快捷词库", all_html)
                self.assertIn("自习室 22:00 闭馆。", all_html)
                self.assertIn(expected_action, all_html)
                self.assertEqual(all_html.count('data-auto-replied="1"'), 1)
                self.assertEqual(all_html.count('data-auto-replied="0"'), 1)
                self.assertEqual(all_html.count("采用并发送"), 1)
                self.assertEqual(all_html.count('data-fill-shadow="1"'), 1)

                # hide_auto_replied=True excludes sent preset_learned and keeps shadow preset_learned
                self.assertEqual(store.count_librarian_inbox(hide_auto_replied=True), 1)
                unreplied_rows = store.list_librarian_inbox(hide_auto_replied=True)
                self.assertEqual([row["seq"] for row in unreplied_rows], [res_shadow.seq])
                self.assertFalse(unreplied_rows[0]["auto_replied"])
                self.assertEqual(
                    [rep["reply_id"] for rep in unreplied_rows[0]["auto_replies"]],
                    [shadow_reply_id],
                )
                unreplied_html = render_inbox(
                    store,
                    can_reply=True,
                    active_view="inbox",
                    hide_auto_replied=True,
                )
                self.assertNotIn("请问周末几点开门？", unreplied_html)
                self.assertIn("自习室晚上几点关门？", unreplied_html)
                self.assertIn(expected_action, unreplied_html)

                # Shadow target lookup binds strictly to matching event_seq
                self.assertIsNone(store.get_inbox_shadow_reply_target(res_sent.seq, shadow_reply_id))
                target = store.get_inbox_shadow_reply_target(res_shadow.seq, shadow_reply_id)
                assert target is not None
                self.assertEqual(target["trigger_kind"], "preset_learned")
                self.assertEqual(target["status"], "shadow")
                self.assertEqual(target["batch_id"], res_shadow.batch.batch_id)
                self.assertEqual(target["content"], "自习室 22:00 闭馆。")

                # Promoting shadow -> sent updates label, removes controls, and hides under hide_auto_replied=True
                self.assertTrue(
                    store.mark_shadow_reply_sent(
                        shadow_reply_id,
                        delivery_mode="direct_https",
                        errcode=0,
                        duration_ms=25,
                        operator_username="alice",
                        now_epoch=now[0] + 20,
                    )
                )
                after_html = render_inbox(store, can_reply=True, active_view="inbox")
                self.assertIn("智能客服（alice 确认发送） · 快捷词库", after_html)
                self.assertNotIn(expected_action, after_html)
                self.assertEqual(after_html.count('data-auto-replied="1"'), 2)
                self.assertEqual(store.count_librarian_inbox(hide_auto_replied=True), 0)
                self.assertEqual(store.list_librarian_inbox(hide_auto_replied=True), [])
            finally:
                store.close()

    def test_shadow_reply_hides_by_default_for_all_message_states(self):
        now = [1_800_000_000.0]
        with tempfile.TemporaryDirectory() as temp:
            store = SupportStore(Path(temp) / "shadow_hide.db", merge_enabled=True, clock=lambda: now[0])
            try:
                # 1) Shadow draft remains available under the closed reply disclosure.
                ev_direct = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "sh-hide-direct",
                        "from_user": "o_reader_direct",
                        "to_user": "library",
                        "content": "请问借书证丢失怎么补办？",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="请问借书证丢失怎么补办？"),
                    client_ip="",
                )
                assert ev_direct.batch is not None
                store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_reader_direct",
                    trigger_kind="preset_exact",
                    trigger_ref_id=ev_direct.batch.batch_id,
                    content="携带校园卡前往总服务台挂失补办。",
                    delivery_mode="shadow",
                    status="shadow",
                    now_epoch=now[0] + 1,
                )
                # A failed staff reply does not remove the shadow draft.
                store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_reader_direct",
                    trigger_kind="staff_dashboard_reply",
                    trigger_ref_id=ev_direct.seq,
                    content="尝试回复失败",
                    delivery_mode="direct_https",
                    status="failed",
                    operator_username="alice",
                    now_epoch=now[0] + 2,
                )

                html_before = render_inbox(store, can_reply=True, can_ignore=True, active_view="inbox")
                li_before = _row_li(html_before, ev_direct.seq)
                self.assertIn("inbox-auto-reply--shadow", li_before)
                self.assertIn(f'<details class="inbox-auto-reply-details" data-inbox-toggle-key="auto-{ev_direct.seq}">', li_before)
                self.assertNotIn("inbox-shadow-collapsed", li_before)
                row_actions = li_before.split('<div class="inbox-row-actions">', 1)[1]
                triggers, menu = row_actions.split(f'<div class="inbox-operations-list" id="inbox-operations-{ev_direct.seq}" popover>', 1)
                menu, dialogs = menu.split("</div>", 1)
                reply_control = f'data-inbox-history-seq="{ev_direct.seq}" data-history-reply'
                self.assertLess(triggers.index(reply_control), triggers.index(f'popovertarget="inbox-operations-{ev_direct.seq}"'))
                self.assertNotIn(reply_control, menu)
                self.assertNotIn("<form", menu)
                self.assertNotIn('type="submit"', menu)
                positions = []
                for removed in ("to-feedback", "transfer"):
                    self.assertNotIn(f'inbox-operation-{ev_direct.seq}-{removed}', row_actions)
                for action in ("ignore", "to-staff"):
                    dialog_id = f"inbox-operation-{ev_direct.seq}-{action}"
                    positions.append(menu.index(f'aria-controls="{dialog_id}"'))
                    dialog = dialogs.split(f'id="{dialog_id}"', 1)[1].split("</dialog>", 1)[0]
                    self.assertIn(f'action="/dashboard/librarian/inbox/{ev_direct.seq}/{action}"', dialog)
                    self.assertIn('type="submit"', dialog)
                self.assertNotIn(f'id="inbox-operation-{ev_direct.seq}-reply"', dialogs)
                self.assertEqual(positions, sorted(positions))
                self.assertNotIn("影子", html_before)

                # A sent manual reply keeps the same closed disclosure.
                store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_reader_direct",
                    trigger_kind="staff_dashboard_reply",
                    trigger_ref_id=ev_direct.seq,
                    content="请携带一卡通到二楼总台办理挂失。",
                    delivery_mode="direct_https",
                    status="sent",
                    operator_username="alice",
                    now_epoch=now[0] + 3,
                )
                html_replied = render_inbox(store, can_reply=True, can_ignore=True, active_view="inbox")
                li_replied = _row_li(html_replied, ev_direct.seq)
                self.assertIn(
                    f'<details class="inbox-auto-reply-details" data-inbox-toggle-key="auto-{ev_direct.seq}">',
                    li_replied,
                )
                self.assertNotIn("inbox-shadow-collapsed", li_replied)
                self.assertIn('<summary class="badge ochre case-state inbox-reply-toggle">智能客服参考草稿</summary>', li_replied)
                self.assertIn("携带校园卡前往总服务台挂失补办。", li_replied)
                self.assertNotIn("影子", html_replied)

                # 2) Ignoring and restoring keep the draft available behind one disclosure.
                now[0] += 20
                ev_ign = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "sh-hide-ign",
                        "from_user": "o_reader_ign",
                        "to_user": "library",
                        "content": "收藏文章转发测试",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="收藏文章转发测试"),
                    client_ip="",
                )
                assert ev_ign.batch is not None
                store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_reader_ign",
                    trigger_kind="fallback_unknown",
                    trigger_ref_id=ev_ign.batch.batch_id,
                    content="如需馆藏帮助请直接说明问题。",
                    delivery_mode="shadow",
                    status="shadow",
                    now_epoch=now[0] + 1,
                )
                self.assertIsNotNone(store.ignore_inbox_event(ev_ign.seq, ignored_by="alice"))
                html_ign = render_inbox(store, can_reply=True, can_ignore=True, active_view="inbox")
                li_ign = _row_li(html_ign, ev_ign.seq)
                self.assertIn('data-ignored="1"', li_ign)
                self.assertIn(f'data-inbox-toggle-key="auto-{ev_ign.seq}"', li_ign)
                self.assertIn('inbox-reply-toggle">智能客服参考草稿</summary>', li_ign)
                self.assertIn('class="badge muted case-state">已忽略</span>', li_ign)
                self.assertIn(f'action="/dashboard/librarian/inbox/{ev_ign.seq}/restore"', li_ign)

                self.assertIsNotNone(store.restore_ignored_inbox_event(ev_ign.seq))
                html_restored = render_inbox(store, can_reply=True, can_ignore=True, active_view="inbox")
                li_restored = _row_li(html_restored, ev_ign.seq)
                self.assertIn('data-ignored="0"', li_restored)
                self.assertIn("inbox-auto-reply--shadow", li_restored)
                self.assertNotIn("inbox-shadow-collapsed", li_restored)

                # 3) Only the final message of a merged batch owns its draft.
                now[0] += 20
                ev_b1 = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "sh-hide-b1",
                        "from_user": "o_reader_batch",
                        "to_user": "library",
                        "content": "请问",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="请问"),
                    client_ip="",
                )
                now[0] += 1
                ev_b2 = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "sh-hide-b2",
                        "from_user": "o_reader_batch",
                        "to_user": "library",
                        "content": "论文查重怎么预约？",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="论文查重怎么预约？"),
                    client_ip="",
                )
                assert ev_b1.batch is not None and ev_b2.batch is not None
                self.assertEqual(ev_b1.batch.batch_id, ev_b2.batch.batch_id)
                store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_reader_batch",
                    trigger_kind="tier2_short",
                    trigger_ref_id=ev_b1.batch.batch_id,
                    content="查重服务可通过学科服务预约。",
                    delivery_mode="shadow",
                    status="shadow",
                    now_epoch=now[0] + 2,
                )
                store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_reader_batch",
                    trigger_kind="staff_dashboard_reply",
                    trigger_ref_id=ev_b2.seq,
                    content="请发邮件至查重邮箱预约。",
                    delivery_mode="direct_https",
                    status="sent",
                    operator_username="bob",
                    now_epoch=now[0] + 3,
                )
                html_batch = render_inbox(store, can_reply=True, active_view="inbox")
                self.assertNotIn(f'id="inbox-{ev_b1.seq}"', html_batch)
                grouped = _row_li(html_batch, ev_b2.seq)
                self.assertIn("请问", grouped)
                self.assertIn("论文查重怎么预约？", grouped)
                self.assertEqual(grouped.count(f'data-inbox-toggle-key="auto-{ev_b2.seq}"'), 1)

                # 4) Each draft stays with its own turn; only the newest draft has a list disclosure.
                now[0] += 30
                ev_c1 = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "sh-hide-c1",
                        "from_user": "o_reader_case",
                        "to_user": "library",
                        "content": "我的借阅记录有异常",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="我的借阅记录有异常"),
                    client_ip="",
                )
                assert ev_c1.batch is not None
                store.flush_batch(ev_c1.batch.batch_id)
                case = store.create_staff_case(
                    account_id="library",
                    reader_id="o_reader_case",
                    summary="借阅记录异常",
                    latest_message="我的借阅记录有异常",
                    source_batch_id=ev_c1.batch.batch_id,
                    source_event_seq=ev_c1.seq,
                    now_epoch=now[0] + 1,
                )
                store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_reader_case",
                    trigger_kind="fallback_staff",
                    trigger_ref_id=case.case_id,
                    content="已转交馆员核查您的借阅记录。",
                    delivery_mode="shadow",
                    status="shadow",
                    now_epoch=now[0] + 2,
                )
                now[0] += 20
                ev_c2 = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "sh-hide-c2",
                        "from_user": "o_reader_case",
                        "to_user": "library",
                        "content": "补充一下学号是 2024001",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="补充一下学号是 2024001"),
                    client_ip="",
                )
                assert ev_c2.batch is not None
                store.flush_batch(ev_c2.batch.batch_id)
                store.append_followup_to_staff_case(
                    case.case_id,
                    merged_text="补充一下学号是 2024001",
                    source_batch_id=ev_c2.batch.batch_id,
                    source_event_seq=ev_c2.seq,
                    now_epoch=now[0] + 1,
                )
                store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_reader_case",
                    trigger_kind="staff_case_reply",
                    trigger_ref_id=case.case_id,
                    content="已为您核查并消除异常记录。",
                    delivery_mode="direct_https",
                    status="sent",
                    operator_username="alice",
                    now_epoch=now[0] + 5,
                )
                # A new follow-up after the librarian reply keeps its shadow draft collapsed.
                now[0] += 30
                ev_c3 = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "sh-hide-c3",
                        "from_user": "o_reader_case",
                        "to_user": "library",
                        "content": "另外请问欠费怎么交？",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="另外请问欠费怎么交？"),
                    client_ip="",
                )
                assert ev_c3.batch is not None
                store.flush_batch(ev_c3.batch.batch_id)
                store.append_followup_to_staff_case(
                    case.case_id,
                    merged_text="另外请问欠费怎么交？",
                    source_batch_id=ev_c3.batch.batch_id,
                    source_event_seq=ev_c3.seq,
                    now_epoch=now[0] + 1,
                )
                store.record_outbound_reply(
                    account_id="library",
                    reader_id="o_reader_case",
                    trigger_kind="fallback_staff",
                    trigger_ref_id=case.case_id,
                    content="已补充转交馆员为您说明缴费流程。",
                    delivery_mode="shadow",
                    status="shadow",
                    now_epoch=now[0] + 2,
                )

                inbox_by_seq = {item["seq"]: item for item in store.list_librarian_inbox(limit=20)}
                self.assertTrue(inbox_by_seq[ev_c1.seq]["staff_replied"])
                self.assertTrue(inbox_by_seq[ev_c2.seq]["staff_replied"])
                self.assertFalse(inbox_by_seq[ev_c3.seq]["staff_replied"])
                self.assertEqual(
                    [(reply["status"], reply["content"]) for reply in inbox_by_seq[ev_c1.seq]["auto_replies"]],
                    [("shadow", "已转交馆员核查您的借阅记录。")],
                )
                self.assertEqual(inbox_by_seq[ev_c2.seq]["auto_replies"], [])

                html_case = render_inbox(store, can_reply=True, active_view="inbox")
                self.assertNotIn(f'data-inbox-seq="{ev_c1.seq}"', html_case)
                conversation = _row_li(html_case, ev_c3.seq)
                disclosure = f'<details class="inbox-auto-reply-details" data-inbox-toggle-key="auto-{ev_c3.seq}">'
                self.assertEqual(conversation.count(disclosure), 1)
                self.assertNotIn("已转交馆员核查您的借阅记录。", conversation)
                self.assertEqual(conversation.count("已补充转交馆员为您说明缴费流程。"), 1)
                self.assertNotIn("inbox-shadow-collapsed", conversation)
            finally:
                store.close()

    def test_replying_to_gray_enroll_inbox_item_skips_preset_draft_scan_and_redacts_target(self):
        import asyncio
        import base64
        from types import SimpleNamespace
        from urllib.parse import urlencode, urlsplit

        from fastapi import FastAPI

        from support_backend import PresetCatalog, SupportPipeline, SupportResponder
        from support_backend.auth import PERM_DRAFT_PRESET, PERM_REPLY_READER, PERM_VIEW_WORKBENCH
        from support_backend.dashboard import create_dashboard_router

        def _post(app: FastAPI, target: str, body: bytes, headers: dict[str, str]) -> SimpleNamespace:
            parsed = urlsplit(target)
            raw_headers = [(b"host", b"dashboard.example")]
            raw_headers.extend(
                (k.lower().encode("ascii"), v.encode("utf-8")) for k, v in headers.items()
            )
            scope = {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": "2.3"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "https",
                "path": parsed.path,
                "raw_path": parsed.path.encode("ascii"),
                "query_string": parsed.query.encode("ascii"),
                "root_path": "",
                "headers": raw_headers,
                "client": ("127.0.0.1", 12345),
                "server": ("dashboard.example", 443),
                "state": {},
            }
            response_start: dict[str, object] = {}
            response_body = bytearray()
            delivered = False

            async def receive():
                nonlocal delivered
                if not delivered:
                    delivered = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return {"type": "http.disconnect"}

            async def send(message):
                if message["type"] == "http.response.start":
                    response_start.update(message)
                elif message["type"] == "http.response.body":
                    response_body.extend(message.get("body", b""))

            asyncio.run(app(scope, receive, send))
            resp_headers = {
                k.decode("latin-1").lower(): v.decode("latin-1")
                for k, v in response_start.get("headers", [])
            }
            return SimpleNamespace(
                status_code=response_start["status"],
                headers=resp_headers,
                text=response_body.decode("utf-8", errors="replace"),
            )

        now = [1_800_000_000.0]
        secret_kw = "STU_BETA_2026"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            static_corpus = root / "static_corpus"
            dynamic_presets = root / "dynamic_presets"
            static_corpus.mkdir()
            (static_corpus / "1. 开馆时间.md").write_text(
                '---\nid: "preset_hours"\ntitle: "开馆时间"\naliases:\n  - "开馆时间"\napplicability: "查询开馆时间。"\n---\n每日 08:00-22:30 开放。\n',
                encoding="utf-8",
            )
            store = SupportStore(root / "gray_reply.db", clock=lambda: now[0])
            try:
                sent_messages: list[tuple[str, str]] = []
                llm_calls: list[tuple[str, str]] = []

                def fake_send(to_user: str, content: str) -> dict[str, object]:
                    sent_messages.append((to_user, content))
                    return {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 10}

                def recording_generator(sys_p: str, user_p: str) -> dict[str, object]:
                    llm_calls.append((sys_p, user_p))
                    return {
                        "should_create_draft": True,
                        "mode": "create",
                        "target_preset_id": "",
                        "preset_id": "preset_silent_pod",
                        "title": "静音舱预约",
                        "aliases": ["静音舱", "静音舱怎么预约"],
                        "applicability": "适用于读者咨询图书馆静音舱预约规则与时长。",
                        "body": "静音舱可通过公众号预约系统提前 1 天预约，每次最长 2 小时。",
                        "note": "自动生成草稿。",
                    }

                catalog = PresetCatalog.from_corpus_dirs(static_corpus, dynamic_presets)
                responder = SupportResponder(
                    store=store,
                    preset_catalog=catalog,
                    corpus_dir=static_corpus,
                    dynamic_presets_dir=dynamic_presets,
                )
                pipeline = SupportPipeline(
                    store,
                    send_text_fn=fake_send,
                    auto_reply_enabled=False,
                    gray_enroll_keyword=secret_kw,
                )
                app = FastAPI()
                app.include_router(
                    create_dashboard_router(
                        admin_password="admin-secret-pw",
                        librarian_password="",
                        public_origin="https://dashboard.example",
                        preset_generator_llm_fn=recording_generator,
                    )
                )
                app.state.support_pipeline = pipeline
                app.state.support_responder = responder

                store.create_dashboard_user(
                    username="lib_drafter",
                    display_name="馆员草稿员",
                    password="lib-drafter-pw",
                    role="librarian",
                    permissions=(PERM_VIEW_WORKBENCH, PERM_REPLY_READER, PERM_DRAFT_PRESET),
                )
                basic = "Basic " + base64.b64encode(b"lib_drafter:lib-drafter-pw").decode("ascii")
                post_headers = {
                    "authorization": basic,
                    "content-type": "application/x-www-form-urlencoded",
                    "origin": "https://dashboard.example",
                    "sec-fetch-site": "same-origin",
                }

                gray_decision = classify_message("text", secret_kw, gray_enroll_keyword=secret_kw)
                self.assertEqual(gray_decision.category, "gray_enroll")
                gray_ev = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "gray-1",
                        "from_user": "o_reader_gray_1",
                        "to_user": "library",
                        "content": secret_kw,
                        "create_time": str(int(now[0])),
                    },
                    gray_decision,
                    client_ip="",
                )

                target = store.get_inbox_event_target(gray_ev.seq)
                assert target is not None
                self.assertEqual(target["filter_category"], "gray_enroll")
                self.assertEqual(target["content"], "")
                self.assertNotIn(secret_kw, str(target))

                resp_gray = _post(
                    app,
                    f"/dashboard/librarian/inbox/{gray_ev.seq}/reply",
                    urlencode({"reply_text": "您好，测试权限已生效，欢迎随时提问。"}).encode("utf-8"),
                    post_headers,
                )
                self.assertEqual(resp_gray.status_code, 303)
                self.assertIn("result=replied", resp_gray.headers["location"])
                self.assertEqual(len(sent_messages), 1)
                self.assertEqual(llm_calls, [])
                self.assertEqual(store.list_preset_drafts(limit=50), [])

                # Control: normal question inbox item still triggers preset-draft auto-scan
                now[0] += 5
                q_text = "静音舱怎么预约？"
                q_ev = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "q-1",
                        "from_user": "o_reader_normal_1",
                        "to_user": "library",
                        "content": q_text,
                        "create_time": str(int(now[0])),
                    },
                    classify_message("text", q_text, gray_enroll_keyword=secret_kw),
                    client_ip="",
                )
                resp_q = _post(
                    app,
                    f"/dashboard/librarian/inbox/{q_ev.seq}/reply",
                    urlencode({"reply_text": "静音舱可通过公众号预约系统提前 1 天预约。"}).encode("utf-8"),
                    post_headers,
                )
                self.assertEqual(resp_q.status_code, 303)
                self.assertIn("result=replied", resp_q.headers["location"])
                self.assertEqual(len(llm_calls), 1)
                self.assertNotIn(secret_kw, llm_calls[0][1])
                drafts = store.list_preset_drafts(limit=50)
                self.assertEqual(len(drafts), 1)
                self.assertEqual(drafts[0]["source_question"], q_text)
                self.assertNotIn(secret_kw, str(drafts))
            finally:
                store.close()

    def test_explicit_handoff_history_includes_answered_previous_topic(self):
        from support_backend.dashboard_inbox import format_inbox_history_payload

        now = [1_800_000_000.0]
        with tempfile.TemporaryDirectory() as temp:
            store = SupportStore(Path(temp) / "handoff_history.db", clock=lambda: now[0], merge_enabled=False)
            try:
                def ingest(text, msg_id, reader="reader", account="library"):
                    return store.ingest_event(
                        {"transport": "cloud", "msg_type": "text", "event": "",
                         "msg_id": msg_id, "from_user": reader, "to_user": account,
                         "content": text, "create_time": str(int(now[0]))},
                        classify_message(msg_type="text", content=text), client_ip="",
                    )

                old = ingest("你好", "old")
                now[0] += 172801
                question = ingest("续借为什么失败？", "question")
                committed, _ = store.commit_batch_generation(
                    question.batch.batch_id, question.batch.generation,
                    route_stage="ready_for_triage", now_epoch=now[0] + 1,
                )
                self.assertIsNotNone(committed)
                store.record_triage_run(
                    batch_id=question.batch.batch_id, account_id="library", reader_id="reader",
                    generation=question.batch.generation, clarified_already=False, stage_path="tier2_short",
                    now_epoch=now[0] + 2,
                )
                store.record_outbound_reply(
                    account_id="library", reader_id="reader", trigger_kind="tier2_short",
                    trigger_ref_id=question.batch.batch_id, content="请检查借阅状态。",
                    delivery_mode="direct_https", status="sent", now_epoch=now[0] + 3,
                )
                original_batch = store.get_batch(question.batch.batch_id).to_dict()
                original_runs = store.list_triage_runs(limit=10)
                now[0] += 4 * 3600
                ingest("其他读者隐私", "other-reader", reader="other")
                ingest("其他账号隐私", "other-account", account="other-library")
                handoff = ingest("人工", "handoff")
                now[0] += 1
                followup = ingest("我仍然无法续借", "followup")
                store.commit_batch_generation(
                    followup.batch.batch_id, followup.batch.generation,
                    route_stage="staff_case_appended", staff_case_id=handoff.staff_case_id,
                )

                expected = [
                    ("reader", "续借为什么失败？"),
                    ("auto", "请检查借阅状态。"),
                    ("reader", "人工"),
                    ("reader", "我仍然无法续借"),
                ]
                for clicked in (handoff.seq, followup.seq):
                    history = format_inbox_history_payload(store.get_inbox_message_history(clicked))
                    self.assertEqual([(item["role"], item["content"]) for item in history["items"]], expected)
                    self.assertEqual([item["seq"] for item in history["items"] if item["is_current"]], [clicked])
                    self.assertEqual(history["case"]["case_id"], handoff.staff_case_id)
                self.assertEqual(store.get_batch(question.batch.batch_id).to_dict(), original_batch)
                self.assertEqual(store.list_triage_runs(limit=10), original_runs)
                self.assertEqual(
                    [item["content"] for item in store.get_inbox_message_history(question.seq)["items"]],
                    ["续借为什么失败？", "请检查借阅状态。"],
                )
                self.assertEqual(
                    [item["content"] for item in store.get_inbox_message_history(old.seq)["items"]],
                    ["你好"],
                )
                now[0] += 24 * 3600
                ingest("你好", "unrelated-after-handoff")
                now[0] += 24 * 3600
                again = ingest("人工", "handoff-again")
                repeated = format_inbox_history_payload(store.get_inbox_message_history(again.seq))
                self.assertEqual(
                    [(item["role"], item["content"]) for item in repeated["items"]],
                    expected + [("reader", "人工")],
                )
            finally:
                store.close()

    def test_explicit_handoff_context_respects_window_retention_and_other_cases(self):
        for retention, age, previous_case in (
            (604800, 172801, False), (604800, 172800, False),
            (1200, 1300, False), (604800, 1300, True),
        ):
            with self.subTest(retention=retention, age=age, previous_case=previous_case), tempfile.TemporaryDirectory() as temp:
                now = [1_800_000_000.0]
                store = SupportStore(Path(temp) / "handoff_boundary.db", clock=lambda: now[0],
                                     retention_seconds=retention)
                try:
                    def ingest(text, msg_id):
                        return store.ingest_event(
                            {"msg_type": "text", "msg_id": msg_id, "from_user": "reader",
                             "to_user": "library", "content": text},
                            classify_message(msg_type="text", content=text), client_ip="",
                        )

                    ingest("你好", "outside")
                    now[0] += age - 100
                    if previous_case:
                        previous_handoff = ingest("人工", "previous-handoff")
                        store.close_staff_case(previous_handoff.staff_case_id)
                    now[0] += 50
                    ingest("您好", "retained")
                    now[0] += 50
                    handoff = ingest("人工", "handoff")
                    history = store.get_inbox_message_history(handoff.seq)
                    self.assertEqual(
                        [item["content"] for item in history["items"]],
                        (["你好"] if age == 172800 else []) + ["您好", "人工"],
                    )
                finally:
                    store.close()

    def test_explicit_handoff_context_has_no_hidden_message_limit(self):
        with tempfile.TemporaryDirectory() as temp:
            store = SupportStore(Path(temp) / "handoff_many.db", clock=lambda: 1_800_000_000.0)
            try:
                def ingest(text, msg_id):
                    return store.ingest_event(
                        {"msg_type": "text", "msg_id": msg_id, "from_user": "reader",
                         "to_user": "library", "content": text},
                        classify_message(msg_type="text", content=text), client_ip="",
                    )

                for index in range(51):
                    ingest("你好", str(index))
                handoff = ingest("人工", "handoff")
                history = store.get_inbox_message_history(handoff.seq)
                self.assertEqual([item["content"] for item in history["items"]], ["你好"] * 51 + ["人工"])
            finally:
                store.close()

    def test_inbox_history_new_topic_only_returns_single_message_and_isolates_prior_topics(self):
        import json

        from support_backend.dashboard_inbox import format_inbox_history_payload

        now = [1_800_000_000.0]
        secret_reader = "o_secret_history_reader_99"
        secret_account = "gh_secret_acct_99"
        with tempfile.TemporaryDirectory() as temp:
            store = SupportStore(Path(temp) / "history_topics.db", clock=lambda: now[0])
            try:
                # 1) Earlier standalone topic (M0) + AI reply
                m0 = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "hist-m0",
                        "from_user": secret_reader,
                        "to_user": secret_account,
                        "content": "图书可以续借几次？",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="图书可以续借几次？"),
                    client_ip="",
                )
                assert m0.batch is not None
                store.commit_batch_generation(
                    m0.batch.batch_id,
                    m0.batch.generation,
                    route_stage="ready_for_triage",
                    now_epoch=now[0] + 1,
                )
                store.record_outbound_reply(
                    account_id=secret_account,
                    reader_id=secret_reader,
                    trigger_kind="preset_exact",
                    trigger_ref_id=m0.batch.batch_id,
                    content="普通图书可续借一次。",
                    delivery_mode="direct_https",
                    status="sent",
                    now_epoch=now[0] + 2,
                )

                # 2) Multi-turn staff case (M1 -> fallback -> staff reply -> M2 -> staff reply -> M3 ack close)
                now[0] += 60
                m1 = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "hist-m1",
                        "from_user": secret_reader,
                        "to_user": secret_account,
                        "content": "我的校园卡扣费有误，请帮查一下",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="我的校园卡扣费有误，请帮查一下"),
                    client_ip="",
                )
                assert m1.batch is not None
                store.commit_batch_generation(
                    m1.batch.batch_id,
                    m1.batch.generation,
                    route_stage="ready_for_triage",
                    now_epoch=now[0] + 0.5,
                )
                case = store.create_staff_case(
                    account_id=secret_account,
                    reader_id=secret_reader,
                    summary="校园卡扣费核查",
                    latest_message="我的校园卡扣费有误，请帮查一下",
                    source_batch_id=m1.batch.batch_id,
                    source_event_seq=m1.seq,
                    now_epoch=now[0] + 1,
                )
                store.record_outbound_reply(
                    account_id=secret_account,
                    reader_id=secret_reader,
                    trigger_kind="fallback_staff",
                    trigger_ref_id=case.case_id,
                    content="已为您转交馆员人工处理。",
                    delivery_mode="direct_https",
                    status="sent",
                    now_epoch=now[0] + 2,
                )
                now[0] += 30
                # Staff replies via case form -> written to BOTH outbound_replies AND staff_case_messages
                store.record_outbound_reply(
                    account_id=secret_account,
                    reader_id=secret_reader,
                    trigger_kind="staff_case_reply",
                    trigger_ref_id=case.case_id,
                    content="请提供您的学号以便核查。",
                    delivery_mode="direct_https",
                    status="sent",
                    operator_username="alice",
                    now_epoch=now[0],
                )
                store.mark_staff_case_replied(
                    case.case_id,
                    "请提供您的学号以便核查。",
                    operator_username="alice",
                    now_epoch=now[0] + 0.5,
                )

                now[0] += 60
                m2 = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "hist-m2",
                        "from_user": secret_reader,
                        "to_user": secret_account,
                        "content": "学号 2023001234",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="学号 2023001234"),
                    client_ip="",
                )
                assert m2.batch is not None
                store.commit_batch_generation(
                    m2.batch.batch_id,
                    m2.batch.generation,
                    route_stage="ready_for_triage",
                    now_epoch=now[0] + 0.5,
                )
                store.append_followup_to_staff_case(
                    case.case_id,
                    merged_text="学号 2023001234",
                    source_batch_id=m2.batch.batch_id,
                    source_event_seq=m2.seq,
                    now_epoch=now[0] + 1,
                )
                now[0] += 30
                # Staff replies via inbox form -> staff_dashboard_reply + mark_staff_case_replied
                store.record_outbound_reply(
                    account_id=secret_account,
                    reader_id=secret_reader,
                    trigger_kind="staff_dashboard_reply",
                    trigger_ref_id=m2.seq,
                    content="已核实并退回多扣费用。",
                    delivery_mode="direct_https",
                    status="sent",
                    operator_username="bob",
                    now_epoch=now[0],
                )
                store.mark_staff_case_replied(
                    case.case_id,
                    "已核实并退回多扣费用。",
                    operator_username="bob",
                    now_epoch=now[0] + 0.2,
                )

                now[0] += 40
                m3 = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "hist-m3",
                        "from_user": secret_reader,
                        "to_user": secret_account,
                        "content": "好的谢谢老师",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="好的谢谢老师"),
                    client_ip="",
                )
                # Closing ack auto-closes the replied case and links m3.staff_case_id == case.case_id
                self.assertEqual(m3.staff_case_id, case.case_id)

                # 3) Brand new unreplied topic from the SAME reader
                now[0] += 120
                m_new_only = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "hist-new-only",
                        "from_user": secret_reader,
                        "to_user": secret_account,
                        "content": "请问三楼自习室有电源插座吗？",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="请问三楼自习室有电源插座吗？"),
                    client_ip="",
                )
                assert m_new_only.batch is not None
                store.commit_batch_generation(
                    m_new_only.batch.batch_id,
                    m_new_only.batch.generation,
                    route_stage="ready_for_triage",
                    now_epoch=now[0] + 0.5,
                )

                # 4) Brand new AI-replied topic from the SAME reader
                now[0] += 120
                m_new_replied = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "hist-new-replied",
                        "from_user": secret_reader,
                        "to_user": secret_account,
                        "content": "周日几点闭馆？",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="周日几点闭馆？"),
                    client_ip="",
                )
                assert m_new_replied.batch is not None
                store.commit_batch_generation(
                    m_new_replied.batch.batch_id,
                    m_new_replied.batch.generation,
                    route_stage="ready_for_triage",
                    now_epoch=now[0] + 0.5,
                )
                store.record_outbound_reply(
                    account_id=secret_account,
                    reader_id=secret_reader,
                    trigger_kind="preset_exact",
                    trigger_ref_id=m_new_replied.batch.batch_id,
                    content="周日 22:00 闭馆。",
                    delivery_mode="direct_https",
                    status="sent",
                    now_epoch=now[0] + 1,
                )

                # A) Brand new unreplied topic -> literally ONLY this 1 record!
                h_only = format_inbox_history_payload(store.get_inbox_message_history(m_new_only.seq))  # type: ignore[arg-type]
                self.assertTrue(h_only["is_new_topic"])
                self.assertEqual(h_only["topic_kind"], "single")
                self.assertEqual(h_only["reader_message_count"], 1)
                self.assertEqual(h_only["total_items"], 1)
                self.assertEqual(len(h_only["items"]), 1)
                self.assertEqual(h_only["items"][0]["content"], "请问三楼自习室有电源插座吗？")
                self.assertTrue(h_only["items"][0]["is_current"])
                self.assertIn("仅此 1 条", h_only["summary_text"])
                self.assertNotIn(secret_reader, json.dumps(h_only, ensure_ascii=False))
                self.assertNotIn(secret_account, json.dumps(h_only, ensure_ascii=False))

                # B) Brand new replied topic -> ONLY this message + its own reply, isolated from old topics!
                h_new_rep = format_inbox_history_payload(store.get_inbox_message_history(m_new_replied.seq))  # type: ignore[arg-type]
                self.assertTrue(h_new_rep["is_new_topic"])
                self.assertEqual(h_new_rep["reader_message_count"], 1)
                self.assertEqual(
                    [(it["role"], it["content"]) for it in h_new_rep["items"]],
                    [
                        ("reader", "周日几点闭馆？"),
                        ("auto", "周日 22:00 闭馆。"),
                    ],
                )
                self.assertTrue(h_new_rep["items"][0]["is_current"])

                # C) Clicking ANY message in the multi-turn staff case returns the FULL deduplicated case timeline
                for clicked in (m1.seq, m2.seq, m3.seq):
                    h_case = format_inbox_history_payload(store.get_inbox_message_history(clicked))  # type: ignore[arg-type]
                    self.assertFalse(h_case["is_new_topic"])
                    self.assertEqual(h_case["topic_kind"], "staff_case")
                    self.assertEqual(h_case["reader_message_count"], 3)
                    self.assertEqual(h_case["case"]["case_id"], case.case_id)
                    self.assertEqual(h_case["case"]["status"], "closed")
                    self.assertEqual(
                        [(it["role"], it["content"]) for it in h_case["items"]],
                        [
                            ("reader", "我的校园卡扣费有误，请帮查一下"),
                            ("auto", "已为您转交馆员人工处理。"),
                            ("staff", "请提供您的学号以便核查。"),
                            ("reader", "学号 2023001234"),
                            ("staff", "已核实并退回多扣费用。"),
                            ("reader", "好的谢谢老师"),
                        ],
                    )
                    current_seqs = [it["seq"] for it in h_case["items"] if it["is_current"]]
                    self.assertEqual(current_seqs, [clicked])
                    serialized = json.dumps(h_case, ensure_ascii=False)
                    self.assertNotIn("图书可以续借几次", serialized)
                    self.assertNotIn("三楼自习室", serialized)
                    self.assertNotIn("周日几点闭馆", serialized)
                    self.assertNotIn(secret_reader, serialized)
                    self.assertNotIn(secret_account, serialized)
            finally:
                store.close()

    def test_inbox_history_clarification_chain_and_merged_batch(self):
        from support_backend.dashboard_inbox import format_inbox_history_payload

        now = [1_800_000_000.0]
        reader = "o_secret_clarify_reader"
        with tempfile.TemporaryDirectory() as temp:
            store = SupportStore(
                Path(temp) / "history_clarify.db",
                merge_enabled=True,
                clock=lambda: now[0],
            )
            try:
                # 1) Clarification 2-turn conversation without staff case
                c1 = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "cl-1",
                        "from_user": reader,
                        "to_user": "library",
                        "content": "预约",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="预约"),
                    client_ip="",
                )
                assert c1.batch is not None
                now[0] += 4
                store.flush_due_batches()
                store.record_outbound_reply(
                    account_id="library",
                    reader_id=reader,
                    trigger_kind="clarify",
                    trigger_ref_id=c1.batch.batch_id,
                    content="请问您想预约图书还是研讨室？",
                    delivery_mode="direct_https",
                    status="sent",
                    now_epoch=now[0] + 0.5,
                )

                now[0] += 10
                other_text = "请问今天几点闭馆？"
                other = store.ingest_event(
                    {"to_user": "library", "from_user": reader, "msg_type": "text", "msg_id": "cl-other",
                     "content": other_text},
                    classify_message("text", other_text),
                )
                assert other.batch is not None
                store.flush_batch(other.batch.batch_id)

                now[0] += 20
                c2 = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "cl-2",
                        "from_user": reader,
                        "to_user": "library",
                        "content": "研讨室",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="研讨室"),
                    client_ip="",
                )
                assert c2.batch is not None
                now[0] += 4
                store.flush_due_batches()
                store.record_triage_run(
                    batch_id=c2.batch.batch_id,
                    account_id="library",
                    reader_id=reader,
                    generation=1,
                    clarified_already=True,
                    stage_path="tier2_short",
                    now_epoch=now[0] + 0.5,
                )
                store.record_outbound_reply(
                    account_id="library",
                    reader_id=reader,
                    trigger_kind="tier2_short",
                    trigger_ref_id=c2.batch.batch_id,
                    content="研讨室可在公众号菜单提前预约。",
                    delivery_mode="direct_https",
                    status="sent",
                    now_epoch=now[0] + 1.0,
                )

                for clicked in (c1.seq, c2.seq):
                    h_cl = format_inbox_history_payload(store.get_inbox_message_history(clicked))  # type: ignore[arg-type]
                    self.assertFalse(h_cl["is_new_topic"])
                    self.assertEqual(h_cl["topic_kind"], "clarification")
                    self.assertEqual(h_cl["reader_message_count"], 2)
                    self.assertEqual(
                        [(it["role"], it["content"]) for it in h_cl["items"]],
                        [
                            ("reader", "预约"),
                            ("auto", "请问您想预约图书还是研讨室？"),
                            ("reader", "研讨室"),
                            ("auto", "研讨室可在公众号菜单提前预约。"),
                        ],
                    )
                    self.assertEqual([it["seq"] for it in h_cl["items"] if it["is_current"]], [clicked])

                h_other = format_inbox_history_payload(store.get_inbox_message_history(other.seq))  # type: ignore[arg-type]
                self.assertTrue(h_other["is_new_topic"])
                self.assertEqual([(it["role"], it["content"]) for it in h_other["items"]], [("reader", other_text)])

                # 2) A clarification followed by escalation remains visible in the case history.
                now[0] += 200
                e1 = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "ce-1",
                        "from_user": reader,
                        "to_user": "library",
                        "content": "那个刷不开",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="那个刷不开"),
                    client_ip="",
                )
                assert e1.batch is not None
                now[0] += 4
                store.flush_due_batches()
                store.record_outbound_reply(
                    account_id="library",
                    reader_id=reader,
                    trigger_kind="clarify",
                    trigger_ref_id=e1.batch.batch_id,
                    content="请问是闸机还是储物柜刷不开？",
                    delivery_mode="direct_https",
                    status="sent",
                    now_epoch=now[0] + 0.5,
                )

                now[0] += 20
                e2 = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "ce-2",
                        "from_user": reader,
                        "to_user": "library",
                        "content": "二楼东侧闸机刷不开校园卡",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="二楼东侧闸机刷不开校园卡"),
                    client_ip="",
                )
                assert e2.batch is not None
                now[0] += 4
                store.flush_due_batches()
                esc_case = store.create_staff_case(
                    account_id="library",
                    reader_id=reader,
                    summary="闸机刷卡异常",
                    latest_message="二楼东侧闸机刷不开校园卡",
                    source_batch_id=e2.batch.batch_id,
                    source_event_seq=e2.seq,
                    now_epoch=now[0] + 0.2,
                )
                store.record_triage_run(
                    batch_id=e2.batch.batch_id,
                    account_id="library",
                    reader_id=reader,
                    generation=1,
                    clarified_already=True,
                    stage_path="decision_staff",
                    staff_case_id=esc_case.case_id,
                    now_epoch=now[0] + 0.5,
                )
                store.record_outbound_reply(
                    account_id="library",
                    reader_id=reader,
                    trigger_kind="fallback_staff",
                    trigger_ref_id=esc_case.case_id,
                    content="已转交馆员处理。",
                    delivery_mode="direct_https",
                    status="sent",
                    now_epoch=now[0] + 1.0,
                )

                for clicked in (e1.seq, e2.seq):
                    h_esc = format_inbox_history_payload(store.get_inbox_message_history(clicked))  # type: ignore[arg-type]
                    self.assertFalse(h_esc["is_new_topic"])
                    self.assertEqual(h_esc["topic_kind"], "staff_case")
                    self.assertEqual(h_esc["reader_message_count"], 2)
                    self.assertEqual(
                        [(it["role"], it["content"]) for it in h_esc["items"]],
                        [
                            ("reader", "那个刷不开"),
                            ("auto", "请问是闸机还是储物柜刷不开？"),
                            ("reader", "二楼东侧闸机刷不开校园卡"),
                            ("auto", "已转交馆员处理。"),
                        ],
                    )

                # 3) Rapid multi-message burst merged into one batch
                now[0] += 300
                b1 = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "burst-1",
                        "from_user": reader,
                        "to_user": "library",
                        "content": "请问一下",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="请问一下"),
                    client_ip="",
                )
                now[0] += 1
                b2 = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "burst-2",
                        "from_user": reader,
                        "to_user": "library",
                        "content": "周末开馆时间是几点",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="周末开馆时间是几点"),
                    client_ip="",
                )
                assert b1.batch is not None and b2.batch is not None
                self.assertEqual(b1.batch.batch_id, b2.batch.batch_id)
                store.record_outbound_reply(
                    account_id="library",
                    reader_id=reader,
                    trigger_kind="preset_exact",
                    trigger_ref_id=b1.batch.batch_id,
                    content="周末 8:00-22:00 开馆。",
                    delivery_mode="direct_https",
                    status="sent",
                    now_epoch=now[0] + 4,
                )

                h_burst = format_inbox_history_payload(store.get_inbox_message_history(b2.seq))  # type: ignore[arg-type]
                self.assertFalse(h_burst["is_new_topic"])
                self.assertEqual(h_burst["topic_kind"], "merged_batch")
                self.assertEqual(h_burst["reader_message_count"], 2)
                self.assertEqual(
                    [(it["role"], it["content"]) for it in h_burst["items"]],
                    [
                        ("reader", "请问一下"),
                        ("reader", "周末开馆时间是几点"),
                        ("auto", "周末 8:00-22:00 开馆。"),
                    ],
                )
                self.assertEqual([it["seq"] for it in h_burst["items"] if it["is_current"]], [b2.seq])
            finally:
                store.close()

    def test_inbox_history_route_auth_redaction_expiry_and_modal_js(self):
        import asyncio
        import base64
        import json
        import shutil
        import subprocess
        from types import SimpleNamespace
        from urllib.parse import urlsplit

        from fastapi import FastAPI

        from support_backend import SupportPipeline
        from support_backend.auth import PERM_DRAFT_PRESET, PERM_VIEW_WORKBENCH
        from support_backend.dashboard import _LIBRARIAN_TABS_SCRIPT, create_dashboard_router

        def _get(app: FastAPI, target: str, headers: dict[str, str] | None = None) -> SimpleNamespace:
            parsed = urlsplit(target)
            raw_headers = [(b"host", b"dashboard.example")]
            if headers:
                raw_headers.extend(
                    (k.lower().encode("ascii"), v.encode("utf-8")) for k, v in headers.items()
                )
            scope = {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": "2.3"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "https",
                "path": parsed.path,
                "raw_path": parsed.path.encode("ascii"),
                "query_string": parsed.query.encode("ascii"),
                "root_path": "",
                "headers": raw_headers,
                "client": ("127.0.0.1", 12345),
                "server": ("dashboard.example", 443),
                "state": {},
            }
            response_start: dict[str, object] = {}
            response_body = bytearray()

            async def receive():
                return {"type": "http.disconnect"}

            async def send(message):
                if message["type"] == "http.response.start":
                    response_start.update(message)
                elif message["type"] == "http.response.body":
                    response_body.extend(message.get("body", b""))

            asyncio.run(app(scope, receive, send))
            resp_headers = {
                k.decode("latin-1").lower(): v.decode("latin-1")
                for k, v in response_start.get("headers", [])
            }
            return SimpleNamespace(
                status_code=response_start["status"],
                headers=resp_headers,
                text=response_body.decode("utf-8", errors="replace"),
            )

        now = [1_800_000_000.0]
        secret_kw = "SECRET_BETA_KW_88"
        secret_reader = "o_secret_route_reader"
        with tempfile.TemporaryDirectory() as temp:
            store = SupportStore(Path(temp) / "history_route.db", clock=lambda: now[0], retention_seconds=7 * 86400)
            try:
                pipeline = SupportPipeline(
                    store,
                    auto_reply_enabled=False,
                    gray_enroll_keyword=secret_kw,
                )
                app = FastAPI()
                app.include_router(
                    create_dashboard_router(
                        admin_password="admin-secret-pw",
                        librarian_password="",
                        public_origin="https://dashboard.example",
                    )
                )
                app.state.support_pipeline = pipeline

                store.create_dashboard_user(
                    username="lib_viewer",
                    display_name="阅览馆员",
                    password="lib-viewer-pw",
                    role="librarian",
                    permissions=(PERM_VIEW_WORKBENCH,),
                    department="circulation",
                )
                store.create_dashboard_user(
                    username="no_wb_user",
                    display_name="无工作台权限",
                    password="no-wb-user-pw",
                    role="librarian",
                    permissions=(PERM_DRAFT_PRESET,),
                )
                viewer_auth = {
                    "authorization": "Basic "
                    + base64.b64encode(b"lib_viewer:lib-viewer-pw").decode("ascii")
                }
                no_wb_auth = {
                    "authorization": "Basic "
                    + base64.b64encode(b"no_wb_user:no-wb-user-pw").decode("ascii")
                }

                ev_q = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "rt-q1",
                        "from_user": secret_reader,
                        "to_user": "library",
                        "content": "请问电子资源校外怎么访问？<script>alert(1)</script>",
                        "create_time": str(int(now[0])),
                    },
                    classify_message("text", "请问电子资源校外怎么访问？<script>alert(1)</script>"),
                    client_ip="",
                )
                ev_gray = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "rt-gray",
                        "from_user": secret_reader,
                        "to_user": "library",
                        "content": secret_kw,
                        "create_time": str(int(now[0])),
                    },
                    classify_message("text", secret_kw, gray_enroll_keyword=secret_kw),
                    client_ip="",
                )
                ev_sub = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "event",
                        "event": "subscribe",
                        "msg_id": "rt-ev",
                        "from_user": secret_reader,
                        "to_user": "library",
                        "content": "",
                        "create_time": str(int(now[0])),
                    },
                    classify_message("event", "", event="subscribe"),
                    client_ip="",
                )

                # The latest message opens the conversation; the earlier question lives in its history.
                rendered = render_inbox(store)
                self.assertEqual(_inbox_row_count(rendered), 1)
                row = _row_li(rendered, ev_gray.seq)
                self.assertNotIn(secret_kw, rendered)
                self.assertNotIn("请问电子资源校外怎么访问？", row)
                self.assertIn(f'data-inbox-history-seq="{ev_gray.seq}" aria-haspopup="dialog"', row)

                session = _get(app, f"/dashboard/librarian/inbox/{ev_gray.seq}/history?scope=session", viewer_auth)
                self.assertEqual(session.status_code, 200)
                self.assertNotIn(secret_kw, session.text)
                self.assertNotIn(secret_reader, session.text)
                session_history = json.loads(session.text)
                self.assertEqual(session_history["topic_kind"], "session")
                self.assertEqual(
                    [(item["seq"], item["content"], item["is_current"]) for item in session_history["items"]
                     if item["role"] == "reader"],
                    [
                        (ev_q.seq, "请问电子资源校外怎么访问？<script>alert(1)</script>", False),
                        (ev_gray.seq, "测试名单信息内容不展示", True),
                    ],
                )

                # Auth & permission gates
                self.assertEqual(_get(app, f"/dashboard/librarian/inbox/{ev_q.seq}/history").status_code, 401)
                self.assertEqual(
                    _get(app, f"/dashboard/librarian/inbox/{ev_q.seq}/history", no_wb_auth).status_code,
                    403,
                )

                # Valid fetch returns no-store JSON with single-item new topic and zero reader_id
                ok = _get(app, f"/dashboard/librarian/inbox/{ev_q.seq}/history", viewer_auth)
                self.assertEqual(ok.status_code, 200)
                self.assertIn("no-store", ok.headers.get("cache-control", ""))
                self.assertNotIn(secret_reader, ok.text)
                payload = json.loads(ok.text)
                self.assertTrue(payload["is_new_topic"])
                self.assertEqual(payload["total_items"], 1)
                self.assertEqual(payload["items"][0]["seq"], ev_q.seq)
                self.assertTrue(payload["items"][0]["is_current"])

                # Gray enroll message is redacted
                gray_res = _get(app, f"/dashboard/librarian/inbox/{ev_gray.seq}/history", viewer_auth)
                self.assertEqual(gray_res.status_code, 200)
                self.assertNotIn(secret_kw, gray_res.text)
                self.assertIn("测试名单信息内容不展示", gray_res.text)

                # Validation & 404 cases
                self.assertEqual(_get(app, "/dashboard/librarian/inbox/0/history", viewer_auth).status_code, 400)
                self.assertEqual(_get(app, "/dashboard/librarian/inbox/999999/history", viewer_auth).status_code, 404)
                self.assertEqual(_get(app, f"/dashboard/librarian/inbox/{ev_sub.seq}/history", viewer_auth).status_code, 404)

                # Expired (>7d) message returns 404
                now[0] += 8 * 24 * 3600
                self.assertEqual(_get(app, f"/dashboard/librarian/inbox/{ev_q.seq}/history", viewer_auth).status_code, 404)

                # Node.js runtime verification of inbox click -> history <dialog> rendering & close
                node_bin = shutil.which("node")
                if node_bin:
                    harness = r"""
const fs = require('fs');
const src = fs.readFileSync(0, 'utf8');
const fetched = [];
let showModalCalls = 0;
let closeCalls = 0;
let focusRestored = 0;
function mkNode(tag) {
  const listeners = {};
  const attrs = {};
  const el = {
    tagName: String(tag || 'DIV').toUpperCase(),
    id: '',
    className: '',
    textContent: '',
    hidden: false,
    open: false,
    parentNode: null,
    children: [],
    firstChild: null,
    classList: { toggle() {}, add() {}, remove() {}, contains() { return false; } },
    getAttribute(k) { return k in attrs ? attrs[k] : null; },
    setAttribute(k, v) { attrs[k] = String(v); },
    removeAttribute(k) { delete attrs[k]; },
    hasAttribute(k) { return k in attrs; },
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    dispatch(ev, e) { (listeners[ev] || []).forEach(fn => fn(e)); },
    appendChild(c) {
      if (c.parentNode) c.parentNode.removeChild(c);
      c.parentNode = el;
      el.children.push(c);
      el.firstChild = el.children[0] || null;
      return c;
    },
    removeChild(c) {
      const i = el.children.indexOf(c);
      if (i >= 0) el.children.splice(i, 1);
      c.parentNode = null;
      el.firstChild = el.children[0] || null;
    },
    contains(target) {
      if (target === el) return true;
      return el.children.some(c => c.contains(target));
    },
    closest() { return null; },
    querySelector(sel) {
      for (const c of el.children) {
        if (sel.startsWith('.') && c.className.split(/\s+/).includes(sel.slice(1))) return c;
        const hit = c.querySelector(sel);
        if (hit) return hit;
      }
      return null;
    },
    querySelectorAll() { return []; },
    showModal() { showModalCalls += 1; el.open = true; },
    close() { closeCalls += 1; el.open = false; el.dispatch('close', {}); },
    focus() { focusRestored += 1; },
    scrollIntoView() {},
  };
  return el;
}
const body = mkNode('body');
const ib = mkNode('div');
const trig = mkNode('button');
trig.setAttribute('data-inbox-history-seq', '42');
trig.closest = (sel) => (sel === 'button[data-inbox-history-seq]' ? trig : null);
ib.appendChild(trig);
global.location = { href: 'https://dashboard.example/dashboard/librarian', search: '', assign() {} };
global.history = { replaceState() {} };
global.window = {
  addEventListener() {},
  fetch(url) {
    fetched.push(url);
    return Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve({
        seq: 42,
        topic_kind: 'single',
        topic_label: '新话题',
        is_new_topic: true,
        reader_message_count: 1,
        total_items: 1,
        summary_text: '新话题 · 仅此 1 条历史记录',
        case: null,
        items: [{
          role: 'reader',
          role_label: '读者',
          sub_label: '',
          badge_tone: '',
          content: '测试<script>xss()</script>',
          time_short: '12-04 08:30',
          time_full: '2026-12-04 08:30 UTC+8',
          seq: 42,
          is_current: true,
          status: '',
        }],
      }),
    });
  },
  DOMParser: function() { this.parseFromString = () => ({ body: mkNode('body') }); },
};
global.fetch = global.window.fetch;
global.DOMParser = global.window.DOMParser;
global.document = {
  hidden: false,
  activeElement: null,
  body,
  addEventListener() {},
  contains(n) { return body.contains(n) || ib.contains(n); },
  createElement(tag) { return mkNode(tag); },
  getElementById(id) {
    if (id === 'inbox') return ib;
    if (id === 'inbox-history-dialog') return body.children.find(c => c.id === id) || null;
    return null;
  },
  querySelector() { return null; },
  querySelectorAll() { return []; },
};
global.setTimeout = () => 1;
global.clearTimeout = () => {};
eval(src);
(async () => {
  ib.dispatch('click', {
    target: trig,
    button: 0,
    metaKey: false,
    ctrlKey: false,
    shiftKey: false,
    altKey: false,
    preventDefault() {},
  });
  for (let i = 0; i < 8; i++) await Promise.resolve();
  const dlg = body.children.find(c => c.id === 'inbox-history-dialog');
  const itemBody = dlg ? dlg.querySelector('.inbox-history-item-body') : null;
  const hint = dlg ? dlg.querySelector('.inbox-history-empty-hint') : null;
  const closeBtn = dlg ? dlg.querySelector('.inbox-history-close') : null;
  if (closeBtn) closeBtn.dispatch('click', {});
  console.log(JSON.stringify({
    fetched,
    showModalCalls,
    closeCalls,
    focusRestored,
    openAfterClose: dlg ? dlg.open : null,
    itemText: itemBody ? itemBody.textContent : '',
    hintText: hint ? hint.textContent : '',
  }));
})();
"""
                    out = subprocess.run(
                        [node_bin, "-e", harness],
                        input=_LIBRARIAN_TABS_SCRIPT,
                        text=True,
                        capture_output=True,
                        check=True,
                        timeout=10,
                    ).stdout
                    js_res = json.loads(out)
                    self.assertEqual(js_res["fetched"], ["/dashboard/librarian/inbox/42/history?scope=session"])
                    self.assertEqual(js_res["showModalCalls"], 1)
                    self.assertEqual(js_res["closeCalls"], 1)
                    self.assertEqual(js_res["focusRestored"], 1)
                    self.assertFalse(js_res["openAfterClose"])
                    self.assertEqual(js_res["itemText"], "测试<script>xss()</script>")
                    self.assertIn("新话题", js_res["hintText"])
            finally:
                store.close()

    def test_inbox_history_excludes_shadow_replies_until_promoted(self):
        from support_backend.dashboard_inbox import format_inbox_history_payload

        now = [1_800_000_000.0]
        reader = "o_secret_shadow_hist_reader"
        with tempfile.TemporaryDirectory() as temp:
            store = SupportStore(Path(temp) / "history_shadow.db", clock=lambda: now[0])
            try:
                # 1) Standalone message with shadow auto-reply -> only the 1 reader message appears
                m1 = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "sh-hist-1",
                        "from_user": reader,
                        "to_user": "library",
                        "content": "闭馆时间是几点？",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="闭馆时间是几点？"),
                    client_ip="",
                )
                assert m1.batch is not None
                store.commit_batch_generation(
                    m1.batch.batch_id,
                    m1.batch.generation,
                    route_stage="ready_for_triage",
                    now_epoch=now[0] + 0.5,
                )
                shadow_id = store.record_outbound_reply(
                    account_id="library",
                    reader_id=reader,
                    trigger_kind="preset_exact",
                    trigger_ref_id=m1.batch.batch_id,
                    content="闭馆时间为 22:00（影子拟回复）。",
                    delivery_mode="shadow",
                    status="shadow",
                    now_epoch=now[0] + 1,
                )

                h1 = format_inbox_history_payload(store.get_inbox_message_history(m1.seq))  # type: ignore[arg-type]
                self.assertTrue(h1["is_new_topic"])
                self.assertEqual(h1["total_items"], 1)
                self.assertEqual([(it["role"], it["content"]) for it in h1["items"]], [("reader", "闭馆时间是几点？")])
                self.assertIn("仅此 1 条", h1["summary_text"])

                # Promoting shadow -> sent includes it in history
                self.assertTrue(
                    store.mark_shadow_reply_sent(
                        shadow_id,
                        delivery_mode="direct_https",
                        errcode=0,
                        operator_username="alice",
                        now_epoch=now[0] + 10,
                    )
                )
                h1_after = format_inbox_history_payload(store.get_inbox_message_history(m1.seq))  # type: ignore[arg-type]
                self.assertEqual(
                    [(it["role"], it["content"]) for it in h1_after["items"]],
                    [
                        ("reader", "闭馆时间是几点？"),
                        ("auto", "闭馆时间为 22:00（影子拟回复）。"),
                    ],
                )
                self.assertIn("alice 确认发送", h1_after["items"][1]["role_label"])

                # 2) A shadow clarification draft is not part of the conversation.
                now[0] += 60
                m2 = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "sh-hist-2",
                        "from_user": reader,
                        "to_user": "library",
                        "content": "预约",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="预约"),
                    client_ip="",
                )
                assert m2.batch is not None
                store.commit_batch_generation(
                    m2.batch.batch_id,
                    m2.batch.generation,
                    route_stage="ready_for_triage",
                    now_epoch=now[0] + 0.5,
                )
                store.record_outbound_reply(
                    account_id="library",
                    reader_id=reader,
                    trigger_kind="clarify",
                    trigger_ref_id=m2.batch.batch_id,
                    content="影子追问不应出现在历史记录",
                    delivery_mode="shadow",
                    status="shadow",
                    now_epoch=now[0] + 1,
                )
                h2 = format_inbox_history_payload(store.get_inbox_message_history(m2.seq))  # type: ignore[arg-type]
                self.assertEqual(h2["total_items"], 1)
                self.assertEqual([(it["role"], it["content"]) for it in h2["items"]], [("reader", "预约")])

                # 3) Staff case with shadow fallback hides shadow auto-reply while keeping actual staff reply
                now[0] += 60
                m3 = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "sh-hist-3",
                        "from_user": reader,
                        "to_user": "library",
                        "content": "借阅证扣费核查",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="借阅证扣费核查"),
                    client_ip="",
                )
                assert m3.batch is not None
                store.commit_batch_generation(
                    m3.batch.batch_id,
                    m3.batch.generation,
                    route_stage="ready_for_triage",
                    now_epoch=now[0] + 0.5,
                )
                case = store.create_staff_case(
                    account_id="library",
                    reader_id=reader,
                    summary="借阅证扣费核查",
                    latest_message="借阅证扣费核查",
                    source_batch_id=m3.batch.batch_id,
                    source_event_seq=m3.seq,
                    now_epoch=now[0] + 1,
                )
                store.record_outbound_reply(
                    account_id="library",
                    reader_id=reader,
                    trigger_kind="fallback_staff",
                    trigger_ref_id=case.case_id,
                    content="影子兜底提示不应展示",
                    delivery_mode="shadow",
                    status="shadow",
                    now_epoch=now[0] + 1.5,
                )
                store.record_outbound_reply(
                    account_id="library",
                    reader_id=reader,
                    trigger_kind="staff_case_reply",
                    trigger_ref_id=case.case_id,
                    content="馆员已为您处理完成。",
                    delivery_mode="direct_https",
                    status="sent",
                    operator_username="bob",
                    now_epoch=now[0] + 20,
                )
                h3 = format_inbox_history_payload(store.get_inbox_message_history(m3.seq))  # type: ignore[arg-type]
                self.assertEqual(
                    [(it["role"], it["content"]) for it in h3["items"]],
                    [
                        ("reader", "借阅证扣费核查"),
                        ("staff", "馆员已为您处理完成。"),
                    ],
                )
            finally:
                store.close()

    def test_inbox_history_reply_payload_permissions_quota_json_post_and_modal_runtime(self):
        import asyncio
        import base64
        import json
        import shutil
        import subprocess
        from types import SimpleNamespace
        from urllib.parse import urlencode, urlsplit

        from fastapi import FastAPI

        from support_backend import SupportPipeline
        from support_backend.auth import (
            PERM_DRAFT_PRESET,
            PERM_REPLY_READER,
            PERM_VIEW_WORKBENCH,
        )
        from support_backend.dashboard import _LIBRARIAN_TABS_SCRIPT, create_dashboard_router
        from support_backend.dashboard_inbox import format_inbox_history_payload

        def _req(
            app: FastAPI,
            method: str,
            target: str,
            *,
            headers: dict[str, str] | None = None,
            body: bytes = b"",
        ) -> SimpleNamespace:
            parsed = urlsplit(target)
            raw_headers = [(b"host", b"dashboard.example")]
            if headers:
                raw_headers.extend(
                    (k.lower().encode("ascii"), v.encode("utf-8")) for k, v in headers.items()
                )
            scope = {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": "2.3"},
                "http_version": "1.1",
                "method": method,
                "scheme": "https",
                "path": parsed.path,
                "raw_path": parsed.path.encode("ascii"),
                "query_string": parsed.query.encode("ascii"),
                "root_path": "",
                "headers": raw_headers,
                "client": ("127.0.0.1", 12345),
                "server": ("dashboard.example", 443),
                "state": {},
            }
            response_start: dict[str, object] = {}
            response_body = bytearray()
            delivered = False

            async def receive():
                nonlocal delivered
                if not delivered:
                    delivered = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return {"type": "http.disconnect"}

            async def send(message):
                if message["type"] == "http.response.start":
                    response_start.update(message)
                elif message["type"] == "http.response.body":
                    response_body.extend(message.get("body", b""))

            asyncio.run(app(scope, receive, send))
            resp_headers = {
                k.decode("latin-1").lower(): v.decode("latin-1")
                for k, v in response_start.get("headers", [])
            }
            return SimpleNamespace(
                status_code=response_start["status"],
                headers=resp_headers,
                text=response_body.decode("utf-8", errors="replace"),
            )

        now = [1_800_000_000.0]
        secret_reader = "o_secret_hist_reply_reader"
        sent_messages: list[tuple[str, str]] = []
        send_should_fail = [False]

        def _fake_send(reader_id: str, text: str) -> dict[str, object]:
            if send_should_fail[0]:
                return {"ok": False, "errcode": 50001, "errmsg": "mock fail"}
            sent_messages.append((reader_id, text))
            return {"ok": True, "errcode": 0, "errmsg": "ok"}

        with tempfile.TemporaryDirectory() as temp:
            store = SupportStore(Path(temp) / "history_reply.db", clock=lambda: now[0])
            try:
                pipeline = SupportPipeline(
                    store,
                    auto_reply_enabled=False,
                    send_text_fn=_fake_send,
                )
                app = FastAPI()
                app.include_router(
                    create_dashboard_router(
                        admin_password="admin-secret-pw",
                        librarian_password="",
                        public_origin="https://dashboard.example",
                    )
                )
                app.state.support_pipeline = pipeline

                store.create_dashboard_user(
                    username="lib_readonly",
                    display_name="只读馆员",
                    password="lib-readonly-pw",
                    role="librarian",
                    permissions=(PERM_VIEW_WORKBENCH,),
                )
                store.create_dashboard_user(
                    username="lib_replier",
                    display_name="前台馆员",
                    password="lib-replier-pw",
                    role="librarian",
                    permissions=(PERM_VIEW_WORKBENCH, PERM_REPLY_READER, PERM_DRAFT_PRESET),
                )
                ro_hdr = {
                    "authorization": "Basic "
                    + base64.b64encode(b"lib_readonly:lib-readonly-pw").decode("ascii")
                }
                rep_hdr = {
                    "authorization": "Basic "
                    + base64.b64encode(b"lib_replier:lib-replier-pw").decode("ascii")
                }
                json_post_hdr = {
                    **rep_hdr,
                    "origin": "https://dashboard.example",
                    "content-type": "application/x-www-form-urlencoded",
                    "accept": "application/json",
                }
                form_post_hdr = {
                    **rep_hdr,
                    "origin": "https://dashboard.example",
                    "content-type": "application/x-www-form-urlencoded",
                }

                ev = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "hr-q1",
                        "from_user": secret_reader,
                        "to_user": "library",
                        "content": "请问借阅证丢失怎么补办？",
                        "create_time": str(int(now[0])),
                    },
                    classify_message("text", "请问借阅证丢失怎么补办？"),
                    client_ip="",
                )

                # 1) Store payload includes sanitized reply_quota (zero reader_id)
                raw_hist = store.get_inbox_message_history(ev.seq)
                assert raw_hist is not None
                self.assertNotIn(secret_reader, json.dumps(raw_hist, ensure_ascii=False))
                self.assertTrue(raw_hist["reply_quota"]["can_reply"])
                self.assertEqual(raw_hist["reply_quota"]["sent_in_window"], 0)

                # 2) Viewer without PERM_REPLY_READER gets reply.permitted=False
                ro_res = _req(app, "GET", f"/dashboard/librarian/inbox/{ev.seq}/history", headers=ro_hdr)
                self.assertEqual(ro_res.status_code, 200)
                ro_data = json.loads(ro_res.text)
                self.assertFalse(ro_data["reply"]["permitted"])
                self.assertFalse(ro_data["reply"]["can_reply"])

                # 3) Librarian with PERM_REPLY_READER gets reply composer metadata
                rep_res = _req(app, "GET", f"/dashboard/librarian/inbox/{ev.seq}/history", headers=rep_hdr)
                self.assertEqual(rep_res.status_code, 200)
                self.assertNotIn(secret_reader, rep_res.text)
                rep_data = json.loads(rep_res.text)
                self.assertTrue(rep_data["reply"]["permitted"])
                self.assertTrue(rep_data["reply"]["can_reply"])
                self.assertTrue(rep_data["reply"]["can_draft_preset"])
                self.assertEqual(rep_data["reply"]["action"], f"/dashboard/librarian/inbox/{ev.seq}/reply")
                self.assertEqual(rep_data["reply"]["quota_tone"], "good")
                self.assertIn("可回复", rep_data["reply"]["quota_badge"])
                self.assertIn("0/5", rep_data["reply"]["quota_badge"])
                self.assertNotIn("字节", rep_res.text)

                # 4) Empty reply returns 400 JSON with plain message
                bad_res = _req(
                    app,
                    "POST",
                    f"/dashboard/librarian/inbox/{ev.seq}/reply",
                    headers=json_post_hdr,
                    body=urlencode({"reply_text": "   "}).encode("utf-8"),
                )
                self.assertEqual(bad_res.status_code, 400)
                bad_body = json.loads(bad_res.text)
                self.assertFalse(bad_body["ok"])
                self.assertEqual(bad_body["result"], "invalid")
                self.assertNotIn("字节", bad_body["message"])

                # 5) Send failure returns 502 JSON without recording sent reply
                send_should_fail[0] = True
                fail_res = _req(
                    app,
                    "POST",
                    f"/dashboard/librarian/inbox/{ev.seq}/reply",
                    headers=json_post_hdr,
                    body=urlencode({"reply_text": "请携带身份证件前往总服务台补办。"}).encode("utf-8"),
                )
                self.assertEqual(fail_res.status_code, 502)
                fail_body = json.loads(fail_res.text)
                self.assertFalse(fail_body["ok"])
                self.assertEqual(fail_body["result"], "send-failed")
                send_should_fail[0] = False

                # 6) Valid JSON reply succeeds, sends WeChat reply, and updates history + quota
                now[0] += 30
                ok_res = _req(
                    app,
                    "POST",
                    f"/dashboard/librarian/inbox/{ev.seq}/reply",
                    headers=json_post_hdr,
                    body=urlencode({"reply_text": "请携带校园卡或身份证件前往总服务台补办。"}).encode("utf-8"),
                )
                self.assertEqual(ok_res.status_code, 200)
                ok_body = json.loads(ok_res.text)
                self.assertTrue(ok_body["ok"])
                self.assertEqual(ok_body["result"], "replied")
                self.assertIn("微信回复已发送", ok_body["message"])
                self.assertEqual(len(sent_messages), 1)
                self.assertEqual(sent_messages[0][0], secret_reader)

                after_hist = json.loads(
                    _req(app, "GET", f"/dashboard/librarian/inbox/{ev.seq}/history", headers=rep_hdr).text
                )
                self.assertIn("1/5", after_hist["reply"]["quota_badge"])
                self.assertTrue(
                    any(
                        it["role"] == "staff"
                        and it["status"] == "sent"
                        and "请携带校园卡或身份证件前往总服务台补办。" in it["content"]
                        for it in after_hist["items"]
                    )
                )

                # 7) Standard form POST without Accept: application/json keeps 303 redirect
                now[0] += 10
                redir_res = _req(
                    app,
                    "POST",
                    f"/dashboard/librarian/inbox/{ev.seq}/reply",
                    headers=form_post_hdr,
                    body=urlencode({"reply_text": "也可先在微信公众号线上挂失。", "view": "inbox"}).encode("utf-8"),
                )
                self.assertEqual(redir_res.status_code, 303)
                self.assertIn("result=replied", redir_res.headers.get("location", ""))

                # 8) Exhaust remaining 3 replies -> 5/5 quota blocked
                for idx in range(3):
                    now[0] += 5
                    r_n = _req(
                        app,
                        "POST",
                        f"/dashboard/librarian/inbox/{ev.seq}/reply",
                        headers=json_post_hdr,
                        body=urlencode({"reply_text": f"补充说明 {idx + 1}"}).encode("utf-8"),
                    )
                    self.assertEqual(r_n.status_code, 200)

                exhausted_hist = json.loads(
                    _req(app, "GET", f"/dashboard/librarian/inbox/{ev.seq}/history", headers=rep_hdr).text
                )
                self.assertTrue(exhausted_hist["reply"]["permitted"])
                self.assertFalse(exhausted_hist["reply"]["can_reply"])
                self.assertEqual(exhausted_hist["reply"]["quota_tone"], "urgent")
                self.assertIn("已达上限", exhausted_hist["reply"]["quota_badge"])
                self.assertIn("5/5", exhausted_hist["reply"]["quota_badge"])

                blocked_post = _req(
                    app,
                    "POST",
                    f"/dashboard/librarian/inbox/{ev.seq}/reply",
                    headers=json_post_hdr,
                    body=urlencode({"reply_text": "第6条应被拦截"}).encode("utf-8"),
                )
                self.assertEqual(blocked_post.status_code, 409)
                self.assertEqual(json.loads(blocked_post.text)["result"], "quota-blocked")

                # 9) Expired (>48h) quota formats as muted 已超48小时
                now[0] += 49 * 3600
                expired_fmt = format_inbox_history_payload(
                    store.get_inbox_message_history(ev.seq),  # type: ignore[arg-type]
                    can_reply=True,
                )
                self.assertFalse(expired_fmt["reply"]["can_reply"])
                self.assertEqual(expired_fmt["reply"]["quota_tone"], "muted")
                self.assertIn("已超48小时", expired_fmt["reply"]["quota_badge"])

                # 10) Node.js runtime verification of history modal reply composer
                node_bin = shutil.which("node")
                if node_bin:
                    harness = r"""
const fs = require('fs');
const src = fs.readFileSync(0, 'utf8');
const calls = [];
let historyStep = 0;
let postMode = 'ok';
function mkNode(tag) {
  const listeners = {};
  const attrs = {};
  const el = {
    tagName: String(tag || 'DIV').toUpperCase(),
    id: '',
    className: '',
    textContent: '',
    value: '',
    disabled: false,
    hidden: false,
    open: false,
    scrollTop: 0,
    scrollHeight: 420,
    parentNode: null,
    children: [],
    firstChild: null,
    classList: { toggle() {}, add() {}, remove() {}, contains() { return false; } },
    getAttribute(k) { return k in attrs ? attrs[k] : null; },
    setAttribute(k, v) { attrs[k] = String(v); },
    removeAttribute(k) { delete attrs[k]; },
    hasAttribute(k) { return k in attrs; },
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    dispatch(ev, e) { (listeners[ev] || []).forEach(fn => fn(e)); },
    appendChild(c) {
      if (c.parentNode) c.parentNode.removeChild(c);
      c.parentNode = el;
      el.children.push(c);
      el.firstChild = el.children[0] || null;
      return c;
    },
    removeChild(c) {
      const i = el.children.indexOf(c);
      if (i >= 0) el.children.splice(i, 1);
      c.parentNode = null;
      el.firstChild = el.children[0] || null;
    },
    contains(target) {
      if (target === el) return true;
      return el.children.some(c => c.contains(target));
    },
    closest() { return null; },
    querySelector(sel) {
      for (const c of el.children) {
        if (sel.startsWith('.') && c.className.split(/\s+/).includes(sel.slice(1))) return c;
        if (sel === 'button[type="submit"]' && c.tagName === 'BUTTON' && c.getAttribute('type') === 'submit') return c;
        const hit = c.querySelector(sel);
        if (hit) return hit;
      }
      return null;
    },
    querySelectorAll() { return []; },
    showModal() { el.open = true; },
    close() { el.open = false; el.dispatch('close', {}); },
    focus() { document.activeElement = el; },
    scrollIntoView() {},
  };
  return el;
}
const body = mkNode('body');
const ib = mkNode('div');
function mkTrig(seq) {
  const b = mkNode('button');
  b.setAttribute('data-inbox-history-seq', String(seq));
  b.closest = (sel) => (sel === 'button[data-inbox-history-seq]' ? b : null);
  ib.appendChild(b);
  return b;
}
const trigNoPerm = mkTrig(10);
const trigMessage = mkTrig(42);
const trigCanReply = mkTrig(42);
trigCanReply.setAttribute('data-history-reply', '');
const trigBlocked = mkTrig(99);
global.location = { href: 'https://dashboard.example/dashboard/librarian?view=inbox', search: '?view=inbox', assign() {} };
global.history = { replaceState() {} };
global.window = {
  addEventListener() {},
  fetch(url, opts) {
    calls.push({ url, method: (opts && opts.method) || 'GET', body: (opts && opts.body) || '' });
    if (opts && opts.method === 'POST') {
      if (postMode === 'offline') return Promise.reject(new Error('connection lost'));
      if (postMode === 'html') return Promise.resolve({ok:true, status:200, json:()=>Promise.reject(new SyntaxError())});
      if (postMode === 'empty') return Promise.resolve({ok:true, status:200, json:()=>Promise.resolve({})});
      if (postMode === 'fail') {
        return Promise.resolve({
          ok: false,
          status: 502,
          json: () => Promise.resolve({ ok: false, result: 'send-failed', message: '微信消息发送失败' }),
        });
      }
      historyStep = 1;
      return Promise.resolve({
        ok: true,
        status: 200,
        json: () => Promise.resolve({ ok: true, result: 'replied', message: '微信回复已发送。' }),
      });
    }
    if (url.includes('/10/history')) {
      return Promise.resolve({
        ok: true,
        status: 200,
        json: () => Promise.resolve({
          seq: 10, topic_kind: 'single', topic_label: '新话题', is_new_topic: true,
          summary_text: '新话题 · 仅此 1 条历史记录', case: null,
          reply: { permitted: false, can_reply: false, action: '/dashboard/librarian/inbox/10/reply', can_draft_preset: false, quota_badge: '可回复 · 0/5', quota_tone: 'good', blocked_note: '' },
          items: [{ role: 'reader', role_label: '读者', sub_label: '', badge_tone: '', content: '只读消息', time_short: '12-04 08:30', time_full: '2026-12-04 08:30', seq: 10, is_current: true, status: '' }],
        }),
      });
    }
    if (url.includes('/99/history')) {
      return Promise.resolve({
        ok: true,
        status: 200,
        json: () => Promise.resolve({
          seq: 99, topic_kind: 'single', topic_label: '新话题', is_new_topic: true,
          summary_text: '新话题 · 仅此 1 条历史记录', case: null,
          reply: { permitted: true, can_reply: false, action: '/dashboard/librarian/inbox/99/reply', can_draft_preset: false, quota_badge: '已超48小时 · 2/5', quota_tone: 'muted', blocked_note: '已超过微信 48 小时回复时限或已达 5 条回复上限，请前往微信公众号后台回复。' },
          items: [{ role: 'reader', role_label: '读者', sub_label: '', badge_tone: '', content: '超时消息', time_short: '12-01 08:30', time_full: '2026-12-01 08:30', seq: 99, is_current: true, status: '' }],
        }),
      });
    }
    const items = [{ role: 'reader', role_label: '读者', sub_label: '', badge_tone: '', content: '请问几点闭馆？', time_short: '12-04 09:00', time_full: '2026-12-04 09:00', seq: 42, is_current: true, status: '' }];
    if (historyStep >= 1) {
      items.push({ role: 'staff', role_label: '馆员 (lib_replier)', sub_label: '人工回复', badge_tone: 'good', content: '晚上十点闭馆。', time_short: '12-04 09:01', time_full: '2026-12-04 09:01', seq: null, is_current: false, status: 'sent' });
    }
    return Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve({
        seq: 42, topic_kind: 'single', topic_label: '新话题', is_new_topic: true,
        summary_text: '共 ' + items.length + ' 条记录', case: null,
        reply: { permitted: true, can_reply: true, action: '/dashboard/librarian/inbox/42/reply', can_draft_preset: true, quota_badge: '可回复 · 剩 47小时 · ' + historyStep + '/5', quota_tone: 'good', blocked_note: '' },
        items,
      }),
    });
  },
  DOMParser: function() { this.parseFromString = () => ({ body: mkNode('body') }); },
};
global.fetch = global.window.fetch;
global.DOMParser = global.window.DOMParser;
global.document = {
  hidden: false,
  activeElement: null,
  body,
  addEventListener() {},
  contains(n) { return body.contains(n) || ib.contains(n); },
  createElement(tag) { return mkNode(tag); },
  getElementById(id) {
    if (id === 'inbox') return ib;
    if (id === 'inbox-history-dialog') return body.children.find(c => c.id === id) || null;
    return null;
  },
  querySelector() { return null; },
  querySelectorAll() { return []; },
};
global.setTimeout = () => 1;
global.clearTimeout = () => {};
eval(src);
async function flush() { for (let i = 0; i < 12; i++) await Promise.resolve(); }
function clickTrig(t) {
  ib.dispatch('click', { target: t, button: 0, metaKey: false, ctrlKey: false, shiftKey: false, altKey: false, preventDefault() {} });
}
(async () => {
  // Case A: viewer without reply permission -> composer stays hidden
  clickTrig(trigNoPerm);
  await flush();
  const dlg = body.children.find(c => c.id === 'inbox-history-dialog');
  const replyBox = dlg.querySelector('.inbox-history-reply');
  const noPermHidden = replyBox.hidden;
  const noPermHasForm = !!replyBox.querySelector('.inbox-history-reply-form');

  // Message preview and Reply open the same conversation. Reply focuses the composer.
  clickTrig(trigMessage);
  await flush();
  const messageUrl = calls[calls.length - 1].url;
  const messageAction = replyBox.querySelector('.inbox-history-reply-form').getAttribute('action');
  clickTrig(trigCanReply);
  await flush();
  const replyUrl = calls[calls.length - 1].url;
  const form1 = replyBox.querySelector('.inbox-history-reply-form');
  const ta1 = replyBox.querySelector('.inbox-history-reply-textarea');
  const replyFocused = document.activeElement === ta1;
  const placeholder = ta1 ? ta1.getAttribute('placeholder') : '';
  const formAction = form1 ? form1.getAttribute('action') : '';

  // Empty submit blocked client-side
  const beforeEmptyCalls = calls.length;
  ta1.value = '   ';
  form1.dispatch('submit', { preventDefault() {} });
  await flush();
  const emptyDidPost = calls.length !== beforeEmptyCalls;

  // Failed POST preserves draft and displays error
  postMode = 'fail';
  ta1.value = '晚上十点闭馆。';
  form1.dispatch('submit', { preventDefault() {} });
  await flush();
  const draftPreserved = ta1.value;
  const failStatus = replyBox.querySelector('.inbox-history-reply-status').textContent;

  const uncertain = [];
  for (postMode of ['offline', 'html', 'empty']) {
    form1.dispatch('submit', { preventDefault() {} });
    await flush();
    uncertain.push([ta1.value, replyBox.querySelector('.inbox-history-reply-status').textContent]);
  }

  // Successful POST refreshes history, adds staff bubble, scrolls to bottom, shows confirmation
  postMode = 'ok';
  form1.dispatch('submit', { preventDefault() {} });
  await flush();
  const histBody = dlg.querySelector('.inbox-history-body');
  const okStatus = replyBox.querySelector('.inbox-history-reply-status').textContent;
  const scrolledToBottom = histBody.scrollTop === histBody.scrollHeight;
  const renderedTexts = [];
  (function walk(n) {
    if (n.className && n.className.includes('inbox-history-item-body')) renderedTexts.push(n.textContent);
    (n.children || []).forEach(walk);
  })(histBody);

  // Case C: expired quota -> hides form, shows blocked note
  clickTrig(trigBlocked);
  await flush();
  const blockedHasForm = !!replyBox.querySelector('.inbox-history-reply-form');
  const blockedNote = replyBox.querySelector('.inbox-history-reply-blocked').textContent;

  console.log(JSON.stringify({
    noPermHidden,
    noPermHasForm,
    messageUrl,
    messageAction,
    replyUrl,
    replyFocused,
    placeholder,
    formAction,
    emptyDidPost,
    draftPreserved,
    failStatus,
    uncertain,
    okStatus,
    scrolledToBottom,
    renderedTexts,
    blockedHasForm,
    blockedNote,
    postCalls: calls.filter(c => c.method === 'POST'),
  }));
})();
"""
                    out = subprocess.run(
                        [node_bin, "-e", harness],
                        input=_LIBRARIAN_TABS_SCRIPT,
                        text=True,
                        capture_output=True,
                        check=True,
                        timeout=10,
                    ).stdout
                    js_res = json.loads(out)
                    self.assertTrue(js_res["noPermHidden"])
                    self.assertFalse(js_res["noPermHasForm"])
                    self.assertEqual(js_res["messageUrl"], "/dashboard/librarian/inbox/42/history?scope=session")
                    self.assertEqual(js_res["replyUrl"], js_res["messageUrl"])
                    self.assertEqual(js_res["messageAction"], js_res["formAction"])
                    self.assertTrue(js_res["replyFocused"])
                    self.assertIn("最多 600 字", js_res["placeholder"])
                    self.assertNotIn("字节", js_res["placeholder"])
                    self.assertEqual(js_res["formAction"], "/dashboard/librarian/inbox/42/reply")
                    self.assertFalse(js_res["emptyDidPost"])
                    self.assertEqual(js_res["draftPreserved"], "晚上十点闭馆。")
                    self.assertIn("发送失败", js_res["failStatus"])
                    self.assertIn("微信回复已发送", js_res["okStatus"])
                    self.assertTrue(js_res["scrolledToBottom"])
                    self.assertEqual(js_res["renderedTexts"], ["请问几点闭馆？", "晚上十点闭馆。"])
                    self.assertFalse(js_res["blockedHasForm"])
                    self.assertIn("48 小时", js_res["blockedNote"])
                    for draft, message in js_res["uncertain"]:
                        self.assertEqual(draft, "晚上十点闭馆。")
                        self.assertIn("核对微信记录", message)
                    self.assertEqual(len(js_res["postCalls"]), 5)
                    self.assertIn("reply_text=", js_res["postCalls"][-1]["body"])
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
