from __future__ import annotations

import base64
import hashlib
import re
import unittest
from support_backend.dashboard_announcements import (
    ANNOUNCEMENT_MODAL_SCRIPT,
    ANNOUNCEMENT_MODAL_SCRIPT_SHA256,
    render_librarian_announcement_trigger,
)
from support_backend.dashboard_librarian import render_librarian_workbench

if __package__:
    from tests._announcements_ui_fixtures import (
        _FORBIDDEN_JARGON,
        _assert_csp_safe,
        _visible_text,
    )
else:
    from _announcements_ui_fixtures import (
        _FORBIDDEN_JARGON,
        _assert_csp_safe,
        _visible_text,
    )

class LibrarianAnnouncementTriggerTests(unittest.TestCase):
    def test_trigger_hides_dot_when_read_and_shows_when_unread(self) -> None:
        read_html = render_librarian_announcement_trigger(username="lib_zhang")
        self.assertIn('id="dashboard-ann-wrap"', read_html)
        self.assertIn('id="dashboard-ann-btn"', read_html)
        self.assertIn('data-user="lib_zhang"', read_html)
        self.assertIn('id="dashboard-ann-popover"', read_html)
        self.assertIn('id="dashboard-ann-popover-open"', read_html)
        self.assertIn('id="dashboard-ann-popover-close"', read_html)
        self.assertIn("有新的公告", read_html)
        self.assertIn('class="ann-bell-btn"', read_html)
        self.assertNotIn("is-unread", read_html)
        self.assertIn('data-feed-url="/dashboard/announcements/feed"', read_html)
        self.assertIn('data-read-url="/dashboard/announcements/read"', read_html)
        self.assertIn('data-unread="0"', read_html)
        self.assertIn('data-total="0"', read_html)
        self.assertIn('data-latest-seq="0"', read_html)
        self.assertIn('data-auto-open="0"', read_html)
        self.assertIn('aria-haspopup="dialog"', read_html)
        self.assertIn('aria-controls="dashboard-ann-dialog"', read_html)
        self.assertIn('aria-label="查看公告"', read_html)
        self.assertIn('title="查看公告"', read_html)
        self.assertIn('width="18" height="18"', read_html)
        self.assertIn('stroke-width="1.6"', read_html)
        self.assertIn('<span class="ann-bell-dot" id="dashboard-ann-dot" hidden aria-hidden="true"></span>', read_html)
        _assert_csp_safe(self, read_html)

        unread_html = render_librarian_announcement_trigger(
            unread_count=3,
            total_count=8,
            latest_seq=14,
            auto_open=True,
        )
        self.assertIn('class="ann-bell-btn is-unread"', unread_html)
        self.assertIn('data-unread="3"', unread_html)
        self.assertIn('data-total="8"', unread_html)
        self.assertIn('data-latest-seq="14"', unread_html)
        self.assertIn('data-auto-open="1"', unread_html)
        self.assertIn('aria-label="查看公告（3 条未读）"', unread_html)
        self.assertIn('title="查看公告（3 条未读）"', unread_html)
        self.assertIn('<span class="ann-bell-dot" id="dashboard-ann-dot" aria-hidden="true"></span>', unread_html)
        _assert_csp_safe(self, unread_html)

        # Negative values clamp cleanly to 0
        clamped_html = render_librarian_announcement_trigger(unread_count=-5, total_count=-1, latest_seq=-2)
        self.assertIn('data-unread="0"', clamped_html)
        self.assertIn('data-total="0"', clamped_html)
        self.assertIn('data-latest-seq="0"', clamped_html)
        self.assertIn('id="dashboard-ann-dot" hidden', clamped_html)

        visible = _visible_text(read_html + unread_html)
        for token in _FORBIDDEN_JARGON:
            self.assertNotIn(token, visible)
        self.assertIsNone(re.search(r"\bID\b", visible))

    def test_modal_script_sha256_and_zero_innerhtml(self) -> None:
        expected_sha = base64.b64encode(
            hashlib.sha256(ANNOUNCEMENT_MODAL_SCRIPT.encode("utf-8")).digest()
        ).decode("ascii")
        self.assertEqual(ANNOUNCEMENT_MODAL_SCRIPT_SHA256, expected_sha)
        self.assertNotIn("innerHTML", ANNOUNCEMENT_MODAL_SCRIPT)
        self.assertNotIn("outerHTML", ANNOUNCEMENT_MODAL_SCRIPT)
        self.assertNotIn("insertAdjacentHTML", ANNOUNCEMENT_MODAL_SCRIPT)

    def test_librarian_workbench_no_longer_renders_inline_pinned_strip(self) -> None:
        html_out = render_librarian_workbench({}, inbox_html="", notice="工单已更新。")
        self.assertNotIn("pinned-announcements", html_out)
        self.assertNotIn("pinned-board-strip", html_out)
        self.assertIn('class="form-notice"', html_out)
        self.assertIn('class="metric-strip"', html_out)
        _assert_csp_safe(self, html_out)

if __name__ == "__main__":
    unittest.main()
