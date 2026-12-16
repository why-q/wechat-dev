import asyncio
from pathlib import Path
import tempfile
import threading
import unittest

from support_backend.db import SupportStore
from support_backend.filters import classify_message
from support_backend.pipeline import SupportPipeline


class ShadowReplyDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.now = 1_800_000_000.0
        self.store = SupportStore(self.path / "support.db", clock=lambda: self.now)
        self.addCleanup(self.store.close)
        self.args = {
            "account_id": "library",
            "reader_id": "reader",
            "trigger_kind": "preset_exact",
            "content": "图书馆 22:00 闭馆。",
        }
        self.reply_id = self.store.record_outbound_reply(
            **self.args, trigger_ref_id=None, status="shadow", delivery_mode="shadow",
        )

    async def deliver(self, send):
        return await SupportPipeline(self.store, send_text_fn=send).deliver_shadow_reply(
            **self.args, reply_id=self.reply_id, operator_username="librarian",
        )

    def reply(self):
        return self.store.list_outbound_replies(limit=1)[0]

    def start_delivery(self):
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()
        sends = []

        def send(reader, content):
            sends.append((reader, content))
            loop.call_soon_threadsafe(started.set)
            if not release.wait(2):
                raise TimeoutError("test did not release transport")
            return {"ok": True, "errcode": 0}

        task = asyncio.create_task(self.deliver(send))
        return task, started, release, sends

    async def test_only_one_confirmation_can_send_the_same_draft(self):
        first, started, release, sends = self.start_delivery()
        try:
            await asyncio.wait_for(started.wait(), 2)
            second = await self.deliver(lambda *args: sends.append(args) or {"ok": True})
            self.assertFalse(second["ok"])
            self.assertEqual(second["status"], "sending")
        finally:
            release.set()
            result = await first
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "sent")
        self.assertEqual(sends, [("reader", self.args["content"])])
        reply = self.reply()
        self.assertEqual(reply["status"], "sent")
        self.assertEqual(reply["operator_username"], "librarian")

    async def test_explicit_rejection_leaves_draft_retryable(self):
        rejected = await self.deliver(lambda *_: {"ok": False, "errcode": 45015})
        self.assertFalse(rejected["ok"])
        self.assertEqual(rejected["status"], "shadow")
        self.assertEqual(self.reply()["status"], "shadow")
        sent = await self.deliver(lambda *_: {"ok": True, "errcode": 0})
        self.assertTrue(sent["ok"])
        self.assertEqual(self.reply()["status"], "sent")

    async def test_attempt_in_new_reply_window_reserves_quota_until_rejected(self):
        self.now += 60
        question = "图书馆几点闭馆？"
        self.store.ingest_event({
            "to_user": "library", "from_user": "reader", "msg_type": "text",
            "msg_id": "new-window", "content": question,
        }, classify_message("text", question))
        quotas_during_send = []

        def reject(*_):
            quotas_during_send.append(self.store.get_reader_reply_quota("library", "reader"))
            return {"ok": False, "errcode": 45015}

        rejected = await self.deliver(reject)
        self.assertEqual(rejected["status"], "shadow")
        self.assertEqual(quotas_during_send[0]["remaining_quota"], 4)
        self.assertEqual(quotas_during_send[0]["sent_in_window"], 0)
        self.assertEqual(self.store.get_reader_reply_quota("library", "reader")["remaining_quota"], 5)

        retry = await self.deliver(lambda *_: {"ok": False})
        self.assertEqual(retry["status"], "unknown")
        quota = self.store.get_reader_reply_quota("library", "reader")
        self.assertEqual(quota["remaining_quota"], 4)
        self.assertEqual(quota["sent_in_window"], 0)

    async def test_transport_failure_blocks_retry(self):
        sends = []

        def interrupted(reader, content):
            sends.append((reader, content))
            raise TimeoutError("response lost")

        result = await self.deliver(interrupted)
        retry = await self.deliver(interrupted)
        for attempt in (result, retry):
            self.assertFalse(attempt["ok"])
            self.assertEqual(attempt["status"], "unknown")
        self.assertEqual(self.reply()["status"], "unknown")
        self.assertEqual(sends, [("reader", self.args["content"])])

    async def test_failure_without_rejection_code_is_unconfirmed(self):
        result = await self.deliver(lambda *_: {"ok": False})
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(self.reply()["status"], "unknown")

    async def test_cancelled_request_keeps_delivery_unconfirmed(self):
        delivery, started, release, _ = self.start_delivery()
        try:
            await asyncio.wait_for(started.wait(), 2)
            delivery.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await delivery
            self.assertEqual(self.reply()["status"], "unknown")
        finally:
            release.set()

    async def test_startup_recovery_wins_over_late_confirmation(self):
        delivery, started, release, _ = self.start_delivery()
        try:
            await asyncio.wait_for(started.wait(), 2)
            self.store.recover_pending_outbound_replies()
        finally:
            release.set()
            result = await delivery
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(self.reply()["status"], "unknown")

    async def test_restore_blocks_confirmation_for_a_restored_claim(self):
        delivery, started, release, _ = self.start_delivery()
        try:
            await asyncio.wait_for(started.wait(), 2)
            backup = self.path / "backup.db"
            self.store.export_sqlite_backup(backup)
            self.store.restore_from_sqlite(backup)
        finally:
            release.set()
            result = await delivery
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "unknown")
        self.assertNotEqual(self.reply()["status"], "sent")
        self.assertEqual(self.reply()["operator_username"], "")
