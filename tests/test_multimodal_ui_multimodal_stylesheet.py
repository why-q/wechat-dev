from __future__ import annotations

from pathlib import Path
import unittest

from support_backend.dashboard import _load_stylesheet

class MultimodalStylesheetTests(unittest.TestCase):
    def test_dashboard_css_contains_all_multimodal_selectors_and_themes(self) -> None:
        css_path = Path(__file__).resolve().parent.parent / "docs" / "dashboard-demo" / "dashboard.css"
        css = _load_stylesheet(css_path).decode('utf-8')

        required_selectors = (
            ".msg-link-card",
            ".msg-link-badge",
            ".badge.special",
            ".msg-link-title",
            ".msg-link-desc",
            ".msg-link-url",
            ".media-thumb-btn",
            ".media-thumb-img",
            ".media-gif-tag",
            ".media-status-pill",
            ".media-status-pill--muted",
            ".media-lightbox-dialog",
            ".media-lightbox-shell",
            ".media-lightbox-img",
            ".media-lightbox-close",
            ".reply-composer",
            ".reply-composer-toolbar",
            ".reply-composer-tools",
            ".reply-composer-submit",
            ".reply-image-input",
            ".reply-media-bar",
            ".reply-media-pick",
            ".reply-media-hint",
            ".reply-media-preview",
            ".reply-media-list",
            ".reply-media-chip",
            ".reply-media-chip-meta",
            ".reply-media-chip-remove",
            ".reply-media-preview-img",
            ".reply-media-preview-name",
            ".reply-media-preview-size",
            ".reply-media-clear",
            ".reply-quota-cost",
            ".reply-quota-cost.is-dual",
            ".reply-quota-cost.is-blocked",
            ".inbox-placeholder-note",
            ".inbox-image-hint",
            ".history-backup-form",
        )
        for selector in required_selectors:
            self.assertIn(selector, css, f"Missing CSS selector {selector}")

        self.assertIn("--special-message-soft: oklch(0.95 0.035 300)", css)
        self.assertIn("--special-message-soft: oklch(0.27 0.045 300)", css)
        self.assertIn(':root[data-theme="dark"] .msg-link-card', css)
        self.assertIn("@media (prefers-color-scheme: dark)", css)
        self.assertIn("@media (max-width: 640px)", css)
        self.assertEqual(css.count("{"), css.count("}"), "Unbalanced CSS braces in dashboard.css")

if __name__ == "__main__":
    unittest.main()
