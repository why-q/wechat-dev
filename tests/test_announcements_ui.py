from __future__ import annotations

from html.parser import HTMLParser
from pathlib import Path
import re
import unittest

from support_backend.dashboard_announcements import (
    ANNOUNCEMENT_CONTENT_MAX_LEN,
    ANNOUNCEMENT_RESULT_NOTICES,
    ANNOUNCEMENT_TITLE_MAX_LEN,
    VALID_ANNOUNCEMENT_FILTERS,
    render_announcements_page,
    render_pinned_announcements_strip,
)
from support_backend.dashboard_librarian import (
    render_librarian_pinned_announcements,
    render_librarian_workbench,
)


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


_FORBIDDEN_JARGON = (
    "字节",
    "UTF-8",
    "OpenID",
    "Markdown",
    "CSV",
    "SQLite",
    "API",
    "JSON",
    "HTML",
    "影子",
    "灰度",
    "热重载",
    "热卸载",
    "环境变量",
    "preset_id",
    "登录会话",
)


def _visible_text(html_out: str) -> str:
    parser = _VisibleTextExtractor()
    parser.feed(html_out)
    return "\n".join(parser.parts)


class _EventAttrCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.event_attrs: list[tuple[str, str]] = []
        self.script_tags: int = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "script":
            self.script_tags += 1
        for key, _ in attrs:
            if key.lower().startswith("on"):
                self.event_attrs.append((tag, key))


def _assert_csp_safe(tc: unittest.TestCase, html_out: str) -> None:
    collector = _EventAttrCollector()
    collector.feed(html_out)
    tc.assertEqual(collector.script_tags, 0)
    tc.assertEqual(collector.event_attrs, [])


def _sample_announcements() -> list[dict]:
    return [
        {
            "announcement_id": 10,
            "title": "本周五 14:00 借阅系统例行维护",
            "content": "维护期间自助借还机暂停约 30 分钟，请值班馆员提前引导读者至总服务台办理。",
            "is_pinned": True,
            "author_username": "admin_li",
            "author_display_name": "李馆长",
            "created_at_utc8": "2026-12-01 09:00",
            "updated_by": "admin_li",
            "updated_by_display_name": "李馆长",
            "updated_at_utc8": "2026-12-01 10:15",
            "last_sent_by": "admin_wang",
            "last_sent_by_display_name": "王主任",
            "published_at_utc8": "2026-12-01 10:00",
            "published_hm": "10:00",
            "publish_seq": 2,
            "send_count": 3,
            "is_resent": True,
            "edited_after_send": True,
            "is_edited": True,
        },
        {
            "announcement_id": 11,
            "title": "寒假开馆时间安排",
            "content": "寒假期间主馆开放时间为每日 08:30–17:30。\n二楼自习区照常开放。",
            "is_pinned": False,
            "author_username": "admin_zhao",
            "author_display_name": "赵老师",
            "created_at_utc8": "2026-12-02 08:30",
            "updated_by": "",
            "updated_by_display_name": "",
            "updated_at_utc8": "",
            "last_sent_by": "",
            "last_sent_by_display_name": "",
            "published_at_utc8": "2026-12-02 08:30",
            "published_hm": "08:30",
            "publish_seq": 3,
            "send_count": 1,
            "is_resent": False,
            "edited_after_send": False,
            "is_edited": False,
        },
    ]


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

        # Composer panel
        self.assertIn('class="panel panel--span-12 ann-composer-panel"', html_out)
        self.assertIn('<h2 id="ann-compose-title">发布新公告</h2>', html_out)
        self.assertIn('action="/dashboard/admin/announcements/create"', html_out)
        self.assertIn('name="title" maxlength="120"', html_out)
        self.assertIn('name="content" rows="4" maxlength="4000"', html_out)
        self.assertIn('name="is_pinned" value="1"', html_out)
        self.assertIn(">发布公告</button>", html_out)

        # Board panel & item states
        self.assertIn('<h2 id="ann-board-title">公告列表</h2>', html_out)
        self.assertIn("共 2 条", html_out)
        self.assertIn('class="ann-item ann-item--pinned" id="announcement-10"', html_out)
        self.assertIn('class="ann-item" id="announcement-11"', html_out)
        self.assertIn('class="badge ochre ann-pin-badge"', html_out)
        self.assertIn('class="ann-pin-icon"', html_out)
        self.assertIn('<span class="badge teal">已修订重发 · 第 3 次发送</span>', html_out)
        self.assertIn('<span class="badge muted">已编辑</span>', html_out)
        self.assertIn("王主任 · 重发于 2026-12-01 10:00 · 编辑于 2026-12-01 10:15", html_out)
        self.assertIn("赵老师 · 发布于 2026-12-02 08:30", html_out)

        # Admin pin/unpin controls
        self.assertIn('action="/dashboard/admin/announcements/10/pin"', html_out)
        self.assertIn('<input type="hidden" name="is_pinned" value="0">', html_out)
        self.assertIn(">取消置顶</button>", html_out)
        self.assertIn('action="/dashboard/admin/announcements/11/pin"', html_out)
        self.assertIn('<input type="hidden" name="is_pinned" value="1">', html_out)
        self.assertIn(">置顶公告</button>", html_out)

        # Inline edit & resend drawer
        self.assertIn('class="queue-details ann-edit-details"', html_out)
        self.assertIn("<summary>编辑并重发</summary>", html_out)
        self.assertIn('action="/dashboard/admin/announcements/10/edit"', html_out)
        self.assertIn('name="submit_action" value="resend">保存并重新发送</button>', html_out)
        self.assertIn('name="submit_action" value="save">仅保存修改</button>', html_out)
        self.assertIn('name="is_pinned" value="1" checked', html_out)

        # Two-step delete popover
        self.assertIn('class="trash-confirm ann-delete-details"', html_out)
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


