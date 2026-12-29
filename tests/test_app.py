"""Consumer-facing tests for the plaintext callback and local dashboard."""

import asyncio
import json
import sys
import unittest
from types import ModuleType
from unittest.mock import AsyncMock, patch
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
import app as wechat_app

if __package__:
    from tests._app_fixtures import (
        _ASGIClient,
        _CallbackDashboardTestsSupport,
        _message_xml,
        _signed_query,
    )
else:
    from _app_fixtures import (
        _ASGIClient,
        _CallbackDashboardTestsSupport,
        _message_xml,
        _signed_query,
    )

class CallbackDashboardTests(_CallbackDashboardTestsSupport):
    def test_dashboard_has_valid_message_section(self):
        response = self.client.request("GET", "/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/html", response.headers["content-type"])
        self.assertIn('<section aria-labelledby="messages-title">', response.text)
        self.assertEqual(response.text.count("<section"), response.text.count("</section>"))

    def test_dashboard_requires_direct_loopback_client_server_and_host(self):
        cases = (
            ({"host": "localhost:8000"}, 200),
            ({"host": "127.0.0.1:8000"}, 200),
            ({"host": "[::1]:8000", "client": ("::1", 12345), "server": ("::1", 8000)}, 200),
            ({"host": "localhost:8000", "server": ("0.0.0.0", 8000)}, 200),
            ({"client": ("192.0.2.10", 12345)}, 404),
            ({"host": "outside.invalid"}, 404),
            ({"host": "localhost:8000/outside"}, 404),
            ({"headers": {"host": "outside.invalid"}}, 404),
            ({"headers": {"Forwarded": "for=127.0.0.1"}}, 404),
            ({"headers": {"X-Forwarded-Proto": "https"}}, 404),
            ({"headers": {"X-Real-IP": "192.0.2.10"}}, 404),
        )
        trusted_proxy = _ASGIClient(ProxyHeadersMiddleware(wechat_app.app, trusted_hosts="*"))
        for path in ("/", "/messages"):
            for kwargs, expected in cases:
                with self.subTest(path=path, request=kwargs):
                    self.assertEqual(self.client.request("GET", path, **kwargs).status_code, expected)
            with self.subTest(path=path, trusted_proxy=True):
                response = trusted_proxy.request(
                    "GET", path,
                    client=("192.0.2.10", 12345),
                    headers={"X-Forwarded-For": "127.0.0.1"},
                )
                self.assertEqual(response.status_code, 404)

    def test_restart_status_distinguishes_disabled_and_initialized_local_replies(self):
        rag_module = ModuleType("rag_poc.cli")
        rag_module.RagResponder = object

        async def start():
            async with wechat_app._lifespan(wechat_app.app):
                return wechat_app.app.state.rag_responder

        for enabled, expected in ((True, "initialized"), (False, "disabled")):
            with (
                self.subTest(enabled=enabled),
                patch.object(wechat_app, "_AUTO_REPLY_ENABLED", enabled),
                patch.dict(sys.modules, {"rag_poc.cli": rag_module}),
                self.assertLogs("uvicorn.error", level="INFO") as logs,
            ):
                self.assertEqual(asyncio.run(start()) is not None, enabled)
                self.assertEqual(
                    [r.getMessage() for r in logs.records if r.getMessage().startswith("RAG startup")],
                    [f"RAG startup {expected}"],
                )

    def test_lifespan_keeps_webhook_available_when_rag_initialization_fails(self):
        package = ModuleType("rag_poc")
        package.__path__ = []
        rag_module = ModuleType("rag_poc.cli")

        class BrokenResponder:
            def __init__(self):
                raise RuntimeError("private provider credential detail")

        rag_module.RagResponder = BrokenResponder

        async def start_lifespan():
            async with wechat_app._lifespan(wechat_app.app):
                return None

        with patch.dict(sys.modules, {"rag_poc": package, "rag_poc.cli": rag_module}):
            with self.assertLogs("uvicorn.error", level="ERROR") as captured:
                asyncio.run(start_lifespan())
        self.assertIsNone(wechat_app.app.state.rag_responder)
        self.assertNotIn("private provider credential detail", "\n".join(captured.output))
        response = self.client.request(
            "POST", "/wechat", query=_signed_query(), body=_message_xml("event")
        )
        self.assertEqual((response.status_code, response.text), (200, "success"))

    def test_collection_mode_skips_rag_startup_and_signed_reply(self):
        package = ModuleType("rag_poc")
        package.__path__ = []
        rag_module = ModuleType("rag_poc.cli")
        constructor = patch.object(rag_module, "RagResponder", create=True)

        async def start_lifespan():
            async with wechat_app._lifespan(wechat_app.app):
                self.assertIsNone(wechat_app.app.state.rag_responder)

        with patch.object(wechat_app, "_AUTO_REPLY_ENABLED", False):
            with patch.dict(sys.modules, {"rag_poc": package, "rag_poc.cli": rag_module}):
                with constructor as responder_constructor:
                    asyncio.run(start_lifespan())
                    responder_constructor.assert_not_called()
            with patch.object(wechat_app, "_answer_then_send", new=AsyncMock()) as answer:
                with patch.object(wechat_app, "_send_customer_message") as send:
                    response = self.client.request(
                        "POST",
                        "/wechat",
                        query=_signed_query(),
                        body=_message_xml("text", text="开放时间？", message_id="dataset-1"),
                    )
        self.assertEqual((response.status_code, response.text), (200, "success"))
        answer.assert_not_awaited()
        send.assert_not_called()

    def test_collection_mode_skips_cloud_reply_with_spy_responder(self):
        responder = object()
        body = json.dumps(
            {
                "ToUserName": "official-id",
                "FromUserName": "reader-id",
                "MsgType": "text",
                "Content": "开放时间？",
                "MsgId": "dataset-1",
            },
            ensure_ascii=False,
        ).encode("utf-8")
        with patch.object(wechat_app, "_AUTO_REPLY_ENABLED", False):
            wechat_app.app.state.rag_responder = responder
            with patch.object(wechat_app.BackgroundTasks, "add_task") as add_task:
                with patch.object(wechat_app, "_send_customer_message") as send:
                    with patch.object(wechat_app, "_CLOUD_PUSH_ENABLED", True), patch.object(
                        wechat_app, "_TOKEN", ""
                    ):
                        response = self.client.request(
                            "POST",
                            "/wechat",
                            body=body,
                            headers={"x-wx-source": "cloudbase", "content-type": "application/json"},
                        )
        self.assertEqual((response.status_code, response.text), (200, "success"))
        add_task.assert_not_called()
        send.assert_not_called()

    def test_collection_mode_hides_debug_query_even_with_token(self):
        with patch.object(wechat_app, "_AUTO_REPLY_ENABLED", False):
            with patch.object(wechat_app, "_RAG_DEBUG_TOKEN", "test-debug-token"):
                response = self.client.request(
                    "POST",
                    "/debug/rag/query",
                    body=b'{"question":"ignored"}',
                    headers={"authorization": "Bearer test-debug-token"},
                )
        self.assertEqual(response.status_code, 404)

    def test_cloud_path_check_accepts_json_without_signature(self):
        with patch.object(wechat_app, "_CLOUD_PUSH_ENABLED", True), patch.object(
            wechat_app, "_TOKEN", ""
        ):
            response = self.client.request(
                "POST",
                "/wechat",
                body=b'{"action":"CheckContainerPath"}',
                headers={"x-wx-source": "cloudbase"},
            )
        self.assertEqual((response.status_code, response.text), (200, "success"))

    def test_cloud_header_does_not_bypass_signature_when_cloud_mode_is_disabled(self):
        response = self.client.request(
            "POST",
            "/wechat",
            body=b'{"action":"CheckContainerPath"}',
            headers={"x-wx-source": "spoofed"},
        )
        self.assertEqual(response.status_code, 403)

    def test_cloud_json_text_push_skips_signature_and_sends_once(self):
        answer = "馆藏资料回答。\n\n可核对来源：\n[1] guide.md"

        questions = []

        class Responder:
            def answer(self, question):
                questions.append(question)
                return answer

        wechat_app.app.state.rag_responder = Responder()
        body = json.dumps(
            {
                "ToUserName": "official-id",
                "FromUserName": "reader-id",
                "MsgType": "text",
                "Content": "开放时间？",
                "MsgId": 987654,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        with self.assertLogs("uvicorn.error", level="INFO") as captured:
            with patch.object(wechat_app, "_send_customer_message", return_value=True) as send:
                with patch.object(wechat_app, "_CLOUD_PUSH_ENABLED", True), patch.object(
                    wechat_app, "_TOKEN", ""
                ):
                    response = self.client.request(
                        "POST",
                        "/wechat",
                        body=body,
                        headers={"x-wx-source": "cloudbase", "content-type": "application/json"},
                    )
        self.assertEqual((response.status_code, response.text), (200, "success"))
        logged = "\n".join(captured.output)
        self.assertIn("WeChat callback accepted: type=text transport=cloud", logged)
        self.assertIn("WeChat reply task scheduled:", logged)
        self.assertNotIn("reader-id", logged)
        self.assertNotIn("official-id", logged)
        self.assertNotIn("开放时间？", logged)
        send.assert_called_once_with("reader-id", answer)
        self.assertEqual(questions, ["开放时间？"])

    def test_public_dashboard_can_be_disabled(self):
        with patch.object(wechat_app, "_DASHBOARD_ENABLED", False):
            self.assertEqual(self.client.request("GET", "/").status_code, 404)
            self.assertEqual(self.client.request("GET", "/messages").status_code, 404)

if __name__ == "__main__":
    from test_app_customer_messages import CallbackDashboardTestsCustomerMessages as _CallbackDashboardTestsCustomerMessages
    from test_app_callback_validation import CallbackDashboardTestsCallbackValidation as _CallbackDashboardTestsCallbackValidation
    from test_app_cloud_forwarding import CallbackDashboardTestsCloudForwarding as _CallbackDashboardTestsCloudForwarding
    from test_app_forward_security import CallbackDashboardTestsForwardSecurity as _CallbackDashboardTestsForwardSecurity
    unittest.main()
