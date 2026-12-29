from __future__ import annotations

import asyncio
import os
from pathlib import Path
import sqlite3
import stat
import threading
import time
from typing import Any
import unittest
from unittest.mock import patch
from support_backend import SupportPipeline, SupportStore
from support_backend.filters import FilterDecision

if __package__:
    from tests._history_maintenance_fixtures import (
        _HistoryMaintenanceStoreTestsSupport,
    )
else:
    from _history_maintenance_fixtures import (
        _HistoryMaintenanceStoreTestsSupport,
    )

class HistoryMaintenanceStoreTestsMediaRestoreAndCleanup(_HistoryMaintenanceStoreTestsSupport):
    def test_restore_media_keeps_live_bytes_on_failure_and_retries_name_collision(self) -> None:
        media = self.store.media_store
        assert media is not None
        png_header = b"\x89PNG\r\n\x1a\n"
        live_png, backup_png, extra_png = (png_header + value * 32 for value in (b"L", b"B", b"E"))
        live = media.save_bytes(live_png)
        live_id = self.store.create_outbound_image_attachment(
            account_id="official-acct", reader_id="live-reader", mime_type=live.mime_type,
            byte_size=live.byte_size, storage_name=live.storage_name, sha256=live.sha256,
        )
        backup_path = self.root / "media-backup.sqlite"
        with SupportStore(self.root / "backup-source" / "support.sqlite") as source:
            source_media = source.media_store
            assert source_media is not None
            backup = source_media.save_bytes(backup_png, storage_name=live.storage_name)
            extra = source_media.save_bytes(extra_png)
            for saved in (backup, extra):
                source.create_outbound_image_attachment(
                    account_id="official-acct", reader_id="backup-reader", mime_type=saved.mime_type,
                    byte_size=saved.byte_size, storage_name=saved.storage_name, sha256=saved.sha256,
                )
            source.export_sqlite_backup(backup_path)
        media_files = {backup.storage_name: backup_png, extra.storage_name: extra_png}
        old_epoch = self.store.maintenance_epoch

        fsync = os.fsync
        files_synced = 0

        def fail_second_file(fd: int) -> None:
            nonlocal files_synced
            if stat.S_ISREG(os.fstat(fd).st_mode):
                files_synced += 1
                if files_synced == 2:
                    raise OSError("disk write failed")
            fsync(fd)

        unrelated = media.save_bytes(png_header + b"U" * 32)
        original_paths = {media.root_dir / saved.storage_name for saved in (live, unrelated)}

        def assert_live_history(store: SupportStore) -> None:
            self.assertEqual(store.get_media_attachment(live_id)["reader_id"], "live-reader")
            self.assertEqual(media.read_bytes(live.storage_name), live_png)
            self.assertEqual(media.read_bytes(unrelated.storage_name), png_header + b"U" * 32)
            self.assertEqual(store.maintenance_epoch, old_epoch)

        with self.subTest(failure="file write"):
            with patch("support_backend.media.os.fsync", side_effect=fail_second_file):
                with self.assertRaisesRegex(OSError, "disk write failed"):
                    self.store.restore_from_sqlite(backup_path, media_files=media_files)
            assert_live_history(self.store)
            self.assertCountEqual(media.root_dir.iterdir(), original_paths)

        def deny_commit(action: int, operation: str, *_: object) -> int:
            if action == sqlite3.SQLITE_TRANSACTION and operation == "COMMIT":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        with self.subTest(failure="commit refused"):
            self.store._conn.set_authorizer(deny_commit)
            try:
                with self.assertRaisesRegex(ValueError, "corrupt_sqlite_backup"):
                    self.store.restore_from_sqlite(backup_path, media_files=media_files)
            finally:
                self.store._conn.set_authorizer(None)
                if self.store._conn.in_transaction:
                    self.store._conn.rollback()
            assert_live_history(self.store)
            self.assertCountEqual(media.root_dir.iterdir(), original_paths)

        with self.subTest(failure="process exit before commit"):
            self._exit_during_media_restore(backup_path, media_files, "before")
            replaced = media.root_dir / extra.storage_name
            replacement_png = png_header + b"R" * 32
            replaced.write_bytes(replacement_png)
            for _ in range(2):
                with SupportStore(self.store.db_path) as reopened:
                    assert_live_history(reopened)
                    self.assertEqual(media.read_bytes(extra.storage_name), replacement_png)
                    self.assertCountEqual(media.root_dir.iterdir(), original_paths | {replaced})
            replaced.unlink()

        for attempt in range(2):
            with self.subTest(attempt=attempt):
                stats: dict[str, int] = {}
                self.store.restore_from_sqlite(backup_path, media_files=media_files, media_stats=stats)
                restored = self.store.get_media_attachment(live_id)
                self.assertEqual(restored["reader_id"], "backup-reader")
                self.assertEqual(restored["fetch_status"], "ready")
                name = restored["storage_name"]
                if attempt == 0:
                    self.assertNotEqual(name, live.storage_name)
                self.assertEqual(media.read_bytes(name), backup_png)
                other = self.store.get_media_attachment(live_id + 1)["storage_name"]
                self.assertEqual(media.read_bytes(other), extra_png)
            self.assertCountEqual(media.list_existing_files(), [name, other])
            self.assertEqual(stats, {"media_restored": 2, "media_expired": 0})

    def test_restore_media_reopen_keeps_committed_images_and_removes_unreferenced_writes(self) -> None:
        media = self.store.media_store
        assert media is not None
        png = b"\x89PNG\r\n\x1a\n" + b"P" * 32
        unrelated = media.save_bytes(png)
        backup_path = self.root / "media-backup.sqlite"
        name, extra = "1" * 32 + ".png", "2" * 32 + ".png"
        with SupportStore(self.root / "backup-source" / "support.sqlite") as source:
            saved = source.media_store.save_bytes(png, storage_name=name)
            attachment = source.create_outbound_image_attachment(
                account_id="official-acct", reader_id="backup-reader", mime_type=saved.mime_type,
                byte_size=saved.byte_size, storage_name=saved.storage_name, sha256=saved.sha256,
            )
            source.export_sqlite_backup(backup_path)

        old_epoch = self.store.maintenance_epoch
        self._exit_during_media_restore(backup_path, {name: png, extra: png}, "after")
        self.assertIsNone(media.read_bytes(extra))
        for _ in range(2):
            with SupportStore(self.store.db_path) as reopened:
                row = reopened.get_media_attachment(attachment)
                self.assertEqual(row["fetch_status"], "ready")
                self.assertEqual(row["storage_name"], name)
                self.assertEqual(reopened.maintenance_epoch, old_epoch + 1)
                self.assertEqual(media.read_bytes(name), png)
                self.assertEqual(media.read_bytes(unrelated.storage_name), png)
                self.assertCountEqual(media.root_dir.iterdir(), [media.root_dir / key for key in (name, unrelated.storage_name)])

    def test_clear_history_reports_failed_unlink_and_retries_owned_files(self) -> None:
        media = self.store.media_store
        assert media is not None
        saved = media.save_bytes(b"\x89PNG\r\n\x1a\n" + b"P" * 32)
        self.store.create_outbound_image_attachment(
            account_id="official-acct", reader_id="image-reader", mime_type=saved.mime_type,
            byte_size=saved.byte_size, storage_name=saved.storage_name, sha256=saved.sha256,
        )
        stale = media.root_dir / (".tmp-" + "1" * 32)
        stale.write_bytes(b"aborted reader image")
        unrelated = media.root_dir / ".tmp-administrator-note"
        unrelated.write_bytes(b"keep")
        other_name = media.root_dir / ("2" * 32 + ".png\n")
        other_name.write_bytes(b"keep")
        nested = media.root_dir / ("3" * 32 + ".png")
        nested.mkdir()
        external = self.root / "other-file"
        external.write_bytes(b"outside")
        linked = media.root_dir / (".tmp-" + "4" * 32)
        linked.symlink_to(external)

        unlink = Path.unlink

        def fail_unlink(path: Path, missing_ok: bool = False) -> None:
            if path.name == stale.name:
                raise PermissionError("temporary image is locked")
            unlink(path, missing_ok=missing_ok)

        with patch.object(Path, "unlink", fail_unlink):
            self.store.clear_operational_history()
        self.assertEqual(self.store.history_table_counts()["media_attachments"], 0)
        self.assertFalse(media.exists(saved.storage_name))
        pending_epoch = self.store.history_clear_cleanup_epoch()
        self.assertIsNotNone(pending_epoch)
        staged = media.root_dir / f".history-clear-{pending_epoch}"
        self.assertTrue((staged / stale.name).is_file())
        self.assertTrue(unrelated.is_file())
        self.assertTrue(other_name.is_file())
        self.assertTrue(nested.is_dir())
        self.assertTrue(linked.is_symlink())

        assert pending_epoch is not None
        self.assertTrue(self.store.retry_history_clear_cleanup(pending_epoch))
        self.assertCountEqual(media.root_dir.iterdir(), [unrelated, other_name, nested, linked])
        self.assertEqual(external.read_bytes(), b"outside")

    def test_reconcile_media_attachments_with_files_marks_missing_ready_rows_expired(self) -> None:
        keep_name = "1" * 32 + ".png"
        miss_name = "2" * 32 + ".png"
        keep_id = self.store.create_outbound_image_attachment(
            account_id="official-acct",
            reader_id="openid-reconcile",
            mime_type="image/png",
            byte_size=32,
            storage_name=keep_name,
            sha256="c" * 64,
            fetch_status="ready",
        )
        miss_id = self.store.create_outbound_image_attachment(
            account_id="official-acct",
            reader_id="openid-reconcile",
            mime_type="image/png",
            byte_size=32,
            storage_name=miss_name,
            sha256="d" * 64,
            fetch_status="ready",
        )
        pending_id = self.store.create_outbound_image_attachment(
            account_id="official-acct",
            reader_id="openid-reconcile",
            mime_type="image/png",
            byte_size=0,
            storage_name="",
            sha256="",
            fetch_status="pending",
        )

        expired_count = self.store.reconcile_media_attachments_with_files([keep_name])
        self.assertEqual(expired_count, 1)

        keep_att = self.store.get_media_attachment(keep_id)
        miss_att = self.store.get_media_attachment(miss_id)
        pending_att = self.store.get_media_attachment(pending_id)
        assert keep_att is not None and miss_att is not None and pending_att is not None
        self.assertEqual(keep_att["fetch_status"], "ready")
        self.assertEqual(keep_att["storage_name"], keep_name)
        self.assertEqual(miss_att["fetch_status"], "expired")
        self.assertEqual(miss_att["storage_name"], "")
        self.assertEqual(miss_att["fetch_error"], "not_in_backup")
        self.assertEqual(pending_att["fetch_status"], "pending")

    def test_restore_neutralizes_uncommitted_flushed_batches_for_recovery_and_media_binding(self) -> None:
        now = [1_760_000_000.0]
        store = SupportStore(
            self.root / "r3_01.sqlite",
            merge_enabled=True,
            context_media_window_seconds=180.0,
            clock=lambda: now[0],
        )
        try:
            # 1) Uncommitted flushed batch (ready_for_triage, no triage_runs, no staff_case_id)
            r_uncommitted = store.ingest_event(
                {
                    "to_user": "official-acct",
                    "from_user": "openid-uncommitted",
                    "msg_type": "text",
                    "msg_id": "msg-r301-uncommitted",
                    "content": "请问馆际互借怎么申请？",
                },
                FilterDecision(category="question", reason="normal", normalized_text="请问馆际互借怎么申请"),
            )
            assert r_uncommitted.batch is not None
            uncommitted_batch_id = r_uncommitted.batch.batch_id
            flushed_uncommitted = store.flush_batch(uncommitted_batch_id)
            assert flushed_uncommitted is not None
            self.assertEqual(flushed_uncommitted.route_stage, "ready_for_triage")

            # 2) Completed flushed batch (has triage_runs -> route_stage should stay intact)
            r_done = store.ingest_event(
                {
                    "to_user": "official-acct",
                    "from_user": "openid-done",
                    "msg_type": "text",
                    "msg_id": "msg-r301-done",
                    "content": "图书馆几点开门？",
                },
                FilterDecision(category="question", reason="normal", normalized_text="图书馆几点开门"),
            )
            assert r_done.batch is not None
            done_batch_id = r_done.batch.batch_id
            store.flush_batch(done_batch_id)
            store.record_triage_run(
                batch_id=done_batch_id,
                account_id="official-acct",
                reader_id="openid-done",
                generation=1,
                clarified_already=False,
                stage_path="exact_alias",
                decision_route="tier1_preset",
            )

            # 3) Active processing batch with route_stage='ready_for_triage'
            r_active = store.ingest_event(
                {
                    "to_user": "official-acct",
                    "from_user": "openid-active",
                    "msg_type": "text",
                    "msg_id": "msg-r301-active",
                    "content": "查论文怎么用校外访问？",
                },
                FilterDecision(category="question", reason="normal", normalized_text="查论文怎么用校外访问"),
            )
            assert r_active.batch is not None
            active_batch_id = r_active.batch.batch_id
            with store._lock:
                with store._conn:
                    store._conn.execute(
                        "UPDATE merge_batches SET status = 'processing', route_stage = 'ready_for_triage' WHERE batch_id = ?",
                        (active_batch_id,),
                    )

            # Sanity check before backup: uncommitted batch IS recovered
            pre_recovered = store.recover_uncommitted_flushed_batches()
            self.assertEqual([o.batch.batch_id for o in pre_recovered], [uncommitted_batch_id])

            backup_path = self.root / "r3_01_backup.sqlite"
            store.export_sqlite_backup(backup_path)
            store.clear_operational_history()
            store.restore_from_sqlite(backup_path)

            # After restore: startup recovery must NOT pick up restored uncommitted flushed batches
            self.assertEqual(store.recover_uncommitted_flushed_batches(), [])
            restored_uncommitted = store.get_batch(uncommitted_batch_id)
            restored_done = store.get_batch(done_batch_id)
            restored_active = store.get_batch(active_batch_id)
            assert restored_uncommitted is not None and restored_done is not None and restored_active is not None
            self.assertEqual(restored_uncommitted.status, "flushed")
            self.assertEqual(restored_uncommitted.route_stage, "restored_from_backup")
            self.assertEqual(restored_active.status, "flushed")
            self.assertEqual(restored_active.route_stage, "restored_from_backup")
            self.assertEqual(restored_done.route_stage, "ready_for_triage")

            # Media arriving shortly after restore must NOT be hijacked by the neutralized batch
            now[0] += 5.0
            img_res = store.ingest_event(
                {
                    "to_user": "official-acct",
                    "from_user": "openid-uncommitted",
                    "msg_type": "image",
                    "msg_id": "msg-r301-img",
                    "media_id": "wx-r301-img",
                    "pic_url": "https://mmbiz.qpic.cn/r301/0",
                },
                FilterDecision(category="unsupported", reason="image_message", normalized_text=""),
            )
            assert img_res.pending_media_attachment_id is not None
            att = store.get_media_attachment(img_res.pending_media_attachment_id)
            assert att is not None
            self.assertIsNone(att["batch_id"])
        finally:
            store.close()

    def test_inflight_inbound_media_download_cancelled_and_cannot_overwrite_restored_or_leak_files(
        self,
    ) -> None:
        png_reader_b = b"\x89PNG\r\n\x1a\n" + b"B" * 40
        jpeg_reader_a = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"

        # Build a backup where attachment_id=1 belongs to Reader B with fetch_status='ready'
        backup_path = self.root / "reader_b_backup.sqlite"
        b_store = SupportStore(self.root / "reader_b_src.sqlite")
        try:
            assert b_store.media_store is not None
            b_stored = b_store.media_store.save_bytes(png_reader_b)
            b_ing = b_store.ingest_event(
                {
                    "to_user": "official-acct",
                    "from_user": "openid-reader-b",
                    "msg_type": "image",
                    "msg_id": "msg-reader-b-1",
                    "media_id": "wx-reader-b-media",
                    "pic_url": "https://mmbiz.qpic.cn/reader-b/0",
                },
                FilterDecision(category="unsupported", reason="image_message", normalized_text=""),
            )
            assert b_ing.pending_media_attachment_id == 1
            self.assertTrue(
                b_store.update_media_attachment_fetched(
                    1,
                    status="ready",
                    mime_type=b_stored.mime_type,
                    byte_size=b_stored.byte_size,
                    storage_name=b_stored.storage_name,
                    sha256=b_stored.sha256,
                )
            )
            b_store.export_sqlite_backup(backup_path)
        finally:
            b_store.close()

        # Part A: Fresh deployment where Reader A also gets attachment_id=1 while download is in-flight
        live_store = SupportStore(self.root / "live_r302.sqlite")
        try:
            assert live_store.media_store is not None
            fetch_started = threading.Event()
            allow_finish = threading.Event()

            def _blocking_fetch(_mid: str, _url: str) -> bytes:
                fetch_started.set()
                allow_finish.wait(timeout=5.0)
                return jpeg_reader_a

            pipeline = SupportPipeline(live_store, fetch_media_fn=_blocking_fetch)
            payload_a = {
                "to_user": "official-acct",
                "from_user": "openid-reader-a",
                "msg_type": "image",
                "msg_id": "msg-reader-a-1",
                "media_id": "wx-reader-a-media",
                "pic_url": "https://mmbiz.qpic.cn/reader-a/0",
            }
            res_a = pipeline.ingest_sync(payload_a)
            self.assertEqual(res_a.pending_media_attachment_id, 1)

            async def _run_restore_race() -> None:
                bg_task = asyncio.create_task(pipeline.process_ingest_side_effects(res_a, payload_a))
                await asyncio.to_thread(fetch_started.wait, 5.0)
                self.assertEqual(len(pipeline._media_tasks), 1)
                await pipeline.restore_from_sqlite(
                    backup_path,
                    media_files={b_stored.storage_name: png_reader_b},
                    sync_media=True,
                )
                self.assertEqual(pipeline._media_tasks, set())
                allow_finish.set()
                await bg_task

            asyncio.run(_run_restore_race())

            att1 = live_store.get_media_attachment(1)
            assert att1 is not None
            self.assertEqual(att1["reader_id"], "openid-reader-b")
            self.assertEqual(att1["wechat_media_id"], "wx-reader-b-media")
            self.assertEqual(att1["storage_name"], b_stored.storage_name)
            self.assertEqual(att1["sha256"], b_stored.sha256)
            self.assertEqual(live_store.media_store.list_existing_files(), [b_stored.storage_name])

            # Part B: Direct store.clear_operational_history() during download (without task cancel) leaks 0 files
            fetch_started.clear()
            allow_finish.clear()
            payload_c = {
                "to_user": "official-acct",
                "from_user": "openid-reader-c",
                "msg_type": "image",
                "msg_id": "msg-reader-c-1",
                "media_id": "wx-reader-c-media",
                "pic_url": "https://mmbiz.qpic.cn/reader-c/0",
            }
            res_c = pipeline.ingest_sync(payload_c)
            assert res_c.pending_media_attachment_id is not None

            async def _run_clear_race() -> None:
                bg_task = asyncio.create_task(pipeline.process_ingest_side_effects(res_c, payload_c))
                await asyncio.to_thread(fetch_started.wait, 5.0)
                await asyncio.to_thread(live_store.clear_operational_history)
                allow_finish.set()
                await bg_task

            asyncio.run(_run_clear_race())
            self.assertEqual(live_store.history_table_counts()["media_attachments"], 0)
            self.assertEqual(live_store.media_store.list_existing_files(), [])
        finally:
            live_store.close()

    def test_clear_and_restore_hold_lock_during_media_sync_and_neutralize_pending_rows(self) -> None:
        png_backup = b"\x89PNG\r\n\x1a\n" + b"K" * 40
        png_live_clear = b"\x89PNG\r\n\x1a\n" + b"C" * 40
        png_live_restore = b"\x89PNG\r\n\x1a\n" + b"R" * 40
        assert self.store.media_store is not None

        # Seed one ready image (included in backup), one ready image (omitted), and one pending image
        keep_stored = self.store.media_store.save_bytes(png_backup)
        keep_id = self.store.create_outbound_image_attachment(
            account_id="official-acct",
            reader_id="openid-r303",
            mime_type=keep_stored.mime_type,
            byte_size=keep_stored.byte_size,
            storage_name=keep_stored.storage_name,
            sha256=keep_stored.sha256,
            fetch_status="ready",
        )
        omitted_id = self.store.create_outbound_image_attachment(
            account_id="official-acct",
            reader_id="openid-r303",
            mime_type="image/png",
            byte_size=32,
            storage_name="9" * 32 + ".png",
            sha256="9" * 64,
            fetch_status="ready",
        )
        pending_inb = self.store.ingest_event(
            {
                "to_user": "official-acct",
                "from_user": "openid-r303-pending",
                "msg_type": "image",
                "msg_id": "msg-r303-pending",
                "media_id": "wx-r303-pending",
            },
            FilterDecision(category="unsupported", reason="image_message", normalized_text=""),
        )
        assert pending_inb.pending_media_attachment_id is not None
        pending_id = pending_inb.pending_media_attachment_id

        backup_path = self.root / "r303_backup.sqlite"
        self.store.export_sqlite_backup(backup_path)

        # Invalid media_files during atomic restore must roll back DB and leave existing files untouched
        with self.assertRaises(ValueError):
            self.store.restore_from_sqlite(
                backup_path,
                media_files={"a" * 32 + ".png": b"not-a-valid-png"},
                sync_media=True,
            )
        self.assertTrue(self.store.media_store.exists(keep_stored.storage_name))
        self.assertEqual(self.store.get_media_attachment(pending_id)["fetch_status"], "pending")  # type: ignore[index]

        # 1) Concurrent live staff image during clear_operational_history() must NOT be wiped
        live_clear_result: dict[str, Any] = {}
        live_clear_thread: list[threading.Thread] = []
        orig_clear = self.store.media_store.stage_history_clear

        def _spawn_live_image_save(payload_bytes: bytes, out: dict[str, Any]) -> None:
            with self.store._lock:
                saved = self.store.media_store.save_bytes(payload_bytes, outbound_wechat_only=True)  # type: ignore[union-attr]
                att_id = self.store.create_outbound_image_attachment(
                    account_id="official-acct",
                    reader_id="openid-live-concurrent",
                    mime_type=saved.mime_type,
                    byte_size=saved.byte_size,
                    storage_name=saved.storage_name,
                    sha256=saved.sha256,
                    fetch_status="ready",
                )
                out["att_id"] = att_id
                out["storage_name"] = saved.storage_name

        def _hooked_clear(epoch: int, **kwargs: Any) -> int:
            t = threading.Thread(target=_spawn_live_image_save, args=(png_live_clear, live_clear_result))
            live_clear_thread.append(t)
            t.start()
            time.sleep(0.05)
            return orig_clear(epoch, **kwargs)

        with patch.object(self.store.media_store, "stage_history_clear", side_effect=_hooked_clear):
            self.store.clear_operational_history()
        for t in live_clear_thread:
            t.join(timeout=5.0)
        self.assertIn("att_id", live_clear_result)
        live_after_clear = self.store.get_media_attachment(live_clear_result["att_id"])
        assert live_after_clear is not None
        self.assertEqual(live_after_clear["fetch_status"], "ready")
        self.assertTrue(self.store.media_store.exists(live_clear_result["storage_name"]))

        # 2) Concurrent live staff outbound image reply during restore_from_sqlite(..., sync_media=True)
        #    must NOT be wiped or falsely expired, and restored pending attachment must become expired ('not_in_backup')
        live_restore_result: dict[str, Any] = {}
        live_restore_thread: list[threading.Thread] = []
        orig_stage_restore = self.store.media_store.stage_restore_files
        live_pipeline = SupportPipeline(
            self.store,
            send_image_fn=lambda _r, _b, _f, _m: {
                "ok": True,
                "errcode": 0,
                "errmsg": "ok",
                "wechat_media_id": "wx-live-restore",
                "duration_ms": 5,
            },
        )

        def _spawn_live_outbound_reply() -> None:
            res = asyncio.run(
                live_pipeline.deliver_staff_image_reply(
                    account_id="official-acct",
                    reader_id="openid-live-concurrent",
                    trigger_ref_id=None,
                    image_bytes=png_live_restore,
                    filename="live.png",
                    operator_username="lib1",
                )
            )
            live_restore_result.update(res)

        def _hooked_stage_restore(*args: Any, **kwargs: Any) -> tuple[dict[str, str], Path | None]:
            t = threading.Thread(target=_spawn_live_outbound_reply)
            live_restore_thread.append(t)
            t.start()
            time.sleep(0.05)
            return orig_stage_restore(*args, **kwargs)

        media_stats: dict[str, int] = {}
        with patch.object(self.store.media_store, "stage_restore_files", side_effect=_hooked_stage_restore):
            self.store.restore_from_sqlite(
                backup_path,
                media_files={keep_stored.storage_name: png_backup},
                sync_media=True,
                media_stats=media_stats,
            )
        for t in live_restore_thread:
            t.join(timeout=5.0)

        self.assertEqual(media_stats["media_restored"], 1)
        self.assertEqual(media_stats["media_expired"], 2)  # 1 pending + 1 omitted ready

        # Restored backup attachments
        keep_att = self.store.get_media_attachment(keep_id)
        omitted_att = self.store.get_media_attachment(omitted_id)
        pending_att = self.store.get_media_attachment(pending_id)
        assert keep_att is not None and omitted_att is not None and pending_att is not None
        self.assertEqual(keep_att["fetch_status"], "ready")
        self.assertTrue(self.store.media_store.exists(keep_stored.storage_name))
        self.assertEqual(omitted_att["fetch_status"], "expired")
        self.assertEqual(omitted_att["fetch_error"], "not_in_backup")
        self.assertEqual(pending_att["fetch_status"], "expired")
        self.assertEqual(pending_att["storage_name"], "")
        self.assertEqual(pending_att["fetch_error"], "not_in_backup")

        # Concurrent live staff outbound image committed after restore lock released stays ready and intact on disk
        self.assertTrue(live_restore_result.get("ok"))
        self.assertIsNotNone(live_restore_result.get("attachment_id"))
        live_after_restore = self.store.get_media_attachment(live_restore_result["attachment_id"])
        assert live_after_restore is not None
        self.assertEqual(live_after_restore["fetch_status"], "ready")
        self.assertTrue(live_after_restore["storage_name"])
        self.assertTrue(self.store.media_store.exists(live_after_restore["storage_name"]))

if __name__ == "__main__":
    unittest.main()