class PinnedAnnouncementsStripTests(unittest.TestCase):
    def test_empty_returns_empty_string(self) -> None:
        self.assertEqual(render_pinned_announcements_strip([]), "")
        self.assertEqual(render_pinned_announcements_strip([], is_admin=True), "")
        self.assertEqual(render_librarian_pinned_announcements([]), "")

    def test_short_vs_long_and_multiline_items_and_role_links(self) -> None:
        short_item = {
            "announcement_id": 1,
            "title": "今日闭馆提前半小时",
            "content": "因电力检修，今晚 21:30 闭馆。\n请提前提醒阅览区读者。",
            "is_pinned": True,
            "author_display_name": "陈馆员",
            "published_at_utc8": "2026-12-03 09:00",
            "send_count": 1,
        }
        long_text = "这是一条较长的置顶通知内容，" * 15
        long_item = {
            "announcement_id": 2,
            "title": "新学期馆际互借规则更新",
            "content": long_text,
            "is_pinned": True,
            "last_sent_by": "admin_chen",
            "published_at_utc8": "2026-12-03 10:30",
            "send_count": 2,
        }
        multiline_item = {
            "announcement_id": 3,
            "title": "三行简要清单",
            "content": "第一行\n第二行\n第三行",
            "is_pinned": True,
            "published_at_utc8": "2026-12-03 11:00",
            "send_count": 1,
        }

        lib_strip = render_pinned_announcements_strip([short_item], is_admin=False)
        self.assertIn('class="pinned-board-strip"', lib_strip)
        self.assertIn('id="pinned-board-title">置顶公告</h2>', lib_strip)
        self.assertIn('<span class="badge ochre">1 条</span>', lib_strip)
        self.assertIn('>查看全部公告 →</a>', lib_strip)
        self.assertIn('href="/dashboard/announcements#announcement-1"', lib_strip)
        self.assertIn("陈馆员 · 2026-12-03 09:00", lib_strip)
        self.assertIn('class="pinned-board-item-body"', lib_strip)
        self.assertNotIn("ann-strip-more", lib_strip)
        self.assertNotIn("已修订重发", lib_strip)

        admin_strip = render_pinned_announcements_strip([long_item, multiline_item], is_admin=True)
        self.assertIn('>管理公告板 →</a>', admin_strip)
        self.assertIn('<span class="badge ochre">2 条</span>', admin_strip)
        self.assertIn('<span class="badge ochre">已修订重发</span>', admin_strip)
        self.assertIn("admin_chen · 2026-12-03 10:30", admin_strip)
        self.assertIn("管理员 · 2026-12-03 11:00", admin_strip)
        self.assertEqual(admin_strip.count('class="ann-strip-more"'), 2)
        self.assertEqual(admin_strip.count("<summary>展开全文</summary>"), 2)
        self.assertIn(long_text, admin_strip)
        self.assertEqual(
            admin_strip,
            render_librarian_pinned_announcements([long_item, multiline_item], is_admin=True),
        )

    def test_pinned_strip_xss_escaping(self) -> None:
        xss = '<script>alert(1)</script><img src=x onerror=alert(2)>'
        strip_html = render_pinned_announcements_strip(
            [
                {
                    "announcement_id": 7,
                    "title": xss,
                    "content": xss * 5,
                    "author_display_name": xss,
                    "published_at_utc8": xss,
                    "send_count": 2,
                }
            ]
        )
        self.assertNotIn("<script>", strip_html)
        self.assertNotIn("<img ", strip_html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", strip_html)
        _assert_csp_safe(self, strip_html)

    def test_librarian_workbench_integration_and_backwards_compatibility(self) -> None:
        # Backwards compatible default hides #pinned-announcements
        default_html = render_librarian_workbench({}, inbox_html="")
        self.assertIn('<div id="pinned-announcements" hidden></div>', default_html)

        # Populated strip appears immediately after notice and before metric strip
        pinned = [_sample_announcements()[0]]
        html_out = render_librarian_workbench(
            {},
            inbox_html="",
            notice="工单已更新。",
            pinned_announcements=pinned,
            is_admin=False,
        )
        self.assertIn('<div id="pinned-announcements"><section class="pinned-board-strip"', html_out)
        notice_pos = html_out.index('class="form-notice"')
        pinned_pos = html_out.index('id="pinned-announcements"')
        metric_pos = html_out.index('class="metric-strip"')
        self.assertLess(notice_pos, pinned_pos)
        self.assertLess(pinned_pos, metric_pos)
        self.assertNotIn("<script", html_out.lower())

        visible = _visible_text(html_out)
        for token in _FORBIDDEN_JARGON:
            self.assertNotIn(token, visible)
        self.assertIsNone(re.search(r"\bID\b", visible))


class AnnouncementsCssCraftTests(unittest.TestCase):
    def test_dashboard_css_follows_reading_room_craft_rules(self) -> None:
        css_path = Path(__file__).resolve().parents[1] / "docs" / "dashboard-demo" / "dashboard.css"
        css_text = css_path.read_text(encoding="utf-8")

        self.assertIn("html.theme-switching .pinned-board-strip", css_text)
        self.assertIn("html.theme-switching .ann-item", css_text)

        marker = "Bulletin Board (Announcements)"
        self.assertIn(marker, css_text)
        ann_css = css_text.split(marker, 1)[1]
        # No one-sided left accent bar in bulletin board styles
        self.assertNotIn("border-left:", ann_css)
        self.assertNotIn("border-left-width:", ann_css)
        self.assertIn("border: 1px solid var(--ochre-border);", ann_css)
        # Dynamic titles explicitly use var(--font-sans)
        self.assertIn(".ann-item-title", ann_css)
        self.assertIn("font-family: var(--font-sans);", ann_css)
        # Target ring & responsive breakpoint present
        self.assertIn(".ann-item:target", ann_css)
        self.assertIn("@media (max-width: 640px)", ann_css)


if __name__ == "__main__":
    unittest.main()
