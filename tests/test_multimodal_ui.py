"""Unit tests for multimodal Reading Room UI: links, images, stickers, dual-quota composer, flow, notifications & CSS."""

from __future__ import annotations

from html.parser import HTMLParser
from pathlib import Path
import re
import tempfile
import unittest

from support_backend.dashboard_flow import (
    FLOW_EDGE_BY_ID,
    FLOW_GATE_BY_ID,
    FLOW_HUB_BY_ID,
    build_flow_feed_payload,
    render_flow_radar_panel,
    resolve_flight_plan,
)
from support_backend.dashboard_inbox import (
    format_inbox_history_payload,
    render_attachment_html,
    render_inbox,
    render_link_card_html,
)
from support_backend.dashboard_librarian import render_librarian_workbench
from support_backend.db import SupportStore
from support_backend.filters import classify_message
from support_backend.notifications import classify_inbound_notification

RAW_WECHAT_PLACEHOLDER = "[收到不支持的消息类型，暂无法显示]"
FRIENDLY_PLACEHOLDER = "表情包或微信暂不支持的消息"

FORBIDDEN_LIBRARIAN_JARGON = (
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
                if key.lower() in ("title", "placeholder", "aria-label", "label", "alt") and val:
                    self.parts.append(val)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in ("script", "style") and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data.strip():
            self.parts.append(data)


class _ButtonNestingChecker(HTMLParser):
    """Ensure interactive <a> or <button> elements are never nested inside <button>."""

    def __init__(self) -> None:
        super().__init__()
        self._button_depth = 0
        self.violations: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in ("button", "a") and self._button_depth > 0:
            self.violations.append(f"nested <{t}> inside <button>")
        if t == "button":
            self._button_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "button" and self._button_depth > 0:
            self._button_depth -= 1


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


class InboxMultimodalTests(unittest.TestCase):
    def test_render_inbox_stickers_links_images_staff_media_and_history_reply(self) -> None:
        now = [1_800_000_000.0]
        with tempfile.TemporaryDirectory() as temp:
            store = SupportStore(Path(temp) / "multimodal_inbox.db", clock=lambda: now[0])
            try:
                # 1) WeChat sticker placeholder
                ev_sticker = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "m-sticker",
                        "from_user": "reader_a",
                        "to_user": "library",
                        "content": RAW_WECHAT_PLACEHOLDER,
                        "create_time": "1800000000",
                    },
                    classify_message(msg_type="text", content=RAW_WECHAT_PLACEHOLDER),
                    client_ip="",
                )

                # 2) WeChat link card callback
                link_xml = (
                    "<xml><MsgType>link</MsgType>"
                    "<Title>图书馆座位预约指南</Title>"
                    "<Description>微信内预约流程与违约规则</Description>"
                    "<Url>https://lib.stu.edu.cn/seat-guide</Url></xml>"
                )
                now[0] += 5
                store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "link",
                        "event": "",
                        "msg_id": "m-link",
                        "from_user": "reader_b",
                        "to_user": "library",
                        "content": "",
                        "raw_body": link_xml,
                        "create_time": "1800000005",
                    },
                    classify_message(msg_type="link", content=""),
                    client_ip="",
                )

                # 3) Inbound image (ready GIF) + outbound staff image reply (ready PNG)
                now[0] += 5
                ev_img = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "image",
                        "event": "",
                        "msg_id": "m-img-gif",
                        "from_user": "reader_c",
                        "to_user": "library",
                        "content": "",
                        "raw_body": '{"MediaId":"wx_media_1","PicUrl":"https://mmbiz.qpic.cn/a.gif"}',
                        "create_time": "1800000010",
                    },
                    classify_message(msg_type="image", content=""),
                    client_ip="",
                )
                assert ev_img.pending_media_attachment_id is not None
                gif_att_id = ev_img.pending_media_attachment_id
                store.update_media_attachment_fetched(
                    gif_att_id,
                    status="ready",
                    storage_name="a" * 32 + ".gif",
                    mime_type="image/gif",
                    byte_size=1234,
                    sha256="b" * 64,
                )

                out_att_id = store.create_outbound_image_attachment(
                    account_id="library",
                    reader_id="reader_c",
                    storage_name="c" * 32 + ".png",
                    mime_type="image/png",
                    byte_size=2345,
                    sha256="d" * 64,
                    now_epoch=now[0] + 10,
                )
                store.record_outbound_reply(
                    account_id="library",
                    reader_id="reader_c",
                    trigger_kind="staff_dashboard_reply",
                    trigger_ref_id=ev_img.seq,
                    content="[图片回复]",
                    delivery_mode="live",
                    status="sent",
                    operator_username="librarian_li",
                    msg_type="image",
                    attachment_id=out_att_id,
                    now_epoch=now[0] + 11,
                )

                # 4) Inbound image still pending
                now[0] += 20
                store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "image",
                        "event": "",
                        "msg_id": "m-img-pending",
                        "from_user": "reader_d",
                        "to_user": "library",
                        "content": "",
                        "raw_body": '{"MediaId":"wx_media_2","PicUrl":"https://mmbiz.qpic.cn/b.jpg"}',
                        "create_time": "1800000030",
                    },
                    classify_message(msg_type="image", content=""),
                    client_ip="",
                )

                # Add a voice message to cover the generic non-text path.
                now[0] += 10
                ev_voice = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "voice",
                        "event": "",
                        "msg_id": "m-voice",
                        "from_user": "reader_e",
                        "to_user": "library",
                        "content": "",
                        "raw_body": '{"MediaId":"wx_voice_1","Format":"amr"}',
                        "create_time": "1800000040",
                    },
                    classify_message(msg_type="voice", content=""),
                    client_ip="",
                )

                rendered = render_inbox(store, can_reply=True)

                # Sticker placeholder friendly copy, zero raw placeholder leak
                self.assertIn('class="inbox-placeholder-note"', rendered)
                self.assertIn(FRIENDLY_PLACEHOLDER, rendered)
                self.assertIn("表情包或暂不支持", rendered)
                self.assertIn('<span class="badge special">表情包或暂不支持</span>', rendered)
                self.assertNotIn(RAW_WECHAT_PLACEHOLDER, rendered)

                # Link card rendered with safe attributes
                self.assertIn('<a class="msg-link-card" href="https://lib.stu.edu.cn/seat-guide"', rendered)
                self.assertIn('rel="noopener noreferrer"', rendered)
                self.assertIn("图书馆座位预约指南", rendered)
                self.assertIn("微信内预约流程与违约规则", rendered)

                # Compact inbox queue shows image indicator triggers (no inline <img> thumbnails);
                # full thumbnails are rendered inside the history dialog when clicked.
                self.assertNotIn("<img ", rendered)
                self.assertNotIn("media-thumb-btn", rendered)
                self.assertIn('class="inbox-image-hint"', rendered)
                self.assertIn("点击查看动图", rendered)
                self.assertIn("图片加载中，点击查看", rendered)
                self.assertIn('<span class="badge special">图片消息</span>', rendered)
                self.assertIn('<span class="badge special">语音消息</span>', rendered)
                self.assertIn("librarian_li", rendered)
                self.assertIn("[图片]", rendered)

                # Clicking into history dialog still provides full image attachment URLs & GIF flag
                hist_img = format_inbox_history_payload(
                    store.get_inbox_message_history(ev_img.seq) or {},
                    can_reply=True,
                )
                att_urls = [
                    it["attachment"]["url"]
                    for it in hist_img["items"]
                    if isinstance(it.get("attachment"), dict)
                ]
                self.assertIn(f"/dashboard/media/{gif_att_id}", att_urls)
                self.assertIn(f"/dashboard/media/{out_att_id}", att_urls)

                # The image reply opens history with its attachments and remaining quota.
                self.assertIn(f'data-inbox-history-seq="{ev_img.seq}" data-history-reply', rendered)
                self.assertIn('已用 1/5 条', rendered)
                self.assertNotIn('name="reply_image"', rendered)
                self.assertTrue(hist_img["reply"]["can_reply"])
                self.assertEqual(hist_img["reply"]["remaining_quota"], 4)

                # Valid HTML: never nest <a> or <button> inside <button>
                checker = _ButtonNestingChecker()
                checker.feed(rendered)
                self.assertEqual(checker.violations, [])

                # Zero forbidden developer jargon
                extractor = _VisibleTextExtractor()
                extractor.feed(rendered)
                visible = "\n".join(extractor.parts)
                for token in FORBIDDEN_LIBRARIAN_JARGON:
                    self.assertNotIn(token, visible, f"Unexpected jargon token {token!r} in inbox")

                # Sanity check history payload for sticker + image + quota
                hist_sticker = format_inbox_history_payload(
                    store.get_inbox_message_history(ev_sticker.seq) or {},
                    can_reply=True,
                )
                self.assertEqual(hist_sticker["reply"]["remaining_quota"], 5)
                self.assertEqual(hist_sticker["items"][0]["sub_label"], "表情包或暂不支持")
                self.assertEqual(hist_sticker["items"][0]["content"], FRIENDLY_PLACEHOLDER)
                self.assertNotIn(RAW_WECHAT_PLACEHOLDER, str(hist_sticker))
                self.assertIn("link_meta", hist_sticker["items"][0])
                self.assertEqual(hist_sticker["items"][0]["badge_tone"], "special")
                self.assertNotIn(RAW_WECHAT_PLACEHOLDER, str(hist_sticker))
                self.assertIn("attachment", hist_sticker["items"][0])

                hist_voice = format_inbox_history_payload(
                    store.get_inbox_message_history(ev_voice.seq) or {},
                    can_reply=True,
                )
                self.assertEqual(hist_voice["items"][0]["sub_label"], "语音消息")
                self.assertEqual(hist_voice["items"][0]["badge_tone"], "special")
            finally:
                store.close()

    def test_format_inbox_history_payload_multimodal_items_and_remaining_quota(self) -> None:
        raw = {
            "seq": 99,
            "topic_kind": "staff_case",
            "is_new_topic": False,
            "reader_message_count": 3,
            "reply_quota": {
                "can_reply": True,
                "window_open": True,
                "window_remaining_seconds": 3600,
                "sent_in_window": 4,
                "quota_limit": 5,
            },
            "items": [
                {
                    "role": "reader",
                    "seq": 97,
                    "msg_type": "text",
                    "filter_category": "invalid",
                    "filter_reason": "wechat_unsupported_placeholder",
                    "content": RAW_WECHAT_PLACEHOLDER,
                    "created_at_utc": "2026-12-05T01:00:00Z",
                },
                {
                    "role": "reader",
                    "seq": 98,
                    "msg_type": "image",
                    "filter_category": "unsupported",
                    "content": "",
                    "attachment": {
                        "attachment_id": 51,
                        "url": "/dashboard/media/51",
                        "mime_type": "image/jpeg",
                        "byte_size": 900,
                        "fetch_status": "ready",
                        "is_gif": False,
                    },
                    "created_at_utc": "2026-12-05T01:01:00Z",
                },
                {
                    "role": "reader",
                    "seq": 99,
                    "msg_type": "link",
                    "filter_category": "question",
                    "content": "",
                    "link_meta": {
                        "url": "https://lib.stu.edu.cn/a",
                        "title": "电子资源入口",
                        "description": "校外访问方式",
                    },
                    "is_current": True,
                    "created_at_utc": "2026-12-05T01:02:00Z",
                },
                {
                    "role": "staff",
                    "operator_username": "wang",
                    "status": "sent",
                    "content": "",
                    "attachment": {
                        "attachment_id": 52,
                        "url": "/dashboard/media/52",
                        "mime_type": "image/png",
                        "byte_size": 1500,
                        "fetch_status": "ready",
                        "is_gif": False,
                    },
                    "created_at_utc": "2026-12-05T01:03:00Z",
                },
                {
                    "role": "reader",
                    "seq": 100,
                    "msg_type": "text",
                    "filter_category": "gray_enroll",
                    "content": "SECRET_TOKEN",
                    "link_meta": {"url": "https://secret.invalid", "title": "secret"},
                    "created_at_utc": "2026-12-05T01:04:00Z",
                },
                {
                    "role": "reader",
                    "seq": 101,
                    "msg_type": "voice",
                    "filter_category": "unsupported",
                    "content": "",
                    "created_at_utc": "2026-12-05T01:05:00Z",
                },
            ],
        }
        payload = format_inbox_history_payload(raw, can_reply=True, can_draft_preset=True)
        self.assertEqual(payload["reply"]["remaining_quota"], 1)
        items = payload["items"]
        self.assertEqual(len(items), 6)

        # Sticker item
        self.assertEqual(items[0]["sub_label"], "表情包或暂不支持")
        self.assertEqual(items[0]["badge_tone"], "special")
        self.assertEqual(items[0]["content"], FRIENDLY_PLACEHOLDER)
        self.assertIsNone(items[0]["link_meta"])
        self.assertIsNone(items[0]["attachment"])

        # Reader image item
        self.assertEqual(items[1]["sub_label"], "图片消息")
        self.assertEqual(items[1]["content"], "[图片消息]")
        self.assertEqual(items[1]["attachment"]["attachment_id"], 51)
        self.assertIsNone(items[1]["link_meta"])

        # Reader link item
        self.assertEqual(items[2]["sub_label"], "链接消息")
        self.assertEqual(items[2]["content"], "电子资源入口")
        self.assertEqual(items[2]["link_meta"]["url"], "https://lib.stu.edu.cn/a")

        # Staff image-only reply
        self.assertEqual(items[3]["role"], "staff")
        self.assertEqual(items[3]["content"], "[图片回复]")
        self.assertEqual(items[3]["attachment"]["attachment_id"], 52)
        self.assertEqual(items[1]["badge_tone"], "special")
        self.assertEqual(items[2]["badge_tone"], "special")

        # Gray enroll item redacted completely
        self.assertEqual(items[4]["badge_tone"], "special")
        self.assertIsNone(items[4]["attachment"])
        self.assertIsNone(items[4]["link_meta"])
        self.assertNotIn("SECRET_TOKEN", items[4]["content"])

        # Voice message keeps the special tone in history.
        self.assertEqual(items[5]["sub_label"], "语音消息")
        self.assertEqual(items[5]["badge_tone"], "special")

        # Blocked quota reports remaining_quota == 0
        blocked = format_inbox_history_payload(
            {
                "seq": 101,
                "reply_quota": {"can_reply": False, "sent_in_window": 5, "quota_limit": 5, "blocked_reason": "quota_exhausted"},
                "items": [],
            },
            can_reply=True,
        )
        self.assertEqual(blocked["reply"]["remaining_quota"], 0)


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


