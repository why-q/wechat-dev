"""Tests for multimodal dashboard routes: media serving, multimodal replies, media backup/restore, and client JS."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import threading
import unittest
from unittest import mock
from urllib.parse import quote, urlencode
import zipfile

from fastapi import FastAPI, Request

import relay_receiver
from support_backend import SupportPipeline, SupportStore
from support_backend import dashboard as dashboard_module
from support_backend.auth import (
    PERM_CLOSE_CASE,
    PERM_DRAFT_PRESET,
    PERM_REPLY_READER,
    PERM_VIEW_WORKBENCH,
)
from support_backend.dashboard import (
    _LIBRARIAN_RESULT_NOTICES,
    _LIBRARIAN_SCRIPT_SHA256,
    _LIBRARIAN_TABS_SCRIPT,
    create_dashboard_router,
)
from support_backend.filters import FilterDecision
from tests.test_dashboard import _ASGIClient, _basic_auth

# Valid minimal raster payloads (>= 12 bytes with real magic headers)
_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
    b"\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xb4"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)
_JPG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
_GIF_BYTES = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\xff\xff\xff\x00\x00\x00!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
_WEBP_BYTES = b"RIFF\x14\x00\x00\x00WEBPVP8 \x08\x00\x00\x000\x01\x00\x9d\x01*\x01\x00"
_SVG_BYTES = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'

_FORBIDDEN_LIBRARIAN_JARGON = (
    "字节",
    "UTF-8",
    "OpenID",
    "Markdown",
    "CSV",
    "影子",
    "灰度",
    "热重载",
    "热卸载",
    "环境变量",
    "SUPPORT_DASHBOARD_",
    "1. 标准模板",
    "preset_id",
    "登录会话",
)


def _multipart_body(
    fields: dict[str, str],
    files: list[tuple[str, str, bytes, str]] | None = None,
) -> tuple[bytes, str]:
    """Build a multipart/form-data payload with optional `(field_name, filename, data, content_type)` items."""
    boundary = "----MultimodalRouteTestBoundary9942"
    parts: list[bytes] = []
    for k, v in fields.items():
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{k}"\r\n\r\n'
            f"{v}\r\n".encode("utf-8")
        )
    for field_name, filename, data, ctype in (files or []):
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'
            f"Content-Type: {ctype}\r\n\r\n".encode("utf-8")
            + data
            + b"\r\n"
        )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


class _BaseMultimodalRouteTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.now = [1_750_000_000.0]
        self.store = SupportStore(self.root / "support.sqlite", clock=lambda: self.now[0])
        self.store.create_dashboard_user(
            username="librarian", password="librarian-test-password", department="circulation"
        )
        self.sent_texts: list[tuple[str, str]] = []
        self.sent_images: list[tuple[str, bytes, str, str]] = []
        self.text_ok = True
        self.image_ok = True

        def _send_text(reader_id: str, content: str) -> dict[str, object]:
            self.sent_texts.append((reader_id, content))
            if self.text_ok:
                return {"ok": True, "errcode": 0, "errmsg": "ok", "mode": "direct_https", "duration_ms": 15}
            return {"ok": False, "errcode": 45015, "errmsg": "text_failed", "mode": "direct_https", "duration_ms": 15}

        def _send_image(reader_id: str, image_bytes: bytes, filename: str, mime_type: str) -> dict[str, object]:
            self.sent_images.append((reader_id, image_bytes, filename, mime_type))
            if self.image_ok:
                return {
                    "ok": True,
                    "errcode": 0,
                    "errmsg": "ok",
                    "media_id": "wx_media_123",
                    "mode": "direct_https",
                    "duration_ms": 25,
                }
            return {"ok": False, "errcode": 40007, "errmsg": "image_failed", "mode": "direct_https", "duration_ms": 25}

        self.pipeline = SupportPipeline(
            self.store,
            send_text_fn=_send_text,
            send_image_fn=_send_image,
        )
        self.relay_store = relay_receiver.RelayEventStore(self.root / "relay-events.jsonl")
        self.relay_store.record_event(
            {"msg_id": "relay-mm-1", "msg_type": "text", "from_user": "o_mm_r1", "content": "你好"},
            client_ip="127.0.0.1",
        )
        self.app = FastAPI()
        self.app.include_router(
            create_dashboard_router(
                admin_password="admin-test-password",
                librarian_password="librarian-test-password",
                public_origin="https://dashboard.example",
            )
        )
        self.app.state.support_pipeline = self.pipeline
        self.app.state.relay_store = self.relay_store
        self.client = _ASGIClient(self.app)

    def tearDown(self) -> None:
        self.store.close()
        self.tempdir.cleanup()

    def _headers(
        self,
        user: str = "librarian",
        password: str = "librarian-test-password",
        *,
        same_origin: bool = False,
        accept: str | None = None,
        content_type: str | None = None,
    ) -> dict[str, str]:
        headers = {"authorization": _basic_auth(user, password)}
        if same_origin:
            headers["origin"] = "https://dashboard.example"
            headers["sec-fetch-site"] = "same-origin"
        if accept:
            headers["accept"] = accept
        if content_type:
            headers["content-type"] = content_type
        return headers

    def _seed_reader_case_and_event(self, reader_id: str = "o_mm_reader_1") -> tuple[int, int]:
        res = self.store.ingest_event(
            {
                "to_user": "gh_lib",
                "from_user": reader_id,
                "msg_type": "text",
                "msg_id": f"msg-{reader_id}-{len(self.sent_texts)}-{self.now[0]}",
                "content": "请问借书卡丢了去哪里补办？",
            },
            FilterDecision(category="question", reason="normal", normalized_text="请问借书卡丢了去哪里补办"),
        )
        case = self.store.create_staff_case(
            account_id="gh_lib",
            reader_id=reader_id,
            summary="借书卡补办咨询",
            latest_message="请问借书卡丢了去哪里补办？",
            case_kind="staff_todo",
            now_epoch=self.now[0],
        )
        with self.store._lock:
            with self.store._conn:
                self.store._conn.execute(
                    "UPDATE inbound_events SET staff_case_id = ? WHERE seq = ?",
                    (case.case_id, res.seq),
                )
        return case.case_id, res.seq


class MediaServingRouteTests(_BaseMultimodalRouteTestCase):
    def test_media_endpoint_auth_cross_site_validation_and_serving(self) -> None:
        case_id, _ = self._seed_reader_case_and_event()
        stored_png = self.store.media_store.save_bytes(_PNG_BYTES)
        att_id = self.store.create_outbound_image_attachment(
            account_id="gh_lib",
            reader_id="o_mm_reader_1",
            case_id=case_id,
            mime_type=stored_png.mime_type,
            byte_size=stored_png.byte_size,
            storage_name=stored_png.storage_name,
            sha256=stored_png.sha256,
            fetch_status="ready",
        )
        stored_webp = self.store.media_store.save_bytes(_WEBP_BYTES)
        webp_id = self.store.create_outbound_image_attachment(
            account_id="gh_lib",
            reader_id="o_mm_reader_1",
            mime_type=stored_webp.mime_type,
            byte_size=stored_webp.byte_size,
            storage_name=stored_webp.storage_name,
            sha256=stored_webp.sha256,
            fetch_status="ready",
        )
        pending_id = self.store.create_outbound_image_attachment(
            account_id="gh_lib",
            reader_id="o_mm_reader_1",
            mime_type="image/png",
            byte_size=len(_PNG_BYTES),
            storage_name=stored_png.storage_name,
            sha256=stored_png.sha256,
            fetch_status="pending",
        )
        svg_meta_id = self.store.create_outbound_image_attachment(
            account_id="gh_lib",
            reader_id="o_mm_reader_1",
            mime_type="image/svg+xml",
            byte_size=len(_SVG_BYTES),
            storage_name=stored_png.storage_name,
            sha256="c" * 64,
            fetch_status="ready",
        )
        # Tampered disk file: DB claims image/png, disk holds SVG markup
        tampered_name = "d" * 32 + ".png"
        (self.store.media_store.root_dir / tampered_name).write_bytes(_SVG_BYTES)
        tampered_id = self.store.create_outbound_image_attachment(
            account_id="gh_lib",
            reader_id="o_mm_reader_1",
            mime_type="image/png",
            byte_size=len(_SVG_BYTES),
            storage_name=tampered_name,
            sha256="e" * 64,
            fetch_status="ready",
        )

        # 1) Unauthenticated -> 401 (non-HTML) or 303 login redirect (HTML)
        unauth_raw = self.client.request("GET", f"/dashboard/media/{att_id}")
        self.assertEqual(unauth_raw.status_code, 401)
        unauth_html = self.client.request(
            "GET",
            f"/dashboard/media/{att_id}",
            headers={"accept": "text/html,application/xhtml+xml"},
        )
        self.assertEqual(unauth_html.status_code, 303)
        self.assertIn("/dashboard/login", unauth_html.headers["location"])

        # 2) User without PERM_VIEW_WORKBENCH -> 403
        self.store.create_dashboard_user(
            username="no_view_lib",
            password="pass-no-view-123",
            role="librarian",
            permissions=[PERM_CLOSE_CASE],
        )
        no_perm = self.client.request(
            "GET",
            f"/dashboard/media/{att_id}",
            headers=self._headers("no_view_lib", "pass-no-view-123"),
        )
        self.assertEqual(no_perm.status_code, 403)

        # 3) Cross-site request -> 403
        cross = self.client.request(
            "GET",
            f"/dashboard/media/{att_id}",
            headers={**self._headers(), "sec-fetch-site": "cross-site"},
        )
        self.assertEqual(cross.status_code, 403)

        # 4) Missing, out-of-range, pending, SVG MIME, and tampered SVG disk bytes -> 404
        for bad_path in (
            "/dashboard/media/0",
            "/dashboard/media/999999",
            f"/dashboard/media/{pending_id}",
            f"/dashboard/media/{svg_meta_id}",
            f"/dashboard/media/{tampered_id}",
        ):
            r = self.client.request("GET", bad_path, headers=self._headers())
            self.assertEqual(r.status_code, 404, f"expected 404 for {bad_path}")

        # 5) Authenticated librarian gets exact PNG bytes + private & nosniff headers
        ok_lib = self.client.request("GET", f"/dashboard/media/{att_id}", headers=self._headers())
        self.assertEqual(ok_lib.status_code, 200)
        self.assertEqual(ok_lib.content, _PNG_BYTES)
        self.assertEqual(ok_lib.headers["content-type"], "image/png")
        self.assertEqual(ok_lib.headers["x-content-type-options"], "nosniff")
        self.assertEqual(ok_lib.headers["cache-control"], "private, no-store")
        self.assertEqual(ok_lib.headers["content-disposition"], "inline")

        # 6) Authenticated admin also allowed, WebP inbound raster served cleanly
        ok_admin = self.client.request(
            "GET",
            f"/dashboard/media/{webp_id}",
            headers=self._headers("admin", "admin-test-password"),
        )
        self.assertEqual(ok_admin.status_code, 200)
        self.assertEqual(ok_admin.content, _WEBP_BYTES)
        self.assertEqual(ok_admin.headers["content-type"], "image/webp")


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


class MultipartUploadParserTests(unittest.TestCase):
    @staticmethod
    def _make_request(content_type: str, body: bytes, *, chunk_size: int = 1024) -> Request:
        chunks = [body[i : i + chunk_size] for i in range(0, len(body), chunk_size)] or [b""]
        idx = 0

        async def receive() -> dict[str, object]:
            nonlocal idx
            if idx < len(chunks):
                chunk = chunks[idx]
                idx += 1
                return {"type": "http.request", "body": chunk, "more_body": idx < len(chunks)}
            return {"type": "http.request", "body": b"", "more_body": False}

        headers = [(b"content-type", content_type.encode("latin-1"))] if content_type else []
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/upload",
            "headers": headers,
        }
        return Request(scope, receive)

    def test_read_multipart_uploads_offloads_to_thread_clears_buffer_and_preserves_binary_and_cte(
        self,
    ) -> None:
        boundary = "B;quoted=42"
        binary_payload = (
            b"\x00\x01\r\n\r\r\n\n\xff\xfe"
            + b"--" + boundary.encode("ascii") + b"_prefix\r\n"
            + b"\r\n--" + boundary.encode("ascii") + b"--suffix\r\n"
            + b"tail\r"
        )
        b64_source = b"\x89PNG\r\n\x1a\n\x00\xffbase64-binary-payload"
        b64_wrapped = base64.b64encode(b64_source)[:16] + b"\r\n" + base64.b64encode(b64_source)[16:]
        rfc2231_name = quote("中文 文件.bin", safe="")
        raw = (
            f"--{boundary}\r\n".encode("ascii")
            + b'Content-Disposition: form-data; name="note"\r\n\r\n'
            + "  说明文字  ".encode("utf-8")
            + b"\r\n"
            + f"--{boundary}\r\n".encode("ascii")
            + 'Content-Disposition: form-data; name="files"; filename="原图 (1).bin"\r\n'.encode("utf-8")
            + b"Content-Type: application/octet-stream\r\n\r\n"
            + binary_payload
            + b"\r\n"
            + f"--{boundary}\r\n".encode("ascii")
            + f"Content-Disposition: form-data; name=\"files\"; filename*=UTF-8''{rfc2231_name}\r\n".encode("ascii")
            + b"Content-Transfer-Encoding: BASE64 \r\n\r\n"
            + b64_wrapped
            + b"\r\n"
            + f"--{boundary}\r\n".encode("ascii")
            + b'Content-Disposition: form-data; name="qp_field"\r\n'
            + b"Content-Transfer-Encoding: quoted-printable\r\n\r\n"
            + b"hello=20world=0A\r\n"
            + f"--{boundary}\r\n".encode("ascii")
            + b'Content-Disposition: form-data; name="other"; filename="ignored.bin"\r\n\r\n'
            + b"should-skip\r\n"
            + f"--{boundary}--".encode("ascii")
        )
        ct = f'multipart/form-data; boundary="{boundary}"'

        parser_thread_ids: list[int] = []
        observed_buffers: list[bytearray] = []
        orig_parse = dashboard_module._parse_multipart_body

        def spy_parse(body: bytearray, bound: bytes, *, file_field: str | None = None):
            parser_thread_ids.append(threading.get_ident())
            observed_buffers.append(body)
            return orig_parse(body, bound, file_field=file_field)

        async def run() -> tuple[int, dict[str, str], list[tuple[str, bytes]], int]:
            loop_tid = threading.get_ident()
            req = self._make_request(ct, raw, chunk_size=128)
            with mock.patch.object(dashboard_module, "_parse_multipart_body", side_effect=spy_parse):
                fields, uploads, status = await dashboard_module._read_multipart_uploads(
                    req, max_bytes=1024 * 1024, file_field="files"
                )
            return loop_tid, fields, uploads, status

        loop_tid, fields, uploads, status = asyncio.run(run())
        self.assertEqual(status, 200)
        self.assertEqual(len(parser_thread_ids), 1)
        self.assertNotEqual(parser_thread_ids[0], loop_tid)
        # Raw buffered bytearray must be cleared immediately after slicing to prevent RAM retention
        self.assertEqual(len(observed_buffers[0]), 0)
        self.assertEqual(fields, {"note": "说明文字", "qp_field": "hello world"})
        self.assertEqual(
            uploads,
            [
                ("原图 (1).bin", binary_payload),
                ("中文 文件.bin", b64_source),
            ],
        )

        # LF-only framing and empty file input skipping also work cleanly
        lf_raw = (
            b"--LFBOUND\n"
            b'Content-Disposition: form-data; name="k"\n\n'
            b"v\n"
            b"--LFBOUND\n"
            b'Content-Disposition: form-data; name="files"; filename=""\n\n'
            b"\n"
            b"--LFBOUND--\n"
        )
        lf_fields, lf_uploads, lf_status = asyncio.run(
            dashboard_module._read_multipart_uploads(
                self._make_request("multipart/form-data; boundary=LFBOUND", lf_raw)
            )
        )
        self.assertEqual(lf_status, 200)
        self.assertEqual(lf_fields, {"k": "v"})
        self.assertEqual(lf_uploads, [])

    def test_read_multipart_uploads_rejects_malformed_and_oversized_inputs(self) -> None:
        valid_body = (
            b"--B\r\n"
            b'Content-Disposition: form-data; name="a"\r\n\r\n'
            b"ok\r\n"
            b"--B--\r\n"
        )
        bad_cases = [
            ("text/plain", valid_body),
            ("multipart/form-data-extra; boundary=B", valid_body),
            ("multipart/form-data", valid_body),
            ('multipart/form-data; boundary=""', valid_body),
            ('multipart/form-data; boundary="   "', valid_body),
            ("multipart/form-data; boundary=B\r\nX-Evil: 1", valid_body),
            ("multipart/form-data; boundary=B", b""),
            ("multipart/form-data; boundary=B", b"not a multipart payload"),
            ("multipart/form-data; boundary=B", b"--B--\r\n"),
            # Truncated body missing closing --B--
            (
                "multipart/form-data; boundary=B",
                b'--B\r\nContent-Disposition: form-data; name="a"\r\n\r\nhello\r\n',
            ),
            # Missing blank line between part headers and next boundary
            (
                "multipart/form-data; boundary=B",
                b'--B\r\nContent-Disposition: form-data; name="a"\r\n'
                b'--B\r\nContent-Disposition: form-data; name="b"\r\n\r\nval\r\n--B--\r\n',
            ),
            # Invalid base64 Content-Transfer-Encoding payload
            (
                "multipart/form-data; boundary=B",
                b'--B\r\nContent-Disposition: form-data; name="f"; filename="a.bin"\r\n'
                b"Content-Transfer-Encoding: base64\r\n\r\n!!!bad-base64!!!\r\n--B--\r\n",
            ),
        ]
        for ct, body in bad_cases:
            req = self._make_request(ct, body)
            fields, uploads, status = asyncio.run(
                dashboard_module._read_multipart_uploads(req, max_bytes=4096)
            )
            self.assertEqual((fields, uploads, status), ({}, [], 400), f"expected 400 for ct={ct!r}, body={body!r}")

        # Exceeding max_bytes returns 413
        req_big = self._make_request("multipart/form-data; boundary=B", valid_body)
        self.assertEqual(
            asyncio.run(dashboard_module._read_multipart_uploads(req_big, max_bytes=16)),
            ({}, [], 413),
        )


class MediaBackupRestoreRouteTests(_BaseMultimodalRouteTestCase):
    def test_optional_media_backup_restore_roundtrip_and_security_validation(self) -> None:
        self._seed_reader_case_and_event("o_backup_reader")
        stored = self.store.media_store.save_bytes(_PNG_BYTES)
        self.store.create_outbound_image_attachment(
            account_id="gh_lib",
            reader_id="o_backup_reader",
            mime_type=stored.mime_type,
            byte_size=stored.byte_size,
            storage_name=stored.storage_name,
            sha256=stored.sha256,
            fetch_status="ready",
        )

        # 1) Admin page shows optional include_media checkbox
        admin_page = self.client.request(
            "GET",
            "/dashboard/admin",
            headers=self._headers("admin", "admin-test-password"),
        )
        self.assertEqual(admin_page.status_code, 200)
        self.assertIn('name="include_media"', admin_page.text)

        # 2) Default backup (empty POST) omits media/
        default_resp = self.client.request(
            "POST",
            "/dashboard/admin/history/backup",
            headers=self._headers(
                "admin",
                "admin-test-password",
                same_origin=True,
                content_type="application/x-www-form-urlencoded",
            ),
        )
        self.assertEqual(default_resp.status_code, 200)
        db_only_zip = default_resp.content
        with zipfile.ZipFile(io.BytesIO(db_only_zip), "r") as zf:
            names = set(zf.namelist())
            self.assertEqual(names, {"support.sqlite", "backup-manifest.json", "relay-events.jsonl"})
            manifest = json.loads(zf.read("backup-manifest.json").decode("utf-8"))
            self.assertFalse(manifest["includes_media"])
            self.assertEqual(manifest["media_file_count"], 0)
            self.assertEqual(manifest["media_total_bytes"], 0)

        # 3) Backup with include_media=yes bundles media/<storage_name> using ZIP_STORED
        media_resp = self.client.request(
            "POST",
            "/dashboard/admin/history/backup",
            body=urlencode({"include_media": "yes"}).encode("utf-8"),
            headers=self._headers(
                "admin",
                "admin-test-password",
                same_origin=True,
                content_type="application/x-www-form-urlencoded",
            ),
        )
        self.assertEqual(media_resp.status_code, 200)
        with_media_zip = media_resp.content
        media_member = f"media/{stored.storage_name}"
        with zipfile.ZipFile(io.BytesIO(with_media_zip), "r") as zf:
            self.assertIn(media_member, zf.namelist())
            info = zf.getinfo(media_member)
            self.assertEqual(info.compress_type, zipfile.ZIP_STORED)
            self.assertEqual(zf.read(media_member), _PNG_BYTES)
            manifest = json.loads(zf.read("backup-manifest.json").decode("utf-8"))
            self.assertTrue(manifest["includes_media"])
            self.assertEqual(manifest["media_file_count"], 1)
            self.assertEqual(manifest["media_total_bytes"], len(_PNG_BYTES))

        # 4) Clear operational history -> removes media from disk
        self.store.clear_operational_history()
        self.assertEqual(self.store.media_store.list_existing_files(), [])
        self.assertEqual(self.store.list_retained_media_storage_names(), [])

        # 5) Restore from media-inclusive ZIP -> restores DB + disk media file with 0600 mode
        body_ok, ctype_ok = _multipart_body(
            {"confirm": "yes"},
            files=[("backup_file", "backup-with-media.zip", with_media_zip, "application/zip")],
        )
        r_ok = self.client.request(
            "POST",
            "/dashboard/admin/history/restore",
            body=body_ok,
            headers=self._headers("admin", "admin-test-password", same_origin=True, content_type=ctype_ok),
        )
        self.assertEqual(r_ok.status_code, 303)
        loc = r_ok.headers["location"]
        self.assertIn("result=history-restored", loc)
        self.assertIn("media=1", loc)
        self.assertEqual(self.store.media_store.read_bytes(stored.storage_name), _PNG_BYTES)
        file_mode = stat.S_IMODE(os.stat(self.store.media_store.root_dir / stored.storage_name).st_mode)
        self.assertEqual(file_mode, 0o600)

        after_page = self.client.request("GET", loc, headers=self._headers("admin", "admin-test-password"))
        self.assertIn("本地图片 1 张", after_page.text)
        restore_logs = self.store.query_system_logs(q="导入备份恢复历史数据")["items"]
        self.assertTrue(any(item.event == "history.restored" and item.detail.get("media_restored") == 1 for item in restore_logs))

        # 6) Malicious ZIPs with path traversal / nested subdir / non-image / ext mismatch / symlink are rejected cleanly
        with zipfile.ZipFile(io.BytesIO(db_only_zip), "r") as zf:
            raw_sqlite = zf.read("support.sqlite")

        def _make_evil_zip(extra_member: str, extra_bytes: bytes, *, symlink: bool = False) -> bytes:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as ezf:
                ezf.writestr("support.sqlite", raw_sqlite)
                if symlink:
                    zi = zipfile.ZipInfo(extra_member)
                    zi.external_attr = (stat.S_IFLNK | 0o777) << 16
                    ezf.writestr(zi, extra_bytes)
                else:
                    ezf.writestr(extra_member, extra_bytes)
            return buf.getvalue()

        evil_cases = [
            ("media/../escape.png", _PNG_BYTES, False),
            ("media/nested/" + "a" * 32 + ".png", _PNG_BYTES, False),
            ("media/" + "a" * 32 + ".png", _SVG_BYTES, False),
            ("media/" + "b" * 32 + ".png", _JPG_BYTES, False),
            ("media/" + "c" * 32 + ".png", b"/etc/passwd", True),
        ]
        for member, data, is_sym in evil_cases:
            ezip = _make_evil_zip(member, data, symlink=is_sym)
            ebody, ectype = _multipart_body(
                {"confirm": "yes"},
                files=[("backup_file", "evil.zip", ezip, "application/zip")],
            )
            er = self.client.request(
                "POST",
                "/dashboard/admin/history/restore",
                body=ebody,
                headers=self._headers("admin", "admin-test-password", same_origin=True, content_type=ectype),
            )
            self.assertEqual(er.status_code, 303, f"expected 303 reject for {member}")
            self.assertIn("result=history-restore-corrupt", er.headers["location"], f"failed reject for {member}")
            # Existing restored media remains untouched
            self.assertEqual(self.store.media_store.read_bytes(stored.storage_name), _PNG_BYTES)

        # 7) Restoring DB-only ZIP clears stale pre-restore media files from disk
        body_db, ctype_db = _multipart_body(
            {"confirm": "yes"},
            files=[("backup_file", "db-only.zip", db_only_zip, "application/zip")],
        )
        r_db = self.client.request(
            "POST",
            "/dashboard/admin/history/restore",
            body=body_db,
            headers=self._headers("admin", "admin-test-password", same_origin=True, content_type=ctype_db),
        )
        self.assertEqual(r_db.status_code, 303)
        self.assertIn("result=history-restored", r_db.headers["location"])
        self.assertNotIn("media=", r_db.headers["location"])
        self.assertEqual(self.store.media_store.list_existing_files(), [])
        self.assertEqual(self.store.list_retained_media_storage_names(), [])


class LibrarianMultimodalScriptTests(_BaseMultimodalRouteTestCase):
    def test_librarian_script_csp_syntax_and_multimodal_interactions(self) -> None:
        # 1) Verify CSP header embeds exact SHA-256 of _LIBRARIAN_TABS_SCRIPT
        resp = self.client.request("GET", "/dashboard/librarian", headers=self._headers())
        self.assertEqual(resp.status_code, 200)
        self.assertIn(f"'sha256-{_LIBRARIAN_SCRIPT_SHA256}'", resp.headers["content-security-policy"])
        self.assertIn("img-src 'self' data:", resp.headers["content-security-policy"])

        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node not available")

        # 2) Syntax check via `node --check`
        with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
            tf.write(_LIBRARIAN_TABS_SCRIPT)
            js_path = tf.name
        try:
            subprocess.run([node_bin, "--check", js_path], check=True, capture_output=True, text=True, timeout=10)
        finally:
            os.unlink(js_path)

        # 3) Full runtime test of lightbox, history link/image rendering, dual-quota 2-credit warning, paste & FormData
        harness = r"""
