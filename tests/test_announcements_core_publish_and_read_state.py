from __future__ import annotations

import unittest
from support_backend.filters import FilterDecision
from support_backend.notifications import build_announcement_target_url

if __package__:
    from tests._announcements_core_fixtures import (
        _AnnouncementsCoreStoreTestsSupport,
    )
else:
    from _announcements_core_fixtures import (
        _AnnouncementsCoreStoreTestsSupport,
    )

class AnnouncementsCoreStoreTestsPublishAndReadState(_AnnouncementsCoreStoreTestsSupport):
    def test_monotonic_publish_seq_survives_delete_clear_history_and_restore(self) -> None:
        a1 = self.store.create_announcement(title="公告一", content="正文一", author_username="admin")
        a2 = self.store.create_announcement(title="公告二", content="正文二", author_username="admin")
        self.assertEqual((a1["publish_seq"], a2["publish_seq"]), (1, 2))

        # Deleting latest announcement must NOT rewind publish_seq
        self.assertTrue(self.store.delete_announcement(a2["announcement_id"]))
        self.assertEqual(self.store.poll_announcement_notifications(after_seq=None)["latest_seq"], 2)
        a3 = self.store.create_announcement(title="公告三", content="正文三", author_username="admin")
        self.assertEqual(a3["publish_seq"], 3)

        # Seed operational history, take backup, clear history -> announcements survive
        self.store.ingest_event(
            {
                "to_user": "acct-1",
                "from_user": "reader-1",
                "msg_type": "text",
                "msg_id": "msg-ann-1",
                "content": "测试消息",
            },
            FilterDecision(category="question", reason="normal", normalized_text="测试消息"),
        )
        backup_path = self.root / "backup.sqlite"
        self.store.export_sqlite_backup(backup_path)

        self.store.clear_operational_history()
        self.assertEqual(self.store.count_announcements(), {"total": 2, "pinned": 0})
        self.assertEqual(self.store.poll_announcement_notifications(after_seq=None)["latest_seq"], 3)

        # Publish two more announcements after backup -> publish_seq reaches 5
        a4 = self.store.create_announcement(title="备份后公告四", content="正文四", author_username="admin")
        a5 = self.store.create_announcement(title="备份后公告五", content="正文五", author_username="admin")
        self.assertEqual((a4["publish_seq"], a5["publish_seq"]), (4, 5))

        # Restore with include_config=False -> announcements untouched
        self.store.restore_from_sqlite(backup_path, include_config=False)
        self.assertEqual(self.store.count_announcements(), {"total": 4, "pinned": 0})

        # Restore with include_config=True -> restores backup's 2 announcements, keeps publish_seq floor >= 5
        restored_counts = self.store.restore_from_sqlite(backup_path, include_config=True)
        self.assertEqual(restored_counts["announcements"], 2)
        self.assertEqual(self.store.count_announcements(), {"total": 2, "pinned": 0})
        self.assertEqual(self.store.poll_announcement_notifications(after_seq=None)["latest_seq"], 5)

        a6 = self.store.create_announcement(title="恢复后新公告", content="正文六", author_username="admin")
        self.assertEqual(a6["publish_seq"], 6)

    def test_poll_announcement_notifications_bootstrap_filter_pagination_and_resend(self) -> None:
        empty = self.store.poll_announcement_notifications(after_seq=None)
        self.assertEqual(
            empty,
            {
                "latest_seq": 0,
                "has_more": False,
                "items": [],
                "unread_count": 0,
                "total_count": 0,
                "latest_id": None,
                "latest_title": "",
            },
        )

        # Seed historical announcement before client connects
        hist = self.store.create_announcement(
            title="历史公告",
            content="连接前已发布",
            author_username="admin_a",
            author_display_name="张主任",
        )
        boot = self.store.poll_announcement_notifications(after_seq=None)
        self.assertEqual(
            boot,
            {
                "latest_seq": hist["publish_seq"],
                "has_more": False,
                "items": [],
                "unread_count": 0,
                "total_count": 1,
                "latest_id": None,
                "latest_title": "",
            },
        )
        cursor = boot["latest_seq"]

        # Publish 4 new announcements from two operators
        long_body = "系统将于今晚进行升级维护，" + ("请注意保存工作台内容。" * 20)
        self.clock.advance(60)
        n1 = self.store.create_announcement(
            title="系统维护置顶",
            content=long_body,
            is_pinned=True,
            author_username="admin_a",
            author_display_name="张主任",
        )
        self.clock.advance(60)
        n2 = self.store.create_announcement(
            title="自发公告",
            content="由 admin_b 发布",
            is_pinned=False,
            author_username="admin_b",
            author_display_name="李老师",
        )
        self.clock.advance(60)
        n3 = self.store.create_announcement(
            title="第三条公告",
            content="正文三",
            author_username="admin_a",
            author_display_name="张主任",
        )
        self.clock.advance(60)
        n4 = self.store.create_announcement(
            title="第四条公告",
            content="正文四",
            author_username="admin_c",
        )

        # Paginate 2 at a time (without operator exclusion)
        p1 = self.store.poll_announcement_notifications(after_seq=cursor, limit=2)
        self.assertTrue(p1["has_more"])
        self.assertEqual([it["announcement_id"] for it in p1["items"]], [n1["announcement_id"], n2["announcement_id"]])
        self.assertEqual(p1["latest_seq"], n2["publish_seq"])
        first = p1["items"][0]
        self.assertEqual(first["title"], "系统维护置顶")
        self.assertTrue(first["is_pinned"])
        self.assertEqual(first["send_count"], 1)
        self.assertFalse(first["is_resent"])
        self.assertEqual(first["sender_name"], "张主任")
        self.assertLessEqual(len(first["content_preview"]), 120)
        self.assertTrue(first["content_preview"].endswith("…"))
        self.assertEqual(first["target_url"], build_announcement_target_url(n1["announcement_id"]))

        p2 = self.store.poll_announcement_notifications(after_seq=p1["latest_seq"], limit=2)
        self.assertFalse(p2["has_more"])
        self.assertEqual([it["announcement_id"] for it in p2["items"]], [n3["announcement_id"], n4["announcement_id"]])
        self.assertEqual(p2["latest_seq"], n4["publish_seq"])
        self.assertEqual(p2["items"][1]["sender_name"], "admin_c")

        # Self-skip via exclude_operator still advances latest_seq
        excl = self.store.poll_announcement_notifications(after_seq=cursor, exclude_operator="admin_b")
        self.assertFalse(excl["has_more"])
        self.assertEqual(excl["latest_seq"], n4["publish_seq"])
        self.assertEqual(
            [it["announcement_id"] for it in excl["items"]],
            [n1["announcement_id"], n3["announcement_id"], n4["announcement_id"]],
        )

        # Silent edit does NOT re-appear; resend DOES re-appear with higher publish_seq & is_resent=True
        cur2 = p2["latest_seq"]
        self.clock.advance(60)
        self.store.update_announcement(
            n1["announcement_id"],
            title="静默改标题",
            content="不重发",
            is_pinned=True,
            operator_username="admin_a",
            resend=False,
        )
        self.assertEqual(self.store.poll_announcement_notifications(after_seq=cur2)["items"], [])

        self.clock.advance(60)
        resent = self.store.update_announcement(
            n1["announcement_id"],
            title="系统维护时间变更",
            content="改至明晚 23:00 进行",
            is_pinned=True,
            operator_username="admin_b",
            operator_display_name="李老师",
            resend=True,
        )
        assert resent is not None
        # Excluded for admin_b (last_sent_by), visible to admin_a
        self_poll = self.store.poll_announcement_notifications(after_seq=cur2, exclude_operator="admin_b")
        self.assertEqual(self_poll["items"], [])
        self.assertEqual(self_poll["latest_seq"], resent["publish_seq"])

        other_poll = self.store.poll_announcement_notifications(after_seq=cur2, exclude_operator="admin_a")
        self.assertEqual(len(other_poll["items"]), 1)
        item = other_poll["items"][0]
        self.assertEqual(item["announcement_id"], n1["announcement_id"])
        self.assertEqual(item["publish_seq"], resent["publish_seq"])
        self.assertTrue(item["is_resent"])
        self.assertEqual(item["send_count"], 2)
        self.assertEqual(item["sender_name"], "李老师")

    def test_per_user_read_tracking_clamping_resend_quiet_edit_pin_and_delete(self) -> None:
        self.assertEqual(self.store.get_announcement_read_seq(""), 0)
        self.assertEqual(self.store.get_announcement_read_seq("lib_a"), 0)
        with self.assertRaises(ValueError):
            self.store.mark_announcements_read("   ")

        a1 = self.store.create_announcement(
            title="公告一",
            content="正文一",
            is_pinned=False,
            author_username="admin",
            author_display_name="张主任",
        )
        self.clock.advance(60)
        a2 = self.store.create_announcement(
            title="置顶公告二",
            content="正文二",
            is_pinned=True,
            author_username="admin",
        )
        self.assertEqual((a1["publish_seq"], a2["publish_seq"]), (1, 2))

        # Before reading: both users see 2 unread
        self.assertEqual(
            self.store.get_announcement_unread_status("lib_a"),
            {"total": 2, "pinned": 1, "latest_seq": 2, "last_read_seq": 0, "unread_count": 2},
        )
        self.assertEqual(self.store.get_announcement_unread_status("lib_b")["unread_count"], 2)

        # Clamping: lib_a tries to mark up_to_seq=999 -> clamped to current latest_seq (2)
        self.assertEqual(self.store.mark_announcements_read("lib_a", up_to_seq=999), 2)
        self.assertEqual(self.store.get_announcement_read_seq("lib_a"), 2)
        self.assertEqual(self.store.get_announcement_unread_status("lib_a")["unread_count"], 0)
        # Re-marking with a lower seq must not rewind lib_a's cursor
        self.assertEqual(self.store.mark_announcements_read("lib_a", up_to_seq=1), 2)
        # Independent per-user state: lib_b still sees 2 unread
        self.assertEqual(self.store.get_announcement_unread_status("lib_b")["unread_count"], 2)

        # Next announcement gets seq=3 -> lib_a sees 1 unread (proving 999 was clamped!)
        self.clock.advance(60)
        a3 = self.store.create_announcement(
            title="新公告三",
            content="正文三",
            author_username="admin",
            author_display_name="张主任",
        )
        self.assertEqual(a3["publish_seq"], 3)
        self.assertEqual(self.store.get_announcement_unread_status("lib_a")["unread_count"], 1)
        self.assertEqual(self.store.get_announcement_unread_status("lib_b")["unread_count"], 3)

        # Deleting unread announcement a3 drops lib_a unread back to 0 (and lib_b to 2)
        self.assertTrue(self.store.delete_announcement(a3["announcement_id"]))
        self.assertEqual(self.store.get_announcement_unread_status("lib_a")["unread_count"], 0)
        self.assertEqual(self.store.get_announcement_unread_status("lib_b")["unread_count"], 2)

        # Quiet save (resend=False) and pin/unpin do NOT re-trigger unread for lib_a
        self.clock.advance(60)
        self.store.update_announcement(
            a1["announcement_id"],
            title="公告一（静默修正）",
            content="静默修订正文",
            is_pinned=False,
            operator_username="admin",
            resend=False,
        )
        self.store.set_announcement_pinned(a1["announcement_id"], is_pinned=True)
        self.store.set_announcement_pinned(a1["announcement_id"], is_pinned=False)
        self.assertEqual(self.store.get_announcement_unread_status("lib_a")["unread_count"], 0)

        # Edit & resend (resend=True) allocates publish_seq=4 -> re-triggers unread for lib_a!
        self.clock.advance(60)
        resent = self.store.update_announcement(
            a1["announcement_id"],
            title="公告一（重发更新）",
            content="请全体馆员重新查看",
            is_pinned=False,
            operator_username="admin2",
            operator_display_name="李主任",
            resend=True,
        )
        assert resent is not None
        self.assertEqual(resent["publish_seq"], 4)
        self.assertEqual(self.store.get_announcement_unread_status("lib_a")["unread_count"], 1)

        # list_announcements_for_user: pinned first (a2), then published_at DESC (a1 resent)
        user_list = self.store.list_announcements_for_user("lib_a")
        self.assertEqual(user_list["total"], 2)
        self.assertEqual(user_list["pinned"], 1)
        self.assertEqual(user_list["latest_seq"], 4)
        self.assertEqual(user_list["last_read_seq"], 2)
        self.assertEqual(user_list["unread_count"], 1)
        self.assertEqual(
            [(it["announcement_id"], it["is_unread"], it["sender_name"]) for it in user_list["items"]],
            [
                (a2["announcement_id"], False, "admin"),
                (a1["announcement_id"], True, "李主任"),
            ],
        )

        # poll_announcement_notifications with reader_username returns accurate unread_count & total_count
        boot_a = self.store.poll_announcement_notifications(after_seq=None, reader_username="lib_a")
        self.assertEqual(boot_a["unread_count"], 1)
        self.assertEqual(boot_a["total_count"], 2)
        self.assertEqual(boot_a["items"], [])

        inc_a = self.store.poll_announcement_notifications(after_seq=2, reader_username="lib_a")
        self.assertEqual(inc_a["unread_count"], 1)
        self.assertEqual(inc_a["total_count"], 2)
        self.assertEqual([it["announcement_id"] for it in inc_a["items"]], [a1["announcement_id"]])

        inc_b = self.store.poll_announcement_notifications(after_seq=2, reader_username="lib_b")
        self.assertEqual(inc_b["unread_count"], 2)
        self.assertEqual(inc_b["total_count"], 2)

        # Backwards compatibility when reader_username omitted
        no_reader = self.store.poll_announcement_notifications(after_seq=2)
        self.assertEqual(no_reader["unread_count"], 0)
        self.assertEqual(no_reader["total_count"], 2)

        # Mark all read without explicit up_to_seq advances to latest_seq (4)
        self.assertEqual(self.store.mark_announcements_read("lib_a"), 4)
        self.assertEqual(
            self.store.poll_announcement_notifications(after_seq=4, reader_username="lib_a")["unread_count"],
            0,
        )

    def test_announcement_feed_paginates_exact_read_versions_without_losing_new_publishes(self) -> None:
        for index in range(100):
            self.store.create_announcement(
                title=f"置顶公告 {index + 1}",
                content="分页回归",
                is_pinned=True,
                author_username="admin",
            )
            self.clock.advance(1)
        omitted = self.store.create_announcement(
            title="较旧普通公告",
            content="应留在未读",
            author_username="admin",
        )

        first = self.store.list_announcements_for_user("lib_a", limit=100)
        self.assertEqual(len(first["items"]), 100)
        self.assertTrue(all(item["is_pinned"] for item in first["items"]))
        self.assertEqual({item["publish_seq"] for item in first["items"]}, set(range(1, 101)))
        self.assertIsNone(first["previous_cursor"])
        self.assertIsNotNone(first["next_cursor"])

        concurrent = self.store.create_announcement(
            title="并发新公告",
            content="不得被旧页确认",
            author_username="admin",
        )
        self.assertEqual(concurrent["publish_seq"], 102)
        first_receipt = self.store.mark_displayed_announcements_read(
            "lib_a", [item["publish_seq"] for item in first["items"]]
        )
        self.assertEqual(first_receipt["unread_count"], 2)
        self.assertEqual(first_receipt["last_read_seq"], 100)

        def parse_cursor(value: str) -> tuple[int, int, str, int, float, float, int]:
            revision, snapshot, direction, pin, pin_time, published, aid = value.split(":")
            return int(revision), int(snapshot), direction, int(pin), float(pin_time), float(published), int(aid)

        older = self.store.list_announcements_for_user(
            "lib_a", limit=100, cursor=parse_cursor(first["next_cursor"])
        )
        self.assertEqual([item["announcement_id"] for item in older["items"]], [omitted["announcement_id"]])
        self.assertEqual(older["snapshot_seq"], 101)
        self.assertEqual(older["unread_count"], 2)
        second_receipt = self.store.mark_displayed_announcements_read(
            "lib_a", [item["publish_seq"] for item in older["items"]]
        )
        self.assertEqual(second_receipt["last_read_seq"], 101)
        self.assertEqual(second_receipt["unread_count"], 1)

        refreshed = self.store.list_announcements_for_user("lib_a", limit=100)
        self.assertEqual(refreshed["snapshot_seq"], 102)
        newest_page = self.store.list_announcements_for_user(
            "lib_a", limit=100, cursor=parse_cursor(refreshed["next_cursor"])
        )
        self.assertEqual(
            [item["publish_seq"] for item in newest_page["items"]],
            [102, 101],
        )
        self.assertEqual(
            [item["is_unread"] for item in newest_page["items"]],
            [True, False],
        )
        final_receipt = self.store.mark_displayed_announcements_read(
            "lib_a", [item["publish_seq"] for item in newest_page["items"]]
        )
        self.assertEqual(final_receipt["unread_count"], 0)
        self.assertEqual(final_receipt["last_read_seq"], 102)
        self.assertEqual(self.store.get_announcement_unread_status("lib_b")["unread_count"], 102)

        stale_cursor = parse_cursor(refreshed["next_cursor"])
        self.store.set_announcement_pinned(concurrent["announcement_id"], is_pinned=True)
        with self.assertRaisesRegex(ValueError, "announcement order changed"):
            self.store.list_announcements_for_user("lib_a", limit=100, cursor=stale_cursor)

    def test_restore_preserves_pinned_read_ahead_of_unread_announcement(self) -> None:
        self.store.create_announcement(title="未读公告", content="普通公告", author_username="admin")
        pinned = self.store.create_announcement(
            title="已读公告", content="置顶公告", author_username="admin", is_pinned=True,
        )
        self.store.mark_displayed_announcements_read("lib", [pinned["publish_seq"]])
        backup = self.root / "pinned.sqlite"
        self.store.export_sqlite_backup(backup)
        self.store.mark_announcements_read("lib", up_to_seq=pinned["publish_seq"])
        self.store.restore_from_sqlite(backup, include_config=True)
        feed = self.store.list_announcements_for_user("lib")
        self.assertEqual([(a["title"], a["is_unread"]) for a in feed["items"]],
                         [("已读公告", False), ("未读公告", True)])
        poll = self.store.poll_announcement_notifications(after_seq=0, reader_username="lib", limit=1)
        self.assertEqual([item["title"] for item in poll["items"]], ["未读公告"])
        self.assertFalse(poll["has_more"])

    def test_announcement_reads_survives_clear_history_and_restores_with_config(self) -> None:
        a1 = self.store.create_announcement(title="保留公告一", content="正文一", author_username="admin")
        a2 = self.store.create_announcement(title="保留公告二", content="正文二", author_username="admin")
        a3 = self.store.create_announcement(title="保留公告三", content="正文三", author_username="admin")
        self.assertEqual(self.store.mark_announcements_read("lib_keep", up_to_seq=a1["publish_seq"]), 1)
        partial = self.store.mark_displayed_announcements_read("lib_keep", [a3["publish_seq"]])
        self.assertEqual(partial["last_read_seq"], 1)
        self.assertEqual(partial["unread_count"], 1)
        self.assertEqual(self.store.mark_announcements_read("lib_all", up_to_seq=a3["publish_seq"]), 3)

        self.store.ingest_event(
            {
                "to_user": "acct-1",
                "from_user": "reader-1",
                "msg_type": "text",
                "msg_id": "msg-reads-1",
                "content": "测试消息",
            },
            FilterDecision(category="question", reason="normal", normalized_text="测试消息"),
        )
        backup_path = self.root / "backup_reads.sqlite"
        self.store.export_sqlite_backup(backup_path)

        # clear_operational_history preserves announcement_reads
        self.store.clear_operational_history()
        self.assertEqual(self.store.get_announcement_read_seq("lib_keep"), 1)
        self.assertEqual(self.store.get_announcement_read_seq("lib_all"), 3)

        # Advance lib_keep to 2 and add another user after backup
        self.store.mark_announcements_read("lib_keep", up_to_seq=2)
        self.store.mark_announcements_read("lib_after", up_to_seq=2)

        # restore_from_sqlite(include_config=False) leaves announcement_reads untouched
        self.store.restore_from_sqlite(backup_path, include_config=False)
        self.assertEqual(self.store.get_announcement_read_seq("lib_keep"), 2)
        self.assertEqual(self.store.get_announcement_read_seq("lib_after"), 2)

        # restore_from_sqlite(include_config=True) restores announcement_reads from backup
        restored = self.store.restore_from_sqlite(backup_path, include_config=True)
        self.assertEqual(restored["announcement_reads"], 2)
        self.assertEqual(restored["announcement_version_reads"], 1)
        self.assertEqual(self.store.get_announcement_read_seq("lib_keep"), 1)
        self.assertEqual(self.store.get_announcement_read_seq("lib_all"), 3)
        self.assertEqual(self.store.get_announcement_read_seq("lib_after"), 0)
        self.assertEqual(self.store.get_announcement_unread_status("lib_keep")["unread_count"], 1)
        self.assertEqual(self.store.get_announcement_unread_status("lib_after")["unread_count"], 3)

if __name__ == "__main__":
    unittest.main()
