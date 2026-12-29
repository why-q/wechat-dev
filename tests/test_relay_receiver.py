"""Tests for the self-hosted relay receiver and end-to-end forwarding pipeline."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import stat
import subprocess
import sys
import unittest
from pathlib import Path
from textwrap import dedent
from unittest.mock import patch
import relay_receiver

if __package__:
    from tests._relay_receiver_fixtures import (
        _RelayReceiverTestsSupport,
    )
else:
    from _relay_receiver_fixtures import (
        _RelayReceiverTestsSupport,
    )

class RelayReceiverTests(_RelayReceiverTestsSupport):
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

    def test_cloud_heartbeat_uses_ingest_auth_without_recording_an_inbound_event(self):
        now = 1_700_000_000.0
        path = "/relay/heartbeat"
        with (
            relay_receiver.SupportStore(Path(self.tmpdir.name) / "support.db", clock=lambda: now) as store,
            patch.object(relay_receiver, "_AUTH_TOKEN", "shared-secret"),
            patch.object(relay_receiver, "_INGEST_TOKEN", "ingest-only-secret"),
            patch.object(relay_receiver, "_ADMIN_TOKEN", "admin-only-secret"),
            patch.object(
                relay_receiver.app.state, "support_pipeline", relay_receiver.SupportPipeline(store), create=True,
            ),
        ):
            for headers in ({}, {"authorization": "Bearer wrong-secret"},
                            {"authorization": "Bearer admin-only-secret"},
                            {"authorization": "Bearer shared-secret"}):
                self.assertEqual(self.client.request("POST", path, headers=headers).status_code, 401)
            self.assertEqual(store.cloud_activity_epochs(), (0.0, 0.0))

            response = self.client.request("POST", path, headers={"authorization": "Bearer ingest-only-secret"})
            self.assertEqual((response.status_code, response.body), (204, b""))
            self.assertEqual(store.cloud_activity_epochs(), (now, 0.0))

            now += 60
            with patch.object(relay_receiver, "_INGEST_TOKEN", ""):
                response = self.client.request("POST", path, headers={"authorization": "Bearer shared-secret"})
            self.assertEqual((response.status_code, response.body), (204, b""))
            self.assertEqual(store.cloud_activity_epochs(), (now, 0.0))
            self.assertFalse(store.list_events())
            self.assertFalse(relay_receiver.app.state.relay_store.recent_events())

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

if __name__ == "__main__":
    from test_relay_receiver_forwarding_and_send import RelayReceiverTestsForwardingAndSend as _RelayReceiverTestsForwardingAndSend
    from test_relay_receiver_token_scopes_and_retention import RelayReceiverTestsTokenScopesAndRetention as _RelayReceiverTestsTokenScopesAndRetention
    from test_relay_receiver_direct_client_and_cli import RelayReceiverTestsDirectClientAndCli as _RelayReceiverTestsDirectClientAndCli
    from test_relay_receiver_lifespan_recovery import RelayReceiverTestsLifespanRecovery as _RelayReceiverTestsLifespanRecovery
    unittest.main()