const fs = require('fs');
const src = fs.readFileSync(0, 'utf8');
const postCalls = [];
const docListeners = {};

function matchesSimple(el, sel) {
  sel = sel.trim();
  if (!sel) return false;
  if (sel === '[data-media-full]') return el.hasAttribute('data-media-full');
  if (sel === 'form.reply-form') return el.tagName === 'FORM' && el.className.split(/\s+/).includes('reply-form');
  if (sel === 'img') return el.tagName === 'IMG';
  if (sel === 'textarea[name="reply_text"]') return el.tagName === 'TEXTAREA' && el.getAttribute('name') === 'reply_text';
  if (sel === 'input[type="file"][name="reply_image"]') return el.tagName === 'INPUT' && el.getAttribute('type') === 'file' && el.getAttribute('name') === 'reply_image';
  if (sel === 'input[type="file"]') return el.tagName === 'INPUT' && el.getAttribute('type') === 'file';
  if (sel === 'button[type="submit"]') return el.tagName === 'BUTTON' && el.getAttribute('type') === 'submit';
  if (sel === 'button[data-inbox-history-seq]') return el.tagName === 'BUTTON' && el.hasAttribute('data-inbox-history-seq');
  if (sel.startsWith('.')) return el.className.split(/\s+/).includes(sel.slice(1));
  return false;
}

