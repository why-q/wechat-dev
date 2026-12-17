"""Tests for the self-hosted relay receiver and end-to-end forwarding pipeline."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from textwrap import dedent
from unittest.mock import patch

import uvicorn

os.environ.setdefault("WECHAT_TOKEN", "test-only-token")

import app as wechat_app
import relay_receiver
try:
    from tests.test_app import _ASGIClient
except ModuleNotFoundError:
    from test_app import _ASGIClient


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class RelayReceiverTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.log_path = Path(self.tmpdir.name) / "relay" / "events.jsonl"
        self.client = _ASGIClient(relay_receiver.app)
        relay_receiver.app.state.relay_store = relay_receiver.RelayEventStore(self.log_path)

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_index_closes_connection_when_pragma_fails(self):
        index = sqlite3.connect(":memory:")
        self.addCleanup(index.close)
        index.set_authorizer(lambda action, *_: sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_PRAGMA else sqlite3.SQLITE_OK)
        with patch.object(sqlite3, "connect", return_value=index), self.assertRaises(sqlite3.DatabaseError):
            relay_receiver.app.state.relay_store._open_index()
        with self.assertRaises(sqlite3.ProgrammingError):
            index.execute("SELECT 1")

    def test_healthz_is_available_without_auth(self):
        response = self.client.request("GET", "/healthz")
        self.assertEqual((response.status_code, response.text), (200, "ok"))

    def test_lifespan_requires_relay_auth_token(self):
        async def start():
            async with relay_receiver._lifespan(relay_receiver.app):
                return None

        with (
            patch.object(relay_receiver, "_AUTH_TOKEN", ""),
            patch.object(relay_receiver, "_INGEST_TOKEN", ""),
            patch.object(relay_receiver, "_ADMIN_TOKEN", ""),
        ):
            with self.assertRaises(RuntimeError):
                asyncio.run(start())

    def test_learn_auto_reader_threshold_from_env_stays_above_hash_cap(self):
        result = subprocess.run(
            [sys.executable, "-B", "-c", dedent("""
                import asyncio

                import relay_receiver
                from support_backend.learned_rules import hash_reader_for_quorum

                async def main():
                    async with relay_receiver._lifespan(relay_receiver.app):
                        responder = relay_receiver.app.state.support_responder
                        for reader in [*range(10), 10, 10]:
                            result = responder.store.record_learned_rule_candidate(
                                target_kind="preset",
                                target_id="preset_opening_hours",
                                normalized_pattern="几点开馆",
                                raw_example="几点开馆",
                                reader_hash=hash_reader_for_quorum("acc1", f"reader{reader}"),
                                confidence=0.95,
                                auto_eligible=True,
                                auto_min_readers=responder.learn_auto_min_readers,
                            )
                            assert result["rule"].status == "candidate"

                asyncio.run(main())
            """)],
            cwd=self.tmpdir.name,
            env={
                "PYTHONPATH": str(Path(relay_receiver.__file__).resolve().parent),
                "RELAY_AUTH_TOKEN": "test-only-token",
                "SUPPORT_LEARN_AUTO_MIN_READERS": "11",
                "SUPPORT_MONITOR_ENABLED": "false",
                "SUPPORT_TIER2_ENABLED": "false",
            },
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_post_and_get_require_bearer_token(self):
        payload = json.dumps({"msg_type": "text", "content": "hi"}).encode("utf-8")
        with patch.object(relay_receiver, "_AUTH_TOKEN", "expected-token"):
            missing = self.client.request("POST", "/relay/wechat", body=payload)
            wrong = self.client.request(
                "POST",
                "/relay/wechat",
                body=payload,
                headers={"authorization": "Bearer wrong-token"},
            )
            listing_unauth = self.client.request("GET", "/relay/events")
        self.assertEqual(missing.status_code, 401)
        self.assertEqual(wrong.status_code, 401)
        self.assertEqual(listing_unauth.status_code, 401)

    def test_persists_jsonl_with_restrictive_permissions_and_deduplicates_after_reload(self):
        first = json.dumps(
            {
                "schema_version": 1,
                "transport": "cloud",
                "msg_type": "text",
                "msg_id": "msg-100",
                "from_user": "reader-1",
                "to_user": "official-1",
                "create_time": "1792000000",
                "content": "借书可以续借几次？",
                "wx_headers": {"x-wx-source": "cloudbase"},
                "raw_body": '{"Content":"借书可以续借几次？"}',
            },
            ensure_ascii=False,
        ).encode("utf-8")
        event_without_id = json.dumps(
            {
                "schema_version": 1,
                "transport": "cloud",
                "msg_type": "event",
                "event": "subscribe",
                "from_user": "reader-2",
                "wx_headers": {"x-wx-source": "cloudbase"},
            }
        ).encode("utf-8")

        with patch.object(relay_receiver, "_AUTH_TOKEN", "expected-token"):
            auth = {"authorization": "Bearer expected-token"}
            with self.assertLogs("uvicorn.error", level="INFO") as captured_logs:
                r1 = self.client.request("POST", "/relay/wechat", body=first, headers=auth)
                r2 = self.client.request("POST", "/relay/wechat", body=first, headers=auth)
                r3 = self.client.request(
                    "POST", "/relay/wechat", body=event_without_id, headers=auth
                )

            self.assertEqual(json.loads(r1.text), {"ok": True, "accepted": True, "duplicate": False, "seq": 1})
            self.assertEqual(json.loads(r2.text), {"ok": True, "accepted": True, "duplicate": True, "seq": 1})
            self.assertEqual(json.loads(r3.text), {"ok": True, "accepted": True, "duplicate": False, "seq": 2})

            logged = "\n".join(captured_logs.output)
            self.assertIn("wx_source=cloudbase", logged)
            self.assertNotIn("reader-1", logged)
            self.assertNotIn("借书可以续借几次", logged)

            self.assertEqual(stat.S_IMODE(self.log_path.parent.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(self.log_path.stat().st_mode), 0o600)
            lines = self.log_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)

            # Simulate receiver restart and verify deduplication survives reload.
            relay_receiver.app.state.relay_store = relay_receiver.RelayEventStore(self.log_path)
            r4 = self.client.request("POST", "/relay/wechat", body=first, headers=auth)
            self.assertEqual(json.loads(r4.text), {"ok": True, "accepted": True, "duplicate": True, "seq": 1})

            listing = self.client.request(
                "GET", "/relay/events", query="limit=10", headers=auth
            )
            self.assertEqual(listing.status_code, 200)
            listed = json.loads(listing.text)
            self.assertEqual(listed["count"], 2)
            self.assertEqual(listed["events"][0]["seq"], 2)
            self.assertEqual(listed["events"][1]["seq"], 1)
            self.assertEqual(listed["events"][1]["content"], "借书可以续借几次？")

    def test_restores_relay_snapshot_with_unicode_line_separators(self):
        content = "第一行\u2028第二行\u2029第三行\u0085第四行"
        payload = json.dumps(
            {"msg_type": "text", "msg_id": "restore-1", "content": content},
            ensure_ascii=False,
        ).encode("utf-8")
        headers = {"authorization": "Bearer expected-token"}
        with patch.object(relay_receiver, "_AUTH_TOKEN", "expected-token"):
            received = self.client.request("POST", "/relay/wechat", body=payload, headers=headers)
            self.assertEqual(received.status_code, 200)
            store = relay_receiver.app.state.relay_store
            snapshot = store.snapshot_bytes()
            store.clear_all()
            store.restore_bytes(snapshot)
            listing = self.client.request("GET", "/relay/events", headers=headers)
        self.assertEqual(listing.status_code, 200)
        self.assertEqual([event["content"] for event in json.loads(listing.text)["events"]], [content])

    def test_end_to_end_loopback_forward_from_cloud_callback_to_receiver(self):
        port = _free_tcp_port()
        token = "loopback-pipeline-token"
        cloud_client = _ASGIClient(wechat_app.app)
        wechat_app.app.state.rag_responder = None

        with patch.object(relay_receiver, "_AUTH_TOKEN", token):
            with patch.object(relay_receiver, "_LOG_PATH", self.log_path):
                config = uvicorn.Config(
                    relay_receiver.app,
                    host="127.0.0.1",
                    port=port,
                    log_level="warning",
                    access_log=False,
                )
                server = uvicorn.Server(config)
                thread = threading.Thread(target=server.run, daemon=True)
                thread.start()
                try:
                    deadline = time.monotonic() + 5.0
                    while not server.started:
                        if time.monotonic() > deadline:
                            self.fail("loopback receiver failed to start in time")
                        time.sleep(0.02)

                    payload = json.dumps(
                        {
                            "ToUserName": "gh_test",
                            "FromUserName": "o_reader_test",
                            "CreateTime": 1792000999,
                            "MsgType": "text",
                            "Content": "云托管转发管道测试消息",
                            "MsgId": "pipe-001",
                        },
                        ensure_ascii=False,
                    ).encode("utf-8")

                    prefix = b'{"FromUserName":"reader","MsgType":"text","MsgId":"pipe-002","Content":"'
                    capacity = wechat_app.MAX_BODY_BYTES - len(prefix) - 2
                    escaped = b"\\\\" * (capacity // 2) + b"x" * (capacity % 2)
                    large_payload = prefix + escaped + b'"}'
                    with patch.object(wechat_app, "_CLOUD_PUSH_ENABLED", True), patch.object(
                        wechat_app, "_TOKEN", ""
                    ):
                        with patch.object(wechat_app, "_AUTO_REPLY_ENABLED", False):
                            with patch.object(
                                wechat_app,
                                "_FORWARD_URL",
                                f"http://127.0.0.1:{port}/relay/wechat",
                            ):
                                with patch.object(wechat_app, "_FORWARD_TOKEN", token):
                                    with patch.object(wechat_app, "_FORWARD_FAIL_OPEN", False):
                                        for body in (payload, large_payload):
                                            res = cloud_client.request(
                                                "POST",
                                                "/wechat",
                                                body=body,
                                                headers={
                                                    "x-wx-source": "cloudbase",
                                                    "content-type": "application/json",
                                                },
                                            )
                                            self.assertEqual((res.status_code, res.text), (200, "success"))
                finally:
                    server.should_exit = True
                    thread.join(timeout=5.0)

        saved_lines = self.log_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(saved_lines), 2)
        large_event = json.loads(saved_lines[1])
        self.assertEqual(large_event["raw_body"].encode(), large_payload)
        self.assertEqual(large_event["content"], json.loads(large_payload)["Content"])
        event = json.loads(saved_lines[0])
        self.assertEqual(event["msg_type"], "text")
        self.assertEqual(event["msg_id"], "pipe-001")
        self.assertEqual(event["content"], "云托管转发管道测试消息")
        self.assertEqual(event["wx_headers"], {"x-wx-source": "cloudbase"})

    def test_oversized_forward_is_rejected_before_persistence(self):
        with patch.object(relay_receiver, "_INGEST_TOKEN", "test-ingest"):
            response = self.client.request(
                "POST", "/relay/wechat",
                headers={"authorization": "Bearer test-ingest"},
                body=b" " * (relay_receiver.MAX_WECHAT_ENVELOPE_BYTES + 1),
            )
        self.assertEqual(response.status_code, 413)
        self.assertFalse(relay_receiver.app.state.relay_store.recent_events())

    def test_send_test_resolves_seq_caches_token_and_retries_40001(self):
        first = json.dumps(
            {
                "transport": "cloud",
                "msg_type": "text",
                "msg_id": "msg-send-1",
                "from_user": "reader-open-id-xyz",
                "content": "测试发送",
            },
            ensure_ascii=False,
        ).encode("utf-8")

        calls = []
        responses = iter([
            {"access_token": "token-1", "expires_in": 7200},
            {"errcode": 40001, "errmsg": "invalid credential"},
            {"access_token": "token-2", "expires_in": 7200},
            {"errcode": 0, "errmsg": "ok"},
            {"errcode": 48001, "errmsg": "api unauthorized reader-open-id-xyz rid: send-request-123"},
        ])

        def fake_request(url, payload=None):
            calls.append((url, payload))
            return next(responses)

        relay_receiver._DIRECT_CLIENT.reset_cache()
        with patch.object(relay_receiver, "_AUTH_TOKEN", "expected-token"):
            with patch.object(relay_receiver, "_APP_ID", "wx-app-id"):
                with patch.object(relay_receiver, "_APP_SECRET", "wx-app-secret"):
                    auth = {"authorization": "Bearer expected-token"}
                    r_in = self.client.request("POST", "/relay/wechat", body=first, headers=auth)
                    self.assertEqual(r_in.status_code, 200)

                    with patch.object(relay_receiver, "_request_json", side_effect=fake_request):
                        with self.assertLogs("uvicorn.error", level="INFO") as captured_logs:
                            r_ok = self.client.request(
                                "POST",
                                "/relay/send-test",
                                body=json.dumps({"seq": 1, "text": "第一条测试回复"}).encode("utf-8"),
                                headers=auth,
                            )
                            r_48001 = self.client.request(
                                "POST",
                                "/relay/send-test",
                                body=json.dumps({"seq": 1, "text": "第二条测试回复"}).encode("utf-8"),
                                headers=auth,
                            )
                        r_missing = self.client.request(
                            "POST",
                            "/relay/send-test",
                            body=json.dumps({"seq": 999, "text": "不存在"}).encode("utf-8"),
                            headers=auth,
                        )

        self.assertEqual(r_ok.status_code, 200)
        ok_body = json.loads(r_ok.text)
        self.assertTrue(ok_body["ok"])
        self.assertEqual(ok_body["errcode"], 0)
        self.assertEqual(ok_body["seq"], 1)

        self.assertEqual(r_48001.status_code, 200)
        err_body = json.loads(r_48001.text)
        self.assertFalse(err_body["ok"])
        self.assertEqual(err_body["errcode"], 48001)
        self.assertEqual(err_body["errmsg"], "wechat_api_rejected")
        self.assertNotIn("send-request-123", r_48001.text)

        self.assertEqual(r_missing.status_code, 404)
        self.assertEqual(len(calls), 5)
        self.assertIn("access_token=token-2", calls[4][0])
        logged = "\n".join(captured_logs.output)
        self.assertNotIn("reader-open-id-xyz", logged)
        self.assertIn("errcode=48001", logged)
        self.assertNotIn("send-request-123", logged)
        self.assertNotIn("wx-app-secret", logged)
        self.assertNotIn("token-2", logged)

    def test_direct_echo_and_cloud_echo_test_hooks(self):
        payload = json.dumps(
            {
                "transport": "cloud",
                "msg_type": "text",
                "msg_id": "echo-1",
                "from_user": "reader-echo",
                "content": "测试回声",
            },
            ensure_ascii=False,
        ).encode("utf-8")
        with patch.object(relay_receiver, "_AUTH_TOKEN", "expected-token"):
            with patch.object(relay_receiver, "_DIRECT_ECHO_TEXT", "直连回声"):
                with patch.object(relay_receiver, "_CLOUD_ECHO_TEXT", "云端回声"):
                    with patch.object(
                        relay_receiver._DIRECT_CLIENT,
                        "send_text",
                        return_value={
                            "ok": True,
                            "errcode": 0,
                            "errmsg": "ok",
                            "duration_ms": 12,
                            "mode": "direct_https",
                        },
                    ) as send_mock:
                        auth = {"authorization": "Bearer expected-token"}
                        r1 = self.client.request("POST", "/relay/wechat", body=payload, headers=auth)
                        r2 = self.client.request("POST", "/relay/wechat", body=payload, headers=auth)

        b1 = json.loads(r1.text)
        b2 = json.loads(r2.text)
        self.assertEqual(b1.get("cloud_test_reply"), "云端回声")
        self.assertNotIn("cloud_test_reply", b2)
        send_mock.assert_called_once_with("reader-echo", "直连回声")

    def test_cloud_expected_headers_verify_forwarded_wx_headers(self):
        base = {
            "transport": "cloud",
            "msg_type": "text",
            "msg_id": "hdr-check-1",
            "from_user": "reader-1",
            "content": "测试来源头校验",
        }
        missing_headers = json.dumps(base, ensure_ascii=False).encode("utf-8")
        mismatched = json.dumps(
            {
                **base,
                "wx_headers": {
                    "x-wx-source": "other",
                    "x-wx-env": "wrong-env",
                    "x-wx-appid": "wx-app-1",
                },
            },
            ensure_ascii=False,
        ).encode("utf-8")
        matched = json.dumps(
            {
                **base,
                "wx_headers": {
                    "x-wx-source": "other",
                    "x-wx-env": "prod-env",
                    "x-wx-appid": "wx-app-1",
                },
            },
            ensure_ascii=False,
        ).encode("utf-8")

        with patch.object(relay_receiver, "_AUTH_TOKEN", "expected-token"):
            with patch.object(relay_receiver, "_CLOUD_EXPECTED_SOURCE", "other"):
                with patch.object(relay_receiver, "_CLOUD_EXPECTED_ENV", "prod-env"):
                    with patch.object(relay_receiver, "_CLOUD_EXPECTED_APPID", "wx-app-1"):
                        auth = {"authorization": "Bearer expected-token"}
                        with self.assertLogs("uvicorn.error", level="WARNING") as captured:
                            r_missing = self.client.request(
                                "POST", "/relay/wechat", body=missing_headers, headers=auth
                            )
                            r_bad = self.client.request(
                                "POST", "/relay/wechat", body=mismatched, headers=auth
                            )
                        r_ok = self.client.request(
                            "POST", "/relay/wechat", body=matched, headers=auth
                        )

        self.assertEqual(r_missing.status_code, 403)
        self.assertEqual(r_bad.status_code, 403)
        self.assertEqual(r_ok.status_code, 200)
        self.assertEqual(json.loads(r_ok.text)["seq"], 1)
        logged = "\n".join(captured.output)
        self.assertIn("reason=header_mismatch header=x-wx-source", logged)
        self.assertIn("reason=header_mismatch header=x-wx-env", logged)
        self.assertEqual(len(self.log_path.read_text(encoding="utf-8").splitlines()), 1)

    def test_non_ascii_bearer_and_cloud_headers_return_401_or_403(self):
        payload = json.dumps(
            {
                "transport": "cloud",
                "msg_type": "text",
                "msg_id": "nonascii-1",
                "from_user": "reader-1",
                "content": "hi",
                "wx_headers": {"x-wx-env": "中文环境"},
            }
        ).encode("utf-8")
        with (
            patch.object(relay_receiver, "_AUTH_TOKEN", "ascii-token"),
            patch.object(relay_receiver, "_CLOUD_EXPECTED_ENV", "prod-env"),
        ):
            bad_auth = self.client.request(
                "POST",
                "/relay/wechat",
                body=payload,
                headers={"authorization": "Bearer 中文令牌"},
            )
            self.assertEqual(bad_auth.status_code, 401)

            bad_cloud = self.client.request(
                "POST",
                "/relay/wechat",
                body=payload,
                headers={"authorization": "Bearer ascii-token"},
            )
            self.assertEqual(bad_cloud.status_code, 403)

    def test_token_scope_split_separates_ingest_and_admin_endpoints(self):
        payload = json.dumps(
            {"msg_type": "text", "msg_id": "split-1", "from_user": "r1", "content": "hi"}
        ).encode("utf-8")
        with (
            patch.object(relay_receiver, "_AUTH_TOKEN", ""),
            patch.object(relay_receiver, "_INGEST_TOKEN", "ingest-only-secret"),
            patch.object(relay_receiver, "_ADMIN_TOKEN", "admin-only-secret"),
        ):
            ingest_hdr = {"authorization": "Bearer ingest-only-secret"}
            admin_hdr = {"authorization": "Bearer admin-only-secret"}

            self.assertEqual(
                self.client.request("POST", "/relay/wechat", body=payload, headers=ingest_hdr).status_code,
                200,
            )
            self.assertEqual(
                self.client.request("POST", "/relay/wechat", body=payload, headers=admin_hdr).status_code,
                401,
            )
            self.assertEqual(
                self.client.request("GET", "/relay/events", headers=ingest_hdr).status_code,
                401,
            )
            self.assertEqual(
                self.client.request("GET", "/relay/events", headers=admin_hdr).status_code,
                200,
            )
            self.assertEqual(
                self.client.request(
                    "POST",
                    "/relay/send-test",
                    body=b'{"to_user":"r1","text":"hi"}',
                    headers=ingest_hdr,
                ).status_code,
                401,
            )
            self.assertEqual(
                self.client.request("GET", "/relay/articles", headers=ingest_hdr).status_code,
                401,
            )
            self.assertEqual(
                self.client.request("GET", "/relay/support/overview", headers=ingest_hdr).status_code,
                401,
            )

    def test_relay_purge_with_disabled_retention_preserves_jsonl(self):
        old_record = {
            "seq": 1,
            "relay_received_at_utc": "2020-01-01T00:00:00+00:00",
            "msg_type": "image",
            "msg_id": "old-image",
        }
        original = (json.dumps(old_record) + "\n").encode("utf-8")
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.log_path.write_bytes(original)
        store = relay_receiver.RelayEventStore(self.log_path)

        for retention_seconds in (0.0, -1.0):
            with self.subTest(retention_seconds=retention_seconds):
                self.assertEqual(store.purge_expired(retention_seconds, now_epoch=1768089600.0), 0)
                self.assertEqual(self.log_path.read_bytes(), original)
                self.assertEqual(store.recent_events(), [old_record])

    def test_relay_event_store_purge_expired_and_seq_safety(self):
        store = relay_receiver.RelayEventStore(self.log_path)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        old_rec = {
            "seq": 1,
            "relay_received_at_utc": "2026-01-01T00:00:00+00:00",
            "msg_type": "text",
            "msg_id": "old-msg-1",
            "from_user": "reader-old",
            "content": "expired pii",
        }
        new_rec = {
            "seq": 2,
            "relay_received_at_utc": "2026-01-10T00:00:00+00:00",
            "msg_type": "text",
            "msg_id": "new-msg-2",
            "from_user": "reader-new",
            "content": "fresh message",
        }
        self.log_path.write_text(
            json.dumps(old_rec) + "\n" + json.dumps(new_rec) + "\n", encoding="utf-8"
        )
        store = relay_receiver.RelayEventStore(self.log_path)
        # 2026-01-11T00:00:00Z = 1768089600
        now_epoch = 1768089600.0
        purged = store.purge_expired(7 * 24 * 3600, now_epoch=now_epoch)
        self.assertEqual(purged, 1)
        self.assertEqual(stat.S_IMODE(self.log_path.stat().st_mode), 0o600)
        remaining = [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([item["seq"] for item in remaining], [2])
        self.assertEqual(store.recent_events(limit=10), [new_rec])
        self.assertEqual(store.record_event(new_rec, client_ip="127.0.0.1"), (True, 2))

        # Next recorded event advances seq monotonically and can reuse purged msg_id.
        dup, seq = store.record_event(
            {"msg_type": "text", "msg_id": "old-msg-1", "content": "re-sent"}, client_ip="127.0.0.1"
        )
        self.assertFalse(dup)
        self.assertEqual(seq, 3)

        # Failed fsync must NOT advance _next_seq.
        with patch.object(os, "fsync", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                store.record_event(
                    {"msg_type": "text", "msg_id": "fail-msg", "content": "x"}, client_ip="127.0.0.1"
                )
        self.assertEqual(store._next_seq, 3)

    def test_startup_periodic_and_http_purge_apply_relay_retention(self):
        token = "admin-purge-token"
        db_path = Path(self.tmpdir.name) / "relay" / "support.db"
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        old_record = {
            "seq": 1,
            "relay_received_at_utc": "2020-01-01T00:00:00+00:00",
            "msg_type": "text",
            "msg_id": "ancient-1",
            "from_user": "reader-ancient",
            "content": "old private message",
        }
        new_record = {
            "seq": 2,
            "received_at_utc": (datetime.now(timezone.utc) - timedelta(days=29, hours=23, minutes=30)).isoformat(),
            "msg_type": "text",
            "msg_id": "aging",
        }
        retained = (json.dumps(new_record) + "\n").encode("utf-8")
        self.log_path.write_bytes((json.dumps(old_record) + "\n").encode("utf-8") + retained)

        async def run_checks():
            with (
                patch.object(relay_receiver, "_AUTH_TOKEN", token),
                patch.object(relay_receiver, "_INGEST_TOKEN", ""),
                patch.object(relay_receiver, "_ADMIN_TOKEN", ""),
                patch.object(relay_receiver, "_LOG_PATH", self.log_path),
                patch.object(relay_receiver, "_SUPPORT_DB_PATH_RAW", str(db_path)),
                patch.object(relay_receiver, "_SUPPORT_TIER2_ENABLED", False),
                patch.object(relay_receiver, "_SUPPORT_MONITOR_ENABLED", False),
            ):
                async with relay_receiver._lifespan(relay_receiver.app):
                    self.assertEqual(self.log_path.read_bytes(), retained)

                    pipeline = relay_receiver.app.state.support_pipeline
                    compact_relay_log = pipeline.on_purge
                    periodic_purge_finished = asyncio.Event()

                    async def observe_periodic_purge():
                        await compact_relay_log()
                        periodic_purge_finished.set()

                    next_purge_epoch = pipeline.store.now() + pipeline.purge_interval_seconds + 1
                    with (
                        patch.object(pipeline.store, "now", return_value=next_purge_epoch),
                        patch.object(pipeline, "on_purge", new=observe_periodic_purge),
                    ):
                        pipeline.notify_scheduler()
                        await asyncio.wait_for(periodic_purge_finished.wait(), timeout=5)
                    self.assertEqual(self.log_path.read_bytes(), b"")

                    with patch.object(relay_receiver, "datetime", wraps=datetime) as clock:
                        clock.now.return_value = datetime(2020, 1, 1, tzinfo=timezone.utc)
                        await asyncio.to_thread(
                            relay_receiver.app.state.relay_store.record_event,
                            old_record, client_ip="127.0.0.1",
                        )

                    scope = {
                        "type": "http",
                        "asgi": {"version": "3.0", "spec_version": "2.3"},
                        "http_version": "1.1",
                        "method": "POST",
                        "scheme": "http",
                        "path": "/relay/support/purge-expired",
                        "raw_path": b"/relay/support/purge-expired",
                        "query_string": b"",
                        "root_path": "",
                        "headers": [
                            (b"host", b"testserver"),
                            (b"authorization", f"Bearer {token}".encode("utf-8")),
                        ],
                        "client": ("127.0.0.1", 12345),
                        "server": ("127.0.0.1", 8090),
                        "state": {},
                    }
                    responses = []

                    async def receive():
                        return {"type": "http.request", "body": b"", "more_body": False}

                    async def send(msg):
                        responses.append(msg)

                    await relay_receiver.app(scope, receive, send)
                    self.assertEqual(responses[0]["status"], 200)
                    self.assertEqual(self.log_path.read_bytes(), b"")

                    # case_id > 2**63 - 1 and case_id = 0 must return 404, not 500 OverflowError.
                    for bad_case_id in (0, 2**63, 10**30):
                        responses.clear()
                        bad_scope = dict(
                            scope,
                            path=f"/relay/support/cases/{bad_case_id}/close",
                            raw_path=f"/relay/support/cases/{bad_case_id}/close".encode("ascii"),
                        )
                        await relay_receiver.app(bad_scope, receive, send)
                        self.assertEqual(responses[0]["status"], 404)

        asyncio.run(run_checks())

    def test_direct_client_does_not_resend_after_lost_response(self):
        client = relay_receiver._WeChatDirectClient()
        for error in (TimeoutError, ConnectionResetError):
            with (
                self.subTest(error=error.__name__),
                patch.object(client, "_get_access_token", return_value="test-token"),
                patch.object(relay_receiver, "urlopen") as upstream,
            ):
                upstream.return_value.__enter__.return_value.read.side_effect = error
                with self.assertRaisesRegex(relay_receiver.WeChatTransportError, error.__name__):
                    client.send_text("reader", "hi")

                upstream.assert_called_once()
                request = upstream.call_args.args[0]
                self.assertEqual(request.get_method(), "POST")
                self.assertEqual(json.loads(request.data)["text"]["content"], "hi")

    def test_direct_client_retries_40014_and_42001_and_invalidate_if_matches(self):
        for errcode in (40001, 40014, 42001):
            client = relay_receiver._WeChatDirectClient()
            calls = []
            responses = iter([
                {"access_token": f"t-{errcode}-1", "expires_in": 7200},
                {"errcode": errcode, "errmsg": "token expired"},
                {"access_token": f"t-{errcode}-2", "expires_in": 7200},
                {"errcode": 0, "errmsg": "ok"},
            ])

            def fake_req(url, payload=None):
                calls.append(url)
                return next(responses)

            with (
                patch.object(relay_receiver, "_APP_ID", "wx-id"),
                patch.object(relay_receiver, "_APP_SECRET", "wx-sec"),
                patch.object(relay_receiver, "_request_json", side_effect=fake_req),
            ):
                res = client.send_text("reader", "hi")
            self.assertTrue(res["ok"])
            self.assertEqual(len(calls), 4)
            self.assertIn(f"access_token=t-{errcode}-2", calls[3])

        client = relay_receiver._WeChatDirectClient()
        client._access_token = "newer-token"
        client._expires_at = time.monotonic() + 3600
        client.invalidate_if_matches("older-token")
        self.assertEqual(client._access_token, "newer-token")
        client.invalidate_if_matches("newer-token")
        self.assertIsNone(client._access_token)

    def test_support_backend_cli_help_validation_and_models_config(self):
        import contextlib
        import io
        from support_backend import __main__ as sb_main

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = sb_main.main(["--help"])
        self.assertEqual(rc, 0)
        help_text = buf.getvalue()
        for cmd in (
            "inspect-chunks",
            "build-index",
            "eval",
            "export-corpus",
            "export-presets",
            "clean-obsidian",
            "export-eval-candidates",
        ):
            self.assertIn(cmd, help_text)

        for bad_args in (
            ["eval", "--top-k", "0"],
            ["eval", "--top-k", "-1"],
            ["eval", "--min-score", "-0.1"],
            ["eval", "--min-score", "1.5"],
        ):
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as caught:
                    sb_main.main(bad_args)
            self.assertEqual(caught.exception.code, 2)

        models_path = Path(self.tmpdir.name) / "models.json"
        models_path.write_text(
            json.dumps({"schema_version": 1, "providers": [], "models": [], "slots": {}}),
            encoding="utf-8",
        )
        captured_kwargs = {}

        def fake_retrieval(*args, **kwargs):
            captured_kwargs.update(kwargs)
            return {
                "layer": "retrieval",
                "passed": True,
                "incomplete": False,
                "top_k": 4,
                "min_score": 0.2,
                "total_cases": 0,
                "eligible_cases": 0,
                "evaluated": 0,
                "hits": 0,
                "misses": 0,
                "infra_errors": 0,
                "hit_rate": 0.0,
                "mrr": 0.0,
                "p50_ms": None,
                "p95_ms": None,
                "cases": [],
            }

        with (
            contextlib.chdir(self.tmpdir.name),
            patch.object(sb_main, "load_env_map", return_value={}),
            patch.object(sb_main, "load_eval_cases", return_value=[]),
            patch.object(sb_main, "run_retrieval_eval", side_effect=fake_retrieval),
            patch.object(sb_main, "write_eval_report"),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rc = sb_main.main(
                ["eval", "--layer", "retrieval", "--models-config", str(models_path), "--json"]
            )
        self.assertEqual(rc, 0)
        self.assertIsNotNone(captured_kwargs.get("model_router"))

        # build-index CLI supports --models-config, --env-file, and SUPPORT_MODELS_CONFIG_PATH auto-detect
        from support_backend import knowledge as sb_knowledge

        index_dir = Path(self.tmpdir.name) / "idx_cli"
        index_dir.mkdir()
        env_file = Path(self.tmpdir.name) / "cli.env"
        env_file.write_text(
            "RAG_EMBEDDING_API_BASE=https://emb.example.com/v1\n"
            "RAG_EMBEDDING_API_KEY=sk-emb-cli-1234\n"
            "RAG_EMBEDDING_MODEL=text-embedding-3-small\n",
            encoding="utf-8",
        )
        build_calls: list[dict] = []

        def fake_build_tier2_index(**kwargs):
            build_calls.append(dict(kwargs))
            return (5, 67)

        # 1) --models-config wires UnifiedModelRouter backed by models.json
        with (
            patch.object(sb_knowledge, "build_tier2_index", side_effect=fake_build_tier2_index),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rc_mc = sb_main.main(
                [
                    "build-index",
                    "--index-dir",
                    str(index_dir),
                    "--models-config",
                    str(models_path),
                ]
            )
        self.assertEqual(rc_mc, 0)
        self.assertIsNotNone(build_calls[-1]["model_router"])
        self.assertEqual(build_calls[-1]["model_router"].registry.config_path, models_path)

        # 2) --env-file loads env vars cleanly without forcing model_router or mutating os.environ
        with (
            patch.dict(os.environ, {"SUPPORT_MODELS_CONFIG_PATH": str(models_path)}, clear=False),
            patch.object(sb_knowledge, "build_tier2_index", side_effect=fake_build_tier2_index),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rc_env = sb_main.main(
                [
                    "build-index",
                    "--index-dir",
                    str(index_dir),
                    "--env-file",
                    str(env_file),
                ]
            )
        self.assertEqual(rc_env, 0)
        self.assertIsNone(build_calls[-1]["model_router"])
        self.assertEqual(build_calls[-1]["env"]["RAG_EMBEDDING_MODEL"], "text-embedding-3-small")
        self.assertNotIn("RAG_EMBEDDING_API_KEY", os.environ)

        # 3) Neither flag -> auto-uses existing SUPPORT_MODELS_CONFIG_PATH
        with (
            patch.dict(os.environ, {"SUPPORT_MODELS_CONFIG_PATH": str(models_path)}, clear=False),
            patch.object(sb_knowledge, "build_tier2_index", side_effect=fake_build_tier2_index),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rc_auto = sb_main.main(["build-index", "--index-dir", str(index_dir)])
        self.assertEqual(rc_auto, 0)
        self.assertIsNotNone(build_calls[-1]["model_router"])
        self.assertEqual(build_calls[-1]["model_router"].registry.config_path, models_path)

        # 4) Missing --models-config or --env-file fails fast with exit code 2
        for bad_build_args in (
            ["build-index", "--models-config", str(Path(self.tmpdir.name) / "no-such-models.json")],
            ["build-index", "--env-file", str(Path(self.tmpdir.name) / "no-such.env")],
        ):
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as caught:
                    sb_main.main(bad_build_args)
            self.assertEqual(caught.exception.code, 2)

    def test_send_test_and_support_case_field_length_bounds(self):
        token = "bounds-token"
        auth = {"authorization": f"Bearer {token}"}
        with patch.object(relay_receiver, "_AUTH_TOKEN", token):
            too_long_user = self.client.request(
                "POST",
                "/relay/send-test",
                body=json.dumps({"to_user": "u" * 129, "text": "hello"}).encode("utf-8"),
                headers=auth,
            )
        self.assertEqual(too_long_user.status_code, 422)

        db_path = Path(self.tmpdir.name) / "relay" / "bounds.db"

        async def run_case_bounds():
            with (
                patch.object(relay_receiver, "_AUTH_TOKEN", token),
                patch.object(relay_receiver, "_INGEST_TOKEN", ""),
                patch.object(relay_receiver, "_ADMIN_TOKEN", ""),
                patch.object(relay_receiver, "_LOG_PATH", self.log_path),
                patch.object(relay_receiver, "_SUPPORT_DB_PATH_RAW", str(db_path)),
                patch.object(relay_receiver, "_SUPPORT_TIER2_ENABLED", False),
                patch.object(relay_receiver, "_SUPPORT_MONITOR_ENABLED", False),
            ):
                async with relay_receiver._lifespan(relay_receiver.app):
                    async def post_case(payload: dict) -> int:
                        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                        sent = False
                        status_holder = []

                        async def receive():
                            nonlocal sent
                            if not sent:
                                sent = True
                                return {"type": "http.request", "body": raw, "more_body": False}
                            return {"type": "http.disconnect"}

                        async def send(msg):
                            if msg["type"] == "http.response.start":
                                status_holder.append(msg["status"])

                        scope = {
                            "type": "http",
                            "asgi": {"version": "3.0", "spec_version": "2.3"},
                            "http_version": "1.1",
                            "method": "POST",
                            "scheme": "http",
                            "path": "/relay/support/cases",
                            "raw_path": b"/relay/support/cases",
                            "query_string": b"",
                            "root_path": "",
                            "headers": [
                                (b"host", b"testserver"),
                                (b"authorization", f"Bearer {token}".encode("utf-8")),
                            ],
                            "client": ("127.0.0.1", 12345),
                            "server": ("127.0.0.1", 8090),
                            "state": {},
                        }
                        await relay_receiver.app(scope, receive, send)
                        return status_holder[0]

                    self.assertEqual(
                        await post_case({"reader_id": "r" * 129, "summary": "ok"}), 422
                    )
                    self.assertEqual(
                        await post_case({"reader_id": "r1", "summary": "s" * 513}), 422
                    )
                    self.assertEqual(
                        await post_case(
                            {"reader_id": "r1", "summary": "ok", "latest_message": "m" * 4097}
                        ),
                        422,
                    )
                    self.assertEqual(
                        await post_case(
                            {"reader_id": "r" * 128, "summary": "s" * 512, "latest_message": "m" * 4096}
                        ),
                        200,
                    )

        asyncio.run(run_case_bounds())

    def test_articles_ingest_allows_missing_wx_appid_and_validates_wx_env(self):
        articles_dir = Path(self.tmpdir.name) / "articles"
        relay_receiver.app.state.article_store = relay_receiver.ArticleArchiveStore(articles_dir)
        base_payload = {
            "origin_source": "freepublish",
            "items": [
                {
                    "article_id": "pub-env-1",
                    "update_time": 1764460800,
                    "content": {
                        "news_item": [
                            {
                                "title": "测试文章",
                                "content": "<p>正文</p>",
                                "url": "https://mp.weixin.qq.com/s/env-test",
                            }
                        ]
                    },
                }
            ],
        }
        with (
            patch.object(relay_receiver, "_AUTH_TOKEN", "admin-tok"),
            patch.object(relay_receiver, "_CLOUD_EXPECTED_ENV", "prod-env"),
            patch.object(relay_receiver, "_CLOUD_EXPECTED_APPID", "wx-app-1"),
            patch.object(relay_receiver, "_CLOUD_EXPECTED_SOURCE", "other"),
        ):
            auth = {"authorization": "Bearer admin-tok"}
            # Admin-triggered /sync/articles over Cloud Hosting HTTP has x-wx-env without x-wx-appid.
            ok_cloud_http = self.client.request(
                "POST",
                "/relay/articles/ingest",
                body=json.dumps(
                    {**base_payload, "wx_headers": {"x-wx-env": "prod-env", "x-wx-source": "http"}},
                    ensure_ascii=False,
                ).encode("utf-8"),
                headers=auth,
            )
            self.assertEqual(ok_cloud_http.status_code, 200)

            # Direct admin ingest without wx_headers also succeeds.
            ok_direct = self.client.request(
                "POST",
                "/relay/articles/ingest",
                body=json.dumps(base_payload, ensure_ascii=False).encode("utf-8"),
                headers=auth,
            )
            self.assertEqual(ok_direct.status_code, 200)

            # Mismatched x-wx-env is rejected with 403.
            bad_env = self.client.request(
                "POST",
                "/relay/articles/ingest",
                body=json.dumps(
                    {**base_payload, "wx_headers": {"x-wx-env": "wrong-env"}},
                    ensure_ascii=False,
                ).encode("utf-8"),
                headers=auth,
            )
            self.assertEqual(bad_env.status_code, 403)

    def test_upstream_read_cap_and_boolean_errcode_rejection(self):
        class OversizedResponse:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self, size: int = -1):
                data = b"x" * 2048
                return data if size < 0 else data[:size]

        with patch.object(relay_receiver, "urlopen", return_value=OversizedResponse()):
            with self.assertRaises(ValueError):
                relay_receiver._request_json("https://api.weixin.qq.com/cgi-bin/token", max_bytes=128)

        client = relay_receiver._WeChatDirectClient()
        with (
            patch.object(relay_receiver, "_APP_ID", "wx-id"),
            patch.object(relay_receiver, "_APP_SECRET", "wx-sec"),
            patch.object(
                relay_receiver,
                "_request_json",
                return_value={"errcode": False, "access_token": "tok", "expires_in": 7200},
            ),
        ):
            with self.assertRaises(relay_receiver.WeChatTransportError):
                client._get_access_token()

    def test_lifespan_finally_clears_all_app_state_attributes(self):
        db_path = Path(self.tmpdir.name) / "relay" / "lifespan.db"

        async def run_lifespan():
            with (
                patch.object(relay_receiver, "_AUTH_TOKEN", "lifespan-token"),
                patch.object(relay_receiver, "_INGEST_TOKEN", ""),
                patch.object(relay_receiver, "_ADMIN_TOKEN", ""),
                patch.object(relay_receiver, "_LOG_PATH", self.log_path),
                patch.object(relay_receiver, "_SUPPORT_DB_PATH_RAW", str(db_path)),
                patch.object(relay_receiver, "_SUPPORT_TIER2_ENABLED", False),
                patch.object(relay_receiver, "_SUPPORT_MONITOR_ENABLED", False),
            ):
                async with relay_receiver._lifespan(relay_receiver.app):
                    relay_receiver.app.state.eval_workspace = object()
                    self.assertIsNotNone(relay_receiver.app.state.article_store)
                    self.assertIsNotNone(relay_receiver.app.state.relay_store)
                    self.assertIsNotNone(relay_receiver.app.state.rag_promotion_manager)

        asyncio.run(run_lifespan())
        for attr in (
            "article_store",
            "relay_store",
            "rag_promotion_manager",
            "service_monitor",
            "model_registry",
            "model_router",
            "eval_workspace",
            "support_responder",
            "support_pipeline",
        ):
            self.assertIsNone(getattr(relay_receiver.app.state, attr, None), msg=f"{attr} not cleared")

    def test_articles_endpoints_return_503_on_corrupt_manifest(self):
        articles_dir = Path(self.tmpdir.name) / "corrupt-articles"
        articles_dir.mkdir(parents=True, exist_ok=True)
        (articles_dir / "manifest.json").write_text("{not-valid-json", encoding="utf-8")
        relay_receiver.app.state.article_store = relay_receiver.ArticleArchiveStore(articles_dir)
        auth = {"authorization": "Bearer admin-tok"}
        with patch.object(relay_receiver, "_AUTH_TOKEN", "admin-tok"):
            list_res = self.client.request("GET", "/relay/articles", headers=auth)
            ingest_res = self.client.request(
                "POST",
                "/relay/articles/ingest",
                body=json.dumps({"articles": [{"title": "x", "content": "<p>ok</p>"}]}).encode("utf-8"),
                headers=auth,
            )
        self.assertEqual(list_res.status_code, 503)
        self.assertEqual(json.loads(list_res.text), {"detail": "article manifest corrupt"})
        self.assertEqual(ingest_res.status_code, 503)
        self.assertEqual(json.loads(ingest_res.text), {"detail": "article manifest corrupt"})

    def test_shutdown_closes_database_after_stop_failure(self):
        async def exercise(component):
            stop = component.stop

            async def fail_after_stop(instance):
                await stop(instance)
                raise RuntimeError("stop failed")

            with (
                patch.object(relay_receiver, "_AUTH_TOKEN", "lifespan-token"),
                patch.object(relay_receiver, "_LOG_PATH", self.log_path),
                patch.object(relay_receiver, "_SUPPORT_DB_PATH_RAW", str(self.log_path.with_suffix(".db"))),
                patch.object(relay_receiver, "_SUPPORT_TIER2_ENABLED", False),
                patch.object(relay_receiver, "_SUPPORT_MONITOR_ENABLED", False),
                patch.object(component, "stop", fail_after_stop),
                self.assertRaisesRegex(RuntimeError, "stop failed"),
            ):
                async with relay_receiver._lifespan(relay_receiver.app):
                    connection = relay_receiver.app.state.support_pipeline.store._conn
            with self.assertRaises(sqlite3.ProgrammingError):
                connection.execute("SELECT 1")
            self.assertIsNone(relay_receiver.app.state.support_pipeline)

        for component in (relay_receiver.ServiceMonitor, relay_receiver.SupportPipeline):
            with self.subTest(component=component):
                asyncio.run(exercise(component))

    def test_lifespan_cleans_up_on_partial_startup_failure(self):
        db_path = Path(self.tmpdir.name) / "relay" / "partial-fail.db"
        stop_called = False
        orig_stop = relay_receiver.SupportPipeline.stop

        async def tracked_stop(self_pipeline, *args, **kwargs):
            nonlocal stop_called
            stop_called = True
            return await orig_stop(self_pipeline, *args, **kwargs)

        async def run_partial_fail():
            with (
                patch.object(relay_receiver, "_AUTH_TOKEN", "lifespan-token"),
                patch.object(relay_receiver, "_INGEST_TOKEN", ""),
                patch.object(relay_receiver, "_ADMIN_TOKEN", ""),
                patch.object(relay_receiver, "_LOG_PATH", self.log_path),
                patch.object(relay_receiver, "_SUPPORT_DB_PATH_RAW", str(db_path)),
                patch.object(relay_receiver, "_SUPPORT_TIER2_ENABLED", False),
                patch.object(relay_receiver, "_SUPPORT_MONITOR_ENABLED", False),
                patch.object(relay_receiver.SupportPipeline, "stop", tracked_stop),
                patch.object(
                    relay_receiver.ServiceMonitor,
                    "start",
                    side_effect=RuntimeError("monitor boom"),
                ),
            ):
                with self.assertRaisesRegex(RuntimeError, "monitor boom"):
                    async with relay_receiver._lifespan(relay_receiver.app):
                        pass

        asyncio.run(run_partial_fail())
        self.assertTrue(stop_called)
        self.assertIsNone(getattr(relay_receiver.app.state, "support_pipeline", None))
        self.assertIsNone(getattr(relay_receiver.app.state, "service_monitor", None))
        self.assertIsNone(getattr(relay_receiver.app.state, "relay_store", None))

    def test_lifespan_recovers_runtime_index_after_interrupted_publish(self):
        from llama_index.core import Settings
        from llama_index.core.embeddings import MockEmbedding

        from support_backend import knowledge, rag_pipeline

        root = Path(self.tmpdir.name) / "recovery"
        corpus_dir = root / "sources"
        corpus_dir.mkdir(parents=True)
        source = corpus_dir / "0. 借阅.md"
        source.write_text("## 借阅规则\n\n每人可以借 20 册。\n", encoding="utf-8")
        runtime_dir = root / "runtime-index"
        baseline_dir = root / "bundled-index"
        baseline_dir.mkdir()
        (baseline_dir / "docstore.json").write_text("{}", encoding="utf-8")

        with (
            patch.object(knowledge, "_configure_nltk_if_present"),
            patch.object(knowledge, "_resolve_knowledge_config", return_value=knowledge.KnowledgeApiConfig("", "", "")),
            patch.object(knowledge, "_build_embed_model", return_value=MockEmbedding(embed_dim=3)),
            patch.object(Settings, "_embed_model", None),
        ):
            knowledge.build_tier2_index(corpus_dir=corpus_dir, index_dir=runtime_dir)
            source.write_text("## 借阅规则\n\n每人可以借 30 册。\n", encoding="utf-8")
            crash = subprocess.run(
                [sys.executable, "-B", "-c", dedent("""\
                    import os
                    import sys
                    from pathlib import Path
                    from unittest.mock import patch
                    from llama_index.core.embeddings import MockEmbedding
                    from support_backend import knowledge

                    corpus, target = map(Path, sys.argv[1:])
                    rename = Path.rename

                    def interrupt_publish(src, dest):
                        if Path(dest) == target and src.name.startswith('.index-stage-'):
                            os._exit(73)
                        return rename(src, dest)

                    with (
                        patch.object(knowledge, '_configure_nltk_if_present'),
                        patch.object(knowledge, '_resolve_knowledge_config', return_value=knowledge.KnowledgeApiConfig('', '', '')),
                        patch.object(knowledge, '_build_embed_model', return_value=MockEmbedding(embed_dim=3)),
                        patch.object(Path, 'rename', interrupt_publish),
                    ):
                        knowledge.build_tier2_index(corpus_dir=corpus, index_dir=target)
                """), str(corpus_dir), str(runtime_dir)],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(crash.returncode, 73, crash.stderr)
            self.assertFalse(runtime_dir.exists())

            async def restart():
                async with relay_receiver._lifespan(relay_receiver.app):
                    loaded = relay_receiver.app.state.support_responder.knowledge_responder
                    self.assertIsNotNone(loaded)
                    self.assertEqual(loaded.index_dir, runtime_dir)
                    nodes = loaded._retriever.retrieve("借阅规则")
                    self.assertIn("每人可以借 20 册", nodes[0].node.get_content())
                    self.assertEqual(stat.S_IMODE(runtime_dir.stat().st_mode), 0o700)

            with (
                patch.dict(os.environ, {"SUPPORT_RUNTIME_INDEX_DIR": str(runtime_dir)}),
                patch.object(relay_receiver, "_AUTH_TOKEN", "lifespan-token"),
                patch.object(relay_receiver, "_INGEST_TOKEN", ""),
                patch.object(relay_receiver, "_ADMIN_TOKEN", ""),
                patch.object(relay_receiver, "_LOG_PATH", self.log_path),
                patch.object(relay_receiver, "_SUPPORT_DB_PATH_RAW", str(root / "support.db")),
                patch.object(relay_receiver, "_SUPPORT_CORPUS_DIR_RAW", str(corpus_dir)),
                patch.object(relay_receiver, "_SUPPORT_INDEX_DIR_RAW", str(baseline_dir)),
                patch.object(relay_receiver, "_SUPPORT_TIER2_ENABLED", True),
                patch.object(relay_receiver, "_SUPPORT_MONITOR_ENABLED", False),
                patch.object(rag_pipeline, "build_tier2_index") as rebuild,
            ):
                asyncio.run(restart())
                legacy_backup = runtime_dir.rename(root / ".index-prev-123-456")
                asyncio.run(restart())
                self.assertFalse(legacy_backup.exists())
                rebuild.assert_not_called()

    def test_lifespan_retains_baseline_index_dir_and_tier2_enabled_after_cold_start_skip(self):
        root = Path(self.tmpdir.name) / "cold-tier2"
        db_path = root / "support.db"
        baseline_dir = root / "bundled-index"
        baseline_dir.mkdir(parents=True, exist_ok=True)
        (baseline_dir / "docstore.json").write_text("{}", encoding="utf-8")
        models_path = root / "models.json"
        models_path.write_text('{"version": 1, "providers": [], "models": [], "slots": {}}', encoding="utf-8")
        captured: dict[str, object] = {}

        async def run_cold_start():
            with (
                patch.dict(os.environ, {"SUPPORT_MODELS_CONFIG_PATH": str(models_path)}),
                patch.object(relay_receiver, "_AUTH_TOKEN", "lifespan-token"),
                patch.object(relay_receiver, "_INGEST_TOKEN", ""),
                patch.object(relay_receiver, "_ADMIN_TOKEN", ""),
                patch.object(relay_receiver, "_LOG_PATH", self.log_path),
                patch.object(relay_receiver, "_SUPPORT_DB_PATH_RAW", str(db_path)),
                patch.object(relay_receiver, "_SUPPORT_INDEX_DIR_RAW", str(baseline_dir)),
                patch.object(relay_receiver, "_SUPPORT_TIER2_ENABLED", True),
                patch.object(relay_receiver, "_SUPPORT_MONITOR_ENABLED", False),
            ):
                async with relay_receiver._lifespan(relay_receiver.app):
                    resp = relay_receiver.app.state.support_responder
                    captured["knowledge_responder"] = resp.knowledge_responder
                    captured["baseline_index_dir"] = resp.baseline_index_dir
                    captured["runtime_index_dir"] = resp.runtime_index_dir
                    captured["tier2_enabled"] = resp.tier2_enabled

        asyncio.run(run_cold_start())
        self.assertIsNone(captured["knowledge_responder"])
        self.assertEqual(captured["baseline_index_dir"], baseline_dir)
        self.assertEqual(captured["runtime_index_dir"], db_path.parent / "index_v2")
        self.assertTrue(captured["tier2_enabled"])


if __name__ == "__main__":
    unittest.main()
