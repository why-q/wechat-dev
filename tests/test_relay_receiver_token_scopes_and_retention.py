from __future__ import annotations

import asyncio
import json
import os
import stat
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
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

class RelayReceiverTestsTokenScopesAndRetention(_RelayReceiverTestsSupport):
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

if __name__ == "__main__":
    unittest.main()
