import asyncio
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import AsyncMock, patch
from urllib.error import URLError
import app as wechat_app

if __package__:
    from tests._app_fixtures import (
        _ASGIClient,
        _CallbackDashboardTestsSupport,
        _TOKEN,
        _message_xml,
        _signed_query,
    )
else:
    from _app_fixtures import (
        _ASGIClient,
        _CallbackDashboardTestsSupport,
        _TOKEN,
        _message_xml,
        _signed_query,
    )

class CallbackDashboardTestsForwardSecurity(_CallbackDashboardTestsSupport):
    def test_cloud_expected_headers_reject_mismatches_but_allow_container_check(self):
        text_body = json.dumps(
            {
                "ToUserName": "official-id",
                "FromUserName": "reader-id",
                "MsgType": "text",
                "Content": "你好",
                "MsgId": "hdr-1",
            }
        ).encode("utf-8")
        with patch.object(wechat_app, "_CLOUD_PUSH_ENABLED", True), patch.object(wechat_app, "_TOKEN", ""):
            with patch.object(wechat_app, "_AUTO_REPLY_ENABLED", False):
                with patch.object(wechat_app, "_CLOUD_EXPECTED_SOURCE", "other"):
                    with patch.object(wechat_app, "_CLOUD_EXPECTED_ENV", "prod-env"):
                        with patch.object(wechat_app, "_CLOUD_EXPECTED_APPID", "wx-app-1"):
                            check = self.client.request(
                                "POST",
                                "/wechat",
                                body=b'{"action":"CheckContainerPath"}',
                                headers={"x-wx-source": "cloudbase"},
                            )
                            self.assertEqual((check.status_code, check.text), (200, "success"))

                            bad = self.client.request(
                                "POST",
                                "/wechat",
                                body=text_body,
                                headers={
                                    "x-wx-source": "other",
                                    "x-wx-env": "wrong-env",
                                    "x-wx-appid": "wx-app-1",
                                },
                            )
                            self.assertEqual(bad.status_code, 403)

                            good = self.client.request(
                                "POST",
                                "/wechat",
                                body=text_body,
                                headers={
                                    "x-wx-source": "other",
                                    "x-wx-env": "prod-env",
                                    "x-wx-appid": "wx-app-1",
                                },
                            )
                            self.assertEqual((good.status_code, good.text), (200, "success"))

    def test_forward_allow_test_reply_sends_only_when_enabled_and_not_duplicate(self):
        class FakeResponse:
            status = 200

            def __init__(self, payload: bytes):
                self._payload = payload

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self, size: int = -1):
                return self._payload if size < 0 else self._payload[:size]

        body = json.dumps(
            {
                "ToUserName": "official-id",
                "FromUserName": "reader-open-id",
                "MsgType": "text",
                "Content": "测试回复",
                "MsgId": "reply-1",
            },
            ensure_ascii=False,
        ).encode("utf-8")

        with patch.object(wechat_app, "_CLOUD_PUSH_ENABLED", True), patch.object(
            wechat_app, "_TOKEN", ""
        ):
            with patch.object(wechat_app, "_AUTO_REPLY_ENABLED", False):
                with patch.object(
                    wechat_app, "_FORWARD_URL", "https://receiver.invalid/relay/wechat"
                ):
                    with patch.object(wechat_app, "_FORWARD_ALLOW_TEST_REPLY", True):
                        sent_after_response = []

                        def fake_send(to_user, text):
                            sent_after_response.append((self.client.response_body_sent, to_user, text))
                            return True

                        with patch.object(
                            wechat_app,
                            "_forward_urlopen",
                            return_value=FakeResponse(
                                json.dumps(
                                    {
                                        "ok": True,
                                        "accepted": True,
                                        "duplicate": False,
                                        "cloud_test_reply": "测试回包",
                                    },
                                    ensure_ascii=False,
                                ).encode("utf-8")
                            ),
                        ):
                            with patch.object(
                                wechat_app, "_send_customer_message", side_effect=fake_send
                            ) as send:
                                r1 = self.client.request(
                                    "POST",
                                    "/wechat",
                                    body=body,
                                    headers={"x-wx-source": "other"},
                                )
                        self.assertEqual((r1.status_code, r1.text), (200, "success"))
                        send.assert_called_once_with("reader-open-id", "测试回包")
                        self.assertEqual(sent_after_response, [(True, "reader-open-id", "测试回包")])

                        with patch.object(
                            wechat_app,
                            "_forward_urlopen",
                            return_value=FakeResponse(
                                json.dumps(
                                    {
                                        "ok": True,
                                        "accepted": True,
                                        "duplicate": True,
                                        "cloud_test_reply": "测试回包",
                                    },
                                    ensure_ascii=False,
                                ).encode("utf-8")
                            ),
                        ):
                            with patch.object(
                                wechat_app, "_send_customer_message", return_value=True
                            ) as send_dup:
                                r2 = self.client.request(
                                    "POST",
                                    "/wechat",
                                    body=body,
                                    headers={"x-wx-source": "other"},
                                )
                        self.assertEqual((r2.status_code, r2.text), (200, "success"))
                        send_dup.assert_not_called()

    def test_maintenance_receipt_honors_callback_deadline(self):
        async def exercise():
            loop = asyncio.get_running_loop()
            loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
            sending = asyncio.Event()
            send_finished = asyncio.Event()
            finish_send = threading.Event()
            owner = _ASGIClient(wechat_app.app)
            body = _message_xml("text", message_id="maintenance-deadline")
            query = _signed_query()
            real_send = wechat_app._send_forward_maintenance_reply

            def reject(_envelope):
                return False, None

            def send_reply(_to_user, _content):
                loop.call_soon_threadsafe(sending.set)
                finish_send.wait(timeout=2)
                return True

            def tracked_send(message_id, to_user):
                result = real_send(message_id, to_user)
                loop.call_soon_threadsafe(send_finished.set)
                return result

            async def callback(client):
                return await client.async_request("POST", "/wechat", query=query, body=body)

            with (
                patch.object(wechat_app, "_FORWARD_CALLBACK_BUDGET_SECONDS", 0.05),
                patch.object(wechat_app, "_TOKEN", _TOKEN),
                patch.object(wechat_app, "_FORWARD_URL", "https://receiver.invalid/relay/wechat"),
                patch.object(wechat_app, "_FORWARD_FAIL_OPEN", False),
                patch.object(wechat_app, "_AUTO_REPLY_ENABLED", False),
                patch.object(wechat_app, "_FORWARD_FAIL_COUNTS", OrderedDict()),
                patch.object(wechat_app, "_forward_callback", side_effect=reject) as forward,
                patch.object(wechat_app, "_send_customer_message", side_effect=send_reply) as send,
                patch.object(wechat_app, "_send_forward_maintenance_reply", side_effect=tracked_send),
            ):
                self.assertEqual((await callback(self.client)).status_code, 502)
                self.assertEqual((await callback(self.client)).status_code, 502)
                self.assertEqual((await callback(owner)).status_code, 502)
                await asyncio.wait_for(sending.wait(), timeout=1)
                self.assertTrue(owner.response_body_sent)
                concurrent = await asyncio.wait_for(callback(self.client), timeout=1)
                self.assertEqual(concurrent.status_code, 502)
                self.assertEqual(forward.call_count, 3)
                finish_send.set()
                await asyncio.wait_for(send_finished.wait(), timeout=1)
                self.assertEqual((await callback(self.client)).status_code, 200)
                self.assertEqual(forward.call_count, 3)
                send.assert_called_once()

        asyncio.run(exercise())

    def test_forward_url_error_logs_safe_reason_type_and_errno(self):
        body = json.dumps(
            {
                "ToUserName": "official-id",
                "FromUserName": "reader-id",
                "MsgType": "text",
                "Content": "hi",
                "MsgId": "urlerr-1",
            }
        ).encode("utf-8")
        err = URLError(ConnectionResetError(104, "Connection reset by peer https://secret.invalid"))
        with patch.object(wechat_app, "_CLOUD_PUSH_ENABLED", True), patch.object(
            wechat_app, "_TOKEN", ""
        ):
            with patch.object(wechat_app, "_AUTO_REPLY_ENABLED", False):
                with patch.object(
                    wechat_app, "_FORWARD_URL", "https://secret.invalid/relay/wechat"
                ):
                    with patch.object(wechat_app, "_FORWARD_FAIL_OPEN", True):
                        with patch.object(wechat_app, "_forward_urlopen", side_effect=err):
                            with self.assertLogs("uvicorn.error", level="WARNING") as captured:
                                res = self.client.request(
                                    "POST",
                                    "/wechat",
                                    body=body,
                                    headers={"x-wx-source": "other"},
                                )
        self.assertEqual((res.status_code, res.text), (200, "success"))
        logged = "\n".join(captured.output)
        self.assertIn("error_type=URLError reason_type=ConnectionResetError errno=104", logged)
        self.assertNotIn("secret.invalid", logged)

    def test_unsigned_forwarding_requires_explicit_cloud_mode_and_no_signing_token(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(wechat_app._resolve_runtime_modes("", ""), (False, True, True))
            self.assertEqual(
                wechat_app._resolve_runtime_modes("https://receiver.invalid/relay/wechat", ""),
                (False, False, False),
            )
            self.assertEqual(
                wechat_app._resolve_runtime_modes(
                    "https://receiver.invalid/relay/wechat", "signed-token"
                ),
                (False, False, False),
            )

        with patch.dict(
            os.environ,
            {
                "WECHAT_CLOUD_PUSH_ENABLED": "false",
                "WECHAT_AUTO_REPLY_ENABLED": "true",
                "DASHBOARD_ENABLED": "true",
            },
            clear=True,
        ):
            self.assertEqual(
                wechat_app._resolve_runtime_modes("https://receiver.invalid/relay/wechat", ""),
                (False, True, True),
            )

        repo_root = Path(__file__).resolve().parent.parent
        probe = "\n".join(
            [
                "import asyncio",
                "import app",
                "assert app._CLOUD_PUSH_ENABLED is True",
                "assert app._AUTO_REPLY_ENABLED is False",
                "assert app._DASHBOARD_ENABLED is False",
                "assert app._FORWARD_FAIL_OPEN is False",
                "async def check():",
                "    async with app._lifespan(app.app):",
                "        assert getattr(app.app.state, 'rag_responder', None) is None",
                "asyncio.run(check())",
            ]
        )
        env = {
            "PATH": os.environ.get("PATH", ""),
            "WECHAT_FORWARD_URL": "https://receiver.invalid/relay/wechat",
            "WECHAT_FORWARD_TOKEN": "relay-only-token",
        }
        blocked = subprocess.run(
            [sys.executable, "-c", "import app"], cwd=str(repo_root), env=env, capture_output=True, text=True,
        )
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("WECHAT_TOKEN must be set", blocked.stderr)
        env["WECHAT_CLOUD_PUSH_ENABLED"] = "true"
        result = subprocess.run(
            [sys.executable, "-c", probe],
            cwd=str(repo_root),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)

    def test_non_ascii_auth_headers_return_401_or_403_instead_of_500(self):
        with patch.object(wechat_app, "_RAG_DEBUG_TOKEN", "ascii-debug-token"):
            debug_res = self.client.request(
                "POST",
                "/debug/rag/query",
                body=b'{"question":"hi"}',
                headers={"authorization": "Bearer 中文令牌"},
            )
        self.assertEqual(debug_res.status_code, 401)

        text_body = json.dumps(
            {
                "ToUserName": "official-id",
                "FromUserName": "reader-id",
                "MsgType": "text",
                "Content": "你好",
                "MsgId": "nonascii-hdr",
            }
        ).encode("utf-8")
        with (
            patch.object(wechat_app, "_CLOUD_PUSH_ENABLED", True),
            patch.object(wechat_app, "_CLOUD_EXPECTED_ENV", "prod-env"),
            patch.object(wechat_app, "_TOKEN", ""),
        ):
            cloud_res = self.client.request(
                "POST",
                "/wechat",
                body=text_body,
                headers={"x-wx-source": "cloudbase", "x-wx-env": "中文环境"},
            )
        self.assertEqual(cloud_res.status_code, 403)

    def test_cloud_article_sync_route_is_absent(self):
        for method in ("GET", "POST"):
            with self.subTest(method=method):
                response = self.client.request(method, "/sync/articles")
                self.assertEqual(response.status_code, 404)

    def test_cloud_push_with_token_and_no_expected_headers_requires_signature_and_warns(self):
        body = json.dumps(
            {
                "ToUserName": "official-id",
                "FromUserName": "reader-id",
                "MsgType": "text",
                "Content": "hi",
                "MsgId": "bypass-attempt",
            }
        ).encode("utf-8")
        with (
            patch.object(wechat_app, "_CLOUD_PUSH_ENABLED", True),
            patch.object(wechat_app, "_TOKEN", "configured-token"),
            patch.object(wechat_app, "_CLOUD_EXPECTED_SOURCE", ""),
            patch.object(wechat_app, "_CLOUD_EXPECTED_ENV", ""),
            patch.object(wechat_app, "_CLOUD_EXPECTED_APPID", ""),
        ):
            res = self.client.request(
                "POST",
                "/wechat",
                body=body,
                headers={"x-wx-source": "spoofed"},
            )
            self.assertEqual(res.status_code, 403)
            with patch.object(wechat_app, "_CLOUD_EXPECTED_SOURCE", "other"):
                unsigned = self.client.request("POST", "/wechat", body=body, headers={"x-wx-source": "other"})
                self.assertEqual(unsigned.status_code, 403)

            async def run_lifespan():
                async with wechat_app._lifespan(wechat_app.app):
                    return None

            with patch.object(wechat_app, "_AUTO_REPLY_ENABLED", False):
                with self.assertLogs("uvicorn.error", level="WARNING") as captured:
                    asyncio.run(run_lifespan())
            self.assertIn("WECHAT_CLOUD_EXPECTED_*", "\n".join(captured.output))

    def test_forward_fail_open_defaults_to_false(self):
        self.assertFalse(wechat_app._FORWARD_FAIL_OPEN)

    def test_validate_forward_url_and_env_float_edge_cases(self):
        for bad in (
            "https://@example.com/relay",
            "https://example.com/with space",
            "https://example.com:99999/relay",
            "https://:8080/relay",
        ):
            with self.assertRaisesRegex(RuntimeError, "WECHAT_FORWARD_URL"):
                wechat_app._validate_forward_url(bad)

        for bad_num in ("nan", "inf", "-inf"):
            with patch.dict(os.environ, {"TEST_FLOAT_ENV": bad_num}):
                with self.assertRaises(RuntimeError):
                    wechat_app._env_float("TEST_FLOAT_ENV", 1.0, min_value=0.1, max_value=10.0)

    def test_truncate_utf8_small_limits_and_customer_message_budget_and_no_dangling_dash(self):
        self.assertEqual(wechat_app._truncate_utf8("abcd", 2), "ab")
        self.assertEqual(wechat_app._truncate_utf8("abcd", 1), "a")
        self.assertEqual(wechat_app._truncate_utf8("中文", 2), "")
        self.assertEqual(wechat_app._truncate_utf8("abcd", 3), "…")

        # Many references must still keep footer <= half budget and total <= MAX_CUSTOMER_MESSAGE_BYTES.
        many_refs = "\n".join(
            f"[{i}] very-long-library-document-name-{i:03d}.md — 摘录内容" for i in range(1, 61)
        )
        bounded = wechat_app._limit_customer_message("回答主体。" * 400 + "\n\n可核对来源：\n" + many_refs)
        self.assertLessEqual(len(bounded.encode("utf-8")), wechat_app.MAX_CUSTOMER_MESSAGE_BYTES)
        answer_part, _, footer_part = bounded.partition("\n\n可核对来源：\n")
        self.assertTrue(answer_part)
        self.assertLessEqual(
            len(("\n\n可核对来源：\n" + footer_part).encode("utf-8")),
            wechat_app.MAX_CUSTOMER_MESSAGE_BYTES // 2,
        )

        # Reference whose label leaves < 6 bytes for excerpt must not end with dangling " — ".
        tight_refs = "\n".join(
            f"[{i}] " + ("a" * 80) + " — excerpt text" for i in range(1, 12)
        )
        tight_bounded = wechat_app._limit_customer_message(
            "答案" * 400 + "\n\n可核对来源：\n" + tight_refs
        )
        self.assertLessEqual(len(tight_bounded.encode("utf-8")), wechat_app.MAX_CUSTOMER_MESSAGE_BYTES)
        for line in tight_bounded.splitlines():
            self.assertFalse(line.endswith(" — "), msg=f"dangling separator in: {line!r}")
            self.assertFalse(line.endswith(" — …"), msg=f"tiny ellipsis separator in: {line!r}")

    def test_send_customer_message_retries_retryable_token_errcodes_and_matches_token(self):
        for errcode in (40001, 40014, 42001):
            with wechat_app._ACCESS_TOKEN_LOCK:
                wechat_app._ACCESS_TOKEN = None
                wechat_app._ACCESS_TOKEN_EXPIRES_AT = 0.0
            calls = []
            responses = iter([
                {"access_token": f"tok-{errcode}-1", "expires_in": 7200},
                {"errcode": errcode, "errmsg": "expired"},
                {"access_token": f"tok-{errcode}-2", "expires_in": 7200},
                {"errcode": 0, "errmsg": "ok"},
            ])

            def fake_request(url, payload=None):
                calls.append(url)
                return next(responses)

            with (
                patch.object(wechat_app, "_WECHAT_OPEN_API_ENABLED", False),
                patch.object(wechat_app, "_APP_ID", "app-id"),
                patch.object(wechat_app, "_APP_SECRET", "app-secret"),
                patch.object(wechat_app, "_request_json", side_effect=fake_request),
            ):
                self.assertTrue(wechat_app._send_customer_message("reader", "hello"))
            self.assertEqual(len(calls), 4)
            self.assertIn(f"access_token=tok-{errcode}-2", calls[3])

        # invalidate_if_matches must not clobber a newer cached token.
        with wechat_app._ACCESS_TOKEN_LOCK:
            wechat_app._ACCESS_TOKEN = "fresh-token"
            wechat_app._ACCESS_TOKEN_EXPIRES_AT = 999999999.0
        wechat_app._invalidate_access_token_if_matches("stale-token")
        self.assertEqual(wechat_app._ACCESS_TOKEN, "fresh-token")
        wechat_app._invalidate_access_token_if_matches("fresh-token")
        self.assertIsNone(wechat_app._ACCESS_TOKEN)

    def test_dashboard_sets_x_frame_options_deny(self):
        response = self.client.request("GET", "/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers.get("x-frame-options"), "DENY")
        self.assertEqual(response.headers.get("x-content-type-options"), "nosniff")

    def test_signature_replay_window_rejects_expired_future_and_non_digit_timestamps(self):
        now = int(time.time())
        stale = self.client.request(
            "GET", "/wechat", query=_signed_query(timestamp=str(now - 600), echostr="hi")
        )
        self.assertEqual(stale.status_code, 403)

        future = self.client.request(
            "GET", "/wechat", query=_signed_query(timestamp=str(now + 600), echostr="hi")
        )
        self.assertEqual(future.status_code, 403)

        non_digit = self.client.request(
            "GET", "/wechat", query=_signed_query(timestamp="abc123", echostr="hi")
        )
        self.assertEqual(non_digit.status_code, 403)

        fresh = self.client.request(
            "GET", "/wechat", query=_signed_query(timestamp=str(now), echostr="ok")
        )
        self.assertEqual((fresh.status_code, fresh.text), (200, "ok"))

        with patch.object(wechat_app, "_SIGNATURE_MAX_AGE_SECONDS", 0):
            disabled = self.client.request(
                "GET", "/wechat", query=_signed_query(timestamp="1700000000", echostr="ok")
            )
            self.assertEqual((disabled.status_code, disabled.text), (200, "ok"))

    def test_debug_rag_enforces_bounded_streaming_body(self):
        async def stream_request(path: str, chunks: list[bytes], token: str) -> tuple[int, int]:
            response_start = {}
            chunks_delivered = 0

            async def receive():
                nonlocal chunks_delivered
                if chunks_delivered < len(chunks):
                    chunk = chunks[chunks_delivered]
                    chunks_delivered += 1
                    return {
                        "type": "http.request",
                        "body": chunk,
                        "more_body": chunks_delivered < len(chunks),
                    }
                return {"type": "http.disconnect"}

            async def send(message):
                if message["type"] == "http.response.start":
                    response_start.update(message)

            scope = {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": "2.3"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": path,
                "raw_path": path.encode("ascii"),
                "query_string": b"",
                "root_path": "",
                "headers": [
                    (b"host", b"testserver"),
                    (b"content-type", b"application/json"),
                    (b"authorization", f"Bearer {token}".encode("ascii")),
                ],
                "client": ("127.0.0.1", 12345),
                "server": ("127.0.0.1", 8000),
                "state": {},
            }
            await wechat_app.app(scope, receive, send)
            return response_start["status"], chunks_delivered

        # 10 chunks of 16 KiB = 160 KiB (> 64 KiB cap): must abort with 413 before reading all chunks.
        big_chunks = [b"x" * (16 * 1024) for _ in range(10)]
        with patch.object(wechat_app, "_RAG_DEBUG_TOKEN", "debug-tok"):
            debug_status, debug_reads = asyncio.run(
                stream_request("/debug/rag/query", big_chunks, "debug-tok")
            )
            bad_debug = self.client.request(
                "POST",
                "/debug/rag/query",
                body=b"{invalid json",
                headers={"authorization": "Bearer debug-tok"},
            )
        self.assertEqual(debug_status, 413)
        self.assertLess(debug_reads, len(big_chunks))
        self.assertEqual(bad_debug.status_code, 400)

    def test_upstream_response_cap_and_boolean_errcode_rejection(self):
        class OversizedResponse:
            status = 200

            def __init__(self, payload: bytes):
                self._payload = payload

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self, size: int = -1):
                return self._payload if size < 0 else self._payload[:size]

        oversized = b"x" * (1024 + 5)
        with (
            patch.object(wechat_app, "MAX_UPSTREAM_JSON_BYTES", 1024),
            patch.object(wechat_app, "urlopen", return_value=OversizedResponse(oversized)),
        ):
            with self.assertRaises(ValueError):
                wechat_app._request_json("https://api.weixin.qq.com/cgi-bin/token")

        with (
            patch.object(wechat_app, "_FORWARD_URL", "https://receiver.invalid/relay/wechat"),
            patch.object(wechat_app, "MAX_UPSTREAM_JSON_BYTES", 64),
            patch.object(wechat_app, "_forward_urlopen", return_value=OversizedResponse(b"a" * 100)),
        ):
            ok, parsed = wechat_app._forward_callback({"msg_type": "text", "transport": "cloud"})
        self.assertIsNone(ok)
        self.assertIsNone(parsed)

        # Boolean errcode=False must NOT be accepted as 0.
        with (
            patch.object(wechat_app, "_APP_ID", "app-id"),
            patch.object(wechat_app, "_APP_SECRET", "app-secret"),
            patch.object(
                wechat_app,
                "_request_json",
                return_value={"errcode": False, "access_token": "tok", "expires_in": 7200},
            ),
        ):
            with self.assertRaises(ValueError):
                wechat_app._get_access_token()

    def test_standalone_rag_skips_blank_question_or_empty_sender(self):
        class SpyResponder:
            def answer(self, question):
                raise AssertionError("responder must not be called")

        wechat_app.app.state.rag_responder = SpyResponder()
        blank_body = _message_xml("text", reader="reader-1", text="   \t\n ", message_id="blank-1")
        empty_sender_body = _message_xml("text", reader="", text="你好", message_id="blank-2")
        with patch.object(wechat_app, "_answer_then_send", new=AsyncMock()) as answer_task:
            r1 = self.client.request("POST", "/wechat", query=_signed_query(), body=blank_body)
            r2 = self.client.request("POST", "/wechat", query=_signed_query(), body=empty_sender_body)
        self.assertEqual((r1.status_code, r1.text), (200, "success"))
        self.assertEqual((r2.status_code, r2.text), (200, "success"))
        answer_task.assert_not_awaited()
        self.assertEqual(wechat_app._recent_messages(), [])

if __name__ == "__main__":
    unittest.main()
