from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path

from support_backend.dashboard_inbox import render_inbox
from support_backend.db import SupportStore
from support_backend.filters import classify_message


class InboxProjectionTests(unittest.TestCase):
    def test_projects_reader_messages_and_pages_by_sequence(self):
        now = [1_800_000_000.0]
        with tempfile.TemporaryDirectory() as temp:
            store = SupportStore(Path(temp) / "inbox.db", clock=lambda: now[0])
            try:
                seqs = []
                private_id = "o_private_<unique>&"
                for index in range(52):
                    content = "<reader> & private"
                    payload = {
                        "transport": "cloud", "msg_type": "text", "event": "",
                        "msg_id": str(index), "from_user": private_id, "to_user": "library",
                        "content": content, "create_time": "1800000000",
                    }
                    result = store.ingest_event(payload, classify_message(msg_type="text", content=content), client_ip="")
                    seqs.append(result.seq)
                callback = {"transport": "cloud", "msg_type": "event", "event": "subscribe", "from_user": "reader", "to_user": "library", "content": "", "create_time": "1800000000"}
                store.ingest_event(callback, classify_message(msg_type="event", content="", event="subscribe"), client_ip="")
                no_sender = {"transport": "cloud", "msg_type": "text", "event": "", "from_user": "", "to_user": "library", "content": "synthetic", "create_time": "1800000000"}
                store.ingest_event(no_sender, classify_message(msg_type="text", content="synthetic"), client_ip="")
                first = render_inbox(store)
                self.assertEqual(first.count('class="case-state"'), 50)
                self.assertIn("更早私信", first)
                self.assertIn("&lt;reader&gt; &amp; private", first)
                self.assertNotIn(private_id, first)
                self.assertNotIn("o_private_&lt;unique&gt;&amp;", first)
                older = render_inbox(store, before=seqs[2])
                self.assertEqual(older.count('class="case-state"'), 2)
                self.assertNotIn("更早私信", older)
                self.assertIn("返回最新", older)
                now[0] += 8 * 24 * 3600
                self.assertIn("当前没有保留中的读者私信", render_inbox(store))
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
                self.assertIn("未结案", rendered)
                self.assertIn("图片消息", rendered)
                self.assertIn("https://example.invalid/path", rendered)
                self.assertIn("建议增加自习室座位", rendered)
                self.assertIn("灰度入组消息", rendered)
                self.assertNotIn("文本消息", rendered)
                self.assertNotIn(keyword, rendered)
                self.assertIn("&lt;b&gt;markup &amp; text&lt;/b&gt;", rendered)
                self.assertNotIn("<b>markup & text</b>", rendered)
            finally:
                store.close()

    def test_can_reply_shows_eligible_form_staff_log_and_preset_checkbox(self):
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

                rendered = render_inbox(
                    store,
                    can_reply=True,
                    can_draft_preset=True,
                    active_view="inbox",
                    show_closed=True,
                )
                self.assertIn('class="case-row case-row--compact"', rendered)
                self.assertIn('class="inbox-reply-log"', rendered)
                self.assertIn("已回复（alice&lt;b&gt;", rendered)
                self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", rendered)
                self.assertIn("回复（剩47h·1/5）", rendered)
                self.assertIn(f'action="/dashboard/librarian/inbox/{res.seq}/reply"', rendered)
                self.assertIn('<input type="hidden" name="view" value="inbox">', rendered)
                self.assertIn('<input type="hidden" name="show" value="all">', rendered)
                self.assertIn('name="reply_text"', rendered)
                self.assertNotIn('name="save_preset_draft"', rendered)
                self.assertIn("自动检测可沉淀模板", rendered)
                self.assertIn("发送微信回复", rendered)
                self.assertNotIn("文本消息", rendered)
                self.assertNotIn(secret_reader, rendered)
                self.assertNotIn("<script>", rendered)
                self.assertIsNone(re.search(r"\bon[a-z]+\s*=", rendered, re.IGNORECASE))

                no_draft = render_inbox(store, can_reply=True, can_draft_preset=False)
                self.assertNotIn('name="save_preset_draft"', no_draft)
                self.assertNotIn("自动检测可沉淀模板", no_draft)
                self.assertIn('<input type="hidden" name="show" value="open">', no_draft)
            finally:
                store.close()

    def test_can_reply_blocks_expired_window_and_exhausted_quota(self):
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
                self.assertIn('<span class="inbox-quota-blocked">超48h</span>', rendered)
                self.assertIn('<span class="inbox-quota-blocked">额度满</span>', rendered)
                self.assertIn("已超 48 小时回复窗口或已达 5 条上限，请前往微信公众号后台回复。", rendered)
                self.assertNotIn(f'action="/dashboard/librarian/inbox/{res_old.seq}/reply"', rendered)
                self.assertNotIn(f'action="/dashboard/librarian/inbox/{res_full.seq}/reply"', rendered)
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
                self.assertEqual(rendered_all.count('data-auto-replied="1"'), 3)
                self.assertEqual(rendered_all.count('data-auto-replied="0"'), 3)
                self.assertIn('<span class="badge good case-state">智能客服已回复</span>', rendered_all)
                self.assertIn('<span class="badge ochre case-state">智能客服已回复·转人工</span>', rendered_all)
                self.assertIn("智能客服 · 大模型回答", rendered_all)
                self.assertIn("普通图书可续借 1 次。&lt;script&gt;bad()&lt;/script&gt;", rendered_all)
                self.assertIn("已为您转交馆员人工处理。", rendered_all)
                self.assertIn("智能客服（影子未发送） · 标准预设", rendered_all)
                self.assertIn("闭馆时间为 22:00（影子拟回复）。", rendered_all)
                self.assertIn("智能客服（发送失败） · 大模型引文回答", rendered_all)
                self.assertIn("感谢您的建议，已记录反馈。", rendered_all)
                self.assertNotIn("<script>bad()</script>", rendered_all)
                self.assertNotIn("o_secret_", rendered_all)

                # Filtered view hides sent auto-replied messages, keeps shadow / failed / unreplied
                rendered_unreplied = render_inbox(
                    store,
                    can_reply=True,
                    active_view="inbox",
                    hide_auto_replied=True,
                )
                self.assertNotIn("图书可以续借几次？", rendered_unreplied)
                self.assertNotIn("请帮我核实我的借阅异常记录", rendered_unreplied)
                self.assertNotIn("建议三楼增加饮水机", rendered_unreplied)
                self.assertIn("影子模式下提问闭馆时间", rendered_unreplied)
                self.assertIn("发送失败的提问内容", rendered_unreplied)
                self.assertIn("这条消息还没有智能客服回复", rendered_unreplied)
                self.assertIn('data-inbox-count="3"', rendered_unreplied)
                self.assertEqual(rendered_unreplied.count('data-auto-replied="1"'), 0)
                self.assertEqual(rendered_unreplied.count('data-auto-replied="0"'), 3)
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
                self.assertEqual(p1.count('class="case-state"'), 20)
                self.assertIn("第 1 / 3 页（共 55 条）", p1)
                self.assertIn("私信消息 #54", p1)
                self.assertNotIn("私信消息 #34", p1)
                self.assertIn("inbox_page=2", p1)
                self.assertIn("page_size=20", p1)
                self.assertNotIn("上一页", p1)

                p2 = render_inbox(store, page=2, page_size=20)
                self.assertEqual(p2.count('class="case-state"'), 20)
                self.assertIn("第 2 / 3 页（共 55 条）", p2)
                self.assertIn("私信消息 #34", p2)
                self.assertIn("上一页", p2)
                self.assertIn("下一页（更早私信）", p2)

                p3 = render_inbox(store, page=3, page_size=20)
                self.assertEqual(p3.count('class="case-state"'), 15)
                self.assertIn("第 3 / 3 页（共 55 条）", p3)
                self.assertIn("私信消息 #00", p3)
                self.assertNotIn("下一页（更早私信）", p3)

                p100 = render_inbox(store, page=1, page_size=100)
                self.assertEqual(p100.count('class="case-state"'), 55)
                self.assertNotIn('aria-label="私信分页"', p100)

                # Clamping below min (5)
                p_min = render_inbox(store, page=1, page_size=1)
                self.assertEqual(p_min.count('class="case-state"'), 5)
            finally:
                store.close()

    def test_readonly_shows_staff_replies_maxlength_600_malformed_timestamp_and_total_count_reuse(self):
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

                # can_reply=False still renders staff reply history; can_reply=True uses maxlength="600"
                readonly_html = render_inbox(store, can_reply=False)
                self.assertIn("已回复（alice", readonly_html)
                self.assertIn("请携带证件到总服务台重置。", readonly_html)
                self.assertNotIn('class="reply-form"', readonly_html)

                writable_html = render_inbox(store, can_reply=True)
                self.assertIn('maxlength="600"', writable_html)
                self.assertNotIn('maxlength="900"', writable_html)

                # Passing total_count skips duplicate count_librarian_inbox() query
                with mock.patch.object(
                    store, "count_librarian_inbox", side_effect=AssertionError("should not be called")
                ):
                    reused = render_inbox(store, can_reply=False, total_count=1)
                self.assertIn('data-inbox-total="1"', reused)

                # Malformed received_at_utc falls back cleanly instead of raising ValueError
                bad_rows = store.list_librarian_inbox(limit=10)
                bad_rows[0]["received_at_utc"] = "not-a-timestamp"
                with mock.patch.object(store, "list_librarian_inbox", return_value=bad_rows):
                    safe_html = render_inbox(store, can_reply=False, total_count=1)
                self.assertIn("not-a-timestamp", safe_html)
            finally:
                store.close()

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
                self.assertIn("智能客服（alice 确认实发） · 标准预设", after_html)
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

                # All view renders both sent and shadow preset_learned replies with "自学习预设"
                all_html = render_inbox(store, can_reply=True, active_view="inbox")
                expected_action = (
                    f'action="/dashboard/librarian/inbox/{res_shadow.seq}/shadow/{shadow_reply_id}/send"'
                )
                self.assertIn("智能客服 · 自学习预设", all_html)
                self.assertIn("周末 8:00 准时开馆。", all_html)
                self.assertIn("智能客服（影子未发送） · 自学习预设", all_html)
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
                self.assertIn("智能客服（alice 确认实发） · 自学习预设", after_html)
                self.assertNotIn(expected_action, after_html)
                self.assertEqual(after_html.count('data-auto-replied="1"'), 2)
                self.assertEqual(store.count_librarian_inbox(hide_auto_replied=True), 0)
                self.assertEqual(store.list_librarian_inbox(hide_auto_replied=True), [])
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


if __name__ == "__main__":
    unittest.main()
