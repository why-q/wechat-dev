"""Ordering and persistence regressions for librarian replies."""

import asyncio
import sqlite3
import tempfile
import threading
import unittest
from contextlib import asynccontextmanager, closing
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi import FastAPI

from support_backend import SupportPipeline, SupportStore
from support_backend.auth import DEPARTMENT_LABELS
from support_backend.dashboard import create_dashboard_router
from support_backend.media import recover_pending_uploads
from test_multimodal_store_pipeline import _PNG_BYTES, _image_payload, _text_payload


class StaffSendOrderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = self.enterContext(SupportStore(root / "support.sqlite", clock=lambda: 1_800_000_000.0))
        self.pipeline = SupportPipeline(self.store)
        initial = self.pipeline.ingest_sync(_text_payload("人工", msg_id="initial"))
        self.initial_event_seq = initial.seq
        self.case_id = initial.staff_case_id
        self.assertIsNotNone(self.case_id)
        self.target = {
            "account_id": "gh_lib", "reader_id": "openid_reader_1", "case_id": self.case_id,
            "trigger_ref_id": self.case_id, "trigger_kind": "staff_case_reply",
        }

    def _blocked_sender(self):
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()

        def send(*_):
            loop.call_soon_threadsafe(started.set)
            if not release.wait(5):
                raise TimeoutError("test did not release send")
            return {"ok": True}

        return started, release, send

    def _case(self):
        return self.store.get_staff_case_with_messages(self.case_id)

    async def test_cancelled_text_blocks_ordinary_transfer(self):
        started, release, self.pipeline.send_text_fn = self._blocked_sender()
        app = FastAPI()
        app.state.support_pipeline = self.pipeline
        app.include_router(create_dashboard_router(admin_password="test-admin-password", public_origin="https://example.test"))
        current = self.store.get_staff_case_target(self.case_id)
        assert current is not None
        source = current["department"]
        destination = "circulation" if source != "circulation" else next(
            d for d in DEPARTMENT_LABELS if d != "circulation"
        )
        reason = "需要核实" if source != "circulation" else ""
        transfer_started = asyncio.Event()
        acquire = self.pipeline.reader_reply_locks.acquire

        @asynccontextmanager
        async def observe_transfer(*args):
            transfer_started.set()
            async with acquire(*args):
                yield

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://example.test",
            auth=("admin", "test-admin-password"), headers={"origin": "https://example.test"},
        ) as client:
            reply = asyncio.create_task(client.post(
                f"/dashboard/librarian/cases/{self.case_id}/reply",
                data={"reply_text": "旧回复", "reader_event_snapshot": str(self.initial_event_seq)},
            ))
            transfer = None
            try:
                await asyncio.wait_for(started.wait(), 2)
                reply.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(asyncio.shield(reply), 2)
                with patch.object(self.pipeline.reader_reply_locks, "acquire", observe_transfer):
                    transfer = asyncio.create_task(client.post(
                        f"/dashboard/librarian/cases/{self.case_id}/transfer",
                        data={
                            "expected_department": source,
                            "expected_version": str(current["transfer_version"]),
                            "target_department": destination,
                            "reason": reason,
                        },
                    ))
                    await asyncio.wait_for(transfer_started.wait(), 2)
                    self.assertEqual(self._case()["department"], source)
                    self.assertEqual(self.store.list_outbound_replies()[0]["status"], "unknown")
            finally:
                release.set()
                await asyncio.gather(reply, return_exceptions=True)
                if transfer is not None:
                    moved = await asyncio.wait_for(transfer, 2)
            self.assertIn("result=transferred", moved.headers["location"])
            self.assertEqual(self._case()["department"], destination)

    async def test_cancelled_image_blocks_next_reply(self):
        started, release, send = self._blocked_sender()
        queued = asyncio.Event()

        def send_image(*args, before_send):
            if before_send():
                return send(*args)
            return {"ok": False}

        async def send_next():
            queued.set()
            return await self.pipeline.deliver_staff_reply(**self.target, content="下一次回复")

        self.pipeline.send_image_fn = send_image
        self.pipeline.send_text_fn = lambda *_: {"ok": True}
        reply = asyncio.create_task(self.pipeline.deliver_staff_image_reply(**self.target, image_bytes=_PNG_BYTES))
        next_reply = None
        try:
            await asyncio.wait_for(started.wait(), 2)
            reply.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(reply), 2)
            next_reply = asyncio.create_task(send_next())
            await asyncio.wait_for(queued.wait(), 2)
            self.assertEqual([r["status"] for r in self.store.list_outbound_replies()], ["unknown"])
        finally:
            release.set()
            await asyncio.gather(reply, return_exceptions=True)
            if next_reply is not None:
                new_delivery = await asyncio.wait_for(next_reply, 2)
        self.assertTrue(new_delivery["ok"])
        self.assertEqual([r["status"] for r in self.store.list_outbound_replies()], ["sent", "unknown"])

    async def test_incoming_image_keeps_case_open_after_old_text_succeeds(self):
        started, release, self.pipeline.send_text_fn = self._blocked_sender()
        reply = asyncio.create_task(self.pipeline.deliver_staff_reply(**self.target, content="旧文字回复"))
        try:
            await asyncio.wait_for(started.wait(), 2)
            followup = self.pipeline.ingest_sync(_image_payload(msg_id="new-image"))
            self.assertEqual(followup.staff_case_id, self.case_id)
        finally:
            release.set()
            delivery = await asyncio.wait_for(reply, 2)
        self.assertTrue(delivery["ok"])
        self.assertEqual(self._case()["status"], "open")
        self.assertEqual([m["content"] for m in self._case()["messages"] if m["sender_role"] == "staff"], ["旧文字回复"])
        fresh = await self.pipeline.deliver_staff_reply(**self.target, content="针对新图片的回复")
        self.assertTrue(fresh["ok"])
        self.assertEqual(self._case()["status"], "replied")

    async def test_case_reply_route_reports_reader_followup_and_keeps_campus_notice(self):
        app = FastAPI()
        app.state.support_pipeline = self.pipeline
        app.include_router(create_dashboard_router(admin_password="test-admin-password", public_origin="https://example.test"))
        self.pipeline.send_text_fn = lambda *_: {"ok": True}
        payload = _text_payload("校区查询", msg_id="campus-source", reader="campus-reader")
        inbound = self.pipeline.ingest_sync(payload)
        campus_case = self.store.create_campus_case(
            account_id="gh_lib", reader_id="campus-reader", summary="校区查询",
            latest_message="校区查询", source_event_seq=inbound.seq, needs_campus=True,
        )
        self.assertIsNotNone(campus_case)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://example.test",
            auth=("admin", "test-admin-password"), headers={"origin": "https://example.test"},
        ) as client:
            campus = await client.post(
                f"/dashboard/librarian/cases/{campus_case.case_id}/reply",
                data={"reply_text": "请问具体校区", "reader_event_snapshot": str(inbound.seq)},
                headers={"accept": "application/json"},
            )
            self.assertEqual(campus.json()["result"], "replied-campus-pending")
            self.assertEqual(campus.json()["message"], "微信回复已发送，工单仍待校区确认。")

            started, release, self.pipeline.send_text_fn = self._blocked_sender()
            reply = asyncio.create_task(client.post(
                f"/dashboard/librarian/cases/{self.case_id}/reply",
                data={"reply_text": "旧回复", "reader_event_snapshot": str(self.initial_event_seq)},
                headers={"accept": "application/json"},
            ))
            try:
                await asyncio.wait_for(started.wait(), 2)
                followup = self.pipeline.ingest_sync(_image_payload(msg_id="route-followup"))
                self.assertEqual(followup.staff_case_id, self.case_id)
            finally:
                release.set()
                response = await asyncio.wait_for(reply, 2)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["result"], "reply-sent-followup")
        self.assertEqual(response.json()["message"], "微信回复已发送；读者有新消息，工单仍待跟进。")
        self.assertEqual(self._case()["status"], "open")

    def test_version_19_database_and_backup_migrate_reader_snapshot_column(self):
        root = self.store.db_path.parent
        legacy_path = root / "schema-19.sqlite"
        backup_path = root / "schema-19-backup.sqlite"
        legacy = SupportStore(legacy_path)
        try:
            legacy.record_outbound_reply(
                account_id="gh_lib", reader_id="legacy-reader", trigger_kind="staff_dashboard_reply",
                trigger_ref_id=None, content="legacy reply", delivery_mode="direct_https", status="sent",
            )
            legacy._conn.execute("ALTER TABLE outbound_replies DROP COLUMN outbox_reader_event_seq")
            legacy._conn.execute("UPDATE schema_meta SET value = '19' WHERE key = 'schema_version'")
            legacy._conn.commit()
            with closing(sqlite3.connect(backup_path)) as backup:
                legacy._conn.backup(backup)
                backup.commit()
        finally:
            legacy.close()

        with SupportStore(legacy_path) as migrated:
            columns = {row["name"] for row in migrated._conn.execute("PRAGMA table_info(outbound_replies)")}
            self.assertIn("outbox_reader_event_seq", columns)
            old = migrated._conn.execute(
                "SELECT outbox_reader_event_seq FROM outbound_replies WHERE reader_id = 'legacy-reader'"
            ).fetchone()
            self.assertIsNone(old["outbox_reader_event_seq"])
            snapshot_id = migrated.record_outbound_reply(
                account_id="gh_lib", reader_id="legacy-reader", trigger_kind="staff_dashboard_reply",
                trigger_ref_id=None, content="new reply", delivery_mode="direct_https", status="sending",
                outbox_reader_event_seq=42,
            )
            self.assertEqual(migrated._conn.execute(
                "SELECT outbox_reader_event_seq FROM outbound_replies WHERE reply_id = ?", (snapshot_id,),
            ).fetchone()[0], 42)

        self.store.restore_from_sqlite(backup_path)
        columns = {row["name"] for row in self.store._conn.execute("PRAGMA table_info(outbound_replies)")}
        self.assertIn("outbox_reader_event_seq", columns)
        old = self.store._conn.execute(
            "SELECT outbox_reader_event_seq FROM outbound_replies WHERE reader_id = 'legacy-reader'"
        ).fetchone()
        self.assertIsNone(old["outbox_reader_event_seq"])


    async def test_all_images_use_the_snapshot_at_start_of_request(self):
        started, release, send = self._blocked_sender()

        def send_image(reader, data, filename, mime, *, before_send):
            if before_send():
                return send() if filename == "first.png" else {"ok": True}
            return {"ok": False}

        self.pipeline.send_image_fn = send_image
        reply = asyncio.create_task(self.pipeline.deliver_staff_multimodal_reply(
            **self.target, images=[("first.png", _PNG_BYTES), ("second.png", _PNG_BYTES)],
        ))
        try:
            await asyncio.wait_for(started.wait(), 2)
            followup = self.pipeline.ingest_sync(_text_payload("补充一下，还是不行", msg_id="new-text"))
            self.assertEqual(self.store.flush_batch(followup.batch.batch_id).staff_case_id, self.case_id)
        finally:
            release.set()
            delivery = await asyncio.wait_for(reply, 2)
        self.assertTrue(delivery["ok"])
        case = self._case()
        self.assertEqual(case["status"], "open")
        self.assertEqual(case["latest_message"], "补充一下，还是不行")
        attachments = [m["attachment"]["attachment_id"] for m in case["messages"] if m["sender_role"] == "staff"]
        self.assertEqual(attachments, [r["attachment_id"] for r in delivery["image_results"]])

    async def test_timeline_failure_cannot_leave_a_committed_image_attachment(self):
        self.pipeline.send_image_fn = lambda *_: {"ok": True}
        self.store._conn.execute("""
            CREATE TEMP TRIGGER cannot_write_image_timeline BEFORE INSERT ON staff_case_messages
            WHEN NEW.sender_role = 'staff' AND NEW.attachment_id IS NOT NULL
            BEGIN SELECT RAISE(ABORT, 'image timeline write interrupted'); END
        """)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "image timeline write interrupted"):
            await self.pipeline.deliver_staff_image_reply(**self.target, image_bytes=_PNG_BYTES)
        self.assertEqual(self.store.list_outbound_replies()[0]["status"], "sending")
        self.assertEqual(self._case()["status"], "open")
        self.assertEqual(self.store.list_retained_media_storage_names(), [])
        media = self.store.media_store
        recover_pending_uploads(media.root_dir, self.store.list_retained_media_storage_names)
        self.assertEqual(list(media.root_dir.glob("*.png")), [])

        self.store._conn.execute("DROP TRIGGER cannot_write_image_timeline")
        delivery = await self.pipeline.deliver_staff_image_reply(**self.target, image_bytes=_PNG_BYTES)
        self.assertTrue(delivery["ok"])
        message = self._case()["messages"][-1]
        self.assertEqual(message["attachment"]["attachment_id"], delivery["attachment_id"])
        attachment = self.store.get_media_attachment(delivery["attachment_id"])
        self.assertEqual(attachment["reply_id"], delivery["reply_id"])
        self.assertEqual(media.read_bytes(attachment["storage_name"]), _PNG_BYTES)
        self.assertEqual((media.root_dir / attachment["storage_name"]).stat().st_nlink, 1)
