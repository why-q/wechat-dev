from __future__ import annotations

import unittest
from urllib.parse import urlencode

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

class IgnoreDashboardRouteTests(_IgnoreDashboardRouteTestsSupport):
    def test_case_ignore_restore_and_emergency_confirm_gate(self) -> None:
        todo_case = self.store.create_staff_case(
            account_id="gh_lib",
            reader_id="r_todo",
            summary="校园代理日结兼职",
            latest_message="校园代理日结兼职",
            case_kind="staff_todo",
        )
        emg_case = self.store.create_staff_case(
            account_id="gh_lib",
            reader_id="r_emg",
            summary="我被反锁在三楼了",
            latest_message="我被反锁在三楼了",
            case_kind="emergency",
        )

        # Both actions are in the menu. Only false alarms require confirmation.
        page = self.client.request(
            "GET",
            "/dashboard/librarian?view=cases",
            headers=_basic_auth("librarian", "librarian-test-password"),
        )
        self.assertEqual(page.status_code, 200)
        self.assertIn(f"/dashboard/librarian/cases/{todo_case.case_id}/ignore", page.text)
        self.assertIn("忽略（无需回复）", page.text)
        self.assertIn("忽略误报", page.text)

        # Cross-origin blocked
        bad_origin = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{todo_case.case_id}/ignore",
            body=urlencode({"view": "cases"}).encode(),
            headers={**self.lib_headers, "origin": "https://evil.example"},
        )
        self.assertEqual(bad_origin.status_code, 403)

        # 1-click ignore succeeds for normal todo
        resp = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{todo_case.case_id}/ignore",
            body=urlencode({"view": "cases"}).encode(),
            headers=self.lib_headers,
        )
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(resp.headers["location"], "/dashboard/librarian?view=cases&result=ignored")
        self.assertEqual(self.store.get_staff_case_target(todo_case.case_id)["status"], "ignored")

        path = f"/dashboard/librarian/cases/{emg_case.case_id}/ignore"
        version = self._ignore_version(self._get_action_form(path, view="cases"))
        for fields, result, status in (
            ({}, "invalid", "open"),
            ({"ignore_version": version}, "invalid", "open"),
            ({"confirm": "yes"}, "ignore-stale", "open"),
            ({"confirm": "yes", "ignore_version": version}, "ignored", "ignored"),
        ):
            with self.subTest(fields=fields):
                self._submit_ignore(path, "cases", result, **fields)
                self.assertEqual(self.store.get_staff_case_target(emg_case.case_id)["status"], status)

        # Restore works
        restored = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{todo_case.case_id}/restore",
            body=urlencode({"view": "cases", "show": "all"}).encode(),
            headers=self.lib_headers,
        )
        self.assertEqual(restored.status_code, 303)
        self.assertIn("result=restored", restored.headers["location"])
        self.assertEqual(self.store.get_staff_case_target(todo_case.case_id)["status"], "open")

    def test_inbox_ignore_requires_confirmation_for_linked_emergency(self) -> None:
        for source_only in (False, True):
            with self.subTest(source_only=source_only):
                case_id, seq = self._ingest_emergency(f"r_emg_{source_only}")
                if source_only:
                    # Leave staff_cases.source_event_seq as the only link.
                    with self.store._conn:
                        self.store._conn.execute(
                            "UPDATE inbound_events SET staff_case_id = NULL WHERE seq = ?", (seq,)
                        )
                        self.store._conn.execute(
                            "UPDATE staff_case_messages SET event_seq = NULL WHERE case_id = ?", (case_id,)
                        )

                def assert_state(status: str, *, ignored: bool = False) -> None:
                    self.assertEqual(self.store.get_staff_case_target(case_id)["status"], status)
                    row = self.store.list_librarian_inbox(through_seq=seq, limit=1)[0]
                    self.assertEqual((row["seq"], row["ignored"]), (seq, ignored))

                path = f"/dashboard/librarian/inbox/{seq}"
                form = self._get_action_form(f"{path}/ignore")
                self.assertIn('<input type="checkbox" name="confirm" value="yes" required>', form)
                self.assertIn("确认非紧急求助，无需回复", form)
                version = self._version_fields("inbox", form)

                for ignore, key in ((self.store.ignore_staff_case, case_id), (self.store.ignore_inbox_event, seq)):
                    with self.assertRaises(ValueError, msg=ignore.__name__):
                        ignore(key)
                    assert_state("open")

                for fields, result, status in (
                    ({}, "invalid", "open"),
                    (version, "invalid", "open"),
                    ({"confirm": "no", **version}, "invalid", "open"),
                    ({"confirm": "yes"}, "ignore-stale", "open"),
                    ({"confirm": "yes", **version}, "inbox-ignored", "ignored"),
                ):
                    with self.subTest(fields=fields):
                        self._submit_ignore(f"{path}/ignore", "inbox", result, **fields)
                        assert_state(status, ignored=status == "ignored")

                undo_form = self._get_action_form(f"{path}/restore")
                self.assertNotIn('name="confirm"', undo_form)
                restored = self.client.request(
                    "POST", f"{path}/restore",
                    body=urlencode({"view": "inbox", **self._version_fields("inbox", undo_form)}).encode(),
                    headers=self.lib_headers,
                )
                self.assertEqual(restored.status_code, 303)
                self.assertEqual(restored.headers["location"], "/dashboard/librarian?view=inbox&result=inbox-restored")
                assert_state("open")

                # Older inbox clients still submit the linked emergency case version.
                legacy = self.store.list_librarian_inbox(through_seq=seq, limit=1)[0]
                self._submit_ignore(f"{path}/ignore", "inbox", "inbox-ignored",
                                    confirm="yes", ignore_version=legacy["ignore_version"])
                assert_state("ignored", ignored=True)
                legacy = self.store.list_librarian_inbox(through_seq=seq, limit=1)[0]
                self._submit_ignore(f"{path}/restore", "inbox", "inbox-restored", ignore_version=legacy["ignore_version"])
                assert_state("open")

                self.store.close_staff_case(case_id)
                form = self._get_action_form(f"{path}/ignore")
                self.assertNotIn('name="confirm"', form)
                ignored = self.client.request(
                    "POST", f"{path}/ignore",
                    body=urlencode({"view": "inbox", **self._version_fields("inbox", form)}).encode(),
                    headers=self.lib_headers,
                )
                self.assertEqual(ignored.status_code, 303)
                self.assertEqual(ignored.headers["location"], "/dashboard/librarian?view=inbox&result=inbox-ignored")
                assert_state("closed", ignored=True)

    def test_batch_only_emergency_link_syncs_ignore_and_restore(self) -> None:
        reader_id = "r_batch_only"
        event = self._ingest_preview_text(reader_id, "batch-only", "借阅系统没有显示借阅记录。")
        assert event.batch is not None
        self.assertIsNotNone(self.store.flush_batch(event.batch.batch_id))
        case = self.store.create_staff_case(
            account_id="gh_lib", reader_id=reader_id, summary="误报待核实", case_kind="emergency",
        )
        with self.store._conn:
            self.store._conn.execute(
                "UPDATE merge_batches SET staff_case_id = ? WHERE batch_id = ?",
                (case.case_id, event.batch.batch_id),
            )

        paths = {
            "cases": f"/dashboard/librarian/cases/{case.case_id}",
            "inbox": f"/dashboard/librarian/inbox/{event.seq}",
        }
        prefixes = {"cases": "", "inbox": "inbox-"}

        def assert_state(ignored: bool) -> None:
            self.assertEqual(self.store.get_staff_case_target(case.case_id)["status"], "ignored" if ignored else "open")
            self.assertEqual({row["seq"]: row["ignored"] for row in self.store.list_librarian_inbox()}, {event.seq: ignored})

        for ignore_view, undo_view in (("cases", "inbox"), ("inbox", "cases")):
            with self.subTest(ignore=ignore_view, undo=undo_view):
                ignore = paths[ignore_view] + "/ignore"
                form = self._get_action_form(ignore, view=ignore_view)
                self.assertIn('<input type="checkbox" name="confirm" value="yes" required>', form)
                version = self._version_fields(ignore_view, form)
                pre_ignore_undo_version = self._version_fields(
                    undo_view, self._get_action_form(paths[undo_view] + "/ignore", view=undo_view),
                )
                self._submit_ignore(ignore, ignore_view, "invalid", **version)
                assert_state(False)
                self._submit_ignore(ignore, ignore_view, "ignore-stale", confirm="yes")
                assert_state(False)
                self._submit_ignore(ignore, ignore_view, prefixes[ignore_view] + "ignored",
                                    confirm="yes", **version)
                assert_state(True)

                undo = paths[undo_view] + "/restore"
                undo_version = self._version_fields(undo_view, self._get_action_form(undo, view=undo_view + "&show=all"))
                self._submit_ignore(undo, undo_view, "restore-stale", **pre_ignore_undo_version)
                assert_state(True)
                self._submit_ignore(undo, undo_view, prefixes[undo_view] + "restored", **undo_version)
                assert_state(False)

    def test_ambiguous_inbox_case_links_reject_writes(self) -> None:
        reader_id = "r_ambiguous"
        event = self._ingest_preview_text(reader_id, "ambiguous", "借阅系统没有显示借阅记录。")
        case_ids = [
            self.store.create_staff_case(
                account_id="gh_lib", reader_id=reader_id, summary=summary, source_event_seq=event.seq,
            ).case_id
            for summary in ("第一张工单", "第二张工单")
        ]
        # Two equally valid source links, with no direct link to disambiguate them.
        with self.store._conn:
            self.store._conn.execute("UPDATE inbound_events SET staff_case_id = NULL WHERE seq = ?", (event.seq,))

        for action, write in (("ignore", self.store.ignore_inbox_event), ("restore", self.store.restore_ignored_inbox_event)):
            with self.subTest(action=action):
                ignored = action == "restore"
                if ignored:
                    for case_id in case_ids:
                        self.assertIsNotNone(self.store.ignore_staff_case(case_id, expected_department="circulation"))
                    # An ambiguous event can still carry an ignored flag from older data.
                    with self.store._conn:
                        self.store._conn.execute(
                            "UPDATE inbound_events SET ignored_at_epoch = ? WHERE seq = ?", (self.now, event.seq),
                        )
                before = [self.store.get_staff_case_target(case_id) for case_id in case_ids]
                self.assertIsNone(write(event.seq))
                path = f"/dashboard/librarian/inbox/{event.seq}/{action}"
                page = self.client.request("GET", "/dashboard/librarian?view=inbox", headers=self.lib_headers)
                self.assertEqual(page.status_code, 200)
                self.assertNotIn(f'action="{path}"', page.text)
                for fields in ({}, {"session_version": "untrusted-version"}):
                    response = self.client.request(
                        "POST", path,
                        body=urlencode({"view": "inbox", **fields}).encode(), headers=self.lib_headers,
                    )
                    self.assertEqual(response.status_code, 404)
                self.assertEqual([self.store.get_staff_case_target(case_id) for case_id in case_ids], before)
                self.assertEqual(self.store.list_librarian_inbox()[0]["ignored"], ignored)

    def test_ignore_replied_inbox_linked_only_by_event_seq(self) -> None:
        case_id, seq = self._ingest_emergency("r_replied")
        self.assertTrue(self.store.mark_staff_case_replied(case_id, "请问现在能打开门了吗？"))
        with self.store._conn:
            self.store._conn.execute("UPDATE staff_cases SET source_event_seq = NULL WHERE case_id = ?", (case_id,))
            self.store._conn.execute("UPDATE inbound_events SET staff_case_id = NULL WHERE seq = ?", (seq,))

        path = f"/dashboard/librarian/inbox/{seq}/ignore"
        version = self._version_fields("inbox", self._get_action_form(path))
        self._submit_ignore(path, "inbox", "invalid", **version)
        self.assertEqual(self.store.get_staff_case_target(case_id)["status"], "replied")
        self.assertFalse(self.store.list_librarian_inbox()[0]["ignored"])

        self._submit_ignore(path, "inbox", "inbox-ignored", confirm="yes", **version)
        self.assertEqual(self.store.get_staff_case_target(case_id)["status"], "ignored")
        self.assertTrue(self.store.list_librarian_inbox()[0]["ignored"])

if __name__ == "__main__":
    unittest.main()
