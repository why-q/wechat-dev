import json
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
import app as wechat_app

if __package__:
    from tests._app_fixtures import (
        _CallbackDashboardTestsSupport,
        _message_xml,
        _signed_query,
    )
else:
    from _app_fixtures import (
        _CallbackDashboardTestsSupport,
        _message_xml,
        _signed_query,
    )

class CallbackDashboardTestsCustomerMessages(_CallbackDashboardTestsSupport):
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

if __name__ == "__main__":
    unittest.main()
