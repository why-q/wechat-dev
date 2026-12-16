"""History maintenance must preserve staff feedback in a shared media directory."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
import json
from pathlib import Path
import tempfile
from threading import Event
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from fastapi import FastAPI

from support_backend import SupportStore
from support_backend.dashboard import create_dashboard_router
from support_backend.media import StaffFeedbackMediaStore
from test_media_upload_recovery import _start_relay
from test_staff_feedback_routes import _ASGIClient, _basic_auth, _build_multipart, _PNG_1X1


_READER_PNG = _PNG_1X1 + b"reader"
_ARCHIVE_PNG = _PNG_1X1 + b"archive"
_USER = "lib_test"
_PASSWORD = "SyntheticLibrarianPassword#1"


class SharedMediaHistoryTests(TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.root / "support.sqlite"
        self.feedback_media = StaffFeedbackMediaStore(self.root / "media")

    def _open_store(self) -> SupportStore:
        return self.enterContext(SupportStore(self.db, staff_feedback_media_store=self.feedback_media))

    def _feedback(self, store: SupportStore, *, pending: bool = False):
        media = store.staff_feedback_media_store
        assert media is not None
        saved = media.save_bytes(_PNG_1X1, original_filename="screenshot.png", pending=pending)
        return store.create_staff_feedback(
            category="bug", title="Test feedback", content="Screenshot",
            submitter_username=_USER, attachments=[asdict(saved)],
        )

    def _add_reader_image(self, store: SupportStore, *, data: bytes = _READER_PNG, name: str | None = None) -> str:
        media = store.media_store
        assert media is not None
        if name is None:
            name = media.save_bytes(data).storage_name
        else:
            media.restore_files({name: data}, clear_existing=False)
        store.create_outbound_image_attachment(
            account_id="synthetic", reader_id="synthetic-reader", mime_type="image/png",
            byte_size=len(data), storage_name=name, sha256="",
        )
        return name

    def _backup(self, *, name: str | None = None) -> tuple[Path, dict[str, bytes]]:
        path = self.root / "archive" / "support.sqlite"
        with SupportStore(path) as archive:
            name = self._add_reader_image(archive, data=_ARCHIVE_PNG, name=name)
        return path, {name: _ARCHIVE_PNG}

    def _client(self, store: SupportStore) -> _ASGIClient:
        store.create_dashboard_user(
            username=_USER, password=_PASSWORD, display_name="Test librarian", role="librarian", permissions=(),
        )
        app = FastAPI()
        app.state.support_store = store
        app.state.support_pipeline = SimpleNamespace(store=store)
        app.include_router(create_dashboard_router(
            admin_password="SyntheticAdminPassword#1", librarian_password=_PASSWORD,
            public_origin="https://dashboard.example",
        ))
        return _ASGIClient(app)

    def _submit(self, client: _ASGIClient) -> SimpleNamespace:
        body, content_type = _build_multipart(
            [("category", "bug"), ("title", "Test feedback"), ("content", "Screenshot")],
            [("attachments", "screenshot.png", "image/png", _PNG_1X1)],
        )
        return client.request("POST", "/dashboard/staff-feedback/submit", body=body, headers={
            "authorization": _basic_auth(_USER, _PASSWORD), "origin": "https://dashboard.example",
            "accept": "application/json", "content-type": content_type,
        })

    def _assert_submission(self, store: SupportStore, client: _ASGIClient, response: SimpleNamespace) -> None:
        self.assertEqual(response.status_code, 200, response.text)
        feedback = store.get_staff_feedback(json.loads(response.text)["feedback_id"])
        assert feedback is not None
        attachment, = feedback["attachments"]
        served = client.request("GET", f"/dashboard/staff-feedback/attachments/{attachment['attachment_id']}", headers={
            "authorization": _basic_auth(_USER, _PASSWORD),
        })
        self.assertEqual(served.status_code, 200)
        self.assertEqual(served.content, _PNG_1X1)

    def test_clear_deletes_reader_image_but_keeps_shared_feedback_image(self) -> None:
        store = self._open_store()
        feedback = self._feedback(store)
        old_name = self._add_reader_image(store)
        store.clear_operational_history()
        self.assertEqual(store.list_retained_media_storage_names(), [])
        self.assertFalse((self.feedback_media.root_dir / old_name).exists())
        self.assertEqual(store.get_staff_feedback(feedback["feedback_id"]), feedback)
        self.assertEqual((self.feedback_media.root_dir / feedback["attachments"][0]["storage_name"]).read_bytes(), _PNG_1X1)

    def test_restore_preserves_feedback_when_backup_uses_the_same_name(self) -> None:
        store = self._open_store()
        media = store.media_store
        assert media is not None
        feedback = self._feedback(store)
        feedback_name = feedback["attachments"][0]["storage_name"]
        old_name = self._add_reader_image(store)
        backup, files = self._backup(name=feedback_name)
        store.restore_from_sqlite(backup, media_files=files)
        restored_name, = store.list_retained_media_storage_names()
        self.assertNotEqual(restored_name, feedback_name)
        self.assertEqual(media.read_bytes(restored_name), _ARCHIVE_PNG)
        self.assertFalse((media.root_dir / old_name).exists())
        self.assertEqual(store.get_staff_feedback(feedback["feedback_id"]), feedback)
        self.assertEqual((media.root_dir / feedback_name).read_bytes(), _PNG_1X1)

    def test_clear_in_separate_directory_removes_even_a_matching_reader_name(self) -> None:
        store = self.enterContext(SupportStore(self.db))
        feedback = self._feedback(store)
        name = self._add_reader_image(store, name=feedback["attachments"][0]["storage_name"])
        store.clear_operational_history()
        self.assertFalse((self.root / "media" / name).exists())
        self.assertEqual((self.root / "staff-feedback-media" / name).read_bytes(), _PNG_1X1)

    def test_clear_preserves_feedback_during_submission(self) -> None:
        store = self._open_store()
        old_name = self._add_reader_image(store)
        client = self._client(store)
        saved, resume = Event(), Event()
        create_feedback = store.create_staff_feedback

        def pause_before_commit(**kwargs):
            name = kwargs["attachments"][0]["storage_name"]
            self.assertEqual((self.feedback_media.root_dir / name).read_bytes(), _PNG_1X1)
            saved.set()
            self.assertTrue(resume.wait(5), "submission was not released")
            return create_feedback(**kwargs)

        with ThreadPoolExecutor(max_workers=1) as jobs, patch.object(store, "create_staff_feedback", pause_before_commit):
            request = jobs.submit(self._submit, client)
            try:
                self.assertTrue(saved.wait(5), "submission did not write its image")
                # Run the clear before commit when it can take the lock. Otherwise, let commit proceed.
                if store._lock.acquire(blocking=False):
                    try:
                        store.clear_operational_history()
                    finally:
                        store._lock.release()
                else:
                    resume.set()
                    store.clear_operational_history()
            finally:
                resume.set()
            self._assert_submission(store, client, request.result(timeout=5))
        self.assertFalse((self.feedback_media.root_dir / old_name).exists())

    def test_restore_cleanup_cannot_sweep_a_new_feedback_after_collecting_references(self) -> None:
        store = self._open_store()
        media = store.media_store
        assert media is not None
        backup, files = self._backup()
        store.restore_from_sqlite(backup, media_files=files)
        old_name = media.save_bytes(_READER_PNG).storage_name
        self.assertTrue((media.root_dir / old_name).exists())
        client = self._client(store)
        sweeping, resume = Event(), Event()
        clear_files = media.clear_all_files

        def pause_before_sweep(**kwargs):
            sweeping.set()
            self.assertTrue(resume.wait(5), "sweep was not released")
            return clear_files(**kwargs)

        with ThreadPoolExecutor(max_workers=2) as jobs, patch.object(media, "clear_all_files", pause_before_sweep):
            cleanup = jobs.submit(store.cleanup_restored_media)
            try:
                self.assertTrue(sweeping.wait(5), "restore cleanup did not reach the sweep")
                request = jobs.submit(self._submit, client)
                # If the sweep released the lock, commit before it starts deleting files.
                if store._lock.acquire(blocking=False):
                    store._lock.release()
                    request.result(timeout=5)
            finally:
                resume.set()
            cleanup.result(timeout=5)
            self._assert_submission(store, client, request.result(timeout=5))
        self.assertFalse((media.root_dir / old_name).exists())
        restored_name, = store.list_retained_media_storage_names()
        self.assertEqual(media.read_bytes(restored_name), _ARCHIVE_PNG)

    def test_restart_preserves_committed_feedback_and_reclaims_abandoned_upload(self) -> None:
        with SupportStore(self.db, staff_feedback_media_store=self.feedback_media) as store:
            feedback = self._feedback(store, pending=True)
            orphan = self.feedback_media.save_bytes(_PNG_1X1, original_filename="orphan.png", pending=True)
        committed_name = feedback["attachments"][0]["storage_name"]

        async def restart() -> None:
            async with _start_relay(self.root, feedback_root=self.feedback_media.root_dir):
                committed = self.feedback_media.root_dir / committed_name
                self.assertEqual(committed.read_bytes(), _PNG_1X1)
                self.assertEqual(committed.stat().st_nlink, 1)
                self.assertFalse((self.feedback_media.root_dir / orphan.storage_name).exists())

        asyncio.run(restart())
