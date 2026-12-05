"""End-to-end ASGI route, RBAC, CSRF, workbench strip, and notification-poll tests for Bulletin Board."""

from __future__ import annotations

import asyncio
import base64
from html.parser import HTMLParser
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from urllib.parse import urlencode, urlsplit

from fastapi import FastAPI

from support_backend import SupportPipeline, SupportStore
from support_backend.auth import PERM_DRAFT_PRESET, PERM_VIEW_WORKBENCH
from support_backend.dashboard import create_dashboard_router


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
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                response_start.update(message)
            elif message["type"] == "http.response.body":
                response_body.extend(message.get("body", b""))

        asyncio.run(self.app(scope, receive, send))
        response_headers = {
            key.decode("latin-1").lower(): value.decode("latin-1")
            for key, value in response_start.get("headers", [])
        }
        return SimpleNamespace(
            status_code=response_start["status"],
            headers=response_headers,
            text=response_body.decode("utf-8", errors="replace"),
            content=bytes(response_body),
        )


def _basic_auth(username: str, password: str) -> str:
    encoded = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {encoded}"


def _extract_visible_text(html_doc: str) -> str:
    class _Parser(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self._skip = 0
            self.parts: list[str] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            if tag.lower() in ("script", "style"):
                self._skip += 1
                return
            if self._skip == 0:
                for key, val in attrs:
                    if key.lower() in ("title", "placeholder", "aria-label") and val:
                        self.parts.append(val)

        def handle_endtag(self, tag: str) -> None:
            if tag.lower() in ("script", "style") and self._skip > 0:
                self._skip -= 1

        def handle_data(self, data: str) -> None:
            if self._skip == 0 and data.strip():
                self.parts.append(data)

    parser = _Parser()
    parser.feed(html_doc)
    return "\n".join(parser.parts)


class AnnouncementsRoutesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "support.sqlite"
        self.store = SupportStore(self.db_path)
        self.store.create_dashboard_user(
            username="lib_alice",
            password="alice-password",
            display_name="张馆员",
            role="librarian",
            permissions=(PERM_VIEW_WORKBENCH,),
            is_active=True,
        )
        self.store.create_dashboard_user(
            username="lib_draft",
            password="draft-password",
            display_name="李编目",
            role="librarian",
            permissions=(PERM_DRAFT_PRESET,),
            is_active=True,
        )
        self.store.create_dashboard_user(
            username="admin_two",
            password="admin2-password",
            display_name="王主任",
            role="admin",
            is_active=True,
        )
        self.pipeline = SupportPipeline(self.store)
        app = FastAPI()
        app.state.support_pipeline = self.pipeline
        app.include_router(
            create_dashboard_router(
                admin_password="admin-password",
                librarian_password="lib-password",
                public_origin="https://dashboard.example",
            )
        )
        self.client = _ASGIClient(app)
        self.admin_headers = {"Authorization": _basic_auth("admin", "admin-password")}
        self.admin2_headers = {"Authorization": _basic_auth("admin_two", "admin2-password")}
        self.lib_headers = {"Authorization": _basic_auth("lib_alice", "alice-password")}
        self.draft_lib_headers = {"Authorization": _basic_auth("lib_draft", "draft-password")}

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def _post_form(
        self,
        path: str,
        fields: dict[str, str],
        *,
        auth_headers: dict[str, str],
        origin: str | None = "https://dashboard.example",
    ) -> SimpleNamespace:
        headers = {
            **auth_headers,
            "Content-Type": "application/x-www-form-urlencoded",
        }
        if origin is not None:
            headers["Origin"] = origin
        return self.client.request(
            "POST",
            path,
            body=urlencode(fields).encode("utf-8"),
            headers=headers,
        )

    def test_auth_and_rbac_for_announcements_board_and_writes(self) -> None:
        unauth_api = self.client.request("GET", "/dashboard/announcements")
        self.assertEqual(unauth_api.status_code, 401)

        unauth_html = self.client.request(
            "GET",
            "/dashboard/announcements",
            headers={"Accept": "text/html"},
        )
        self.assertEqual(unauth_html.status_code, 303)
        self.assertIn("/dashboard/login?next=/dashboard/announcements", unauth_html.headers.get("location", ""))

        # Both workbench librarians and minimal-permission librarians can view read-only board
        for hdrs in (self.lib_headers, self.draft_lib_headers):
            resp = self.client.request("GET", "/dashboard/announcements", headers=hdrs)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.headers.get("cache-control"), "no-store")
            self.assertIn("script-src 'sha256-", resp.headers.get("content-security-policy", ""))
            self.assertIn("公告板", resp.text)
            self.assertIn('href="/dashboard/announcements" aria-current="page"', resp.text)
            self.assertNotIn("/dashboard/admin/announcements/create", resp.text)
            self.assertNotIn("发布新公告", resp.text)
            visible = _extract_visible_text(resp.text)
            for jargon in ("OpenID", "UTF-8", "SQLite", "Markdown", "CSV", "preset_id"):
                self.assertNotIn(jargon, visible)

        # Admin sees composer & sidebar entry
        admin_resp = self.client.request("GET", "/dashboard/announcements", headers=self.admin_headers)
        self.assertEqual(admin_resp.status_code, 200)
        self.assertIn("/dashboard/admin/announcements/create", admin_resp.text)
        self.assertIn("发布新公告", admin_resp.text)

        # Librarians are rejected (403) on all admin write endpoints
        self.assertEqual(
            self._post_form(
                "/dashboard/admin/announcements/create",
                {"title": "越权公告", "content": "内容"},
                auth_headers=self.lib_headers,
            ).status_code,
            403,
        )
        created = self.store.create_announcement(
            title="初始公告",
            content="初始内容",
            author_username="admin",
            author_display_name="超级管理员",
        )
        aid = created["announcement_id"]
        self.assertEqual(
            self._post_form(
                f"/dashboard/admin/announcements/{aid}/edit",
                {"title": "改", "content": "改", "submit_action": "resend"},
                auth_headers=self.lib_headers,
            ).status_code,
            403,
        )
        self.assertEqual(
            self._post_form(
                f"/dashboard/admin/announcements/{aid}/pin",
                {"is_pinned": "1"},
                auth_headers=self.lib_headers,
            ).status_code,
            403,
        )
        self.assertEqual(
            self._post_form(
                f"/dashboard/admin/announcements/{aid}/delete",
                {"confirm": "yes"},
                auth_headers=self.lib_headers,
            ).status_code,
            403,
        )

    def test_csrf_enforcement_on_admin_announcement_writes(self) -> None:
        missing_origin = self._post_form(
            "/dashboard/admin/announcements/create",
            {"title": "无来源", "content": "内容"},
            auth_headers=self.admin_headers,
            origin=None,
        )
        self.assertEqual(missing_origin.status_code, 403)

        bad_origin = self._post_form(
            "/dashboard/admin/announcements/create",
            {"title": "跨站", "content": "内容"},
            auth_headers=self.admin_headers,
            origin="https://evil.example",
        )
        self.assertEqual(bad_origin.status_code, 403)
        self.assertEqual(self.store.count_announcements()["total"], 0)

    def test_full_lifecycle_publish_pin_edit_resend_save_delete_and_workbench_strip(self) -> None:
        # 1. Create a normal announcement
        r1 = self._post_form(
            "/dashboard/admin/announcements/create",
            {"title": "周末排班提醒", "content": "请各位值班馆员提前十分钟到岗。"},
            auth_headers=self.admin_headers,
        )
        self.assertEqual(r1.status_code, 303)
        self.assertEqual(
            r1.headers.get("location"),
            "/dashboard/announcements?result=created#announcement-1",
        )

        # Librarian workbench has NO pinned strip yet (hidden empty wrapper)
        wb_before = self.client.request("GET", "/dashboard/librarian", headers=self.lib_headers)
        self.assertEqual(wb_before.status_code, 200)
        self.assertIn('id="pinned-announcements" hidden', wb_before.text)
        self.assertNotIn('<section class="pinned-board-strip"', wb_before.text)

        # 2. Create a pinned announcement
        r2 = self._post_form(
            "/dashboard/admin/announcements/create",
            {
                "title": "借阅系统维护通知",
                "content": "今日 14:00–14:20 借阅系统短时维护，请引导读者稍后办理。",
                "is_pinned": "1",
            },
            auth_headers=self.admin_headers,
        )
        self.assertEqual(r2.status_code, 303)
        self.assertEqual(
            r2.headers.get("location"),
            "/dashboard/announcements?result=created#announcement-2",
        )

        # Pinned filter shows only #2
        pinned_page = self.client.request(
            "GET",
            "/dashboard/announcements?filter=pinned",
            headers=self.lib_headers,
        )
        self.assertEqual(pinned_page.status_code, 200)
        self.assertIn("借阅系统维护通知", pinned_page.text)
        self.assertNotIn("周末排班提醒", pinned_page.text)

        # Librarian workbench displays pinned strip & lists-fragment returns pinned_announcements_html
        wb_after = self.client.request("GET", "/dashboard/librarian", headers=self.lib_headers)
        self.assertEqual(wb_after.status_code, 200)
        self.assertIn("pinned-board-strip", wb_after.text)
        self.assertIn("借阅系统维护通知", wb_after.text)
        self.assertIn("查看全部公告 →", wb_after.text)

        frag = self.client.request("GET", "/dashboard/librarian/lists-fragment", headers=self.lib_headers)
        self.assertEqual(frag.status_code, 200)
        frag_data = json.loads(frag.text)
        self.assertIn("pinned-board-strip", frag_data["pinned_announcements_html"])
        self.assertIn("借阅系统维护通知", frag_data["pinned_announcements_html"])

        # 3. Edit and RESEND announcement #1 (and pin it)
        r_resend = self._post_form(
            "/dashboard/admin/announcements/1/edit",
            {
                "title": "周末排班提醒（更新）",
                "content": "值班时间调整为 08:30 开始，请提前到岗。",
                "is_pinned": "1",
                "submit_action": "resend",
                "filter": "all",
            },
            auth_headers=self.admin2_headers,
        )
        self.assertEqual(r_resend.status_code, 303)
        self.assertEqual(
            r_resend.headers.get("location"),
            "/dashboard/announcements?result=resent#announcement-1",
        )
        ann1 = self.store.get_announcement(1)
        assert ann1 is not None
        self.assertTrue(ann1["is_pinned"])
        self.assertEqual(ann1["send_count"], 2)
        self.assertEqual(ann1["publish_seq"], 3)
        self.assertEqual(ann1["last_sent_by"], "admin_two")

        board = self.client.request("GET", "/dashboard/announcements", headers=self.lib_headers)
        self.assertEqual(board.status_code, 200)
        self.assertIn("已修订重发 · 第 2 次发送", board.text)
        self.assertIn("王主任", board.text)
        # #1 was resent & pinned after #2, so #1 appears before #2
        self.assertLess(board.text.index("announcement-1"), board.text.index("announcement-2"))

        # 4. Quiet save without resending (keeps publish_seq and send_count)
        r_save = self._post_form(
            "/dashboard/admin/announcements/1/edit",
            {
                "title": "周末排班提醒（修订）",
                "content": "值班时间调整为 08:30 开始，请提前五分钟到岗。",
                "is_pinned": "1",
                "submit_action": "save",
                "filter": "pinned",
            },
            auth_headers=self.admin2_headers,
        )
        self.assertEqual(r_save.status_code, 303)
        self.assertEqual(
            r_save.headers.get("location"),
            "/dashboard/announcements?filter=pinned&result=saved#announcement-1",
        )
        ann1_saved = self.store.get_announcement(1)
        assert ann1_saved is not None
        self.assertEqual(ann1_saved["send_count"], 2)
        self.assertEqual(ann1_saved["publish_seq"], 3)

        # 5. Unpin #2
        r_unpin = self._post_form(
            "/dashboard/admin/announcements/2/pin",
            {"is_pinned": "0", "filter": "all"},
            auth_headers=self.admin_headers,
        )
        self.assertEqual(r_unpin.status_code, 303)
        self.assertEqual(
            r_unpin.headers.get("location"),
            "/dashboard/announcements?result=unpinned#announcement-2",
        )
        self.assertEqual(self.store.count_announcements(), {"total": 2, "pinned": 1})

        # 6. Delete requires confirm=yes
        r_del_bad = self._post_form(
            "/dashboard/admin/announcements/2/delete",
            {"confirm": "no", "filter": "all"},
            auth_headers=self.admin_headers,
        )
        self.assertEqual(r_del_bad.status_code, 303)
        self.assertIn("result=invalid", r_del_bad.headers.get("location", ""))
        self.assertIsNotNone(self.store.get_announcement(2))

        r_del_ok = self._post_form(
            "/dashboard/admin/announcements/2/delete",
            {"confirm": "yes", "filter": "all"},
            auth_headers=self.admin_headers,
        )
        self.assertEqual(r_del_ok.status_code, 303)
        self.assertEqual(r_del_ok.headers.get("location"), "/dashboard/announcements?result=deleted")
        self.assertIsNone(self.store.get_announcement(2))

        # Audit logs recorded in system_logs
        logs = self.store.query_system_logs(component="dashboard", limit=20)["items"]
        events = [item.event for item in logs]
        self.assertIn("announcement.created", events)
        self.assertIn("announcement.resent", events)
        self.assertIn("announcement.updated", events)
        self.assertIn("announcement.unpinned", events)
        self.assertIn("announcement.deleted", events)

    def test_validation_and_not_found_redirects(self) -> None:
        bad_create = self._post_form(
            "/dashboard/admin/announcements/create",
            {"title": "   ", "content": "正文"},
            auth_headers=self.admin_headers,
        )
        self.assertEqual(bad_create.status_code, 303)
        self.assertIn("result=invalid", bad_create.headers.get("location", ""))

        missing_edit = self._post_form(
            "/dashboard/admin/announcements/999/edit",
            {"title": "标题", "content": "正文", "submit_action": "resend"},
            auth_headers=self.admin_headers,
        )
        self.assertEqual(missing_edit.status_code, 303)
        self.assertIn("result=not-found", missing_edit.headers.get("location", ""))

        missing_pin = self._post_form(
            "/dashboard/admin/announcements/999/pin",
            {"is_pinned": "1"},
            auth_headers=self.admin_headers,
        )
        self.assertEqual(missing_pin.status_code, 303)
        self.assertIn("result=not-found", missing_pin.headers.get("location", ""))

        missing_del = self._post_form(
            "/dashboard/admin/announcements/999/delete",
            {"confirm": "yes"},
            auth_headers=self.admin_headers,
        )
        self.assertEqual(missing_del.status_code, 303)
        self.assertIn("result=not-found", missing_del.headers.get("location", ""))

    def test_notifications_poll_streams_new_and_resent_announcements_excluding_sender(self) -> None:
        # Invalid cursors rejected with 400
        for bad in (
            "/dashboard/notifications/poll?after_announcement_seq=-1",
            "/dashboard/notifications/poll?after_announcement_seq=abc",
            "/dashboard/notifications/poll?after_announcement_seq=0&after_announcement_seq=1",
        ):
            r = self.client.request("GET", bad, headers=self.lib_headers)
            self.assertEqual(r.status_code, 400)

        # Bootstrap returns latest_seq=0 and empty items
        boot = self.client.request("GET", "/dashboard/notifications/poll", headers=self.lib_headers)
        self.assertEqual(boot.status_code, 200)
        boot_json = json.loads(boot.text)
        self.assertEqual(boot_json["announcement_latest_seq"], 0)
        self.assertFalse(boot_json["announcement_has_more"])
        self.assertEqual(boot_json["announcement_items"], [])

        # Admin publishes a pinned announcement
        self._post_form(
            "/dashboard/admin/announcements/create",
            {"title": "寒假开馆安排", "content": "寒假期间每日 9:00–17:00 开放。", "is_pinned": "1"},
            auth_headers=self.admin_headers,
        )

        # Librarian receives it
        lib_poll = self.client.request(
            "GET",
            "/dashboard/notifications/poll?after_announcement_seq=0",
            headers=self.lib_headers,
        )
        self.assertEqual(lib_poll.status_code, 200)
        lib_data = json.loads(lib_poll.text)
        self.assertEqual(lib_data["announcement_latest_seq"], 1)
        self.assertEqual(len(lib_data["announcement_items"]), 1)
        item = lib_data["announcement_items"][0]
        self.assertEqual(item["title"], "寒假开馆安排")
        self.assertTrue(item["is_pinned"])
        self.assertFalse(item["is_resent"])
        self.assertEqual(item["target_url"], "/dashboard/announcements#announcement-1")

        # Sending admin advances cursor to 1 without self-notification
        admin_poll = self.client.request(
            "GET",
            "/dashboard/notifications/poll?after_announcement_seq=0",
            headers=self.admin_headers,
        )
        admin_data = json.loads(admin_poll.text)
        self.assertEqual(admin_data["announcement_latest_seq"], 1)
        self.assertEqual(admin_data["announcement_items"], [])

        # Quiet save does NOT trigger a new poll item
        self._post_form(
            "/dashboard/admin/announcements/1/edit",
            {"title": "寒假开馆安排", "content": "寒假期间每日 9:00–17:30 开放。", "is_pinned": "1", "submit_action": "save"},
            auth_headers=self.admin_headers,
        )
        quiet_poll = self.client.request(
            "GET",
            "/dashboard/notifications/poll?after_announcement_seq=1",
            headers=self.lib_headers,
        )
        quiet_data = json.loads(quiet_poll.text)
        self.assertEqual(quiet_data["announcement_latest_seq"], 1)
        self.assertEqual(quiet_data["announcement_items"], [])

        # Edit & resend by admin_two triggers fresh notification to librarian AND original admin
        self._post_form(
            "/dashboard/admin/announcements/1/edit",
            {"title": "寒假开馆安排（更新）", "content": "除夕至初三闭馆。", "is_pinned": "1", "submit_action": "resend"},
            auth_headers=self.admin2_headers,
        )
        resend_poll = self.client.request(
            "GET",
            "/dashboard/notifications/poll?after_announcement_seq=1",
            headers=self.lib_headers,
        )
        resend_data = json.loads(resend_poll.text)
        self.assertEqual(resend_data["announcement_latest_seq"], 2)
        self.assertEqual(len(resend_data["announcement_items"]), 1)
        resent = resend_data["announcement_items"][0]
        self.assertEqual(resent["publish_seq"], 2)
        self.assertTrue(resent["is_resent"])
        self.assertEqual(resent["send_count"], 2)
        self.assertEqual(resent["sender_name"], "王主任")


if __name__ == "__main__":
    unittest.main()
