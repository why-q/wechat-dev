from __future__ import annotations

import importlib
import io
import json
import os
import sys
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from fastapi.testclient import TestClient

if __package__:
    from tests._fallback_hardening_fixtures import (
        _FallbackHardeningTestsSupport,
    )
else:
    from _fallback_hardening_fixtures import (
        _FallbackHardeningTestsSupport,
    )

class FallbackHardeningTestsCloudMaintenanceReceipts(_FallbackHardeningTestsSupport):
    def test_5_app_cloud_forward_sends_maintenance_reply_on_third_failure(self):
        env_patch = {
            "WECHAT_FORWARD_URL": "https://relay.example.com/relay/wechat",
            "WECHAT_FORWARD_TOKEN": "tok",
            "WECHAT_CLOUD_PUSH_ENABLED": "true",
            "WECHAT_FORWARD_FAIL_OPEN": "false",
            "WECHAT_TOKEN": "",
        }
        with patch.dict(os.environ, env_patch, clear=False):
            import app as app_mod

            app_mod = importlib.reload(app_mod)
            sent_replies: list[tuple[str, str]] = []

            def fake_send(to_user, content):
                sent_replies.append((to_user, content))
                return True

            client = TestClient(app_mod.app)
            payload = {
                "ToUserName": "gh_lib",
                "FromUserName": "o_cloud_user",
                "CreateTime": 1700000000,
                "MsgType": "text",
                "Content": "开馆时间",
                "MsgId": 99887766,
            }
            headers = {"x-wx-source": "other"}
            with patch.object(app_mod, "_forward_callback", return_value=(False, None)):
                with patch.object(app_mod, "_send_customer_message", side_effect=fake_send):
                    r1 = client.post("/wechat", json=payload, headers=headers)
                    r2 = client.post("/wechat", json=payload, headers=headers)
                    r3 = client.post("/wechat", json=payload, headers=headers)
            self.assertEqual(r1.status_code, 502)
            self.assertEqual(r2.status_code, 502)
            self.assertEqual(r3.status_code, 200)
            self.assertEqual(r3.text, "success")
            self.assertEqual(len(sent_replies), 1)
            self.assertEqual(sent_replies[0][0], "o_cloud_user")
            self.assertIn("0754-8650 3247", sent_replies[0][1])

    def test_5b_app_cloud_maintenance_reply_uses_open_api(self):
        was_loaded = "app" in sys.modules
        clean_env = {k: v for k, v in os.environ.items() if not k.startswith("WECHAT_")}
        clean_env.update(
            {
                "WECHAT_FORWARD_URL": "https://relay.example.com/relay/wechat",
                "WECHAT_FORWARD_TOKEN": "tok",
                "WECHAT_CLOUD_PUSH_ENABLED": "true",
            }
        )
        requests: list[object] = []

        def fake_urlopen(req, timeout=None):
            requests.append(req)
            return io.BytesIO(b'{"errcode":0,"errmsg":"ok"}')

        app_mod = None
        try:
            with patch.dict(os.environ, clean_env, clear=True):
                import app as app_mod

                app_mod = importlib.reload(app_mod)
                self.assertTrue(app_mod._CLOUD_PUSH_ENABLED)
                self.assertFalse(app_mod._WECHAT_OPEN_API_ENABLED)
                self.assertEqual(app_mod._APP_ID, "")
                self.assertEqual(app_mod._APP_SECRET, "")

                client = TestClient(app_mod.app)
                payload = {
                    "ToUserName": "gh_lib",
                    "FromUserName": "o_cloud_2env",
                    "CreateTime": 1700000000,
                    "MsgType": "text",
                    "Content": "开馆时间",
                    "MsgId": 99887767,
                }
                headers = {"x-wx-source": "other"}
                with (
                    patch.object(app_mod, "_forward_callback", return_value=(False, None)),
                    patch.object(app_mod, "urlopen", side_effect=fake_urlopen),
                ):
                    r1 = client.post("/wechat", json=payload, headers=headers)
                    r2 = client.post("/wechat", json=payload, headers=headers)
                    r3 = client.post("/wechat", json=payload, headers=headers)

                self.assertEqual((r1.status_code, r2.status_code, r3.status_code), (502, 502, 200))
                self.assertEqual(r3.text, "success")
                self.assertEqual(len(requests), 1)
                req = requests[0]
                self.assertEqual(req.get_method(), "POST")
                self.assertEqual(
                    req.full_url, "http://api.weixin.qq.com/cgi-bin/message/custom/send"
                )
                body = json.loads(req.data.decode("utf-8"))
                self.assertEqual(body["touser"], "o_cloud_2env")
                self.assertEqual(body["msgtype"], "text")
                self.assertIn("0754-8650 3247", body["text"]["content"])

                cred_urls: list[str] = []
                with (
                    patch.object(app_mod, "_APP_ID", "wx-test-id"),
                    patch.object(app_mod, "_APP_SECRET", "wx-test-secret"),
                    patch.object(app_mod, "_get_access_token", return_value="tok-explicit"),
                    patch.object(
                        app_mod,
                        "_request_json",
                        side_effect=lambda url, payload=None: (cred_urls.append(url), {"errcode": 0})[1],
                    ),
                ):
                    self.assertTrue(app_mod._send_customer_message("o_cloud_2env", "hi"))
                self.assertEqual(
                    cred_urls,
                    ["https://api.weixin.qq.com/cgi-bin/message/custom/send?access_token=tok-explicit"],
                )
        finally:
            if app_mod is not None:
                if was_loaded and (
                    os.environ.get("WECHAT_TOKEN")
                    or os.environ.get("WECHAT_FORWARD_URL")
                    or os.environ.get("WECHAT_CLOUD_PUSH_ENABLED")
                ):
                    importlib.reload(app_mod)
                elif not was_loaded:
                    sys.modules.pop("app", None)

    def test_forward_receipts_release_capacity_without_evicting_inflight_requests(self):
        with patch.dict(os.environ, {"WECHAT_TOKEN": "test-only-token"}):
            import app as cloud
        with (
            patch.object(cloud, "_FORWARD_FAIL_COUNTS", OrderedDict()),
            patch.object(cloud.time, "monotonic", return_value=1000.0) as clock,
        ):
            self.assertTrue(cloud._begin_forward_attempt("in-flight"))
            for i in range(cloud._FORWARD_FAIL_TRACKER_MAX_SIZE - 1):
                key = f"message-{i}"
                self.assertTrue(cloud._begin_forward_attempt(key))
                cloud._finish_forward_attempt(key, "accepted")
            self.assertIsNone(cloud._begin_forward_attempt("new"))
            self.assertIs(cloud._begin_forward_attempt("message-1"), False)
            clock.return_value += cloud._FORWARD_RECEIPT_TTL_SECONDS
            for expected in (None, None, 3):
                self.assertTrue(cloud._begin_forward_attempt("new"))
                result = cloud._finish_forward_attempt("new", "rejected", can_send_maintenance=True)
                self.assertEqual(result, expected)
            cloud._finish_forward_attempt("in-flight", "accepted")
            self.assertIs(cloud._begin_forward_attempt("in-flight"), False)

    def test_maintenance_receipt_reserves_capacity_until_send_finishes(self):
        with patch.dict(os.environ, {"WECHAT_TOKEN": "test-only-token"}):
            import app as cloud

        for receipt in (True, False, None):
            with (
                self.subTest(receipt=receipt),
                patch.object(cloud, "_FORWARD_FAIL_COUNTS", OrderedDict()),
                patch.object(cloud, "_FORWARD_FAIL_TRACKER_MAX_SIZE", 1),
                patch.object(cloud.time, "monotonic", return_value=1000.0) as clock,
                patch.object(cloud, "_send_customer_message", return_value=receipt),
            ):
                for _ in range(3):
                    self.assertTrue(cloud._begin_forward_attempt("pending"))
                    cloud._finish_forward_attempt("pending", "rejected", can_send_maintenance=True)
                clock.return_value += cloud._FORWARD_RECEIPT_TTL_SECONDS
                self.assertIsNone(cloud._begin_forward_attempt("new"))
                self.assertIs(cloud._send_forward_maintenance_reply("pending", "reader"), receipt is True)
                if receipt is False:
                    self.assertTrue(cloud._begin_forward_attempt("new"))
                else:
                    self.assertIsNone(cloud._begin_forward_attempt("new"))
                    clock.return_value += cloud._FORWARD_RECEIPT_TTL_SECONDS
                    self.assertTrue(cloud._begin_forward_attempt("new"))

    def test_cloud_forward_maintenance_depends_on_all_receipts_for_message(self):
        relay = "https://relay.example.com/relay/wechat"
        rejected = HTTPError(relay, 403, "Forbidden", None, None)
        gateway_error = HTTPError(relay, 502, "Bad Gateway", None, None)
        timeout = TimeoutError("timed out")
        cases = (
            ("rejected", [rejected] * 6, [502, 502, 200, 200, 200, 200], 1, 3),
            ("timeout", [timeout] * 3, [502] * 3, 0, 3),
            ("wrapped timeout", [URLError(timeout)] + [rejected] * 3, [502] * 4, 0, 4),
            ("gateway error", [gateway_error] + [rejected] * 3, [502] * 4, 0, 4),
            ("invalid receipt", [io.BytesIO(b"<html>")] + [rejected] * 3, [502] * 4, 0, 4),
            ("accepted", [io.BytesIO(b'{"ok":true,"accepted":true}')] + [rejected] * 3, [200, 200, 200, 200], 0, 1),
            ("no MsgId", [rejected] * 3, [502] * 3, 0, 3),
        )
        with patch.dict(os.environ, {"WECHAT_TOKEN": "test-only-token"}, clear=False):
            import app as app_mod

        with (
            patch.object(app_mod, "_CLOUD_PUSH_ENABLED", True),
            patch.object(app_mod, "_TOKEN", ""),
            patch.object(app_mod, "_CLOUD_EXPECTED_SOURCE", ""),
            patch.object(app_mod, "_CLOUD_EXPECTED_ENV", ""),
            patch.object(app_mod, "_CLOUD_EXPECTED_APPID", ""),
            patch.object(app_mod, "_FORWARD_URL", relay),
            patch.object(app_mod, "_FORWARD_FAIL_OPEN", False),
            patch.object(app_mod, "_AUTO_REPLY_ENABLED", False),
        ):
            client = TestClient(app_mod.app)
            for name, receipts, expected_statuses, expected_sends, expected_forwards in cases:
                with self.subTest(case=name):
                    payload = {"FromUserName": "test-reader", "MsgType": "text", "Content": "test"}
                    if name != "no MsgId":
                        payload["MsgId"] = f"test-maintenance-{name}"
                    with (
                        patch.object(app_mod, "_forward_urlopen", side_effect=receipts) as forward,
                        patch.object(app_mod, "_send_customer_message", return_value=True) as send,
                    ):
                        statuses = [
                            client.post("/wechat", json=payload, headers={"x-wx-source": "other"}).status_code
                            for _ in expected_statuses
                        ]
                    self.assertEqual(statuses, expected_statuses)
                    self.assertEqual(send.call_count, expected_sends)
                    self.assertEqual(forward.call_count, expected_forwards)

    def test_cloud_maintenance_receipt_controls_callback_retry(self):
        with patch.dict(os.environ, {"WECHAT_TOKEN": "test-only-token"}):
            import app as app_mod

        cases = (
            ("accepted", io.BytesIO(b'{"errcode":0}'), [502, 502, 200, 200, 200], 3),
            ("rejected", io.BytesIO(b'{"errcode":45015}'), [502, 502, 502, 200, 200], 4),
            ("timeout", TimeoutError("timed out"), [502] * 5, 3),
            ("missing code", io.BytesIO(b'{}'), [502] * 5, 3),
            ("invalid code", io.BytesIO(b'{"errcode":false}'), [502] * 5, 3),
        )
        with (
            patch.object(app_mod, "_CLOUD_PUSH_ENABLED", True),
            patch.object(app_mod, "_TOKEN", ""),
            patch.object(app_mod, "_CLOUD_EXPECTED_SOURCE", ""),
            patch.object(app_mod, "_CLOUD_EXPECTED_ENV", ""),
            patch.object(app_mod, "_CLOUD_EXPECTED_APPID", ""),
            patch.object(app_mod, "_WECHAT_OPEN_API_ENABLED", True),
            patch.object(app_mod, "_FORWARD_URL", "https://relay.example.com/relay/wechat"),
            patch.object(app_mod, "_FORWARD_FAIL_OPEN", False),
            patch.object(app_mod, "_FORWARD_FAIL_COUNTS", OrderedDict()),
            patch.object(app_mod, "_AUTO_REPLY_ENABLED", False),
        ):
            client = TestClient(app_mod.app)
            for name, receipt, expected_statuses, expected_forwards in cases:
                with self.subTest(receipt=name):
                    payload = {
                        "FromUserName": "test-reader",
                        "MsgType": "text",
                        "Content": "test",
                        "MsgId": f"maintenance-receipt-{name}",
                    }
                    receipts = [(False, None)] * 3 + [(True, {"ok": True, "accepted": True})]
                    with (
                        patch.object(app_mod, "_forward_callback", side_effect=receipts) as forward,
                        patch.object(app_mod, "urlopen", side_effect=[receipt]) as send,
                    ):
                        statuses = [
                            client.post("/wechat", json=payload, headers={"x-wx-source": "other"}).status_code
                            for _ in expected_statuses
                        ]
                    self.assertEqual(statuses, expected_statuses)
                    self.assertEqual(forward.call_count, expected_forwards)
                    send.assert_called_once()

    def test_cloud_forward_maintenance_is_text_only(self):
        import app as app_mod

        with (
            patch.object(app_mod, "_CLOUD_PUSH_ENABLED", True),
            patch.object(app_mod, "_TOKEN", ""),
            patch.object(app_mod, "_CLOUD_EXPECTED_SOURCE", ""),
            patch.object(app_mod, "_CLOUD_EXPECTED_ENV", ""),
            patch.object(app_mod, "_CLOUD_EXPECTED_APPID", ""),
            patch.object(app_mod, "_FORWARD_URL", "https://relay.example.com/relay/wechat"),
            patch.object(app_mod, "_FORWARD_FAIL_OPEN", False),
            patch.object(app_mod, "_AUTO_REPLY_ENABLED", False),
            patch.object(app_mod, "_forward_callback", return_value=(False, None)),
            patch.object(app_mod, "_send_customer_message", return_value=True) as send,
        ):
            client = TestClient(app_mod.app)
            payload = {
                "FromUserName": "test-reader",
                "MsgType": "event",
                "Event": "subscribe",
                "MsgId": "test-maintenance-event-only",
            }
            statuses = [
                client.post("/wechat", json=payload, headers={"x-wx-source": "other"}).status_code
                for _ in range(4)
            ]
        self.assertEqual(statuses, [502] * 4)
        send.assert_not_called()

    def test_cloud_forward_maintenance_waits_for_in_flight_receipt(self):
        with patch.dict(os.environ, {"WECHAT_TOKEN": "test-only-token"}, clear=False):
            import app as app_mod

        relay = "https://relay.example.com/relay/wechat"
        release = threading.Event()
        calls = 0

        started = threading.Event()
        calls_lock = threading.Lock()

        def forward(*args, **kwargs):
            nonlocal calls
            with calls_lock:
                calls += 1
                attempt = calls
            if attempt == 3:
                started.set()
                release.wait(timeout=2)
                raise TimeoutError("timed out")
            raise HTTPError(relay, 403, "Forbidden", None, None)

        with (
            patch.object(app_mod, "_CLOUD_PUSH_ENABLED", True),
            patch.object(app_mod, "_TOKEN", ""),
            patch.object(app_mod, "_CLOUD_EXPECTED_SOURCE", ""),
            patch.object(app_mod, "_CLOUD_EXPECTED_ENV", ""),
            patch.object(app_mod, "_CLOUD_EXPECTED_APPID", ""),
            patch.object(app_mod, "_FORWARD_URL", relay),
            patch.object(app_mod, "_FORWARD_FAIL_OPEN", False),
            patch.object(app_mod, "_AUTO_REPLY_ENABLED", False),
            patch.object(app_mod, "_forward_urlopen", side_effect=forward),
            patch.object(app_mod, "_send_customer_message", return_value=True) as send,
        ):
            client = TestClient(app_mod.app)

            def callback():
                return client.post(
                    "/wechat",
                    json={
                        "FromUserName": "test-reader",
                        "MsgType": "text",
                        "Content": "test",
                        "MsgId": "test-maintenance-in-flight",
                    },
                    headers={"x-wx-source": "other"},
                )

            self.assertEqual(callback().status_code, 502)
            self.assertEqual(callback().status_code, 502)
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(callback)
                try:
                    self.assertTrue(started.wait(timeout=2))
                    concurrent = callback()
                finally:
                    release.set()
                    unknown = pending.result(timeout=2)
            self.assertEqual((concurrent.status_code, unknown.status_code), (502, 502))
            self.assertEqual(callback().status_code, 502)
            self.assertEqual(calls, 4)
            send.assert_not_called()

if __name__ == "__main__":
    unittest.main()
