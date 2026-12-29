from __future__ import annotations

from html.parser import HTMLParser
import unittest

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

class _AnnouncementModalScriptRuntimeTestsSupport(unittest.TestCase):
    pass
