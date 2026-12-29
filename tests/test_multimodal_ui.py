"""Unit tests for multimodal Reading Room UI: links, images, stickers, dual-quota composer, flow, notifications & CSS."""

from __future__ import annotations

import unittest
from support_backend.dashboard_inbox import render_attachment_html, render_link_card_html

class SharedMediaAndLinkHelperTests(unittest.TestCase):
    def test_render_link_card_html_valid_bare_duplicate_and_unsafe_urls(self) -> None:
        full = render_link_card_html(
            {
                "url": "https://lib.stu.edu.cn/notice?id=42&tab=open",
                "title": "国庆开馆通知 <2026>",
                "description": "桑浦山与东海岸两校区开放时间安排",
            }
        )
        self.assertIn('<a class="msg-link-card"', full)
        self.assertIn('href="https://lib.stu.edu.cn/notice?id=42&amp;tab=open"', full)
        self.assertIn('target="_blank"', full)
        self.assertIn('rel="noopener noreferrer"', full)
        self.assertIn('<span class="msg-link-badge">链接</span>', full)
        self.assertIn('<span class="msg-link-title">国庆开馆通知 &lt;2026&gt;</span>', full)
        self.assertIn('<span class="msg-link-desc">桑浦山与东海岸两校区开放时间安排</span>', full)
        self.assertIn('<span class="msg-link-url">https://lib.stu.edu.cn/notice?id=42&amp;tab=open</span>', full)

        # Bare URL omits redundant .msg-link-url
        bare = render_link_card_html({"url": "https://example.edu/book", "title": "", "description": ""})
        self.assertIn('<a class="msg-link-card" href="https://example.edu/book"', bare)
        self.assertIn('<span class="msg-link-title">https://example.edu/book</span>', bare)
        self.assertNotIn("msg-link-url", bare)

        # Duplicate description == title omits redundant .msg-link-desc
        dup = render_link_card_html({"url": "https://example.edu/x", "title": "同类标题", "description": "同类标题"})
        self.assertNotIn("msg-link-desc", dup)

        # Unsafe javascript: URL never renders <a> or href
        unsafe_with_title = render_link_card_html(
            {"url": "javascript:alert(1)", "title": "危险标题", "description": "说明"}
        )
        self.assertTrue(unsafe_with_title.startswith('<div class="msg-link-card">'))
        self.assertNotIn("<a ", unsafe_with_title)
        self.assertNotIn("href=", unsafe_with_title)
        self.assertNotIn("javascript:", unsafe_with_title.lower())
        self.assertIn("危险标题", unsafe_with_title)

        # Pure unsafe URL with no title/desc returns empty string
        self.assertEqual(
            render_link_card_html({"url": "javascript:alert(1)", "title": "", "description": ""}),
            "",
        )
        self.assertEqual(
            render_link_card_html({"url": "data:text/html,<script>alert(1)</script>", "title": "", "description": ""}),
            "",
        )

    def test_render_attachment_html_ready_gif_pending_failed_and_url_guard(self) -> None:
        ready_png = render_attachment_html(
            {
                "attachment_id": 12,
                "url": "/dashboard/media/12",
                "mime_type": "image/png",
                "byte_size": 2048,
                "fetch_status": "ready",
                "is_gif": False,
            }
        )
        self.assertIn('class="media-thumb-btn"', ready_png)
        self.assertIn('data-media-full="/dashboard/media/12"', ready_png)
        self.assertIn('data-media-label="图片附件"', ready_png)
        self.assertIn('aria-label="查看大图"', ready_png)
        self.assertIn('<img class="media-thumb-img" src="/dashboard/media/12" alt="图片消息" loading="lazy">', ready_png)
        self.assertNotIn("media-gif-tag", ready_png)

        ready_gif = render_attachment_html(
            {
                "attachment_id": 15,
                "url": "/dashboard/media/15",
                "mime_type": "image/gif",
                "byte_size": 4096,
                "fetch_status": "ready",
                "is_gif": True,
            }
        )
        self.assertIn('data-media-full="/dashboard/media/15"', ready_gif)
        self.assertIn('<span class="media-gif-tag">GIF</span>', ready_gif)

        pending = render_attachment_html({"attachment_id": 16, "url": "/dashboard/media/16", "fetch_status": "pending"})
        self.assertEqual(pending, '<span class="media-status-pill">图片加载中…</span>')

        failed = render_attachment_html({"attachment_id": 17, "url": "/dashboard/media/17", "fetch_status": "failed"})
        self.assertEqual(failed, '<span class="media-status-pill media-status-pill--muted">图片暂不可查看</span>')

        # Non-local URL must be rejected even if fetch_status=="ready"
        evil = render_attachment_html(
            {"attachment_id": 18, "url": "https://evil.example/x.png", "fetch_status": "ready"}
        )
        self.assertEqual(evil, '<span class="media-status-pill media-status-pill--muted">图片暂不可查看</span>')
        self.assertNotIn("evil.example", evil)

if __name__ == "__main__":
    from test_multimodal_ui_inbox_multimodal import InboxMultimodalTests as _InboxMultimodalTests
    from test_multimodal_ui_librarian_multimodal import LibrarianMultimodalTests as _LibrarianMultimodalTests
    from test_multimodal_ui_flow_and_notifications_multimodal import FlowAndNotificationsMultimodalTests as _FlowAndNotificationsMultimodalTests
    from test_multimodal_ui_multimodal_stylesheet import MultimodalStylesheetTests as _MultimodalStylesheetTests
    from test_multimodal_ui_live_analytics_multimodal_integration import LiveAnalyticsMultimodalIntegrationTests as _LiveAnalyticsMultimodalIntegrationTests
    unittest.main()
