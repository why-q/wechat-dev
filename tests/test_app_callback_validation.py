import json
import unittest
from unittest.mock import patch
from urllib.parse import urlencode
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

class CallbackDashboardTestsCallbackValidation(_CallbackDashboardTestsSupport):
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

if __name__ == "__main__":
    unittest.main()
