"""Crash recovery for acknowledged WeChat callbacks with unstarted side effects."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from test_support_backend import _async_asgi_request, relay_receiver
from support_backend import SCHEMA_VERSION, SupportPipeline, SupportStore
from support_backend.filters import (
    EMERGENCY_CONTACT_REPLY,
    FEEDBACK_RECEIVED_REPLY,
    GRAY_ENROLL_ADDED_REPLY,
    GRAY_ENROLL_REMOVED_REPLY,
    GREETING_REPLY,
    HUMAN_HANDOFF_REPLY,
)

_PNG = b"\x89PNG\r\n\x1a\n" + b"I" * 40
_PIC_URL = "https://mmbiz.qpic.cn/test-image/0"
_GRAY_KEYWORD = "仅供测试的灰度口令"


def _text(msg_id, content="你好", *, reader="reader"):
    return {"to_user": "lib", "from_user": reader, "msg_type": "text", "msg_id": msg_id, "content": content}


def _image(msg_id):
    return {**_text(msg_id), "msg_type": "image", "media_id": "wx-" + msg_id, "pic_url": _PIC_URL}


class InboundDeliveryRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.db_path = self.root / "support.sqlite"
        self.relay_store = relay_receiver.RelayEventStore(self.root / "relay.jsonl")
        self.sent = []
        self.fetched = []

    def _send(self, reader, text):
        self.sent.append((reader, text))
        return {"ok": True}

    def _fetch(self, media_id, url):
        self.fetched.append((media_id, url))
        return _PNG

    @contextmanager
    def _pipeline(self, *, send=None, fetch=None):
        with closing(SupportStore(self.db_path)) as store:
            yield SupportPipeline(
                store, send_text_fn=send or self._send, fetch_media_fn=fetch or self._fetch,
                auto_reply_enabled=True, gray_enroll_keyword=_GRAY_KEYWORD,
                auto_reply_allowlist=("reader", "handoff", "emergency", "feedback", "greeting"),
            )

    async def _acknowledge_without_running(self, pipeline, *payloads):
        queued = []
        with (
            patch.object(relay_receiver, "_effective_ingest_token", return_value="test-ingest-token"),
            patch.object(relay_receiver, "_verify_cloud_headers"),
            patch.object(relay_receiver, "_get_store", return_value=self.relay_store),
            patch.object(relay_receiver, "_get_support_pipeline", return_value=pipeline),
            patch.object(relay_receiver, "_DIRECT_ECHO_TEXT", ""),
            patch.object(relay_receiver.BackgroundTasks, "add_task", side_effect=lambda *args: queued.append(args)),
        ):
            for payload in payloads:
                status, body = await _async_asgi_request(
                    relay_receiver.app, "POST", "/relay/wechat",
                    headers={"authorization": "Bearer test-ingest-token", "content-type": "application/json"},
                    body=json.dumps(payload).encode(),
                )
                self.assertEqual(status, 200)
                self.assertTrue(json.loads(body)["accepted"])
        return queued

    async def _recover(self, pipeline):
        await pipeline.start()
        try:
            await pipeline.wait_for_idle()
        finally:
            await pipeline.stop()

    async def test_acknowledged_direct_replies_recover_after_restart(self):
        gray_add = _text("gray-add", _GRAY_KEYWORD, reader="gray")
        with self._pipeline() as before:
            await self._acknowledge_without_running(
                before, gray_add, gray_add, _text("gray-remove", _GRAY_KEYWORD, reader="gray"),
                _text("handoff", "人工", reader="handoff"), _text("handoff-followup", "人工", reader="handoff"),
                _text("emergency", "我被锁在图书馆了。", reader="emergency"),
                _text("feedback", "建议二楼多加电源插座", reader="feedback"),
                _text("greeting", reader="greeting"), _text("shadow", reader="shadow"),
            )
            self.assertEqual(before.store.list_outbound_replies(), [])
            self.assertFalse(before.store.is_allowlisted("lib", "gray"))

        with self._pipeline() as after:
            await self._recover(after)
            self.assertEqual(self.sent, [
                ("gray", GRAY_ENROLL_ADDED_REPLY), ("gray", GRAY_ENROLL_REMOVED_REPLY),
                ("handoff", HUMAN_HANDOFF_REPLY), ("emergency", EMERGENCY_CONTACT_REPLY),
                ("feedback", FEEDBACK_RECEIVED_REPLY), ("greeting", GREETING_REPLY),
            ])
            replies = after.store.list_outbound_replies()
            self.assertCountEqual(
                [(row["trigger_kind"], row["status"]) for row in replies],
                [(kind, "sent") for kind in ("gray_enroll", "gray_enroll", "fallback_staff", "emergency", "feedback", "greeting")]
                + [("greeting", "shadow")],
            )
        with self._pipeline() as restarted:
            await self._recover(restarted)
            self.assertEqual(len(self.sent), 6)
            self.assertEqual(restarted.store.list_outbound_replies(), replies)

    async def test_acknowledged_image_recovers_after_restart(self):
        with self._pipeline() as before:
            [(_, result, _)] = await self._acknowledge_without_running(before, _image("image"))
            attachment_id = result.pending_media_attachment_id
            self.assertEqual(self.fetched, [])

        for _ in range(2):
            with self._pipeline() as after:
                await self._recover(after)
                self.assertEqual(self.fetched, [("wx-image", _PIC_URL)])
                attachment = after.store.get_media_attachment(attachment_id)
                self.assertEqual(attachment["fetch_status"], "ready")
                self.assertEqual(after.store.media_store.read_bytes(attachment["storage_name"]), _PNG)

    async def test_image_burst_uses_bounded_workers(self):
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()

        def fetch(media_id, url):
            result = self._fetch(media_id, url)
            loop.call_soon_threadsafe(started.set)
            release.wait(timeout=5)
            return result

        backlog = [_image(f"startup-{i}") for i in range(4)]
        live = [_image(f"callback-{i}") for i in range(8)]
        with self._pipeline(fetch=fetch) as pipeline:
            await self._acknowledge_without_running(pipeline, *backlog)
            await pipeline.start()
            requests = []
            try:
                await asyncio.wait_for(started.wait(), timeout=2)
                with (
                    patch.object(relay_receiver, "_effective_ingest_token", return_value="test-ingest-token"),
                    patch.object(relay_receiver, "_verify_cloud_headers"),
                    patch.object(relay_receiver, "_get_store", return_value=self.relay_store),
                    patch.object(relay_receiver, "_get_support_pipeline", return_value=pipeline),
                ):
                    requests = [asyncio.create_task(_async_asgi_request(
                        relay_receiver.app, "POST", "/relay/wechat",
                        headers={"authorization": "Bearer test-ingest-token", "content-type": "application/json"},
                        body=json.dumps(payload).encode(),
                    )) for payload in [*live, live[0]]]
                    _, waiting = await asyncio.wait(requests, timeout=2)
                    self.assertLessEqual(len(self.fetched), 2)
                    self.assertFalse(waiting, "ASGI callbacks still waiting on media downloads")
                    responses = [task.result() for task in requests]
                self.assertTrue(all(status == 200 and json.loads(body)["accepted"] for status, body in responses))
                self.assertEqual(sum(json.loads(body)["duplicate"] for _, body in responses), 1)
                release.set()
                await pipeline.wait_for_idle()
                self.assertCountEqual(self.fetched, [(p["media_id"], _PIC_URL) for p in [*backlog, *live]])
                with closing(sqlite3.connect(self.db_path)) as db:
                    self.assertCountEqual(
                        db.execute("SELECT wechat_media_id, fetch_status FROM media_attachments").fetchall(),
                        [(p["media_id"], "ready") for p in [*backlog, *live]],
                    )
            finally:
                release.set()
                if requests:
                    await asyncio.gather(*requests, return_exceptions=True)
                await pipeline.stop()

    async def test_image_backlog_survives_stop_and_restart(self):
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()
        attempted = []

        def fetch(media_id, _url):
            attempted.append(media_id)
            loop.call_soon_threadsafe(started.set)
            release.wait(timeout=5)
            return _PNG

        images = [_image(f"stop-{i}") for i in range(5)]
        with self._pipeline(fetch=fetch) as before:
            queued = await self._acknowledge_without_running(before, *images)
            await before.start()
            try:
                await asyncio.wait_for(started.wait(), timeout=2)
                await asyncio.wait_for(before.stop(drain_timeout_seconds=0), timeout=2)
                self.assertGreaterEqual(len(attempted), 1)
                self.assertLessEqual(len(attempted), 2)
                for _, result, _ in queued:
                    self.assertEqual(
                        before.store.get_media_attachment(result.pending_media_attachment_id)["fetch_status"], "pending"
                    )
            finally:
                release.set()
                await before.stop()

        with self._pipeline() as restarted:
            await self._recover(restarted)
            self.assertCountEqual(self.fetched, [(p["media_id"], _PIC_URL) for p in images])
            for _, result, _ in queued:
                attachment = restarted.store.get_media_attachment(result.pending_media_attachment_id)
                self.assertEqual(attachment["fetch_status"], "ready")
                self.assertEqual(restarted.store.media_store.read_bytes(attachment["storage_name"]), _PNG)

    async def test_stop_finishes_active_image_and_leaves_queued_image_for_restart(self):
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()

        def fetch(media_id, url):
            result = self._fetch(media_id, url)
            loop.call_soon_threadsafe(started.set)
            release.wait(timeout=5)
            return result

        with self._pipeline(fetch=fetch) as pipeline:
            [(_, active, _), (_, queued, _)] = await self._acknowledge_without_running(
                pipeline, _image("active-on-stop"), _image("queued-on-stop"),
            )
            await pipeline.start()
            try:
                await asyncio.wait_for(started.wait(), timeout=2)
                stopping = asyncio.create_task(pipeline.stop())
                await asyncio.sleep(0)
                release.set()
                await asyncio.wait_for(stopping, timeout=2)
                self.assertEqual(self.fetched, [("wx-active-on-stop", _PIC_URL)])
                self.assertEqual(pipeline.store.get_media_attachment(active.pending_media_attachment_id)["fetch_status"], "ready")
                self.assertEqual(pipeline.store.get_media_attachment(queued.pending_media_attachment_id)["fetch_status"], "pending")
            finally:
                release.set()
                await pipeline.stop()

        with self._pipeline() as restarted:
            await self._recover(restarted)
            self.assertEqual(self.fetched, [("wx-active-on-stop", _PIC_URL), ("wx-queued-on-stop", _PIC_URL)])
            self.assertEqual(restarted.store.get_media_attachment(queued.pending_media_attachment_id)["fetch_status"], "ready")

    async def test_failed_clear_keeps_claimed_image_available_without_restart(self):
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()

        def fetch(media_id, url):
            loop.call_soon_threadsafe(started.set)
            release.wait(timeout=5)
            return self._fetch(media_id, url)

        with self._pipeline(fetch=fetch) as pipeline:
            [(_, image, _)] = await self._acknowledge_without_running(pipeline, _image("kept"))
            await pipeline.start()
            try:
                await asyncio.wait_for(started.wait(), timeout=2)
                with patch.object(pipeline.store, "clear_operational_history", side_effect=OSError("busy")):
                    with self.assertRaisesRegex(OSError, "busy"):
                        await pipeline.clear_operational_history()
                release.set()
                await pipeline.wait_for_idle()
                attachment = pipeline.store.get_media_attachment(image.pending_media_attachment_id)
                self.assertEqual(attachment["fetch_status"], "ready")
                self.assertEqual(pipeline.store.media_store.read_bytes(attachment["storage_name"]), _PNG)
            finally:
                release.set()
                await pipeline.stop()

    async def test_new_image_waits_for_cancelled_download_to_release_worker(self):
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()

        def fetch(media_id, url):
            result = self._fetch(media_id, url)
            if media_id == "wx-old-active":
                loop.call_soon_threadsafe(started.set)
                release.wait(timeout=5)
            return result

        with self._pipeline(fetch=fetch) as pipeline:
            await self._acknowledge_without_running(pipeline, _image("old-active"), _image("old-queued"))
            await pipeline.start()
            try:
                await asyncio.wait_for(started.wait(), timeout=2)
                await pipeline.clear_operational_history()
                [(dispatch, result, payload)] = await self._acknowledge_without_running(pipeline, _image("new"))
                await dispatch(result, payload)
                with self.assertRaises(asyncio.TimeoutError):
                    await pipeline.wait_for_idle(timeout=0.05)
                self.assertEqual(self.fetched, [("wx-old-active", _PIC_URL)])
                release.set()
                await pipeline.wait_for_idle()
                self.assertEqual(self.fetched, [("wx-old-active", _PIC_URL), ("wx-new", _PIC_URL)])
                attachment = pipeline.store.get_media_attachment(result.pending_media_attachment_id)
                self.assertEqual(attachment["fetch_status"], "ready")
                self.assertEqual(pipeline.store.media_store.list_existing_files(), [attachment["storage_name"]])
            finally:
                release.set()
                await pipeline.stop()

    async def test_reply_waiting_for_executor_recovers_after_restart(self):
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        queued = asyncio.Event()
        release = threading.Event()

        class Templates:
            def get_builtin_reply(self, _template_id):
                # Occupy the only worker before the callback can submit the send.
                loop.run_in_executor(None, release.wait, 5)
                loop.call_soon(queued.set)
                return GREETING_REPLY

        with closing(SupportStore(self.db_path)) as store:
            pipeline = SupportPipeline(
                store, send_text_fn=self._send, auto_reply_enabled=True,
                gray_enroll_keyword="", responder=Templates(),
            )
            [(dispatch, result, payload)] = await self._acknowledge_without_running(pipeline, _text("queued"))
            task = asyncio.create_task(dispatch(result, payload))
            try:
                await asyncio.wait_for(queued.wait(), timeout=2)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertEqual(self.sent, [])
            finally:
                release.set()
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

        with self._pipeline() as restarted:
            await self._recover(restarted)
            self.assertEqual(self.sent, [("reader", GREETING_REPLY)])

    async def _interrupt_inflight_callback(self, payload):
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()

        def _pause_after_attempt(attempt):
            def run(*args):
                result = attempt(*args)
                loop.call_soon_threadsafe(started.set)
                release.wait(timeout=5)
                return result
            return run

        with self._pipeline(send=_pause_after_attempt(self._send), fetch=_pause_after_attempt(self._fetch)) as before:
            [(dispatch, result, received)] = await self._acknowledge_without_running(before, payload)
            first = asyncio.create_task(dispatch(result, received))
            try:
                await asyncio.wait_for(started.wait(), timeout=2)
                # A second connection must not claim work already in flight.
                with self._pipeline() as racing:
                    await racing.process_ingest_side_effects(result, received)
                first.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await first
            finally:
                release.set()
                if not first.done():
                    first.cancel()
                    await asyncio.gather(first, return_exceptions=True)
            return result

    async def test_claimed_reply_remains_unknown_without_resending(self):
        await self._interrupt_inflight_callback(_text("unknown-send"))
        with self._pipeline() as restarted:
            await self._recover(restarted)
            replies = restarted.store.list_outbound_replies()
            self.assertEqual([(row["trigger_kind"], row["status"]) for row in replies], [("greeting", "unknown")])
        self.assertEqual(self.sent, [("reader", GREETING_REPLY)])

    async def test_claimed_image_recovers_after_restart(self):
        result = await self._interrupt_inflight_callback(_image("interrupted-fetch"))
        download = ("wx-interrupted-fetch", _PIC_URL)
        self.assertEqual(self.fetched, [download])

        for _ in range(2):
            with self._pipeline() as restarted:
                await self._recover(restarted)
                attachment = restarted.store.get_media_attachment(result.pending_media_attachment_id)
                self.assertEqual(attachment["fetch_status"], "ready")
                self.assertEqual(restarted.store.media_store.read_bytes(attachment["storage_name"]), _PNG)
                self.assertEqual(self.fetched, [download, download])

    async def test_media_download_retries_only_transient_errors_once(self):
        attempts = []

        def fetch(media_id, _url):
            attempts.append(media_id)
            if media_id == "wx-invalid":
                raise ValueError("invalid media")
            if media_id == "wx-offline" or attempts.count(media_id) == 1:
                raise TimeoutError
            return _PNG

        with self._pipeline() as before:
            queued = await self._acknowledge_without_running(
                before, _image("interrupted"), _image("offline"), _image("invalid"),
            )
        for _ in range(2):
            with self._pipeline(fetch=fetch) as restarted:
                await self._recover(restarted)
                statuses = [
                    restarted.store.get_media_attachment(result.pending_media_attachment_id)["fetch_status"]
                    for _, result, _ in queued
                ]
                self.assertEqual(statuses, ["ready", "failed", "failed"])
                self.assertEqual(
                    attempts, ["wx-interrupted", "wx-interrupted", "wx-offline", "wx-offline", "wx-invalid"],
                )

    async def test_backup_restore_does_not_replay_inbound_work(self):
        with self._pipeline() as pipeline:
            delayed = await self._acknowledge_without_running(pipeline, _text("past", "人工"), _image("old-image"))
            backup = self.root / "backup.sqlite"
            pipeline.store.export_sqlite_backup(backup)
            restored = await pipeline.restore_from_sqlite(backup)
            self.assertEqual(restored["inbound_events"], 2)
            self.assertEqual(restored["staff_cases"], 1)
            for dispatch, *args in delayed:
                await dispatch(*args)

        with self._pipeline() as restarted:
            await self._recover(restarted)
            self.assertEqual(self.sent, [])
            self.assertEqual(self.fetched, [])
            _, image_result, _ = delayed[1]
            old_image = restarted.store.get_media_attachment(image_result.pending_media_attachment_id)
            self.assertEqual(old_image["fetch_status"], "expired")
            for payload in (_text("during-takeover"), _text("new-reply", reader="greeting"), _image("new-image")):
                await restarted.process_ingest_side_effects(restarted.ingest_sync(payload), payload)
            self.assertEqual(self.sent, [("greeting", GREETING_REPLY)])
            self.assertEqual(self.fetched, [("wx-new-image", _PIC_URL)])

    async def test_clear_does_not_recover_inbound_media(self):
        with self._pipeline() as before:
            [(dispatch, result, payload)] = await self._acknowledge_without_running(before, _image("clear-image"))
            await before.clear_operational_history()
            await dispatch(result, payload)

        with self._pipeline() as restarted:
            await self._recover(restarted)
            self.assertIsNone(restarted.store.get_media_attachment(result.pending_media_attachment_id))
            self.assertEqual(self.fetched, [])

    async def test_v17_upgrade_recovers_pending_images_without_resending_replies(self):
        legacy = _text("legacy-sent")
        with self._pipeline() as old:
            await old.process_ingest_side_effects(old.ingest_sync(legacy), legacy)
            await self._acknowledge_without_running(old, _text("legacy-unknown"), _image("legacy-image"))
        # Version 17 stored pending images but no markers for unstarted work.
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("DROP TABLE IF EXISTS pending_inbound_work")
            conn.execute("UPDATE schema_meta SET value = '17' WHERE key = 'schema_version'")

        with self._pipeline() as upgraded:
            await self._recover(upgraded)
            self.assertTrue(upgraded.ingest_sync(legacy).duplicate)
            self.assertEqual(upgraded.store.history_table_counts()["inbound_events"], 3)
            self.assertEqual(self.sent, [("reader", GREETING_REPLY)])
            self.assertEqual(self.fetched, [("wx-legacy-image", _PIC_URL)])
            await self._acknowledge_without_running(upgraded, _text("after-upgrade"), _image("after-upgrade-image"))

        with self._pipeline() as restarted:
            await self._recover(restarted)
            self.assertEqual(self.sent, [("reader", GREETING_REPLY)] * 2)
            self.assertEqual(self.fetched, [("wx-legacy-image", _PIC_URL), ("wx-after-upgrade-image", _PIC_URL)])
        with closing(sqlite3.connect(self.db_path)) as conn:
            version, = conn.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()
            self.assertEqual(version, str(SCHEMA_VERSION))
