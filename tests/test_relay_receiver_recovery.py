"""Recovery of Relay JSONL callbacks that did not finish business ingestion."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from test_support_backend import _async_asgi_request, relay_receiver


_PNG = b"\x89PNG\r\n\x1a\n" + b"I" * 40
_PIC_URL = "https://mmbiz.qpic.cn/synthetic/0"


def _text(msg_id, content="你好"):
    return {"msg_id": msg_id, "msg_type": "text", "from_user": "reader", "to_user": "library", "content": content}


class RelayReceiverRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(folder)
        self.log_path = self.root / "relay.jsonl"
        self.db_path = self.root / "support.sqlite"
        self.app = relay_receiver.app
        self.enterContext(patch.multiple(
            relay_receiver,
            _LOG_PATH=self.log_path,
            _SUPPORT_DB_PATH_RAW=str(self.db_path),
            _SUPPORT_CORPUS_DIR_RAW=str(self.root / "static"),
            _SUPPORT_TIER2_ENABLED=False,
            _SUPPORT_MONITOR_ENABLED=False,
            _SUPPORT_AUTO_REPLY_ENABLED=False,
            _INGEST_TOKEN="synthetic-ingest-token",
            _CLOUD_EXPECTED_SOURCE="",
            _CLOUD_EXPECTED_ENV="",
            _CLOUD_EXPECTED_APPID="",
            _DIRECT_ECHO_TEXT="",
            _CLOUD_ECHO_TEXT="",
        ))
        self.enterContext(patch.dict(os.environ, {
            "SUPPORT_SEED_ASSETS_DIR": str(self.root / "empty-seed"),
            "SUPPORT_MODELS_CONFIG_PATH": str(self.root / "models.json"),
        }))
        self.download = self.enterContext(patch.object(relay_receiver._DIRECT_CLIENT, "download_media", return_value=_PNG))

    def _start(self):
        return relay_receiver._lifespan(self.app)

    async def _post(self, payload):
        status, body = await _async_asgi_request(
            self.app, "POST", "/relay/wechat",
            headers={"authorization": "Bearer synthetic-ingest-token", "content-type": "application/json"},
            body=json.dumps(payload).encode(),
        )
        self.assertEqual(status, 200)
        return json.loads(body)

    async def _fail_before_db_commit(self, payload):
        with patch.object(relay_receiver.SupportStore, "ingest_event", side_effect=sqlite3.OperationalError("disk busy")):
            with self.assertRaisesRegex(sqlite3.OperationalError, "disk busy"):
                await self._post(payload)

    async def test_startup_reports_partial_seed_failure_and_retries_after_repair(self):
        source = self.root / "static" / "0.bad.md"
        source.parent.mkdir()
        source.write_bytes(b"\xff")
        async with self._start():
            store = self.app.state.support_pipeline.store
            [warning] = store.query_system_logs(level="warning", q="assets.migration_failed")["items"]
            self.assertEqual(warning.detail["category"], "corpus")
            self.assertEqual(warning.detail["files"], [source.name])
        source.write_text("修复后的语料", encoding="utf-8")
        async with self._start():
            copied = self.root / "corpus" / source.name
            self.assertEqual(copied.read_text(encoding="utf-8"), "修复后的语料")

    async def test_restart_before_history_clear_commit_recovers_files_and_pending_callback(self):
        async with self._start():
            await self._fail_before_db_commit(_text("interrupted-clear"))
            store = self.app.state.support_pipeline.store
            image = store.media_store.save_bytes(_PNG)
            epoch = store.maintenance_epoch + 1
            store.media_store.stage_history_clear(epoch)
            self.app.state.relay_store.stage_history_clear(epoch)

        for _ in range(2):
            async with self._start():
                store = self.app.state.support_pipeline.store
                self.assertEqual(store.media_store.read_bytes(image.storage_name), _PNG)
                [event] = store.list_events()
                self.assertEqual(event["msg_id"], "interrupted-clear")
                self.assertEqual(self.app.state.relay_store.get_event(1)["msg_id"], "interrupted-clear")

    async def test_restart_after_history_clear_commit_keeps_old_files_isolated(self):
        async with self._start():
            await self._fail_before_db_commit(_text("cleared"))
            store = self.app.state.support_pipeline.store
            image = store.media_store.save_bytes(_PNG)
            relay = self.app.state.relay_store
            with patch.object(relay, "cleanup_staged_history_clear", side_effect=PermissionError):
                _, _, pending = store.clear_operational_history_with_relay(relay)
            self.assertIsNotNone(pending)

        async with self._start():
            store = self.app.state.support_pipeline.store
            relay = self.app.state.relay_store
            self.assertEqual(store.list_events(), [])
            self.assertEqual(relay.recent_events(), [])
            self.assertFalse(store.media_store.exists(image.storage_name))
            self.assertTrue(store.retry_history_clear_cleanup(pending, relay))
            self.assertFalse(relay.has_staged_history_clear(pending))

    async def test_restart_after_db_failure_recovers_original_time_body_and_image(self):
        received = (datetime.now(timezone.utc) - timedelta(minutes=2)).replace(microsecond=0)
        raw_body = '{"MsgType":"image","Other":"原始内容"}'
        image = {**_text("image-1", ""), "msg_type": "image", "raw_body": raw_body,
                 "received_at_utc": received.isoformat(), "media_id": "synthetic-media", "pic_url": _PIC_URL}
        async with self._start():
            with patch.object(relay_receiver, "datetime", wraps=datetime) as clock:
                clock.now.return_value = received
                await self._fail_before_db_commit(image)
            self.assertEqual(self.app.state.support_pipeline.store.list_events(), [])
            [logged] = self.app.state.relay_store.recent_events()
            self.assertEqual((logged["raw_body"], logged["relay_received_at_utc"]), (raw_body, received.isoformat()))
            self.download.assert_not_called()

        for _ in range(2):
            async with self._start():
                pipeline = self.app.state.support_pipeline
                await pipeline.wait_for_idle()
                [event] = pipeline.store.list_events()
                self.assertEqual((event["msg_id"], event["received_at_epoch"]), ("image-1", received.timestamp()))
                with closing(sqlite3.connect(self.db_path)) as db:
                    self.assertEqual(db.execute("SELECT raw_body, client_ip FROM inbound_events").fetchall(), [(raw_body, "127.0.0.1")])
                    [(attachment_id,)] = db.execute("SELECT attachment_id FROM media_attachments").fetchall()
                attachment = pipeline.store.get_media_attachment(attachment_id)
                self.assertEqual(attachment["fetch_status"], "ready")
                self.assertEqual(pipeline.store.media_store.read_bytes(attachment["storage_name"]), _PNG)
        self.download.assert_called_once_with("synthetic-media", _PIC_URL)
        index_path = self.log_path.with_name(f".{self.log_path.name}.sqlite3")
        self.assertEqual(stat.S_IMODE(index_path.stat().st_mode), 0o600)

    async def test_retry_after_db_failure_uses_first_payload_and_sequence(self):
        async with self._start():
            await self._fail_before_db_commit(_text("retry-1"))
            result = await self._post(_text("retry-1", "changed on retry"))
            self.assertEqual(result, {"ok": True, "accepted": True, "duplicate": True, "seq": 1})
            [stored] = self.app.state.support_pipeline.store.list_events()
            self.assertEqual(stored["content"], "你好")
        async with self._start():
            self.assertEqual(self.app.state.support_pipeline.store.list_events(), [stored])

    async def test_restart_after_db_commit_is_idempotent_without_msg_id(self):
        original_ingest = relay_receiver.SupportPipeline.ingest_sync

        def commit_then_stop(pipeline, *args, **kwargs):
            original_ingest(pipeline, *args, **kwargs)
            raise RuntimeError("stopped after DB commit")

        async with self._start():
            with patch.object(relay_receiver.SupportPipeline, "ingest_sync", commit_then_stop):
                with self.assertRaisesRegex(RuntimeError, "stopped after DB commit"):
                    await self._post({"msg_type": "event", "event": "subscribe", "from_user": "reader"})
            [stored] = self.app.state.support_pipeline.store.list_events()
            self.assertIsNone(stored["msg_id"])
        for _ in range(2):
            async with self._start():
                self.assertEqual(self.app.state.support_pipeline.store.list_events(), [stored])

    async def test_maintenance_crash_after_db_clear_only_recovers_new_callbacks(self):
        async with self._start():
            await self._fail_before_db_commit(_text("pre-clear"))
            pipeline = self.app.state.support_pipeline
            class Interrupted(BaseException):
                pass

            media = pipeline.store.media_store
            media.save_bytes(_PNG)
            with patch.object(media, "cleanup_staged_history_clear", side_effect=Interrupted):
                with self.assertRaises(Interrupted):
                    await pipeline.clear_operational_history()
            # The database-only clear committed. The old log must not be reimported.
            self.assertEqual(self.app.state.relay_store.recent_events()[0]["msg_id"], "pre-clear")
        async with self._start():
            self.assertEqual(self.app.state.support_pipeline.store.list_events(), [])
            await self._fail_before_db_commit(_text("post-clear"))
        async with self._start():
            self.assertEqual([event["msg_id"] for event in self.app.state.support_pipeline.store.list_events()], ["post-clear"])

    async def test_maintenance_database_only_restore_does_not_replay_pre_restore_log(self):
        backup = self.root / "backup.sqlite"
        async with self._start():
            await self._post(_text("included-in-backup"))
            pipeline = self.app.state.support_pipeline
            pipeline.store.export_sqlite_backup(backup)
            await pipeline.clear_operational_history()
            await self._fail_before_db_commit(_text("not-in-backup"))
            await pipeline.restore_from_sqlite(backup, include_config=True)
        async with self._start():
            self.assertEqual([event["msg_id"] for event in self.app.state.support_pipeline.store.list_events()], ["included-in-backup"])

    async def test_maintenance_restored_log_is_history_even_if_interrupted_after_rename(self):
        class Interrupted(BaseException):
            pass

        atomic_write = relay_receiver._atomic_write_text

        def stop_after_rename(*args, **kwargs):
            atomic_write(*args, **kwargs)
            raise Interrupted()

        async with self._start():
            await self._fail_before_db_commit(_text("archived"))
            relay = self.app.state.relay_store
            backup = relay.snapshot_bytes()
            with patch.object(relay_receiver, "_atomic_write_text", stop_after_rename), self.assertRaises(Interrupted):
                relay.restore_bytes(backup)
        async with self._start():
            self.assertEqual(self.app.state.support_pipeline.store.list_events(), [])
            await self._fail_before_db_commit(_text("new-after-restore"))
        async with self._start():
            self.assertEqual([event["msg_id"] for event in self.app.state.support_pipeline.store.list_events()], ["new-after-restore"])
            self.assertEqual([event["msg_id"] for event in self.app.state.relay_store.recent_events()], ["new-after-restore", "archived"])

    async def test_journal_tail_recovers_fsynced_line_before_index_update(self):
        class Interrupted(BaseException):
            pass

        fsync = os.fsync

        def stop_after_log_write(fd):
            fsync(fd)
            raise Interrupted()

        async with self._start():
            relay = self.app.state.relay_store
            with patch.object(os, "fsync", stop_after_log_write), self.assertRaises(Interrupted):
                relay.record_and_ingest(self.app.state.support_pipeline, _text("tail-1"), client_ip="127.0.0.1")
        async with self._start():
            [event] = self.app.state.support_pipeline.store.list_events()
            self.assertEqual(event["msg_id"], "tail-1")
            self.assertEqual((await self._post(_text("tail-1")))["seq"], 1)
            self.assertEqual(self.app.state.support_pipeline.store.list_events(), [event])

    async def test_maintenance_replacing_log_does_not_attach_pending_to_reused_sequence(self):
        async with self._start():
            await self._fail_before_db_commit(_text("removed-by-restore"))
            replacement = self.root / "restored.jsonl"
            replacement.write_text(json.dumps({**_text("restored-history"), "seq": 1}) + "\n", encoding="utf-8")
            replacement.replace(self.log_path)
        async with self._start():
            self.assertEqual(self.app.state.relay_store.get_event(1)["msg_id"], "restored-history")
            self.assertEqual(self.app.state.support_pipeline.store.list_events(), [])

    async def test_maintenance_compaction_keeps_pending_callbacks_until_business_import(self):
        now = datetime.now(timezone.utc)
        async with self._start():
            with patch.object(relay_receiver, "datetime", wraps=datetime) as clock:
                clock.now.return_value = now - timedelta(days=31)
                await self._fail_before_db_commit(_text("expired"))
            await self._fail_before_db_commit(_text("keep"))
            self.assertEqual(self.app.state.relay_store.purge_expired(now_epoch=now.timestamp()), 0)
        async with self._start():
            self.assertCountEqual(
                [event["msg_id"] for event in self.app.state.support_pipeline.store.list_events()],
                ["expired", "keep"],
            )
            self.assertEqual([event["msg_id"] for event in self.app.state.relay_store.recent_events()], ["keep"])

    async def test_relay_retention_preserves_business_history_and_retry_deduplication(self):
        with (
            patch.multiple(relay_receiver, _CLOUD_ECHO_TEXT="cloud echo", _DIRECT_ECHO_TEXT="direct echo"),
            patch.object(
                relay_receiver._DIRECT_CLIENT, "send_text",
                return_value={"ok": True, "errcode": 0, "duration_ms": 0},
            ) as send,
        ):
            async with self._start():
                with patch.object(relay_receiver, "datetime", wraps=datetime) as clock:
                    clock.now.return_value = datetime.now(timezone.utc) - timedelta(days=31)
                    first = await self._post(_text("expire-raw"))
                self.assertEqual(first["cloud_test_reply"], "cloud echo")
                await self._post({**_text("keep-raw"), "received_at_utc": "2000-01-01T00:00:00Z"})
                before = self.app.state.support_pipeline.store.list_events()
                self.assertCountEqual([event["msg_id"] for event in before], ["expire-raw", "keep-raw"])
                self.assertEqual(send.call_count, 2)
            async with self._start():
                self.assertEqual([event["msg_id"] for event in self.app.state.relay_store.recent_events()], ["keep-raw"])
                retry = await self._post(_text("expire-raw"))
                self.assertTrue(retry["duplicate"])
                self.assertNotIn("cloud_test_reply", retry)
                self.assertEqual(self.app.state.support_pipeline.store.list_events(), before)
                self.assertEqual(send.call_count, 2)

    async def test_historical_duplicate_does_not_import_legacy_history(self):
        with self.log_path.open("w", encoding="utf-8") as log:
            for seq in range(1, 513):
                log.write(json.dumps({**_text(f"old-{seq}"), "seq": seq}) + "\n")
        for _ in range(2):
            async with self._start():
                self.assertEqual((await self._post(_text("old-1"))), {
                    "ok": True, "accepted": True, "duplicate": True, "seq": 1,
                })
                self.assertEqual(self.app.state.support_pipeline.store.list_events(), [])
                self.assertEqual(self.app.state.relay_store.recent_events(limit=1)[0]["seq"], 512)


class RelayEventStoreRecoveryTests(unittest.TestCase):
    def test_staged_and_direct_history_restore_apply_configured_relay_retention(self):
        now = datetime.now(timezone.utc)
        rows = [
            {"seq": 1, "msg_id": "expired", "relay_received_at_utc": (now - timedelta(days=8)).isoformat()},
            {"seq": 2, "msg_id": "retained", "relay_received_at_utc": (now - timedelta(days=6)).isoformat()},
        ]
        snapshot = "".join(json.dumps(row) + "\n" for row in rows).encode("utf-8")
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(relay_receiver, "_RELAY_LOG_RETENTION_SECONDS", 7 * 86400),
        ):
            staged = relay_receiver.RelayEventStore(Path(folder) / "staged.jsonl")
            staged.stage_history_restore(1, snapshot)
            self.assertEqual(staged.publish_history_restore(1), 1)
            staged.finish_history_restore(1)
            self.assertEqual(staged.recent_events(), rows[1:])
            self.assertIsNone(staged.get_event(1))

            direct = relay_receiver.RelayEventStore(Path(folder) / "direct.jsonl")
            self.assertEqual(direct.restore_bytes(snapshot), 1)
            self.assertEqual(direct.snapshot_bytes(), staged.snapshot_bytes())

    def test_staged_rollback_restores_large_relay_log_byte_for_byte_after_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "relay.jsonl"
            rows = [{"seq": seq, **_text(f"live-{seq}", "中" * 12000)} for seq in (1, 2)]
            original = "".join(json.dumps(row, ensure_ascii=False) + "\r\n" for row in rows).encode()
            path.write_bytes(original)
            store = relay_receiver.RelayEventStore(path)
            store.stage_history_restore(1, b'{"seq":3,"msg_id":"archived"}\n', max_bytes=len(original))
            _, _, previous = store._history_restore_paths()
            self.assertEqual(stat.S_IMODE(previous.stat().st_mode), 0o600)
            self.assertEqual(store.publish_history_restore(1), 1)
            store.mark_history_restore_rollback(1, 2)

            restarted = relay_receiver.RelayEventStore(path, restore_epoch=2)
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(restarted.recent_events(), list(reversed(rows)))
            self.assertFalse(previous.exists())

    def test_corrupt_relay_journal_cannot_replace_live_log_during_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "relay.jsonl"
            store = relay_receiver.RelayEventStore(path)
            store.record_event(_text("live"), client_ip="127.0.0.1")
            original = path.read_bytes()
            store.stage_history_restore(1, b'{"seq":2,"msg_id":"archive"}\n')
            manifest, target, _ = store._history_restore_paths()
            with target.open("ab") as staged:
                staged.write(b"\xe4\xb8")

            with self.assertRaisesRegex(OSError, "invalid_relay_history_restore_stage"):
                relay_receiver.RelayEventStore(path, restore_epoch=1)
            self.assertEqual(path.read_bytes(), original)
            self.assertTrue(manifest.exists())

    def test_failed_compaction_keeps_original_log_and_appends(self):
        with tempfile.TemporaryDirectory() as folder:
            log_path = Path(folder) / "relay.jsonl"
            now = datetime.now(timezone.utc)
            fresh = {"seq": 1, "relay_received_at_utc": now.isoformat(), "msg_id": "keep", "content": "保留"}
            old = {"seq": 2, "relay_received_at_utc": (now - timedelta(days=31)).isoformat(), "msg_id": "old"}
            original = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in (fresh, old)).encode("utf-8")
            log_path.write_bytes(original)
            store = relay_receiver.RelayEventStore(log_path)
            with patch.object(Path, "replace", side_effect=OSError("injected write failure")):
                with self.assertRaisesRegex(OSError, "injected write failure"):
                    store.purge_expired(now_epoch=now.timestamp())
            self.assertEqual(log_path.read_bytes(), original)
            self.assertEqual(store.record_event(_text("after"), client_ip="127.0.0.1"), (False, 3))
            self.assertEqual(store.purge_expired(now_epoch=now.timestamp()), 1)
            self.assertEqual([event["msg_id"] for event in store.recent_events()], ["after", "keep"])
            self.assertEqual(store.get_event(1), fresh)
            self.assertIsNone(store.get_event(2))

    def test_get_event_uses_restored_record_positions_after_clear_and_reload(self):
        with tempfile.TemporaryDirectory() as folder:
            log_path = Path(folder) / "relay.jsonl"
            store = relay_receiver.RelayEventStore(log_path, max_recent=1)
            store.record_event(_text("first", "第一条"), client_ip="127.0.0.1")
            store.record_event(_text("second", "第二条"), client_ip="127.0.0.1")
            reversed_snapshot = b"".join(reversed(store.snapshot_bytes().splitlines(keepends=True)))

            self.assertEqual(store.get_event(1)["content"], "第一条")
            self.assertEqual(store.clear_all(), 2)
            self.assertIsNone(store.get_event(1))
            self.assertEqual(store.restore_bytes(reversed_snapshot), 2)

            restarted = relay_receiver.RelayEventStore(log_path, max_recent=1)
            self.assertEqual(restarted.recent_events(), [restarted.get_event(1)])
            self.assertEqual(restarted.get_event(2)["content"], "第二条")
            self.assertEqual(restarted.record_event(_text("second"), client_ip="127.0.0.1"), (True, 2))

    def test_journal_tail_discards_incomplete_line_and_accepts_next_callback(self):
        with tempfile.TemporaryDirectory() as folder:
            log_path = Path(folder) / "relay.jsonl"
            store = relay_receiver.RelayEventStore(log_path)
            self.assertEqual(store.record_event(_text("first"), client_ip="127.0.0.1"), (False, 1))
            with log_path.open("ab") as log:
                log.write(b'{"seq":2,"msg_id":"incomplete')
            store = relay_receiver.RelayEventStore(log_path)
            self.assertEqual(store.record_event(_text("second"), client_ip="127.0.0.1"), (False, 2))
            self.assertEqual([json.loads(line)["msg_id"] for line in log_path.read_bytes().splitlines()], ["first", "second"])
