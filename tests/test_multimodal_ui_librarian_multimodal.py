from __future__ import annotations

import re
import unittest
from support_backend.dashboard_librarian import render_librarian_workbench

if __package__:
    from tests._multimodal_ui_fixtures import (
        FORBIDDEN_LIBRARIAN_JARGON,
        FRIENDLY_PLACEHOLDER,
        RAW_WECHAT_PLACEHOLDER,
        _VisibleTextExtractor,
    )
else:
    from _multimodal_ui_fixtures import (
        FORBIDDEN_LIBRARIAN_JARGON,
        FRIENDLY_PLACEHOLDER,
        RAW_WECHAT_PLACEHOLDER,
        _VisibleTextExtractor,
    )

class LibrarianMultimodalTests(unittest.TestCase):
    def test_case_thread_media_links_stickers_reply_form_and_zero_jargon(self) -> None:
        analytics = {
            "open_emergency": [],
            "open_todo": [
                {
                    "case_id": 701,
                    "case_kind": "staff_todo",
                    "summary": "图书破损与链接核查",
                    "latest_message": "[图片消息]",
                    "created_hm": "10:15",
                    "wait_minutes": 25,
                    "reply_quota": {
                        "can_reply": True,
                        "window_open": True,
                        "window_remaining_seconds": 36000,
                        "sent_in_window": 4,
                        "quota_limit": 5,
                        "remaining_quota": 1,
                    },
                    "messages": [
                        {
                            "sender_role": "reader",
                            "content": "请问这个页面打不开怎么办？\n[附带链接] 标题：馆藏检索｜链接：https://lib.stu.edu.cn/opac",
                            "created_hm": "10:15",
                            "link_meta": {
                                "url": "https://lib.stu.edu.cn/opac",
                                "title": "馆藏检索",
                                "description": "书目与馆藏查询入口",
                            },
                        },
                        {
                            "sender_role": "reader",
                            "content": "[图片消息]",
                            "created_hm": "10:16",
                            "attachment": {
                                "attachment_id": 81,
                                "url": "/dashboard/media/81",
                                "mime_type": "image/gif",
                                "byte_size": 3200,
                                "fetch_status": "ready",
                                "is_gif": True,
                            },
                        },
                        {
                            "sender_role": "reader",
                            "content": RAW_WECHAT_PLACEHOLDER,
                            "created_hm": "10:17",
                        },
                        {
                            "sender_role": "staff",
                            "operator_username": "chen",
                            "content": "[图片回复]",
                            "created_hm": "10:20",
                            "attachment": {
                                "attachment_id": 82,
                                "url": "/dashboard/media/82",
                                "mime_type": "image/png",
                                "byte_size": 4500,
                                "fetch_status": "ready",
                                "is_gif": False,
                            },
                        },
                    ],
                }
            ],
            "open_counts": {"total": 1, "emergency": 0, "staff_todo": 1},
            "wait_buckets": {"emergency": 0, "over_60m": 0, "m30_60": 0, "under_30m": 1},
            "longest_wait": {"minutes": 25, "created_hm": "10:15", "summary": "图书破损与链接核查"},
            "today_stats": {"created": 3, "closed": 2, "close_rate_pct": 66.7},
            "response_stats": {"avg_minutes": 18, "recent_durations": [15, 21], "sample_count": 2, "scope": "today"},
            "latency_buckets": {"le_10m": 0, "m10_20": 1, "m20_30": 1, "gt_30m": 0, "total": 2, "within_30m_pct": 100},
            "hourly_pace_today": [{"hour": 10, "label": "10:00", "created": 1, "closed": 0}],
            "recent_closed": [],
            "recent_feedbacks": [],
        }

        html_out = render_librarian_workbench(
            analytics,
            inbox_html="",
            active_view="all",
            can_reply=True,
            can_close=True,
            can_draft_preset=True,
        )

        # Link card rendered with reader prose preserved and raw [附带链接] stripped
        self.assertIn('<a class="msg-link-card" href="https://lib.stu.edu.cn/opac"', html_out)
        self.assertIn("请问这个页面打不开怎么办？", html_out)
        self.assertNotIn("[附带链接]", html_out)

        # Reader GIF thumbnail + Staff PNG thumbnail rendered without ugly bracket placeholders in thread
        self.assertIn('data-media-full="/dashboard/media/81"', html_out)
        self.assertIn('<span class="media-gif-tag">GIF</span>', html_out)
        self.assertIn('data-media-full="/dashboard/media/82"', html_out)
        self.assertNotIn("<strong>读者 10:16：</strong>[图片消息]", html_out)
        self.assertNotIn("<strong>馆员 (chen) 10:20：</strong>[图片回复]", html_out)

        # Sticker placeholder replaced cleanly
        self.assertIn(FRIENDLY_PLACEHOLDER, html_out)
        self.assertNotIn(RAW_WECHAT_PLACEHOLDER, html_out)

        # Reply form attributes
        self.assertIn('action="/dashboard/librarian/cases/701/reply"', html_out)
        self.assertIn('enctype="multipart/form-data"', html_out)
        self.assertIn('data-remaining-quota="1"', html_out)
        self.assertIn('name="reply_image"', html_out)
        self.assertIn('class="reply-quota-cost"', html_out)
        for match in re.finditer(r"<textarea\b[^>]*name=\"reply_text\"[^>]*>", html_out):
            self.assertNotIn("required", match.group(0))

        # No inline event handlers and zero forbidden developer jargon
        self.assertIsNone(re.search(r"<[^>]*\bon[a-z]+\s*=", html_out, re.IGNORECASE))
        extractor = _VisibleTextExtractor()
        extractor.feed(html_out)
        visible = "\n".join(extractor.parts)
        for token in FORBIDDEN_LIBRARIAN_JARGON:
            self.assertNotIn(token, visible, f"Unexpected jargon token {token!r} in librarian workbench")

if __name__ == "__main__":
    unittest.main()
