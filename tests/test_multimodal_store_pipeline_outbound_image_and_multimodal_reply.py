from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile
import threading
import unittest
from typing import Any
from support_backend.db import SupportStore
from support_backend.filters import classify_message
from support_backend.pipeline import SupportPipeline

if __package__:
    from tests._multimodal_store_pipeline_fixtures import (
        _FakeClock,
        _GIF_BYTES,
        _JPEG_BYTES,
        _PNG_BYTES,
        _WEBP_BYTES,
        _image_payload,
        _text_payload,
    )
else:
    from _multimodal_store_pipeline_fixtures import (
        _FakeClock,
        _GIF_BYTES,
        _JPEG_BYTES,
        _PNG_BYTES,
        _WEBP_BYTES,
        _image_payload,
        _text_payload,
    )

class OutboundImageAndMultimodalReplyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.clock = _FakeClock()

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def test_deliver_staff_image_and_multimodal_replies_and_quota(self) -> None:
        store = SupportStore(self.root / "outbound.sqlite", clock=self.clock)
        text_calls: list[tuple[str, str]] = []
        image_calls: list[tuple[str, int, str, str]] = []
        image_should_fail = False

        def fake_send_text(reader_id: str, content: str) -> dict[str, Any]:
            text_calls.append((reader_id, content))
            return {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 25}

        def fake_send_image(
            reader_id: str, image_bytes: bytes, filename: str, mime_type: str
        ) -> dict[str, Any]:
            image_calls.append((reader_id, len(image_bytes), filename, mime_type))
            if image_should_fail:
                return {"ok": False, "errcode": 45047, "errmsg": "out of response count limit", "duration_ms": 30}
            return {"ok": True, "errcode": 0, "errmsg": "ok", "wechat_media_id": "wx_out_media_99", "duration_ms": 40}

        pipeline = SupportPipeline(
            store,
            send_text_fn=fake_send_text,
            send_image_fn=fake_send_image,
        )
        try:
            # Reader sends inbound message to open 48h window (quota = 5)
            q_p = _text_payload("请问二楼自习室怎么走？", msg_id="out-q1", reader="r_out")
            ing = store.ingest_event(q_p, classify_message("text", q_p["content"]))
            case = store.create_staff_case(
                account_id="gh_lib",
                reader_id="r_out",
                summary="二楼路线",
                latest_message=q_p["content"],
                source_batch_id=ing.batch.batch_id if ing.batch else None,
                source_event_seq=ing.seq,
            )

            q_init = store.get_reader_reply_quota("gh_lib", "r_out")
            self.assertEqual(q_init["remaining_quota"], 5)
            self.assertEqual(q_init["quota_remaining"], 5)

            # 1) Reject invalid bytes / WebP for WeChat outbound without calling send_image_fn
            bad_res = asyncio.run(
                pipeline.deliver_staff_image_reply(
                    account_id="gh_lib",
                    reader_id="r_out",
                    trigger_ref_id=ing.seq,
                    image_bytes=_WEBP_BYTES,
                    filename="map.webp",
                    operator_username="lib1",
                )
            )
            self.assertFalse(bad_res["ok"])
            self.assertEqual(bad_res["errmsg"], "unsupported_wechat_outbound_format")
            self.assertIsNone(bad_res["reply_id"])
            self.assertIsNone(bad_res["attachment_id"])
            self.assertEqual(len(image_calls), 0)

            # 2) Empty multimodal reply returns empty_reply
            empty_res = asyncio.run(
                pipeline.deliver_staff_multimodal_reply(
                    account_id="gh_lib",
                    reader_id="r_out",
                    trigger_ref_id=ing.seq,
                    text="   ",
                    image_bytes=None,
                )
            )
            self.assertFalse(empty_res["ok"])
            self.assertFalse(empty_res["partial_sent"])
            self.assertEqual(empty_res["sent_count"], 0)
            self.assertEqual(empty_res["errmsg"], "empty_reply")

            # 3) Text-only multimodal reply -> sent_count=1, remaining_quota=4
            self.clock.advance(5.0)
            res_text = asyncio.run(
                pipeline.deliver_staff_multimodal_reply(
                    account_id="gh_lib",
                    reader_id="r_out",
                    trigger_ref_id=ing.seq,
                    text="请从大厅主楼梯上二楼右转。",
                    image_bytes=None,
                    operator_username="lib1",
                )
            )
            self.assertTrue(res_text["ok"])
            self.assertFalse(res_text["partial_sent"])
            self.assertEqual(res_text["sent_count"], 1)
            self.assertIsNotNone(res_text["text_result"])
            self.assertIsNone(res_text["image_result"])
            self.assertEqual(store.get_reader_reply_quota("gh_lib", "r_out")["remaining_quota"], 4)

            # 4) Image-only multimodal reply on staff case -> sent_count=1, remaining_quota=3
            self.clock.advance(5.0)
            res_img = asyncio.run(
                pipeline.deliver_staff_multimodal_reply(
                    account_id="gh_lib",
                    reader_id="r_out",
                    trigger_ref_id=case.case_id,
                    text="",
                    image_bytes=_PNG_BYTES,
                    image_filename="floor2.png",
                    operator_username="lib1",
                    trigger_kind="staff_case_reply",
                    case_id=case.case_id,
                )
            )
            self.assertTrue(res_img["ok"])
            self.assertFalse(res_img["partial_sent"])
            self.assertEqual(res_img["sent_count"], 1)
            self.assertIsNone(res_img["text_result"])
            assert res_img["image_result"] is not None
            att_id = res_img["image_result"]["attachment_id"]
            self.assertIsNotNone(att_id)
            case_after_image_reply = store.get_staff_case_target(case.case_id)
            assert case_after_image_reply is not None
            self.assertEqual(case_after_image_reply["status"], "replied")
            att_row = store.get_media_attachment(att_id)
            assert att_row is not None
            self.assertEqual(att_row["direction"], "outbound")
            self.assertEqual(att_row["reply_id"], res_img["image_result"]["reply_id"])
            self.assertEqual(att_row["case_id"], case.case_id)
            self.assertEqual(att_row["wechat_media_id"], "wx_out_media_99")
            self.assertEqual(store.get_reader_reply_quota("gh_lib", "r_out")["remaining_quota"], 3)

            # Verify inbox & case & history expose outbound image attachment cleanly and deduplicated
            case_detail = store.get_staff_case_with_messages(case.case_id)
            assert case_detail is not None
            staff_case_imgs = [
                m for m in case_detail["messages"]
                if m["sender_role"] == "staff" and m["attachment"] is not None
            ]
            self.assertEqual(len(staff_case_imgs), 1)
            self.assertEqual(staff_case_imgs[0]["content"], "[图片回复]")
            self.assertEqual(staff_case_imgs[0]["attachment"]["attachment_id"], att_id)

            hist = store.get_inbox_message_history(ing.seq)
            assert hist is not None
            self.assertEqual(hist["reply_quota"]["remaining_quota"], 3)
            staff_hist_imgs = [
                it for it in hist["items"]
                if it["role"] == "staff" and it["attachment"] is not None
            ]
            self.assertEqual(len(staff_hist_imgs), 1)

            inbox_row = store.list_librarian_inbox(limit=10)[0]
            img_staff_reps = [r for r in inbox_row["staff_replies"] if r["msg_type"] == "image"]
            self.assertEqual(len(img_staff_reps), 1)
            self.assertEqual(img_staff_reps[0]["attachment"]["attachment_id"], att_id)

            # 5) Text + Image multimodal reply -> sent_count=2, remaining_quota=1
            self.clock.advance(5.0)
            res_both = asyncio.run(
                pipeline.deliver_staff_multimodal_reply(
                    account_id="gh_lib",
                    reader_id="r_out",
                    trigger_ref_id=ing.seq,
                    text="附上平面图供参考",
                    image_bytes=_JPEG_BYTES,
                    image_filename="map.jpg",
                    operator_username="lib1",
                )
            )
            self.assertTrue(res_both["ok"])
            self.assertFalse(res_both["partial_sent"])
            self.assertEqual(res_both["sent_count"], 2)
            self.assertEqual(store.get_reader_reply_quota("gh_lib", "r_out")["remaining_quota"], 1)

            # 6) Partial failure (text succeeds, image fails) -> ok=False, partial_sent=True, sent_count=1, quota=0
            image_should_fail = True
            self.clock.advance(5.0)
            res_partial = asyncio.run(
                pipeline.deliver_staff_multimodal_reply(
                    account_id="gh_lib",
                    reader_id="r_out",
                    trigger_ref_id=ing.seq,
                    text="最后一条文字提示",
                    image_bytes=_PNG_BYTES,
                    operator_username="lib1",
                )
            )
            self.assertFalse(res_partial["ok"])
            self.assertTrue(res_partial["partial_sent"])
            self.assertEqual(res_partial["sent_count"], 1)
            assert res_partial["text_result"] is not None and res_partial["text_result"]["ok"]
            assert res_partial["image_result"] is not None and not res_partial["image_result"]["ok"]
            self.assertIn("wechat_api_rejected", res_partial["errmsg"])

            q_zero = store.get_reader_reply_quota("gh_lib", "r_out")
            self.assertEqual(q_zero["sent_in_window"], 5)
            self.assertEqual(q_zero["remaining_quota"], 0)
            self.assertFalse(q_zero["can_reply"])

            # 7) Window expiry -> remaining_quota=0 even when sent_in_window < 5
            q_fresh_p = _text_payload("测试窗口过期", msg_id="win-exp-1", reader="r_exp")
            store.ingest_event(q_fresh_p, classify_message("text", q_fresh_p["content"]))
            self.assertEqual(store.get_reader_reply_quota("gh_lib", "r_exp")["remaining_quota"], 5)
            self.clock.advance(48 * 3600 + 10)
            q_exp = store.get_reader_reply_quota("gh_lib", "r_exp")
            self.assertFalse(q_exp["can_reply"])
            self.assertEqual(q_exp["remaining_quota"], 0)

            # 8) Missing send_image_fn records failed outbound_replies row cleanly
            pipe_no_img = SupportPipeline(store, send_text_fn=fake_send_text, send_image_fn=None)
            res_no_fn = asyncio.run(
                pipe_no_img.deliver_staff_image_reply(
                    account_id="gh_lib",
                    reader_id="r_out",
                    trigger_ref_id=ing.seq,
                    image_bytes=_PNG_BYTES,
                    operator_username="lib1",
                )
            )
            self.assertFalse(res_no_fn["ok"])
            self.assertEqual(res_no_fn["errmsg"], "send_client_unavailable")
            self.assertIsNotNone(res_no_fn["reply_id"])
            self.assertIsNone(res_no_fn["attachment_id"])
        finally:
            store.close()

    def test_deliver_staff_multimodal_reply_multiple_images_and_partial_failure(self) -> None:
        store = SupportStore(self.root / "outbound_multi.sqlite", clock=self.clock)
        try:
            q_p = _text_payload("多图测试提问", msg_id="multi-img-q-1", reader="r_multi")
            ing = store.ingest_event(q_p, classify_message("text", q_p["content"]))
            sent_texts: list[str] = []
            sent_imgs: list[tuple[str, str]] = []
            fail_on_call = 0
            raise_on_call = 0

            def fake_text(to_user: str, content: str) -> dict[str, Any]:
                sent_texts.append(content)
                return {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 5, "mode": "direct_https"}

            def fake_img(to_user: str, raw: bytes, filename: str, mime: str) -> dict[str, Any]:
                sent_imgs.append((filename, mime))
                if raise_on_call > 0 and len(sent_imgs) == raise_on_call:
                    raise TimeoutError("send timeout")
                if fail_on_call > 0 and len(sent_imgs) == fail_on_call:
                    return {"ok": False, "errcode": 45047, "errmsg": "send failed", "duration_ms": 5, "mode": "direct_https"}
                return {
                    "ok": True,
                    "errcode": 0,
                    "errmsg": "ok",
                    "duration_ms": 7,
                    "mode": "direct_https",
                    "wechat_media_id": f"wm_{len(sent_imgs)}",
                }

            pipeline = SupportPipeline(store, send_text_fn=fake_text, send_image_fn=fake_img)

            # 1) 1 text + 2 images -> expected_count=3, sent_count=3
            res_3 = asyncio.run(
                pipeline.deliver_staff_multimodal_reply(
                    account_id="gh_lib",
                    reader_id="r_multi",
                    trigger_ref_id=ing.seq,
                    text="请看以下两张指引图",
                    images=[("p1.png", _PNG_BYTES), ("p2.jpg", _JPEG_BYTES)],
                    operator_username="lib1",
                )
            )
            self.assertTrue(res_3["ok"])
            self.assertFalse(res_3["partial_sent"])
            self.assertEqual(res_3["expected_count"], 3)
            self.assertEqual(res_3["sent_count"], 3)
            self.assertEqual(len(res_3["image_results"]), 2)
            self.assertEqual(res_3["image_result"], res_3["image_results"][0])
            for idx, expected_mid in enumerate(("wm_1", "wm_2")):
                att = store.get_media_attachment(res_3["image_results"][idx]["attachment_id"])
                assert att is not None
                self.assertEqual(att["wechat_media_id"], expected_mid)
            self.assertEqual(store.get_reader_reply_quota("gh_lib", "r_multi")["remaining_quota"], 2)

            # 2) Pure 2 images where 2nd fails -> partial_sent=True, sent_count=1/2
            fail_on_call = 4  # 4th overall image call (2nd in this batch)
            res_part = asyncio.run(
                pipeline.deliver_staff_multimodal_reply(
                    account_id="gh_lib",
                    reader_id="r_multi",
                    trigger_ref_id=ing.seq,
                    text="",
                    images=[("p3.png", _PNG_BYTES), ("p4.gif", _GIF_BYTES)],
                    operator_username="lib1",
                )
            )
            self.assertFalse(res_part["ok"])
            self.assertTrue(res_part["partial_sent"])
            self.assertEqual(res_part["expected_count"], 2)
            self.assertEqual(res_part["sent_count"], 1)
            self.assertEqual(len(res_part["image_results"]), 2)
            self.assertTrue(res_part["image_results"][0]["ok"])
            self.assertFalse(res_part["image_results"][1]["ok"])
            att_part = store.get_media_attachment(res_part["image_results"][0]["attachment_id"])
            assert att_part is not None
            self.assertEqual(att_part["wechat_media_id"], "wm_3")
            self.assertEqual(store.get_reader_reply_quota("gh_lib", "r_multi")["remaining_quota"], 1)

            # An upload exception occurs before custom/send, so it is a known failure.
            unknown_payload = _text_payload("未知结果测试", msg_id="multi-img-unknown", reader="r_unknown")
            unknown_event = store.ingest_event(
                unknown_payload, classify_message("text", unknown_payload["content"])
            )
            upload_calls: list[int] = []

            def fail_upload(
                to_user: str, raw: bytes, filename: str, mime: str, *, before_send
            ) -> dict[str, Any]:
                upload_calls.append(1)
                raise TimeoutError("upload timeout")

            upload_failure = asyncio.run(
                SupportPipeline(store, send_image_fn=fail_upload).deliver_staff_image_reply(
                    account_id="gh_lib",
                    reader_id="r_unknown",
                    trigger_ref_id=unknown_event.seq,
                    image_bytes=_PNG_BYTES,
                    operator_username="lib1",
                )
            )
            self.assertEqual(upload_calls, [1])
            self.assertEqual(upload_failure["status"], "failed")
            upload_row = store._conn.execute(
                "SELECT status FROM outbound_replies WHERE reply_id = ?",
                (upload_failure["reply_id"],),
            ).fetchone()
            self.assertEqual(upload_row["status"], "failed")

            # A send exception is unknown, and image is attempted only once.
            raise_on_call = 5
            res_unknown = asyncio.run(
                pipeline.deliver_staff_multimodal_reply(
                    account_id="gh_lib",
                    reader_id="r_unknown",
                    trigger_ref_id=unknown_event.seq,
                    text="发送结果可能未知",
                    image_bytes=_PNG_BYTES,
                    operator_username="lib1",
                )
            )
            self.assertFalse(res_unknown["ok"])
            self.assertEqual(res_unknown["status"], "unknown")
            self.assertEqual(res_unknown["unknown_count"], 1)
            self.assertEqual(res_unknown["sent_count"], 1)
            assert res_unknown["image_result"] is not None
            self.assertEqual(res_unknown["image_result"]["status"], "unknown")
            self.assertEqual(len(sent_imgs), 5)
            unknown_row = store._conn.execute(
                "SELECT status FROM outbound_replies WHERE reply_id = ?",
                (res_unknown["image_result"]["reply_id"],),
            ).fetchone()
            self.assertEqual(unknown_row["status"], "unknown")
        finally:
            store.close()

    def test_partial_multimodal_case_reply_keeps_open_case_in_todo(self) -> None:
        store = SupportStore(self.root / "partial_case_reply.sqlite", clock=self.clock)
        image_calls = 0

        def fake_img(to_user: str, raw: bytes, filename: str, mime: str) -> dict[str, Any]:
            nonlocal image_calls
            image_calls += 1
            if image_calls == 2:
                return {"ok": False, "errcode": 45047, "errmsg": "send failed"}
            return {"ok": True, "errcode": 0, "errmsg": "ok", "wechat_media_id": "wm_first"}

        try:
            payload = _text_payload("请查看这两张图", msg_id="partial-case-q", reader="r_partial_case")
            ing = store.ingest_event(payload, classify_message("text", payload["content"]))
            case = store.create_staff_case(
                account_id="gh_lib",
                reader_id="r_partial_case",
                summary="图片说明",
                latest_message=payload["content"],
                source_event_seq=ing.seq,
            )
            pipeline = SupportPipeline(store, send_image_fn=fake_img)
            self.assertEqual(store.get_staff_case_target(case.case_id)["status"], "open")  # type: ignore[index]

            result = asyncio.run(
                pipeline.deliver_staff_multimodal_reply(
                    account_id="gh_lib",
                    reader_id="r_partial_case",
                    trigger_ref_id=case.case_id,
                    images=[("first.png", _PNG_BYTES), ("second.jpg", _JPEG_BYTES)],
                    trigger_kind="staff_case_reply",
                    case_id=case.case_id,
                    operator_username="lib1",
                )
            )

            self.assertFalse(result["ok"])
            self.assertTrue(result["partial_sent"])
            self.assertEqual(result["sent_count"], 1)
            self.assertEqual(store.get_staff_case_target(case.case_id)["status"], "open")  # type: ignore[index]
            self.assertIn(case.case_id, [item["case_id"] for item in store.list_staff_cases(status="open")])
        finally:
            store.close()

    def test_deliver_staff_image_reply_media_id_key_precedence_and_fallback(self) -> None:
        store = SupportStore(self.root / "outbound_media_id_keys.sqlite", clock=self.clock)
        responses = iter(
            [
                {"ok": True, "errcode": 0, "errmsg": "ok", "wechat_media_id": "  wx_primary_1  "},
                {"ok": True, "errcode": 0, "errmsg": "ok", "media_id": "  wx_legacy_2  "},
                {"ok": True, "errcode": 0, "errmsg": "ok", "wechat_media_id": "wx_wins_3", "media_id": "wx_ignored_3"},
                {"ok": True, "errcode": 0, "errmsg": "ok", "wechat_media_id": "   ", "media_id": "wx_fallback_4"},
                {"ok": True, "errcode": 0, "errmsg": "ok", "wechat_media_id": 12345, "media_id": "wx_fallback_5"},
                {"ok": True, "errcode": 0, "errmsg": "ok", "wechat_media_id": 12345},
            ]
        )
        expected = [
            "wx_primary_1",
            "wx_legacy_2",
            "wx_wins_3",
            "wx_fallback_4",
            "wx_fallback_5",
            "",
        ]

        def fake_send_image(
            reader_id: str, image_bytes: bytes, filename: str, mime_type: str
        ) -> dict[str, Any]:
            return next(responses)

        pipeline = SupportPipeline(store, send_image_fn=fake_send_image)
        try:
            q_p = _text_payload("图片 media_id 兼容测试", msg_id="mid-key-q-1", reader="r_mid")
            ing = store.ingest_event(q_p, classify_message("text", q_p["content"]))
            for idx, want_mid in enumerate(expected):
                res = asyncio.run(
                    pipeline.deliver_staff_image_reply(
                        account_id="gh_lib",
                        reader_id="r_mid",
                        trigger_ref_id=ing.seq,
                        image_bytes=_PNG_BYTES,
                        filename=f"img_{idx}.png",
                        operator_username="lib1",
                    )
                )
                self.assertTrue(res["ok"])
                att = store.get_media_attachment(res["attachment_id"])
                assert att is not None
                self.assertEqual(att["wechat_media_id"], want_mid)
        finally:
            store.close()

    def test_update_media_attachment_fetched_guards_and_stop_cancels_inflight_media_tasks(self) -> None:
        store = SupportStore(self.root / "media_guards.sqlite", clock=self.clock)
        try:
            assert store.media_store is not None
            p1 = _image_payload(msg_id="guard-img-1", media_id="wx_guard_1", reader="r_guard_1")
            r1 = store.ingest_event(p1, classify_message("image", ""))
            assert r1.pending_media_attachment_id is not None
            att_id = r1.pending_media_attachment_id
            epoch0 = store.maintenance_epoch

            # Wrong epoch / wrong event_seq / wrong wechat_media_id must be rejected
            self.assertFalse(
                store.update_media_attachment_fetched(
                    att_id,
                    status="ready",
                    mime_type="image/png",
                    byte_size=16,
                    storage_name="a" * 32 + ".png",
                    sha256="a" * 64,
                    expected_maintenance_epoch=epoch0 + 1,
                    expected_event_seq=r1.seq,
                    expected_wechat_media_id="wx_guard_1",
                )
            )
            self.assertFalse(
                store.update_media_attachment_fetched(
                    att_id,
                    status="ready",
                    mime_type="image/png",
                    byte_size=16,
                    storage_name="a" * 32 + ".png",
                    sha256="a" * 64,
                    expected_maintenance_epoch=epoch0,
                    expected_event_seq=r1.seq + 99,
                    expected_wechat_media_id="wx_guard_1",
                )
            )
            self.assertFalse(
                store.update_media_attachment_fetched(
                    att_id,
                    status="ready",
                    mime_type="image/png",
                    byte_size=16,
                    storage_name="a" * 32 + ".png",
                    sha256="a" * 64,
                    expected_maintenance_epoch=epoch0,
                    expected_event_seq=r1.seq,
                    expected_wechat_media_id="wx_wrong_media",
                )
            )

            # Matching pending row succeeds once, then subsequent overwrite is rejected (no longer 'pending')
            self.assertTrue(
                store.update_media_attachment_fetched(
                    att_id,
                    status="ready",
                    mime_type="image/png",
                    byte_size=16,
                    storage_name="b" * 32 + ".png",
                    sha256="b" * 64,
                    expected_maintenance_epoch=epoch0,
                    expected_event_seq=r1.seq,
                    expected_wechat_media_id="wx_guard_1",
                )
            )
            self.assertFalse(
                store.update_media_attachment_fetched(
                    att_id,
                    status="ready",
                    mime_type="image/jpeg",
                    byte_size=99,
                    storage_name="c" * 32 + ".jpg",
                    sha256="c" * 64,
                )
            )
            att = store.get_media_attachment(att_id)
            assert att is not None
            self.assertEqual(att["storage_name"], "b" * 32 + ".png")

            # Outbound attachment rows cannot be overwritten by update_media_attachment_fetched
            out_id = store.create_outbound_image_attachment(
                account_id="gh_lib",
                reader_id="r_guard_1",
                mime_type="image/png",
                byte_size=0,
                storage_name="",
                sha256="",
                fetch_status="pending",
            )
            self.assertFalse(
                store.update_media_attachment_fetched(
                    out_id,
                    status="ready",
                    mime_type="image/png",
                    byte_size=16,
                    storage_name="d" * 32 + ".png",
                    sha256="d" * 64,
                )
            )

            # If DB row changes mid-download (e.g. flipped away from pending), newly saved file is immediately deleted
            p2 = _image_payload(msg_id="guard-img-2", media_id="wx_guard_2", reader="r_guard_2")
            r2 = store.ingest_event(p2, classify_message("image", ""))
            assert r2.pending_media_attachment_id is not None
            fetch_started = threading.Event()
            allow_return = threading.Event()

            def _fetch_then_conflict(_mid: str, _url: str) -> bytes:
                fetch_started.set()
                allow_return.wait(timeout=5.0)
                return _PNG_BYTES

            pipeline = SupportPipeline(store, fetch_media_fn=_fetch_then_conflict)

            async def _run_orphan_cleanup() -> None:
                bg = asyncio.create_task(pipeline.process_ingest_side_effects(r2, p2))
                await asyncio.to_thread(fetch_started.wait, 5.0)
                store.update_media_attachment_fetched(
                    r2.pending_media_attachment_id,  # type: ignore[arg-type]
                    status="failed",
                    error="preempted",
                )
                allow_return.set()
                await bg

            asyncio.run(_run_orphan_cleanup())
            self.assertEqual(store.media_store.list_existing_files(), [])

            # pipeline.stop() drains/cancels tracked in-flight media download tasks
            p3 = _image_payload(msg_id="guard-img-3", media_id="wx_guard_3", reader="r_guard_3")
            r3 = store.ingest_event(p3, classify_message("image", ""))
            assert r3.pending_media_attachment_id is not None
            fetch_started.clear()
            allow_return.clear()

            async def _run_stop_cancels_media() -> None:
                bg = asyncio.create_task(pipeline.process_ingest_side_effects(r3, p3))
                await asyncio.to_thread(fetch_started.wait, 5.0)
                self.assertEqual(len(pipeline._media_tasks), 1)
                await pipeline.stop(drain_timeout_seconds=0.05)
                self.assertEqual(pipeline._media_tasks, set())
                allow_return.set()
                await bg

            asyncio.run(_run_stop_cancels_media())
            self.assertEqual(store.media_store.list_existing_files(), [])
        finally:
            store.close()

if __name__ == "__main__":
    unittest.main()
