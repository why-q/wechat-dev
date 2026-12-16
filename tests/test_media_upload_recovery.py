"""Process interruption around local media writes and SQLite attachment commits."""

from __future__ import annotations

import asyncio
from contextlib import ExitStack, asynccontextmanager, closing
from dataclasses import asdict
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from fastapi import FastAPI

import relay_receiver
from support_backend import SupportPipeline, SupportStore
from support_backend.dashboard import create_dashboard_router
from support_backend.media import StaffFeedbackMediaStore, validate_image_bytes
from test_multimodal_store_pipeline import _image_payload, _text_payload
from test_staff_feedback_routes import _ASGIClient, _basic_auth, _build_multipart, _FAKE_MP4, _PNG_1X1


_CRASH_CODE = 77
_PARTIAL_BYTES = len(_PNG_1X1) // 2
_METHOD = {
    "inbound": "update_media_attachment_fetched",
    "outbound": "finish_outbound_reply",
    "feedback": "create_staff_feedback",
}


def _upload_payload(kind: str) -> bytes:
    return _FAKE_MP4 if kind == "feedback" else _PNG_1X1


def _media_root(root: Path, kind: str) -> Path:
    return root / ("staff-feedback-media" if kind == "feedback" else "media")


def _crash_upload(root: Path, kind: str, cut: str) -> None:
    db = root / "support.sqlite"
    data = _upload_payload(kind)

    def exit_at(path: Path) -> None:
        print(path, flush=True)
        os._exit(_CRASH_CODE)

    with SupportStore(db) as store:
        attach = getattr(store, _METHOD[kind])

        def interrupt_commit(*args, **kwargs):
            if kind == "inbound" and kwargs["status"] != "ready":
                return attach(*args, **kwargs)
            if kind == "feedback":
                name = kwargs["attachments"][0]["storage_name"]
            elif kind == "outbound":
                name = kwargs["outbound_image"]["storage_name"]
            else:
                name = kwargs["storage_name"]
            target = _media_root(root, kind) / name
            with SupportStore(db):
                # Opening another connection cannot collect this in-flight upload.
                assert target.read_bytes() == data
            if cut == "after_commit":
                attach(*args, **kwargs)
                exit_at(target)

            def interrupt_sqlite_commit(action, operation, *_):
                if action == sqlite3.SQLITE_TRANSACTION and operation == "COMMIT":
                    exit_at(target)
                return sqlite3.SQLITE_OK

            store._conn.set_authorizer(interrupt_sqlite_commit)
            attach(*args, **kwargs)
            raise AssertionError("upload did not reach the SQLite commit")

        def interrupt_publish(source, _target):
            assert Path(source).read_bytes() == data
            exit_at(Path(source))

        open_file = os.open

        def interrupt_write(path, flags, mode=0o777, *, dir_fd=None):
            fd = open_file(path, flags, mode, dir_fd=dir_fd)
            if flags == (os.O_WRONLY | os.O_CREAT | os.O_EXCL):
                candidate = Path(path)
                if candidate.suffix == ".png" or candidate.name.startswith(".tmp-"):
                    os.write(fd, data[:_PARTIAL_BYTES])
                    os.fsync(fd)
                    exit_at(candidate)
            return fd

        setattr(store, _METHOD[kind], interrupt_commit)
        if kind == "feedback":
            app = FastAPI()
            app.state.support_store = store
            app.state.support_pipeline = SupportPipeline(store)
            app.include_router(create_dashboard_router(
                admin_password="SyntheticAdminPassword#1",
                librarian_password="SyntheticLibrarianPassword#1",
                public_origin="https://dashboard.example",
            ))
            body, content_type = _build_multipart(
                [("category", "bug"), ("title", cut), ("content", "Screen recording")],
                [("attachments", "recording.mp4", "video/mp4", data)],
            )
            response = _ASGIClient(app).request(
                "POST", "/dashboard/staff-feedback/submit", body=body,
                headers={
                    "authorization": _basic_auth("lib_test", "SyntheticLibrarianPassword#1"),
                    "origin": "https://dashboard.example",
                    "content-type": content_type,
                },
            )
            raise AssertionError((response.status_code, response.text))

        run = SupportPipeline(
            store,
            fetch_media_fn=lambda *_: data,
            send_image_fn=lambda *_: {"ok": True, "wechat_media_id": "synthetic-media-id"},
        )
        msg_id = f"{kind}-{cut}"
        if kind == "inbound":
            payload = _image_payload(msg_id=msg_id, reader=msg_id)
            result = run.ingest_sync(payload)
            with ExitStack() as hooks:
                if cut == "before_publish":
                    hooks.enter_context(patch.object(os, "link", interrupt_publish))
                elif cut == "during_write":
                    hooks.enter_context(patch.object(os, "open", interrupt_write))
                asyncio.run(run.process_ingest_side_effects(result, payload))
        else:
            result = run.ingest_sync(_text_payload("Question", msg_id=msg_id, reader=msg_id))
            delivery = asyncio.run(run.deliver_staff_image_reply(
                account_id="gh_lib", reader_id=msg_id, trigger_ref_id=result.seq, image_bytes=data,
            ))
            raise AssertionError(delivery)
        raise AssertionError("inbound upload did not reach the interruption point")


