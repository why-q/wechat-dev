from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path
from support_backend.dashboard_inbox import render_inbox
from support_backend.db import SupportStore
from support_backend.filters import classify_message

if __package__:
    from tests._dashboard_inbox_fixtures import (
        _InboxProjectionTestsSupport,
    )
else:
    from _dashboard_inbox_fixtures import (
        _InboxProjectionTestsSupport,
    )

class InboxProjectionTestsAutoReplyFilters(_InboxProjectionTestsSupport):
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

if __name__ == "__main__":
    unittest.main()