function mkNode(tag) {
  const listeners = {};
  const attrs = {};
  const el = {
    tagName: String(tag || 'DIV').toUpperCase(),
    id: '',
    className: '',
    textContent: '',
    value: '',
    src: '',
    href: '',
    files: [],
    disabled: false,
    hidden: false,
    open: false,
    scrollTop: 0,
    scrollHeight: 300,
    parentNode: null,
    children: [],
    firstChild: null,
    classList: { toggle() {}, add() {}, remove() {}, contains() { return false; } },
    getAttribute(k) { return k in attrs ? attrs[k] : null; },
    setAttribute(k, v) { attrs[k] = String(v); },
    removeAttribute(k) { delete attrs[k]; },
    hasAttribute(k) { return k in attrs; },
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    dispatch(ev, e) { (listeners[ev] || []).forEach(fn => fn(e)); },
    appendChild(c) {
      if (c.parentNode) c.parentNode.removeChild(c);
      c.parentNode = el;
      el.children.push(c);
      el.firstChild = el.children[0] || null;
      return c;
    },
    removeChild(c) {
      const i = el.children.indexOf(c);
      if (i >= 0) el.children.splice(i, 1);
      c.parentNode = null;
      el.firstChild = el.children[0] || null;
    },
    contains(target) {
      if (target === el) return true;
      return el.children.some(c => c.contains(target));
    },
    closest(sel) {
      for (const part of String(sel).split(',')) {
        const p = part.trim();
        let cur = el;
        if (p.includes(' ')) {
          const [ancSel, leafSel] = p.split(/\s+/);
          if (matchesSimple(el, leafSel)) {
            let a = el.parentNode;
            while (a) {
              if (matchesSimple(a, ancSel)) return el;
              a = a.parentNode;
            }
          }
          continue;
        }
        while (cur) {
          if (matchesSimple(cur, p)) return cur;
          cur = cur.parentNode;
        }
      }
      return null;
    },
    querySelector(sel) {
      for (const c of el.children) {
        if (matchesSimple(c, sel)) return c;
        const hit = c.querySelector(sel);
        if (hit) return hit;
      }
      return null;
    },
    querySelectorAll(sel) {
      const out = [];
      (function walk(n) {
        for (const c of n.children) {
          if (matchesSimple(c, sel)) out.push(c);
          walk(c);
        }
      })(el);
      return out;
    },
    showModal() { el.open = true; },
    close() { el.open = false; el.dispatch('close', {}); },
    focus() {},
    scrollIntoView() {},
  };
  return el;
}

