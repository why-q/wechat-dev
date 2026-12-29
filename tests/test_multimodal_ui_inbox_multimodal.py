from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from support_backend.dashboard_inbox import format_inbox_history_payload, render_inbox
from support_backend.db import SupportStore
from support_backend.filters import classify_message

if __package__:
    from tests._multimodal_ui_fixtures import (
        FORBIDDEN_LIBRARIAN_JARGON,
        FRIENDLY_PLACEHOLDER,
        RAW_WECHAT_PLACEHOLDER,
        _ButtonNestingChecker,
        _VisibleTextExtractor,
    )
else:
    from _multimodal_ui_fixtures import (
        FORBIDDEN_LIBRARIAN_JARGON,
        FRIENDLY_PLACEHOLDER,
        RAW_WECHAT_PLACEHOLDER,
        _ButtonNestingChecker,
        _VisibleTextExtractor,
    )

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

if __name__ == "__main__":
    unittest.main()