@asynccontextmanager
async def _start_relay(root: Path, *, feedback_root: Path | None = None):
    app = FastAPI()
    with (
        patch.multiple(
            relay_receiver,
            _LOG_PATH=root / "relay.jsonl",
            _SUPPORT_DB_PATH_RAW=str(root / "support.sqlite"),
            _SUPPORT_CORPUS_DIR_RAW=str(root / "static"),
            _SUPPORT_MEDIA_DIR_RAW="",
            _SUPPORT_STAFF_FEEDBACK_MEDIA_DIR_RAW=str(feedback_root) if feedback_root is not None else "",
            _SUPPORT_TIER2_ENABLED=False,
            _SUPPORT_MONITOR_ENABLED=False,
            _SUPPORT_AUTO_REPLY_ENABLED=False,
            _INGEST_TOKEN="synthetic-ingest-token",
        ),
        patch.dict(os.environ, {"SUPPORT_SEED_ASSETS_DIR": str(root / "empty-seed")}),
        patch.object(relay_receiver._DIRECT_CLIENT, "download_media", return_value=b""),
    ):
        async with relay_receiver._lifespan(app):
            yield app.state.support_pipeline.store


class MediaUploadRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.root / "support.sqlite"

    async def _run_crash(self, kind: str, cut: str) -> Path:
        result = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-c", """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from test_media_upload_recovery import _crash_upload
_crash_upload(Path(sys.argv[2]), sys.argv[3], sys.argv[4])
""", str(Path(__file__).parent), str(self.root), kind, cut],
            capture_output=True, text=True, timeout=8,
        )
        self.assertEqual(result.returncode, _CRASH_CODE, result.stderr)
        target = Path(result.stdout.strip().splitlines()[-1])
        expected = _upload_payload(kind)
        if cut == "during_write":
            expected = expected[:_PARTIAL_BYTES]
        self.assertEqual(target.read_bytes(), expected)
        return target

    async def test_restart_reclaims_only_uncommitted_uploads(self) -> None:
        with SupportStore(self.db) as store:
            store.create_dashboard_user(
                username="lib_test", password="SyntheticLibrarianPassword#1",
                display_name="Test librarian", role="librarian", permissions=(),
            )
        partial = await self._run_crash("inbound", "during_write")
        incomplete = await self._run_crash("inbound", "before_publish")
        orphan_inbound = await self._run_crash("inbound", "before_commit")
        orphan_outbound = await self._run_crash("outbound", "before_commit")
        orphan_feedback = await self._run_crash("feedback", "before_commit")
        replaced = await self._run_crash("inbound", "before_commit_replace")
        live = [await self._run_crash(kind, "after_commit") for kind in _METHOD]
        replacement = _PNG_1X1 + b"replacement"
        replaced.unlink()
        replaced.write_bytes(replacement)
        unknown = [
            self.root / "media" / ("a" * 32 + ".png"),
            self.root / "media" / (".tmp-" + "b" * 32),
            self.root / "staff-feedback-media" / ("c" * 32 + ".mp4"),
        ]
        for target in unknown:
            target.write_bytes(b"unrelated")

        restore_name = "d" * 32 + ".png"
        with SupportStore(self.db) as store:
            media = store.media_store
            assert media is not None
            epoch = store.maintenance_epoch + 1
            self.assertGreater(media.stage_history_clear(epoch), 0)
            names, stage = media.stage_restore_files({restore_name: _PNG_1X1}, ())
            mime_type, _ = validate_image_bytes(_PNG_1X1)
            store.create_outbound_image_attachment(
                account_id="gh_lib", reader_id="restored", mime_type=mime_type,
                byte_size=len(_PNG_1X1), storage_name=names[restore_name], sha256="",
            )
            self.assertIsNotNone(stage)
            self.assertFalse(live[0].exists())

        async with _start_relay(self.root) as store:
            for orphan in (partial, incomplete, orphan_inbound, orphan_outbound, orphan_feedback):
                self.assertFalse(orphan.exists(), orphan.name)
            self.assertEqual(replaced.read_bytes(), replacement)
            for kind, path in zip(_METHOD, live, strict=True):
                self.assertEqual(path.read_bytes(), _upload_payload(kind))
                self.assertEqual(path.stat().st_nlink, 1)
            for target in unknown:
                self.assertEqual(target.read_bytes(), b"unrelated")
            self.assertEqual(store.media_store.read_bytes(restore_name), _PNG_1X1)
            with closing(sqlite3.connect(self.db)) as conn:
                linked = conn.execute(
                    "SELECT a.storage_name, r.status FROM media_attachments a JOIN outbound_replies r "
                    "ON a.reply_id = r.reply_id AND r.attachment_id = a.attachment_id "
                    "WHERE r.reader_id = 'outbound-after_commit'"
                ).fetchall()
            self.assertEqual(linked, [(live[1].name, "sent")])

    async def test_restart_preserves_feedback_when_both_stores_share_a_directory(self) -> None:
        media_root = self.root / "media"
        media = StaffFeedbackMediaStore(media_root)
        saved = media.save_bytes(_FAKE_MP4, original_filename="recording.mp4", pending=True)
        with SupportStore(self.db, staff_feedback_media_store=media) as store:
            store.create_staff_feedback(
                category="bug", title="Test feedback", content="Screen recording",
                submitter_username="lib_test", attachments=[asdict(saved)],
            )
        async with _start_relay(self.root, feedback_root=media_root):
            path = media_root / saved.storage_name
            self.assertEqual(path.read_bytes(), _FAKE_MP4)
            self.assertEqual(path.stat().st_nlink, 1)

    async def test_restart_leaves_unowned_staging_directory_untouched(self) -> None:
        root = self.root / "media"
        unowned = root / ".pending-uploads" / ("e" * 32 + ".png")
        unowned.parent.mkdir(parents=True)
        unowned.write_bytes(_PNG_1X1)
        target = root / unowned.name
        os.link(unowned, target)
        async with _start_relay(self.root):
            self.assertEqual(target.read_bytes(), _PNG_1X1)
            self.assertEqual(unowned.read_bytes(), _PNG_1X1)
