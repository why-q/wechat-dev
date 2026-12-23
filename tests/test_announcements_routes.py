"""End-to-end ASGI route, RBAC, CSRF, login auto-open, unread red-dot, and modal feed tests for Bulletin Board."""

from __future__ import annotations

import asyncio
import base64
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import tempfile
from types import SimpleNamespace
import unittest
from urllib.parse import urlencode, urlsplit

from fastapi import FastAPI

from support_backend import SupportPipeline, SupportStore
from support_backend.auth import PERM_DRAFT_PRESET, PERM_VIEW_WORKBENCH
from support_backend.dashboard import create_dashboard_router
from support_backend.dashboard_announcements import (
    ANNOUNCEMENT_CONTENT_MAX_LEN,
    ANNOUNCEMENT_MODAL_SCRIPT_SHA256,
    ANNOUNCEMENT_TITLE_MAX_LEN,
)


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


def _extract_cookie_pairs(set_cookies: list[str]) -> dict[str, str]:
    pairs: dict[str, str] = {}
    for raw in set_cookies:
        first = raw.split(";", 1)[0].strip()
        if "=" in first:
            k, v = first.split("=", 1)
            pairs[k.strip()] = v.strip()
    return pairs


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
        auth_headers: dict[str, str] | None = None,
        origin: str | None = "https://dashboard.example",
    ) -> SimpleNamespace:
        headers = {
            **(auth_headers or {}),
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

    def test_role_separation_librarian_uses_topbar_icon_not_page(self) -> None:
        unauth_api = self.client.request("GET", "/dashboard/announcements")
        self.assertEqual(unauth_api.status_code, 401)

        unauth_html = self.client.request(
            "GET",
            "/dashboard/announcements",
            headers={"Accept": "text/html"},
        )
        self.assertEqual(unauth_html.status_code, 303)
        self.assertIn("/dashboard/login?next=/dashboard/announcements", unauth_html.headers.get("location", ""))

        # Direct GET /dashboard/announcements redirects librarians to their home with ?announcements=open
        lib_direct = self.client.request("GET", "/dashboard/announcements", headers=self.lib_headers)
        self.assertEqual(lib_direct.status_code, 303)
        self.assertEqual(lib_direct.headers.get("location"), "/dashboard/librarian?announcements=open")

        draft_direct = self.client.request("GET", "/dashboard/announcements", headers=self.draft_lib_headers)
        self.assertEqual(draft_direct.status_code, 303)
        self.assertEqual(draft_direct.headers.get("location"), "/dashboard/presets?announcements=open")

        # Librarian pages hide sidebar 公告板 link and expose top-right #dashboard-ann-btn + modal CSP hash
        for path, hdrs in (
            ("/dashboard/librarian", self.lib_headers),
            ("/dashboard/flow", self.lib_headers),
            ("/dashboard/admin/monitor", self.lib_headers),
            ("/dashboard/account/password", self.lib_headers),
            ("/dashboard/presets", self.draft_lib_headers),
        ):
            resp = self.client.request("GET", path, headers=hdrs)
            self.assertEqual(resp.status_code, 200, path)
            self.assertEqual(resp.headers.get("cache-control"), "no-store")
            self.assertIn(f"'sha256-{ANNOUNCEMENT_MODAL_SCRIPT_SHA256}'", resp.headers.get("content-security-policy", ""))
            self.assertNotIn('href="/dashboard/announcements"', resp.text)
            self.assertIn('class="workspace workspace--has-ann"', resp.text)
            self.assertIn('id="dashboard-ann-btn"', resp.text)
            self.assertIn('id="dashboard-ann-dot" hidden', resp.text)

        # Admin keeps sidebar 公告板 page and has no librarian top-right modal trigger
        admin_resp = self.client.request("GET", "/dashboard/announcements", headers=self.admin_headers)
        self.assertEqual(admin_resp.status_code, 200)
        self.assertIn('href="/dashboard/announcements" aria-current="page"', admin_resp.text)
        self.assertIn("/dashboard/admin/announcements/create", admin_resp.text)
        self.assertIn("发布新公告", admin_resp.text)
        self.assertNotIn('id="dashboard-ann-btn"', admin_resp.text)
        self.assertNotIn('class="workspace workspace--has-ann"', admin_resp.text)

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
        for suffix, payload in (
            (f"/dashboard/admin/announcements/{aid}/edit", {"title": "改", "content": "改", "submit_action": "resend"}),
            (f"/dashboard/admin/announcements/{aid}/pin", {"is_pinned": "1"}),
            (f"/dashboard/admin/announcements/{aid}/delete", {"confirm": "yes"}),
        ):
            self.assertEqual(
                self._post_form(suffix, payload, auth_headers=self.lib_headers).status_code,
                403,
            )

    def test_admin_can_manage_announcements_beyond_first_page(self) -> None:
        oldest = self.store.create_announcement(
            title="最早的测试公告", content="分页回归", author_username="admin", now_epoch=1,
        )
        aid = oldest["announcement_id"]
        for index in range(200):
            self.store.create_announcement(
                title=f"置顶测试公告 {index + 1}", content="分页回归",
                author_username="admin", is_pinned=True, now_epoch=index + 2,
            )

        board = "/dashboard/announcements"
        action_path = f"/dashboard/admin/announcements/{aid}"

        def get(target: str) -> str:
            response = self.client.request("GET", target, headers=self.admin_headers)
            self.assertEqual(response.status_code, 200)
            return response.text

        def submit(doc: str, action: str, **fields: str) -> str:
            form = re.search(rf'<form\b[^>]*action="({action_path}/{action})"[^>]*>(.*?)</form>', doc)
            self.assertIsNotNone(form, action)
            path, body = form.groups()
            hidden = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', body))
            response = self._post_form(path, {**hidden, **fields}, auth_headers=self.admin_headers)
            self.assertEqual(response.status_code, 303)
            return response.headers["location"]

        first = get(board)
        second_url = f"{board}?page=2"
        self.assertIn(f'href="{second_url}">下一页</a>', first)
        self.assertNotIn(f'id="announcement-{aid}"', first)
        self.assertNotIn("公告分页", get(f"{board}?filter=pinned&page=2"))
        self.assertIn(f'href="{second_url}">下一页</a>', get(f"{board}?page=-4"))

        second = get(second_url)
        self.assertIn("第 2 / 2 页", second)
        self.assertIn(f'href="{board}?page=1">上一页</a>', second)
        self.assertIn("最早的测试公告", second)
        self.assertIn("最早的测试公告", get(f"{board}?page=999999999999999999999999999"))

        invalid_url = submit(second, "edit", title="", content="分页回归", submit_action="save")
        invalid = get(invalid_url)
        self.assertIn("第 2 / 2 页", invalid)
        self.assertRegex(invalid, rf'<dialog\b[^>]*id="announcement-edit-{aid}"[^>]* data-auto-open>')
        saved = get(submit(invalid, "edit", title="已修改的测试公告", content="分页回归", submit_action="save"))
        self.assertIn("已修改的测试公告", saved)
        self.assertIn("第 2 / 2 页", saved)

        pinned = get(submit(saved, "pin"))
        self.assertIn("第 2 / 2 页", pinned)
        self.assertNotIn("已修改的测试公告", pinned)
        pinned_first = get(f"{board}?filter=pinned")
        self.assertIn("已修改的测试公告", pinned_first)
        self.assertIn(f'href="{board}?filter=pinned&amp;page=2">下一页</a>', pinned_first)
        self.assertIn("置顶测试公告 1", get(f"{board}?filter=pinned&page=2"))

        get(submit(pinned_first, "pin"))
        remaining = get(submit(get(second_url), "delete"))
        self.assertNotIn("公告分页", remaining)
        self.assertNotIn("已修改的测试公告", remaining)
        self.assertIn("置顶测试公告 200", remaining)
        self.assertIsNone(self.store.get_announcement(aid))

    def test_login_cookie_auto_opens_modal_once_for_librarian_only(self) -> None:
        # 1. Librarian login with 0 announcements sets cookie, landing page clears it with data-auto-open="0"
        login_empty = self._post_form(
            "/dashboard/login",
            {"username": "lib_alice", "password": "alice-password"},
        )
        self.assertEqual(login_empty.status_code, 303)
        self.assertEqual(login_empty.headers.get("location"), "/dashboard/librarian")
        cookies = _extract_cookie_pairs(login_empty.set_cookies)
        self.assertIn("library_dashboard_session", cookies)
        self.assertEqual(cookies.get("library_dashboard_login_announce"), "1")

        cookie_header = (
            f"library_dashboard_session={cookies['library_dashboard_session']}; "
            "library_dashboard_login_announce=1"
        )
        first_empty = self.client.request(
            "GET",
            "/dashboard/librarian",
            headers={"Cookie": cookie_header},
        )
        self.assertEqual(first_empty.status_code, 200)
        self.assertIn('data-auto-open="0"', first_empty.text)
        self.assertTrue(
            any("library_dashboard_login_announce=" in c and "max-age=0" in c.lower() for c in first_empty.set_cookies)
        )

        # 2. Publish an announcement -> fresh librarian login triggers data-auto-open="1" and clears cookie
        self.store.create_announcement(
            title="值班规范更新",
            content="请各位值班馆员按新排班表到岗。",
            is_pinned=True,
            author_username="admin",
            author_display_name="超级管理员",
        )
        login_with_ann = self._post_form(
            "/dashboard/login",
            {"username": "lib_alice", "password": "alice-password"},
        )
        self.assertEqual(login_with_ann.status_code, 303)
        cookies2 = _extract_cookie_pairs(login_with_ann.set_cookies)
        self.assertEqual(cookies2.get("library_dashboard_login_announce"), "1")
        cookie_header2 = (
            f"library_dashboard_session={cookies2['library_dashboard_session']}; "
            "library_dashboard_login_announce=1"
        )
        landing = self.client.request(
            "GET",
            "/dashboard/librarian",
            headers={"Cookie": cookie_header2},
        )
        self.assertEqual(landing.status_code, 200)
        self.assertIn('data-auto-open="1"', landing.text)
        self.assertIn('data-unread="1"', landing.text)
        self.assertIn('id="dashboard-ann-dot" aria-hidden="true"', landing.text)
        self.assertTrue(
            any("library_dashboard_login_announce=" in c and "max-age=0" in c.lower() for c in landing.set_cookies)
        )

        # Refresh without the one-shot cookie does not re-auto-open
        refresh = self.client.request(
            "GET",
            "/dashboard/librarian",
            headers={"Cookie": f"library_dashboard_session={cookies2['library_dashboard_session']}"},
        )
        self.assertEqual(refresh.status_code, 200)
        self.assertIn('data-auto-open="0"', refresh.text)

        # Query ?announcements=open forces data-auto-open="1"
        via_query = self.client.request(
            "GET",
            "/dashboard/librarian?announcements=open",
            headers={"Cookie": f"library_dashboard_session={cookies2['library_dashboard_session']}"},
        )
        self.assertEqual(via_query.status_code, 200)
        self.assertIn('data-auto-open="1"', via_query.text)

        # 3. Admin login does NOT set login-announce cookie
        admin_login = self._post_form(
            "/dashboard/login",
            {"username": "admin", "password": "admin-password"},
        )
        self.assertEqual(admin_login.status_code, 303)
        admin_cookies = _extract_cookie_pairs(admin_login.set_cookies)
        self.assertNotIn("library_dashboard_login_announce", admin_cookies)

    def test_cached_basic_auth_cannot_switch_the_workbench_session_during_fetch(self) -> None:
        item = self.store.create_announcement(title="值班公告", content="正文", author_username="admin")
        seq = item["publish_seq"]
        self.store.mark_displayed_announcements_read("admin", [seq])
        login = self._post_form("/dashboard/login", {"username": "lib_alice", "password": "alice-password"})
        token = _extract_cookie_pairs(login.set_cookies)["library_dashboard_session"]
        session = {"Cookie": f"library_dashboard_session={token}"}
        page = self.client.request("GET", "/dashboard/librarian", headers=session)
        self.assertIn('data-unread="1"', page.text)
        scope = re.search(r'data-notification-scope="([^"]+)"', page.text)[1]
        mixed = {**session, **self.admin_headers, "X-Dashboard-Notification-Scope": scope}
        poll = self.client.request("GET", "/dashboard/notifications/poll", headers=mixed)
        self.assertEqual(poll.status_code, 200)
        self.assertEqual(json.loads(poll.text)["announcement_unread_count"], 1)
        feed = self.client.request("GET", "/dashboard/announcements/feed", headers=mixed)
        self.assertTrue(json.loads(feed.text)["items"][0]["is_unread"])
        receipt = self._post_form("/dashboard/announcements/read", {"publish_seqs": str(seq)}, auth_headers=mixed)
        self.assertEqual(receipt.status_code, 200)
        refreshed = self.client.request("GET", "/dashboard/librarian", headers=session)
        self.assertIn('data-unread="0"', refreshed.text)
        self.assertIn('id="dashboard-ann-dot" hidden', refreshed.text)
        self.assertEqual(self.client.request("GET", "/dashboard/admin", headers=mixed).status_code, 403)

        self._post_form("/dashboard/logout", {}, auth_headers=session)
        stale = self.client.request("GET", "/dashboard/announcements/feed", headers=mixed)
        self.assertEqual(stale.status_code, 401)
        self.assertNotIn("www-authenticate", stale.headers)
        basic = self.client.request("GET", "/dashboard/announcements/feed", headers=self.admin_headers)
        self.assertEqual(basic.status_code, 200)
        self.assertFalse(json.loads(basic.text)["items"][0]["is_unread"])

    def test_librarian_feed_mark_read_red_dot_and_resend_retriggers_unread(self) -> None:
        # Unauth rejected
        self.assertEqual(self.client.request("GET", "/dashboard/announcements/feed").status_code, 401)
        self.assertEqual(
            self._post_form("/dashboard/announcements/read", {"up_to_seq": "1"}).status_code,
            401,
        )

        # Create normal + pinned announcements
        self._post_form(
            "/dashboard/admin/announcements/create",
            {"title": "常规排班通知", "content": "周末提前十分钟到岗。"},
            auth_headers=self.admin_headers,
        )
        self._post_form(
            "/dashboard/admin/announcements/create",
            {"title": "系统维护置顶通知", "content": "今日 14:00 维护 20 分钟。", "is_pinned": "1"},
            auth_headers=self.admin_headers,
        )

        # Workbench has red dot (2 unread) and NO old inline pinned strip
        wb = self.client.request("GET", "/dashboard/librarian", headers=self.lib_headers)
        self.assertEqual(wb.status_code, 200)
        self.assertIn('data-unread="2"', wb.text)
        self.assertIn('id="dashboard-ann-dot" aria-hidden="true"', wb.text)
        self.assertNotIn('id="pinned-announcements"', wb.text)
        self.assertNotIn('<section class="pinned-board-strip"', wb.text)
        visible = _extract_visible_text(wb.text)
        for jargon in ("OpenID", "UTF-8", "SQLite", "Markdown", "CSV", "preset_id"):
            self.assertNotIn(jargon, visible)

        # Feed returns pinned-first + date-descending items with is_unread=True
        feed = self.client.request("GET", "/dashboard/announcements/feed", headers=self.lib_headers)
        self.assertEqual(feed.status_code, 200)
        self.assertEqual(feed.headers.get("cache-control"), "no-store")
        feed_data = json.loads(feed.text)
        self.assertEqual(feed_data["total"], 2)
        self.assertEqual(feed_data["pinned"], 1)
        self.assertEqual(feed_data["unread_count"], 2)
        self.assertEqual(feed_data["latest_seq"], 2)
        self.assertEqual([it["title"] for it in feed_data["items"]], ["系统维护置顶通知", "常规排班通知"])
        self.assertTrue(all(it["is_unread"] for it in feed_data["items"]))

        # CSRF & validation on POST /dashboard/announcements/read
        self.assertEqual(
            self._post_form(
                "/dashboard/announcements/read",
                {"up_to_seq": "2"},
                auth_headers=self.lib_headers,
                origin="https://evil.example",
            ).status_code,
            403,
        )
        self.assertEqual(
            self._post_form(
                "/dashboard/announcements/read",
                {"up_to_seq": "-1"},
                auth_headers=self.lib_headers,
            ).status_code,
            400,
        )

        # Mark read (future seq 999 is safely clamped to latest_seq=2)
        read_resp = self._post_form(
            "/dashboard/announcements/read",
            {"up_to_seq": "999"},
            auth_headers=self.lib_headers,
        )
        self.assertEqual(read_resp.status_code, 200)
        read_data = json.loads(read_resp.text)
        self.assertTrue(read_data["ok"])
        self.assertEqual(read_data["last_read_seq"], 2)
        self.assertEqual(read_data["unread_count"], 0)

        # Workbench red dot is now hidden
        wb_read = self.client.request("GET", "/dashboard/librarian", headers=self.lib_headers)
        self.assertIn('data-unread="0"', wb_read.text)
        self.assertIn('id="dashboard-ann-dot" hidden', wb_read.text)

        # Quiet save does NOT re-light red dot
        self._post_form(
            "/dashboard/admin/announcements/1/edit",
            {"title": "常规排班通知（错别字修正）", "content": "周末提前十分钟到岗！", "submit_action": "save"},
            auth_headers=self.admin_headers,
        )
        poll_quiet = json.loads(
            self.client.request("GET", "/dashboard/notifications/poll?after_announcement_seq=2", headers=self.lib_headers).text
        )
        self.assertEqual(poll_quiet["announcement_unread_count"], 0)
        self.assertEqual(poll_quiet["announcement_items"], [])

        # Edit & resend re-lights red dot and delivers unread item!
        self._post_form(
            "/dashboard/admin/announcements/1/edit",
            {"title": "常规排班通知（时间调整）", "content": "调整为 08:30 到岗。", "submit_action": "resend"},
            auth_headers=self.admin2_headers,
        )
        poll_resend = json.loads(
            self.client.request("GET", "/dashboard/notifications/poll?after_announcement_seq=2", headers=self.lib_headers).text
        )
        self.assertEqual(poll_resend["announcement_latest_seq"], 3)
        self.assertEqual(poll_resend["announcement_unread_count"], 1)
        self.assertEqual(poll_resend["announcement_total_count"], 2)
        self.assertEqual(len(poll_resend["announcement_items"]), 1)
        self.assertTrue(poll_resend["announcement_items"][0]["is_resent"])
        self.assertEqual(poll_resend["announcement_items"][0]["sender_name"], "王主任")

        wb_re_unread = self.client.request("GET", "/dashboard/librarian", headers=self.lib_headers)
        self.assertIn('data-unread="1"', wb_re_unread.text)
        self.assertIn('id="dashboard-ann-dot" aria-hidden="true"', wb_re_unread.text)

    def test_librarian_announcement_feed_paginates_and_confirms_only_displayed_versions(self) -> None:
        for index in range(100):
            self.store.create_announcement(
                title=f"置顶公告 {index + 1}",
                content="分页回归",
                is_pinned=True,
                author_username="admin",
            )
        omitted = self.store.create_announcement(
            title="未展示的普通公告",
            content="应继续未读",
            author_username="admin",
        )

        first_resp = self.client.request(
            "GET", "/dashboard/announcements/feed", headers=self.lib_headers,
        )
        self.assertEqual(first_resp.status_code, 200)
        first = json.loads(first_resp.text)
        self.assertEqual(len(first["items"]), 100)
        self.assertTrue(all(item["is_pinned"] for item in first["items"]))
        self.assertEqual({item["publish_seq"] for item in first["items"]}, set(range(1, 101)))
        self.assertEqual(first["unread_count"], 101)
        self.assertEqual(first["snapshot_seq"], 101)
        self.assertIsNotNone(first["next_cursor"])

        concurrent = self.store.create_announcement(
            title="弹窗期间的新公告",
            content="不能被旧页回执确认",
            author_username="admin",
        )
        first_receipt = self._post_form(
            "/dashboard/announcements/read",
            {"publish_seqs": ",".join(str(item["publish_seq"]) for item in first["items"])},
            auth_headers=self.lib_headers,
        )
        self.assertEqual(first_receipt.status_code, 200)
        self.assertEqual(json.loads(first_receipt.text)["unread_count"], 2)

        second_resp = self.client.request(
            "GET",
            "/dashboard/announcements/feed?" + urlencode({"cursor": first["next_cursor"]}),
            headers=self.lib_headers,
        )
        self.assertEqual(second_resp.status_code, 200)
        second = json.loads(second_resp.text)
        self.assertEqual([item["announcement_id"] for item in second["items"]], [omitted["announcement_id"]])
        self.assertEqual(second["snapshot_seq"], 101)
        self.assertEqual(second["unread_count"], 2)

        second_receipt = self._post_form(
            "/dashboard/announcements/read",
            {"publish_seqs": str(second["items"][0]["publish_seq"])},
            auth_headers=self.lib_headers,
        )
        self.assertEqual(second_receipt.status_code, 200)
        self.assertEqual(json.loads(second_receipt.text)["unread_count"], 1)
        self.assertEqual(self.store.get_announcement_unread_status("lib_alice")["last_read_seq"], 101)

        refreshed = json.loads(
            self.client.request(
                "GET", "/dashboard/announcements/feed", headers=self.lib_headers,
            ).text
        )
        newest_page = json.loads(
            self.client.request(
                "GET",
                "/dashboard/announcements/feed?" + urlencode({"cursor": refreshed["next_cursor"]}),
                headers=self.lib_headers,
            ).text
        )
        self.assertEqual(
            [item["publish_seq"] for item in newest_page["items"]],
            [concurrent["publish_seq"], omitted["publish_seq"]],
        )
        self._post_form(
            "/dashboard/announcements/read",
            {"publish_seqs": ",".join(str(item["publish_seq"]) for item in newest_page["items"])},
            auth_headers=self.lib_headers,
        )
        self.assertEqual(self.store.get_announcement_unread_status("lib_alice")["unread_count"], 0)
        refreshed_page = self.client.request("GET", "/dashboard/librarian", headers=self.lib_headers)
        self.assertIn('id="dashboard-ann-dot" hidden', refreshed_page.text)
        poll = json.loads(self.client.request(
            "GET", "/dashboard/notifications/poll?after_announcement_seq=0", headers=self.lib_headers,
        ).text)
        self.assertEqual(poll["announcement_unread_count"], 0)
        self.assertEqual(poll["announcement_items"], [])

        self.assertEqual(
            self.client.request(
                "GET", "/dashboard/announcements/feed?cursor=invalid", headers=self.lib_headers,
            ).status_code,
            400,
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

    def test_admin_full_lifecycle_publish_pin_edit_resend_save_delete_and_audit(self) -> None:
        r1 = self._post_form(
            "/dashboard/admin/announcements/create",
            {"title": "周末排班提醒", "content": "请各位值班馆员提前十分钟到岗。"},
            auth_headers=self.admin_headers,
        )
        self.assertEqual(r1.status_code, 303)
        self.assertEqual(r1.headers.get("location"), "/dashboard/announcements?result=created#announcement-1")

        r2 = self._post_form(
            "/dashboard/admin/announcements/create",
            {"title": "借阅系统维护通知", "content": "今日 14:00–14:20 维护。", "is_pinned": "1"},
            auth_headers=self.admin_headers,
        )
        self.assertEqual(r2.status_code, 303)

        pinned_page = self.client.request(
            "GET",
            "/dashboard/announcements?filter=pinned",
            headers=self.admin_headers,
        )
        self.assertEqual(pinned_page.status_code, 200)
        self.assertIn("借阅系统维护通知", pinned_page.text)
        self.assertNotIn("周末排班提醒", pinned_page.text)

        r_resend = self._post_form(
            "/dashboard/admin/announcements/1/edit",
            {
                "title": "周末排班提醒（更新）",
                "content": "值班时间调整为 08:30 开始。",
                "is_pinned": "1",
                "submit_action": "resend",
                "filter": "all",
            },
            auth_headers=self.admin2_headers,
        )
        self.assertEqual(r_resend.status_code, 303)
        self.assertEqual(r_resend.headers.get("location"), "/dashboard/announcements?result=resent#announcement-1")

        board = self.client.request("GET", "/dashboard/announcements", headers=self.admin_headers)
        self.assertIn("已修订重发 · 第 2 次发送", board.text)
        self.assertLess(board.text.index("announcement-1"), board.text.index("announcement-2"))

        r_save = self._post_form(
            "/dashboard/admin/announcements/1/edit",
            {
                "title": "周末排班提醒（修订）",
                "content": "值班时间调整为 08:30 开始，提前五分钟到岗。",
                "is_pinned": "1",
                "submit_action": "save",
                "filter": "pinned",
            },
            auth_headers=self.admin2_headers,
        )
        self.assertEqual(r_save.status_code, 303)
        self.assertEqual(r_save.headers.get("location"), "/dashboard/announcements?filter=pinned&result=saved#announcement-1")

        r_unpin = self._post_form(
            "/dashboard/admin/announcements/2/pin",
            {"is_pinned": "0", "filter": "all"},
            auth_headers=self.admin_headers,
        )
        self.assertEqual(r_unpin.status_code, 303)

        r_del_bad = self._post_form(
            "/dashboard/admin/announcements/2/delete",
            {"confirm": "no", "filter": "all"},
            auth_headers=self.admin_headers,
        )
        self.assertIn("result=invalid", r_del_bad.headers.get("location", ""))

        r_del_ok = self._post_form(
            "/dashboard/admin/announcements/2/delete",
            {"confirm": "yes", "filter": "all"},
            auth_headers=self.admin_headers,
        )
        self.assertEqual(r_del_ok.headers.get("location"), "/dashboard/announcements?result=deleted")

        logs = self.store.query_system_logs(component="dashboard", limit=20)["items"]
        events = [item.event for item in logs]
        for expected in (
            "announcement.created",
            "announcement.resent",
            "announcement.updated",
            "announcement.unpinned",
            "announcement.deleted",
        ):
            self.assertIn(expected, events)

    def test_validation_and_poll_cursor_guards(self) -> None:
        bad_create = self._post_form(
            "/dashboard/admin/announcements/create",
            {"title": "   ", "content": "正文"},
            auth_headers=self.admin_headers,
        )
        self.assertIn("result=invalid", bad_create.headers.get("location", ""))
        retry = self.client.request("GET", bad_create.headers["location"], headers=self.admin_headers)
        self.assertRegex(retry.text, r'<dialog [^>]*id="announcement-create"[^>]*data-auto-open')

        for bad in (
            "/dashboard/notifications/poll?after_announcement_seq=-1",
            "/dashboard/notifications/poll?after_announcement_seq=abc",
            "/dashboard/notifications/poll?after_announcement_seq=0&after_announcement_seq=1",
        ):
            self.assertEqual(self.client.request("GET", bad, headers=self.lib_headers).status_code, 400)

    def test_announcement_status_endpoint_and_poll_latest_meta_for_all_librarians(self) -> None:
        # Publish two announcements as admin
        r1 = self._post_form(
            "/dashboard/admin/announcements/create",
            {"title": "旧公告", "content": "旧内容"},
            auth_headers=self.admin_headers,
        )
        self.assertEqual(r1.status_code, 303)
        r2 = self._post_form(
            "/dashboard/admin/announcements/create",
            {"title": "最新应急通知", "content": "立即生效"},
            auth_headers=self.admin_headers,
        )
        self.assertEqual(r2.status_code, 303)

        # Librarian WITHOUT PERM_VIEW_WORKBENCH cannot hit /dashboard/notifications/poll (403)
        # but CAN poll lightweight /dashboard/announcements/status (200) for automatic detection!
        self.assertEqual(
            self.client.request("GET", "/dashboard/notifications/poll", headers=self.draft_lib_headers).status_code,
            403,
        )
        status_resp = self.client.request(
            "GET",
            "/dashboard/announcements/status",
            headers=self.draft_lib_headers,
        )
        self.assertEqual(status_resp.status_code, 200)
        status_data = json.loads(status_resp.text)
        self.assertEqual(status_data["unread_count"], 2)
        self.assertEqual(status_data["total"], 2)
        self.assertEqual(status_data["latest_seq"], 2)
        self.assertEqual(status_data["latest_title"], "最新应急通知")
        self.assertEqual(status_data["latest_id"], 2)

        # Even when /dashboard/notifications/poll has cursor already at latest_seq=2 (items=[]),
        # unread latest_title and latest_id are still returned so other tabs show the title preview.
        poll_resp = self.client.request(
            "GET",
            "/dashboard/notifications/poll?after_announcement_seq=2",
            headers=self.lib_headers,
        )
        self.assertEqual(poll_resp.status_code, 200)
        poll_data = json.loads(poll_resp.text)
        self.assertEqual(poll_data["announcement_items"], [])
        self.assertEqual(poll_data["announcement_unread_count"], 2)
        self.assertEqual(poll_data["announcement_latest_title"], "最新应急通知")
        self.assertEqual(poll_data["announcement_latest_id"], 2)

        # Unauthenticated status check returns 401
        self.assertEqual(
            self.client.request("GET", "/dashboard/announcements/status").status_code,
            401,
        )

        # /dashboard/presets renders data-status-url on #dashboard-ann-btn for lib_draft
        presets_page = self.client.request("GET", "/dashboard/presets", headers=self.draft_lib_headers)
        self.assertEqual(presets_page.status_code, 200)
        self.assertIn('data-status-url="/dashboard/announcements/status"', presets_page.text)

    def test_create_and_edit_accept_max_length_multibyte_announcements(self) -> None:
        zh_title = "公" * ANNOUNCEMENT_TITLE_MAX_LEN
        zh_content = "告" * ANNOUNCEMENT_CONTENT_MAX_LEN
        create_fields = {"title": zh_title, "content": zh_content, "is_pinned": "1"}
        self.assertGreater(len(urlencode(create_fields).encode("utf-8")), 32768)

        create_resp = self._post_form(
            "/dashboard/admin/announcements/create",
            create_fields,
            auth_headers=self.admin_headers,
        )
        self.assertEqual(create_resp.status_code, 303)
        self.assertEqual(
            create_resp.headers.get("location"),
            "/dashboard/announcements?result=created#announcement-1",
        )
        items = self.store.list_announcements()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], zh_title)
        self.assertEqual(items[0]["content"], zh_content)

        zh_title_updated = "通" * ANNOUNCEMENT_TITLE_MAX_LEN
        zh_content_updated = "知" * ANNOUNCEMENT_CONTENT_MAX_LEN
        edit_zh_fields = {
            "title": zh_title_updated,
            "content": zh_content_updated,
            "is_pinned": "1",
            "submit_action": "resend",
            "filter": "all",
        }
        self.assertGreater(len(urlencode(edit_zh_fields).encode("utf-8")), 32768)

        edit_zh_resp = self._post_form(
            "/dashboard/admin/announcements/1/edit",
            edit_zh_fields,
            auth_headers=self.admin_headers,
        )
        self.assertEqual(edit_zh_resp.status_code, 303)
        self.assertEqual(
            edit_zh_resp.headers.get("location"),
            "/dashboard/announcements?result=resent#announcement-1",
        )
        items = self.store.list_announcements()
        self.assertEqual(items[0]["title"], zh_title_updated)
        self.assertEqual(items[0]["content"], zh_content_updated)

        emoji_title = "📢" * ANNOUNCEMENT_TITLE_MAX_LEN
        emoji_content = "📌" * ANNOUNCEMENT_CONTENT_MAX_LEN
        edit_emoji_fields = {
            "title": emoji_title,
            "content": emoji_content,
            "is_pinned": "1",
            "submit_action": "save",
            "filter": "pinned",
        }
        self.assertGreater(len(urlencode(edit_emoji_fields).encode("utf-8")), 49000)

        edit_emoji_resp = self._post_form(
            "/dashboard/admin/announcements/1/edit",
            edit_emoji_fields,
            auth_headers=self.admin_headers,
        )
        self.assertEqual(edit_emoji_resp.status_code, 303)
        self.assertEqual(
            edit_emoji_resp.headers.get("location"),
            "/dashboard/announcements?filter=pinned&result=saved#announcement-1",
        )
        items = self.store.list_announcements()
        self.assertEqual(items[0]["title"], emoji_title)
        self.assertEqual(items[0]["content"], emoji_content)

        oversized_fields = {"title": "超限公告", "content": "x" * 70000}
        self.assertEqual(
            self._post_form(
                "/dashboard/admin/announcements/create",
                oversized_fields,
                auth_headers=self.admin_headers,
            ).status_code,
            400,
        )
        self.assertEqual(
            self._post_form(
                "/dashboard/admin/announcements/1/edit",
                {**oversized_fields, "submit_action": "save"},
                auth_headers=self.admin_headers,
            ).status_code,
            400,
        )


if __name__ == "__main__":
    unittest.main()
