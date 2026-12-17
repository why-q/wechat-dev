from __future__ import annotations

import re
import unittest

from support_backend.dashboard_librarian import render_librarian_workbench


def _sample_analytics() -> dict:
    return {
        "snapshot_at_utc8": "2026-11-28 16:20",
        "open_emergency": [
            {
                "case_id": 101,
                "case_kind": "emergency",
                "summary": "电梯内有人受困",
                "latest_message": "三楼东侧电梯突然停电困住两位读者",
                "created_at_utc8": "2026-11-28 16:08",
                "created_hm": "16:08",
                "wait_minutes": 12,
                "reader_id": "o_secret_emg_openid_999",
                "messages": [
                    {
                        "sender_role": "reader",
                        "content": "三楼东侧电梯突然停电困住两位读者",
                        "created_hm": "16:08",
                    }
                ],
            }
        ],
        "open_todo": [
            {
                "case_id": 201,
                "case_kind": "staff_todo",
                "summary": "预约书到馆后如何领取",
                "latest_message": "收到到馆通知后，可以请同事代取吗？",
                "created_at_utc8": "2026-11-28 14:19",
                "created_hm": "14:19",
                "wait_minutes": 121,
                "reader_id": "o_secret_todo_openid_201",
                "messages": [
                    {
                        "sender_role": "reader",
                        "content": "收到到馆通知后，可以请同事代取吗？",
                        "created_hm": "14:19",
                    },
                    {
                        "sender_role": "staff",
                        "content": "请携带双方证件到总服务台。",
                        "created_hm": "14:25",
                    },
                ],
            },
            {
                "case_id": 202,
                "case_kind": "staff_todo",
                "summary": "馆际互借到书通知",
                "latest_message": "请问馆际互借的书到了怎么通知？",
                "created_at_utc8": "2026-11-28 15:37",
                "created_hm": "15:37",
                "wait_minutes": 43,
                "messages": [
                    {
                        "sender_role": "reader",
                        "content": "请问馆际互借的书到了怎么通知？",
                        "created_hm": "15:37",
                    }
                ],
            },
            {
                "case_id": 203,
                "case_kind": "staff_todo",
                "summary": "借阅证补办材料",
                "latest_message": "学生证丢了补办要什么？",
                "created_at_utc8": "2026-11-28 16:14",
                "created_hm": "16:14",
                "wait_minutes": 6,
                "messages": [],
            },
        ],
        "open_counts": {"total": 4, "emergency": 1, "staff_todo": 3},
        "wait_buckets": {"emergency": 1, "over_60m": 1, "m30_60": 1, "under_30m": 1},
        "longest_wait": {"minutes": 121, "created_hm": "14:19", "summary": "预约书到馆后如何领取"},
        "today_stats": {"created": 19, "closed": 12, "close_rate_pct": 63.2},
        "response_stats": {
            "avg_minutes": 24,
            "recent_durations": [18, 22, 15, 29, 31, 24],
            "sample_count": 6,
            "scope": "recent",
        },
        "latency_buckets": {
            "le_10m": 3,
            "m10_20": 4,
            "m20_30": 3,
            "gt_30m": 2,
            "total": 12,
            "within_30m_pct": 83,
        },
        "hourly_pace_today": [
            {"hour": 9, "label": "09:00", "created": 1, "closed": 1},
            {"hour": 14, "label": "14:00", "created": 4, "closed": 2},
            {"hour": 16, "label": "16:00", "created": 3, "closed": 1},
        ],
        "recent_closed": [
            {
                "case_id": 300 + i,
                "case_kind": "staff_todo",
                "summary": f"已结咨询 #{i}",
                "closed_at_utc8": f"2026-11-28 15:{10 + i:02d}",
                "resolution_note": f"已在公众号回复 #{i}",
                "duration_minutes": 12 + i,
                "reader_id": f"o_secret_closed_{i}",
            }
            for i in range(8)
        ],
        "recent_feedbacks": [
            {
                "feedback_id": 501,
                "created_at_utc8": "2026-11-28 15:12 UTC+8",
                "content": "建议三楼自习室增加插座",
                "status": "open",
                "staff_note": "已转物业评估",
                "reader_id": "o_secret_fb_openid_501",
            }
        ],
    }


