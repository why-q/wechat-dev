"""Unit tests for WeChat direct media download/upload/send and deploy config."""

from __future__ import annotations

import ast
import io
import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

os.environ.setdefault("WECHAT_TOKEN", "test-only-token")

import relay_receiver
from support_backend.media import MAX_IMAGE_BYTES, MediaStore, MediaValidationError


_SAMPLE_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"png-data-bytes"
_SAMPLE_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01" + b"jpeg-data-bytes"
_SAMPLE_GIF = b"GIF89a\x01\x00\x01\x00\x80\x00\x00" + b"gif-data-bytes"
_SAMPLE_WEBP = b"RIFF\x18\x00\x00\x00WEBPVP8 " + b"webp-data-bytes"
_SAMPLE_SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><rect width="10" height="10"/></svg>'


class _FakeHTTPResponse:
    def __init__(self, body: bytes, *, headers: dict[str, str] | None = None) -> None:
        self._buf = io.BytesIO(body)
        self.headers = headers or {}
        self.read_sizes: list[int] = []

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False

    def read(self, size: int = -1) -> bytes:
        self.read_sizes.append(size)
        return self._buf.read(size)


class MultipartBuilderTests(unittest.TestCase):
    def test_build_multipart_image_body_rfc7578_format_and_binary_preservation(self):
        body, content_type = relay_receiver._build_multipart_image_body(
            _SAMPLE_PNG,
            filename="screen_shot-01.png",
            mime_type="image/png",
        )
        self.assertTrue(content_type.startswith("multipart/form-data; boundary="))
        boundary = content_type.split("boundary=", 1)[1]
        self.assertLessEqual(len(boundary), 70)
        self.assertTrue(boundary.isascii())

        expected_prefix = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="media"; filename="screen_shot-01.png"\r\n'
            f"Content-Type: image/png\r\n"
            f"\r\n"
        ).encode("ascii")
        expected_suffix = f"\r\n--{boundary}--\r\n".encode("ascii")
        self.assertTrue(body.startswith(expected_prefix))
        self.assertTrue(body.endswith(expected_suffix))
        self.assertEqual(body[len(expected_prefix) : len(body) - len(expected_suffix)], _SAMPLE_PNG)

    def test_build_multipart_image_body_sanitizes_unsafe_and_non_ascii_filenames(self):
        cases = [
            ("", "image/jpeg", "reply.jpg"),
            ("   ", "image/png", "reply.png"),
            ("中文截图.gif", "image/gif", "reply.gif"),
            ("../../../etc/passwd", "image/jpeg", "passwd.jpg"),
            (r"C:\Users\admin\photo.PNG", "image/png", "photo.png"),
            ('evil"\r\nX-Inject: 1.png', "image/png", "evil_X-Inject_1.png"),
            ("..", "image/gif", "reply.gif"),
            ("wrong_ext.webp", "image/jpeg", "wrong_ext.jpg"),
        ]
        for raw_name, mime_type, expected_name in cases:
            with self.subTest(raw_name=raw_name, mime_type=mime_type):
                body, _ = relay_receiver._build_multipart_image_body(
                    _SAMPLE_JPEG if mime_type == "image/jpeg" else _SAMPLE_PNG,
                    filename=raw_name,
                    mime_type=mime_type,
                )
                header_part = body.split(b"\r\n\r\n", 1)[0].decode("ascii")
                self.assertIn(f'filename="{expected_name}"', header_part)
                self.assertNotIn("..", header_part)
                self.assertNotIn("X-Inject:", header_part)


