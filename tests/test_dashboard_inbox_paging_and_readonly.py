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
    )
else:
    from _dashboard_inbox_fixtures import (
        _InboxProjectionTestsSupport,
        _inbox_row_count,
    )

class InboxProjectionTestsPagingAndReadonly(_InboxProjectionTestsSupport):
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

if __name__ == "__main__":
    unittest.main()
