from __future__ import annotations

import sqlite3
import unittest
from support_backend.filters import classify_message

if __package__:
    from tests._ignore_action_fixtures import (
        _IgnoreDashboardRouteTestsSupport,
    )
else:
    from _ignore_action_fixtures import (
        _IgnoreDashboardRouteTestsSupport,
    )

class IgnoreDashboardRouteTestsSessionIgnoreAndHistory(_IgnoreDashboardRouteTestsSupport):
    def test_session_restore_form_stays_stale_when_new_message_arrives(self) -> None:
        reader_id = "r_new_message_after_ignore"
        old = self._ingest_preview_text(reader_id, "ignored-message", "借阅系统没有显示借阅记录。")
        path = f"/dashboard/librarian/inbox/{old.seq}"
        self._submit_ignore(f"{path}/ignore", "inbox", "inbox-ignored",
                            **self._version_fields("inbox", self._get_action_form(f"{path}/ignore")))
        undo = self._version_fields("inbox", self._get_action_form(f"{path}/restore"))

        self.now += 1
        new = self._ingest_preview_text(reader_id, "new-after-ignore", "重新登录后还是看不到记录。")
        latest_path = f"/dashboard/librarian/inbox/{new.seq}"
        for anchor in (path, latest_path):
            with self.subTest(anchor=anchor):
                self._submit_ignore(f"{anchor}/restore", "inbox", "restore-stale", **undo)
                self.assertEqual(
                    {row["seq"]: row["ignored"] for row in self.store.list_librarian_inbox()},
                    {old.seq: True, new.seq: False},
                )

        # The session is only partly ignored, so the current control ignores both messages.
        page = self.client.request("GET", "/dashboard/librarian?view=inbox", headers=self.lib_headers)
        self.assertEqual(page.status_code, 200)
        self.assertNotIn(f'action="{path}/restore"', page.text)
        self.assertNotIn(f'action="{latest_path}/restore"', page.text)
        self._submit_ignore(f"{latest_path}/ignore", "inbox", "inbox-ignored",
                            **self._version_fields("inbox", self._get_action_form(f"{latest_path}/ignore")))
        self.assertEqual(
            {row["seq"]: row["ignored"] for row in self.store.list_librarian_inbox()},
            {old.seq: True, new.seq: True},
        )
        self._submit_ignore(f"{latest_path}/restore", "inbox", "inbox-restored",
                            **self._version_fields("inbox", self._get_action_form(f"{latest_path}/restore")))
        self.assertEqual(
            {row["seq"]: row["ignored"] for row in self.store.list_librarian_inbox()},
            {old.seq: False, new.seq: False},
        )

    def test_session_ignore_requires_confirmation_for_emergency_in_earlier_batch(self) -> None:
        reader_id = "r_emergency_in_earlier_batch"
        earlier = self._ingest_preview_text(reader_id, "earlier-emergency", "借阅系统没有显示借阅记录。")
        assert earlier.batch is not None
        # Force two separate batches, then attach distinct cases to the two messages.
        self.assertIsNotNone(self.store.flush_batch(earlier.batch.batch_id))
        self.now += 1
        latest = self._ingest_preview_text(reader_id, "latest-other-batch", "请问怎样在手机上续借？")
        assert latest.batch is not None
        self.assertNotEqual(earlier.batch.batch_id, latest.batch.batch_id)
        emergency = self.store.create_staff_case(
            account_id="gh_lib", reader_id=reader_id, summary="借阅系统没有显示借阅记录。",
            source_event_seq=earlier.seq, case_kind="emergency",
        )
        ordinary = self.store.create_staff_case(
            account_id="gh_lib", reader_id=reader_id, summary="请问怎样在手机上续借？",
            source_event_seq=latest.seq, case_kind="staff_todo",
        )

        def assert_state(ignored: bool) -> None:
            for case in (emergency, ordinary):
                self.assertEqual(self.store.get_staff_case_target(case.case_id)["status"], "ignored" if ignored else "open")
            self.assertEqual(
                {row["seq"]: row["ignored"] for row in self.store.list_librarian_inbox()},
                {earlier.seq: ignored, latest.seq: ignored},
            )

        path = f"/dashboard/librarian/inbox/{latest.seq}"
        form = self._get_action_form(f"{path}/ignore")
        self.assertIn('<input type="checkbox" name="confirm" value="yes" required>', form)
        version = self._version_fields("inbox", form)
        self._submit_ignore(f"{path}/ignore", "inbox", "invalid", **version)
        assert_state(False)
        self._submit_ignore(f"{path}/ignore", "inbox", "inbox-ignored", confirm="yes", **version)
        assert_state(True)
        undo = self._get_action_form(f"{path}/restore")
        self.assertNotIn('name="confirm"', undo)
        self._submit_ignore(f"{path}/restore", "inbox", "inbox-restored", **self._version_fields("inbox", undo))
        assert_state(False)

        # Access to the latest message is not enough if an earlier case changed departments.
        version = self._version_fields("inbox", self._get_action_form(f"{path}/ignore"))
        self.assertIsNotNone(self.store.transfer_staff_case(
            emergency.case_id, expected_department="circulation", target_department="technology", actor="librarian",
        ))
        page = self.client.request("GET", "/dashboard/librarian?view=inbox", headers=self.lib_headers)
        self.assertEqual(page.status_code, 200)
        self.assertNotIn(f'action="{path}/ignore"', page.text)
        self._submit_ignore(f"{path}/ignore", "inbox", "not-found", confirm="yes", **version)
        assert_state(False)

    def test_session_ignore_does_not_change_case_spanning_separate_sessions(self) -> None:
        reader_id = "r_spanning_case"
        old = self._ingest_preview_text(reader_id, "old-case-message", "借阅系统没有显示借阅记录。")
        assert old.batch is not None
        self.assertIsNotNone(self.store.flush_batch(old.batch.batch_id))
        self.now += 25 * 3600
        latest = self._ingest_preview_text(reader_id, "new-case-message", "重新登录后还是看不到记录。")
        path = f"/dashboard/librarian/inbox/{latest.seq}/ignore"
        version = self._version_fields("inbox", self._get_action_form(path))
        case = self.store.create_staff_case(
            account_id="gh_lib", reader_id=reader_id, summary="借阅记录异常", source_event_seq=old.seq,
        )
        self.assertIsNotNone(self.store.append_followup_to_staff_case(
            case.case_id, merged_text="重新登录后还是看不到记录。", source_event_seq=latest.seq,
        ))
        page = self.client.request("GET", "/dashboard/librarian?view=inbox", headers=self.lib_headers)
        self.assertEqual(page.status_code, 200)
        self.assertNotIn(f'action="{path}"', page.text)
        self.assertNotIn(f'action="/dashboard/librarian/inbox/{old.seq}/ignore"', page.text)
        self._submit_ignore(path, "inbox", "not-found", **version)
        self.assertEqual(self.store.get_staff_case_target(case.case_id)["status"], "open")
        self.assertEqual(
            {row["seq"]: row["ignored"] for row in self.store.list_librarian_inbox()},
            {old.seq: False, latest.seq: False},
        )

        # A closed case no longer needs synchronization across session boundaries.
        self.store.close_staff_case(case.case_id)
        self._submit_ignore(path, "inbox", "inbox-ignored", **self._version_fields("inbox", self._get_action_form(path)))
        self.assertEqual(self.store.get_staff_case_target(case.case_id)["status"], "closed")
        self.assertEqual(
            {row["seq"]: row["ignored"] for row in self.store.list_librarian_inbox()},
            {old.seq: False, latest.seq: True},
        )

    def test_urgent_case_preview_excludes_text_merged_into_native_link(self) -> None:
        reader_id = "r_link_preview"
        earlier = "这个页面打不开"
        title = "图书馆座位预约指南"
        text = self._ingest_preview_text(reader_id, "link-preview-text", earlier)
        assert text.batch is not None
        self.now += 1
        link = self.store.ingest_event(
            {
                "transport": "cloud", "to_user": "gh_lib", "from_user": reader_id,
                "msg_type": "link", "msg_id": "link-preview-card", "content": "",
                "raw_body": (
                    f"<xml><MsgType>link</MsgType><Title>{title}</Title>"
                    "<Url>https://example.com/seat-guide</Url></xml>"
                ),
            },
            classify_message("link", ""),
        )
        outcome = self.store.flush_batch(text.batch.batch_id)
        assert outcome is not None
        self.assertEqual(outcome.event_seqs[-1], link.seq)
        merged = outcome.batch.merged_text or ""
        self.assertIn(earlier, merged)
        case = self.store.create_staff_case(
            account_id="gh_lib", reader_id=reader_id, summary=earlier, latest_message=merged,
            source_batch_id=text.batch.batch_id, source_event_seq=link.seq, case_kind="emergency",
        )
        assert case is not None

        for view, target in (("cases", case.case_id), ("inbox", link.seq)):
            with self.subTest(view=view):
                form = self._get_action_form(f"/dashboard/librarian/{view}/{target}/ignore", view=view)
                self.assertIn(title, form)
                self.assertNotIn(earlier, form)
                if view == "inbox":
                    self.assertIn('<input type="checkbox" name="confirm" value="yes" required>', form)
                    self._version_fields("inbox", form)

    def test_case_preview_without_staff_case_messages_prefers_original_inbox(self) -> None:
        case_id, seq = self._ingest_emergency("r_backup_original")
        summary = "门锁故障，等待维修。"
        backup = self.root / "without-case-messages.db"
        self.store.export_sqlite_backup(backup)
        with sqlite3.connect(backup) as conn:
            conn.execute("DROP TABLE staff_case_messages")
            conn.execute(
                "UPDATE staff_cases SET summary = ?, latest_message = ? WHERE case_id = ?",
                (summary, summary, case_id),
            )
        conn.close()
        self.store.restore_from_sqlite(backup)

        for view, target in (("cases", case_id), ("inbox", seq)):
            with self.subTest(view=view):
                form = self._get_action_form(f"/dashboard/librarian/{view}/{target}/ignore", view=view)
                self.assertIn("我被反锁在三楼了", form)
                self.assertNotIn(summary, form)
                self.assertNotIn("历史工单摘要", form)

    def test_ignore_previews_show_latest_inbox_when_case_message_is_missing(self) -> None:
        reader_id = "r_partial_history"
        case_id, seq = self._ingest_emergency(reader_id)
        self.now += 1
        latest = "后门也打不开，我在三楼西侧。"
        summary = "三楼门锁故障待处理。"
        followup = self._ingest_preview_text(reader_id, "partial-history", latest)
        self.assertIsNotNone(self.store.append_followup_to_staff_case(
            case_id, merged_text=summary, source_event_seq=followup.seq,
        ))
        with self.store._conn:
            removed = self.store._conn.execute(
                "DELETE FROM staff_case_messages WHERE case_id = ? AND event_seq = ?", (case_id, followup.seq),
            )
            self.assertEqual(removed.rowcount, 1)

        for view, target in (("cases", case_id), ("inbox", followup.seq)):
            with self.subTest(view=view):
                form = self._get_action_form(f"/dashboard/librarian/{view}/{target}/ignore", view=view)
                self.assertIn(latest, form)
                self.assertNotIn("我被反锁在三楼了", form)
                self.assertNotIn(summary, form)
                self.assertNotIn("历史工单摘要", form)

    def test_case_preview_without_original_inbox_shows_historical_summary(self) -> None:
        case_id, seq = self._ingest_emergency("r_backup_summary")
        backup = self.root / "summary-only.db"
        self.store.export_sqlite_backup(backup)
        with sqlite3.connect(backup) as conn:
            conn.execute("DROP TABLE staff_case_messages")
            conn.execute("DELETE FROM inbound_events WHERE seq = ?", (seq,))
        conn.close()
        self.store.restore_from_sqlite(backup)

        form = self._get_action_form(f"/dashboard/librarian/cases/{case_id}/ignore", view="cases")
        self.assertIn("历史工单摘要", form)
        self.assertIn("我被反锁在三楼了", form)
        self.assertNotIn("最新读者留言", form)

    def test_case_preview_shows_expired_image_notice(self) -> None:
        reader_id = "r_expired_preview"
        case_id, seq = self._ingest_emergency(reader_id)
        self.now += 1
        image = self.store.ingest_event(
            {
                "transport": "cloud", "to_user": "gh_lib", "from_user": reader_id,
                "msg_type": "image", "msg_id": "expired-preview-image", "content": "",
                "raw_body": '{"MediaId":"expired_preview_image"}',
            },
            classify_message("image", ""),
        )
        assert image.pending_media_attachment_id is not None
        self.assertTrue(self.store.update_media_attachment_fetched(
            image.pending_media_attachment_id, status="expired",
        ))

        for view, target in (("cases", case_id), ("inbox", image.seq)):
            with self.subTest(view=view):
                form = self._get_action_form(f"/dashboard/librarian/{view}/{target}/ignore", view=view)
                self.assertIn("[图片消息]", form)
                self.assertIn("图片已过期或未随备份恢复", form)
                self.assertNotIn("图片加载失败", form)

if __name__ == "__main__":
    unittest.main()