class WeChatDirectMediaDownloadTests(unittest.TestCase):
    def setUp(self):
        self.client = relay_receiver._WeChatDirectClient()
        self.client._TRANSIENT_SEND_RETRY_DELAY_SECONDS = 0.0

    def test_download_media_succeeds_for_png_jpeg_gif_webp(self):
        samples = [
            ("png", _SAMPLE_PNG, "image/png"),
            ("jpeg", _SAMPLE_JPEG, "image/jpeg"),
            ("gif", _SAMPLE_GIF, "image/gif"),
            ("webp", _SAMPLE_WEBP, "image/webp"),
        ]
        for label, payload, ct in samples:
            with self.subTest(format=label):
                self.client.reset_cache()
                captured_requests = []

                def fake_urlopen(req, timeout=None):
                    captured_requests.append((req.full_url, timeout))
                    return _FakeHTTPResponse(payload, headers={"Content-Type": ct})

                with (
                    patch.object(relay_receiver, "_APP_ID", "wx-app"),
                    patch.object(relay_receiver, "_APP_SECRET", "wx-secret"),
                    patch.object(
                        relay_receiver,
                        "_request_json",
                        return_value={"access_token": "tok-dl-1", "expires_in": 7200},
                    ),
                    patch.object(relay_receiver, "urlopen", side_effect=fake_urlopen),
                ):
                    result = self.client.download_media(f"mid-{label}")

                self.assertEqual(result, payload)
                self.assertEqual(len(captured_requests), 1)
                self.assertIn("https://api.weixin.qq.com/cgi-bin/media/get?", captured_requests[0][0])
                self.assertIn(f"media_id=mid-{label}", captured_requests[0][0])
                self.assertIn("access_token=tok-dl-1", captured_requests[0][0])
                self.assertEqual(captured_requests[0][1], 15)

    def test_download_media_refreshes_token_on_40001_json_error(self):
        token_responses = iter([
            {"access_token": "stale-token-secret", "expires_in": 7200},
            {"access_token": "fresh-token-secret", "expires_in": 7200},
        ])
        media_responses = iter([
            _FakeHTTPResponse(
                json.dumps({"errcode": 40001, "errmsg": "invalid credential"}).encode("utf-8"),
                headers={"Content-Type": "text/plain"},
            ),
            _FakeHTTPResponse(_SAMPLE_PNG, headers={"Content-Type": "image/png"}),
        ])
        seen_urls: list[str] = []

        def fake_urlopen(req, timeout=None):
            seen_urls.append(req.full_url)
            return next(media_responses)

        with (
            patch.object(relay_receiver, "_APP_ID", "wx-app"),
            patch.object(relay_receiver, "_APP_SECRET", "wx-secret"),
            patch.object(relay_receiver, "_request_json", side_effect=lambda *_a, **_kw: next(token_responses)),
            patch.object(relay_receiver, "urlopen", side_effect=fake_urlopen),
        ):
            data = self.client.download_media("media-retry-1")

        self.assertEqual(data, _SAMPLE_PNG)
        self.assertEqual(len(seen_urls), 2)
        self.assertIn("access_token=stale-token-secret", seen_urls[0])
        self.assertIn("access_token=fresh-token-secret", seen_urls[1])

    def test_download_media_falls_back_to_allowed_mmbiz_pic_url_on_json_error(self):
        pic_url = "https://mmbiz.qpic.cn/mmbiz_png/abc123/0?wx_fmt=png"
        opened_pic_requests = []

        class FakeOpener:
            def open(self, req, timeout=None):
                opened_pic_requests.append((req.full_url, dict(req.header_items()), timeout))
                return _FakeHTTPResponse(_SAMPLE_JPEG, headers={"Content-Type": "image/jpeg"})

        with (
            patch.object(relay_receiver, "_APP_ID", "wx-app"),
            patch.object(relay_receiver, "_APP_SECRET", "wx-secret"),
            patch.object(
                relay_receiver,
                "_request_json",
                return_value={"access_token": "tok-1", "expires_in": 7200},
            ),
            patch.object(
                relay_receiver,
                "urlopen",
                return_value=_FakeHTTPResponse(
                    json.dumps({"errcode": 40007, "errmsg": "invalid media_id"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                ),
            ),
            patch.object(
                relay_receiver,
                "build_ssrf_safe_opener",
                return_value=FakeOpener(),
            ) as opener_builder,
        ):
            data = self.client.download_media("expired-media-id", pic_url=pic_url)

        self.assertEqual(data, _SAMPLE_JPEG)
        opener_builder.assert_called_once_with(allow_private=False)
        self.assertEqual(len(opened_pic_requests), 1)
        self.assertEqual(opened_pic_requests[0][0], pic_url)
        self.assertEqual(opened_pic_requests[0][1].get("User-agent"), "WeChatRelay/1.0")
        self.assertEqual(opened_pic_requests[0][2], 10)

    def test_pic_url_retries_once_without_repeating_media_get(self):
        pic_url = "https://mmbiz.qpic.cn/mmbiz_png/retry/0"
        rejected = _FakeHTTPResponse(b'{"errcode":40007}')
        with (
            patch.object(self.client, "_get_access_token", return_value="test-token"),
            patch.object(relay_receiver, "urlopen", return_value=rejected) as media_open,
            patch.object(relay_receiver, "build_ssrf_safe_opener") as opener_builder,
        ):
            pic_open = opener_builder.return_value.open
            pic_open.side_effect = [URLError(TimeoutError()), _FakeHTTPResponse(_SAMPLE_PNG)]
            self.assertEqual(self.client.download_media("expired-media-id", pic_url), _SAMPLE_PNG)

        media_open.assert_called_once()
        self.assertEqual([call.args[0].full_url for call in pic_open.call_args_list], [pic_url, pic_url])
        opener_builder.assert_called_once_with(allow_private=False)

    def test_pic_url_shares_retry_budget_with_media_get(self):
        rejected = _FakeHTTPResponse(b'{"errcode":40007}')
        with (
            patch.object(self.client, "_get_access_token", return_value="test-token"),
            patch.object(relay_receiver, "urlopen", side_effect=[ConnectionResetError(), rejected]) as media_open,
            patch.object(relay_receiver, "build_ssrf_safe_opener") as opener_builder,
        ):
            pic_open = opener_builder.return_value.open
            pic_open.side_effect = [TimeoutError(), _FakeHTTPResponse(_SAMPLE_PNG)]
            with self.assertRaisesRegex(relay_receiver.WeChatTransportError, "^pic_url_TimeoutError$"):
                self.client.download_media("expired-media-id", "https://mmbiz.qpic.cn/mmbiz_png/retry/0")

        self.assertEqual(media_open.call_count, 2)
        pic_open.assert_called_once()

    def test_pic_url_retry_is_bounded_and_keeps_validation(self):
        pic_url = "https://mmbiz.qpic.cn/mmbiz_png/retry/0"
        cases = (
            ([HTTPError(pic_url, 404, "missing", None, None)], "HTTPError", 1),
            ([TimeoutError(), TimeoutError()], "TimeoutError", 2),
            ([TimeoutError(), _FakeHTTPResponse(_SAMPLE_SVG)], "unsupported_image_format", 2),
        )
        for responses, error, count in cases:
            with self.subTest(error=error), patch.object(relay_receiver, "build_ssrf_safe_opener") as opener_builder:
                pic_open = opener_builder.return_value.open
                pic_open.side_effect = [*responses, _FakeHTTPResponse(_SAMPLE_PNG)]
                with self.assertRaisesRegex(relay_receiver.WeChatTransportError, f"^pic_url_{error}$"):
                    self.client.download_media("", pic_url)
                self.assertEqual(pic_open.call_count, count)

    def test_download_media_rejects_disallowed_pic_url_domain_without_fetching(self):
        evil_url = "https://evil.example.com/secret-pic.png?token=xyz"
        with patch.object(relay_receiver, "build_ssrf_safe_opener") as opener_builder:
            with self.assertRaises(relay_receiver.WeChatTransportError) as direct_ctx:
                self.client._download_wechat_pic_url(evil_url)
            self.assertEqual(str(direct_ctx.exception), "disallowed_pic_url")
            self.assertNotIn("evil.example.com", str(direct_ctx.exception))

            with self.assertRaises(relay_receiver.WeChatTransportError) as fallback_ctx:
                self.client.download_media("", pic_url=evil_url)
            self.assertEqual(str(fallback_ctx.exception), "disallowed_pic_url")

        opener_builder.assert_not_called()

    def test_download_media_rejects_oversized_and_non_image_payloads_without_leaking_secrets(self):
        secret_token = "super-secret-access-token-999"
        oversized_png = _SAMPLE_PNG + (b"A" * MAX_IMAGE_BYTES)

        with (
            patch.object(relay_receiver, "_APP_ID", "wx-app"),
            patch.object(relay_receiver, "_APP_SECRET", "wx-secret"),
            patch.object(
                relay_receiver,
                "_request_json",
                return_value={"access_token": secret_token, "expires_in": 7200},
            ),
        ):
            with patch.object(
                relay_receiver,
                "urlopen",
                return_value=_FakeHTTPResponse(oversized_png, headers={"Content-Type": "image/png"}),
            ):
                with self.assertRaises(relay_receiver.WeChatTransportError) as oversized_ctx:
                    self.client.download_media("media-big")
                self.assertEqual(str(oversized_ctx.exception), "media_get_image_too_large")
                self.assertNotIn(secret_token, str(oversized_ctx.exception))

            with patch.object(
                relay_receiver,
                "urlopen",
                return_value=_FakeHTTPResponse(b"<html>not an image</html>", headers={"Content-Type": "text/html"}),
            ):
                with self.assertRaises(relay_receiver.WeChatTransportError) as non_img_ctx:
                    self.client.download_media("media-html")
                self.assertEqual(str(non_img_ctx.exception), "media_get_unsupported_image_format")
                self.assertNotIn(secret_token, str(non_img_ctx.exception))

        # Also verify oversized & non-image rejection on PicUrl path with bounded read.
        pic_url = "https://mmbiz.qpic.cn/mmbiz_png/oversized/0"
        big_resp = _FakeHTTPResponse(b"\x89PNG\r\n\x1a\n" + b"Z" * 2048)

        class FakeOpener:
            def __init__(self, resp):
                self._resp = resp

            def open(self, req, timeout=None):
                return self._resp

        with patch.object(relay_receiver, "build_ssrf_safe_opener", return_value=FakeOpener(big_resp)):
            with self.assertRaises(relay_receiver.WeChatTransportError) as pic_big_ctx:
                self.client._download_wechat_pic_url(pic_url, max_bytes=128)
            self.assertEqual(str(pic_big_ctx.exception), "pic_url_image_too_large")
            self.assertEqual(big_resp.read_sizes, [129])
            self.assertNotIn("mmbiz.qpic.cn", str(pic_big_ctx.exception))

        svg_resp = _FakeHTTPResponse(_SAMPLE_SVG)
        with patch.object(relay_receiver, "build_ssrf_safe_opener", return_value=FakeOpener(svg_resp)):
            with self.assertRaises(relay_receiver.WeChatTransportError) as pic_svg_ctx:
                self.client._download_wechat_pic_url(pic_url)
            self.assertEqual(str(pic_svg_ctx.exception), "pic_url_unsupported_image_format")


class WeChatDirectMediaUploadAndSendTests(unittest.TestCase):
    def setUp(self):
        self.client = relay_receiver._WeChatDirectClient()
        self.client._TRANSIENT_SEND_RETRY_DELAY_SECONDS = 0.0

    def test_upload_image_media_success_when_errcode_omitted(self):
        captured: list[tuple[str, bytes, dict[str, str], float | None]] = []

        def fake_urlopen(req, timeout=None):
            captured.append((req.full_url, req.data, dict(req.header_items()), timeout))
            return _FakeHTTPResponse(
                json.dumps(
                    {
                        "type": "image",
                        "media_id": "WX_MEDIA_ID_001",
                        "created_at": 1765000000,
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )

        with (
            patch.object(relay_receiver, "_APP_ID", "wx-app"),
            patch.object(relay_receiver, "_APP_SECRET", "wx-secret"),
            patch.object(
                relay_receiver,
                "_request_json",
                return_value={"access_token": "tok-up-1", "expires_in": 7200},
            ),
            patch.object(relay_receiver, "urlopen", side_effect=fake_urlopen),
        ):
            res = self.client.upload_image_media(_SAMPLE_PNG, filename="楼层平面图.png")

        self.assertTrue(res["ok"])
        self.assertEqual(res["media_id"], "WX_MEDIA_ID_001")
        self.assertEqual(res["errcode"], 0)
        self.assertIsInstance(res["duration_ms"], int)
        self.assertEqual(len(captured), 1)
        url, body, headers, timeout = captured[0]
        self.assertIn("https://api.weixin.qq.com/cgi-bin/media/upload?", url)
        self.assertIn("access_token=tok-up-1", url)
        self.assertIn("type=image", url)
        self.assertEqual(timeout, 15)
        self.assertTrue(headers["Content-type"].startswith("multipart/form-data; boundary="))
        self.assertEqual(headers["Accept"], "application/json")
        self.assertIn(b'filename="reply.png"', body)
        self.assertIn(b"Content-Type: image/png", body)
        self.assertIn(_SAMPLE_PNG, body)

    def test_upload_image_media_retries_on_42001_token_expired_and_transient_error(self):
        token_responses = iter([
            {"access_token": "tok-old", "expires_in": 7200},
            {"access_token": "tok-new", "expires_in": 7200},
        ])
        upload_responses = iter([
            _FakeHTTPResponse(json.dumps({"errcode": 42001, "errmsg": "access_token expired"}).encode("utf-8")),
            _FakeHTTPResponse(json.dumps({"type": "image", "media_id": "WX_MEDIA_RETRY_OK"}).encode("utf-8")),
        ])
        seen_urls: list[str] = []

        def fake_urlopen(req, timeout=None):
            seen_urls.append(req.full_url)
            return next(upload_responses)

        with (
            patch.object(relay_receiver, "_APP_ID", "wx-app"),
            patch.object(relay_receiver, "_APP_SECRET", "wx-secret"),
            patch.object(relay_receiver, "_request_json", side_effect=lambda *_a, **_kw: next(token_responses)),
            patch.object(relay_receiver, "urlopen", side_effect=fake_urlopen),
        ):
            res = self.client.upload_image_media(_SAMPLE_JPEG, filename="photo.jpg")

        self.assertTrue(res["ok"])
        self.assertEqual(res["media_id"], "WX_MEDIA_RETRY_OK")
        self.assertEqual(res["errcode"], 0)
        self.assertEqual(len(seen_urls), 2)
        self.assertIn("access_token=tok-old", seen_urls[0])
        self.assertIn("access_token=tok-new", seen_urls[1])

        # Also verify transient network error retry on attempt 0.
        self.client.reset_cache()
        attempts = {"n": 0}

        def flaky_urlopen(req, timeout=None):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise URLError("temporary reset")
            return _FakeHTTPResponse(json.dumps({"type": "image", "media_id": "WX_FLAKY_OK"}).encode("utf-8"))

        with (
            patch.object(relay_receiver, "_APP_ID", "wx-app"),
            patch.object(relay_receiver, "_APP_SECRET", "wx-secret"),
            patch.object(
                relay_receiver,
                "_request_json",
                return_value={"access_token": "tok-flaky", "expires_in": 7200},
            ),
            patch.object(relay_receiver, "urlopen", side_effect=flaky_urlopen),
        ):
            flaky_res = self.client.upload_image_media(_SAMPLE_GIF, filename="anim.gif")
        self.assertTrue(flaky_res["ok"])
        self.assertEqual(flaky_res["media_id"], "WX_FLAKY_OK")
        self.assertEqual(attempts["n"], 2)

    def test_upload_image_media_rejects_webp_and_svg_before_network(self):
        with patch.object(relay_receiver, "urlopen") as urlopen_mock:
            with self.assertRaises(MediaValidationError) as webp_ctx:
                self.client.upload_image_media(_SAMPLE_WEBP, filename="img.webp")
            self.assertEqual(str(webp_ctx.exception), "unsupported_wechat_outbound_format")

            with self.assertRaises(MediaValidationError) as svg_ctx:
                self.client.upload_image_media(_SAMPLE_SVG, filename="vector.svg")
            self.assertEqual(str(svg_ctx.exception), "unsupported_image_format")

        urlopen_mock.assert_not_called()

    def test_upload_image_media_propagates_wechat_api_errcode(self):
        with (
            patch.object(relay_receiver, "_APP_ID", "wx-app"),
            patch.object(relay_receiver, "_APP_SECRET", "wx-secret"),
            patch.object(
                relay_receiver,
                "_request_json",
                return_value={"access_token": "tok-err", "expires_in": 7200},
            ),
            patch.object(
                relay_receiver,
                "urlopen",
                return_value=_FakeHTTPResponse(
                    json.dumps({"errcode": 45001, "errmsg": "multimedia file size out of limit"}).encode("utf-8")
                ),
            ),
        ):
            res = self.client.upload_image_media(_SAMPLE_PNG)

        self.assertFalse(res["ok"])
        self.assertEqual(res["media_id"], "")
        self.assertEqual(res["errcode"], 45001)
        self.assertEqual(res["errmsg"], "wechat_api_rejected")

    def test_send_image_end_to_end_upload_and_custom_send(self):
        custom_calls: list[tuple[str, dict[str, object] | None]] = []
        send_stages: list[str] = []

        def fake_request_json(url, payload=None):
            custom_calls.append((url, payload))
            if "/cgi-bin/token?" in url:
                return {"access_token": "tok-send-img", "expires_in": 7200}
            send_stages.append("custom_send")
            return {"errcode": 0, "errmsg": "ok"}

        with (
            patch.object(relay_receiver, "_APP_ID", "wx-app"),
            patch.object(relay_receiver, "_APP_SECRET", "wx-secret"),
            patch.object(relay_receiver, "_request_json", side_effect=fake_request_json),
            patch.object(
                relay_receiver,
                "urlopen",
                side_effect=lambda *args, **kwargs: (
                    send_stages.append("upload")
                    or _FakeHTTPResponse(
                        json.dumps({"type": "image", "media_id": "WX_IMG_MID_42"}).encode("utf-8")
                    )
                ),
            ),
        ):
            res = self.client.send_image(
                "o_reader_123",
                _SAMPLE_PNG,
                filename="map.png",
                before_send=lambda: send_stages.append("before_send") or True,
            )

        self.assertTrue(res["ok"])
        self.assertEqual(res["errcode"], 0)
        self.assertEqual(res["errmsg"], "")
        self.assertEqual(res["mode"], "direct_https")
        self.assertEqual(res["wechat_media_id"], "WX_IMG_MID_42")
        self.assertIsInstance(res["duration_ms"], int)

        self.assertEqual(len(custom_calls), 2)
        self.assertEqual(send_stages, ["upload", "before_send", "custom_send"])
        send_url, send_payload = custom_calls[1]
        self.assertIn("https://api.weixin.qq.com/cgi-bin/message/custom/send?", send_url)
        self.assertEqual(
            send_payload,
            {
                "touser": "o_reader_123",
                "msgtype": "image",
                "image": {"media_id": "WX_IMG_MID_42"},
            },
        )

    def test_send_image_before_send_false_skips_custom_send(self):
        with (
            patch.object(
                self.client,
                "upload_image_media",
                return_value={"ok": True, "media_id": "WX_IMG_MID_43"},
            ),
            patch.object(self.client, "_send_custom_message") as send_mock,
        ):
            res = self.client.send_image("o_reader_123", _SAMPLE_PNG, before_send=lambda: False)

        self.assertFalse(res["ok"])
        self.assertEqual(res["errmsg"], "stale_reply_context")
        send_mock.assert_not_called()

    def test_send_image_short_circuits_on_upload_failure(self):
        before_send_calls: list[bool] = []
        with (
            patch.object(
                self.client,
                "upload_image_media",
                return_value={
                    "ok": False,
                    "media_id": "",
                    "errcode": 40004,
                    "errmsg": "invalid media type",
                    "duration_ms": 23,
                },
            ),
            patch.object(relay_receiver, "_request_json") as req_json_mock,
        ):
            res = self.client.send_image(
                "o_reader_123",
                _SAMPLE_PNG,
                before_send=lambda: before_send_calls.append(True) or True,
            )

        self.assertEqual(before_send_calls, [])
        self.assertEqual(
            res,
            {
                "ok": False,
                "errcode": 40004,
                "errmsg": "wechat_api_rejected",
                "duration_ms": 23,
                "mode": "direct_https",
                "wechat_media_id": "",
            },
        )
        req_json_mock.assert_not_called()

    def test_send_image_handles_custom_send_failure(self):
        def fake_request_json(url, payload=None):
            if "/cgi-bin/token?" in url:
                return {"access_token": "tok-send-fail", "expires_in": 7200}
            return {"errcode": 45015, "errmsg": "response out of time limit"}

        with (
            patch.object(relay_receiver, "_APP_ID", "wx-app"),
            patch.object(relay_receiver, "_APP_SECRET", "wx-secret"),
            patch.object(relay_receiver, "_request_json", side_effect=fake_request_json),
            patch.object(
                relay_receiver,
                "urlopen",
                return_value=_FakeHTTPResponse(
                    json.dumps({"type": "image", "media_id": "WX_IMG_MID_99"}).encode("utf-8")
                ),
            ),
        ):
            res = self.client.send_image("o_reader_123", _SAMPLE_JPEG, filename="reply.jpg")

        self.assertFalse(res["ok"])
        self.assertEqual(res["errcode"], 45015)
        self.assertEqual(res["errmsg"], "wechat_api_rejected")
        self.assertEqual(res["mode"], "direct_https")
        self.assertEqual(res["wechat_media_id"], "WX_IMG_MID_99")


class StartupWiringAndDeployConfigTests(unittest.TestCase):
    def test_scheduler_defaults_and_explicit_environment_overrides(self):
        keys = ("SUPPORT_MERGE_ENABLED", "SUPPORT_IMMEDIATE_MAX_PREEMPTS")
        scheduler_keys = (*keys, "SUPPORT_QUIET_SECONDS", "SUPPORT_MAX_WAIT_SECONDS")
        env = {key: value for key, value in os.environ.items() if key not in scheduler_keys}
        script = """
import json
from pathlib import Path
import relay_receiver as relay

kwargs = relay._build_support_store_kwargs(max_wait_seconds=relay._SUPPORT_MAX_WAIT_SECONDS, media_store=None)
with relay.SupportStore(Path(":memory:"), **kwargs) as store:
    print(json.dumps([store.merge_enabled, store.max_preempts, store.defer_case_routing_to_triage]))
"""
        for overrides, expected in (({}, [False, None, True]), (dict(zip(keys, ("true", "0"))), [True, 0, True])):
            with self.subTest(overrides=overrides):
                result = subprocess.run(
                    [sys.executable, "-c", script], cwd=Path(relay_receiver.__file__).resolve().parent,
                    env={**env, **overrides}, capture_output=True, text=True, check=True, timeout=10,
                )
                self.assertEqual(json.loads(result.stdout), expected)

    def test_resolve_media_dir_and_adaptive_kwargs_helpers(self):
        db_path = Path("/tmp/example-relay/library-support.db")
        with patch.object(relay_receiver, "_SUPPORT_MEDIA_DIR_RAW", ""):
            self.assertEqual(relay_receiver._resolve_media_dir(db_path), Path("/tmp/example-relay/media"))
        with patch.object(relay_receiver, "_SUPPORT_MEDIA_DIR_RAW", "/var/lib/custom-media"):
            self.assertEqual(relay_receiver._resolve_media_dir(db_path), Path("/var/lib/custom-media"))

        media_store = MediaStore(Path("/tmp/example-relay/media"))

        class LegacyStore:
            def __init__(self, db_path, *, quiet_seconds, max_wait_seconds, merge_enabled, max_preempts, defer_case_routing_to_triage):
                pass

        class MultimodalStore:
            def __init__(
                self,
                db_path,
                *,
                quiet_seconds,
                max_wait_seconds,
                merge_enabled,
                max_preempts,
                defer_case_routing_to_triage,
                context_media_window_seconds=180.0,
                media_store=None,
            ):
                pass

        legacy_store_kw = relay_receiver._build_support_store_kwargs(
            max_wait_seconds=10.0,
            media_store=media_store,
            store_cls=LegacyStore,
        )
        self.assertNotIn("context_media_window_seconds", legacy_store_kw)
        self.assertNotIn("media_store", legacy_store_kw)

        with patch.object(relay_receiver, "_SUPPORT_CONTEXT_MEDIA_WINDOW_SECONDS", 240.0):
            mm_store_kw = relay_receiver._build_support_store_kwargs(
                max_wait_seconds=10.0,
                media_store=media_store,
                store_cls=MultimodalStore,
            )
        self.assertEqual(mm_store_kw["context_media_window_seconds"], 240.0)
        self.assertIs(mm_store_kw["media_store"], media_store)

        class LegacyPipeline:
            def __init__(
                self,
                store,
                *,
                send_text_fn=None,
                auto_reply_enabled=False,
                auto_reply_allowlist=None,
                gray_enroll_keyword="",
                triage_fn=None,
                on_purge=None,
                max_concurrent_triage=4,
                log_retention_seconds=604800.0,
                log_debug_retention_seconds=259200.0,
                log_max_rows=50000,
            ):
                pass

        class MultimodalPipeline(LegacyPipeline):
            def __init__(
                self,
                store,
                *,
                fetch_media_fn=None,
                send_image_fn=None,
                **kwargs,
            ):
                super().__init__(store, **kwargs)

        legacy_pipe_kw = relay_receiver._build_support_pipeline_kwargs(
            triage_fn=None,
            on_purge=None,
            pipeline_cls=LegacyPipeline,
        )
        self.assertNotIn("fetch_media_fn", legacy_pipe_kw)
        self.assertNotIn("send_image_fn", legacy_pipe_kw)

        mm_pipe_kw = relay_receiver._build_support_pipeline_kwargs(
            triage_fn=None,
            on_purge=None,
            pipeline_cls=MultimodalPipeline,
        )
        self.assertEqual(mm_pipe_kw["fetch_media_fn"], relay_receiver._DIRECT_CLIENT.download_media)
        self.assertEqual(mm_pipe_kw["send_image_fn"], relay_receiver._DIRECT_CLIENT.send_image)

    def test_nginx_config_has_52m_librarian_upload_prefixes_and_keeps_dashboard_128k(self):
        conf_path = Path(__file__).resolve().parents[1] / "deploy" / "nginx-wechat-dev-test.conf"
        text = conf_path.read_text(encoding="utf-8")

        def extract_block(location_header: str) -> str:
            pattern = re.compile(
                re.escape(location_header) + r"\s*\{(?P<body>(?:[^{}]|\{[^{}]*\})*)\}",
                re.DOTALL,
            )
            match = pattern.search(text)
            self.assertIsNotNone(match, msg=f"Missing nginx block: {location_header}")
            assert match is not None
            return match.group("body")

        cases_block = extract_block("location ^~ /dashboard/librarian/cases/")
        inbox_block = extract_block("location ^~ /dashboard/librarian/inbox/")
        dashboard_block = extract_block("location ^~ /dashboard/")
        upload_blocks = (
            extract_block("location = /dashboard/admin/history/restore"),
            extract_block("location = /dashboard/admin/rag/upload"),
            cases_block,
            inbox_block,
            extract_block("location = /dashboard/staff-feedback/submit"),
        )
        self.assertIn('limit_conn_zone $wechat_upload_key zone=wechat_uploads:1m;', text)
        self.assertIn('~^(GET|HEAD):0?:$ "";', text)
        for block in upload_blocks:
            self.assertIn("limit_conn wechat_uploads 4;", block)
            self.assertIn("limit_conn_status 429;", block)
        self.assertIn("limit_conn wechat_feedback 2;", upload_blocks[-1])

        for name, block in (("cases", cases_block), ("inbox", inbox_block)):
            with self.subTest(block=name):
                self.assertIn("client_max_body_size 52m;", block)
                self.assertIn("proxy_read_timeout 60s;", block)
                self.assertIn("proxy_send_timeout 60s;", block)
                self.assertIn("return 308 https://wechat-dev.997881.xyz$request_uri;", block)
                self.assertIn("proxy_pass http://127.0.0.1:8090;", block)
                self.assertIn("proxy_set_header Host $host;", block)
                self.assertIn("proxy_set_header X-Forwarded-Proto $scheme;", block)
                self.assertIn("proxy_set_header X-Forwarded-For $remote_addr;", block)

        self.assertIn("client_max_body_size 128k;", dashboard_block)
        self.assertNotIn("limit_conn wechat_uploads", dashboard_block)
        self.assertLess(
            text.index("location ^~ /dashboard/librarian/cases/"),
            text.index("location ^~ /dashboard/ {"),
        )
        self.assertLess(
            text.index("location ^~ /dashboard/librarian/inbox/"),
            text.index("location ^~ /dashboard/ {"),
        )

    def test_nginx_config_overrides_all_oversized_dashboard_post_routes(self):
        repo_root = Path(__file__).resolve().parents[1]
        conf_text = (repo_root / "deploy" / "nginx-wechat-dev-test.conf").read_text(encoding="utf-8")
        dash_text = (repo_root / "support_backend" / "dashboard.py").read_text(encoding="utf-8")

        def parse_nginx_size(raw: str) -> int:
            m = re.fullmatch(r"(\d+)([kmg]?)", raw.strip().lower())
            self.assertIsNotNone(m, msg=f"Invalid nginx size: {raw}")
            assert m is not None
            unit = {"": 1, "k": 1024, "m": 1024 * 1024, "g": 1024 * 1024 * 1024}[m.group(2)]
            return int(m.group(1)) * unit

        location_blocks: list[tuple[str, str, str, int, int]] = []
        block_re = re.compile(
            r"location\s+(=|\^~)\s+(\S+)\s*\{((?:[^{}]|\{[^{}]*\})*)\}",
            re.DOTALL,
        )
        for m in block_re.finditer(conf_text):
            mod, path, body = m.group(1), m.group(2), m.group(3)
            size_m = re.search(r"client_max_body_size\s+([^;\s]+)\s*;", body)
            size_bytes = parse_nginx_size(size_m.group(1)) if size_m else 1024 * 1024
            location_blocks.append((mod, path, body, size_bytes, m.start()))

        fallback_blocks = [b for b in location_blocks if b[0] == "^~" and b[1] == "/dashboard/"]
        self.assertEqual(len(fallback_blocks), 1)
        fallback_pos = fallback_blocks[0][4]
        fallback_cap = fallback_blocks[0][3]
        self.assertEqual(fallback_cap, 128 * 1024)

        tree = ast.parse(dash_text)
        constants: dict[str, int] = {}

        def eval_int(node: ast.AST) -> int | None:
            if isinstance(node, ast.Constant) and isinstance(node.value, int):
                return int(node.value)
            if isinstance(node, ast.Name):
                return constants.get(node.id)
            if isinstance(node, ast.BinOp):
                left = eval_int(node.left)
                right = eval_int(node.right)
                if left is None or right is None:
                    return None
                if isinstance(node.op, ast.Mult):
                    return left * right
                if isinstance(node.op, ast.Add):
                    return left + right
                if isinstance(node.op, ast.Sub):
                    return left - right
            return None

        for stmt in tree.body:
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                val = eval_int(stmt.value)
                if val is not None:
                    constants[stmt.targets[0].id] = val

        expected_rag_caps = {
            "/dashboard/admin/rag/upload": 4 * 1024 * 1024,
            "/dashboard/admin/rag/staged/edit": 2 * 1024 * 1024,
            "/dashboard/admin/rag/corpus/edit": 2 * 1024 * 1024,
            "/dashboard/admin/rag/presets/edit": 256 * 1024,
            "/dashboard/admin/rag/templates/edit": 256 * 1024,
            "/dashboard/admin/rag/filters/edit": 256 * 1024,
            "/dashboard/admin/rag/filters/test": 256 * 1024,
            "/dashboard/admin/rag/prompts/edit": 256 * 1024,
            "/dashboard/admin/rag/policies/edit": 256 * 1024,
        }
        discovered_oversized: dict[str, int] = {}

        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            route_path: str | None = None
            for dec in node.decorator_list:
                if (
                    isinstance(dec, ast.Call)
                    and isinstance(dec.func, ast.Attribute)
                    and isinstance(dec.func.value, ast.Name)
                    and dec.func.value.id == "router"
                    and dec.func.attr == "post"
                    and dec.args
                    and isinstance(dec.args[0], ast.Constant)
                    and isinstance(dec.args[0].value, str)
                ):
                    route_path = dec.args[0].value
                    break
            if not route_path or not route_path.startswith("/dashboard/"):
                continue

            max_cap = 0
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name):
                    fn = sub.func.id
                    if fn in {"_read_form", "_read_form_multidict", "_read_multipart_uploads"}:
                        default_name = {
                            "_read_form": "_MAX_FORM_BYTES",
                            "_read_form_multidict": "_MAX_RICH_FORM_BYTES",
                            "_read_multipart_uploads": "_MAX_UPLOAD_REQUEST_BYTES",
                        }[fn]
                        cap = constants[default_name]
                        for kw in sub.keywords:
                            if kw.arg == "max_bytes":
                                evaluated = eval_int(kw.value)
                                if evaluated is not None:
                                    cap = evaluated
                        max_cap = max(max_cap, cap)
                    elif fn == "_parse_librarian_reply_submission":
                        max_cap = max(max_cap, constants["_MAX_REPLY_MULTIPART_BYTES"])
                elif (
                    isinstance(sub, ast.Compare)
                    and isinstance(sub.left, ast.BinOp)
                    and isinstance(sub.left.op, ast.Add)
                    and len(sub.ops) == 1
                    and isinstance(sub.ops[0], ast.Gt)
                    and len(sub.comparators) == 1
                ):
                    evaluated = eval_int(sub.comparators[0])
                    if evaluated is not None:
                        max_cap = max(max_cap, evaluated)

            if max_cap > fallback_cap:
                discovered_oversized[route_path] = max_cap

        for route_path, expected_cap in expected_rag_caps.items():
            self.assertEqual(
                discovered_oversized.get(route_path),
                expected_cap,
                msg=f"Unexpected backend cap for {route_path}",
            )

        for route_path, backend_cap in sorted(discovered_oversized.items()):
            with self.subTest(route=route_path, backend_cap=backend_cap):
                exact_matches = [b for b in location_blocks if b[0] == "=" and b[1] == route_path]
                if exact_matches:
                    matched = exact_matches[0]
                else:
                    prefix_matches = [
                        b
                        for b in location_blocks
                        if b[0] == "^~"
                        and b[1] != "/dashboard/"
                        and route_path.startswith(b[1])
                    ]
                    self.assertTrue(
                        prefix_matches,
                        msg=f"No nginx location override before /dashboard/ for {route_path} ({backend_cap} B)",
                    )
                    matched = max(prefix_matches, key=lambda b: len(b[1]))

                self.assertLess(matched[4], fallback_pos, msg=f"Nginx block for {route_path} must precede /dashboard/")
                self.assertGreaterEqual(
                    matched[3],
                    backend_cap,
                    msg=f"Nginx client_max_body_size ({matched[3]}) < backend cap ({backend_cap}) for {route_path}",
                )
                self.assertIn("return 308 https://wechat-dev.997881.xyz$request_uri;", matched[2])
                self.assertIn("proxy_pass http://127.0.0.1:8090;", matched[2])
                self.assertIn("proxy_set_header Host $host;", matched[2])
                self.assertIn("proxy_set_header X-Forwarded-Proto $scheme;", matched[2])
                self.assertIn("proxy_set_header X-Forwarded-For $remote_addr;", matched[2])

    def test_env_example_documents_multimodal_media_settings(self):
        env_path = Path(__file__).resolve().parents[1] / "deploy" / "wechat-relay.env.example"
        text = env_path.read_text(encoding="utf-8")
        self.assertIn("SUPPORT_CONTEXT_MEDIA_WINDOW_SECONDS=180", text)
        self.assertIn("SUPPORT_MEDIA_DIR=/var/lib/private/wechat-relay/media", text)


if __name__ == "__main__":
    unittest.main()
