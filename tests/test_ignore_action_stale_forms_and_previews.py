from __future__ import annotations

import re
import sqlite3
import unittest
from urllib.parse import urlencode
from support_backend.auth import PERM_VIEW_WORKBENCH
from support_backend.filters import classify_message

if __package__:
    from tests._ignore_action_fixtures import (
        _IgnoreDashboardRouteTestsSupport,
        _basic_auth,
    )
else:
    from _ignore_action_fixtures import (
        _IgnoreDashboardRouteTestsSupport,
        _basic_auth,
    )

class IgnoreDashboardRouteTestsStaleFormsAndPreviews(_IgnoreDashboardRouteTestsSupport):
    def test_ignore_forms_go_stale_after_reader_image(self) -> None:
        reader_id = "r_image"
        case_id, seq = self._ingest_emergency(reader_id)
        case_path = f"/dashboard/librarian/cases/{case_id}/ignore"
        inbox_path = f"/dashboard/librarian/inbox/{seq}/ignore"
        old_forms = [
            (path, view, self._version_fields(view, self._get_action_form(path, view=view)))
            for path, view in ((case_path, "cases"), (inbox_path, "inbox"))
        ]

        image = self.store.ingest_event(
            {
                "transport": "cloud",
                "to_user": "gh_lib",
                "from_user": reader_id,
                "msg_type": "image",
                "msg_id": "reader-image",
                "content": "",
                "raw_body": '{"MediaId":"reader_image"}',
            },
            classify_message("image", ""),
        )
        self.assertEqual(image.staff_case_id, case_id)

        for path, view, version in old_forms:
            with self.subTest(view=view):
                self._submit_ignore(path, view, "ignore-stale", confirm="yes", **version)
                self.assertEqual(self.store.get_staff_case_target(case_id)["status"], "open")
                self.assertEqual(
                    {row["seq"]: row["ignored"] for row in self.store.list_librarian_inbox()},
                    {seq: False, image.seq: False},
                )

        # Only the latest message may anchor a new session form.
        page = self.client.request("GET", "/dashboard/librarian?view=inbox", headers=self.lib_headers)
        self.assertEqual(page.status_code, 200)
        self.assertNotIn(f'action="{inbox_path}"', page.text)
        fresh_path = f"/dashboard/librarian/inbox/{image.seq}/ignore"
        version = self._version_fields("inbox", self._get_action_form(fresh_path))
        self._submit_ignore(fresh_path, "inbox", "inbox-ignored", confirm="yes", **version)
        self.assertEqual(self.store.get_staff_case_target(case_id)["status"], "ignored")
        self.assertEqual(
            {row["seq"]: row["ignored"] for row in self.store.list_librarian_inbox()},
            {seq: True, image.seq: True},
        )
        undo = fresh_path.removesuffix("/ignore") + "/restore"
        self._submit_ignore(undo, "inbox", "inbox-restored", **self._version_fields("inbox", self._get_action_form(undo)))
        version = self._version_fields("cases", self._get_action_form(case_path, view="cases"))
        self._submit_ignore(case_path, "cases", "ignored", confirm="yes", **version)
        self.assertEqual(self.store.get_staff_case_target(case_id)["status"], "ignored")
        self.assertEqual(
            {row["seq"]: row["ignored"] for row in self.store.list_librarian_inbox()},
            {seq: True, image.seq: True},
        )

    def test_old_ignore_forms_stay_stale_after_either_undo(self) -> None:
        for undo_view, prefix in (("cases", ""), ("inbox", "inbox-")):
            for fresh_view, result in (("cases", "ignored"), ("inbox", "inbox-ignored")):
                with self.subTest(undo=undo_view, fresh=fresh_view):
                    case_id, seq = self._ingest_emergency(f"r_undo_{undo_view}_{fresh_view}")
                    old_forms = self._get_emergency_ignore_forms(case_id, seq)
                    path, version = old_forms[undo_view]
                    self._submit_ignore(path, undo_view, f"{prefix}ignored", confirm="yes", **version)
                    undo = path.removesuffix("/ignore") + "/restore"
                    undo_form = self._get_action_form(undo, view=undo_view + "&show=all")
                    restored = self.client.request(
                        "POST", undo,
                        body=urlencode({"view": undo_view, **self._version_fields(undo_view, undo_form)}).encode(),
                        headers=self.lib_headers,
                    )
                    self.assertEqual(restored.status_code, 303)
                    self.assertEqual(
                        restored.headers["location"], f"/dashboard/librarian?view={undo_view}&result={prefix}restored",
                    )

                    self._assert_ignore_forms_stale(old_forms)
                    self.assertEqual(self.store.get_staff_case_target(case_id)["status"], "open")
                    path, version = self._get_emergency_ignore_forms(case_id, seq)[fresh_view]
                    self._submit_ignore(path, fresh_view, result, confirm="yes", **version)
                    self.assertEqual(self.store.get_staff_case_target(case_id)["status"], "ignored")
                    self._submit_ignore(undo, undo_view, "restore-stale", **self._version_fields(undo_view, undo_form))
                    self.assertEqual(self.store.get_staff_case_target(case_id)["status"], "ignored")

    def test_restore_forms_expire_after_backup_restore(self) -> None:
        case_id, seq = self._ingest_emergency("undo_backup")
        path, version = self._get_emergency_ignore_forms(case_id, seq)["cases"]
        self._submit_ignore(path, "cases", "ignored", confirm="yes", **version)
        backup = self.root / "ignored.db"
        self.store.export_sqlite_backup(backup)
        for view, target in (("cases", case_id), ("inbox", seq)):
            undo = f"/dashboard/librarian/{view}/{target}/restore"
            old = self._version_fields(view, self._get_action_form(undo, view=view + "&show=all"))
            self.store.restore_from_sqlite(backup)
            self._submit_ignore(undo, view, "restore-stale")
            self._submit_ignore(undo, view, "restore-stale", **old)
            self.assertEqual(self.store.get_staff_case_target(case_id)["status"], "ignored")
            self.assertTrue(self.store.list_librarian_inbox()[0]["ignored"])

    def test_old_ignore_forms_stay_stale_after_same_backup_restore(self) -> None:
        case_id, seq = self._ingest_emergency("r_backup")
        backup = self.root / "backup.db"
        self.store.export_sqlite_backup(backup)
        forms = self._get_emergency_ignore_forms(case_id, seq)
        for view, result in (("cases", "ignored"), ("inbox", "inbox-ignored")):
            with self.subTest(view=view):
                self.store.restore_from_sqlite(backup)
                self._assert_ignore_forms_stale(forms)
                self.assertEqual(self.store.get_staff_case_target(case_id)["status"], "open")
                forms = self._get_emergency_ignore_forms(case_id, seq)
                path, version = forms[view]
                self._submit_ignore(path, view, result, confirm="yes", **version)
                self.assertEqual(self.store.get_staff_case_target(case_id)["status"], "ignored")

    def test_restore_normalizes_case_kinds(self) -> None:
        kinds = (
            ("Emergency", "emergency"),
            (" emergency ", "emergency"),
            ("emergency\t", "emergency"),
            ("STAFF_TODO", "staff_todo"),
            (" Unknown_Kind\t", " Unknown_Kind\t"),
        )
        cases = [self._ingest_emergency(f"r_backup_kind_{index}") for index in range(len(kinds))]
        backup = self.root / "legacy-kinds.db"
        self.store.export_sqlite_backup(backup)
        with sqlite3.connect(backup) as conn:
            conn.executemany(
                "UPDATE staff_cases SET case_kind = ? WHERE case_id = ?",
                [(raw, case_id) for (case_id, _), (raw, _) in zip(cases, kinds)],
            )
        conn.close()

        self.store.restore_from_sqlite(backup)

        self.assertEqual(self.store.get_open_case_counts()["emergency_count"], 3)
        for (case_id, seq), (raw, expected) in zip(cases, kinds):
            with self.subTest(case_kind=raw):
                self.assertEqual(self.store.get_staff_case_target(case_id)["case_kind"], expected)
                if expected == "emergency":
                    for view, (_, version) in self._get_emergency_ignore_forms(case_id, seq).items():
                        self.assertTrue(next(iter(version.values())), view)

    def test_same_time_followup_without_source_event_keeps_full_text(self) -> None:
        case_id, seq = self._ingest_emergency("legacy_preview")
        latest = "现场情况" * 40 + "最后一行"
        self.store.append_followup_to_staff_case(case_id, merged_text=latest)
        form = self._get_action_form(f"/dashboard/librarian/inbox/{seq}/ignore")
        self.assertIn(latest, form)

    def test_ignore_dialogs_show_latest_reader_message(self) -> None:
        reader_id = "r_preview"
        case_id, seq = self._ingest_emergency(reader_id)
        latest = "门牌是 305，入口朝东。"
        reply = "请在原地等候工作人员。"
        # A reader follow-up arrives before the earlier librarian reply finishes sending.
        reply_id = self.store.record_outbound_reply(
            account_id="gh_lib", reader_id=reader_id, trigger_kind="staff_case_reply",
            trigger_ref_id=case_id, content=reply, delivery_mode="direct_https", status="sending",
            outbox_case_id=case_id, outbox_reader_event_seq=seq,
        )
        self.now += 1
        followup = self.store.ingest_event(
            {
                "transport": "cloud", "to_user": "gh_lib", "from_user": reader_id,
                "msg_type": "text", "msg_id": "preview-followup", "content": latest,
            },
            classify_message("text", latest),
        )
        self.store.append_followup_to_staff_case(case_id, merged_text=latest, source_event_seq=followup.seq)
        self.now += 1
        self.assertTrue(self.store.finish_outbound_reply(reply_id, status="sent"))

        for view, key in (("cases", f"case-{case_id}"), ("inbox", str(followup.seq))):
            with self.subTest(view=view):
                page = self.client.request("GET", f"/dashboard/librarian?view={view}", headers=self.lib_headers)
                self.assertEqual(page.status_code, 200)
                dialog = re.search(rf'<dialog\b[^>]*id="inbox-operation-{key}-ignore"[^>]*>(.*?)</dialog>',
                                   page.text, re.DOTALL)
                self.assertIsNotNone(dialog, view)
                self.assertIn(latest, dialog.group(1))
                self.assertNotIn("我被反锁在三楼了", dialog.group(1))
                self.assertNotIn(reply, dialog.group(1))

    def test_ignore_previews_use_image_received_during_triage(self) -> None:
        reader_id = "r_triage_image"
        text = "借阅系统报错，发图给老师看。"
        source = self._ingest_preview_text(reader_id, "triage-text", text)
        assert source.batch is not None
        self.assertIsNotNone(self.store.flush_batch(source.batch.batch_id))
        self.now += 1
        image = self.store.ingest_event(
            {
                "transport": "cloud", "to_user": "gh_lib", "from_user": reader_id,
                "msg_type": "image", "msg_id": "triage-image", "content": "",
                "raw_body": '{"MediaId":"triage_image"}',
            },
            classify_message("image", ""),
        )
        assert image.pending_media_attachment_id is not None
        self.now += 1
        case = self.store.create_staff_case(
            account_id="gh_lib", reader_id=reader_id, summary=text, case_kind="emergency",
            source_batch_id=source.batch.batch_id, source_event_seq=source.seq,
        )
        for status, label, other_label in (
            ("pending", "图片加载中", "图片加载失败"),
            ("failed", "图片加载失败", "图片加载中"),
        ):
            if status == "failed":
                self.assertTrue(self.store.update_media_attachment_fetched(
                    image.pending_media_attachment_id, status=status, error="test fetch failure",
                ))
            for view, target in (("cases", case.case_id), ("inbox", image.seq)):
                with self.subTest(status=status, view=view):
                    form = self._get_action_form(f"/dashboard/librarian/{view}/{target}/ignore", view=view)
                    self.assertIn("[图片消息]", form)
                    self.assertIn(label, form)
                    self.assertNotIn(other_label, form)
                    self.assertNotIn(text, form)
                    if view == "inbox":
                        self.assertIn('<input type="checkbox" name="confirm" value="yes" required>', form)
                        self._version_fields("inbox", form)

    def test_ignore_previews_expand_original_source_text_not_merged_text(self) -> None:
        reader_id = "r_merged_preview"
        earlier = "借阅系统没有显示借阅记录。"
        original = "切换到另一个页面后仍然无法看到记录。" * 8 + "请帮忙核实。"
        first = self._ingest_preview_text(reader_id, "merge-first", earlier)
        self.now += 1
        source = self._ingest_preview_text(reader_id, "merge-source", original)
        assert first.batch is not None
        outcome = self.store.flush_batch(first.batch.batch_id)
        assert outcome is not None
        merged = outcome.batch.merged_text or ""
        self.assertIn(earlier, merged)
        self.assertIn(original, merged)
        case = self.store.create_staff_case(
            account_id="gh_lib", reader_id=reader_id, summary=earlier, latest_message=merged,
            source_batch_id=first.batch.batch_id, source_event_seq=source.seq, case_kind="emergency",
        )
        for view, target in (("cases", case.case_id), ("inbox", source.seq)):
            with self.subTest(view=view):
                form = self._get_action_form(f"/dashboard/librarian/{view}/{target}/ignore", view=view)
                self.assertIn(f"{original[:120]}…", form)
                self.assertRegex(form, rf"(?s)<details\b[^>]*>.*?{re.escape(original)}.*?</details>")
                self.assertNotIn(earlier, form)

    def test_mismatched_direct_inbox_links_do_not_preview_or_sync(self) -> None:
        for mismatch in ("reader", "account"):
            with self.subTest(mismatch=mismatch):
                reader_id = f"r_mismatch_{mismatch}"
                case_id, source_seq = self._ingest_emergency(reader_id)
                source_version = self._version_fields("inbox", self._get_action_form(
                    f"/dashboard/librarian/inbox/{source_seq}/ignore",
                ))
                foreign = self._ingest_preview_text(
                    "r_other" if mismatch == "reader" else reader_id, f"foreign-{mismatch}",
                    "请问周末什么时候开馆？", account_id="gh_other" if mismatch == "account" else "gh_lib",
                )
                with self.store._conn:
                    self.store._conn.execute(
                        "UPDATE inbound_events SET staff_case_id = ? WHERE seq = ?", (case_id, foreign.seq),
                    )

                def assert_state(status: str, *, source_ignored: bool = False, foreign_ignored: bool = False) -> None:
                    self.assertEqual(self.store.get_staff_case_target(case_id)["status"], status)
                    self.assertEqual(
                        {row["seq"]: row["ignored"] for row in self.store.list_librarian_inbox()
                         if row["seq"] in (source_seq, foreign.seq)},
                        {source_seq: source_ignored, foreign.seq: foreign_ignored},
                    )

                page = self.client.request("GET", "/dashboard/librarian?view=inbox", headers=self.lib_headers)
                self.assertEqual(page.status_code, 200)
                self.assertNotIn(f'action="/dashboard/librarian/inbox/{foreign.seq}/ignore"', page.text)
                self.assertIsNone(self.store.list_librarian_inbox()[0]["ignore_preview"])
                self.assertIsNone(self.store.ignore_inbox_event(foreign.seq))
                assert_state("open")
                response = self.client.request(
                    "POST", f"/dashboard/librarian/inbox/{foreign.seq}/ignore",
                    body=urlencode({"view": "inbox", "confirm": "yes", **source_version}).encode(),
                    headers=self.lib_headers,
                )
                self.assertEqual(response.status_code, 404)
                assert_state("open")
                path = f"/dashboard/librarian/cases/{case_id}/ignore"
                version = self._version_fields("cases", self._get_action_form(path, view="cases"))
                self._submit_ignore(path, "cases", "ignored", confirm="yes", **version)
                self.assertIsNone(self.store.restore_ignored_inbox_event(foreign.seq))
                assert_state("ignored", source_ignored=True)
                with self.store._conn:
                    self.store._conn.execute("UPDATE inbound_events SET ignored_at_epoch = ? WHERE seq = ?",
                                             (self.now, foreign.seq))
                undo = self._get_action_form(f"/dashboard/librarian/cases/{case_id}/restore", view="cases&show=all")
                self.store.restore_ignored_staff_case(case_id, ignore_version=self._ignore_version(undo))
                assert_state("open", foreign_ignored=True)

    def test_inbox_ignore_restore_and_permission_enforcement(self) -> None:
        old = self._ingest_preview_text("r_inbox", "old", "请问这本书可以续借吗？")
        assert old.batch is not None
        self.assertIsNotNone(self.store.flush_batch(old.batch.batch_id))
        self.now += 25 * 3600
        earlier = self._ingest_preview_text("r_inbox", "earlier", "发错窗口啦 买菜清单：牛奶")
        assert earlier.batch is not None
        self.assertIsNotNone(self.store.flush_batch(earlier.batch.batch_id))
        self.now += 1
        ing = self._ingest_preview_text("r_inbox", "latest", "发错窗口啦 买菜清单：鸡蛋")
        foreign_reader = self._ingest_preview_text("r_other", "outside-reader", "请问周末开馆时间？")
        foreign_account = self._ingest_preview_text(
            "r_inbox", "outside-account", "请问今天开馆时间？", account_id="gh_other",
        )
        assert ing.batch is not None
        self.assertNotEqual(earlier.batch.batch_id, ing.batch.batch_id)

        def assert_state(ignored: bool) -> None:
            self.assertEqual(
                {row["seq"]: row["ignored"] for row in self.store.list_librarian_inbox()},
                {old.seq: False, earlier.seq: ignored, ing.seq: ignored,
                 foreign_reader.seq: False, foreign_account.seq: False},
            )

        ignore_path = f"/dashboard/librarian/inbox/{ing.seq}/ignore"
        page = self.client.request("GET", "/dashboard/librarian?view=inbox", headers=self.lib_headers)
        self.assertEqual(page.status_code, 200)
        self.assertNotIn(f'action="/dashboard/librarian/inbox/{earlier.seq}/ignore"', page.text)
        self.assertIn(f'action="/dashboard/librarian/inbox/{old.seq}/ignore"', page.text)
        form = self._get_action_form(ignore_path)
        version = self._version_fields("inbox", form)

        # Read-only librarian without PERM_CLOSE_CASE gets 403
        self.store.create_dashboard_user(
            username="viewer_only",
            password="viewer-password",
            role="librarian",
            permissions=(PERM_VIEW_WORKBENCH,),
            department="circulation",
        )
        denied = self.client.request(
            "POST",
            ignore_path,
            body=urlencode({"view": "inbox", **version}).encode(),
            headers={**self.csrf_headers, **_basic_auth("viewer_only", "viewer-password")},
        )
        self.assertEqual(denied.status_code, 403)

        # Cross-origin requests cannot use an otherwise valid session form.
        denied = self.client.request(
            "POST", ignore_path,
            body=urlencode({"view": "inbox", **version}).encode(),
            headers={**self.lib_headers, "origin": "https://evil.example"},
        )
        self.assertEqual(denied.status_code, 403)
        assert_state(False)

        # A session token cannot be used against another session.
        self._submit_ignore(f"/dashboard/librarian/inbox/{old.seq}/ignore", "inbox", "ignore-stale", **version)
        assert_state(False)

        # Standard librarian ignores an ordinary inbox session without confirmation.
        self.assertNotIn('name="confirm"', form)
        ignored = self.client.request(
            "POST",
            ignore_path,
            body=urlencode({"view": "inbox", **version}).encode(),
            headers=self.lib_headers,
        )
        self.assertEqual(ignored.status_code, 303)
        self.assertEqual(ignored.headers["location"], "/dashboard/librarian?view=inbox&result=inbox-ignored")
        assert_state(True)

        # Restore inbox session
        restore_path = f"/dashboard/librarian/inbox/{ing.seq}/restore"
        undo_version = self._version_fields("inbox", self._get_action_form(restore_path))
        self._submit_ignore(restore_path, "inbox", "restore-stale", **version)
        denied = self.client.request(
            "POST", restore_path,
            body=urlencode({"view": "inbox", **undo_version}).encode(),
            headers={**self.csrf_headers, **_basic_auth("viewer_only", "viewer-password")},
        )
        self.assertEqual(denied.status_code, 403)
        assert_state(True)
        restored = self.client.request(
            "POST",
            restore_path,
            body=urlencode({"view": "inbox", **undo_version}).encode(),
            headers=self.lib_headers,
        )
        self.assertEqual(restored.status_code, 303)
        self.assertEqual(restored.headers["location"], "/dashboard/librarian?view=inbox&result=inbox-restored")
        assert_state(False)

        # Legacy single-event writes retain their original scope without a session token.
        legacy_path = f"/dashboard/librarian/inbox/{earlier.seq}"
        self._submit_ignore(f"{legacy_path}/ignore", "inbox", "inbox-ignored")
        self.assertEqual(
            {row["seq"]: row["ignored"] for row in self.store.list_librarian_inbox()},
            {old.seq: False, earlier.seq: True, ing.seq: False,
             foreign_reader.seq: False, foreign_account.seq: False},
        )
        self._submit_ignore(f"{legacy_path}/restore", "inbox", "inbox-restored")
        assert_state(False)

if __name__ == "__main__":
    unittest.main()
