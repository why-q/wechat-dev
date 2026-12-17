"""Consumer-facing tests for the plaintext callback and local dashboard."""

import asyncio
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import unittest
from types import ModuleType
from unittest.mock import AsyncMock, patch
import xml.etree.ElementTree as ET
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPHandler, HTTPSHandler
from urllib.response import addinfourl

from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

os.environ["WECHAT_TOKEN"] = "test-only-token"

import app as wechat_app


_TOKEN = "test-only-token"


def _signed_query(*, timestamp: str | None = None, **extra: str) -> str:
    ts = str(int(time.time())) if timestamp is None else timestamp
    nonce = "test-nonce"
    signature = hashlib.sha1("".join(sorted((_TOKEN, ts, nonce))).encode()).hexdigest()
    values = {"timestamp": ts, "nonce": nonce, "signature": signature}
    values.update(extra)
    return urlencode(values)


def _message_xml(
    msg_type: str,
    *,
    reader: str = "reader-id-not-for-display",
    official: str = "official-account-id",
    text: str = "你好",
    message_id: str = "12345",
) -> bytes:
    root = ET.Element("xml")
    fields = [
        ("ToUserName", official),
        ("FromUserName", reader),
        ("CreateTime", "1792000000"),
        ("MsgType", msg_type),
    ]
    if msg_type == "text":
        fields.extend((("Content", text), ("MsgId", message_id)))
    else:
        fields.append(("Event", "subscribe"))
    for key, value in fields:
        ET.SubElement(root, key).text = value
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


class _ASGIClient:
    def __init__(self, application):
        self.application = application
        self.response_body_sent = False

    def request(self, *args, **kwargs):
        return asyncio.run(self.async_request(*args, **kwargs))

    async def async_request(
        self,
        method: str,
        path: str,
        *,
        query: str = "",
        body: bytes = b"",
        headers: dict[str, str] | None = None,
        host: str = "localhost",
        client: tuple[str, int] = ("127.0.0.1", 12345),
        server: tuple[str, int] = ("127.0.0.1", 8000),
    ):
        self.response_body_sent = False
        response_start = {}
        response_body = bytearray()
        sent_request = False
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": query.encode("ascii"),
            "root_path": "",
            "headers": [
                (b"host", host.encode("ascii")),
                (b"content-type", b"application/xml"),
                *[(key.lower().encode("ascii"), value.encode("utf-8")) for key, value in (headers or {}).items()],
            ],
            "client": client,
            "server": server,
            "state": {},
        }

        async def receive():
            nonlocal sent_request
            if not sent_request:
                sent_request = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                response_start.update(message)
            elif message["type"] == "http.response.body":
                response_body.extend(message.get("body", b""))
                if not message.get("more_body", False):
                    self.response_body_sent = True
        await self.application(scope, receive, send)
        return _Response(
            status_code=response_start["status"],
            headers={key.decode().lower(): value.decode() for key, value in response_start["headers"]},
            body=bytes(response_body),
        )


class _Response:
    def __init__(self, *, status_code: int, headers: dict[str, str], body: bytes):
        self.status_code = status_code
        self.headers = headers
        self.body = body
        self.text = body.decode("utf-8")