class FlowAndNotificationsMultimodalTests(unittest.TestCase):
    def test_dashboard_flow_placeholder_and_context_link_labels(self) -> None:
        sticker_plan = resolve_flight_plan(
            {
                "seq": 10,
                "msg_type": "text",
                "message_text": RAW_WECHAT_PLACEHOLDER,
                "excerpt": RAW_WECHAT_PLACEHOLDER,
                "filter_category": "invalid",
                "filter_reason": "wechat_unsupported_placeholder",
            }
        )
        self.assertEqual(sticker_plan["stage_label"], "表情包或暂不支持")
        self.assertEqual(sticker_plan["filter_reason_label"], "表情包或暂不支持")
        self.assertEqual(sticker_plan["message_text"], FRIENDLY_PLACEHOLDER)
        self.assertEqual(sticker_plan["excerpt"], FRIENDLY_PLACEHOLDER)
        self.assertNotIn(RAW_WECHAT_PLACEHOLDER, str(sticker_plan))

        for reason in ("context_link_batch", "context_link_clarify", "context_link_case"):
            cat = "unsupported" if reason == "context_link_case" else "question"
            plan = resolve_flight_plan(
                {
                    "seq": 11,
                    "msg_type": "link",
                    "message_text": "馆藏检索",
                    "filter_category": cat,
                    "filter_reason": reason,
                    "stage_path": "" if reason == "context_link_case" else "tier2_short",
                }
            )
            self.assertEqual(plan["filter_reason_label"], "链接上下文关联", msg=reason)
            all_nodes = set(FLOW_HUB_BY_ID) | set(FLOW_GATE_BY_ID)
            for nid in plan["waypoints"]:
                self.assertIn(nid, all_nodes)
            for idx, eid in enumerate(plan["edges"]):
                self.assertIn(eid, FLOW_EDGE_BY_ID)
                self.assertEqual(FLOW_EDGE_BY_ID[eid]["from"], plan["waypoints"][idx])
                self.assertEqual(FLOW_EDGE_BY_ID[eid]["to"], plan["waypoints"][idx + 1])

        panel_html = render_flow_radar_panel(
            build_flow_feed_payload(
                {
                    "snapshot_at_utc8": "2026-12-05 14:30:00",
                    "latest_seq": 10,
                    "latest_run_id": 0,
                    "items": [
                        {
                            "seq": 10,
                            "time_hms": "14:29:50",
                            "time_utc8": "12-05 14:29",
                            "msg_type": "text",
                            "message_text": RAW_WECHAT_PLACEHOLDER,
                            "excerpt": RAW_WECHAT_PLACEHOLDER,
                            "filter_category": "invalid",
                            "filter_reason": "wechat_unsupported_placeholder",
                        }
                    ],
                }
            )
        )
        self.assertIn(FRIENDLY_PLACEHOLDER, panel_html)
        self.assertIn("表情包或暂不支持", panel_html)
        self.assertNotIn(RAW_WECHAT_PLACEHOLDER, panel_html)

    def test_notifications_classify_placeholder_and_link_messages(self) -> None:
        # With explicit filter_reason
        code1, label1, prev1 = classify_inbound_notification(
            msg_type="text",
            filter_category="invalid",
            content=RAW_WECHAT_PLACEHOLDER,
            filter_reason="wechat_unsupported_placeholder",
        )
        self.assertEqual((label1, prev1), ("表情包/暂不支持", FRIENDLY_PLACEHOLDER))
        self.assertTrue(code1)

        # Without filter_reason (backward-compatible 3-arg call with raw placeholder)
        _, label2, prev2 = classify_inbound_notification(
            msg_type="text",
            filter_category="invalid",
            content=RAW_WECHAT_PLACEHOLDER,
        )
        self.assertEqual((label2, prev2), ("表情包/暂不支持", FRIENDLY_PLACEHOLDER))
        self.assertNotIn(RAW_WECHAT_PLACEHOLDER, prev2)

        # Link message adds [链接] prefix once
        code_l1, label_l1, prev_l1 = classify_inbound_notification(
            msg_type="link",
            filter_category="unsupported",
            content="电子资源远程访问说明",
        )
        self.assertEqual((code_l1, label_l1, prev_l1), ("media", "链接消息", "[链接] 电子资源远程访问说明"))

        # Already prefixed link avoids double [链接]
        _, _, prev_l2 = classify_inbound_notification(
            msg_type="link",
            filter_category="unsupported",
            content="[链接] 电子资源远程访问说明",
        )
        self.assertEqual(prev_l2, "[链接] 电子资源远程访问说明")

        # Empty link falls back cleanly
        _, _, prev_l3 = classify_inbound_notification(
            msg_type="link",
            filter_category="unsupported",
            content="",
        )
        self.assertEqual(prev_l3, "[链接消息]")