class FakeFormData {
  constructor() { this.entries = []; }
  append(k, v, name) { this.entries.push([k, v && v.name ? { name: name || v.name, type: v.type } : String(v)]); }
}
class FakeFileReader {
  readAsDataURL(file) {
    this.result = 'data:image/png;base64,iVBORw0KGgo=';
    if (typeof this.onload === 'function') this.onload();
  }
}
class FakeDataTransfer {
  constructor() {
    this._list = [];
    this.items = { add: (f) => this._list.push(f) };
  }
  get files() { return this._list; }
}

const body = mkNode('body');
const ib = mkNode('div');
const trigRem2 = mkNode('button');
trigRem2.setAttribute('data-inbox-history-seq', '50');
ib.appendChild(trigRem2);
const trigRem1 = mkNode('button');
trigRem1.setAttribute('data-inbox-history-seq', '51');
ib.appendChild(trigRem1);

// Build an inline .reply-form with data-remaining-quota="1"
const inlineForm = mkNode('form');
inlineForm.className = 'reply-form';
inlineForm.setAttribute('data-remaining-quota', '1');
const inlineTa = mkNode('textarea');
inlineTa.setAttribute('name', 'reply_text');
const inlineFile = mkNode('input');
inlineFile.setAttribute('type', 'file');
inlineFile.setAttribute('name', 'reply_image');
const inlinePrev = mkNode('span');
inlinePrev.className = 'reply-media-preview';
inlinePrev.hidden = true;
const inlinePrevImg = mkNode('img');
const inlinePrevName = mkNode('span');
inlinePrevName.className = 'reply-media-preview-name';
const inlineClear = mkNode('button');
inlineClear.className = 'reply-media-clear';
inlinePrev.appendChild(inlinePrevImg);
inlinePrev.appendChild(inlinePrevName);
inlinePrev.appendChild(inlineClear);
const inlineCost = mkNode('span');
inlineCost.className = 'reply-quota-cost';
inlineCost.hidden = true;
const inlineBtn = mkNode('button');
inlineBtn.setAttribute('type', 'submit');
inlineForm.appendChild(inlineTa);
inlineForm.appendChild(inlineFile);
inlineForm.appendChild(inlinePrev);
inlineForm.appendChild(inlineCost);
inlineForm.appendChild(inlineBtn);
body.appendChild(inlineForm);

