from __future__ import annotations

import asyncio
import os
import stat
import unittest
from support_backend.db import SupportStore
from support_backend.pipeline import SupportPipeline

if __package__:
    from tests._multimodal_store_pipeline_fixtures import (
        _GIF_BYTES,
        _ImageSchemeAAndRetentionTestsSupport,
        _JPEG_BYTES,
        _PNG_BYTES,
        _image_payload,
        _link_payload,
        _text_payload,
    )
else:
    from _multimodal_store_pipeline_fixtures import (
        _GIF_BYTES,
        _ImageSchemeAAndRetentionTestsSupport,
        _JPEG_BYTES,
        _PNG_BYTES,
        _image_payload,
        _link_payload,
        _text_payload,
    )

class ImageSchemeAAndRetentionTests(_ImageSchemeAAndRetentionTestsSupport):
    def test_isolated_image_silent_download_sanitized_projection_and_gif(self) -> None:
        store = SupportStore(self.root / "img_iso.sqlite", clock=self.clock)
        sent_texts: list[tuple[str, str]] = []
        fetch_calls: list[tuple[str, str]] = []

        def fake_fetch(media_id: str, pic_url: str) -> bytes:
            fetch_calls.append((media_id, pic_url))
            return _GIF_BYTES if media_id == "m_gif" else _PNG_BYTES

        pipeline = SupportPipeline(
            store,
            send_text_fn=lambda r, c: (sent_texts.append((r, c)), {"ok": True})[1],
            fetch_media_fn=fake_fetch,
            auto_reply_enabled=True,
        )
        try:
            boot_seq = store.poll_inbound_message_notifications(after_seq=None)["latest_seq"]
            p_png = _image_payload(msg_id="img-1", media_id="m_png", pic_url="https://mmbiz.qpic.cn/a/0")
            res = pipeline.ingest_sync(p_png)
            asyncio.run(pipeline.process_ingest_side_effects(res, p_png))

            self.assertEqual(res.filter_decision.category, "unsupported")
            self.assertIsNone(res.batch)
            self.assertIsNone(res.staff_case_id)
            self.assertEqual(sent_texts, [])
            self.assertEqual(fetch_calls, [("m_png", "https://mmbiz.qpic.cn/a/0")])
            assert res.pending_media_attachment_id is not None

            att = store.get_media_attachment(res.pending_media_attachment_id)
            assert att is not None
            self.assertEqual(att["fetch_status"], "ready")
            self.assertEqual(att["mime_type"], "image/png")
            self.assertEqual(att["byte_size"], len(_PNG_BYTES))
            assert store.media_store is not None
            disk_file = store.media_store.root_dir / att["storage_name"]
            self.assertTrue(disk_file.is_file())
            self.assertEqual(stat.S_IMODE(os.stat(disk_file).st_mode), 0o600)
            self.assertEqual(store.list_retained_media_storage_names(), [att["storage_name"]])

            # Check sanitized inbox & history projection
            inbox = store.list_librarian_inbox(limit=10)
            self.assertEqual(len(inbox), 1)
            pub_att = inbox[0]["attachment"]
            self.assertEqual(
                pub_att,
                {
                    "attachment_id": res.pending_media_attachment_id,
                    "url": f"/dashboard/media/{res.pending_media_attachment_id}",
                    "mime_type": "image/png",
                    "byte_size": len(_PNG_BYTES),
                    "fetch_status": "ready",
                    "is_gif": False,
                },
            )
            for forbidden in ("storage_name", "reader_id", "account_id", "wechat_media_id", "source_url"):
                self.assertNotIn(forbidden, pub_att)

            hist = store.get_inbox_message_history(res.seq)
            assert hist is not None
            self.assertEqual(hist["items"][0]["attachment"], pub_att)

            # Notification preview for image
            notif = store.poll_inbound_message_notifications(after_seq=boot_seq)
            self.assertEqual(notif["items"][0]["message_preview"], "[图片消息]")

            # GIF image sets is_gif=True
            p_gif = _image_payload(msg_id="img-gif", media_id="m_gif", reader="openid_gif")
            res_gif = pipeline.ingest_sync(p_gif)
            asyncio.run(pipeline.process_ingest_side_effects(res_gif, p_gif))
            inbox_by_seq = {row["seq"]: row for row in store.list_librarian_inbox(limit=10)}
            self.assertTrue(inbox_by_seq[res_gif.seq]["attachment"]["is_gif"])

            # Failed fetch marks status='failed' and never raises
            def failing_fetch(_mid: str, _url: str) -> bytes:
                raise RuntimeError("network_timeout")

            pipe_fail = SupportPipeline(store, fetch_media_fn=failing_fetch)
            p_bad = _image_payload(msg_id="img-bad", media_id="m_bad", reader="openid_fail")
            res_bad = pipe_fail.ingest_sync(p_bad)
            asyncio.run(pipe_fail.process_ingest_side_effects(res_bad, p_bad))
            assert res_bad.pending_media_attachment_id is not None
            bad_att = store.get_media_attachment(res_bad.pending_media_attachment_id)
            assert bad_att is not None
            self.assertEqual(bad_att["fetch_status"], "failed")
            self.assertEqual(bad_att["fetch_error"], "RuntimeError")

            # Missing fetch_media_fn marks media_fetch_unavailable
            pipe_none = SupportPipeline(store, fetch_media_fn=None)
            p_unavail = _image_payload(msg_id="img-unavail", media_id="m_unavail", reader="openid_none")
            res_unavail = pipe_none.ingest_sync(p_unavail)
            asyncio.run(pipe_none.process_ingest_side_effects(res_unavail, p_unavail))
            assert res_unavail.pending_media_attachment_id is not None
            unavail_att = store.get_media_attachment(res_unavail.pending_media_attachment_id)
            assert unavail_att is not None
            self.assertEqual(unavail_att["fetch_status"], "failed")
            self.assertEqual(unavail_att["fetch_error"], "media_fetch_unavailable")
        finally:
            store.close()

    def test_image_active_case_append_and_pre_question_auto_attach(self) -> None:
        store = SupportStore(
            self.root / "img_case.sqlite",
            merge_enabled=True,
            context_media_window_seconds=180.0,
            clock=self.clock,
        )
        pipeline = SupportPipeline(store, fetch_media_fn=lambda _m, _u: _JPEG_BYTES)
        try:
            # A) Image arriving when active open or replied case exists appends directly & reopens replied -> open
            c1 = store.create_staff_case(
                account_id="gh_lib",
                reader_id="r_active",
                summary="机器报错",
                latest_message="自助借还机提示故障",
            )
            self.assertTrue(store.mark_staff_case_replied(c1.case_id, "请发一下屏幕照片", operator_username="lib1"))
            self.assertEqual(store.get_staff_case_with_messages(c1.case_id)["status"], "replied")  # type: ignore[index]

            p_img_case = _image_payload(msg_id="img-case-1", reader="r_active")
            r_ic = pipeline.ingest_sync(p_img_case)
            asyncio.run(pipeline.process_ingest_side_effects(r_ic, p_img_case))
            self.assertEqual(r_ic.staff_case_id, c1.case_id)
            assert r_ic.pending_media_attachment_id is not None

            updated_c1 = store.get_staff_case_with_messages(c1.case_id)
            assert updated_c1 is not None
            self.assertEqual(updated_c1["status"], "open")
            self.assertEqual(updated_c1["latest_message"], "[图片消息]")
            att_msgs = [m for m in updated_c1["messages"] if m["attachment"] is not None]
            self.assertEqual(len(att_msgs), 1)
            self.assertEqual(att_msgs[0]["attachment"]["attachment_id"], r_ic.pending_media_attachment_id)
            self.assertEqual(att_msgs[0]["attachment"]["mime_type"], "image/jpeg")

            # B) Image followed by text within 180s does NOT modify AI batch text,
            #    AND auto-attaches to staff case when batch creates OR appends a case!
            p_pre_img = _image_payload(msg_id="img-pre-1", reader="r_pre")
            r_pre_img = pipeline.ingest_sync(p_pre_img)
            asyncio.run(pipeline.process_ingest_side_effects(r_pre_img, p_pre_img))
            self.assertIsNone(r_pre_img.batch)
            self.assertIsNone(r_pre_img.staff_case_id)
            assert r_pre_img.pending_media_attachment_id is not None

            self.clock.advance(30.0)
            p_q = _text_payload("这个错误码是什么意思？", msg_id="q-after-img", reader="r_pre")
            r_q = pipeline.ingest_sync(p_q)
            assert r_q.batch is not None
            outcome = store.flush_batch(r_q.batch.batch_id)
            assert outcome is not None
            # AI text MUST stay pure text (image NOT injected into prompt text)
            self.assertEqual(outcome.batch.merged_text, "这个错误码是什么意思？")

            # Escalating batch to a new staff case auto-attaches the image
            c2 = store.create_staff_case(
                account_id="gh_lib",
                reader_id="r_pre",
                summary="错误码求助",
                latest_message=outcome.batch.merged_text or "",
                source_batch_id=r_q.batch.batch_id,
                source_event_seq=r_q.seq,
            )
            c2_detail = store.get_staff_case_with_messages(c2.case_id)
            assert c2_detail is not None
            c2_att_ids = [
                m["attachment"]["attachment_id"]
                for m in c2_detail["messages"]
                if m["attachment"] is not None
            ]
            self.assertEqual(c2_att_ids, [r_pre_img.pending_media_attachment_id])

            # Same auto-attach when appending a follow-up batch with a pre-bound image
            store.close_staff_case(c2.case_id, resolution_note="暂结", closed_by="lib1")
            self.clock.advance(20.0)
            p_pre_img2 = _image_payload(msg_id="img-pre-2", reader="r_pre")
            r_pre_img2 = pipeline.ingest_sync(p_pre_img2)
            asyncio.run(pipeline.process_ingest_side_effects(r_pre_img2, p_pre_img2))
            assert r_pre_img2.pending_media_attachment_id is not None
            self.clock.advance(20.0)
            p_q2 = _text_payload("补充第二张报错截图", msg_id="q-after-img-2", reader="r_pre")
            r_q2 = pipeline.ingest_sync(p_q2)
            assert r_q2.batch is not None
            store.flush_batch(r_q2.batch.batch_id)
            store.append_followup_to_staff_case(
                c2.case_id,
                merged_text="补充第二张报错截图",
                source_batch_id=r_q2.batch.batch_id,
                source_event_seq=r_q2.seq,
            )
            c2_after = store.get_staff_case_with_messages(c2.case_id)
            assert c2_after is not None
            c2_att_ids_after = [
                m["attachment"]["attachment_id"]
                for m in c2_after["messages"]
                if m["attachment"] is not None
            ]
            self.assertEqual(
                c2_att_ids_after,
                [r_pre_img.pending_media_attachment_id, r_pre_img2.pending_media_attachment_id],
            )
        finally:
            store.close()

    def test_text_then_image_during_inflight_batch_attaches_on_case_and_stays_visible_on_auto_reply(self) -> None:
        # 1) Immediate mode (merge_enabled=False): text -> image during `processing` batch -> staff case
        store_imm = SupportStore(
            self.root / "img_after_text_imm.sqlite",
            merge_enabled=False,
            max_preempts=0,
            context_media_window_seconds=180.0,
            clock=self.clock,
        )
        pipe_imm = SupportPipeline(store_imm, fetch_media_fn=lambda _m, _u: _PNG_BYTES)
        try:
            q_imm = _text_payload("老师我借阅系统登录报错，截图发给您", msg_id="imm-q-1", reader="r_imm_case")
            r_q = pipe_imm.ingest_sync(q_imm)
            assert r_q.batch is not None
            self.assertEqual(r_q.batch.status, "processing")

            self.clock.advance(2.0)
            p_img = _image_payload(msg_id="imm-img-1", reader="r_imm_case")
            r_img = pipe_imm.ingest_sync(p_img)
            asyncio.run(pipe_imm.process_ingest_side_effects(r_img, p_img))
            self.assertIsNone(r_img.batch)
            self.assertIsNone(r_img.staff_case_id)
            assert r_img.pending_media_attachment_id is not None

            # Scheme A: batch text / generation / message_count remain pure text (AI never sees image)
            batch_mid = store_imm.get_batch(r_q.batch.batch_id)
            assert batch_mid is not None
            self.assertEqual(batch_mid.message_count, 1)
            self.assertEqual(batch_mid.generation, 1)
            self.assertEqual(batch_mid.merged_text, "老师我借阅系统登录报错，截图发给您")

            att_mid = store_imm.get_media_attachment(r_img.pending_media_attachment_id)
            assert att_mid is not None
            self.assertEqual(att_mid["batch_id"], r_q.batch.batch_id)
            self.assertIsNone(att_mid["case_id"])

            self.clock.advance(2.0)
            store_imm.commit_batch_generation(
                r_q.batch.batch_id,
                expected_generation=r_q.batch.generation,
                route_stage="ready_for_triage",
            )
            case_imm = store_imm.create_staff_case(
                account_id="gh_lib",
                reader_id="r_imm_case",
                summary="借阅系统登录报错",
                latest_message="老师我借阅系统登录报错，截图发给您",
                source_batch_id=r_q.batch.batch_id,
                source_event_seq=r_q.seq,
            )
            detail_imm = store_imm.get_staff_case_with_messages(case_imm.case_id)
            assert detail_imm is not None
            att_ids_imm = [
                m["attachment"]["attachment_id"]
                for m in detail_imm["messages"]
                if m["attachment"] is not None
            ]
            self.assertEqual(att_ids_imm, [r_img.pending_media_attachment_id])
            att_after = store_imm.get_media_attachment(r_img.pending_media_attachment_id)
            assert att_after is not None
            self.assertEqual(att_after["case_id"], case_imm.case_id)

            # Inbox topic history for seq=1 includes the screenshot seq=2 (and vice versa)
            hist_q = store_imm.get_inbox_message_history(r_q.seq)
            assert hist_q is not None
            hist_seqs = [it["seq"] for it in hist_q["items"] if it["role"] == "reader"]
            self.assertEqual(hist_seqs, [r_q.seq, r_img.seq])

            # 2) Immediate mode queued batch (preempt_locked=1): image binds to latest queued batch
            q_lock_1 = _text_payload("第一个问题处理中", msg_id="imm-lock-1", reader="r_imm_queued")
            r_lock_1 = pipe_imm.ingest_sync(q_lock_1)
            assert r_lock_1.batch is not None
            self.clock.advance(1.0)
            q_lock_2 = _text_payload("第二个排队问题附图", msg_id="imm-lock-2", reader="r_imm_queued")
            r_lock_2 = pipe_imm.ingest_sync(q_lock_2)
            assert r_lock_2.batch is not None
            self.assertEqual(r_lock_2.batch.status, "queued")
            self.clock.advance(1.0)
            p_img_q = _image_payload(msg_id="imm-queued-img", reader="r_imm_queued")
            r_img_q = pipe_imm.ingest_sync(p_img_q)
            asyncio.run(pipe_imm.process_ingest_side_effects(r_img_q, p_img_q))
            assert r_img_q.pending_media_attachment_id is not None
            att_q = store_imm.get_media_attachment(r_img_q.pending_media_attachment_id)
            assert att_q is not None
            self.assertEqual(att_q["batch_id"], r_lock_2.batch.batch_id)

            # 3) Immediate mode auto-reply without creating a case must NOT hide the unseen image
            q_auto = _text_payload("图书馆几点开门？", msg_id="imm-auto-q", reader="r_imm_auto")
            r_auto = pipe_imm.ingest_sync(q_auto)
            assert r_auto.batch is not None
            self.clock.advance(1.0)
            p_auto_img = _image_payload(msg_id="imm-auto-img", reader="r_imm_auto")
            r_auto_img = pipe_imm.ingest_sync(p_auto_img)
            asyncio.run(pipe_imm.process_ingest_side_effects(r_auto_img, p_auto_img))
            store_imm.commit_batch_generation(
                r_auto.batch.batch_id,
                expected_generation=r_auto.batch.generation,
                route_stage="ready_for_triage",
            )
            store_imm.record_outbound_reply(
                account_id="gh_lib",
                reader_id="r_imm_auto",
                trigger_kind="tier2_short",
                trigger_ref_id=r_auto.batch.batch_id,
                content="图书馆开馆时间为 08:00-22:00。",
                delivery_mode="direct_https",
                status="sent",
            )
            visible_seqs_imm = {
                row["seq"]
                for row in store_imm.list_librarian_inbox(limit=50, hide_auto_replied=True)
            }
            self.assertNotIn(r_auto.seq, visible_seqs_imm)
            self.assertIn(r_auto_img.seq, visible_seqs_imm)
            self.assertEqual(store_imm.count_librarian_inbox(hide_auto_replied=True), len(visible_seqs_imm))

            # 3b) Reopening a closed case via follow-up batch with post-text image also attaches screenshot
            store_imm.close_staff_case(case_imm.case_id, resolution_note="已处理", closed_by="lib1")
            self.clock.advance(10.0)
            q_reopen = _text_payload("刚才那个借阅系统登录报错还是出现，附新截图", msg_id="imm-reopen-q", reader="r_imm_case")
            r_reopen = pipe_imm.ingest_sync(q_reopen)
            assert r_reopen.batch is not None
            self.clock.advance(1.0)
            p_reopen_img = _image_payload(msg_id="imm-reopen-img", reader="r_imm_case")
            r_reopen_img = pipe_imm.ingest_sync(p_reopen_img)
            asyncio.run(pipe_imm.process_ingest_side_effects(r_reopen_img, p_reopen_img))
            assert r_reopen_img.pending_media_attachment_id is not None
            store_imm.commit_batch_generation(
                r_reopen.batch.batch_id,
                expected_generation=r_reopen.batch.generation,
                route_stage="ready_for_triage",
            )
            reopened = store_imm.reopen_recent_closed_staff_case_if_matching(
                account_id="gh_lib",
                reader_id="r_imm_case",
                merged_text="刚才那个借阅系统登录报错还是出现，附新截图",
                source_batch_id=r_reopen.batch.batch_id,
                source_event_seq=r_reopen.seq,
            )
            assert reopened is not None
            self.assertEqual(reopened.case_id, case_imm.case_id)
            reopened_detail = store_imm.get_staff_case_with_messages(case_imm.case_id)
            assert reopened_detail is not None
            self.assertEqual(
                [m["attachment"]["attachment_id"] for m in reopened_detail["messages"] if m["attachment"] is not None],
                [r_img.pending_media_attachment_id, r_reopen_img.pending_media_attachment_id],
            )
        finally:
            store_imm.close()

        # 4) Debounce mode (merge_enabled=True): images during `open` AND during post-flush triage,
        #    plus auto-reply with text->image->text keeping the unseen image visible
        store_db = SupportStore(
            self.root / "img_after_text_deb.sqlite",
            merge_enabled=True,
            context_media_window_seconds=180.0,
            clock=self.clock,
        )
        pipe_db = SupportPipeline(store_db, fetch_media_fn=lambda _m, _u: _JPEG_BYTES)
        try:
            q_d = _text_payload("馆际互借申请失败，马上发截图", msg_id="deb-q-1", reader="r_deb_case")
            r_qd = pipe_db.ingest_sync(q_d)
            assert r_qd.batch is not None
            self.assertEqual(r_qd.batch.status, "open")

            # Image 1 arrives during `open` debounce window
            self.clock.advance(1.0)
            p_d1 = _image_payload(msg_id="deb-img-1", reader="r_deb_case")
            r_d1 = pipe_db.ingest_sync(p_d1)
            asyncio.run(pipe_db.process_ingest_side_effects(r_d1, p_d1))
            assert r_d1.pending_media_attachment_id is not None

            # Debounce flushes batch -> LLM triage runs -> Image 2 arrives before case creation
            self.clock.advance(3.0)
            out_d = store_db.flush_batch(r_qd.batch.batch_id)
            assert out_d is not None
            self.assertEqual(out_d.batch.merged_text, "馆际互借申请失败，马上发截图")

            self.clock.advance(2.0)
            p_d2 = _image_payload(msg_id="deb-img-2", reader="r_deb_case")
            r_d2 = pipe_db.ingest_sync(p_d2)
            asyncio.run(pipe_db.process_ingest_side_effects(r_d2, p_d2))
            assert r_d2.pending_media_attachment_id is not None

            self.clock.advance(1.0)
            case_d = store_db.create_staff_case(
                account_id="gh_lib",
                reader_id="r_deb_case",
                summary="馆际互借申请失败",
                latest_message=out_d.batch.merged_text or "",
                source_batch_id=r_qd.batch.batch_id,
                source_event_seq=r_qd.seq,
            )
            detail_d = store_db.get_staff_case_with_messages(case_d.case_id)
            assert detail_d is not None
            att_ids_d = [
                m["attachment"]["attachment_id"]
                for m in detail_d["messages"]
                if m["attachment"] is not None
            ]
            self.assertEqual(
                att_ids_d,
                [r_d1.pending_media_attachment_id, r_d2.pending_media_attachment_id],
            )
            hist_d = store_db.get_inbox_message_history(r_qd.seq)
            assert hist_d is not None
            self.assertEqual(
                [it["seq"] for it in hist_d["items"] if it["role"] == "reader"],
                [r_qd.seq, r_d1.seq, r_d2.seq],
            )

            # Auto-reply on text -> image -> text in debounce mode must NOT hide the unseen image
            q_da1 = _text_payload("请问周末几点闭馆", msg_id="deb-auto-1", reader="r_deb_auto")
            r_da1 = pipe_db.ingest_sync(q_da1)
            assert r_da1.batch is not None
            self.clock.advance(1.0)
            p_da_img = _image_payload(msg_id="deb-auto-img", reader="r_deb_auto")
            r_da_img = pipe_db.ingest_sync(p_da_img)
            asyncio.run(pipe_db.process_ingest_side_effects(r_da_img, p_da_img))
            self.clock.advance(1.0)
            q_da2 = _text_payload("周日也是一样吗", msg_id="deb-auto-2", reader="r_deb_auto")
            r_da2 = pipe_db.ingest_sync(q_da2)
            assert r_da2.batch is not None
            self.assertEqual(r_da2.batch.batch_id, r_da1.batch.batch_id)

            store_db.flush_batch(r_da1.batch.batch_id)
            store_db.record_outbound_reply(
                account_id="gh_lib",
                reader_id="r_deb_auto",
                trigger_kind="preset_decision",
                trigger_ref_id=r_da1.batch.batch_id,
                content="周末闭馆时间均为 22:00。",
                delivery_mode="direct_https",
                status="sent",
            )
            visible_seqs_db = {
                row["seq"]
                for row in store_db.list_librarian_inbox(limit=50, hide_auto_replied=True)
            }
            self.assertNotIn(r_da1.seq, visible_seqs_db)
            self.assertNotIn(r_da2.seq, visible_seqs_db)
            self.assertIn(r_da_img.seq, visible_seqs_db)
        finally:
            store_db.close()

    def test_pre_emergency_image_and_link_auto_attach_within_window(self) -> None:
        store = SupportStore(
            self.root / "img_emergency.sqlite",
            merge_enabled=False,
            context_media_window_seconds=180.0,
            clock=self.clock,
        )
        pipeline = SupportPipeline(store, fetch_media_fn=lambda _m, _u: _JPEG_BYTES)
        try:
            # 1) Photo + link sent within context_media_window_seconds before emergency text attach to case
            p_img = _image_payload(msg_id="emg-img-1", reader="r_emg")
            r_img = pipeline.ingest_sync(p_img)
            asyncio.run(pipeline.process_ingest_side_effects(r_img, p_img))
            assert r_img.pending_media_attachment_id is not None
            self.assertIsNone(r_img.staff_case_id)

            self.clock.advance(2.0)
            p_link = _link_payload(
                msg_id="emg-link-1",
                reader="r_emg",
                title="楼层平面位置",
                url="https://lib.stu.edu.cn/map/3f",
            )
            r_link = pipeline.ingest_sync(p_link)
            self.assertIsNone(r_link.staff_case_id)

            self.clock.advance(1.0)
            p_bare_url = _text_payload("https://lib.stu.edu.cn/hazard/3f-pipe", msg_id="emg-url-1", reader="r_emg")
            r_bare_url = pipeline.ingest_sync(p_bare_url)
            self.assertEqual(r_bare_url.filter_decision.reason, "text_only_url")
            self.assertIsNone(r_bare_url.staff_case_id)

            self.clock.advance(2.0)
            p_emg = _text_payload("三楼阅览室大量漏水了！", msg_id="emg-txt-1", reader="r_emg")
            r_emg = pipeline.ingest_sync(p_emg)
            self.assertEqual(r_emg.filter_decision.category, "emergency")
            assert r_emg.staff_case_id is not None

            detail = store.get_staff_case_with_messages(r_emg.staff_case_id)
            assert detail is not None
            self.assertEqual(detail["case_kind"], "emergency")
            self.assertEqual(detail["messages"][0]["content"], "三楼阅览室大量漏水了！")
            att_msgs = [m for m in detail["messages"] if m["attachment"] is not None]
            link_msgs = [m for m in detail["messages"] if m["link_meta"] is not None]
            self.assertEqual(len(att_msgs), 1)
            self.assertEqual(att_msgs[0]["attachment"]["attachment_id"], r_img.pending_media_attachment_id)
            self.assertEqual(att_msgs[0]["attachment"]["mime_type"], "image/jpeg")
            self.assertEqual(
                [m["link_meta"]["url"] for m in link_msgs],
                ["https://lib.stu.edu.cn/map/3f", "https://lib.stu.edu.cn/hazard/3f-pipe"],
            )

            att_row = store.get_media_attachment(r_img.pending_media_attachment_id)
            assert att_row is not None
            self.assertEqual(att_row["case_id"], r_emg.staff_case_id)

            hist = store.get_inbox_message_history(r_emg.seq)
            assert hist is not None
            self.assertEqual(
                [it["seq"] for it in hist["items"] if it["role"] == "reader"],
                [r_img.seq, r_link.seq, r_bare_url.seq, r_emg.seq],
            )

            # Already-consumed image/link must NOT be re-attached to a later emergency case
            self.clock.advance(5.0)
            p_emg2 = _text_payload("二楼水管爆管了！", msg_id="emg-txt-2", reader="r_emg")
            r_emg2 = pipeline.ingest_sync(p_emg2)
            self.assertEqual(r_emg2.filter_decision.category, "emergency")
            assert r_emg2.staff_case_id is not None
            detail2 = store.get_staff_case_with_messages(r_emg2.staff_case_id)
            assert detail2 is not None
            self.assertEqual([m for m in detail2["messages"] if m["attachment"] is not None], [])
            self.assertEqual([m for m in detail2["messages"] if m["link_meta"] is not None], [])

            # 2) Image older than context_media_window_seconds is NOT attached to emergency case
            p_old_img = _image_payload(msg_id="emg-old-img", reader="r_emg_old")
            r_old_img = pipeline.ingest_sync(p_old_img)
            asyncio.run(pipeline.process_ingest_side_effects(r_old_img, p_old_img))
            assert r_old_img.pending_media_attachment_id is not None

            self.clock.advance(181.0)
            p_emg_late = _text_payload("四楼有人晕倒了需要急救", msg_id="emg-txt-late", reader="r_emg_old")
            r_emg_late = pipeline.ingest_sync(p_emg_late)
            self.assertEqual(r_emg_late.filter_decision.category, "emergency")
            assert r_emg_late.staff_case_id is not None

            detail_late = store.get_staff_case_with_messages(r_emg_late.staff_case_id)
            assert detail_late is not None
            self.assertEqual([m for m in detail_late["messages"] if m["attachment"] is not None], [])
            old_att = store.get_media_attachment(r_old_img.pending_media_attachment_id)
            assert old_att is not None
            self.assertIsNone(old_att["case_id"])
        finally:
            store.close()

if __name__ == "__main__":
    unittest.main()
