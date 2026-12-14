"""End-to-end ASGI route, RBAC, upload, Range streaming, IDOR, CSRF, and notification tests."""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
from urllib.parse import urlencode, urlsplit

from fastapi import FastAPI

from support_backend import SupportPipeline, SupportStore
from support_backend.auth import PERM_VIEW_WORKBENCH
import support_backend.dashboard as dashboard_module
from support_backend.dashboard import create_dashboard_router
from support_backend.dashboard_announcements import ANNOUNCEMENT_MODAL_SCRIPT_SHA256
from support_backend.dashboard_staff_feedback import STAFF_FEEDBACK_SCRIPT_SHA256

_PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\rIDATx\x9cc`\x00\x02\x00"
    b"\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)
_FAKE_MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"0123456789abcdef" * 4
_FAKE_WEBM = b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81\x01\x42\x82\x84webm\x42\x87\x81\x02" + b"abcd" * 8


class _ASGIClient:
    def __init__(self, app: FastAPI):
        self.app = app

    def request(
        self,
        method: str,
        target: str,
        *,
        body: bytes = b"",
        headers: dict[str, str] | None = None,
        scheme: str = "https",
    ) -> SimpleNamespace:
        parsed = urlsplit(target)
        path = parsed.path or "/"
        provided = {name.lower(): value for name, value in (headers or {}).items()}
        raw_headers = []
        if "host" not in provided:
            raw_headers.append((b"host", b"dashboard.example"))
        raw_headers.extend(
            (name.encode("ascii"), value.encode("utf-8"))
            for name, value in provided.items()
        )
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": method,
            "scheme": scheme,
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": parsed.query.encode("ascii"),
            "root_path": "",
            "headers": raw_headers,
            "client": ("127.0.0.1", 12345),
            "server": ("dashboard.example", 443 if scheme == "https" else 80),
            "state": {},
        }
        response_start: dict[str, object] = {}
        response_body = bytearray()
        delivered = False

        async def receive():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}
            await asyncio.sleep(0.05)
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                response_start.update(message)
            elif message["type"] == "http.response.body":
                response_body.extend(message.get("body", b""))

        asyncio.run(self.app(scope, receive, send))
        header_pairs = [
            (key.decode("latin-1").lower(), value.decode("latin-1"))
            for key, value in response_start.get("headers", [])
        ]
        response_headers = {k: v for k, v in header_pairs}
        set_cookies = [v for k, v in header_pairs if k == "set-cookie"]
        return SimpleNamespace(
            status_code=response_start["status"],
            headers=response_headers,
            set_cookies=set_cookies,
            text=response_body.decode("utf-8", errors="replace"),
            content=bytes(response_body),
        )


def _basic_auth(username: str, password: str) -> str:
    encoded = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {encoded}"


def _build_multipart(
    fields: list[tuple[str, str]],
    files: list[tuple[str, str, str, bytes]],
    *,
    boundary: str = "----StaffFeedbackBoundary123",
) -> tuple[bytes, str]:
    chunks: list[bytes] = []
    for name, val in fields:
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{val}\r\n"
            ).encode("utf-8")
        )
    for field_name, filename, content_type, data in files:
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'
                f"Content-Type: {content_type}\r\n\r\n"
            ).encode("utf-8")
            + data
            + b"\r\n"
        )
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


class StaffFeedbackRoutesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "support.db"
        self.store = SupportStore(self.db_path)
        self.pipeline = SupportPipeline(self.store)
        self.store.create_dashboard_user(
            username="lib_zero",
            password="ZeroPermPassword#1",
            display_name="零权限馆员",
            role="librarian",
            permissions=(),
        )
        self.store.create_dashboard_user(
            username="lib_alice",
            password="AlicePassword#1",
            display_name="陈馆员",
            role="librarian",
            permissions=(PERM_VIEW_WORKBENCH,),
        )
        self.store.create_dashboard_user(
            username="lib_bob",
            password="BobPassword#1",
            display_name="周馆员",
            role="librarian",
            permissions=(PERM_VIEW_WORKBENCH,),
        )
        self.app = FastAPI()
        self.app.state.support_store = self.store
        self.app.state.support_pipeline = self.pipeline
        self.app.include_router(
            create_dashboard_router(
                admin_password="AdminPassword#1",
                librarian_password="SharedLibPassword#1",
                public_origin="https://dashboard.example",
            )
        )
        self.client = _ASGIClient(self.app)
        self.admin_headers = {
            "authorization": _basic_auth("admin", "AdminPassword#1"),
            "origin": "https://dashboard.example",
            "content-type": "application/x-www-form-urlencoded",
        }
        self.alice_headers = {
            "authorization": _basic_auth("lib_alice", "AlicePassword#1"),
            "origin": "https://dashboard.example",
            "content-type": "application/x-www-form-urlencoded",
        }
        self.bob_headers = {
            "authorization": _basic_auth("lib_bob", "BobPassword#1"),
            "origin": "https://dashboard.example",
            "content-type": "application/x-www-form-urlencoded",
        }
        self.zero_headers = {
            "authorization": _basic_auth("lib_zero", "ZeroPermPassword#1"),
            "origin": "https://dashboard.example",
            "content-type": "application/x-www-form-urlencoded",
        }

    def tearDown(self) -> None:
        self.store.close()
        self.tmpdir.cleanup()

    def test_zero_permission_librarian_home_and_csp_headers(self) -> None:
        # Unauthenticated redirects to login
        unauth = self.client.request("GET", "/dashboard/staff-feedback")
        self.assertEqual(unauth.status_code, 401)

        # Zero-permission librarian logs in and lands on /dashboard/staff-feedback
        login_res = self.client.request(
            "POST",
            "/dashboard/login",
            body=urlencode(
                {
                    "username": "lib_zero",
                    "password": "ZeroPermPassword#1",
                    "next": "/dashboard/librarian",
                }
            ).encode("utf-8"),
            headers={
                "origin": "https://dashboard.example",
                "content-type": "application/x-www-form-urlencoded",
            },
        )
        self.assertEqual(login_res.status_code, 303)
        self.assertEqual(login_res.headers.get("location"), "/dashboard/staff-feedback")

        page = self.client.request("GET", "/dashboard/staff-feedback", headers=self.zero_headers)
        self.assertEqual(page.status_code, 200)
        self.assertIn('href="/dashboard/staff-feedback" aria-current="page"', page.text)
        self.assertIn("问题反馈", page.text)
        csp = page.headers.get("content-security-policy", "")
        self.assertIn("img-src 'self' data: blob:", csp)
        self.assertIn("media-src 'self' blob:", csp)
        self.assertIn(f"'sha256-{ANNOUNCEMENT_MODAL_SCRIPT_SHA256}'", csp)
        self.assertIn(f"'sha256-{STAFF_FEEDBACK_SCRIPT_SHA256}'", csp)

        # Non-feedback pages keep strict img-src without blob:/media-src
        wb = self.client.request("GET", "/dashboard/librarian", headers=self.alice_headers)
        self.assertEqual(wb.status_code, 200)
        wb_csp = wb.headers.get("content-security-policy", "")
        self.assertIn("img-src 'self' data:;", wb_csp)
        self.assertNotIn("media-src", wb_csp)

    def test_submit_attachments_range_streaming_idor_and_rollback(self) -> None:
        # 1. CSRF blocked
        body, ct = _build_multipart(
            [("category", "bug"), ("title", "Bad origin"), ("content", "test")],
            [],
        )
        bad_csrf = self.client.request(
            "POST",
            "/dashboard/staff-feedback/submit",
            body=body,
            headers={
                "authorization": self.alice_headers["authorization"],
                "origin": "https://evil.example",
                "content-type": ct,
            },
        )
        self.assertEqual(bad_csrf.status_code, 403)

        # 2. Multipart failure partway through (1 valid PNG + 1 invalid HTML) rolls back saved PNG on disk
        bad_body, bad_ct = _build_multipart(
            [("category", "bug"), ("title", "混合附件失败"), ("content", "应回滚磁盘文件")],
            [
                ("attachments", "ok.png", "image/png", _PNG_1X1),
                ("attachments", "evil.html", "text/html", b"<html><script>alert(1)</script></html>"),
            ],
        )
        bad_res = self.client.request(
            "POST",
            "/dashboard/staff-feedback/submit",
            body=bad_body,
            headers={**self.alice_headers, "content-type": bad_ct, "accept": "application/json"},
        )
        self.assertEqual(bad_res.status_code, 400)
        self.assertEqual(bad_res.headers.get("content-type"), "application/json")
        self.assertFalse(json.loads(bad_res.text)["ok"])
        media_dir = Path(self.tmpdir.name) / "staff-feedback-media"
        leaked = [p for p in media_dir.iterdir() if p.is_file()] if media_dir.exists() else []
        self.assertEqual(leaked, [])

        # 3. Successful submit with image + MP4 video + Chinese-named log file via JSON/XHR
        ok_body, ok_ct = _build_multipart(
            [
                ("category", "bug"),
                ("title", "工单发送按钮偶发卡死"),
                ("page_context", "馆员工作台"),
                ("content", "附上录屏、截图与日志"),
            ],
            [
                ("attachments", "报错截图.png", "image/png", _PNG_1X1),
                ("attachments", "录屏流程.mp4", "video/mp4", _FAKE_MP4),
                ("attachments", "控制台日志.log", "text/plain", b"ERR timeout at line 10\n"),
            ],
        )
        ok_res = self.client.request(
            "POST",
            "/dashboard/staff-feedback/submit",
            body=ok_body,
            headers={**self.alice_headers, "content-type": ok_ct, "accept": "application/json"},
        )
        self.assertEqual(ok_res.status_code, 200)
        payload = json.loads(ok_res.text)
        self.assertTrue(payload["ok"])
        fid = int(payload["feedback_id"])
        item = self.store.get_staff_feedback(fid)
        assert item is not None
        self.assertEqual(len(item["attachments"]), 3)
        img_att, vid_att, log_att = item["attachments"]

        # 4. IDOR protection: Bob cannot view Alice's attachments or withdraw Alice's feedback
        bob_att = self.client.request(
            "GET",
            f"/dashboard/staff-feedback/attachments/{vid_att['attachment_id']}",
            headers=self.bob_headers,
        )
        self.assertEqual(bob_att.status_code, 404)
        bob_page = self.client.request("GET", "/dashboard/staff-feedback", headers=self.bob_headers)
        self.assertNotIn("工单发送按钮偶发卡死", bob_page.text)

        bob_del = self.client.request(
            "POST",
            f"/dashboard/staff-feedback/{fid}/delete",
            body=urlencode({"confirm": "yes"}).encode("utf-8"),
            headers=self.bob_headers,
        )
        self.assertEqual(bob_del.status_code, 303)
        self.assertIn("result=not-found", bob_del.headers.get("location", ""))
        self.assertIsNotNone(self.store.get_staff_feedback(fid))

        # 5. Range request for MP4 video returns 206 Partial Content; log file forces attachment download with RFC 5987
        vid_range = self.client.request(
            "GET",
            f"/dashboard/staff-feedback/attachments/{vid_att['attachment_id']}",
            headers={**self.admin_headers, "range": "bytes=0-15"},
        )
        self.assertEqual(vid_range.status_code, 206)
        self.assertEqual(vid_range.content, _FAKE_MP4[:16])
        self.assertEqual(vid_range.headers.get("accept-ranges"), "bytes")
        self.assertEqual(vid_range.headers.get("content-type"), "video/mp4")
        self.assertEqual(vid_range.headers.get("x-content-type-options"), "nosniff")
        self.assertIn("inline;", vid_range.headers.get("content-disposition", ""))

        log_dl = self.client.request(
            "GET",
            f"/dashboard/staff-feedback/attachments/{log_att['attachment_id']}",
            headers=self.alice_headers,
        )
        self.assertEqual(log_dl.status_code, 200)
        self.assertIn("attachment;", log_dl.headers.get("content-disposition", ""))
        self.assertIn("filename*=UTF-8''", log_dl.headers.get("content-disposition", ""))

        # Cross-site fetch blocked
        xs = self.client.request(
            "GET",
            f"/dashboard/staff-feedback/attachments/{img_att['attachment_id']}",
            headers={**self.alice_headers, "sec-fetch-site": "cross-site"},
        )
        self.assertEqual(xs.status_code, 403)

    def test_admin_workflow_notifications_filters_and_delete(self) -> None:
        # Bob submits a permission request; Alice submits a suggestion
        res_perm = self.client.request(
            "POST",
            "/dashboard/staff-feedback/submit",
            body=urlencode(
                {
                    "category": "permission",
                    "title": "申请开通模板审核权限",
                    "content": "需要参与每周模板审核",
                }
            ).encode("utf-8"),
            headers=self.bob_headers,
        )
        self.assertEqual(res_perm.status_code, 303)
        self.assertIn("result=created", res_perm.headers.get("location", ""))

        res_sug = self.client.request(
            "POST",
            "/dashboard/staff-feedback/submit",
            body=urlencode(
                {
                    "category": "suggestion",
                    "title": "建议增加快捷键说明",
                    "content": "方便新同事上手",
                }
            ).encode("utf-8"),
            headers=self.alice_headers,
        )
        self.assertEqual(res_sug.status_code, 303)

        # Admin polls notifications -> sees both items and open_count=2
        poll = self.client.request(
            "GET",
            "/dashboard/notifications/poll?after_staff_feedback_id=0",
            headers=self.admin_headers,
        )
        self.assertEqual(poll.status_code, 200)
        poll_data = json.loads(poll.text)
        self.assertEqual(poll_data["staff_feedback_open_count"], 2)
        self.assertEqual(len(poll_data["staff_feedback_items"]), 2)

        # Admin filters by category=permission and sees /dashboard/admin/users shortcut
        admin_perm_page = self.client.request(
            "GET",
            "/dashboard/staff-feedback?category=permission",
            headers=self.admin_headers,
        )
        self.assertEqual(admin_perm_page.status_code, 200)
        self.assertIn("申请开通模板审核权限", admin_perm_page.text)
        self.assertNotIn("建议增加快捷键说明", admin_perm_page.text)
        self.assertIn('href="/dashboard/admin/users"', admin_perm_page.text)

        # Admin updates status and replies to Bob
        bob_items = self.store.list_staff_feedback(submitter_username="lib_bob")
        bob_fid = bob_items[0]["feedback_id"]
        upd = self.client.request(
            "POST",
            f"/dashboard/admin/staff-feedback/{bob_fid}/update",
            body=urlencode(
                {
                    "status": "resolved",
                    "admin_reply": "已在账号权限页为您开通审核权限。",
                    "filter_status": "all",
                    "filter_category": "permission",
                }
            ).encode("utf-8"),
            headers=self.admin_headers,
        )
        self.assertEqual(upd.status_code, 303)
        self.assertIn("result=updated", upd.headers.get("location", ""))

        # Bob polls notifications -> gets staff_feedback_unread_reply_count=1
        bob_poll = self.client.request(
            "GET", "/dashboard/notifications/poll", headers=self.bob_headers
        )
        self.assertEqual(json.loads(bob_poll.text)["staff_feedback_unread_reply_count"], 1)
        revision = json.loads(bob_poll.text)["staff_feedback_revision"]
        self.assertGreater(revision, 0)
        self.assertNotIn("已在账号权限页为您开通审核权限", bob_poll.text)
        other = self.client.request("GET", "/dashboard/staff-feedback/updates", headers=self.zero_headers)
        self.assertEqual(json.loads(other.text), {"staff_feedback_unread_reply_count": 0, "staff_feedback_revision": 0})
        self.store.update_staff_feedback_admin(
            bob_fid, status="closed", admin_reply="已在账号权限页为您开通审核权限。", operator_username="admin",
        )
        changed = self.client.request("GET", "/dashboard/staff-feedback/updates", headers=self.bob_headers)
        self.assertGreater(json.loads(changed.text)["staff_feedback_revision"], revision)
        self.assertEqual(json.loads(changed.text)["staff_feedback_unread_reply_count"], 1)

        # Bob visits /dashboard/staff-feedback -> sees 新回复 and reply text; subsequent poll has 0
        bob_view = self.client.request(
            "GET", "/dashboard/staff-feedback", headers=self.bob_headers
        )
        self.assertIn("新回复", bob_view.text)
        self.assertIn("已在账号权限页为您开通审核权限。", bob_view.text)
        bob_poll_after = self.client.request(
            "GET", "/dashboard/notifications/poll", headers=self.bob_headers
        )
        self.assertEqual(json.loads(bob_poll_after.text)["staff_feedback_unread_reply_count"], 0)

        # Alice withdraws her open suggestion
        alice_fid = self.store.list_staff_feedback(submitter_username="lib_alice")[0]["feedback_id"]
        withdraw = self.client.request(
            "POST",
            f"/dashboard/staff-feedback/{alice_fid}/delete",
            body=urlencode({"confirm": "yes"}).encode("utf-8"),
            headers=self.alice_headers,
        )
        self.assertEqual(withdraw.status_code, 303)
        self.assertIn("result=withdrawn", withdraw.headers.get("location", ""))
        self.assertIsNone(self.store.get_staff_feedback(alice_fid))

        # Admin deletes Bob's item
        adm_del = self.client.request(
            "POST",
            f"/dashboard/admin/staff-feedback/{bob_fid}/delete",
            body=urlencode({"confirm": "yes"}).encode("utf-8"),
            headers=self.admin_headers,
        )
        self.assertEqual(adm_del.status_code, 303)
        self.assertIn("result=deleted", adm_del.headers.get("location", ""))
        self.assertIsNone(self.store.get_staff_feedback(bob_fid))

    def test_upload_cap_and_rate_limiter(self) -> None:
        # 413 when exceeding _MAX_STAFF_FEEDBACK_MULTIPART_BYTES
        big_body, big_ct = _build_multipart(
            [("category", "bug"), ("title", "超大附件"), ("content", "测试超限")],
            [("attachments", "screen.webm", "video/webm", _FAKE_WEBM)],
        )
        with mock.patch.object(dashboard_module, "_MAX_STAFF_FEEDBACK_MULTIPART_BYTES", 64):
            res_big = self.client.request(
                "POST",
                "/dashboard/staff-feedback/submit",
                body=big_body,
                headers={**self.alice_headers, "content-type": big_ct, "accept": "application/json"},
            )
        self.assertEqual(res_big.status_code, 413)

        # Rate limiter triggers 429 after 10 rapid submissions
        for idx in range(10):
            r = self.client.request(
                "POST",
                "/dashboard/staff-feedback/submit",
                body=urlencode(
                    {
                        "category": "other",
                        "title": f"连续提交 {idx}",
                        "content": "测试频次限制",
                    }
                ).encode("utf-8"),
                headers={**self.zero_headers, "accept": "application/json"},
            )
            self.assertEqual(r.status_code, 200)
        r_limited = self.client.request(
            "POST",
            "/dashboard/staff-feedback/submit",
            body=urlencode(
                {
                    "category": "other",
                    "title": "第 11 次提交",
                    "content": "应被限流",
                }
            ).encode("utf-8"),
            headers={**self.zero_headers, "accept": "application/json"},
        )
        self.assertEqual(r_limited.status_code, 429)


if __name__ == "__main__":
    unittest.main()
