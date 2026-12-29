from __future__ import annotations

import re
import unittest
from support_backend.dashboard_announcements import (
    ANNOUNCEMENT_CONTENT_MAX_LEN,
    ANNOUNCEMENT_RESULT_NOTICES,
    ANNOUNCEMENT_TITLE_MAX_LEN,
    VALID_ANNOUNCEMENT_FILTERS,
    render_announcements_page,
)

if __package__:
    from tests._announcements_ui_fixtures import (
        _FORBIDDEN_JARGON,
        _assert_csp_safe,
        _sample_announcements,
        _visible_text,
    )
else:
    from _announcements_ui_fixtures import (
        _FORBIDDEN_JARGON,
        _assert_csp_safe,
        _sample_announcements,
        _visible_text,
    )

class AnnouncementsPageTests(unittest.TestCase):
    def test_constants_and_result_notices_have_no_jargon(self) -> None:
        self.assertEqual(ANNOUNCEMENT_TITLE_MAX_LEN, 120)
        self.assertEqual(ANNOUNCEMENT_CONTENT_MAX_LEN, 4000)
        self.assertEqual(VALID_ANNOUNCEMENT_FILTERS, frozenset({"all", "pinned"}))
        expected_keys = {"created", "resent", "saved", "pinned", "unpinned", "deleted", "invalid", "not-found"}
        self.assertEqual(set(ANNOUNCEMENT_RESULT_NOTICES.keys()), expected_keys)
        for key, (msg, kind) in ANNOUNCEMENT_RESULT_NOTICES.items():
            self.assertIn(kind, ("info", "error"), f"Unexpected notice kind for {key}")
            for token in _FORBIDDEN_JARGON:
                self.assertNotIn(token, msg)
            self.assertNotIn("ID", msg)

    def test_admin_view_renders_composer_controls_badges_and_csp_safe_markup(self) -> None:
        items = _sample_announcements()
        notice_text, notice_kind = ANNOUNCEMENT_RESULT_NOTICES["resent"]
        html_out = render_announcements_page(
            items,
            counts={"total": 5, "pinned": 2},
            is_admin=True,
            active_filter="all",
            notice=notice_text,
            notice_kind=notice_kind,
        )

        # Notice & filter tabs
        self.assertIn(f'<p class="form-notice" role="status">{notice_text}</p>', html_out)
        self.assertIn('class="view-tabs"', html_out)
        self.assertIn('href="/dashboard/announcements" aria-current="page">全部公告 <span class="view-tab-count">5</span></a>', html_out)
        self.assertIn('href="/dashboard/announcements?filter=pinned">置顶公告 <span class="view-tab-count">2</span></a>', html_out)

        self.assertIn('aria-label="发布新公告"', html_out)
        self.assertIn('aria-controls="announcement-create"><svg', html_out)
        self.assertRegex(html_out, r'<dialog [^>]*id="announcement-create"[^>]*>.*?action="/dashboard/admin/announcements/create"')
        self.assertNotIn('data-auto-open', html_out)
        self.assertIn('action="/dashboard/admin/announcements/create"', html_out)
        self.assertIn('name="title" maxlength="120"', html_out)
        self.assertIn('name="content" rows="4" maxlength="4000"', html_out)
        self.assertIn('name="is_pinned" value="1"', html_out)
        self.assertIn(">发布公告</button>", html_out)

        # Board panel & item states
        self.assertIn('<h2 id="ann-board-title">公告列表</h2>', html_out)
        self.assertIn("共 2 条", html_out)
        for aid in (10, 11):
            self.assertIn(f'id="announcement-{aid}"><summary>', html_out)
        self.assertIn('class="badge ochre ann-pin-badge"', html_out)
        self.assertIn('class="ann-pin-icon"', html_out)
        self.assertIn('<span class="badge teal">已修订重发 · 第 3 次发送</span>', html_out)
        self.assertIn('<span class="badge muted">已编辑</span>', html_out)
        self.assertIn("王主任 · 重发于 2026-12-01 10:00 · 编辑于 2026-12-01 10:15", html_out)
        self.assertIn("赵老师 · 发布于 2026-12-02 08:30", html_out)

        # Admin pin/unpin controls
        self.assertIn('action="/dashboard/admin/announcements/10/pin"', html_out)
        self.assertIn('<input type="hidden" name="is_pinned" value="0">', html_out)
        self.assertIn('aria-label="取消置顶"', html_out)
        self.assertIn('action="/dashboard/admin/announcements/11/pin"', html_out)
        self.assertIn('<input type="hidden" name="is_pinned" value="1">', html_out)
        self.assertIn('aria-label="置顶公告"', html_out)

        self.assertIn('aria-label="编辑并重发"', html_out)
        self.assertIn('aria-controls="announcement-edit-10"><svg', html_out)
        self.assertEqual(html_out.count('class="badge ochre ann-pin-badge"'), sum(bool(item.get("is_pinned")) for item in items))
        self.assertIn('action="/dashboard/admin/announcements/10/edit"', html_out)
        self.assertIn('name="submit_action" value="resend">保存并重新发送</button>', html_out)
        self.assertIn('name="submit_action" value="save">仅保存修改</button>', html_out)
        self.assertIn('name="is_pinned" value="1" checked', html_out)

        # Two-step delete confirmation
        self.assertIn('aria-controls="announcement-delete-10"', html_out)
        self.assertIn('action="/dashboard/admin/announcements/10/delete"', html_out)
        self.assertIn('<input type="hidden" name="confirm" value="yes">', html_out)
        self.assertIn("确认删除此公告？", html_out)
        self.assertIn(">确认删除</button>", html_out)

        # Strict CSP: zero inline scripts or event handlers
        _assert_csp_safe(self, html_out)

        # Zero developer jargon in visible text
        visible = _visible_text(html_out)
        for token in _FORBIDDEN_JARGON:
            self.assertNotIn(token, visible)
        self.assertIsNone(re.search(r"\bID\b", visible))

    def test_librarian_view_hides_admin_forms_and_contains_zero_jargon(self) -> None:
        html_out = render_announcements_page(
            _sample_announcements(),
            counts={"total": 2, "pinned": 1},
            is_admin=False,
            active_filter="all",
        )

        self.assertNotIn("ann-composer-panel", html_out)
        self.assertNotIn("/dashboard/admin/announcements/", html_out)
        self.assertNotIn("编辑并重发", html_out)
        self.assertNotIn("确认删除此公告", html_out)
        self.assertNotIn("取消置顶", html_out)
        self.assertIn("本周五 14:00 借阅系统例行维护", html_out)
        self.assertIn("寒假开馆时间安排", html_out)
        self.assertIn("已修订重发 · 第 3 次发送", html_out)
        self.assertIn("已编辑", html_out)
        self.assertNotIn("<script", html_out.lower())

        visible = _visible_text(html_out)
        for token in _FORBIDDEN_JARGON:
            self.assertNotIn(token, visible)
        self.assertIsNone(re.search(r"\bID\b", visible))

    def test_empty_states_and_filter_tabs(self) -> None:
        admin_all = render_announcements_page([], is_admin=True, active_filter="all")
        self.assertIn("暂未发布公告，可在上方发布首条通知。", admin_all)
        self.assertIn('href="/dashboard/announcements" aria-current="page"', admin_all)
        self.assertIn('<h2 id="ann-board-title">公告列表</h2>', admin_all)

        lib_all = render_announcements_page([], is_admin=False, active_filter="all")
        self.assertIn("管理员暂未发布公告。", lib_all)
        self.assertNotIn("ann-composer-panel", lib_all)

        pinned_empty = render_announcements_page(
            [],
            counts={"total": 3, "pinned": 0},
            is_admin=True,
            active_filter="pinned",
        )
        self.assertIn("当前暂无置顶公告。", pinned_empty)
        self.assertIn('href="/dashboard/announcements?filter=pinned" aria-current="page"', pinned_empty)
        self.assertIn('<h2 id="ann-board-title">置顶公告</h2>', pinned_empty)
        self.assertIn('全部公告 <span class="view-tab-count">3</span>', pinned_empty)
        self.assertIn('置顶公告 <span class="view-tab-count">0</span>', pinned_empty)

        # Invalid filter falls back cleanly to "all"
        fallback_html = render_announcements_page([], is_admin=False, active_filter="unknown")
        self.assertIn('href="/dashboard/announcements" aria-current="page"', fallback_html)
        self.assertIn('<h2 id="ann-board-title">公告列表</h2>', fallback_html)

    def test_xss_escaping_in_announcements_page(self) -> None:
        xss = '</textarea><script>alert("xss")</script><img src=x onerror=alert(1)>'
        items = [
            {
                "announcement_id": 99,
                "title": xss,
                "content": xss,
                "is_pinned": True,
                "author_username": xss,
                "author_display_name": xss,
                "last_sent_by_display_name": xss,
                "published_at_utc8": xss,
                "updated_at_utc8": xss,
                "send_count": 2,
                "edited_after_send": True,
            }
        ]
        html_out = render_announcements_page(
            items,
            is_admin=True,
            active_filter="all",
            notice=xss,
            notice_kind="error",
        )
        self.assertIn('class="form-notice form-notice--error"', html_out)
        self.assertNotIn("<script>", html_out)
        self.assertNotIn("<img ", html_out)
        self.assertIn("&lt;/textarea&gt;&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;", html_out)
        _assert_csp_safe(self, html_out)

if __name__ == "__main__":
    from test_announcements_ui_librarian_announcement_trigger import LibrarianAnnouncementTriggerTests as _LibrarianAnnouncementTriggerTests
    from test_announcements_ui_modal_lifecycle import AnnouncementModalScriptRuntimeTests as _AnnouncementModalScriptRuntimeTests
    from test_announcements_ui_modal_polling import AnnouncementModalScriptRuntimeTestsModalPolling as _AnnouncementModalScriptRuntimeTestsModalPolling
    from test_announcements_ui_announcements_css_craft import AnnouncementsCssCraftTests as _AnnouncementsCssCraftTests
    unittest.main()