class CallbackDashboardTests(unittest.TestCase):
    def setUp(self):
        with wechat_app._MESSAGE_LOCK:
            wechat_app._MESSAGES.clear()
            wechat_app._MESSAGE_IDS.clear()
        with wechat_app._ACCESS_TOKEN_LOCK:
            wechat_app._ACCESS_TOKEN = None
            wechat_app._ACCESS_TOKEN_EXPIRES_AT = 0.0
        self.client = _ASGIClient(wechat_app.app)
        wechat_app.app.state.rag_responder = None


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

    def test_customer_message_is_bounded_in_utf8_and_keeps_citations(self):
        references = "\n\n可核对来源：\n[1] hours.md — 开放时间"
        original = "开放时间资料说明。" * 500 + references
        bounded = wechat_app._limit_customer_message(original)
        self.assertLessEqual(len(bounded.encode("utf-8")), wechat_app.MAX_CUSTOMER_MESSAGE_BYTES)
        self.assertTrue(bounded.endswith(references))
        self.assertIn("…", bounded)

    def test_oversized_citations_remain_bounded_and_numbered(self):
        references = "\n".join(
            f"[{number}] " + ("馆藏定位信息 — 原文摘录。" * 100)
            for number in range(1, 5)
        )
        bounded = wechat_app._limit_customer_message(
            "回答正文。" * 1000 + "\n\n可核对来源：\n" + references
        )
        self.assertLessEqual(
            len(bounded.encode("utf-8")), wechat_app.MAX_CUSTOMER_MESSAGE_BYTES
        )
        self.assertIn("[1]", bounded)
        self.assertIn("[4]", bounded)
        self.assertIn("可核对来源：", bounded)

    def test_text_callback_runs_rag_then_sends_and_deduplicates(self):
        reader = "reader<&>]]>"
        official = "official<&>]]>"
        text = "合成问题：开放时间是什么？ <script>not HTML</script>"
        answer = "馆藏资料说明开放时间。\n\n可核对来源：\n[1] hours.md — \"开放时间\""
        body = _message_xml("text", reader=reader, official=official, text=text, message_id="rag-1")

        class Responder:
            def __init__(self):
                self.questions = []
                self.acknowledged = False

            def answer(self, question):
                self.acknowledged = client.response_body_sent
                self.questions.append(question)
                return answer

        client = self.client
        responder = Responder()
        wechat_app.app.state.rag_responder = responder
        with self.assertLogs("uvicorn.error", level="INFO") as captured:
            with patch.object(wechat_app, "_send_customer_message", return_value=True) as send:
                responses = [
                    self.client.request("POST", "/wechat", query=_signed_query(), body=body)
                    for _ in range(2)
                ]
        for response in responses:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.text, "success")
        self.assertTrue(responder.acknowledged)
        self.assertEqual(responder.questions, [text])
        send.assert_called_once_with(reader, answer)
        logged = "\n".join(captured.output)
        scheduled = next(
            line for line in captured.output if "WeChat reply task scheduled:" in line
        )
        record_id = scheduled.rsplit("record_id=", 1)[1]
        self.assertIn("WeChat callback accepted: type=text transport=signed", logged)
        self.assertIn(f"WeChat reply task started: record_id={record_id}", logged)
        self.assertIn(f"RAG reply generation started: record_id={record_id}", logged)
        self.assertIn(f"RAG reply generation completed: record_id={record_id} duration_ms=", logged)
        self.assertIn(f"WeChat reply send started: record_id={record_id}", logged)
        self.assertIn(f"WeChat reply task finished: status=accepted record_id={record_id}", logged)
        self.assertIn("WeChat reply task skipped: reason=duplicate_message", logged)
        self.assertNotIn("rag-1", logged)
        self.assertNotIn("test-nonce", logged)
        self.assertNotIn("private provider", logged)
        self.assertNotIn(reader, logged)
        self.assertNotIn(official, logged)
        self.assertNotIn(text, logged)

        listing = self.client.request("GET", "/messages")
        messages = json.loads(listing.text)
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]["text"], text)
        self.assertEqual(messages[0]["reply"], answer)
        self.assertEqual(messages[0]["reply_status"], "accepted")
        self.assertNotIn(reader, listing.text)
        self.assertNotIn(official, listing.text)

    def test_text_callback_without_ready_rag_is_not_acknowledged(self):
        wechat_app.app.state.rag_responder = None
        response = self.client.request(
            "POST", "/wechat", query=_signed_query(), body=_message_xml("text")
        )
        self.assertEqual(response.status_code, 503)
        self.assertEqual(json.loads(self.client.request("GET", "/messages").text), [])
    def test_rag_stage_failure_logs_safe_code_without_leaking_provider_error(self):
        class StageFailure(Exception):
            code = "llm_synthesis_failed"
            public_message = "LLM 回答生成阶段失败；检查配置。"

        class FailingResponder:
            def answer(self, question):
                raise StageFailure("private provider detail")
        wechat_app.app.state.rag_responder = FailingResponder()
        body = _message_xml("text", text="合成问题", message_id="rag-error")
        with self.assertLogs("uvicorn.error", level="WARNING") as captured:
            with patch.object(wechat_app, "_send_customer_message", return_value=False) as send:
                response = self.client.request(
                    "POST", "/wechat", query=_signed_query(), body=body
                )
        self.assertEqual(response.status_code, 200)
        send.assert_called_once_with(
            "reader-id-not-for-display", wechat_app._RAG_ERROR_REPLY
        )
        logged = "\n".join(captured.output)
        self.assertIn("code=llm_synthesis_failed", logged)
        self.assertIn("error_type=StageFailure", logged)
        self.assertNotIn("private provider detail", logged)
        message = json.loads(self.client.request("GET", "/messages").text)[0]
        self.assertEqual(message["reply"], wechat_app._RAG_ERROR_REPLY)
        self.assertEqual(message["reply_status"], "failed")

    def test_rag_debug_endpoint_requires_token_and_returns_query_answer(self):
        questions = []

        class Responder:
            def answer(self, question):
                questions.append(question)
                return "合成回答\n\n可核对来源：\n[1] hours.md"

        wechat_app.app.state.rag_responder = Responder()
        body = json.dumps({"question": "合成问题：开放时间是什么？"}, ensure_ascii=False).encode()
        with patch.object(wechat_app, "_RAG_DEBUG_TOKEN", ""):
            disabled = self.client.request("POST", "/debug/rag/query", body=body)
        self.assertEqual(disabled.status_code, 404)

        with patch.object(wechat_app, "_RAG_DEBUG_TOKEN", "debug-only-token"):
            unauthorized = self.client.request(
                "POST",
                "/debug/rag/query",
                body=body,
                headers={"authorization": "Bearer wrong-token"},
            )
            self.assertEqual(unauthorized.status_code, 401)

            response = self.client.request(
                "POST",
                "/debug/rag/query",
                body=body,
                headers={"authorization": "Bearer debug-only-token"},
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                json.loads(response.text),
                {"answer": "合成回答\n\n可核对来源：\n[1] hours.md"},
            )

            oversized = self.client.request(
                "POST",
                "/debug/rag/query",
                body=json.dumps({"question": "x" * (wechat_app.MAX_RAG_DEBUG_QUESTION_CHARS + 1)}).encode(),
                headers={"authorization": "Bearer debug-only-token"},
            )
            self.assertEqual(oversized.status_code, 413)
        self.assertEqual(questions, ["合成问题：开放时间是什么？"])

    def test_rag_debug_endpoint_returns_safe_stage_error_details(self):
        class StageFailure(Exception):
            code = "llm_synthesis_failed"
            public_message = "LLM 回答生成阶段失败；检查 chat API 配置、模型与服务状态。"
            cause_type = "AuthenticationError"

        class FailingResponder:
            def answer(self, question):
                raise StageFailure("private provider endpoint and credential")

        wechat_app.app.state.rag_responder = FailingResponder()
        body = json.dumps({"question": "合成问题"}, ensure_ascii=False).encode()
        with patch.object(wechat_app, "_RAG_DEBUG_TOKEN", "debug-only-token"):
            with self.assertLogs("uvicorn.error", level="WARNING") as captured:
                response = self.client.request(
                    "POST",
                    "/debug/rag/query",
                    body=body,
                    headers={"authorization": "Bearer debug-only-token"},
                )

        log_output = "\n".join(captured.output)
        self.assertEqual(response.status_code, 502)
        self.assertEqual(
            json.loads(response.text),
            {
                "detail": {
                    "code": "llm_synthesis_failed",
                    "message": "LLM 回答生成阶段失败；检查 chat API 配置、模型与服务状态。",
                }
            },
        )
        self.assertIn("code=llm_synthesis_failed", log_output)
        self.assertIn("error_type=AuthenticationError", log_output)
        self.assertNotIn("private provider endpoint and credential", response.text)
        self.assertNotIn("private provider endpoint and credential", log_output)

    def test_customer_message_uses_official_json_and_caches_access_token(self):
        requests = []
        results = iter([
            {"access_token": "test-access-token", "expires_in": 7200},
            {"errcode": 0},
            {"errcode": 0},
        ])
        reply = "测试回答\n\n可核对来源：\n[1] guide.md"

        def fake_request_json(url, payload=None):
            requests.append((url, payload))
            return next(results)

        with patch.object(wechat_app, "_APP_ID", "test-app-id"):
            with patch.object(wechat_app, "_APP_SECRET", "test-app-secret"):
                with patch.object(wechat_app, "_request_json", side_effect=fake_request_json):
                    self.assertTrue(wechat_app._send_customer_message("synthetic-reader", reply))
                    self.assertTrue(wechat_app._send_customer_message("synthetic-reader", reply))

        self.assertEqual(len(requests), 3)
        token_query = parse_qs(urlsplit(requests[0][0]).query)
        self.assertEqual(token_query["grant_type"], ["client_credential"])
        self.assertEqual(token_query["appid"], ["test-app-id"])
        self.assertEqual(token_query["secret"], ["test-app-secret"])
        for url, payload in requests[1:]:
            self.assertEqual(parse_qs(urlsplit(url).query), {"access_token": ["test-access-token"]})
            self.assertEqual(payload, {
                "touser": "synthetic-reader",
                "msgtype": "text",
                "text": {"content": reply},
            })

    def test_open_api_customer_message_omits_access_token(self):
        requests = []

        def fake_request_json(url, payload=None):
            requests.append((url, payload))
            return {"errcode": 0}

        with patch.object(wechat_app, "_WECHAT_OPEN_API_ENABLED", True):
            with patch.object(wechat_app, "_request_json", side_effect=fake_request_json):
                self.assertTrue(wechat_app._send_customer_message("synthetic-reader", "reply"))

        self.assertEqual(requests, [(
            "http://api.weixin.qq.com/cgi-bin/message/custom/send",
            {
                "touser": "synthetic-reader",
                "msgtype": "text",
                "text": {"content": "reply"},
            },
        )])


    def test_api_json_request_uses_post_and_utf8_json(self):
        payload = {
            "touser": "synthetic-reader",
            "msgtype": "text",
            "text": {"content": "RAG 回答\n\n可核对来源：\n[1] guide.md"},
        }
        with patch.object(wechat_app, "urlopen") as open_url:
            open_url.return_value.__enter__.return_value.read.return_value = b'{"errcode":0}'
            result = wechat_app._request_json("https://example.invalid/send", payload)

        request = open_url.call_args.args[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Content-type"), "application/json; charset=utf-8")
        self.assertEqual(json.loads(request.data.decode("utf-8")), payload)
        self.assertEqual(open_url.call_args.kwargs["timeout"], 5)
        self.assertEqual(result, {"errcode": 0})

    def test_customer_message_transport_error_is_unknown(self):
        with (
            patch.object(wechat_app, "_WECHAT_OPEN_API_ENABLED", True),
            patch.object(wechat_app, "_request_json", side_effect=TimeoutError("timed out")),
        ):
            self.assertIsNone(wechat_app._send_customer_message("synthetic-reader", "reply"))
            wechat_app.app.state.rag_responder = unittest.mock.Mock()
            wechat_app.app.state.rag_responder.answer.return_value = "合成答复"
            with self.assertLogs("uvicorn.error", level="INFO") as logs:
                response = self.client.request("POST", "/wechat", query=_signed_query(), body=_message_xml("text"))
            self.assertEqual(response.status_code, 200)
            message = json.loads(self.client.request("GET", "/messages").text)[0]
            self.assertEqual(message["reply_status"], "unknown")
            self.assertIn("WeChat reply task finished: status=unknown", "\n".join(logs.output))

    def test_customer_message_requires_errcode_zero(self):
        with patch.object(wechat_app, "_get_access_token", return_value="test-access-token"):
            with patch.object(
                wechat_app, "_request_json",
                return_value={"errcode": 40003, "errmsg": "invalid openid synthetic-reader"},
            ):
                with self.assertLogs("uvicorn.error", level="INFO") as captured:
                    self.assertFalse(wechat_app._send_customer_message("synthetic-reader", "reply"))
        logged = "\n".join(captured.output)
        self.assertIn("WeChat customer message request started: mode=access_token_api", logged)
        self.assertIn("WeChat delayed reply failed: mode=access_token_api errcode=40003", logged)
        self.assertIn("reason=wechat_api_rejected", logged)
        self.assertNotIn("synthetic-reader", logged)

    def test_non_text_event_returns_success_without_sending(self):
        with patch.object(wechat_app, "_send_customer_message") as send:
            response = self.client.request(
                "POST", "/wechat", query=_signed_query(), body=_message_xml("event")
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.text, "success")
        self.assertTrue(response.headers["content-type"].startswith("text/plain"))
        send.assert_not_called()
        self.assertEqual(json.loads(self.client.request("GET", "/messages").text), [])

    def test_invalid_signature_is_rejected(self):
        query = urlencode({"timestamp": "1", "nonce": "wrong", "signature": "invalid"})
        response = self.client.request(
            "POST", "/wechat", query=query, body=_message_xml("text")
        )
        self.assertEqual(response.status_code, 403)

    def test_get_signature_echo_semantics_remain_unchanged(self):
        echo = "验证-成功"
        response = self.client.request(
            "GET", "/wechat", query=_signed_query(echostr=echo)
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.text, echo)
        self.assertEqual(response.headers["content-type"], "text/plain; charset=utf-8")

    def test_recent_message_store_is_bounded_to_one_hundred(self):
        for index in range(wechat_app.MAX_MESSAGES + 1):
            wechat_app._store_message(f"message {index}", f"id-{index}")
        messages = wechat_app._recent_messages()
        self.assertEqual(len(messages), 100)
        self.assertEqual(messages[0]["text"], "message 100")
        self.assertEqual(messages[-1]["text"], "message 1")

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
