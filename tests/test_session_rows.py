from __future__ import annotations

import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from support_backend.dashboard_inbox_history import format_inbox_history_payload
from frontend.dashboard_inbox import render_inbox
from support_backend.db import SupportStore
from support_backend.filters import FilterDecision


def _row_seqs(html: str) -> list[int]:
    return [int(seq) for seq in re.findall(r'<li\b[^>]*data-inbox-seq="(\d+)"', html)]


def _row_attrs(html: str, seq: int) -> str:
    match = re.search(rf'<li\b[^>]*id="inbox-{seq}"[^>]*>', html)
    assert match is not None, f"Missing session row for seq={seq}"
    return match.group(0)


def _forms(html: str) -> dict[str, str]:
    return dict(re.findall(r'<form\b[^>]*action="([^"]+)"[^>]*>(.*?)</form>', html, re.S))


class SessionRowTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.now = 1_800_000_000.0
        self.message_id = 0
        self.store = self.enterContext(SupportStore(
            root / "sessions.sqlite", merge_enabled=True, clock=lambda: self.now,
        ))

    def ingest(self, text: str, *, reader: str = "reader", category: str = "question"):
        self.message_id += 1
        event = self.store.ingest_event(
            {
                "transport": "cloud", "msg_type": "text", "msg_id": str(self.message_id),
                "from_user": reader, "to_user": "library", "content": text,
                "create_time": str(int(self.now)),
            },
            FilterDecision(category=category, reason=category, normalized_text=text),
        )
        self.now += 1
        return event

    def new_batch(self, text: str, *, reader: str = "reader"):
        event = self.ingest(text, reader=reader)
        self.store.flush_batch(event.batch.batch_id)
        self.now += 300
        return event

    def reply(self, kind: str, ref_id: int, content: str, *, reader: str = "reader", status: str = "sent"):
        return self.store.record_outbound_reply(
            account_id="library", reader_id=reader, trigger_kind=kind, trigger_ref_id=ref_id,
            content=content, status=status, delivery_mode="shadow" if status == "shadow" else "direct_https",
        )

    def create_case(self, event, summary: str, *, kind: str = "staff_todo"):
        case = self.store.create_staff_case(
            account_id="library", reader_id="reader", case_kind=kind, summary=summary,
            source_event_seq=event.seq, source_batch_id=event.batch.batch_id,
        )
        assert case is not None
        return case

    def test_session_reply_covers_previous_batch_without_enabling_its_draft(self) -> None:
        first = self.ingest("哪里可以充电？<原文>")
        second = self.ingest("自习区有插座吗？")
        self.assertEqual(first.batch.batch_id, second.batch.batch_id)
        self.store.flush_batch(first.batch.batch_id)
        draft_id = self.reply("tier2_short", first.batch.batch_id, "旧批次参考草稿", status="shadow")
        self.now += 300
        latest = self.new_batch("手机可以联网吗？")
        self.reply("staff_dashboard_reply", latest.seq, "手机可以联网。")

        html = render_inbox(self.store, can_reply=True, can_ignore=True)
        self.assertEqual(_row_seqs(html), [latest.seq])
        self.assertIn('data-inbox-total="1"', html)
        attrs = _row_attrs(html, latest.seq)
        for attr in ('data-handled="1"', 'data-auto-handled="0"', 'data-staff-replied="1"', 'data-ignored="0"'):
            self.assertIn(attr, attrs)
        self.assertIn("会话 3 条消息", html)
        self.assertEqual(html.count(">馆员已回复<"), 1)
        self.assertLess(html.index("手机可以联网吗？"), html.index(">馆员已回复<"))
        self.assertEqual(_row_seqs(render_inbox(self.store, inbox_filter="hide_replied")), [])
        for hidden in ("查看更早消息", "哪里可以充电？", "自习区有插座吗？", "旧批次参考草稿"):
            self.assertNotIn(hidden, html)
        self.assertRegex(html, rf'<button[^>]*data-inbox-history-seq="{latest.seq}"[^>]*>手机可以联网吗？</button>')
        history = format_inbox_history_payload(
            self.store.get_inbox_message_history(latest.seq, scope="session"), can_reply=True,
        )
        self.assertEqual(
            [(item["seq"], item["content"]) for item in history["items"] if item["role"] == "reader"],
            [(first.seq, "哪里可以充电？<原文>"), (second.seq, "自习区有插座吗？"), (latest.seq, "手机可以联网吗？")],
        )
        self.assertEqual(
            [(item["role"], item["status"], item["content"]) for item in history["items"] if item["role"] != "reader"],
            [("staff", "sent", "手机可以联网。")],
        )

        forms = _forms(html)
        old_prefix = f"/dashboard/librarian/inbox/{second.seq}/"
        new_prefix = f"/dashboard/librarian/inbox/{latest.seq}/"
        self.assertCountEqual(forms, [new_prefix + "ignore", new_prefix + "to-staff"])
        self.assertRegex(forms[new_prefix + "ignore"], r'name="session_version" value="[^\"]+"')
        self.assertNotIn('name="batch_seqs"', forms[new_prefix + "ignore"])
        self.assertNotIn('name="batch_seqs"', forms[new_prefix + "to-staff"])
        self.assertNotIn(old_prefix + f"shadow/{draft_id}/send", html)
        self.assertNotIn("data-fill-shadow", html)
        self.assertEqual(html.count("data-history-reply"), 1)
        self.assertIn(f'data-inbox-history-seq="{latest.seq}" data-history-reply', html)
        self.assertEqual(html.count('popovertarget="inbox-operations-'), 1)

    def test_new_question_after_greeting_and_mixed_reply_filters(self) -> None:
        greeting = self.ingest("你好", category="greeting")
        self.reply("greeting", greeting.seq, "您好！")
        self.now += 300
        latest = self.new_batch("请问知网怎么用？")

        for mode in ("unreplied", "hide_replied"):
            html = render_inbox(self.store, inbox_filter=mode)
            self.assertEqual(_row_seqs(html), [latest.seq])
            attrs = _row_attrs(html, latest.seq)
            self.assertIn('data-auto-replied="0"', attrs)
            self.assertIn('data-auto-handled="0"', attrs)
            self.assertIn('data-handled="0"', attrs)
            self.assertEqual(html.count(">未回复<"), 1)
            self.assertLess(html.index("请问知网怎么用？"), html.index(">未回复<"))
            self.assertNotIn("inbox-session-cases", html)

        history = format_inbox_history_payload(self.store.get_inbox_message_history(latest.seq, scope="session"))
        self.assertEqual(
            [(item["status"], item["content"]) for item in history["items"] if item["role"] == "auto"],
            [("sent", "您好！")],
        )
        self.reply("staff_dashboard_reply", latest.seq, "请使用图书馆网站。")
        html = render_inbox(self.store, inbox_filter="unreplied")
        attrs = _row_attrs(html, latest.seq)
        self.assertIn('data-handled="1"', attrs)
        self.assertIn('data-auto-handled="0"', attrs)
        self.assertIn('data-auto-replied="0"', attrs)
        self.assertIn('data-staff-replied="1"', attrs)
        self.assertEqual(_row_seqs(render_inbox(self.store, inbox_filter="hide_replied")), [])

        self.reply("preset_exact", latest.batch.batch_id, "使用图书馆网站。")
        html = render_inbox(self.store)
        self.assertEqual(html.count(">智能客服已回复<"), 1)
        self.assertIn(">智能客服已回复</summary>", html)
        attrs = _row_attrs(html, latest.seq)
        self.assertIn('data-auto-handled="1"', attrs)
        self.assertEqual(_row_seqs(render_inbox(self.store, inbox_filter="unreplied")), [])

    def test_case_progress_counts_only_closed_and_redacts_other_department(self) -> None:
        first = self.new_batch("借书证问题")
        second = self.new_batch("网络问题")
        latest = self.new_batch("误发了这一条")
        closed = self.create_case(first, "本部门<结案摘要>")
        restricted = self.create_case(second, "不得泄露的部门摘要")
        ignored = self.create_case(latest, "忽略工单")
        self.store.close_staff_case(closed.case_id, resolution_note="内部结案说明不展示")
        self.store.transfer_staff_case(
            restricted.case_id, expected_department="circulation", target_department="technology",
            actor="alice", reason="内部转派理由不展示",
        )
        self.store.mark_staff_case_replied(restricted.case_id, "内部工单留言不展示")
        self.reply("staff_case_reply", restricted.case_id, "请尝试重新联网。")
        self.store.ignore_staff_case(ignored.case_id)

        html = render_inbox(self.store, can_reply=True, can_ignore=True, department="circulation")
        self.assertEqual(_row_seqs(html), [latest.seq])
        self.assertIn("工单已完成 1/2", html)
        self.assertIn("流通部 · 已结案", html)
        self.assertIn("技术部 · 已处理 · 等待读者", html)
        self.assertIn("流通部 · 已忽略", html)
        self.assertIn("本部门&lt;结案摘要&gt;", html)
        history = format_inbox_history_payload(
            self.store.get_inbox_message_history(latest.seq, department="circulation", scope="session"),
        )
        self.assertEqual(
            [(item["status"], item["content"]) for item in history["items"] if item["role"] == "staff"],
            [("sent", "请尝试重新联网。")],
        )
        for hidden in ("不得泄露的部门摘要", "内部结案说明不展示", "内部转派理由不展示", "内部工单留言不展示", f"#{restricted.case_id}"):
            self.assertNotIn(hidden, html)
        self.assertCountEqual(
            re.findall(r'data-inbox-history-seq="(\d+)" data-session-case-link', html),
            [str(first.seq), str(latest.seq)],
        )
        self.assertEqual(_forms(html), {})
        self.assertEqual(html.count("data-history-reply"), 1)

    def test_open_emergency_in_earlier_batches_requires_one_confirmation(self) -> None:
        older = self.new_batch("请馆员紧急到场")
        second = self.new_batch("另有同学跌倒")
        latest = self.new_batch("后续消息")
        case = self.create_case(older, "紧急求助", kind="emergency")
        second_case = self.create_case(second, "紧急求助二", kind="emergency")
        html = render_inbox(self.store, can_ignore=True)
        self.assertEqual(_row_seqs(html), [latest.seq])
        meta = html.split('<div class="inbox-session-meta">', 1)[1].split("</div>", 1)[0]
        self.assertIn("紧急事项待处理", meta)
        self.assertIn("流通部 · 待回复", html)
        self.assertIn("工单已完成 0/2", html)
        self.assertIn(f'data-inbox-history-seq="{older.seq}" data-session-case-link', html)
        forms = _forms(html)
        self.assertCountEqual(forms, [
            f"/dashboard/librarian/inbox/{latest.seq}/ignore",
            f"/dashboard/librarian/inbox/{latest.seq}/to-staff",
        ])
        ignore = forms[f"/dashboard/librarian/inbox/{latest.seq}/ignore"]
        self.assertRegex(ignore, r'name="session_version" value="[^\"]+"')
        self.assertEqual(ignore.count('name="confirm" value="yes" required'), 1)
        self.assertNotIn('name="ignore_version"', ignore)
        self.assertNotIn('name="batch_seqs"', ignore)
        self.assertIn("确认非紧急求助，无需回复", ignore)
        self.assertEqual(ignore.count("工单最新读者留言"), 2)
        self.assertIn("请馆员紧急到场", ignore)
        self.assertIn("另有同学跌倒", ignore)
        self.store.close_staff_case(case.case_id)
        self.store.close_staff_case(second_case.case_id)
        closed = render_inbox(self.store, can_ignore=True)
        self.assertNotIn("紧急事项待处理", closed)
        self.assertNotIn('name="confirm"', _forms(closed)[f"/dashboard/librarian/inbox/{latest.seq}/ignore"])

    def test_to_staff_uses_latest_eligible_unlinked_batch(self) -> None:
        earliest = self.new_batch("早先的问题")
        selected_time = datetime.fromtimestamp(self.now, timezone(timedelta(hours=8))).strftime("%m-%d %H:%M")
        first = self.ingest("借阅机怎么用？<原文>")
        second = self.ingest("可以自助续借吗？")
        self.assertEqual(first.batch.batch_id, second.batch.batch_id)
        self.store.flush_batch(first.batch.batch_id)
        self.now += 300
        latest = self.new_batch("已建立人工工单的问题")
        self.create_case(latest, "借阅问题")

        html = render_inbox(self.store, can_ignore=True, department="circulation")
        forms = _forms(html)
        self.assertCountEqual(forms, [
            f"/dashboard/librarian/inbox/{latest.seq}/ignore",
            f"/dashboard/librarian/inbox/{second.seq}/to-staff",
        ])
        confirmation = forms[f"/dashboard/librarian/inbox/{second.seq}/to-staff"]
        self.assertIn(f'name="batch_seqs" value="{first.seq},{second.seq}"', confirmation)
        self.assertIn("以下 2 条私信", confirmation)
        self.assertEqual(re.findall(r"<time\b[^>]*>([^<]*)</time>", confirmation), [selected_time, selected_time])
        self.assertIn("借阅机怎么用？&lt;原文&gt;", confirmation)
        self.assertIn("可以自助续借吗？", confirmation)
        self.assertNotIn("<原文>", confirmation)
        self.assertNotIn("早先的问题", confirmation)
        self.assertNotIn("已建立人工工单的问题", confirmation)
        self.assertNotRegex(confirmation, r"<a\b|data-inbox-history-seq")
        self.assertNotIn(f"/dashboard/librarian/inbox/{earliest.seq}/to-staff", html)
        self.assertNotIn("/to-staff", render_inbox(self.store, can_ignore=True, department="technology"))

    def test_ignore_or_restore_depends_on_entire_session(self) -> None:
        older = self.new_batch("首条消息")
        latest = self.new_batch("最后一条消息")
        self.store.ignore_inbox_event(latest.seq, ignored_by="manager")
        prefix = f"/dashboard/librarian/inbox/{latest.seq}/"

        partial = render_inbox(self.store, can_ignore=True)
        self.assertIn('data-ignored="0"', _row_attrs(partial, latest.seq))
        self.assertIn(prefix + "ignore", _forms(partial))
        self.assertNotIn(prefix + "restore", _forms(partial))
        self.store.ignore_inbox_event(older.seq, ignored_by="manager")
        ignored = render_inbox(self.store, can_ignore=True)
        self.assertIn('data-ignored="1"', _row_attrs(ignored, latest.seq))
        forms = _forms(ignored)
        self.assertIn(prefix + "restore", forms)
        self.assertNotIn(prefix + "ignore", forms)
        self.assertRegex(forms[prefix + "restore"], r'name="session_version" value="[^\"]+"')
        self.assertNotIn('name="batch_seqs"', forms[prefix + "restore"])
        self.assertNotIn('name="confirm"', forms[prefix + "restore"])

    def test_readonly_session_history_preserves_older_link(self) -> None:
        title = "图书馆借阅指南"
        url = "https://library.example/guide"
        link = self.store.ingest_event(
            {
                "transport": "cloud", "msg_type": "link", "msg_id": "link-only",
                "from_user": "reader", "to_user": "library", "content": title,
                "raw_body": f"<xml><Title>{title}</Title><Url>{url}</Url></xml>",
            },
            FilterDecision(category="question", reason="question", normalized_text=title),
        )
        if link.batch is not None:
            self.store.flush_batch(link.batch.batch_id)
        self.now += 3600
        latest = self.new_batch("指南里的续借方法还适用吗？")
        html = render_inbox(self.store, can_reply=False, can_ignore=False)
        self.assertEqual(_row_seqs(html), [latest.seq])
        self.assertRegex(html, rf'<button[^>]*data-inbox-history-seq="{latest.seq}"[^>]*>指南里的续借方法还适用吗？</button>')
        self.assertNotIn(title, html)
        self.assertNotIn(url, html)
        self.assertNotIn('data-history-reply', html)
        history = format_inbox_history_payload(self.store.get_inbox_message_history(latest.seq, scope="session"))
        self.assertFalse(history["reply"]["permitted"])
        self.assertEqual([item["seq"] for item in history["items"]], [link.seq, latest.seq])
        self.assertEqual(history["items"][0]["link_meta"], {"url": url, "title": title, "description": ""})

    def test_activity_order_pagination_uses_full_sequence_snapshot(self) -> None:
        events = [self.new_batch(f"咨询 {i}", reader=f"reader-{i}") for i in range(6)]
        self.reply("staff_dashboard_reply", events[0].seq, "较晚发出的回复", reader="reader-0")
        activity_label = datetime.fromtimestamp(self.now, timezone(timedelta(hours=8))).strftime("%m-%d %H:%M")
        expected = [events[0].seq, *(event.seq for event in reversed(events[1:]))]
        first = render_inbox(self.store, page_size=5)
        self.assertEqual(_row_seqs(first), expected[:5])
        self.assertIn(f"最后交流 {activity_label}", first)
        self.assertIn('data-inbox-total="6"', first)
        self.assertIn(f"inbox_page=2:{events[-1].seq}", first)
        self.new_batch("分页期间的来信", reader="new-reader")
        second = render_inbox(self.store, page=2, page_size=5, through_seq=events[-1].seq)
        self.assertEqual(_row_seqs(second), expected[5:])
        self.assertIn('data-inbox-total="6"', second)