class LibrarianWorkbenchTests(unittest.TestCase):
    def _case_dialog(self, html_out: str, case_id: int, action: str) -> str:
        dialog_id = f"inbox-operation-case-{case_id}-{action}"
        self.assertRegex(html_out, rf'<button\b[^>]*aria-controls="{dialog_id}"')
        dialogs = re.findall(rf'<dialog\b[^>]*id="{dialog_id}"[^>]*>(.*?)</dialog>', html_out, re.DOTALL)
        self.assertEqual(len(dialogs), 1, dialog_id)
        return dialogs[0]

    def test_populated_render_all_sections_and_forms(self):
        inbox_html = (
            '<section class="panel queue-panel"><h2>私信按未结案展示</h2>'
            '<ul class="case-list"><li class="case-row">保留私信内容</li></ul></section>'
        )
        html_out = render_librarian_workbench(
            _sample_analytics(),
            inbox_html=inbox_html,
            active_view="all",
            notice="工单 #201 已结案。",
        )

        # View tabs + active marker + counts
        self.assertIn('class="view-tabs"', html_out)
        self.assertIn('href="/dashboard/librarian" aria-current="page"', html_out)
        self.assertIn('href="/dashboard/librarian?view=cases"', html_out)
        self.assertIn('href="/dashboard/librarian?view=inbox"', html_out)
        self.assertIn('href="/dashboard/librarian?view=feedback"', html_out)

        # Notice banner
        self.assertIn('<p class="form-notice" role="status">工单 #201 已结案。</p>', html_out)

        # 4 KPI strip
        self.assertIn("待跟进", html_out)
        self.assertIn("1 紧急", html_out)
        self.assertIn("最长等待", html_out)
        self.assertIn("121", html_out)
        self.assertIn("今日已结", html_out)
        self.assertIn("今日累计入队 19 项", html_out)
        self.assertIn("平均响应耗时", html_out)
        self.assertIn("近 6 笔已结均值", html_out)
        self.assertIn('class="metric-spark"', html_out)

        # Urgent banner + close form
        self.assertIn('class="urgent-banner"', html_out)
        self.assertIn("电梯内有人受困", html_out)
        self.assertIn("已发紧急联系方式", html_out)
        self.assertIn('action="/dashboard/librarian/cases/101/close"', html_out)

        # Open todo queue + severity classes + messages + close forms
        self.assertIn("普通未结案队列", html_out)
        self.assertIn("按等待时长降序 · 3 条", html_out)
        self.assertIn("预约书到馆后如何领取", html_out)
        self.assertIn("wait-label--high", html_out)
        self.assertIn("c-rust", html_out)
        self.assertIn("wait-label--mid", html_out)
        self.assertIn("c-ochre", html_out)
        self.assertIn("c-green", html_out)
        self.assertIn("优先", html_out)
        thread = self._case_dialog(html_out, 201, "reply")
        self.assertIn("读者 14:19：", thread)
        self.assertIn("馆员（账号未记录） 14:25：", thread)
        self.assertIn('action="/dashboard/librarian/cases/201/close"', html_out)
        self.assertIn('action="/dashboard/librarian/cases/202/close"', html_out)
        self.assertIn('action="/dashboard/librarian/cases/203/close"', html_out)
        self.assertIn('<input type="hidden" name="view" value="all">', html_out)
        self.assertIn('name="resolution_note"', html_out)
        self.assertIn('<input type="checkbox" name="confirm" value="yes" required>', html_out)
        self.assertEqual(html_out.count("标记结案"), 4)
        self.assertNotRegex(html_out, r'<details\b[^>]*(?:queue-details|case-close-details|case-ignore-details|inbox-action-details)')

        # Right stack: donut + recent closed (capped at 6)
        self.assertIn("待办结构", html_out)
        self.assertIn('class="donut-svg donut-svg--sm"', html_out)
        self.assertIn("最近已结工单", html_out)
        self.assertIn("已结咨询 #0", html_out)
        self.assertIn("已结咨询 #5", html_out)
        self.assertNotIn("已结咨询 #6", html_out)

        drawer_tag = '<details class="analytics-drawer analytics-drawer--top">'
        self.assertIn(drawer_tag, html_out)
        drawer_start = html_out.index(drawer_tag)
        drawer_end = html_out.index("</details>", drawer_start)
        drawer_html = html_out[drawer_start:drawer_end]
        self.assertIn('class="metric-strip"', drawer_html)
        self.assertIn("今日入队 vs 已结", drawer_html)

        # Charts row
        self.assertIn("今日入队 vs 已结", html_out)
        self.assertIn("已结响应耗时分布", html_out)
        self.assertIn("83% 在 30 分钟目标内结案", html_out)

        # Feedback panel
        self.assertIn("意见反馈", html_out)
        self.assertIn("建议三楼自习室增加插座", html_out)
        self.assertIn("已转物业评估", html_out)

        # Retained inbox HTML preserved verbatim inside wrapper
        self.assertIn(f'<div id="inbox" class="panel--inbox-split">{inbox_html}</div>', html_out)

        # Privacy & security: no reader_id / OpenID, no script or inline event handlers
        self.assertNotIn("o_secret_", html_out)
        self.assertNotIn("<script", html_out.lower())
        self.assertIsNone(re.search(r"\bon[a-z]+\s*=", html_out, re.IGNORECASE))

    def test_empty_analytics_renders_gracefully(self):
        inbox_html = '<section class="panel queue-panel"><p>当前没有保留中的读者私信。</p></section>'
        html_out = render_librarian_workbench({}, inbox_html=inbox_html)

        self.assertIn("待跟进", html_out)
        self.assertIn("无紧急", html_out)
        self.assertIn("—", html_out)
        self.assertIn("当前没有未结普通待办。", html_out)
        self.assertIn("暂无已结工单", html_out)
        self.assertIn("今日暂无工单入队或结案记录。", html_out)
        self.assertIn("暂无已结耗时分布数据。", html_out)
        self.assertIn("暂无意见反馈。", html_out)
        self.assertNotIn('class="urgent-banner"', html_out)
        self.assertNotIn('class="form-notice"', html_out)
        self.assertIn(inbox_html, html_out)

    def test_xss_payloads_are_escaped_everywhere(self):
        xss = '<script>alert("xss")</script><img src=x onerror=alert(1)>'
        analytics = {
            "open_emergency": [
                {
                    "case_id": 11,
                    "case_kind": "emergency",
                    "summary": xss,
                    "created_hm": "10:00",
                    "wait_minutes": 5,
                    "messages": [{"sender_role": "reader", "content": xss, "created_hm": "10:00"}],
                }
            ],
            "open_todo": [
                {
                    "case_id": 12,
                    "case_kind": "<b>custom</b>",
                    "summary": xss,
                    "created_hm": "09:00",
                    "wait_minutes": 65,
                    "messages": [{"sender_role": "staff", "content": xss, "created_hm": "09:05"}],
                }
            ],
            "open_counts": {"total": 2, "emergency": 1, "staff_todo": 1},
            "longest_wait": {"minutes": 65, "created_hm": "09:00", "summary": xss},
            "recent_closed": [
                {
                    "case_id": 13,
                    "summary": xss,
                    "closed_hm": "08:30",
                    "resolution_note": xss,
                    "duration_minutes": 10,
                }
            ],
            "recent_feedbacks": [
                {
                    "feedback_id": 14,
                    "created_at_utc8": xss,
                    "content": xss,
                    "status": xss,
                    "staff_note": xss,
                }
            ],
        }
        html_out = render_librarian_workbench(
            analytics,
            inbox_html="",
            active_view="all",
            notice=xss,
        )

        self.assertNotIn("<script>", html_out)
        self.assertNotIn("<img src=x", html_out)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", html_out)
        self.assertNotIn("<b>custom</b>", html_out)
        self.assertIn("&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;", html_out)
        self.assertIn("&lt;b&gt;custom&lt;/b&gt;", html_out)

    def test_view_filtering_shows_and_hides_sections(self):
        analytics = _sample_analytics()
        inbox_html = '<section class="panel queue-panel">INBOX_SENTINEL</section>'

        cases_html = render_librarian_workbench(analytics, inbox_html=inbox_html, active_view="cases")
        self.assertIn('href="/dashboard/librarian?view=cases" aria-current="page"', cases_html)
        self.assertIn('class="urgent-banner"', cases_html)
        self.assertIn("普通未结案队列", cases_html)
        self.assertIn("今日入队 vs 已结", cases_html)
        self.assertIn('<input type="hidden" name="view" value="cases">', cases_html)
        self.assertNotIn('id="feedback"', cases_html)
        self.assertNotIn("INBOX_SENTINEL", cases_html)

        inbox_view = render_librarian_workbench(analytics, inbox_html=inbox_html, active_view="inbox")
        self.assertIn('href="/dashboard/librarian?view=inbox" aria-current="page"', inbox_view)
        self.assertIn("INBOX_SENTINEL", inbox_view)
        self.assertNotIn('class="urgent-banner"', inbox_view)
        self.assertNotIn("普通未结案队列", inbox_view)
        self.assertNotIn('id="feedback"', inbox_view)

        fb_view = render_librarian_workbench(analytics, inbox_html=inbox_html, active_view="feedback")
        self.assertIn('href="/dashboard/librarian?view=feedback" aria-current="page"', fb_view)
        self.assertIn('id="feedback"', fb_view)
        self.assertIn("建议三楼自习室增加插座", fb_view)
        self.assertNotIn('class="urgent-banner"', fb_view)
        self.assertNotIn("普通未结案队列", fb_view)
        self.assertNotIn("INBOX_SENTINEL", fb_view)

        # Unknown view safely falls back to all
        unknown_view = render_librarian_workbench(analytics, inbox_html=inbox_html, active_view="invalid_tab")
        self.assertIn('href="/dashboard/librarian" aria-current="page"', unknown_view)
        self.assertIn("普通未结案队列", unknown_view)
        self.assertIn('id="feedback"', unknown_view)
        self.assertIn("INBOX_SENTINEL", unknown_view)

    def test_custom_chart_renderer_hooks_are_invoked(self):
        html_out = render_librarian_workbench(
            _sample_analytics(),
            inbox_html="",
            render_micro_bar_fn=lambda segs: f"<div data-micro='{len(segs)}'></div>",
            render_sparkline_fn=lambda vals: f"<div data-spark='{len(vals)}'></div>",
            render_donut_fn=lambda segs, **kw: f"<div data-donut='{kw['center_value']}'></div>",
            render_pace_fn=lambda rows: f"<div data-pace='{len(rows)}'></div>",
            render_hbar_fn=lambda items, **kw: f"<div data-hbar='{len(items)}'></div>",
        )
        self.assertIn("<div data-micro='2'></div>", html_out)
        self.assertIn("<div data-spark='6'></div>", html_out)
        self.assertIn("<div data-donut='4'></div>", html_out)
        self.assertIn("<div data-pace='3'></div>", html_out)
        self.assertIn("<div data-hbar='4'></div>", html_out)

    def test_show_closed_toggle_and_closed_cases_direct_reply(self):
        analytics = _sample_analytics()
        analytics["closed_cases"] = [
            {
                "case_id": 400,
                "case_kind": "staff_todo",
                "status": "replied",
                "summary": "已处理工单-静音舱预约咨询",
                "has_confirmed_reply": True,
                "history_seq": 9400,
                "closed_at_utc8": "2026-11-28 15:45",
                "closed_by": "",
                "resolution_note": "",
                "reader_id": "o_secret_replied_case_400",
                "messages": [
                    {"sender_role": "reader", "content": "静音舱怎么预约？", "created_hm": "15:40"},
                    {
                        "sender_role": "staff",
                        "operator_username": "zhangsan",
                        "content": "可在预约系统提前一天预约。",
                        "created_hm": "15:45",
                    },
                ],
                "reply_quota": {
                    "can_reply": True,
                    "window_open": True,
                    "window_remaining_seconds": 12 * 3600,
                    "sent_in_window": 1,
                    "quota_limit": 5,
                    "blocked_reason": "",
                },
            },
            {
                "case_id": 401,
                "case_kind": "staff_todo",
                "status": "closed",
                "summary": "已结案工单-借阅权限咨询",
                "has_confirmed_reply": True,
                "closed_at_utc8": "2026-11-28 15:40",
                "closed_by": "zhangsan",
                "resolution_note": "已电话回访并更新借阅权限",
                "reader_id": "o_secret_closed_case_401",
                "messages": [
                    {"sender_role": "reader", "content": "我的借阅权限怎么受限了？", "created_hm": "15:20"},
                    {
                        "sender_role": "staff",
                        "operator_username": "zhangsan",
                        "content": "已为您恢复借阅权限。",
                        "created_hm": "15:35",
                    },
                ],
                "reply_quota": {
                    "can_reply": True,
                    "window_open": True,
                    "window_remaining_seconds": 12 * 3600,
                    "sent_in_window": 1,
                    "quota_limit": 5,
                    "blocked_reason": "",
                },
            },
        ]

        # Default show_closed=False hides closed_cases section
        open_only = render_librarian_workbench(analytics, inbox_html="", show_closed=False)
        self.assertIn('class="case-filter-toggle"', open_only)
        self.assertIn('href="/dashboard/librarian" aria-current="true">未结案</a>', open_only)
        self.assertIn('href="/dashboard/librarian?show=all">全部工单</a>', open_only)
        self.assertNotIn("已结案工单-借阅权限咨询", open_only)
        self.assertNotIn('action="/dashboard/librarian/cases/401/reply"', open_only)

        # show_closed=True shows replied & closed cases with distinct badges and single reply button
        with_closed = render_librarian_workbench(
            analytics,
            inbox_html="",
            active_view="cases",
            show_closed=True,
            can_reply=True,
            can_close=True,
            can_draft_preset=True,
        )
        self.assertIn('href="/dashboard/librarian?view=cases">未结案</a>', with_closed)
        self.assertIn('href="/dashboard/librarian?view=cases&show=all" aria-current="true">全部工单</a>', with_closed)
        self.assertIn("已处理工单-静音舱预约咨询", with_closed)
        self.assertIn('<span class="badge good">已处理 · 等待读者</span>', with_closed)
        self.assertIn("已结案工单-借阅权限咨询", with_closed)
        self.assertIn('<span class="badge muted">已结案</span>', with_closed)
        self.assertIn("2026-11-28 15:40", with_closed)
        self.assertIn("zhangsan", with_closed)
        self.assertIn('data-case-history="9400"', with_closed)
        self.assertIn('data-inbox-history-seq="9400" data-history-reply', with_closed)
        self.assertNotIn('action="/dashboard/librarian/cases/400/reply"', with_closed)
        thread = self._case_dialog(with_closed, 401, "reply")
        self.assertIn("馆员（zhangsan） 15:35：", thread)
        self.assertIn("可回复 · 剩 12小时 · 1/5", thread)
        self.assertIn('action="/dashboard/librarian/cases/401/reply"', thread)
        draft = self._case_dialog(with_closed, 401, "draft-preset")
        self.assertIn('action="/dashboard/librarian/cases/401/draft-preset"', draft)
        self.assertIn("生成模板草稿", with_closed)
        self.assertIn('<input type="hidden" name="show" value="all">', with_closed)
        self.assertNotIn('name="save_preset_draft"', with_closed)
        self.assertIn("自动检测可整理为常用模板", with_closed)
        # Closed case must NOT have a close form
        self.assertNotIn('action="/dashboard/librarian/cases/401/close"', with_closed)
        # Open cases DO have single merged reply button (no reply_and_close)
        self.assertIn('action="/dashboard/librarian/cases/101/reply"', with_closed)
        self.assertIn('action="/dashboard/librarian/cases/201/reply"', with_closed)
        self.assertNotIn('value="reply_and_close"', with_closed)
        self.assertIn(">发送回复</button>", with_closed)
        self.assertNotIn("o_secret_", with_closed)

    def test_case_titles_and_replies_open_the_same_conversation(self):
        analytics = _sample_analytics()
        analytics["open_todo"][1].update(history_seq=9202, reply_quota={
            "can_reply": True, "window_remaining_seconds": 3600,
            "sent_in_window": 2, "quota_limit": 5,
        })
        analytics["open_emergency"][0]["history_seq"] = 9101
        analytics["open_todo"][0]["history_seq"] = -1
        analytics["closed_cases"] = [{
            "case_id": 402, "status": "ignored", "summary": "重复咨询", "latest_message": "已找到图书。",
        }]
        html_out = render_librarian_workbench(analytics, inbox_html="", show_closed=True)

        for case_id, seq in ((101, 9101), (202, 9202)):
            with self.subTest(case_id=case_id):
                self.assertRegex(html_out, rf'<button\b[^>]*data-case-history="{seq}"')
                self.assertRegex(html_out, rf'<button\b[^>]*data-inbox-history-seq="{seq}" data-history-reply')
                self.assertNotIn(f'id="inbox-operation-case-{case_id}-reply"', html_out)
                self.assertNotIn(f'action="/dashboard/librarian/cases/{case_id}/reply"', html_out)
        self.assertIn("剩1小时 · 2/5", html_out)

        for case_id, title, message in (
            (201, "预约书到馆后如何领取", "收到到馆通知后，可以请同事代取吗？"),
            (402, "重复咨询", "已找到图书。"),
        ):
            with self.subTest(case_id=case_id):
                dialog_id = f"inbox-operation-case-{case_id}-reply"
                buttons = re.findall(rf'<button\b[^>]*aria-controls="{dialog_id}"[^>]*>(.*?)</button>', html_out)
                self.assertEqual(len(buttons), 2)
                self.assertIn(title, buttons[0])
                self.assertIn("回复", buttons[1])
                thread = self._case_dialog(html_out, case_id, "reply")
                self.assertIn(message, thread)
                action = f'action="/dashboard/librarian/cases/{case_id}/reply"'
                self.assertIn(action, thread)
                self.assertEqual(html_out.count(action), 1)

    def test_operations_keep_confirmations_transfer_history_and_restore(self):
        analytics = _sample_analytics()
        analytics["open_todo"][0].update(transfer_version=7, transfers=[{
            "from_department": "circulation", "actor": "馆员甲", "reason": "核对预约记录 <待核实>",
        }])
        analytics["closed_cases"] = [{
            "case_id": 402, "status": "ignored", "summary": "重复咨询", "resolution_note": "已核对",
        }]
        html_out = render_librarian_workbench(analytics, inbox_html="", show_closed=True, can_draft_preset=True)

        for case_id, action in ((101, "close"), (101, "ignore"), (201, "transfer"), (201, "transfer-history"), (402, "restore")):
            with self.subTest(case_id=case_id, action=action):
                menu_id = f"inbox-operations-case-{case_id}"
                self.assertIn(f'popovertarget="{menu_id}"', html_out)
                menu = re.search(rf'<div\b[^>]*id="{menu_id}"[^>]*popover[^>]*>(.*?)</div>', html_out)
                self.assertIsNotNone(menu)
                self.assertIn(f'aria-controls="inbox-operation-case-{case_id}-{action}"', menu.group(1))

        close = self._case_dialog(html_out, 101, "close")
        self.assertIn('name="resolution_note"', close)
        self.assertIn('name="confirm" value="yes" required', close)
        ignore = self._case_dialog(html_out, 101, "ignore")
        self.assertIn('name="confirm" value="yes" required', ignore)
        self.assertIn("确认非紧急求助，无需回复", ignore)
        transfer = self._case_dialog(html_out, 201, "transfer")
        self.assertIn('action="/dashboard/librarian/cases/201/transfer"', transfer)
        self.assertIn('name="expected_version" value="7"', transfer)
        self.assertIn('name="target_department" required', transfer)
        self.assertIn("理由：核对预约记录 &lt;待核实&gt;", self._case_dialog(html_out, 201, "transfer-history"))
        restore = self._case_dialog(html_out, 402, "restore")
        self.assertIn('action="/dashboard/librarian/cases/402/restore"', restore)
        self.assertNotIn('action="/dashboard/librarian/cases/402/draft-preset"', html_out)

    def test_permissions_hide_reply_close_and_draft_controls(self):
        analytics = _sample_analytics()
        analytics["open_todo"][1]["history_seq"] = 9202
        analytics["closed_cases"] = [
            {"case_id": 401, "status": "closed", "summary": "借阅权限咨询", "resolution_note": "已回访"},
            {"case_id": 402, "status": "ignored", "summary": "重复咨询"},
        ]

        no_reply = render_librarian_workbench(analytics, inbox_html="", can_reply=False, can_close=True)
        self.assertNotIn('class="reply-form"', no_reply)
        self.assertNotIn('action="/dashboard/librarian/cases/201/reply"', no_reply)
        self.assertIn('action="/dashboard/librarian/cases/201/close"', no_reply)
        self.assertIn('data-case-history="9202"', no_reply)
        self.assertNotIn('data-inbox-history-seq="9202"', no_reply)
        self.assertEqual(no_reply.count('aria-controls="inbox-operation-case-201-reply"'), 1)
        self.assertIn("收到到馆通知后，可以请同事代取吗？", self._case_dialog(no_reply, 201, "reply"))

        no_close = render_librarian_workbench(analytics, inbox_html="", show_closed=True, can_close=False)
        self.assertIn('action="/dashboard/librarian/cases/201/reply"', no_close)
        self.assertIn("已忽略", no_close)
        self.assertNotIn('action="/dashboard/librarian/cases/201/close"', no_close)
        self.assertNotIn('action="/dashboard/librarian/cases/201/transfer"', no_close)
        self.assertNotIn('action="/dashboard/librarian/cases/402/restore"', no_close)
        self.assertNotIn('popovertarget="inbox-operations-case-201"', no_close)
        self.assertNotIn('value="reply_and_close"', no_close)
        self.assertNotIn("标记结案", no_close)

        no_draft = render_librarian_workbench(analytics, inbox_html="", show_closed=True, can_draft_preset=False)
        self.assertIn("借阅权限咨询", no_draft)
        self.assertNotIn('action="/dashboard/librarian/cases/401/draft-preset"', no_draft)

    def test_blocked_quota_and_error_notice_and_xss_in_new_fields(self):
        xss = '<script>alert("x")</script><img src=x onerror=alert(2)>'
        analytics = _sample_analytics()
        analytics["open_todo"][0]["reply_quota"] = {
            "can_reply": False,
            "window_open": False,
            "window_remaining_seconds": 0,
            "sent_in_window": 2,
            "quota_limit": 5,
            "blocked_reason": "window_expired",
        }
        analytics["open_todo"][1]["reply_quota"] = {
            "can_reply": False,
            "window_open": True,
            "window_remaining_seconds": 1800,
            "sent_in_window": 5,
            "quota_limit": 5,
            "blocked_reason": "quota_exhausted",
        }
        analytics["closed_cases"] = [
            {
                "case_id": 499,
                "status": "closed",
                "summary": xss,
                "closed_at_utc8": xss,
                "closed_by": xss,
                "resolution_note": xss,
                "reader_id": "o_secret_xss_499",
                "messages": [
                    {
                        "sender_role": "staff",
                        "operator_username": xss,
                        "content": xss,
                        "created_hm": "16:00",
                    }
                ],
                "reply_quota": {
                    "can_reply": True,
                    "window_open": True,
                    "window_remaining_seconds": 900,
                    "sent_in_window": 0,
                    "quota_limit": 5,
                    "blocked_reason": "",
                },
            }
        ]

        html_out = render_librarian_workbench(
            analytics,
            inbox_html="",
            notice=f"发送失败：{xss}",
            notice_kind="error",
            show_closed=True,
            can_reply=True,
            can_draft_preset=True,
        )
        self.assertIn('class="form-notice form-notice--error"', html_out)
        self.assertIn("已超48小时 · 2/5", html_out)
        self.assertIn("已达上限 · 5/5", html_out)
        blocked = self._case_dialog(html_out, 201, "reply")
        self.assertEqual(html_out.count('aria-controls="inbox-operation-case-201-reply"'), 2)
        self.assertIn("已超过微信 48 小时回复时限或已达 5 条回复上限，请前往微信公众号后台回复。", blocked)
        self.assertNotIn('action="/dashboard/librarian/cases/201/reply"', html_out)
        self.assertNotIn('action="/dashboard/librarian/cases/202/reply"', html_out)
        # Case 203 has no reply_quota -> graceful fallback allows form
        self.assertIn('action="/dashboard/librarian/cases/203/reply"', html_out)
        # Case 499 has 900s = 15m remaining
        self.assertIn("可回复 · 剩 15分钟 · 0/5", html_out)
        self.assertNotIn("o_secret_", html_out)
        self.assertNotIn("<script>", html_out)
        self.assertNotIn("<img src=x", html_out)
        self.assertIn("&lt;img src=x onerror=alert(2)&gt;", html_out)
        self.assertIn("&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;", html_out)
        self.assertIsNone(re.search(r"<[^>]*\bon[a-z]+\s*=", html_out, re.IGNORECASE))

    def test_cases_pagination_and_custom_page_size_control(self):
        open_todo = [
            {
                "case_id": idx + 1,
                "case_kind": "staff_todo",
                "summary": f"待办工单 #{idx + 1:02d}",
                "latest_message": f"读者咨询 #{idx + 1:02d}",
                "wait_minutes": 60 - idx,
                "created_hm": "10:00",
            }
            for idx in range(25)
        ]
        closed_cases = [
            {
                "case_id": 500 + idx,
                "case_kind": "staff_todo",
                "status": "closed",
                "summary": f"已结工单 #{idx + 1:02d}",
                "latest_message": f"结案消息 #{idx + 1:02d}",
                "closed_at_utc8": "2026-11-30 12:00",
            }
            for idx in range(15)
        ]
        analytics = _sample_analytics()
        analytics["open_todo"] = open_todo
        analytics["closed_cases"] = closed_cases
        analytics["open_counts"] = {"total": 25, "emergency": 0, "staff_todo": 25}

        p1 = render_librarian_workbench(
            analytics,
            inbox_html="",
            active_view="all",
            show_closed=True,
            page_size=20,
            cases_page=1,
            closed_page=1,
        )
        self.assertIn("每页条数", p1)
        self.assertIn('name="page_size"', p1)
        self.assertIn('aria-current="true">20</a>', p1)
        self.assertIn("第 1 / 2 页（共 25 条）", p1)
        self.assertIn("待办工单 #01", p1)
        self.assertIn("待办工单 #20", p1)
        self.assertNotIn("待办工单 #21", p1)
        self.assertIn("cases_page=2", p1)
        self.assertIn("page_size=20", p1)

        p2 = render_librarian_workbench(
            analytics,
            inbox_html="",
            active_view="all",
            show_closed=True,
            page_size=10,
            cases_page=3,
            closed_page=2,
        )
        self.assertIn("第 3 / 3 页（共 25 条）", p2)
        self.assertIn("待办工单 #21", p2)
        self.assertIn("待办工单 #25", p2)
        self.assertNotIn("待办工单 #20", p2)
        self.assertIn("第 2 / 2 页（共 15 条）", p2)
        self.assertIn("已结工单 #11", p2)
        self.assertNotIn("已结工单 #10", p2)
        self.assertIn('maxlength="600"', p1)
        self.assertNotIn('maxlength="900"', p1)

    def test_case_forms_preserve_filter_and_pagination_hidden_inputs(self):
        analytics = _sample_analytics()
        analytics["closed_cases"] = [
            {
                "case_id": 400 + i,
                "case_kind": "staff_todo",
                "status": "closed",
                "summary": f"结案 #{i}",
                "closed_at_utc8": "2026-11-30 12:00",
                "resolution_note": "已回复",
                "messages": [{"sender_role": "staff", "content": "已回复", "created_hm": "12:00"}],
            }
            for i in range(12)
        ]
        html_out = render_librarian_workbench(
            analytics,
            inbox_html="",
            active_view="all",
            show_closed=True,
            hide_auto_replied=True,
            page_size=20,
            cases_page=1,
            closed_page=1,
            inbox_page=2,
            can_reply=True,
            can_close=True,
            can_draft_preset=True,
        )
        for action in ("reply", "close", "ignore", "transfer"):
            with self.subTest(action=action):
                dialog = self._case_dialog(html_out, 201, action)
                self.assertIn('<input type="hidden" name="inbox_filter" value="unreplied">', dialog)
                self.assertIn('<input type="hidden" name="page_size" value="20">', dialog)
                self.assertIn('<input type="hidden" name="inbox_page" value="2">', dialog)

        html_hide_replied = render_librarian_workbench(
            analytics,
            inbox_html="",
            active_view="inbox",
            show_closed=True,
            inbox_filter="hide_replied",
            page_size=20,
            cases_page=1,
            closed_page=1,
            inbox_page=2,
            can_reply=True,
            can_close=True,
            can_draft_preset=True,
        )
        self.assertIn('<input type="hidden" name="inbox_filter" value="hide_replied">', html_hide_replied)
        self.assertIn("inbox_filter=hide_replied", html_hide_replied)

    def test_single_segment_micro_bar_preserves_true_percentage_width(self):
        from support_backend.dashboard_charts import render_micro_bar
        from support_backend.dashboard_librarian import _default_micro_bar

        bar_5 = _default_micro_bar([("c-green", 5.0)])
        self.assertIn('style="--w: 5.0%"', bar_5)
        self.assertNotIn('style="--w: 100.0%"', bar_5)

        # Clamped to 0..100 when normalize=False, while default normalize=True keeps proportional 100%
        self.assertIn('style="--w: 100.0%"', _default_micro_bar([("c-rust", 150.0)]))
        self.assertIn('style="--w: 100.0%"', render_micro_bar([("c-green", 5.0)], normalize=True))

        analytics = _sample_analytics()
        analytics["today"] = {"created": 20, "closed": 1, "close_rate_pct": 5.0}
        analytics["longest_wait"] = {"minutes": 6, "created_hm": "10:00", "summary": "短等待测试"}
        html_out = render_librarian_workbench(analytics, inbox_html="")
        self.assertIn('<span class="c-green" style="--w: 5.0%"></span>', html_out)

    def test_librarian_workbench_copy_contains_zero_developer_jargon(self):
        from html.parser import HTMLParser

        class _VisibleTextExtractor(HTMLParser):
            def __init__(self) -> None:
                super().__init__()
                self._skip_depth = 0
                self.parts: list[str] = []

            def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                if tag.lower() in ("script", "style"):
                    self._skip_depth += 1
                    return
                if self._skip_depth == 0:
                    for key, val in attrs:
                        if key.lower() in ("title", "placeholder", "aria-label", "label") and val:
                            self.parts.append(val)

            def handle_endtag(self, tag: str) -> None:
                if tag.lower() in ("script", "style") and self._skip_depth > 0:
                    self._skip_depth -= 1

            def handle_data(self, data: str) -> None:
                if self._skip_depth == 0 and data.strip():
                    self.parts.append(data)

        analytics = _sample_analytics()
        analytics["recent_feedbacks"][0]["created_at_utc8"] = "2026-11-28 15:12"
        analytics["open_todo"][0]["reply_quota"] = {
            "can_reply": False,
            "window_open": False,
            "window_remaining_seconds": 0,
            "sent_in_window": 2,
            "quota_limit": 5,
            "blocked_reason": "window_expired",
        }
        analytics["open_todo"][1]["reply_quota"] = {
            "can_reply": False,
            "window_open": True,
            "window_remaining_seconds": 1800,
            "sent_in_window": 5,
            "quota_limit": 5,
            "blocked_reason": "quota_exhausted",
        }
        analytics["open_todo"][2]["reply_quota"] = {
            "can_reply": True,
            "window_open": True,
            "window_remaining_seconds": 7200,
            "sent_in_window": 1,
            "quota_limit": 5,
            "blocked_reason": "",
        }
        analytics["closed_cases"] = [
            {
                "case_id": 450,
                "case_kind": "staff_todo",
                "status": "replied",
                "summary": "馆藏位置咨询",
                "closed_at_utc8": "2026-11-28 15:45",
                "messages": [{"sender_role": "staff", "content": "请前往三楼借阅区。", "created_hm": "15:45"}],
                "reply_quota": {
                    "can_reply": False,
                    "window_open": False,
                    "window_remaining_seconds": 0,
                    "sent_in_window": 0,
                    "quota_limit": 5,
                    "blocked_reason": "no_inbound",
                },
            }
        ]
        html_out = render_librarian_workbench(
            analytics,
            inbox_html="",
            active_view="all",
            show_closed=True,
            can_reply=True,
            can_close=True,
            can_draft_preset=True,
        )
        parser = _VisibleTextExtractor()
        parser.feed(html_out)
        visible = "\n".join(parser.parts)

        self.assertIn("导出表格", visible)
        self.assertIn("最多 600 字", visible)
        self.assertIn("平均响应耗时", visible)
        self.assertIn("无互动记录 · 0/5", visible)
        self.assertIn("读者致谢或 24 小时无追问将自动结案", visible)
        self.assertIn("等待 ≥60分", visible)
        self.assertIn("09–16时 · 19 新进 · 12 已结", visible)
        self.assertIn("平均 24分", visible)

        forbidden = (
            "字节",
            "UTF-8",
            "OpenID",
            "Markdown",
            "CSV",
            "影子",
            "灰度",
            "热重载",
            "热卸载",
            "环境变量",
            "SUPPORT_DASHBOARD_",
            "1. 标准模板",
            "preset_id",
            "登录会话",
        )
        for token in forbidden:
            self.assertNotIn(token, visible, f"Unexpected jargon token {token!r} in librarian workbench")


if __name__ == "__main__":
    unittest.main()
