import asyncio
from email.message import Message
import io
import json
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPHandler, HTTPSHandler
from urllib.response import addinfourl
import app as wechat_app

if __package__:
    from tests._app_fixtures import (
        _CallbackDashboardTestsSupport,
        _TOKEN,
        _message_xml,
        _signed_query,
    )
else:
    from _app_fixtures import (
        _CallbackDashboardTestsSupport,
        _TOKEN,
        _message_xml,
        _signed_query,
    )

class CallbackDashboardTestsCloudForwarding(_CallbackDashboardTestsSupport):
    def test_cloud_callback_forwards_text_and_skips_rag_when_auto_reply_disabled(self):
        captured_requests = []

        class FakeResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self, size: int = -1):
                data = b'{"ok":true,"accepted":true,"duplicate":false,"seq":1}'
                return data if size < 0 else data[:size]

        def fake_urlopen(req, timeout=None):
            captured_requests.append((req, timeout))
            return FakeResponse()

        body = json.dumps(
            {
                "ToUserName": "official-id",
                "FromUserName": "reader-open-id",
                "CreateTime": 1792000123,
                "MsgType": "text",
                "Content": "请问图书馆几点闭馆？",
                "MsgId": 1234567890,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        with self.assertLogs("uvicorn.error", level="INFO") as captured_logs:
            with patch.object(wechat_app, "_CLOUD_PUSH_ENABLED", True), patch.object(
                wechat_app, "_TOKEN", ""
            ):
                with patch.object(wechat_app, "_AUTO_REPLY_ENABLED", False):
                    with patch.object(
                        wechat_app, "_FORWARD_URL", "https://receiver.invalid/relay/wechat"
                    ):
                        with patch.object(wechat_app, "_FORWARD_TOKEN", "relay-secret-token"):
                            with patch.object(wechat_app, "_FORWARD_TIMEOUT_SECONDS", 2.5):
                                with patch.object(wechat_app, "_forward_urlopen", side_effect=fake_urlopen):
                                    response = self.client.request(
                                        "POST",
                                        "/wechat",
                                        body=body,
                                        headers={
                                            "x-wx-source": "cloudbase",
                                            "x-wx-openid": "reader-open-id",
                                            "content-type": "application/json",
                                        },
                                    )

        self.assertEqual((response.status_code, response.text), (200, "success"))
        self.assertEqual(len(captured_requests), 1)
        req, timeout = captured_requests[0]
        self.assertEqual(req.full_url, "https://receiver.invalid/relay/wechat")
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(timeout, 2.5)
        self.assertEqual(req.get_header("Authorization"), "Bearer relay-secret-token")
        self.assertEqual(req.get_header("User-agent"), "WeChatRelay/1.0")
        forwarded = json.loads(req.data.decode("utf-8"))
        self.assertEqual(forwarded["schema_version"], 1)
        self.assertEqual(forwarded["transport"], "cloud")
        self.assertEqual(forwarded["msg_type"], "text")
        self.assertEqual(forwarded["msg_id"], "1234567890")
        self.assertEqual(forwarded["from_user"], "reader-open-id")
        self.assertEqual(forwarded["to_user"], "official-id")
        self.assertEqual(forwarded["create_time"], "1792000123")
        self.assertEqual(forwarded["content"], "请问图书馆几点闭馆？")
        self.assertEqual(
            forwarded["wx_headers"],
            {"x-wx-source": "cloudbase", "x-wx-openid": "reader-open-id"},
        )
        self.assertEqual(forwarded["raw_body"], body.decode("utf-8"))

        logged = "\n".join(captured_logs.output)
        self.assertIn("WeChat callback forward started: type=text transport=cloud", logged)
        self.assertIn("WeChat callback forward succeeded: status=200", logged)
        self.assertNotIn("relay-secret-token", logged)
        self.assertNotIn("receiver.invalid", logged)
        self.assertNotIn("reader-open-id", logged)
        self.assertNotIn("请问图书馆几点闭馆？", logged)

    def test_cloud_path_check_does_not_forward(self):
        with patch.object(wechat_app, "_CLOUD_PUSH_ENABLED", True), patch.object(
            wechat_app, "_TOKEN", ""
        ):
            with patch.object(wechat_app, "_FORWARD_URL", "https://receiver.invalid/relay/wechat"):
                with patch.object(wechat_app, "_forward_urlopen") as open_url:
                    response = self.client.request(
                        "POST",
                        "/wechat",
                        body=b'{"action":"CheckContainerPath"}',
                        headers={"x-wx-source": "cloudbase"},
                    )
        self.assertEqual((response.status_code, response.text), (200, "success"))
        open_url.assert_not_called()

    def test_forward_failure_respects_fail_open_flag(self):
        body = json.dumps(
            {
                "ToUserName": "official-id",
                "FromUserName": "reader-id",
                "MsgType": "event",
                "Event": "subscribe",
                "CreateTime": 1792000001,
            }
        ).encode("utf-8")
        with patch.object(wechat_app, "_CLOUD_PUSH_ENABLED", True), patch.object(
            wechat_app, "_TOKEN", ""
        ):
            with patch.object(wechat_app, "_FORWARD_URL", "https://receiver.invalid/relay/wechat"):
                with patch.object(wechat_app, "_FORWARD_FAIL_OPEN", True):
                    with patch.object(wechat_app, "_forward_urlopen", side_effect=TimeoutError("timed out")):
                        with self.assertLogs("uvicorn.error", level="WARNING") as captured:
                            response = self.client.request(
                                "POST",
                                "/wechat",
                                body=body,
                                headers={"x-wx-source": "cloudbase"},
                            )
                self.assertEqual((response.status_code, response.text), (200, "success"))
                self.assertIn("error_type=TimeoutError", "\n".join(captured.output))

                http_error = HTTPError(
                    "https://receiver.invalid/relay/wechat",
                    500,
                    "Internal Server Error",
                    hdrs=None,
                    fp=io.BytesIO(b""),
                )
                with patch.object(wechat_app, "_FORWARD_FAIL_OPEN", False):
                    with patch.object(wechat_app, "_forward_urlopen", side_effect=http_error):
                        strict_response = self.client.request(
                            "POST",
                            "/wechat",
                            body=body,
                            headers={"x-wx-source": "cloudbase"},
                        )
                self.assertEqual(strict_response.status_code, 502)

    def test_forward_requires_a_positive_receipt_before_acknowledging_wechat(self):
        body = b'{"FromUserName":"reader-id","MsgType":"event","Event":"subscribe"}'
        cases = (
            (b"<html>Service unavailable</html>", (502, '{"detail":"callback forward failed"}')),
            (b'{"ok":false}', (502, '{"detail":"callback forward failed"}')),
            (b'{"ok":true}', (502, '{"detail":"callback forward failed"}')),
            (b'{"ok":true,"accepted":false}', (502, '{"detail":"callback forward failed"}')),
            (b'{"ok":true,"accepted":true,"duplicate":true}', (200, "success")),
        )
        with (
            patch.object(wechat_app, "_CLOUD_PUSH_ENABLED", True),
            patch.object(wechat_app, "_TOKEN", ""),
            patch.object(wechat_app, "_FORWARD_URL", "https://receiver.invalid/relay/wechat"),
            patch.object(wechat_app, "_FORWARD_FAIL_OPEN", False),
        ):
            for receipt, expected in cases:
                with self.subTest(receipt=receipt):
                    upstream = io.BytesIO(receipt)
                    upstream.status = 200
                    with patch.object(wechat_app, "_forward_urlopen", return_value=upstream):
                        response = self.client.request(
                            "POST", "/wechat", body=body, headers={"x-wx-source": "cloudbase"}
                        )
                    self.assertEqual((response.status_code, response.text), expected)

    def test_validate_forward_url_rejects_invalid_scheme_or_credentials(self):
        with self.assertRaises(RuntimeError):
            wechat_app._validate_forward_url("ftp://example.com/relay")
        with self.assertRaises(RuntimeError):
            wechat_app._validate_forward_url("https://user:pass@example.com/relay")

    def test_forward_urls_require_https_except_for_loopback(self):
        for url in (
            "https://receiver.invalid/relay",
            "http://localhost:8000/relay",
            "http://127.0.0.2:8000/relay",
            "http://[::1]:8000/relay",
        ):
            with self.subTest(url=url):
                self.assertEqual(wechat_app._validate_forward_url(url), url)
        for url in (
            "http://receiver.invalid/relay",
            "http://localhost.receiver.invalid/relay",
            "http://192.168.1.10/relay",
            "http://[::]:8000/relay",
        ):
            with self.subTest(url=url):
                with self.assertRaisesRegex(RuntimeError, "WECHAT_FORWARD_URL.*HTTPS"):
                    wechat_app._validate_forward_url(url)

    def test_forward_callback_does_not_follow_redirects_to_http(self):
        endpoint = "https://receiver.invalid/relay"

        def redirect(request):
            headers = Message()
            headers["Location"] = "http://receiver.invalid/relay"
            response = addinfourl(io.BytesIO(), headers, request.full_url, 302)
            response.msg = "Found"
            return response

        with (
            patch.object(wechat_app, "_FORWARD_URL", endpoint),
            patch.object(HTTPSHandler, "https_open", side_effect=redirect),
            patch.object(HTTPHandler, "http_open", side_effect=AssertionError) as insecure,
        ):
            self.assertEqual(wechat_app._forward_callback({"msg_type": "text"}), (None, None))
            insecure.assert_not_called()

    def test_forward_heartbeat_requires_forward_url_and_token(self):
        async def start():
            async with wechat_app._lifespan(wechat_app.app):
                await asyncio.sleep(0)

        for url, token in (("https://receiver.invalid/relay/wechat", ""), ("", "relay-secret")):
            with (
                self.subTest(url=url, has_token=bool(token)),
                patch.object(wechat_app, "_FORWARD_URL", url),
                patch.object(wechat_app, "_FORWARD_TOKEN", token),
                patch.object(wechat_app, "_AUTO_REPLY_ENABLED", False),
                patch.object(wechat_app, "_forward_urlopen") as outbound,
            ):
                asyncio.run(start())
                outbound.assert_not_called()

    def test_forward_heartbeat_repeats_after_failure_and_drains_on_shutdown(self):
        endpoint = "https://receiver.invalid:8443/relay/wechat?private=query#fragment"
        token = "relay-secret"
        attempts = []

        async def exercise():
            loop = asyncio.get_running_loop()
            first_started = asyncio.Event()
            second_started = asyncio.Event()
            close_lifespan = asyncio.Event()
            closing = asyncio.Event()
            first_finish = threading.Event()
            second_finish = threading.Event()

            def open_request(request, *, timeout):
                if urlsplit(request.full_url).path == "/relay/wechat":
                    response = io.BytesIO(b'{"ok":true,"accepted":true}')
                    response.status = 200
                    return response
                attempts.append((
                    request.full_url, request.get_method(), request.data,
                    request.get_header("Authorization"), timeout,
                ))
                if len(attempts) == 1:
                    loop.call_soon_threadsafe(first_started.set)
                    first_finish.wait(5)
                    raise URLError(f"{endpoint} {token}")
                loop.call_soon_threadsafe(second_started.set)
                second_finish.wait(5)
                response = io.BytesIO()
                response.status = 204
                return response

            async def serve():
                async with wechat_app._lifespan(wechat_app.app):
                    await close_lifespan.wait()
                    closing.set()

            with patch.object(wechat_app, "_forward_urlopen", side_effect=open_request):
                running = asyncio.create_task(serve())
                try:
                    await asyncio.wait_for(first_started.wait(), timeout=2)
                    response = await asyncio.wait_for(self.client.async_request(
                        "POST", "/wechat", query=_signed_query(), body=_message_xml("event")
                    ), timeout=2)
                    self.assertEqual((response.status_code, response.text), (200, "success"))
                    first_finish.set()
                    await asyncio.wait_for(second_started.wait(), timeout=2)
                    close_lifespan.set()
                    await asyncio.wait_for(closing.wait(), timeout=2)
                    self.assertFalse(running.done())
                finally:
                    first_finish.set()
                    second_finish.set()
                    close_lifespan.set()
                    await asyncio.wait_for(running, timeout=2)

        with (
            patch.object(wechat_app, "_FORWARD_URL", endpoint),
            patch.object(wechat_app, "_FORWARD_TOKEN", token),
            patch.object(wechat_app, "_TOKEN", _TOKEN),
            patch.object(wechat_app, "_AUTO_REPLY_ENABLED", False),
            patch.object(wechat_app, "_FORWARD_HEARTBEAT_INTERVAL_SECONDS", 0),
            self.assertLogs("uvicorn.error", level="WARNING") as captured,
        ):
            asyncio.run(exercise())
        expected = (
            "https://receiver.invalid:8443/relay/heartbeat", "POST", b"",
            f"Bearer {token}", wechat_app._FORWARD_TIMEOUT_SECONDS,
        )
        self.assertEqual(attempts, [expected, expected])
        failures = [record.getMessage() for record in captured.records if "heartbeat" in record.getMessage()]
        self.assertEqual(failures, ["WeChat forward heartbeat failed"])

    def test_forward_heartbeat_waits_for_the_next_tick_and_stops_when_idle(self):
        async def exercise():
            loop = asyncio.get_running_loop()
            scheduled = asyncio.Event()
            delays = []
            timeout_at = asyncio.timeout_at

            def schedule(deadline):
                delays.append(deadline - loop.time())
                scheduled.set()
                return timeout_at(deadline)

            response = io.BytesIO()
            response.status = 204
            with (
                patch.object(wechat_app, "_forward_urlopen", return_value=response) as outbound,
                patch.object(asyncio, "timeout_at", side_effect=schedule),
            ):
                async with wechat_app._lifespan(wechat_app.app):
                    await asyncio.wait_for(scheduled.wait(), timeout=2)
                outbound.assert_called_once()
            self.assertEqual(len(delays), 1)
            self.assertLessEqual(delays[0], 60)
            self.assertGreater(delays[0], 58)

        with (
            patch.object(wechat_app, "_FORWARD_URL", "https://receiver.invalid/relay/wechat"),
            patch.object(wechat_app, "_FORWARD_TOKEN", "relay-secret"),
            patch.object(wechat_app, "_AUTO_REPLY_ENABLED", False),
        ):
            asyncio.run(asyncio.wait_for(exercise(), timeout=3))

    def test_forward_heartbeat_rejects_redirects_and_non_204_success(self):
        endpoint = "https://receiver.invalid/relay/heartbeat"
        token = "relay-secret"

        for status in (302, 200):
            def respond(request):
                self.assertEqual(request.full_url, endpoint)
                headers = Message()
                if status == 302:
                    headers["Location"] = "https://redirect.invalid/private"
                response = addinfourl(io.BytesIO(b"private response details"), headers, endpoint, status)
                response.msg = "private reason"
                return response

            with (
                self.subTest(status=status),
                patch.object(HTTPSHandler, "https_open", side_effect=respond) as outbound,
                self.assertLogs("uvicorn.error", level="WARNING") as captured,
            ):
                wechat_app._send_forward_heartbeat(endpoint, token)
                outbound.assert_called_once()
            self.assertEqual([record.getMessage() for record in captured.records], [
                f"WeChat forward heartbeat failed: status={status}"
            ])

if __name__ == "__main__":
    unittest.main()
