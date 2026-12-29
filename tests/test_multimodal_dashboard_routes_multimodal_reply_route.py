from __future__ import annotations

import json
import unittest
from unittest import mock
from urllib.parse import quote, urlencode
from support_backend import dashboard as dashboard_module
from support_backend.dashboard import _LIBRARIAN_RESULT_NOTICES

if __package__:
    from tests._multimodal_dashboard_routes_fixtures import (
        _BaseMultimodalRouteTestCase,
        _FORBIDDEN_LIBRARIAN_JARGON,
        _GIF_BYTES,
        _JPG_BYTES,
        _PNG_BYTES,
        _SVG_BYTES,
        _WEBP_BYTES,
        _multipart_body,
    )
else:
    from _multimodal_dashboard_routes_fixtures import (
        _BaseMultimodalRouteTestCase,
        _FORBIDDEN_LIBRARIAN_JARGON,
        _GIF_BYTES,
        _JPG_BYTES,
        _PNG_BYTES,
        _SVG_BYTES,
        _WEBP_BYTES,
        _multipart_body,
    )

class MultimodalReplyRouteTests(_BaseMultimodalRouteTestCase):
    def test_librarian_result_notices_have_zero_developer_jargon(self) -> None:
        for key in ("image-invalid", "image-too-large", "quota-insufficient", "partial-sent"):
            self.assertIn(key, _LIBRARIAN_RESULT_NOTICES)
        for key, (msg, _kind) in _LIBRARIAN_RESULT_NOTICES.items():
            for token in _FORBIDDEN_LIBRARIAN_JARGON:
                self.assertNotIn(token, msg, f"jargon {token!r} found in notice {key!r}: {msg!r}")

    def test_case_reply_pure_text_urlencoded_and_multipart(self) -> None:
        case_id, seq = self._seed_reader_case_and_event("o_case_text")
        with mock.patch.object(dashboard_module, "_auto_scan_preset_draft_sync") as scan_mock:
            # 1) Traditional urlencoded text reply -> 1 quota consumed
            r1 = self.client.request(
                "POST",
                f"/dashboard/librarian/cases/{case_id}/reply",
                body=urlencode({"reply_text": "请前往一楼总服务台办理补卡。", "reader_event_snapshot": str(seq)}).encode("utf-8"),
                headers=self._headers(
                    same_origin=True,
                    content_type="application/x-www-form-urlencoded",
                ),
            )
            self.assertEqual(r1.status_code, 303)
            self.assertIn("result=replied", r1.headers["location"])
            self.assertEqual(len(self.sent_texts), 1)
            self.assertEqual(len(self.sent_images), 0)
            self.assertEqual(self.store.get_reader_reply_quota("gh_lib", "o_case_text")["sent_in_window"], 1)
            self.assertEqual(scan_mock.call_count, 1)
            self.assertIn("prompt_catalog", scan_mock.call_args.kwargs)
            self.assertIn("policy_catalog", scan_mock.call_args.kwargs)
            self.assertFalse(hasattr(dashboard_module, "_validate_and_restore_backup_assets"))

            # 2) Multipart text reply with empty reply_image file input -> treated as pure text
            mp_body, mp_ctype = _multipart_body(
                {"reply_text": "请携带校园卡或身份证。", "reader_event_snapshot": str(seq)},
                files=[("reply_image", "", b"", "application/octet-stream")],
            )
            r2 = self.client.request(
                "POST",
                f"/dashboard/librarian/cases/{case_id}/reply",
                body=mp_body,
                headers=self._headers(same_origin=True, accept="application/json", content_type=mp_ctype),
            )
            self.assertEqual(r2.status_code, 200)
            self.assertTrue(json.loads(r2.text)["ok"])
            self.assertEqual(len(self.sent_texts), 2)
            self.assertEqual(len(self.sent_images), 0)
            self.assertEqual(self.store.get_reader_reply_quota("gh_lib", "o_case_text")["sent_in_window"], 2)
            self.assertEqual(scan_mock.call_count, 2)

    def test_case_reply_pure_image_consumes_one_quota_and_skips_preset_scan(self) -> None:
        case_id, seq = self._seed_reader_case_and_event("o_case_img_only")
        with mock.patch.object(dashboard_module, "_auto_scan_preset_draft_sync") as scan_mock:
            for idx, (fname, payload, mime) in enumerate(
                [
                    ("guide.png", _PNG_BYTES, "image/png"),
                    ("map.jpg", _JPG_BYTES, "image/jpeg"),
                    ("anim.gif", _GIF_BYTES, "image/gif"),
                ],
                start=1,
            ):
                mp_body, mp_ctype = _multipart_body(
                    {"reply_text": "", "reader_event_snapshot": str(seq)},
                    files=[("reply_image", fname, payload, mime)],
                )
                resp = self.client.request(
                    "POST",
                    f"/dashboard/librarian/cases/{case_id}/reply",
                    body=mp_body,
                    headers=self._headers(same_origin=True, accept="application/json", content_type=mp_ctype),
                )
                self.assertEqual(resp.status_code, 200)
                data = json.loads(resp.text)
                self.assertTrue(data["ok"])
                self.assertEqual(data["result"], "replied")
                self.assertEqual(len(self.sent_texts), 0)
                self.assertEqual(len(self.sent_images), idx)
                self.assertEqual(
                    self.store.get_reader_reply_quota("gh_lib", "o_case_img_only")["sent_in_window"],
                    idx,
                )

            # Pure image replies must NEVER trigger preset draft scan
            self.assertEqual(scan_mock.call_count, 0)

        case_detail = self.store.get_staff_case_with_messages(case_id)
        assert case_detail is not None
        self.assertEqual(case_detail["status"], "replied")
        staff_msgs = [m for m in case_detail["messages"] if m["sender_role"] == "staff"]
        self.assertEqual(len(staff_msgs), 3)
        for msg in staff_msgs:
            self.assertIsNotNone(msg["attachment"])
            self.assertEqual(msg["attachment"]["fetch_status"], "ready")
            # Stored attachment is immediately servable via GET /dashboard/media/{id}
            m_resp = self.client.request("GET", msg["attachment"]["url"], headers=self._headers())
            self.assertEqual(m_resp.status_code, 200)

    def test_case_reply_pure_image_without_snapshot_is_stale(self) -> None:
        case_id, _seq = self._seed_reader_case_and_event("o_case_legacy_img")
        case_before = self.store.get_staff_case_with_messages(case_id)
        self.assertIsNotNone(case_before)
        body, content_type = _multipart_body({}, files=[("reply_image", "guide.png", _PNG_BYTES, "image/png")])
        resp = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{case_id}/reply",
            body=body,
            headers=self._headers(same_origin=True, accept="application/json", content_type=content_type),
        )
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(json.loads(resp.text)["result"], "reply-stale")
        self.assertEqual(self.sent_texts, [])
        self.assertEqual(self.sent_images, [])
        self.assertEqual(self.store.get_staff_case_with_messages(case_id), case_before)

    def test_case_and_inbox_multi_image_reply_quota_validation_and_partial_sent(self) -> None:
        case_id, seq = self._seed_reader_case_and_event("o_multi_img_reader")

        # 1) > 5 images rejected upfront with 400 too-many-images without sending anything
        too_many_body, too_many_ctype = _multipart_body(
            {"reply_text": ""},
            files=[(f"reply_image", f"img{i}.png", _PNG_BYTES, "image/png") for i in range(6)],
        )
        r_many = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{case_id}/reply",
            body=too_many_body,
            headers=self._headers(same_origin=True, accept="application/json", content_type=too_many_ctype),
        )
        self.assertEqual(r_many.status_code, 400)
        self.assertEqual(json.loads(r_many.text)["result"], "too-many-images")
        self.assertEqual(len(self.sent_images), 0)

        # 2) Invalid 2nd image aborts before sending text or 1st image
        bad2_body, bad2_ctype = _multipart_body(
            {"reply_text": "先看这两张图"},
            files=[
                ("reply_image", "ok.png", _PNG_BYTES, "image/png"),
                ("reply_image", "bad.svg", b"<svg>bad</svg>", "image/svg+xml"),
            ],
        )
        r_bad2 = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{case_id}/reply",
            body=bad2_body,
            headers=self._headers(same_origin=True, accept="application/json", content_type=bad2_ctype),
        )
        self.assertEqual(r_bad2.status_code, 400)
        self.assertEqual(json.loads(r_bad2.text)["result"], "image-invalid")
        self.assertEqual(len(self.sent_texts), 0)
        self.assertEqual(len(self.sent_images), 0)

        # 3) Send 1 text + 2 images in one submission -> consumes 3 quota (remaining = 2)
        multi3_fields = {"reply_text": "请依次参考这两张步骤图"}
        multi3_files = [
            ("reply_image", "step1.png", _PNG_BYTES, "image/png"),
            ("reply_image", "step2.jpg", _JPG_BYTES, "image/jpeg"),
        ]
        multi3_body, multi3_ctype = _multipart_body(
            {**multi3_fields, "reader_event_snapshot": str(seq)}, files=multi3_files,
        )
        r_ok3 = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{case_id}/reply",
            body=multi3_body,
            headers=self._headers(same_origin=True, accept="application/json", content_type=multi3_ctype),
        )
        self.assertEqual(r_ok3.status_code, 200)
        self.assertTrue(json.loads(r_ok3.text)["ok"])
        self.assertEqual(len(self.sent_texts), 1)
        self.assertEqual(len(self.sent_images), 2)
        self.assertEqual(
            self.store.get_reader_reply_quota("gh_lib", "o_multi_img_reader")["remaining_quota"],
            2,
        )
        detail = self.store.get_staff_case_with_messages(case_id)
        assert detail is not None
        staff_msgs = [m for m in detail["messages"] if m["sender_role"] == "staff"]
        self.assertEqual(len(staff_msgs), 3)
        self.assertEqual(staff_msgs[0]["content"], "请依次参考这两张步骤图")
        self.assertIsNotNone(staff_msgs[1]["attachment"])
        self.assertIsNotNone(staff_msgs[2]["attachment"])

        # 4) Remaining quota is 2; attempting 1 text + 2 images (=3) via inbox -> 409 quota-insufficient
        inbox_body, inbox_ctype = _multipart_body(multi3_fields, files=multi3_files)
        r_insuff = self.client.request(
            "POST",
            f"/dashboard/librarian/inbox/{seq}/reply",
            body=inbox_body,
            headers=self._headers(same_origin=True, accept="application/json", content_type=inbox_ctype),
        )
        self.assertEqual(r_insuff.status_code, 409)
        insuff_data = json.loads(r_insuff.text)
        self.assertEqual(insuff_data["result"], "quota-insufficient")
        self.assertIn("3 条", insuff_data["message"])
        self.assertIn("仅剩 2 条", insuff_data["message"])

        # 5) Pure 2 images via inbox with 2nd failing leaves the ticket unchanged.
        case_id, seq = self._seed_reader_case_and_event("o_multi_img_partial")
        self.assertEqual(self.store.get_staff_case_target(case_id)["status"], "open")  # type: ignore[index]
        case_before = self.store.get_staff_case_with_messages(case_id)
        call_n = {"n": 0}
        orig_send_image = self.pipeline.send_image_fn

        def fail_second_img(to_user: str, data: bytes, fname: str, mime: str) -> dict[str, Any]:
            call_n["n"] += 1
            if call_n["n"] == 2:
                return {"ok": False, "errcode": 45047, "errmsg": "limit", "duration_ms": 2, "mode": "direct_https"}
            assert orig_send_image is not None
            return orig_send_image(to_user, data, fname, mime)

        self.pipeline.send_image_fn = fail_second_img
        two_img_body, two_img_ctype = _multipart_body(
            {"reply_text": ""},
            files=[
                ("reply_image", "extra1.png", _PNG_BYTES, "image/png"),
                ("reply_image", "extra2.gif", _GIF_BYTES, "image/gif"),
            ],
        )
        r_part = self.client.request(
            "POST",
            f"/dashboard/librarian/inbox/{seq}/reply",
            body=two_img_body,
            headers=self._headers(same_origin=True, accept="application/json", content_type=two_img_ctype),
        )
        self.assertEqual(r_part.status_code, 502)
        part_data = json.loads(r_part.text)
        self.assertEqual(part_data["result"], "partial-sent")
        self.assertIn("1/2", part_data["message"])
        detail2 = self.store.get_staff_case_with_messages(case_id)
        assert detail2 is not None
        self.assertEqual(detail2, case_before)
        history = self.store.get_inbox_message_history(seq, scope="session")
        [history_reply] = [item for item in history["items"] if item["role"] == "staff" and item["status"] == "sent"]
        self.assertIsNotNone(history_reply["attachment"])
        self.assertEqual(detail2["status"], "open")
        self.assertIn(case_id, [item["case_id"] for item in self.store.list_staff_cases(status="open")])

    def test_case_and_inbox_dual_reply_quota_validation_invalid_oversize_and_partial_sent(self) -> None:
        case_id, seq = self._seed_reader_case_and_event("o_dual_reader")

        # 1) Empty submission (no text, no image) -> 400 invalid
        empty_body, empty_ctype = _multipart_body({"reply_text": "   "})
        r_empty = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{case_id}/reply",
            body=empty_body,
            headers=self._headers(same_origin=True, accept="application/json", content_type=empty_ctype),
        )
        self.assertEqual(r_empty.status_code, 400)
        self.assertEqual(json.loads(r_empty.text)["result"], "invalid")

        # 2) Invalid image formats (SVG and WebP) -> 400 image-invalid
        for bad_name, bad_bytes in [("evil.svg", _SVG_BYTES), ("photo.webp", _WEBP_BYTES)]:
            mp_bad, mp_bad_ctype = _multipart_body(
                {"reply_text": "请看图"},
                files=[("reply_image", bad_name, bad_bytes, "application/octet-stream")],
            )
            r_bad = self.client.request(
                "POST",
                f"/dashboard/librarian/inbox/{seq}/reply",
                body=mp_bad,
                headers=self._headers(same_origin=True, accept="application/json", content_type=mp_bad_ctype),
            )
            self.assertEqual(r_bad.status_code, 400)
            self.assertEqual(json.loads(r_bad.text)["result"], "image-invalid")
            self.assertEqual(len(self.sent_texts), 0)
            self.assertEqual(len(self.sent_images), 0)

        # 3) Oversized image -> 413 image-too-large (both validate_image_bytes cap & multipart cap)
        with mock.patch.object(dashboard_module, "MAX_IMAGE_BYTES", 16):
            mp_big, mp_big_ctype = _multipart_body(
                {},
                files=[("reply_image", "big.png", _PNG_BYTES, "image/png")],
            )
            r_big = self.client.request(
                "POST",
                f"/dashboard/librarian/cases/{case_id}/reply",
                body=mp_big,
                headers=self._headers(same_origin=True, accept="application/json", content_type=mp_big_ctype),
            )
            self.assertEqual(r_big.status_code, 413)
            self.assertEqual(json.loads(r_big.text)["result"], "image-too-large")

        with mock.patch.object(dashboard_module, "_MAX_REPLY_MULTIPART_BYTES", 64):
            mp_huge, mp_huge_ctype = _multipart_body(
                {"reply_text": "hello"},
                files=[("reply_image", "huge.png", _PNG_BYTES, "image/png")],
            )
            r_huge = self.client.request(
                "POST",
                f"/dashboard/librarian/inbox/{seq}/reply",
                body=mp_huge,
                headers=self._headers(same_origin=True, accept="application/json", content_type=mp_huge_ctype),
            )
            self.assertEqual(r_huge.status_code, 413)
            self.assertEqual(json.loads(r_huge.text)["result"], "image-too-large")

        # 4) Dual reply (text + image) succeeds when remaining_quota == 5 -> consumes 2 quota
        dual_fields = {"reply_text": "请按附图路线前往服务台。"}
        dual_files = [("reply_image", "route.png", _PNG_BYTES, "image/png")]
        mp_dual, mp_dual_ctype = _multipart_body(
            {**dual_fields, "reader_event_snapshot": str(seq)}, files=dual_files,
        )
        with mock.patch.object(dashboard_module, "_auto_scan_preset_draft_sync") as scan_mock:
            r_dual = self.client.request(
                "POST",
                f"/dashboard/librarian/cases/{case_id}/reply",
                body=mp_dual,
                headers=self._headers(same_origin=True, accept="application/json", content_type=mp_dual_ctype),
            )
            self.assertEqual(r_dual.status_code, 200)
            self.assertTrue(json.loads(r_dual.text)["ok"])
            self.assertEqual(scan_mock.call_count, 1)
        self.assertEqual(len(self.sent_texts), 1)
        self.assertEqual(len(self.sent_images), 1)
        self.assertEqual(self.store.get_reader_reply_quota("gh_lib", "o_dual_reader")["sent_in_window"], 2)

        # 5) Partial inbox reply persists confirmed text in history without writing to the ticket.
        case_before_part = self.store.get_staff_case_with_messages(case_id)
        self.text_ok = True
        self.image_ok = False
        mp_part, mp_part_ctype = _multipart_body(
            {"reply_text": "文字先发给您参考"},
            files=[("reply_image", "fail.png", _PNG_BYTES, "image/png")],
        )
        r_part = self.client.request(
            "POST",
            f"/dashboard/librarian/inbox/{seq}/reply",
            body=mp_part,
            headers=self._headers(same_origin=True, accept="application/json", content_type=mp_part_ctype),
        )
        self.assertEqual(r_part.status_code, 502)
        part_data = json.loads(r_part.text)
        self.assertFalse(part_data["ok"])
        self.assertEqual(part_data["result"], "partial-sent")
        self.assertIn("1/2", part_data["message"])
        # Quota now 3 (only succeeded text counts toward sent_in_window)
        self.assertEqual(self.store.get_reader_reply_quota("gh_lib", "o_dual_reader")["sent_in_window"], 3)
        case_after_part = self.store.get_staff_case_with_messages(case_id)
        assert case_after_part is not None
        self.assertEqual(case_after_part, case_before_part)
        history = self.store.get_inbox_message_history(seq, scope="session")
        self.assertIn(("文字先发给您参考", "sent"), [(item["content"], item["status"]) for item in history["items"]])

        # 6) Send 1 more pure image via inbox so sent_in_window == 4 (remaining == 1)
        self.image_ok = True
        with mock.patch.object(dashboard_module, "_auto_scan_preset_draft_sync") as scan_mock:
            mp_img, mp_img_ctype = _multipart_body(
                {},
                files=[("reply_image", "retry.png", _PNG_BYTES, "image/png")],
            )
            r_img = self.client.request(
                "POST",
                f"/dashboard/librarian/inbox/{seq}/reply",
                body=mp_img,
                headers=self._headers(same_origin=True, accept="application/json", content_type=mp_img_ctype),
            )
            self.assertEqual(r_img.status_code, 200)
            self.assertTrue(json.loads(r_img.text)["ok"])
            self.assertEqual(scan_mock.call_count, 0)
        self.assertEqual(self.store.get_reader_reply_quota("gh_lib", "o_dual_reader")["remaining_quota"], 1)

        # 7) With only 1 quota left, dual text+image is rejected with 409 quota-insufficient on BOTH endpoints!
        before_text_cnt = len(self.sent_texts)
        before_img_cnt = len(self.sent_images)
        inbox_dual, inbox_dual_ctype = _multipart_body(dual_fields, files=dual_files)
        for url, body, content_type in (
            (f"/dashboard/librarian/cases/{case_id}/reply", mp_dual, mp_dual_ctype),
            (f"/dashboard/librarian/inbox/{seq}/reply", inbox_dual, inbox_dual_ctype),
        ):
            r_insuff = self.client.request(
                "POST",
                url,
                body=body,
                headers=self._headers(same_origin=True, accept="application/json", content_type=content_type),
            )
            self.assertEqual(r_insuff.status_code, 409)
            insuff_data = json.loads(r_insuff.text)
            self.assertFalse(insuff_data["ok"])
            self.assertEqual(insuff_data["result"], "quota-insufficient")
        self.assertEqual(len(self.sent_texts), before_text_cnt)
        self.assertEqual(len(self.sent_images), before_img_cnt)

        # HTML redirect mode also redirects to ?result=quota-insufficient
        r_insuff_html = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{case_id}/reply",
            body=mp_dual,
            headers=self._headers(same_origin=True, content_type=mp_dual_ctype),
        )
        self.assertEqual(r_insuff_html.status_code, 303)
        self.assertIn("result=quota-insufficient", r_insuff_html.headers["location"])

    def test_multimodal_reply_quoted_boundary_chinese_filenames_binary_bytes_and_malformed_input(
        self,
    ) -> None:
        case_id, seq = self._seed_reader_case_and_event("o_quoted_mp_reader")
        boundary = "---Reply;Quoted=Boundary99"
        png_with_tricky_tail = (
            _PNG_BYTES
            + b"\x00\r\n\r\r\n\n\xff--"
            + boundary.encode("ascii")
            + b"_not_end\r\n--"
            + boundary.encode("ascii")
            + b"--not_close"
        )
        jpg_with_nul_crlf = _JPG_BYTES[:-2] + b"\x00\r\n\xfe\x00\r\n" + _JPG_BYTES[-2:]
        rfc2231_jpg_name = quote("图书馆入口.jpg", safe="")
        truncated_body = (
            b"preamble ignored\r\n"
            + f"--{boundary}  \t\r\n".encode("ascii")
            + b'Content-Disposition: form-data; name="reply_text"\r\n\r\n'
            + "请参考附图说明".encode("utf-8")
            + b"\r\n"
            + f"--{boundary}\r\n".encode("ascii")
            + 'Content-Disposition: form-data; name="ignored_file"; filename="skip.png"\r\n'.encode("utf-8")
            + b"Content-Type: image/png\r\n\r\n"
            + _PNG_BYTES
            + b"\r\n"
            + f"--{boundary}\r\n".encode("ascii")
            + 'Content-Disposition: form-data; name="reply_image"; filename="借阅路线图.png"\r\n'.encode("utf-8")
            + b"Content-Type: image/png\r\n\r\n"
            + png_with_tricky_tail
            + b"\r\n"
            + f"--{boundary}\r\n".encode("ascii")
            + f"Content-Disposition: form-data; name=\"reply_image\"; filename*=UTF-8''{rfc2231_jpg_name}\r\n".encode("ascii")
            + b"Content-Type: image/jpeg\r\n\r\n"
            + jpg_with_nul_crlf
            + b"\r\n"
        )
        raw_body = (
            truncated_body
            + f"--{boundary}\r\n".encode("ascii")
            + f'Content-Disposition: form-data; name="reader_event_snapshot"\r\n\r\n{seq}\r\n'.encode("ascii")
            + f"--{boundary}--  \r\n".encode("ascii")
            + b"epilogue ignored"
        )
        quoted_ct = f'multipart/form-data; charset=utf-8; boundary="{boundary}"'
        resp = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{case_id}/reply",
            body=raw_body,
            headers=self._headers(same_origin=True, accept="application/json", content_type=quoted_ct),
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(json.loads(resp.text)["ok"])
        self.assertEqual(self.sent_texts, [("o_quoted_mp_reader", "请参考附图说明")])
        self.assertEqual(len(self.sent_images), 2)
        self.assertEqual(self.sent_images[0][1], png_with_tricky_tail)
        self.assertEqual(self.sent_images[0][2], "借阅路线图.png")
        self.assertEqual(self.sent_images[1][1], jpg_with_nul_crlf)
        self.assertEqual(self.sent_images[1][2], "图书馆入口.jpg")

        # Truncated multipart (missing closing --boundary--) must be rejected cleanly with 400
        bad_resp = self.client.request(
            "POST",
            f"/dashboard/librarian/inbox/{seq}/reply",
            body=truncated_body,
            headers=self._headers(same_origin=True, accept="application/json", content_type=quoted_ct),
        )
        self.assertEqual(bad_resp.status_code, 400)
        self.assertIn("invalid form", bad_resp.text)
        self.assertEqual(len(self.sent_texts), 1)
        self.assertEqual(len(self.sent_images), 2)

if __name__ == "__main__":
    unittest.main()