class MultimodalStylesheetTests(unittest.TestCase):
    def test_dashboard_css_contains_all_multimodal_selectors_and_themes(self) -> None:
        css_path = Path(__file__).resolve().parent.parent / "docs" / "dashboard-demo" / "dashboard.css"
        css = css_path.read_text(encoding="utf-8")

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


class LiveAnalyticsMultimodalIntegrationTests(unittest.TestCase):
    def test_live_workbench_case_history_includes_images_links_and_sticker_notif(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base_ts = 1_765_000_000.0
            now_ref = [base_ts + 10.0]
            store = SupportStore(Path(tmp) / "support.db", clock=lambda: now_ref[0])
            try:
                # 1) Create an open case (simulating a reader whose initial batch was already flushed to staff_todo).
                q_res = store.ingest_event(
                    {
                        "to_user": "gh_lib",
                        "from_user": "o_live_case",
                        "msg_type": "text",
                        "msg_id": "live-q-1",
                        "content": "借书报错帮我看下",
                    },
                    classify_message("text", "借书报错帮我看下"),
                    received_at_epoch=base_ts,
                )
                assert q_res.batch is not None
                store.commit_batch_generation(
                    q_res.batch.batch_id,
                    expected_generation=q_res.batch.generation,
                    route_stage="staff_todo",
                    now_epoch=base_ts + 0.5,
                )
                case = store.create_staff_case(
                    account_id="gh_lib",
                    reader_id="o_live_case",
                    summary="借书报错帮我看下",
                    latest_message="借书报错帮我看下",
                    source_batch_id=q_res.batch.batch_id,
                    source_event_seq=q_res.seq,
                    now_epoch=base_ts + 1.0,
                )
                img_xml = (
                    "<xml><MsgType>image</MsgType>"
                    "<MediaId>m_live_1</MediaId>"
                    "<PicUrl>https://mmbiz.qpic.cn/mmbiz_png/live/0</PicUrl></xml>"
                )
                img_res = store.ingest_event(
                    {
                        "to_user": "gh_lib",
                        "from_user": "o_live_case",
                        "msg_type": "image",
                        "msg_id": "live-img-1",
                        "raw_body": img_xml,
                    },
                    classify_message("image", ""),
                    received_at_epoch=base_ts + 2.0,
                )
                assert img_res.pending_media_attachment_id is not None
                store.update_media_attachment_fetched(
                    img_res.pending_media_attachment_id,
                    status="ready",
                    mime_type="image/png",
                    byte_size=64,
                    storage_name="a" * 32 + ".png",
                    sha256="b" * 64,
                )
                link_xml = (
                    "<xml><MsgType>link</MsgType>"
                    "<Title>图书馆续借规则</Title>"
                    "<Description>续借注意事项</Description>"
                    "<Url>https://mp.weixin.qq.com/s/live-rule</Url></xml>"
                )
                store.ingest_event(
                    {
                        "to_user": "gh_lib",
                        "from_user": "o_live_case",
                        "msg_type": "link",
                        "msg_id": "live-link-1",
                        "raw_body": link_xml,
                    },
                    classify_message("link", ""),
                    received_at_epoch=base_ts + 3.0,
                )

                analytics = store.dashboard_librarian_analytics(include_closed=True)
                inbox_html = render_inbox(store, can_reply=True)
                html = render_librarian_workbench(
                    analytics,
                    inbox_html=inbox_html,
                    can_reply=True,
                    can_close=True,
                    can_draft_preset=True,
                )
                row = analytics["open_todo"][0]
                self.assertIn(f'data-case-history="{row["history_seq"]}"', html)
                history = format_inbox_history_payload(store.get_inbox_message_history(row["history_seq"]))
                self.assertEqual(history["case"]["case_id"], case.case_id)
                images = [item["attachment"]["url"] for item in history["items"] if item["attachment"]]
                links = [item["link_meta"] for item in history["items"] if item["link_meta"]]
                self.assertEqual(images, [f'/dashboard/media/{img_res.pending_media_attachment_id}'])
                self.assertEqual(links[0]["url"], "https://mp.weixin.qq.com/s/live-rule")
                self.assertEqual(links[0]["title"], "图书馆续借规则")

                # 2) Sticker placeholder notification gets friendly reason_label & preview.
                store.ingest_event(
                    {
                        "to_user": "gh_lib",
                        "from_user": "o_live_sticker",
                        "msg_type": "text",
                        "msg_id": "live-stk-1",
                        "content": "[收到不支持的消息类型，暂无法显示]",
                    },
                    classify_message("text", "[收到不支持的消息类型，暂无法显示]"),
                    received_at_epoch=base_ts + 4.0,
                )
                polled = store.poll_inbound_message_notifications(after_seq=0, limit=20)
                stk_items = [it for it in polled["items"] if it["message_preview"] == "表情包或微信暂不支持的消息"]
                self.assertEqual(len(stk_items), 1)
                self.assertEqual(stk_items[0]["reason_label"], "表情包/暂不支持")
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
