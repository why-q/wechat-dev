"""End-to-end ASGI route, RBAC, CSRF, login auto-open, unread red-dot, and modal feed tests for Bulletin Board."""

from __future__ import annotations

import json
import re
import unittest
from urllib.parse import urlencode
from support_backend.dashboard_announcements import ANNOUNCEMENT_MODAL_SCRIPT_SHA256

if __package__:
    from tests._announcements_routes_fixtures import (
        _ASGIClient,
        _AnnouncementsRoutesTestsSupport,
        _extract_cookie_pairs,
        _extract_visible_text,
    )
else:
    from _announcements_routes_fixtures import (
        _ASGIClient,
        _AnnouncementsRoutesTestsSupport,
        _extract_cookie_pairs,
        _extract_visible_text,
    )

class AnnouncementsRoutesTests(_AnnouncementsRoutesTestsSupport):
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

if __name__ == "__main__":
    from test_announcements_routes_admin_mutations import AnnouncementsRoutesTestsAdminMutations as _AnnouncementsRoutesTestsAdminMutations
    unittest.main()
