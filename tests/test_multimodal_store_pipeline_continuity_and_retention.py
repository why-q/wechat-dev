from __future__ import annotations

import asyncio
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch
from support_backend.db import SupportStore
from support_backend.pipeline import SupportPipeline

if __package__:
    from tests._multimodal_store_pipeline_fixtures import (
        _ImageSchemeAAndRetentionTestsSupport,
        _JPEG_BYTES,
        _PNG_BYTES,
        _image_payload,
        _text_payload,
    )
else:
    from _multimodal_store_pipeline_fixtures import (
        _ImageSchemeAAndRetentionTestsSupport,
        _JPEG_BYTES,
        _PNG_BYTES,
        _image_payload,
        _text_payload,
    )

class ImageSchemeAAndRetentionTestsContinuityAndRetention(_ImageSchemeAAndRetentionTestsSupport):
    def test_replied_case_within_continuity_window_does_not_hijack_new_batch_screenshot(self) -> None:
        # 1) Immediate mode: replied case within 24h + new-topic text + screenshot -> Case #1 untouched, Case #2 gets screenshot
        store_imm = SupportStore(
            self.root / "replied_no_hijack_imm.sqlite",
            merge_enabled=False,
            defer_case_routing_to_triage=True,
            replied_continuity_window_seconds=24 * 3600.0,
            context_media_window_seconds=180.0,
            clock=self.clock,
        )
        pipe_imm = SupportPipeline(store_imm, fetch_media_fn=lambda _m, _u: _PNG_BYTES)
        try:
            case1 = store_imm.create_staff_case(
                account_id="gh_lib",
                reader_id="r_newtopic",
                summary="静音舱预约故障",
                latest_message="静音舱预约页面打不开",
            )
            self.assertTrue(
                store_imm.mark_staff_case_replied(case1.case_id, "已修复静音舱预约", operator_username="lib1")
            )
            self.clock.advance(2 * 3600.0)

            p_q2 = _text_payload("老师我借阅系统登录报错，截图发给您", msg_id="nt-q2", reader="r_newtopic")
            r_q2 = pipe_imm.ingest_sync(p_q2)
            assert r_q2.batch is not None
            self.clock.advance(2.0)

            p_img2 = _image_payload(msg_id="nt-img2", reader="r_newtopic")
            r_img2 = pipe_imm.ingest_sync(p_img2)
            asyncio.run(pipe_imm.process_ingest_side_effects(r_img2, p_img2))
            self.assertIsNone(r_img2.staff_case_id)
            assert r_img2.pending_media_attachment_id is not None

            # Case #1 stays replied with zero attachments
            case1_mid = store_imm.get_staff_case_with_messages(case1.case_id)
            assert case1_mid is not None
            self.assertEqual(case1_mid["status"], "replied")
            self.assertEqual([m for m in case1_mid["messages"] if m["attachment"] is not None], [])

            # Triage creates Case #2 for new_topic -> Case #2 receives screenshot
            store_imm.commit_batch_generation(
                r_q2.batch.batch_id,
                expected_generation=r_q2.batch.generation,
                route_stage="ready_for_triage",
            )
            case2 = store_imm.create_staff_case(
                account_id="gh_lib",
                reader_id="r_newtopic",
                summary="借阅系统登录报错",
                latest_message="老师我借阅系统登录报错，截图发给您",
                source_batch_id=r_q2.batch.batch_id,
                source_event_seq=r_q2.seq,
            )
            case2_detail = store_imm.get_staff_case_with_messages(case2.case_id)
            assert case2_detail is not None
            self.assertEqual(
                [m["attachment"]["attachment_id"] for m in case2_detail["messages"] if m["attachment"] is not None],
                [r_img2.pending_media_attachment_id],
            )
            case1_after = store_imm.get_staff_case_with_messages(case1.case_id)
            assert case1_after is not None
            self.assertEqual(case1_after["status"], "replied")
            self.assertEqual([m for m in case1_after["messages"] if m["attachment"] is not None], [])

            # 2) Same-topic follow-up text + screenshot while Case #3 is replied -> append_followup attaches screenshot to Case #3
            case3 = store_imm.create_staff_case(
                account_id="gh_lib",
                reader_id="r_followup",
                summary="账号被锁",
                latest_message="借书账号提示被锁",
            )
            self.assertTrue(
                store_imm.mark_staff_case_replied(case3.case_id, "请重试并提供报错截图", operator_username="lib1")
            )
            self.clock.advance(600.0)

            p_fq = _text_payload("还是不行，发您最新报错截图", msg_id="fu-q", reader="r_followup")
            r_fq = pipe_imm.ingest_sync(p_fq)
            assert r_fq.batch is not None
            self.clock.advance(2.0)

            p_fimg = _image_payload(msg_id="fu-img", reader="r_followup")
            r_fimg = pipe_imm.ingest_sync(p_fimg)
            asyncio.run(pipe_imm.process_ingest_side_effects(r_fimg, p_fimg))
            self.assertIsNone(r_fimg.staff_case_id)
            assert r_fimg.pending_media_attachment_id is not None

            store_imm.commit_batch_generation(
                r_fq.batch.batch_id,
                expected_generation=r_fq.batch.generation,
                route_stage="ready_for_triage",
            )
            appended = store_imm.append_followup_to_staff_case(
                case3.case_id,
                merged_text="还是不行，发您最新报错截图",
                source_batch_id=r_fq.batch.batch_id,
                source_event_seq=r_fq.seq,
            )
            assert appended is not None
            case3_detail = store_imm.get_staff_case_with_messages(case3.case_id)
            assert case3_detail is not None
            self.assertEqual(case3_detail["status"], "open")
            self.assertEqual(
                [m["attachment"]["attachment_id"] for m in case3_detail["messages"] if m["attachment"] is not None],
                [r_fimg.pending_media_attachment_id],
            )

            # 3) Photo sent right after a brand-new emergency case attaches directly to emergency case even if an older batch is processing
            p_old_q = _text_payload("借阅规则怎么查？", msg_id="emg-older-q", reader="r_emg_newer")
            r_old_q = pipe_imm.ingest_sync(p_old_q)
            assert r_old_q.batch is not None
            self.clock.advance(2.0)
            p_emg = _text_payload("三楼阅览室大量漏水了！", msg_id="emg-newer-txt", reader="r_emg_newer")
            r_emg = pipe_imm.ingest_sync(p_emg)
            assert r_emg.staff_case_id is not None
            self.clock.advance(1.0)
            p_emg_after_img = _image_payload(msg_id="emg-newer-img", reader="r_emg_newer")
            r_emg_after_img = pipe_imm.ingest_sync(p_emg_after_img)
            asyncio.run(pipe_imm.process_ingest_side_effects(r_emg_after_img, p_emg_after_img))
            self.assertEqual(r_emg_after_img.staff_case_id, r_emg.staff_case_id)
        finally:
            store_imm.close()

        # 4) Debounce post-flush in-triage batch also prevents replied Case #1 from hijacking new-topic screenshot
        store_db = SupportStore(
            self.root / "replied_no_hijack_deb.sqlite",
            merge_enabled=True,
            defer_case_routing_to_triage=True,
            replied_continuity_window_seconds=24 * 3600.0,
            context_media_window_seconds=180.0,
            clock=self.clock,
        )
        pipe_db = SupportPipeline(store_db, fetch_media_fn=lambda _m, _u: _JPEG_BYTES)
        try:
            c_old = store_db.create_staff_case(
                account_id="gh_lib",
                reader_id="r_deb_nt",
                summary="静音舱预约故障",
                latest_message="静音舱预约异常",
            )
            self.assertTrue(
                store_db.mark_staff_case_replied(c_old.case_id, "已恢复正常", operator_username="lib1")
            )
            self.clock.advance(3600.0)

            p_dq = _text_payload("借阅系统报错，发图给老师看", msg_id="deb-nt-q", reader="r_deb_nt")
            r_dq = pipe_db.ingest_sync(p_dq)
            assert r_dq.batch is not None
            self.clock.advance(4.0)
            # Flushed into ready_for_triage while LLM triage is running (no triage_runs/outbound_replies yet)
            out_dq = store_db.flush_batch(r_dq.batch.batch_id)
            assert out_dq is not None
            self.assertEqual(out_dq.batch.status, "flushed")

            self.clock.advance(2.0)
            p_dimg = _image_payload(msg_id="deb-nt-img", reader="r_deb_nt")
            r_dimg = pipe_db.ingest_sync(p_dimg)
            asyncio.run(pipe_db.process_ingest_side_effects(r_dimg, p_dimg))
            self.assertIsNone(r_dimg.staff_case_id)
            assert r_dimg.pending_media_attachment_id is not None

            c_old_mid = store_db.get_staff_case_with_messages(c_old.case_id)
            assert c_old_mid is not None
            self.assertEqual(c_old_mid["status"], "replied")
            self.assertEqual([m for m in c_old_mid["messages"] if m["attachment"] is not None], [])

            c_new = store_db.create_staff_case(
                account_id="gh_lib",
                reader_id="r_deb_nt",
                summary="借阅系统报错",
                latest_message="借阅系统报错，发图给老师看",
                source_batch_id=r_dq.batch.batch_id,
                source_event_seq=r_dq.seq,
            )
            c_new_detail = store_db.get_staff_case_with_messages(c_new.case_id)
            assert c_new_detail is not None
            self.assertEqual(
                [m["attachment"]["attachment_id"] for m in c_new_detail["messages"] if m["attachment"] is not None],
                [r_dimg.pending_media_attachment_id],
            )
        finally:
            store_db.close()

    def test_reclaim_uncased_image_after_auto_reply_clarification_or_emergency(self) -> None:
        store = SupportStore(
            self.root / "reclaim_img.sqlite",
            merge_enabled=False,
            context_media_window_seconds=180.0,
            clock=self.clock,
        )
        pipeline = SupportPipeline(store, fetch_media_fn=lambda _m, _u: _PNG_BYTES)
        try:
            # 1) Auto-replied batch -> image bound to batch #1 is reclaimed by next question's staff case
            p_q1 = _text_payload("图书馆几点开门？", msg_id="rec-auto-q1", reader="r_rec_auto")
            r_q1 = pipeline.ingest_sync(p_q1)
            assert r_q1.batch is not None
            self.clock.advance(1.0)
            p_img1 = _image_payload(msg_id="rec-auto-img1", reader="r_rec_auto")
            r_img1 = pipeline.ingest_sync(p_img1)
            asyncio.run(pipeline.process_ingest_side_effects(r_img1, p_img1))
            assert r_img1.pending_media_attachment_id is not None
            att1_mid = store.get_media_attachment(r_img1.pending_media_attachment_id)
            assert att1_mid is not None
            self.assertEqual(att1_mid["batch_id"], r_q1.batch.batch_id)

            self.clock.advance(2.0)
            store.commit_batch_generation(
                r_q1.batch.batch_id,
                expected_generation=r_q1.batch.generation,
                route_stage="ready_for_triage",
            )
            store.record_outbound_reply(
                account_id="gh_lib",
                reader_id="r_rec_auto",
                trigger_kind="preset_exact",
                trigger_ref_id=r_q1.batch.batch_id,
                content="开馆时间 08:00-22:00。",
                delivery_mode="direct_https",
                status="sent",
            )

            self.clock.advance(5.0)
            p_q2 = _text_payload("顺便帮我看看上面截图里的登录报错", msg_id="rec-auto-q2", reader="r_rec_auto")
            r_q2 = pipeline.ingest_sync(p_q2)
            assert r_q2.batch is not None
            att1_rebound = store.get_media_attachment(r_img1.pending_media_attachment_id)
            assert att1_rebound is not None
            self.assertEqual(att1_rebound["batch_id"], r_q2.batch.batch_id)

            store.commit_batch_generation(
                r_q2.batch.batch_id,
                expected_generation=r_q2.batch.generation,
                route_stage="ready_for_triage",
            )
            case_auto = store.create_staff_case(
                account_id="gh_lib",
                reader_id="r_rec_auto",
                summary="登录报错",
                latest_message="顺便帮我看看上面截图里的登录报错",
                source_batch_id=r_q2.batch.batch_id,
                source_event_seq=r_q2.seq,
            )
            detail_auto = store.get_staff_case_with_messages(case_auto.case_id)
            assert detail_auto is not None
            self.assertEqual(
                [m["attachment"]["attachment_id"] for m in detail_auto["messages"] if m["attachment"] is not None],
                [r_img1.pending_media_attachment_id],
            )

            # 2) In-flight normal batch -> hazard photo -> emergency reclaims photo and clears batch_id
            p_norm = _text_payload("图书馆今天开到几点？", msg_id="rec-emg-q1", reader="r_rec_emg")
            r_norm = pipeline.ingest_sync(p_norm)
            assert r_norm.batch is not None
            self.clock.advance(1.0)
            p_hazard = _image_payload(msg_id="rec-emg-img", reader="r_rec_emg")
            r_hazard = pipeline.ingest_sync(p_hazard)
            asyncio.run(pipeline.process_ingest_side_effects(r_hazard, p_hazard))
            assert r_hazard.pending_media_attachment_id is not None
            att_haz_mid = store.get_media_attachment(r_hazard.pending_media_attachment_id)
            assert att_haz_mid is not None
            self.assertEqual(att_haz_mid["batch_id"], r_norm.batch.batch_id)

            self.clock.advance(1.0)
            p_emg = _text_payload("三楼阅览室大量漏水了！", msg_id="rec-emg-txt", reader="r_rec_emg")
            r_emg = pipeline.ingest_sync(p_emg)
            self.assertEqual(r_emg.filter_decision.category, "emergency")
            assert r_emg.staff_case_id is not None

            detail_emg = store.get_staff_case_with_messages(r_emg.staff_case_id)
            assert detail_emg is not None
            self.assertEqual(
                [m["attachment"]["attachment_id"] for m in detail_emg["messages"] if m["attachment"] is not None],
                [r_hazard.pending_media_attachment_id],
            )
            att_haz_after = store.get_media_attachment(r_hazard.pending_media_attachment_id)
            assert att_haz_after is not None
            self.assertEqual(att_haz_after["case_id"], r_emg.staff_case_id)
            self.assertIsNone(att_haz_after["batch_id"])

            # Even if the earlier normal batch later escalates to its own case, it must not steal the emergency photo
            store.commit_batch_generation(
                r_norm.batch.batch_id,
                expected_generation=r_norm.batch.generation,
                route_stage="ready_for_triage",
            )
            case_norm = store.create_staff_case(
                account_id="gh_lib",
                reader_id="r_rec_emg",
                summary="开馆时间",
                latest_message="图书馆今天开到几点？",
                source_batch_id=r_norm.batch.batch_id,
                source_event_seq=r_norm.seq,
            )
            detail_norm = store.get_staff_case_with_messages(case_norm.case_id)
            assert detail_norm is not None
            self.assertEqual([m for m in detail_norm["messages"] if m["attachment"] is not None], [])

            # 3) A follow-up after a sent clarification can reclaim the screenshot for its staff case.
            p_c1 = _text_payload("老师帮我看看这个报错怎么回事", msg_id="rec-cl-q1", reader="r_rec_cl")
            r_c1 = pipeline.ingest_sync(p_c1)
            assert r_c1.batch is not None
            self.clock.advance(1.0)
            p_cimg = _image_payload(msg_id="rec-cl-img", reader="r_rec_cl")
            r_cimg = pipeline.ingest_sync(p_cimg)
            asyncio.run(pipeline.process_ingest_side_effects(r_cimg, p_cimg))
            assert r_cimg.pending_media_attachment_id is not None

            self.clock.advance(2.0)
            store.commit_batch_generation(
                r_c1.batch.batch_id,
                expected_generation=r_c1.batch.generation,
                route_stage="ready_for_triage",
            )
            store.record_outbound_reply(
                account_id="gh_lib", reader_id="r_rec_cl", trigger_kind="clarify",
                trigger_ref_id=r_c1.batch.batch_id, content="请问您是在哪个系统遇到的报错？",
                delivery_mode="direct_https", status="sent",
            )

            self.clock.advance(15.0)
            p_c2 = _text_payload("是借阅系统登录提示账号异常", msg_id="rec-cl-q2", reader="r_rec_cl")
            r_c2 = pipeline.ingest_sync(p_c2)
            assert r_c2.batch is not None
            store.commit_batch_generation(
                r_c2.batch.batch_id,
                expected_generation=r_c2.batch.generation,
                route_stage="ready_for_triage",
            )
            case_cl = store.create_staff_case(
                account_id="gh_lib",
                reader_id="r_rec_cl",
                summary="借阅系统账号异常",
                latest_message="是借阅系统登录提示账号异常",
                source_batch_id=r_c2.batch.batch_id,
                source_event_seq=r_c2.seq,
            )
            detail_cl = store.get_staff_case_with_messages(case_cl.case_id)
            assert detail_cl is not None
            self.assertEqual(
                [m["attachment"]["attachment_id"] for m in detail_cl["messages"] if m["attachment"] is not None],
                [r_cimg.pending_media_attachment_id],
            )
            att_cl = store.get_media_attachment(r_cimg.pending_media_attachment_id)
            assert att_cl is not None
            self.assertEqual(att_cl["case_id"], case_cl.case_id)
            self.assertEqual(att_cl["batch_id"], r_c2.batch.batch_id)
        finally:
            store.close()

    def test_inbox_and_images_survive_upgrade_restore_and_maintenance_until_admin_clear(self) -> None:
        db = self.root / "history.sqlite"
        backup = self.root / "legacy.sqlite"
        with SupportStore(db, clock=self.clock, retention_seconds=7 * 86400) as legacy:
            pipeline = SupportPipeline(legacy, fetch_media_fn=lambda _m, _u: _PNG_BYTES)
            payload = _image_payload(msg_id="legacy-image", reader="image-reader")
            image = pipeline.ingest_sync(payload)
            asyncio.run(pipeline.process_ingest_side_effects(image, payload))
            name = legacy.get_media_attachment(image.pending_media_attachment_id)["storage_name"]
            legacy.export_sqlite_backup(backup)

        self.clock.advance(365 * 86400)
        with SupportStore(db, clock=self.clock) as store:
            for source in ("upgrade", "restore"):
                with self.subTest(source=source):
                    if source == "restore":
                        store.restore_from_sqlite(backup, sync_media=True, media_files={name: _PNG_BYTES})
                    pipeline = SupportPipeline(store, fetch_media_fn=lambda _m, _u: _PNG_BYTES)
                    text = pipeline.ingest_sync(_text_payload("续借咨询", msg_id="new-text"))
                    payload = _image_payload(msg_id="new-image", reader="new-reader")
                    new_image = pipeline.ingest_sync(payload)
                    asyncio.run(pipeline.process_ingest_side_effects(new_image, payload))
                    self.clock.advance(365 * 86400)
                    asyncio.run(pipeline.purge_expired_now())
                    self.assertEqual({row["seq"] for row in store.list_librarian_inbox()}, {image.seq, text.seq, new_image.seq})
                    for event in (image, new_image):
                        history = store.get_inbox_message_history(event.seq)
                        self.assertFalse(history["reply_quota"]["can_reply"])
                        attachment = store.get_media_attachment(event.pending_media_attachment_id)
                        self.assertEqual(store.media_store.read_bytes(attachment["storage_name"]), _PNG_BYTES)
                    store.clear_operational_history()
                    self.assertEqual(store.list_librarian_inbox(), [])
                    self.assertEqual(store.media_store.list_existing_files(), [])

    def test_purge_expired_events_and_clear_history_delete_disk_files(self) -> None:
        store = SupportStore(
            self.root / "purge_media.sqlite",
            retention_seconds=100.0,
            clock=self.clock,
        )
        pipeline = SupportPipeline(store, fetch_media_fn=lambda _m, _u: _PNG_BYTES)
        try:
            assert store.media_store is not None
            # Image 1 at t=0 (expires at t=100)
            p1 = _image_payload(msg_id="p-img-1", reader="r_p1")
            r1 = pipeline.ingest_sync(p1)
            asyncio.run(pipeline.process_ingest_side_effects(r1, p1))
            assert r1.pending_media_attachment_id is not None
            f1 = store.get_media_attachment(r1.pending_media_attachment_id)["storage_name"]  # type: ignore[index]

            # Advance 60s -> Image 2 at t=60 (expires at t=160)
            self.clock.advance(60.0)
            p2 = _image_payload(msg_id="p-img-2", reader="r_p2")
            r2 = pipeline.ingest_sync(p2)
            asyncio.run(pipeline.process_ingest_side_effects(r2, p2))
            assert r2.pending_media_attachment_id is not None
            f2 = store.get_media_attachment(r2.pending_media_attachment_id)["storage_name"]  # type: ignore[index]

            self.assertTrue(store.media_store.exists(f1))
            self.assertTrue(store.media_store.exists(f2))

            # Advance to t=120 -> Image 1 expired, Image 2 still retained
            self.clock.advance(60.0)
            deleted = store.purge_expired_events()
            self.assertEqual(deleted, 1)
            self.assertIsNone(store.get_media_attachment(r1.pending_media_attachment_id))
            self.assertFalse(store.media_store.exists(f1))
            self.assertIsNotNone(store.get_media_attachment(r2.pending_media_attachment_id))
            self.assertTrue(store.media_store.exists(f2))

            # clear_operational_history removes remaining DB rows AND disk files
            cleared = store.clear_operational_history()
            self.assertEqual(cleared["media_attachments"], 1)
            self.assertFalse(store.media_store.exists(f2))
            self.assertEqual(store.media_store.list_existing_files(), [])
        finally:
            store.close()

    def test_purge_commit_failure_preserves_media(self) -> None:
        db = self.root / "purge_commit_failure.sqlite"
        with SupportStore(db, retention_seconds=10, clock=self.clock) as store:
            media = store.media_store
            assert media is not None
            saved = media.save_bytes(_PNG_BYTES)
            attachment_id = store.create_outbound_image_attachment(
                account_id="account", reader_id="reader", mime_type=saved.mime_type,
                byte_size=saved.byte_size, storage_name=saved.storage_name, sha256=saved.sha256,
            )
            self.clock.advance(11)

            def deny_commit(action, operation, *_):
                if action == sqlite3.SQLITE_TRANSACTION and operation == "COMMIT":
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            store._conn.set_authorizer(deny_commit)
            try:
                with self.assertRaisesRegex(sqlite3.DatabaseError, "not authorized"):
                    store.purge_expired_events()
            finally:
                store._conn.set_authorizer(None)

        with SupportStore(db, retention_seconds=10, clock=self.clock) as store:
            self.assertEqual(store.get_media_attachment(attachment_id)["fetch_status"], "ready")
            self.assertEqual(media.read_bytes(saved.storage_name), _PNG_BYTES)
            store.purge_expired_events()
            self.assertIsNone(store.get_media_attachment(attachment_id))
            self.assertFalse(media.exists(saved.storage_name))

    def test_purge_media_retry_after_restart(self) -> None:
        for phase in ("before_unlink", "after_unlink"):
            with self.subTest(phase=phase):
                db = self.root / phase / "support.sqlite"
                with SupportStore(db, retention_seconds=10, clock=self.clock) as store:
                    media = store.media_store
                    assert media is not None
                    saved = media.save_bytes(_PNG_BYTES)
                    attachment_id = store.create_outbound_image_attachment(
                        account_id="account", reader_id="reader", mime_type=saved.mime_type,
                        byte_size=saved.byte_size, storage_name=saved.storage_name, sha256=saved.sha256,
                    )
                crashed = subprocess.run(
                    [sys.executable, "-c", """
import os
import sys
from support_backend.db import SupportStore

with SupportStore(sys.argv[1], retention_seconds=10) as store:
    delete_files = store.media_store.delete_files
    def interrupt(storage_names):
        if sys.argv[3] == 'after_unlink':
            delete_files(storage_names)
        os._exit(76)
    store.media_store.delete_files = interrupt
    store.purge_expired_events(now_epoch=float(sys.argv[2]))
""", str(db), str(self.clock() + 11), phase],
                    capture_output=True, text=True, timeout=5,
                )
                self.assertEqual(crashed.returncode, 76, crashed.stderr)
                self.assertEqual(media.exists(saved.storage_name), phase == "before_unlink")
                with SupportStore(db, retention_seconds=0, clock=self.clock) as store:
                    attachment = store.get_media_attachment(attachment_id)
                    self.assertIsNotNone(attachment)
                    self.assertTrue(attachment["fetch_error"].startswith("purge_pending:"))
                    self.assertEqual(
                        media.read_bytes(saved.storage_name),
                        _PNG_BYTES if phase == "before_unlink" else None,
                    )
                    store.purge_expired_events()
                    self.assertIsNone(store.get_media_attachment(attachment_id))
                    self.assertFalse(media.exists(saved.storage_name))

    def test_purge_keeps_failed_media_for_retry_after_reopen(self) -> None:
        db = self.root / "retry_media.sqlite"
        with SupportStore(db, retention_seconds=10, clock=self.clock) as store:
            media = store.media_store
            assert media is not None
            pipeline = SupportPipeline(store, fetch_media_fn=lambda _m, _u: _PNG_BYTES)
            attachments = []
            for reader in ("blocked", "removable"):
                payload = _image_payload(msg_id=reader, reader=reader)
                image = pipeline.ingest_sync(payload)
                asyncio.run(pipeline.process_ingest_side_effects(image, payload))
                attachments.append(store.get_media_attachment(image.pending_media_attachment_id))
            blocked, removable = attachments
            blocked_path = media.root_dir / blocked["storage_name"]
            unlink = Path.unlink

            def fail_unlink(path: Path, missing_ok: bool = False) -> None:
                if path == blocked_path:
                    raise PermissionError("image is locked")
                unlink(path, missing_ok=missing_ok)

            self.clock.advance(11)
            with patch.object(Path, "unlink", fail_unlink):
                with self.assertRaisesRegex(PermissionError, "image is locked"):
                    store.purge_expired_events()
            self.assertEqual(blocked_path.read_bytes(), _PNG_BYTES)
            self.assertIsNotNone(store.get_media_attachment(blocked["attachment_id"]))
            self.assertIsNone(store.get_media_attachment(removable["attachment_id"]))
            self.assertFalse(media.exists(removable["storage_name"]))
            self.assertEqual(store.history_table_counts()["inbound_events"], 1)

        with SupportStore(db, retention_seconds=10, clock=self.clock) as store:
            self.assertEqual(store.purge_expired_events(), 1)
            self.assertIsNone(store.get_media_attachment(blocked["attachment_id"]))
            self.assertFalse(blocked_path.exists())

    def test_purge_only_removes_unreferenced_managed_regular_files(self) -> None:
        with SupportStore(self.root / "media_boundaries.sqlite", retention_seconds=10, clock=self.clock) as store:
            media = store.media_store
            assert media is not None
            shared = media.save_bytes(_PNG_BYTES)
            pending = media.save_bytes(_PNG_BYTES)
            outside = self.root / ("1" * 32 + ".png")
            outside.write_bytes(_PNG_BYTES)
            linked = media.root_dir / ("2" * 32 + ".png")
            linked.symlink_to(outside)
            directory = media.root_dir / ("3" * 32 + ".png")
            directory.mkdir()
            unrelated = media.root_dir / "administrator.png"
            unrelated.write_bytes(_PNG_BYTES)

            def attach(name: str) -> int:
                return store.create_outbound_image_attachment(
                    account_id="account", reader_id="reader", mime_type=shared.mime_type,
                    byte_size=shared.byte_size, storage_name=name, sha256=shared.sha256,
                )

            expired = [attach(name) for name in (
                shared.storage_name, f"../{outside.name}", linked.name, directory.name,
                unrelated.name, "4" * 32 + ".png",
            )]
            self.clock.advance(6)
            live_id = attach(shared.storage_name)
            self.clock.advance(5)
            store.purge_expired_events()

            for att_id in expired:
                self.assertIsNone(store.get_media_attachment(att_id))
            self.assertIsNotNone(store.get_media_attachment(live_id))
            self.assertEqual(media.read_bytes(shared.storage_name), _PNG_BYTES)
            self.assertEqual(media.read_bytes(pending.storage_name), _PNG_BYTES)
            self.assertEqual(outside.read_bytes(), _PNG_BYTES)
            self.assertTrue(linked.is_symlink())
            self.assertTrue(directory.is_dir())
            self.assertEqual(unrelated.read_bytes(), _PNG_BYTES)

if __name__ == "__main__":
    unittest.main()
