from __future__ import annotations

import json
import unittest
from urllib.parse import urlencode
from support_backend.dashboard_announcements import (
    ANNOUNCEMENT_CONTENT_MAX_LEN,
    ANNOUNCEMENT_TITLE_MAX_LEN,
)

if __package__:
    from tests._announcements_routes_fixtures import (
        _AnnouncementsRoutesTestsSupport,
    )
else:
    from _announcements_routes_fixtures import (
        _AnnouncementsRoutesTestsSupport,
    )

class AnnouncementsRoutesTestsAdminMutations(_AnnouncementsRoutesTestsSupport):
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