global.location = { href: 'https://dashboard.example/dashboard/librarian', search: '', assign() {} };
global.history = { replaceState() {} };
global.window = {
  FormData: FakeFormData,
  FileReader: FakeFileReader,
  DataTransfer: FakeDataTransfer,
  addEventListener() {},
  fetch(url, opts) {
    if (opts && opts.method === 'POST') {
      postCalls.push({
        url,
        headers: opts.headers || {},
        isFormData: opts.body instanceof FakeFormData,
        entries: opts.body instanceof FakeFormData ? opts.body.entries : null,
        rawBody: typeof opts.body === 'string' ? opts.body : null,
      });
      return Promise.resolve({
        ok: true,
        status: 200,
        json: () => Promise.resolve({ ok: true, result: 'replied', message: '微信回复已发送。' }),
      });
    }
    const isRem1 = url.includes('/51/history');
    return Promise.resolve({
      ok: true,
      status: 200,
      json: () => Promise.resolve({
        seq: isRem1 ? 51 : 50,
        topic_kind: 'single',
        topic_label: '新话题',
        is_new_topic: true,
        summary_text: '共 2 条记录',
        case: null,
        reply: {
          permitted: true,
          can_reply: true,
          action: '/dashboard/librarian/inbox/' + (isRem1 ? '51' : '50') + '/reply',
          can_draft_preset: true,
          remaining_quota: isRem1 ? 1 : 2,
          quota_badge: isRem1 ? '可回复 · 4/5' : '可回复 · 3/5',
          quota_tone: 'good',
          blocked_note: '',
        },
        items: [
          {
            role: 'reader', role_label: '读者', sub_label: '链接消息', badge_tone: 'special',
            content: '借阅指南', time_short: '12-05 10:00', time_full: '2026-12-05 10:00',
            seq: 50, is_current: true, status: '',
            link_meta: { url: 'https://lib.example.edu/guide', title: '图书馆借阅指南', description: '新生借阅规则说明' },
          },
          {
            role: 'reader', role_label: '读者', sub_label: '图片消息', badge_tone: 'special',
            content: '[图片消息]', time_short: '12-05 10:01', time_full: '2026-12-05 10:01',
            seq: 51, is_current: false, status: '',
            attachment: { attachment_id: 7, url: '/dashboard/media/7', mime_type: 'image/gif', fetch_status: 'ready', is_gif: true },
          },
          {
            role: 'reader', role_label: '读者', sub_label: '图片消息', badge_tone: 'special',
            content: '[图片消息]', time_short: '12-05 10:02', time_full: '2026-12-05 10:02',
            seq: 52, is_current: false, status: '',
            attachment: { attachment_id: 8, url: '/dashboard/media/8', mime_type: 'image/png', fetch_status: 'pending', is_gif: false },
          },
        ],
      }),
    });
  },
  DOMParser: function() { this.parseFromString = () => ({ body: mkNode('body') }); },
};
global.fetch = global.window.fetch;
global.DOMParser = global.window.DOMParser;
global.document = {
  hidden: false,
  activeElement: null,
  body,
  addEventListener(ev, fn) { (docListeners[ev] = docListeners[ev] || []).push(fn); },
  dispatchDoc(ev, e) { (docListeners[ev] || []).forEach(fn => fn(e)); },
  contains(n) { return body.contains(n) || ib.contains(n); },
  createElement(tag) { return mkNode(tag); },
  getElementById(id) {
    if (id === 'inbox') return ib;
    return body.children.find(c => c.id === id) || null;
  },
  querySelector() { return null; },
  querySelectorAll() { return []; },
};
global.setTimeout = () => 1;
global.clearTimeout = () => {};

