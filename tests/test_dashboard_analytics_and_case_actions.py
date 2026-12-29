from __future__ import annotations

import unittest
from urllib.parse import urlencode
from support_backend.filters import FilterDecision

if __package__:
    from tests._dashboard_fixtures import (
        _DashboardRouteTestsSupport,
    )
else:
    from _dashboard_fixtures import (
        _DashboardRouteTestsSupport,
    )

class DashboardRouteTestsAnalyticsAndCaseActions(_DashboardRouteTestsSupport):
    def test_live_charts_inline_css_and_librarian_case_closure_flow(self):
        case = self.store.create_staff_case(
            account_id="official-account",
            reader_id="openid-secret-case",
            summary="借阅证遗失补办",
            latest_message="请问借阅证丢了怎么挂失？",
            case_kind="staff_todo",
        )
        self.store.ingest_event(
            {
                "to_user": "official-account",
                "from_user": "openid-secret-fb",
                "msg_type": "text",
                "msg_id": "fb-msg-1",
                "content": "建议三楼增加电源插座",
            },
            FilterDecision(category="feedback", reason="suggestion", normalized_text="建议三楼增加电源插座"),
        )
        self.store.ingest_event(
            {
                "to_user": "official-account",
                "from_user": "openid-menu-click",
                "msg_type": "event",
                "event": "VIEW",
                "content": "",
            },
            FilterDecision(category="unsupported", reason="event", normalized_text=""),
        )
        self.store.record_triage_run(
            batch_id=1,
            account_id="official-account",
            reader_id="reader-0",
            generation=1,
            clarified_already=False,
            stage_path="tier2_short",
            decision_route="public_qa",
            decision_confidence=0.91,
            decision_duration_ms=1380,
            section_title="借阅规则 <测试>",
            reply_preview="短答",
        )

        self.store.enroll_allowlist(
            account_id="official-account",
            reader_id="openid-demo-1",
            source="admin",
        )
        admin = self.client.request(
            "GET",
            "/dashboard/admin",
            headers=self._request_headers("admin", "admin-test-password"),
        )
        self.assertEqual(admin.status_code, 200)
        self.assertIn("<style>", admin.text)
        self.assertIn("近 7 日入站趋势", admin.text)
        self.assertIn("问答分流路径", admin.text)
        self.assertIn("最近分诊路由审计", admin.text)
        self.assertIn("Tier 2 短答", admin.text)
        self.assertIn("借阅规则 &lt;测试&gt;", admin.text)
        self.assertIn("1380ms", admin.text)
        self.assertIn("已剔除菜单/事件推送 1 条", admin.text)
        self.assertIn("<svg", admin.text)
        self.assertIn("script-src 'sha256-", admin.headers["content-security-policy"])
        self.assertIn("allowlist-select-all", admin.text)
        self.assertIn("trash-confirm", admin.text)

        lib_csp = self.client.request(
            "GET",
            "/dashboard/librarian",
            headers=self._request_headers("librarian", "librarian-test-password"),
        )
        self.assertIn("script-src 'sha256-", lib_csp.headers["content-security-policy"])

        css = self.client.request("GET", "/dashboard/static/dashboard.css")
        self.assertEqual(css.status_code, 200)
        self.assertIn(".view-tabs", css.text)

        lib_cases = self.client.request(
            "GET",
            "/dashboard/librarian?view=cases",
            headers=self._request_headers("librarian", "librarian-test-password"),
        )
        self.assertEqual(lib_cases.status_code, 200)
        self.assertIn("借阅证遗失补办", lib_cases.text)
        self.assertIn(f"/dashboard/librarian/cases/{case.case_id}/close", lib_cases.text)
        self.assertNotIn("openid-secret-case", lib_cases.text)
        self.assertNotIn("Reader 50", lib_cases.text)

        lib_fb = self.client.request(
            "GET",
            "/dashboard/librarian?view=feedback",
            headers=self._request_headers("librarian", "librarian-test-password"),
        )
        self.assertEqual(lib_fb.status_code, 200)
        self.assertIn("建议三楼增加电源插座", lib_fb.text)
        self.assertNotIn("openid-secret-fb", lib_fb.text)

        base_headers = {
            "content-type": "application/x-www-form-urlencoded",
            "origin": "https://dashboard.example",
            "sec-fetch-site": "same-origin",
        }
        cross_origin = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{case.case_id}/close",
            body=urlencode({"confirm": "yes", "resolution_note": "已回复"}).encode(),
            headers={
                **base_headers,
                "origin": "https://evil.example",
                **self._request_headers("librarian", "librarian-test-password"),
            },
        )
        self.assertEqual(cross_origin.status_code, 403)

        missing_confirm = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{case.case_id}/close",
            body=urlencode({"resolution_note": "未勾选确认", "view": "cases"}).encode(),
            headers={**base_headers, **self._request_headers("librarian", "librarian-test-password")},
        )
        self.assertEqual(missing_confirm.status_code, 303)
        self.assertIn("result=invalid", missing_confirm.headers["location"])
        self.assertEqual(len(self.store.list_staff_cases(status="open")), 1)

        closed = self.client.request(
            "POST",
            f"/dashboard/librarian/cases/{case.case_id}/close",
            body=urlencode({"confirm": "yes", "resolution_note": "已在后台指引 <挂失>", "view": "cases"}).encode(),
            headers={**base_headers, **self._request_headers("librarian", "librarian-test-password")},
        )
        self.assertEqual(closed.status_code, 303)
        self.assertEqual(closed.headers["location"], "/dashboard/librarian?view=cases&result=closed")
        self.assertEqual(len(self.store.list_staff_cases(status="open")), 0)

        after = self.client.request(
            "GET",
            "/dashboard/librarian?view=cases&result=closed",
            headers=self._request_headers("librarian", "librarian-test-password"),
        )
        self.assertEqual(after.status_code, 200)
        self.assertIn("工单已标记结案", after.text)
        self.assertIn("已在后台指引 &lt;挂失&gt;", after.text)
        self.assertNotIn("<挂失>", after.text)

    def test_admin_triage_reply_shows_full_text_and_recovers_only_unambiguous_history(self):
        prefix = "图书馆开馆时间。" * 20
        self.assertEqual(len(prefix), 160)
        run = dict(batch_id=1, account_id="official-account", reader_id="reader-0",
                   generation=1, clarified_already=False, stage_path="tier2_long")
        self.store.record_triage_run(**run, reply_preview=prefix + "\n新回复 <末段>")
        self.store.record_triage_run(**run, reply_preview=prefix)
        outbound = dict(account_id="official-account", reader_id="reader-0", trigger_kind="tier2_long",
                        trigger_ref_id=1, delivery_mode="shadow", status="shadow")
        for change in ({"reader_id": "reader-1"}, {"account_id": "other"}, {"trigger_ref_id": 2},
                       {"trigger_kind": "staff_dashboard_reply"}, {"now_epoch": 1}):
            self.store.record_outbound_reply(**(outbound | change), content=prefix + "无关回复")
        self.store.record_outbound_reply(**outbound, content=prefix + "历史末段")
        page = self.client.request(
            "GET", "/dashboard/admin", headers=self._request_headers("admin", "admin-test-password")
        )
        self.assertIn(prefix + "\n新回复 &lt;末段&gt;", page.text)
        self.assertIn(prefix + "历史末段", page.text)
        self.assertNotIn("无关回复", page.text)
        self.assertNotIn("reply_preview", self.store.dashboard_admin_analytics()["recent_triage_runs"][0])

        self.store.record_outbound_reply(**outbound, content=prefix + "另一条回复")
        runs = self.store.dashboard_admin_analytics(include_triage_content=True)["recent_triage_runs"]
        self.assertEqual(runs[0]["reply_preview"], prefix)
        self.assertEqual(runs[1]["reply_preview"], prefix + "\n新回复 <末段>")

    def test_admin_triage_feedback_and_draft_preset_flow(self) -> None:
        ing = self.store.ingest_event(
            {
                "to_user": "official-account",
                "from_user": "reader_triage",
                "msg_type": "text",
                "msg_id": "m_triage_1",
                "content": "静音舱怎么预约",
            },
            FilterDecision(category="question", reason="question", normalized_text="静音舱怎么预约"),
        )
        assert ing.batch is not None
        run_id = self.store.record_triage_run(
            batch_id=ing.batch.batch_id,
            account_id="official-account",
            reader_id="reader_triage",
            generation=1,
            clarified_already=False,
            stage_path="tier2_error_fallback",
            decision_route="public_qa",
            decision_preset_id="",
            decision_confidence=0.81,
            decision_duration_ms=920,
            preset_id="",
            source_url="",
            section_title="",
            reply_preview="暂时无法解答，已转人工。",
            staff_case_id=None,
        )
        base_headers = {
            "content-type": "application/x-www-form-urlencoded",
            "origin": "https://dashboard.example",
            "sec-fetch-site": "same-origin",
        }
        save_fb = self.client.request(
            "POST",
            f"/dashboard/admin/triage/{run_id}/feedback",
            body=urlencode({"expected_route": "corpus_gap", "note": "需补充静音舱预约说明"}).encode(),
            headers={**base_headers, **self._request_headers("admin", "admin-test-password")},
        )
        self.assertEqual(save_fb.status_code, 303)
        self.assertEqual(save_fb.headers["location"], "/dashboard/admin?result=triage-saved")

        admin = self.client.request(
            "GET",
            "/dashboard/admin?result=triage-saved",
            headers=self._request_headers("admin", "admin-test-password"),
        )
        self.assertEqual(admin.status_code, 200)
        self.assertIn("静音舱怎么预约", admin.text)
        self.assertIn("需补充静音舱预约说明", admin.text)
        self.assertIn("已标注", admin.text)

        draft_res = self.client.request(
            "POST",
            f"/dashboard/admin/triage/{run_id}/draft-preset",
            headers={**base_headers, **self._request_headers("admin", "admin-test-password")},
        )
        self.assertEqual(draft_res.status_code, 303)
        self.assertIn("/dashboard/presets?tab=draft", draft_res.headers["location"])
        drafts = self.store.list_preset_drafts(status="draft")
        self.assertEqual(len(drafts), 1)
        self.assertEqual(drafts[0]["source_question"], "静音舱怎么预约")

if __name__ == "__main__":
    unittest.main()
