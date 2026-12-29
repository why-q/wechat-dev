from __future__ import annotations

import json
import unittest
from unittest import mock
from urllib.parse import urlencode
from support_backend.filters import FilterDecision, classify_message

if __package__:
    from tests._dashboard_fixtures import (
        _DashboardRouteTestsSupport,
    )
else:
    from _dashboard_fixtures import (
        _DashboardRouteTestsSupport,
    )

class DashboardRouteTestsInboxRoutes(_DashboardRouteTestsSupport):
    def test_librarian_inbox_auto_reply_filter_query_param(self) -> None:
        res_ai = self.store.ingest_event(
            {
                "transport": "cloud",
                "msg_type": "text",
                "event": "",
                "msg_id": "route-ai-1",
                "from_user": "o_route_ai_reader",
                "to_user": "library",
                "content": "自习室几点开门？",
                "create_time": "1800000100",
            },
            classify_message(msg_type="text", content="自习室几点开门？"),
            client_ip="",
        )
        assert res_ai.batch is not None
        self.store.record_outbound_reply(
            account_id="library",
            reader_id="o_route_ai_reader",
            trigger_kind="tier2_short",
            trigger_ref_id=res_ai.batch.batch_id,
            content="自习室每天 8:00 开放。",
            delivery_mode="direct_https",
            status="sent",
        )
        self.store.ingest_event(
            {
                "transport": "cloud",
                "msg_type": "text",
                "event": "",
                "msg_id": "route-plain-1",
                "from_user": "o_route_plain_reader",
                "to_user": "library",
                "content": "需要人工查看的未自动回复私信",
                "create_time": "1800000101",
            },
            classify_message(msg_type="text", content="需要人工查看的未自动回复私信"),
            client_ip="",
        )

        all_res = self.client.request(
            "GET",
            "/dashboard/librarian?view=inbox",
            headers=self._request_headers("librarian", "librarian-test-password"),
        )
        self.assertEqual(all_res.status_code, 200)
        self.assertIn("智能客服已回复", all_res.text)
        self.assertIn("自习室每天 8:00 开放。", all_res.text)
        self.assertIn("inbox_filter=unreplied", all_res.text)

        filtered_res = self.client.request(
            "GET",
            "/dashboard/librarian?view=inbox&inbox_filter=unreplied",
            headers=self._request_headers("librarian", "librarian-test-password"),
        )
        self.assertEqual(filtered_res.status_code, 200)
        self.assertNotIn("自习室几点开门？", filtered_res.text)
        self.assertNotIn("自习室每天 8:00 开放。", filtered_res.text)
        self.assertIn("需要人工查看的未自动回复私信", filtered_res.text)
        self.assertNotIn("o_route_", filtered_res.text)

        # Smooth partial fragment endpoint for zero-reload filter switching
        self.assertIn("/dashboard/librarian/inbox-fragment", all_res.text)
        self.assertIn('data-inbox-filter="unreplied"', all_res.text)

        unauth_frag = self.client.request("GET", "/dashboard/librarian/inbox-fragment")
        self.assertIn(unauth_frag.status_code, (303, 401))

        frag_all = self.client.request(
            "GET",
            "/dashboard/librarian/inbox-fragment?view=inbox",
            headers=self._request_headers("librarian", "librarian-test-password"),
        )
        self.assertEqual(frag_all.status_code, 200)
        self.assertEqual(frag_all.headers.get("cache-control"), "no-store")
        self.assertNotIn("<!doctype html>", frag_all.text.lower())
        self.assertIn('data-inbox-count="50"', frag_all.text)
        self.assertIn('data-auto-replied="1"', frag_all.text)
        self.assertIn('data-auto-replied="0"', frag_all.text)
        self.assertIn("自习室几点开门？", frag_all.text)
        self.assertIn("需要人工查看的未自动回复私信", frag_all.text)

        frag_unreplied = self.client.request(
            "GET",
            "/dashboard/librarian/inbox-fragment?view=inbox&inbox_filter=unreplied",
            headers=self._request_headers("librarian", "librarian-test-password"),
        )
        self.assertEqual(frag_unreplied.status_code, 200)
        self.assertNotIn("<!doctype html>", frag_unreplied.text.lower())
        self.assertIn('data-inbox-count="50"', frag_unreplied.text)
        self.assertNotIn('data-auto-replied="1"', frag_unreplied.text)
        self.assertNotIn("自习室几点开门？", frag_unreplied.text)
        self.assertIn("需要人工查看的未自动回复私信", frag_unreplied.text)
        self.assertIn('data-inbox-filter="unreplied" aria-current="true"', frag_unreplied.text)
        self.assertNotIn("o_route_", frag_unreplied.text)

        bad_cursor = self.client.request(
            "GET",
            "/dashboard/librarian/inbox-fragment?before=notanint",
            headers=self._request_headers("librarian", "librarian-test-password"),
        )
        self.assertEqual(bad_cursor.status_code, 400)

        # Third filter option: hide_replied hides BOTH auto-replied and manual staff-replied messages
        staff_msg = self.store.ingest_event(
            {
                "transport": "cloud",
                "msg_type": "text",
                "event": "",
                "msg_id": "route-staff-replied",
                "from_user": "o_route_staff_reader",
                "to_user": "library",
                "content": "馆员人工已回复的私信",
                "create_time": "1800000102",
            },
            classify_message(msg_type="text", content="馆员人工已回复的私信"),
            client_ip="",
        )
        self.store.record_outbound_reply(
            account_id="library",
            reader_id="o_route_staff_reader",
            trigger_kind="staff_dashboard_reply",
            trigger_ref_id=staff_msg.seq,
            content="人工回复正文。",
            delivery_mode="direct_https",
            status="sent",
            operator_username="alice",
            now_epoch=1_800_000_120.0,
        )

        # unreplied keeps manual staff-replied message
        frag_still_has_staff = self.client.request(
            "GET",
            "/dashboard/librarian/inbox-fragment?view=inbox&inbox_filter=unreplied",
            headers=self._request_headers("librarian", "librarian-test-password"),
        )
        self.assertEqual(frag_still_has_staff.status_code, 200)
        self.assertIn("馆员人工已回复的私信", frag_still_has_staff.text)

        # hide_replied hides both auto-replied and manual staff-replied messages
        page_hide_replied = self.client.request(
            "GET",
            "/dashboard/librarian?view=inbox&inbox_filter=hide_replied",
            headers=self._request_headers("librarian", "librarian-test-password"),
        )
        self.assertEqual(page_hide_replied.status_code, 200)
        self.assertNotIn("自习室几点开门？", page_hide_replied.text)
        self.assertNotIn("馆员人工已回复的私信", page_hide_replied.text)
        self.assertIn("需要人工查看的未自动回复私信", page_hide_replied.text)
        self.assertIn('data-inbox-filter="hide_replied" aria-current="true"', page_hide_replied.text)
        self.assertNotIn("o_route_", page_hide_replied.text)

        frag_hide_replied = self.client.request(
            "GET",
            "/dashboard/librarian/inbox-fragment?view=inbox&inbox_filter=hide_replied",
            headers=self._request_headers("librarian", "librarian-test-password"),
        )
        self.assertEqual(frag_hide_replied.status_code, 200)
        self.assertNotIn("自习室几点开门？", frag_hide_replied.text)
        self.assertNotIn("馆员人工已回复的私信", frag_hide_replied.text)
        self.assertIn("需要人工查看的未自动回复私信", frag_hide_replied.text)
        self.assertIn('data-inbox-filter="hide_replied" aria-current="true"', frag_hide_replied.text)

        lists_hide_replied = self.client.request(
            "GET",
            "/dashboard/librarian/lists-fragment?view=inbox&only=inbox&inbox_filter=hide_replied",
            headers=self._request_headers("librarian", "librarian-test-password"),
        )
        self.assertEqual(lists_hide_replied.status_code, 200)
        lists_payload = json.loads(lists_hide_replied.text)
        self.assertNotIn("馆员人工已回复的私信", lists_payload["inbox_html"])
        self.assertIn("需要人工查看的未自动回复私信", lists_payload["inbox_html"])

        # Invalid inbox_filter falls back safely to all
        invalid_filter_res = self.client.request(
            "GET",
            "/dashboard/librarian/inbox-fragment?view=inbox&inbox_filter=bogus",
            headers=self._request_headers("librarian", "librarian-test-password"),
        )
        self.assertEqual(invalid_filter_res.status_code, 200)
        self.assertIn('data-inbox-filter="all" aria-current="true"', invalid_filter_res.text)
        self.assertIn("馆员人工已回复的私信", invalid_filter_res.text)

    def test_librarian_workbench_custom_page_size_cookie_and_pagination(self) -> None:
        # Seed 15 open todo cases so page_size=10 splits across 2 pages in 全部视图
        for idx in range(15):
            self.store.create_staff_case(
                account_id="library",
                reader_id=f"o_case_reader_{idx}",
                summary=f"工单分页测试 #{idx + 1:02d}",
                latest_message=f"需要处理 #{idx + 1:02d}",
                case_kind="staff_todo",
            )

        # 1) Explicit page_size=20 sets cookie and paginates inbox (51 msgs -> 3 pages)
        res_20 = self.client.request(
            "GET",
            "/dashboard/librarian?page_size=20",
            headers=self._request_headers("admin", "admin-test-password"),
        )
        self.assertEqual(res_20.status_code, 200)
        self.assertIn("library_dashboard_page_size=20", res_20.headers.get("set-cookie", ""))
        self.assertEqual(res_20.text.count('class="badge teal case-state">未回复'), 20)
        self.assertIn("第 1 / 3 页（共 51 个会话）", res_20.text)
        self.assertIn("每页条数", res_20.text)

        # 2) Subsequent request without query param remembers cookie page_size=20
        res_cookie = self.client.request(
            "GET",
            "/dashboard/librarian",
            headers={
                **self._request_headers("admin", "admin-test-password"),
                "cookie": "library_dashboard_page_size=20",
            },
        )
        self.assertEqual(res_cookie.status_code, 200)
        self.assertEqual(res_cookie.text.count('class="badge teal case-state">未回复'), 20)
        self.assertIn('aria-current="true">20</a>', res_cookie.text)

        # 3) Custom page_size=30, inbox_page=2 shows remaining 21 messages
        res_30_p2 = self.client.request(
            "GET",
            "/dashboard/librarian?page_size=30&inbox_page=2",
            headers=self._request_headers("admin", "admin-test-password"),
        )
        self.assertEqual(res_30_p2.status_code, 200)
        self.assertEqual(res_30_p2.text.count('class="badge teal case-state">未回复'), 21)
        self.assertIn("第 2 / 2 页（共 51 个会话）", res_30_p2.text)

        # 4) Cases pagination works in 全部视图 alongside inbox pagination
        res_cases_p2 = self.client.request(
            "GET",
            "/dashboard/librarian?page_size=10&cases_page=2&inbox_page=2",
            headers=self._request_headers("admin", "admin-test-password"),
        )
        self.assertEqual(res_cases_p2.status_code, 200)
        self.assertIn("第 2 / 2 页（共 15 条）", res_cases_p2.text)
        self.assertIn("工单分页测试 #11", res_cases_p2.text)
        self.assertNotIn("工单分页测试 #02", res_cases_p2.text)
        self.assertIn("第 2 / 6 页（共 51 个会话）", res_cases_p2.text)

        # 5) Smooth inbox-fragment endpoint also honors page_size & inbox_page
        frag = self.client.request(
            "GET",
            "/dashboard/librarian/inbox-fragment?page_size=20&inbox_page=3",
            headers=self._request_headers("admin", "admin-test-password"),
        )
        self.assertEqual(frag.status_code, 200)
        self.assertIn('data-inbox-count="11"', frag.text)
        self.assertIn('data-inbox-total="51"', frag.text)
        self.assertIn("第 3 / 3 页（共 51 个会话）", frag.text)

        # 6) Smooth lists-fragment JSON endpoint updates both queue and inbox + persists cookie
        unauth_lists = self.client.request("GET", "/dashboard/librarian/lists-fragment")
        self.assertIn(unauth_lists.status_code, (303, 401))

        import json as _json

        lists_20 = self.client.request(
            "GET",
            "/dashboard/librarian/lists-fragment?page_size=20",
            headers=self._request_headers("admin", "admin-test-password"),
        )
        self.assertEqual(lists_20.status_code, 200)
        self.assertIn("library_dashboard_page_size=20", lists_20.headers.get("set-cookie", ""))
        self.assertEqual(lists_20.headers.get("cache-control"), "no-store")
        payload_20 = _json.loads(lists_20.text)
        self.assertEqual(payload_20["page_size"], 20)
        self.assertIn("普通未结案队列", payload_20["queue_html"])
        self.assertIn("工单分页测试 #01", payload_20["queue_html"])
        self.assertIn('data-inbox-count="20"', payload_20["inbox_html"])
        self.assertIn("第 1 / 3 页（共 51 个会话）", payload_20["inbox_html"])

        # 7) only=queue skips inbox rendering for fast cases pagination
        lists_q2 = self.client.request(
            "GET",
            "/dashboard/librarian/lists-fragment?only=queue&page_size=10&cases_page=2",
            headers=self._request_headers("admin", "admin-test-password"),
        )
        self.assertEqual(lists_q2.status_code, 200)
        payload_q2 = _json.loads(lists_q2.text)
        self.assertEqual(payload_q2["inbox_html"], "")
        self.assertIn("第 2 / 2 页（共 15 条）", payload_q2["queue_html"])
        self.assertIn("工单分页测试 #11", payload_q2["queue_html"])
        self.assertNotIn("工单分页测试 #02", payload_q2["queue_html"])
        self.assertIn('data-page-size="20"', res_20.text)
        self.assertIn("/dashboard/librarian/lists-fragment", res_20.text)

    def test_focus_case_uses_displayed_department_queue_order(self) -> None:
        self.store.create_dashboard_user(
            username="technology_staff", password="technology-test-password", department="technology"
        )
        cases = []
        for idx in range(7):
            case = self.store.create_staff_case(
                account_id="library",
                reader_id=f"focus-reader-{idx}",
                summary=f"部门定位工单 {idx}",
                case_kind="emergency" if idx < 6 else "staff_todo",
                now_epoch=1_796_100_000.0,
            )
            self.store.transfer_staff_case(
                case.case_id,
                expected_department="circulation",
                target_department="technology",
                actor="librarian",
            )
            cases.append(case)

        headers = self._request_headers("technology_staff", "technology-test-password")
        for case in cases[-2:]:
            with self.subTest(case_kind=case.case_kind):
                response = self.client.request(
                    "GET",
                    f"/dashboard/librarian?view=cases&page_size=5&focus_case={case.case_id}",
                    headers=headers,
                )
                self.assertEqual(response.status_code, 200)
                self.assertIn(f'id="case-{case.case_id}"', response.text)
                self.assertIn("第 2 / 2 页（共 7 条）", response.text)
                self.assertNotIn(f'id="case-{cases[0].case_id}"', response.text)

    def test_repeated_feedback_conversion_sends_only_one_receipt(self) -> None:
        content = "建议周末增加自习座位"
        event = self.store.ingest_event(
            {
                "to_user": "library",
                "from_user": "feedback-reader",
                "msg_type": "text",
                "msg_id": "feedback-conversion-receipt",
                "content": content,
            },
            FilterDecision(category="question", reason="test", normalized_text=content),
        )
        headers = {
            **self._request_headers("librarian", "librarian-test-password"),
            "content-type": "application/x-www-form-urlencoded",
            "origin": "https://dashboard.example",
            "sec-fetch-site": "same-origin",
        }
        path = f"/dashboard/librarian/inbox/{event.seq}/to-feedback"
        with mock.patch.object(self.pipeline, "send_text_fn", return_value={"ok": True}) as send_text:
            first = self.client.request("POST", path, headers=headers, body=b"send_receipt=yes")
            repeated = self.client.request("POST", path, headers=headers, body=b"send_receipt=yes")

        self.assertEqual(first.status_code, 303)
        self.assertIn("result=inbox-to-feedback-sent", first.headers["location"])
        self.assertEqual(repeated.status_code, 303)
        self.assertIn("result=inbox-already-feedback", repeated.headers["location"])
        self.assertEqual(send_text.call_count, 1)
        self.assertEqual([row["content"] for row in self.store.list_feedbacks()], [content])

    def test_replying_to_closed_case_reports_that_it_stays_closed(self) -> None:
        self.store.create_dashboard_user(
            username="case_replier", password="reply-test-password", department="circulation",
            permissions=["view_workbench", "reply_reader"],
        )
        event = self.store.list_librarian_inbox(limit=1)[0]
        case = self.store.create_staff_case(
            account_id="official-account", reader_id="reader-50", summary="已结案工单补充说明",
            source_event_seq=event["seq"],
        )
        self.store.close_staff_case(case.case_id, closed_by="librarian")
        headers = {
            **self._request_headers("case_replier", "reply-test-password"),
            "content-type": "application/x-www-form-urlencoded",
            "origin": "https://dashboard.example",
            "sec-fetch-site": "same-origin",
        }
        with mock.patch.object(self.pipeline, "send_text_fn", return_value={"ok": True}) as send_text:
            case_reply = self.client.request(
                "POST", f"/dashboard/librarian/cases/{case.case_id}/reply",
                headers={**headers, "accept": "application/json"},
                body=urlencode({"reply_text": "case followup", "reader_event_snapshot": event["seq"]}).encode(),
            )
            closed_before_inbox_reply = self.store.get_staff_case_with_messages(case.case_id)
            inbox_reply = self.client.request(
                "POST", f"/dashboard/librarian/inbox/{event['seq']}/reply",
                headers=headers, body=b"reply_text=inbox+followup&view=cases&show=all",
            )

        self.assertEqual(case_reply.status_code, 200)
        self.assertTrue(json.loads(case_reply.text)["ok"])
        self.assertIn("工单仍为「已结案」", json.loads(case_reply.text)["message"])
        self.assertEqual(inbox_reply.status_code, 303)
        page = self.client.request("GET", inbox_reply.headers["location"], headers=headers)
        self.assertEqual(page.status_code, 200)
        self.assertIn("微信回复已发送。", page.text)
        self.assertNotIn("工单仍为「已结案」", page.text)
        self.assertEqual(self.store.get_staff_case_with_messages(case.case_id), closed_before_inbox_reply)
        self.assertEqual(self.store.get_staff_case_target(case.case_id)["status"], "closed")
        self.assertEqual(send_text.call_count, 2)

    def test_cjk_500_char_notes_and_sqlite_int_overflow_guards_and_next_encoding(self) -> None:
        base_headers = {
            "content-type": "application/x-www-form-urlencoded",
            "origin": "https://dashboard.example",
            "sec-fetch-site": "same-origin",
        }
        admin_post = {**base_headers, **self._request_headers("admin", "admin-test-password")}
        lib_post = {**base_headers, **self._request_headers("librarian", "librarian-test-password")}

        # 1) 500 CJK chars (~4500 URL-encoded bytes > 4096) succeed in close_case & triage feedback
        cjk_500 = "测" * 500
        case = self.store.create_staff_case(
            account_id="official-account",
            reader_id="openid-cjk-close",
            summary="超长备注结案测试",
            latest_message="请问借阅规则详情？",
        )
        close_resp = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{case.case_id}/close",
            body=urlencode({"confirm": "yes", "resolution_note": cjk_500, "view": "cases"}).encode(),
            headers=lib_post,
        )
        self.assertEqual(close_resp.status_code, 303)
        self.assertEqual(close_resp.headers["location"], "/dashboard/librarian?view=cases&result=closed")

        run_id = self.store.record_triage_run(
            batch_id=1,
            account_id="official-account",
            reader_id="reader-0",
            generation=1,
            clarified_already=False,
            stage_path="tier2_short",
            decision_route="public_qa",
            decision_confidence=0.9,
            decision_duration_ms=200,
            reply_preview="回复摘要",
        )
        fb_resp = self.client.request(
            "POST",
            f"/dashboard/admin/triage/{run_id}/feedback",
            body=urlencode({"expected_route": "ok", "note": cjk_500}).encode(),
            headers=admin_post,
        )
        self.assertEqual(fb_resp.status_code, 303)
        self.assertEqual(fb_resp.headers["location"], "/dashboard/admin?result=triage-saved")

        # 2) Oversized IDs (> 2**63 - 1) return clean 303 invalid instead of OverflowError 500
        huge_id = 2**63
        r1 = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{huge_id}/draft-preset",
            body=urlencode({"view": "cases"}).encode(),
            headers=lib_post,
        )
        self.assertEqual(r1.status_code, 303)
        self.assertIn("result=invalid", r1.headers["location"])

        r2 = self.client.request(
            "POST",
            f"/dashboard/admin/triage/{huge_id}/feedback",
            body=urlencode({"expected_route": "ok", "note": "x"}).encode(),
            headers=admin_post,
        )
        self.assertEqual(r2.status_code, 303)
        self.assertIn("result=invalid", r2.headers["location"])

        r3 = self.client.request(
            "POST",
            f"/dashboard/admin/triage/{huge_id}/draft-preset",
            headers=admin_post,
        )
        self.assertEqual(r3.status_code, 303)
        self.assertIn("result=invalid", r3.headers["location"])

        r4 = self.client.request(
            "POST",
            f"/dashboard/presets/drafts/{huge_id}/save",
            body=urlencode({"intent": "save", "title": "x"}).encode(),
            headers=admin_post,
        )
        self.assertEqual(r4.status_code, 303)
        self.assertIn("result=invalid", r4.headers["location"])

        # 3) Multi-param `next` redirect encodes `?`, `=`, `&` so login form retains all params
        redir = self.client.request(
            "GET",
            "/dashboard/librarian?view=cases&show=all",
            headers={"accept": "text/html"},
        )
        self.assertEqual(redir.status_code, 303)
        loc = redir.headers["location"]
        self.assertEqual(
            loc,
            "/dashboard/login?next=/dashboard/librarian%3Fview%3Dcases%26show%3Dall",
        )
        login_page = self.client.request("GET", loc)
        self.assertEqual(login_page.status_code, 200)
        self.assertIn(
            'name="next" value="/dashboard/librarian?view=cases&amp;show=all"',
            login_page.text,
        )

if __name__ == "__main__":
    unittest.main()
