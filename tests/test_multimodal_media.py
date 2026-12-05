"""Unit tests for multimodal media parsing, local 0600 storage, and sticker filtering."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import tempfile
import unittest

from support_backend.filters import classify_message, is_wechat_unsupported_placeholder
from support_backend.media import (
    MediaStore,
    MediaValidationError,
    detect_image_mime,
    extract_image_metadata,
    extract_link_metadata,
    format_link_context_text,
    is_allowed_wechat_pic_url,
    parse_link_metadata_json,
    sanitize_http_url,
    serialize_link_metadata,
)

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 32
GIF_BYTES = b"GIF89a" + b"\x00" * 32
WEBP_BYTES = b"RIFF\x24\x00\x00\x00WEBP" + b"\x00" * 24


class StickerPlaceholderFilterTests(unittest.TestCase):
    def test_wechat_sticker_placeholders_classified_as_invalid(self) -> None:
        samples = [
            "[收到不支持的消息类型，暂无法显示]",
            "【收到不支持的消息类型，暂无法显示】",
            "[收到不支持的消息类型,暂无法显示]",
            "  【收到不支持的消息类型，暂无法显示。】 ",
            "[Unsupported message type]",
            "[Received an unsupported message type]",
            "【Unsupported Message】",
        ]
        for sample in samples:
            with self.subTest(sample=sample):
                self.assertTrue(is_wechat_unsupported_placeholder(sample))
                decision = classify_message("text", sample)
                self.assertEqual(decision.category, "invalid")
                self.assertEqual(decision.reason, "wechat_unsupported_placeholder")

    def test_real_question_mentioning_unsupported_is_not_filtered(self) -> None:
        text = "我给公众号发了截图显示收到不支持的消息类型，请问怎么处理？"
        self.assertFalse(is_wechat_unsupported_placeholder(text))
        decision = classify_message("text", text)
        self.assertEqual(decision.category, "question")

    def test_unicode_emoji_with_variation_selector_is_invalid(self) -> None:
        for sample in ("❤️", "❤️‍🔥", "👍🏻", "😂😂", "[微笑]"):
            with self.subTest(sample=sample):
                decision = classify_message("text", sample)
                self.assertEqual(decision.category, "invalid")


class MultimodalPayloadExtractionTests(unittest.TestCase):
    def test_extract_link_from_xml_and_json(self) -> None:
        xml_body = (
            "<xml>"
            "<ToUserName><![CDATA[gh_lib]]></ToUserName>"
            "<FromUserName><![CDATA[o_reader]]></FromUserName>"
            "<MsgType><![CDATA[link]]></MsgType>"
            "<Title><![CDATA[图书馆开放24小时阅览区]]></Title>"
            "<Description><![CDATA[东海岸校区24小时阅览区启用通知]]></Description>"
            "<Url><![CDATA[https://mp.weixin.qq.com/s/abc123]]></Url>"
            "</xml>"
        )
        meta = extract_link_metadata(msg_type="link", raw_body=xml_body)
        self.assertIsNotNone(meta)
        assert meta is not None
        self.assertEqual(meta.title, "图书馆开放24小时阅览区")
        self.assertEqual(meta.description, "东海岸校区24小时阅览区启用通知")
        self.assertEqual(meta.url, "https://mp.weixin.qq.com/s/abc123")
        ctx = format_link_context_text(meta)
        self.assertIn("图书馆开放24小时阅览区", ctx)
        self.assertIn("https://mp.weixin.qq.com/s/abc123", ctx)

        raw_json = serialize_link_metadata(meta)
        self.assertEqual(parse_link_metadata_json(raw_json), meta.to_dict())

        json_body = json.dumps(
            {
                "MsgType": "link",
                "Title": "荐购活动",
                "Description": "线上荐购指南",
                "Url": "https://mp.weixin.qq.com/s/xyz",
            }
        )
        meta2 = extract_link_metadata(msg_type="link", raw_body=json_body)
        self.assertIsNotNone(meta2)
        assert meta2 is not None
        self.assertEqual(meta2.title, "荐购活动")
        self.assertEqual(meta2.url, "https://mp.weixin.qq.com/s/xyz")

    def test_extract_link_rejects_unsafe_url_schemes(self) -> None:
        self.assertEqual(sanitize_http_url("javascript:alert(1)"), "")
        self.assertEqual(sanitize_http_url("data:text/html,hi"), "")
        self.assertEqual(sanitize_http_url("https://user:pass@example.com/a"), "")
        xml_body = (
            "<xml><MsgType>link</MsgType><Title>测试</Title>"
            "<Url>javascript:alert(1)</Url></xml>"
        )
        meta = extract_link_metadata(msg_type="link", raw_body=xml_body)
        self.assertIsNotNone(meta)
        assert meta is not None
        self.assertEqual(meta.url, "")
        self.assertEqual(meta.title, "测试")

    def test_extract_bare_url_text(self) -> None:
        meta = extract_link_metadata(msg_type="text", content="www.lib.stu.edu.cn/notice")
        self.assertIsNotNone(meta)
        assert meta is not None
        self.assertEqual(meta.url, "https://www.lib.stu.edu.cn/notice")

    def test_extract_image_metadata_from_xml_and_json(self) -> None:
        xml_body = (
            "<xml><MsgType>image</MsgType>"
            "<PicUrl>https://mmbiz.qpic.cn/mmbiz_jpg/abc/0</PicUrl>"
            "<MediaId>media_12345</MediaId></xml>"
        )
        img = extract_image_metadata(msg_type="image", raw_body=xml_body)
        self.assertIsNotNone(img)
        assert img is not None
        self.assertEqual(img.media_id, "media_12345")
        self.assertEqual(img.pic_url, "https://mmbiz.qpic.cn/mmbiz_jpg/abc/0")
        self.assertTrue(is_allowed_wechat_pic_url(img.pic_url))
        self.assertFalse(is_allowed_wechat_pic_url("https://evil.example/pic.jpg"))


class MediaStoreTests(unittest.TestCase):
    def test_detect_save_read_delete_and_permissions(self) -> None:
        self.assertEqual(detect_image_mime(PNG_BYTES), ("image/png", ".png"))
        self.assertEqual(detect_image_mime(JPEG_BYTES), ("image/jpeg", ".jpg"))
        self.assertEqual(detect_image_mime(GIF_BYTES), ("image/gif", ".gif"))
        self.assertEqual(detect_image_mime(WEBP_BYTES), ("image/webp", ".webp"))
        self.assertIsNone(detect_image_mime(b"<svg onload=alert(1)></svg>"))

        with tempfile.TemporaryDirectory() as tmp:
            store = MediaStore(Path(tmp) / "media")
            saved = store.save_bytes(PNG_BYTES)
            self.assertEqual(saved.mime_type, "image/png")
            self.assertEqual(saved.byte_size, len(PNG_BYTES))
            self.assertFalse(saved.is_gif)
            self.assertEqual(store.read_bytes(saved.storage_name), PNG_BYTES)

            # Verify 0700 dir and 0600 file permissions
            dir_mode = stat.S_IMODE(os.stat(store.root_dir).st_mode)
            file_mode = stat.S_IMODE(os.stat(store.root_dir / saved.storage_name).st_mode)
            self.assertEqual(dir_mode, 0o700)
            self.assertEqual(file_mode, 0o600)

            # Reject path traversal and bad formats
            self.assertIsNone(store.read_bytes("../secret.png"))
            with self.assertRaises(MediaValidationError):
                store.save_bytes(b"<svg>xss</svg>")
            with self.assertRaises(MediaValidationError):
                store.save_bytes(WEBP_BYTES, outbound_wechat_only=True)

            # Backup & restore roundtrip
            files = store.list_existing_files()
            self.assertEqual(files, [saved.storage_name])
            raw_map = {name: store.read_bytes(name) or b"" for name in files}
            self.assertEqual(store.clear_all_files(), 1)
            self.assertEqual(store.list_existing_files(), [])
            self.assertEqual(store.restore_files(raw_map), 1)
            self.assertEqual(store.read_bytes(saved.storage_name), PNG_BYTES)


if __name__ == "__main__":
    unittest.main()