eval(src);
async function flush() { for (let i = 0; i < 12; i++) await Promise.resolve(); }
function clickTrig(t) {
  ib.dispatch('click', { target: t, button: 0, metaKey: false, ctrlKey: false, shiftKey: false, altKey: false, preventDefault() {} });
}

(async () => {
  // 1) Open history with remaining_quota = 2 -> renders link card, GIF thumb, pending pill
  clickTrig(trigRem2);
  await flush();
  const dlg = body.children.find(c => c.id === 'inbox-history-dialog');
  const linkCard = dlg.querySelector('.msg-link-card');
  const thumbBtn = dlg.querySelector('.media-thumb-btn');
  const specialBadge = dlg.querySelector('.special');
  const gifTag = dlg.querySelector('.media-gif-tag');
  const pendingPill = dlg.querySelector('.media-status-pill');

  // 2) Lightbox opens on valid /dashboard/media/7 click & closes on Escape
  document.dispatchDoc('click', { target: thumbBtn, preventDefault() {}, stopPropagation() {} });
  const lb = body.children.find(c => c.id === 'media-lightbox-dialog');
  const lbOpenAfterClick = !!(lb && lb.open);
  const lbSrc = lb && lb.querySelector('.media-lightbox-img') ? lb.querySelector('.media-lightbox-img').getAttribute('src') : '';
  document.dispatchDoc('keydown', { key: 'Escape' });
  const lbOpenAfterEsc = !!(lb && lb.open);

  // Refuses unsafe non-/dashboard/media/ URL
  const evilBtn = mkNode('button');
  evilBtn.setAttribute('data-media-full', 'https://evil.example/a.png');
  document.dispatchDoc('click', { target: evilBtn, preventDefault() {}, stopPropagation() {} });
  const lbOpenAfterEvil = !!(lb && lb.open);

  // 3) History composer multi-image + dual-quota (remaining=2): paste 2 PNGs + type text -> blocked (cost 3 > 2), remove 1 chip -> cost 2 allowed, submits FormData
  const replyBox = dlg.querySelector('.inbox-history-reply');
  const fm2 = replyBox.querySelector('.inbox-history-reply-form');
  const ta2 = replyBox.querySelector('.inbox-history-reply-textarea');
  const cost2 = replyBox.querySelector('.reply-quota-cost');
  const send2 = replyBox.querySelector('button[type="submit"]');
  const fakePng = { name: 'shot.png', type: 'image/png', size: 2048 };
  const fakeJpg = { name: 'step2.jpg', type: 'image/jpeg', size: 3072 };
  ta2.dispatch('paste', {
    preventDefault() {},
    clipboardData: { items: [{ kind: 'file', type: 'image/png', getAsFile: () => fakePng }] },
  });
  ta2.dispatch('paste', {
    preventDefault() {},
    clipboardData: { items: [{ kind: 'file', type: 'image/jpeg', getAsFile: () => fakeJpg }] },
  });
  ta2.value = '请查看附图';
  ta2.dispatch('input', {});
  const rem2TripleBlockedText = cost2.textContent;
  const rem2TripleDisabled = send2.disabled;
  // Remove 2nd chip -> cost drops from 3 to 2 (fits remaining=2)
  const rmButtons = replyBox.querySelectorAll('.reply-media-chip-remove');
  const rem2ChipCountBeforeRemove = rmButtons.length;
  const prevWrap2 = replyBox.querySelector('.reply-media-preview');
  prevWrap2.dispatch('click', { target: rmButtons[1] });
  const rem2DualText = cost2.textContent;
  const rem2DualCls = cost2.className;
  const rem2SendDisabled = send2.disabled;
  fm2.dispatch('submit', { preventDefault() {} });
  await flush();

  // 4) History composer with remaining_quota = 1: text + image blocks submit; pure image succeeds via FormData
  clickTrig(trigRem1);
  await flush();
  const fm1 = replyBox.querySelector('.inbox-history-reply-form');
  const ta1 = replyBox.querySelector('.inbox-history-reply-textarea');
  const cost1 = replyBox.querySelector('.reply-quota-cost');
  const send1 = replyBox.querySelector('button[type="submit"]');
  ta1.dispatch('paste', {
    preventDefault() {},
    clipboardData: { files: [fakePng] },
  });
  ta1.value = '再发一句';
  ta1.dispatch('input', {});
  const rem1BlockedText = cost1.textContent;
  const rem1BlockedCls = cost1.className;
  const rem1BlockedDisabled = send1.disabled;

  // Clear text -> pure image is allowed and submits via FormData
  ta1.value = '';
  ta1.dispatch('input', {});
  const rem1PureImgDisabled = send1.disabled;
  const rem1PureImgCostHidden = cost1.hidden;
  fm1.dispatch('submit', { preventDefault() {} });
  await flush();

  // 5) Inline .reply-form (data-remaining-quota="1"): paste + text -> blocked; textarea blur change must NOT duplicate images; clear -> restored; sequential picks work; empty submit prevented
  document.dispatchDoc('paste', {
    target: inlineTa,
    preventDefault() {},
    clipboardData: { items: [{ kind: 'file', type: 'image/png', getAsFile: () => fakePng }] },
  });
  inlineTa.value = '内联回复文字';
  document.dispatchDoc('input', { target: inlineTa });
  // Textarea blur dispatches a bubbling 'change' event inside form.reply-form; must be ignored by file-input change handler
  document.dispatchDoc('change', { target: inlineTa });
  document.dispatchDoc('change', { target: inlineTa });
  const inlineCountAfterTaChange = (inlineForm._replyImages || []).length;
  const inlineFileCountAfterTaChange = (inlineFile.files || []).length;
  const inlineBlockedText = inlineCost.textContent;
  const inlineBlockedDisabled = inlineBtn.disabled;
  const inlinePreviewDataUri = inlinePrevImg.getAttribute('src') || '';

  // Click clear button -> clears file and unblocks
  inlineFile.files = [];
  document.dispatchDoc('click', { target: inlineClear });
  const inlineAfterClearHidden = inlineCost.hidden;
  const inlineAfterClearDisabled = inlineBtn.disabled;

  // Sequential file picker 'change' events on inlineFile accumulate properly while textarea 'change' is ignored
  inlineFile.files = [fakePng];
  document.dispatchDoc('change', { target: inlineFile });
  document.dispatchDoc('change', { target: inlineTa });
  const inlineCountAfterFirstPick = (inlineForm._replyImages || []).length;
  const inlineFilesAfterFirstPick = (inlineFile.files || []).length;
  inlineFile.files = [fakeJpg];
  document.dispatchDoc('change', { target: inlineFile });
  const inlineCountAfterSecondPick = (inlineForm._replyImages || []).length;
  const inlineFilesAfterSecondPick = (inlineFile.files || []).length;

  // Clear before empty submit check
  inlineFile.files = [];
  document.dispatchDoc('click', { target: inlineClear });

  // Empty submit prevented
  inlineTa.value = '';
  let emptyPrevented = false;
  document.dispatchDoc('submit', { target: inlineForm, preventDefault() { emptyPrevented = true; } });

  console.log(JSON.stringify({
    specialBadgeClass: specialBadge ? specialBadge.className : '',
    linkHref: linkCard ? linkCard.getAttribute('href') : '',
    linkRel: linkCard ? linkCard.getAttribute('rel') : '',
    gifText: gifTag ? gifTag.textContent : '',
    pendingText: pendingPill ? pendingPill.textContent : '',
    lbOpenAfterClick,
    lbSrc,
    lbOpenAfterEsc,
    lbOpenAfterEvil,
    rem2TripleBlockedText,
    rem2TripleDisabled,
    rem2ChipCountBeforeRemove,
    rem2DualText,
    rem2DualCls,
    rem2SendDisabled,
    rem1BlockedText,
    rem1BlockedCls,
    rem1BlockedDisabled,
    rem1PureImgDisabled,
    rem1PureImgCostHidden,
    inlineCountAfterTaChange,
    inlineFileCountAfterTaChange,
    inlineBlockedText,
    inlineBlockedDisabled,
    inlinePreviewDataUri,
    inlineAfterClearHidden,
    inlineAfterClearDisabled,
    inlineCountAfterFirstPick,
    inlineFilesAfterFirstPick,
    inlineCountAfterSecondPick,
    inlineFilesAfterSecondPick,
    emptyPrevented,
    postCalls,
  }));
})();
"""
        out = subprocess.run(
            [node_bin, "-e", harness],
            input=_LIBRARIAN_TABS_SCRIPT,
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        ).stdout
        res = json.loads(out)
        self.assertEqual(res["specialBadgeClass"], "badge special")
        self.assertEqual(res["linkHref"], "https://lib.example.edu/guide")
        self.assertEqual(res["linkRel"], "noopener noreferrer")
        self.assertEqual(res["gifText"], "GIF")
        self.assertEqual(res["pendingText"], "图片加载中…")
        self.assertTrue(res["lbOpenAfterClick"])
        self.assertEqual(res["lbSrc"], "/dashboard/media/7")
        self.assertFalse(res["lbOpenAfterEsc"])
        self.assertFalse(res["lbOpenAfterEvil"])
        self.assertIn("fileInput.hidden=true;", _LIBRARIAN_TABS_SCRIPT)
        self.assertIn("var composer=mkEl('div','reply-composer');", _LIBRARIAN_TABS_SCRIPT)
        self.assertIn("本次将消耗 3 条额度", res["rem2TripleBlockedText"])
        self.assertTrue(res["rem2TripleDisabled"])
        self.assertEqual(res["rem2ChipCountBeforeRemove"], 2)
        self.assertEqual(res["rem2DualText"], "本次将消耗 2 条额度")
        self.assertIn("is-dual", res["rem2DualCls"])
        self.assertFalse(res["rem2SendDisabled"])
        self.assertIn("本次将消耗 2 条额度", res["rem1BlockedText"])
        self.assertIn("当前仅剩 1 条", res["rem1BlockedText"])
        self.assertIn("is-blocked", res["rem1BlockedCls"])
        self.assertTrue(res["rem1BlockedDisabled"])
        self.assertFalse(res["rem1PureImgDisabled"])
        self.assertTrue(res["rem1PureImgCostHidden"])
        self.assertEqual(res["inlineCountAfterTaChange"], 1)
        self.assertEqual(res["inlineFileCountAfterTaChange"], 1)
        self.assertIn("本次将消耗 2 条额度", res["inlineBlockedText"])
        self.assertTrue(res["inlineBlockedDisabled"])
        self.assertTrue(res["inlinePreviewDataUri"].startswith("data:image/png;base64,"))
        self.assertTrue(res["inlineAfterClearHidden"])
        self.assertFalse(res["inlineAfterClearDisabled"])
        self.assertEqual(res["inlineCountAfterFirstPick"], 1)
        self.assertEqual(res["inlineFilesAfterFirstPick"], 1)
        self.assertEqual(res["inlineCountAfterSecondPick"], 2)
        self.assertEqual(res["inlineFilesAfterSecondPick"], 2)
        self.assertTrue(res["emptyPrevented"])
        self.assertEqual(len(res["postCalls"]), 2)
        self.assertTrue(res["postCalls"][0]["isFormData"])
        self.assertNotIn("Content-Type", res["postCalls"][0]["headers"])
        keys_0 = [k for k, _ in res["postCalls"][0]["entries"]]
        self.assertIn("reply_text", keys_0)
        self.assertIn("reply_image", keys_0)
        self.assertTrue(res["postCalls"][1]["isFormData"])
        keys_1 = [k for k, _ in res["postCalls"][1]["entries"]]
        self.assertNotIn("reply_text", keys_1)
        self.assertIn("reply_image", keys_1)


if __name__ == "__main__":
    unittest.main()
