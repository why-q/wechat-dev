from __future__ import annotations

from pathlib import Path
import unittest

from support_backend.dashboard import _load_stylesheet

class AnnouncementsCssCraftTests(unittest.TestCase):
    def test_dashboard_css_follows_reading_room_craft_rules(self) -> None:
        css_path = Path(__file__).resolve().parents[1] / "docs" / "dashboard-demo" / "dashboard.css"
        css_text = _load_stylesheet(css_path).decode('utf-8')

        self.assertNotIn("pinned-board-strip", css_text)
        self.assertIn("html.theme-switching .ann-bell-btn", css_text)
        self.assertIn("html.theme-switching .ann-modal-dialog", css_text)
        self.assertIn("html.theme-switching .compact-item", css_text)

        marker = "Bulletin Board (Announcements)"
        self.assertIn(marker, css_text)
        ann_css = css_text.split(marker, 1)[1]
        # No one-sided left accent bar in bulletin board or modal styles
        self.assertNotIn("border-left:", ann_css)
        self.assertNotIn("border-left-width:", ann_css)
        self.assertIn("border: 1px solid var(--ochre-border);", ann_css)
        # Trigger icon, unread dot, top-right placement, and floating modal rules present
        self.assertIn(".ann-bell-btn", ann_css)
        self.assertIn(".ann-bell-dot", ann_css)
        self.assertIn(".workspace--has-ann", ann_css)
        self.assertIn(".ann-modal-dialog", ann_css)
        self.assertIn(".ann-modal-item--pinned", ann_css)
        self.assertIn(".ann-modal-item--unread", ann_css)
        self.assertIn(".ann-modal-item--read", ann_css)
        self.assertIn(".ann-modal-item.is-focused", ann_css)
        # Static modal heading uses serif; dynamic modal & admin titles use var(--font-sans)
        self.assertIn(".ann-modal-title", ann_css)
        self.assertIn("font-family: var(--font-serif);", ann_css)
        self.assertIn(".ann-modal-item-title", ann_css)
        self.assertIn(".ann-item-title", ann_css)
        self.assertIn("font-family: var(--font-sans);", ann_css)
        # Target ring & responsive breakpoints present
        self.assertIn(".ann-list .compact-item:target", ann_css)
        self.assertIn("@media (min-width: 901px)", ann_css)
        self.assertIn("@media (max-width: 900px)", ann_css)
        self.assertIn("@media (max-width: 640px)", ann_css)

if __name__ == "__main__":
    unittest.main()
