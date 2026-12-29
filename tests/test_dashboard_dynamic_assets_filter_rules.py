from __future__ import annotations

import json
import unittest
from urllib.parse import urlencode
from support_backend.assets_migration import (
    EVAL_CASES_FILENAME,
    is_category_seeded,
    migrate_runtime_assets,
)
from support_backend.eval_workspace import EvalWorkspace
from support_backend.filter_rules import FilterRuleCatalog, render_filter_rule_markdown

if __package__:
    from tests._dashboard_dynamic_assets_fixtures import (
        _DashboardDynamicAssetsTestsSupport,
        _editor_revision,
    )
else:
    from _dashboard_dynamic_assets_fixtures import (
        _DashboardDynamicAssetsTestsSupport,
        _editor_revision,
    )

class DashboardDynamicAssetsTestsFilterRules(_DashboardDynamicAssetsTestsSupport):
    def test_filter_rules_crud_redos_live_tester_and_regression_gate(self) -> None:
        # Live tester JSON endpoint (both active catalog and unsaved draft) does not touch DB.
        db_before = self.store.history_table_counts()
        json_headers = {
            **self.admin_post_headers,
            "accept": "application/json",
            "x-requested-with": "fetch",
        }
        r_q = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/filters/test",
            body=urlencode({"sample_text": "借一本消防急救的书"}).encode("utf-8"),
            headers=json_headers,
        )
        self.assertEqual(r_q.status_code, 200)
        d_q = json.loads(r_q.text)
        self.assertTrue(d_q["ok"])
        self.assertEqual(d_q["category"], "question")
        self.assertFalse(d_q["is_closing_ack"])

        r_em = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/filters/test",
            body=urlencode({"sample_text": "有人晕倒了"}).encode("utf-8"),
            headers=json_headers,
        )
        d_em = json.loads(r_em.text)
        self.assertEqual(d_em["category"], "emergency")

        # Unsaved draft tester applies draft without modifying disk!
        draft_md = (
            "---\n"
            'id: "custom_draft_test"\n'
            'title: "草稿试测"\n'
            'category: "invalid"\n'
            'reason: "draft_test_reason"\n'
            "priority: 15\n"
            "enabled: true\n"
            "patterns:\n"
            '  - "^测试草稿暗号$"\n'
            "---\n"
        )
        r_draft = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/filters/test",
            body=urlencode({"sample_text": "测试草稿暗号", "draft_markdown": draft_md}).encode("utf-8"),
            headers=json_headers,
        )
        d_draft = json.loads(r_draft.text)
        self.assertTrue(d_draft["ok"])
        self.assertTrue(d_draft["draft_applied"])
        self.assertEqual(d_draft["category"], "invalid")
        self.assertEqual(d_draft["reason"], "draft_test_reason")
        self.assertFalse((self.filters_dir / "custom_draft_test.md").exists())
        self.assertEqual(self.store.history_table_counts(), db_before)

        # Plain non-JS form fallback returns 200 HTML with result rendered inline.
        r_plain = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/filters/test",
            body=urlencode({"sample_text": "有人晕倒了", "tab": "filters"}).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_plain.status_code, 200)
        self._assert_csp_clean(r_plain.text, r_plain.headers)
        self.assertIn("emergency", r_plain.text)

        # ReDoS pattern rejected with 422!
        redos_md = (
            "---\n"
            'id: "bad_redos"\n'
            'title: "危险正则"\n'
            'category: "invalid"\n'
            'reason: "bad"\n'
            "priority: 60\n"
            "enabled: true\n"
            "patterns:\n"
            '  - "(a+)+$"\n'
            "---\n"
        )
        r_redos = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/filters/edit",
            body=urlencode(
                {"mode": "create", "tab": "filters", "action": "create", "markdown_content": redos_md}
            ).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_redos.status_code, 422)
        self.assertIn("nested_quantifier_forbidden", r_redos.text)

        # Deterministic eval regression gate blocks disabling `emergency_safety`!
        broken_emergency = (
            "---\n"
            'id: "emergency_safety"\n'
            'title: "安全与医疗突发紧急事件"\n'
            'category: "emergency"\n'
            'reason: "safety_or_medical_keyword"\n'
            "priority: 30\n"
            "enabled: false\n"
            "patterns:\n"
            '  - "救命"\n'
            "---\n"
        )
        emergency_editor = self.client.https_request(
            "GET", "/dashboard/admin/rag/filters/edit", query="rule_id=emergency_safety", headers=self.admin_auth
        )
        r_blocked = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/filters/edit",
            body=urlencode(
                {
                    "mode": "edit",
                    "rule_id": "emergency_safety",
                    "tab": "filters",
                    "action": "save",
                    "revision": _editor_revision(emergency_editor.text),
                    "markdown_content": broken_emergency,
                }
            ).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_blocked.status_code, 422)
        self.assertIn("eval_054", r_blocked.text)
        self.assertIn('name="skip_regression"', r_blocked.text)
        # Rule remains enabled on disk!
        self.assertTrue(FilterRuleCatalog.from_dir(self.filters_dir).get("emergency_safety").enabled)

        # Toggling high-risk `emergency_trapped` off is also blocked by regression gate!
        r_tog_block = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/filters/edit",
            body=urlencode({"rule_id": "emergency_trapped", "tab": "filters", "action": "toggle"}).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_tog_block.status_code, 303)
        self.assertIn("result=filter-regression-blocked", r_tog_block.headers["location"])

        # Explicit skip_regression=1 allows admin override, then reset restores seed default!
        r_override = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/filters/edit",
            body=urlencode(
                {
                    "mode": "edit",
                    "rule_id": "emergency_safety",
                    "tab": "filters",
                    "action": "save",
                    "revision": _editor_revision(r_blocked.text),
                    "skip_regression": "1",
                    "markdown_content": broken_emergency,
                }
            ).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_override.status_code, 303)
        self.assertIn("result=filter-saved", r_override.headers["location"])
        self.assertFalse(self.responder.filter_rule_catalog.get("emergency_safety").enabled)

        r_reset_flt = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/filters/edit",
            body=urlencode({"rule_id": "emergency_safety", "tab": "filters", "action": "reset"}).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_reset_flt.status_code, 303)
        self.assertIn("result=filter-reset", r_reset_flt.headers["location"])
        self.assertTrue(self.responder.filter_rule_catalog.get("emergency_safety").enabled)

        # Create, toggle, and delete a custom low-risk filter rule!
        r_create_flt = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/filters/edit",
            body=urlencode(
                {"mode": "create", "tab": "filters", "action": "create", "markdown_content": draft_md}
            ).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_create_flt.status_code, 303)
        self.assertIn("result=filter-created", r_create_flt.headers["location"])
        self.assertIsNotNone(self.responder.filter_rule_catalog.get("custom_draft_test"))

        r_tog_custom = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/filters/edit",
            body=urlencode({"rule_id": "custom_draft_test", "tab": "filters", "action": "toggle"}).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_tog_custom.status_code, 303)
        self.assertIn("result=filter-toggled-off", r_tog_custom.headers["location"])
        self.assertFalse(self.responder.filter_rule_catalog.get("custom_draft_test").enabled)

        r_del_custom = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/filters/edit",
            body=urlencode({"rule_id": "custom_draft_test", "tab": "filters", "action": "delete"}).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_del_custom.status_code, 303)
        self.assertIn("result=filter-deleted", r_del_custom.headers["location"])
        self.assertIsNone(self.responder.filter_rule_catalog.get("custom_draft_test"))

    def test_filter_regression_accepts_auto_seeded_runtime_bank(self) -> None:
        self.assertTrue(is_category_seeded(self.runtime_root, "eval"))
        self.assertTrue((self.runtime_root / "eval" / EVAL_CASES_FILENAME).is_file())
        rule_id = "emergency_safety"
        rule = FilterRuleCatalog.from_dir(self.filters_dir).get(rule_id)
        rule_path = self.filters_dir / f"{rule_id}.md"
        rule_path.write_text(render_filter_rule_markdown(rule, enabled=False), encoding="utf-8")

        response = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/filters/edit",
            body=urlencode({"rule_id": rule_id, "action": "toggle"}).encode(),
            headers=self.admin_post_headers,
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("result=filter-toggled-on", response.headers["location"])
        self.assertTrue(self.responder.filter_rule_catalog.get(rule_id).enabled)

    def test_filter_regression_blocks_create_when_initial_eval_seed_is_missing(self) -> None:
        runtime_root = self.root / "unseeded-runtime"
        seed_root = self.root / "unavailable-seed-assets"
        migrate_runtime_assets(
            runtime_root=runtime_root,
            seed_assets_dir=seed_root,
            categories=("eval",),
        )
        self.assertFalse(is_category_seeded(runtime_root, "eval"))
        self.app.state.eval_workspace = EvalWorkspace(
            static_cases_path=seed_root / "eval" / EVAL_CASES_FILENAME,
            runtime_dir=runtime_root / "eval",
            corpus_dir=self.static_corpus_dir,
            index_dir=self.runtime_index_dir,
        )
        markdown = render_filter_rule_markdown(
            rule_id="custom_emergency", category="emergency", title="紧急求助",
            reason="emergency_test", exact_tokens=("测试紧急呼叫",),
        )
        response = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/filters/edit",
            body=urlencode({"mode": "create", "action": "create", "markdown_content": markdown}).encode(),
            headers=self.admin_post_headers,
        )
        self.assertEqual(response.status_code, 422)
        self.assertIn("评测题库文件缺失", response.text)
        self.assertFalse((self.filters_dir / "custom_emergency.md").exists())
        self.assertEqual(self.responder.filter_reloads, 0)

    def test_filter_regression_blocks_unavailable_runtime_bank(self) -> None:
        cases_path = self.runtime_root / "eval" / EVAL_CASES_FILENAME
        rule_id = "emergency_safety"
        rule = FilterRuleCatalog.from_dir(self.filters_dir).get(rule_id)
        rule_path = self.filters_dir / f"{rule_id}.md"
        form = {"rule_id": rule_id, "markdown_content": rule_path.read_text(encoding="utf-8")}
        disabled_rule = render_filter_rule_markdown(rule, enabled=False).encode()
        rule_path.write_bytes(disabled_rule)
        editor = self.client.https_request(
            "GET", "/dashboard/admin/rag/filters/edit", query=urlencode({"rule_id": rule_id}), headers=self.admin_auth
        )
        form["revision"] = _editor_revision(editor.text)

        cases_path.unlink()
        migrate_runtime_assets(
            runtime_root=self.runtime_root,
            seed_assets_dir=self.seed_assets_dir,
            categories=("eval",),
        )
        self.assertFalse(cases_path.exists())

        for cases, reason in (
            (None, "评测题库文件缺失"),
            (b"{broken JSON\n", "评测题库无法读取或格式错误"),
            (b"", "评测题库没有用例"),
        ):
            with self.subTest(reason=reason):
                if cases is not None:
                    cases_path.write_bytes(cases)
                for action in ("validate", "save"):
                    response = self.client.https_request(
                        "POST",
                        "/dashboard/admin/rag/filters/edit",
                        body=urlencode({**form, "action": action}).encode(),
                        headers=self.admin_post_headers,
                    )
                    self.assertEqual(response.status_code, 422)
                    self.assertIn(reason, response.text)
                    self.assertIn('name="skip_regression"', response.text)
                toggle = self.client.https_request(
                    "POST",
                    "/dashboard/admin/rag/filters/edit",
                    body=urlencode({"rule_id": rule_id, "action": "toggle"}).encode(),
                    headers=self.admin_post_headers,
                )
                self.assertEqual(toggle.status_code, 303)
                self.assertIn("result=filter-regression-unavailable", toggle.headers["location"])
                path, query = toggle.headers["location"].split("?", 1)
                notice = self.client.https_request("GET", path, query=query, headers=self.admin_auth)
                self.assertEqual(notice.status_code, 200)
                self.assertIn("评测题库不可用", notice.text)
                self.assertEqual(rule_path.read_bytes(), disabled_rule)
                self.assertEqual(self.responder.filter_reloads, 0)
                if cases is None:
                    self.assertFalse(cases_path.exists())
                else:
                    self.assertEqual(cases_path.read_bytes(), cases)

        save_override = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/filters/edit",
            body=urlencode({**form, "action": "save", "skip_regression": "1"}).encode(),
            headers=self.admin_post_headers,
        )
        self.assertEqual(save_override.status_code, 303)
        self.assertIn("result=filter-saved", save_override.headers["location"])
        self.assertTrue(self.responder.filter_rule_catalog.get(rule_id).enabled)
        rule_path.write_bytes(disabled_rule)
        toggle_override = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/filters/edit",
            body=urlencode({"rule_id": rule_id, "action": "toggle", "skip_regression": "1"}).encode(),
            headers=self.admin_post_headers,
        )
        self.assertEqual(toggle_override.status_code, 303)
        self.assertIn("result=filter-toggled-on", toggle_override.headers["location"])
        self.assertTrue(FilterRuleCatalog.from_dir(self.filters_dir).get(rule_id).enabled)

    def test_builtin_filter_rule_delete_is_rejected(self) -> None:
        path = self.filters_dir / "emergency_safety.md"
        before = path.read_bytes()
        deleted = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/filters/edit",
            body=urlencode({"rule_id": "emergency_safety", "action": "delete", "skip_regression": "1"}).encode(),
            headers=self.admin_post_headers,
        )
        self.assertEqual(deleted.status_code, 303)
        self.assertIn("result=filter-protected", deleted.headers["location"])
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.responder.filter_reloads, 0)

        notice = self.client.https_request(
            "GET", "/dashboard/admin/rag", query="tab=filters&result=filter-protected",
            headers=self.admin_auth,
        )
        self.assertEqual(notice.status_code, 200)
        self.assertIn("内置过滤规则不能移除", notice.text)

    def test_missing_builtin_filter_rule_shows_recovery_and_can_be_reset(self) -> None:
        path = self.filters_dir / "emergency_safety.md"
        path.unlink()
        (self.filters_dir / "custom_spam.md").write_text(render_filter_rule_markdown(
            rule_id="custom_spam", category="invalid", exact_tokens=("广告暗号",),
        ), encoding="utf-8")

        query = "tab=filters&q=emergency_safety"
        fallback = self.client.https_request("GET", "/dashboard/admin/rag", query=query, headers=self.admin_auth)
        self.assertEqual(fallback.status_code, 200)
        self.assertIn("已使用默认规则", fallback.text)
        self.assertIn("安全与医疗突发紧急事件", fallback.text)
        self.assertIn('name="action" value="reset"', fallback.text)
        self.assertNotIn('name="action" value="delete"', fallback.text)

        custom = self.client.https_request(
            "GET", "/dashboard/admin/rag", query="tab=filters&q=custom_spam", headers=self.admin_auth,
        )
        self.assertEqual(custom.status_code, 200)
        self.assertIn('name="action" value="delete"', custom.text)

        seed_filters = self.root / "broken_seed" / "filters"
        seed_filters.mkdir(parents=True)
        (seed_filters / path.name).write_bytes(b"\xff")
        self.responder.seed_assets_dir = seed_filters.parent
        reset = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/filters/edit",
            body=urlencode({"rule_id": "emergency_safety", "action": "reset"}).encode(),
            headers=self.admin_post_headers,
        )
        self.assertEqual(reset.status_code, 303)
        self.assertIn("result=filter-reset", reset.headers["location"])
        self.assertEqual(self.responder.filter_reloads, 1)
        self.assertTrue(self.responder.filter_rule_catalog.match_emergency("图书馆着火了")[0])
        restored = self.client.https_request("GET", "/dashboard/admin/rag", query=query, headers=self.admin_auth)
        self.assertEqual(restored.status_code, 200)
        self.assertNotIn("已使用默认规则", restored.text)

if __name__ == "__main__":
    unittest.main()
