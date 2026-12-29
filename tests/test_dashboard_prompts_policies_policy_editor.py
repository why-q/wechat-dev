from __future__ import annotations

import unittest
from urllib.parse import urlencode
from support_backend.policies import (
    REQUIRED_SYSTEM_POLICY_IDS,
    SYSTEM_POLICY_MAP,
    render_policy_markdown,
)

if __package__:
    from tests._dashboard_prompts_policies_fixtures import (
        _DashboardPromptsPoliciesTestsSupport,
    )
else:
    from _dashboard_prompts_policies_fixtures import (
        _DashboardPromptsPoliciesTestsSupport,
    )

class DashboardPromptsPoliciesTestsPolicyEditor(_DashboardPromptsPoliciesTestsSupport):
    def test_policy_crud_redos_bounds_citation_protection_reset_delete_and_reload(self) -> None:
        # Policies tab renders all 4 system slots without delete button.
        pol_tab = self.client.https_request("GET", "/dashboard/admin/rag", query="tab=policies", headers=self.admin_auth)
        self.assertEqual(pol_tab.status_code, 200)
        self._assert_csp_clean(pol_tab.text, pol_tab.headers)
        for pid in REQUIRED_SYSTEM_POLICY_IDS:
            self.assertIn(pid, pol_tab.text)
        self.assertNotIn('<input type="hidden" name="action" value="delete">', pol_tab.text)

        # GET editor pages pass CSP.
        for q in ("mode=create&tab=policies", "policy_id=site_branding&tab=policies"):
            r = self.client.https_request("GET", "/dashboard/admin/rag/policies/edit", query=q, headers=self.admin_auth)
            self.assertEqual(r.status_code, 200)
            self._assert_csp_clean(r.text, r.headers)

        # Reject ReDoS regex in learned_guardrails (422).
        learned_revision = self._asset_revision("policies", policy_id="learned_guardrails")
        bad_redos_cfg = dict(SYSTEM_POLICY_MAP["learned_guardrails"].default_config)
        bad_redos_cfg["personal_case_patterns"] = [r"(a+)+$"]
        bad_redos_md = render_policy_markdown(
            policy_id="learned_guardrails",
            title="自学习规则护栏",
            slot="learned_guardrails",
            required=True,
            enabled=True,
            config=bad_redos_cfg,
        )
        r_redos = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/policies/edit",
            body=urlencode(
                {
                    "mode": "edit",
                    "policy_id": "learned_guardrails",
                    "tab": "policies",
                    "action": "save",
                    "revision": learned_revision,
                    "markdown_content": bad_redos_md,
                }
            ).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_redos.status_code, 422)
        self.assertIn("nested_quantifier_forbidden", r_redos.text)

        # Reject invalid bounds (max_pattern_len < min_pattern_len) (422).
        bad_bounds_cfg = dict(SYSTEM_POLICY_MAP["learned_guardrails"].default_config)
        bad_bounds_cfg["min_pattern_len"] = 10
        bad_bounds_cfg["max_pattern_len"] = 5
        bad_bounds_md = render_policy_markdown(
            policy_id="learned_guardrails",
            title="自学习规则护栏",
            slot="learned_guardrails",
            required=True,
            enabled=True,
            config=bad_bounds_cfg,
        )
        r_bounds = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/policies/edit",
            body=urlencode(
                {
                    "mode": "edit",
                    "policy_id": "learned_guardrails",
                    "tab": "policies",
                    "action": "save",
                    "revision": learned_revision,
                    "markdown_content": bad_bounds_md,
                }
            ).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_bounds.status_code, 422)
        self.assertIn("max_pattern_len", r_bounds.text)

        # Reject missing citation placeholder in site_branding (422).
        bad_brand_cfg = dict(SYSTEM_POLICY_MAP["site_branding"].default_config)
        bad_brand_cfg["long_citation_with_section"] = "请参考 {source_url}。"
        bad_brand_md = render_policy_markdown(
            policy_id="site_branding",
            title="站点品牌与引用模板",
            slot="site_branding",
            required=True,
            enabled=True,
            config=bad_brand_cfg,
        )
        r_cite = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/policies/edit",
            body=urlencode(
                {
                    "mode": "edit",
                    "policy_id": "site_branding",
                    "tab": "policies",
                    "action": "save",
                    "revision": self._asset_revision("policies", policy_id="site_branding"),
                    "markdown_content": bad_brand_md,
                }
            ).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_cite.status_code, 422)
        self.assertIn("{section_title}", r_cite.text)

        # Valid edit of learned_guardrails -> saves, reloads, accesses property without ()!
        good_cfg = dict(SYSTEM_POLICY_MAP["learned_guardrails"].default_config)
        good_cfg["max_pattern_len"] = 24
        good_md = render_policy_markdown(
            policy_id="learned_guardrails",
            title="自学习规则护栏",
            slot="learned_guardrails",
            required=True,
            enabled=True,
            config=good_cfg,
        )
        r_save = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/policies/edit",
            body=urlencode(
                {
                    "mode": "edit",
                    "policy_id": "learned_guardrails",
                    "tab": "policies",
                    "action": "save",
                    "revision": learned_revision,
                    "markdown_content": good_md,
                }
            ).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_save.status_code, 303)
        self.assertIn("result=policy-saved", r_save.headers["location"])
        self.assertEqual(self.responder.policy_reloads, 1)
        self.assertEqual(self.responder.policy_catalog.learned_guardrails.max_pattern_len, 24)

        # System policy delete MUST be refused with policy-protected!
        for sys_pol_id in REQUIRED_SYSTEM_POLICY_IDS:
            r_del_sys = self.client.https_request(
                "POST",
                "/dashboard/admin/rag/policies/edit",
                body=urlencode({"policy_id": sys_pol_id, "tab": "policies", "action": "delete"}).encode("utf-8"),
                headers=self.admin_post_headers,
            )
            self.assertEqual(r_del_sys.status_code, 303)
            self.assertIn("result=policy-protected", r_del_sys.headers["location"])
            self.assertTrue((self.policies_dir / f"{sys_pol_id}.md").is_file())

        # Reset learned_guardrails back to default.
        r_reset = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/policies/edit",
            body=urlencode({"policy_id": "learned_guardrails", "tab": "policies", "action": "reset"}).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_reset.status_code, 303)
        self.assertIn("result=policy-reset", r_reset.headers["location"])
        self.assertFalse(self.responder.policy_catalog.is_overridden("learned_guardrails"))

        # Create & delete custom policy rule!
        custom_pol_md = render_policy_markdown(
            policy_id="custom_demo_policy",
            title="自定义测试策略",
            slot="custom",
            required=False,
            enabled=True,
            config={"patterns": [r"^测试策略词$"]},
            notes="自定义策略说明",
        )
        r_create = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/policies/edit",
            body=urlencode(
                {"mode": "create", "tab": "policies", "action": "create", "markdown_content": custom_pol_md}
            ).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_create.status_code, 303)
        self.assertIn("result=policy-created", r_create.headers["location"])
        self.assertIsNotNone(self.responder.policy_catalog.get("custom_demo_policy"))

        r_del = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/policies/edit",
            body=urlencode({"policy_id": "custom_demo_policy", "tab": "policies", "action": "delete"}).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_del.status_code, 303)
        self.assertIn("result=policy-deleted", r_del.headers["location"])
        self.assertIsNone(self.responder.policy_catalog.get("custom_demo_policy"))

        events = {getattr(item, "event", None) for item in self.store.query_system_logs(limit=50)["items"]}
        for ev in ("policy.updated", "policy.reset", "policy.created", "policy.deleted"):
            self.assertIn(ev, events)

    def test_live_site_branding_reflected_across_dashboard_login_and_corpus_starter(self) -> None:
        custom_brand_cfg = {
            "site_name": "东海岸智能读者助手",
            "organization_name": "东海岸新馆服务中心",
            "footer_brand": "东海岸图书馆技术支持部",
            "login_title": "东海岸智能读者助手 · 登录平台",
            "default_source_url": "https://east.lib.stu.edu.cn/docs",
            "long_citation_with_section": "详情见 {source_url} 的「{section_title}」。",
            "long_citation_url_only": "详情见 {source_url}。",
        }
        brand_md = render_policy_markdown(
            policy_id="site_branding",
            title="站点品牌与引用模板",
            slot="site_branding",
            required=True,
            enabled=True,
            config=custom_brand_cfg,
        )
        r_save = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/policies/edit",
            body=urlencode(
                {
                    "mode": "edit",
                    "policy_id": "site_branding",
                    "tab": "policies",
                    "action": "save",
                    "revision": self._asset_revision("policies", policy_id="site_branding"),
                    "markdown_content": brand_md,
                }
            ).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_save.status_code, 303)
        self.assertIn("result=policy-saved", r_save.headers["location"])
        self.assertEqual(self.responder.policy_catalog.site_branding.site_name, "东海岸智能读者助手")

        # Dashboard pages reflect live header/org/footer branding immediately.
        for path in ("/dashboard/admin/rag", "/dashboard/admin", "/dashboard/librarian"):
            page = self.client.https_request("GET", path, headers=self.admin_auth)
            self.assertEqual(page.status_code, 200)
            self.assertIn("东海岸智能读者助手", page.text)
            self.assertIn("东海岸新馆服务中心", page.text)
            self.assertIn("东海岸图书馆技术支持部", page.text)

        # Login page reflects live login_title, site_name, organization_name.
        login_page = self.client.https_request("GET", "/dashboard/login")
        self.assertEqual(login_page.status_code, 200)
        self.assertIn("<title>东海岸智能读者助手 · 登录平台</title>", login_page.text)
        self.assertIn("东海岸智能读者助手", login_page.text)
        self.assertIn("东海岸新馆服务中心", login_page.text)

        # Creating a new 0. corpus doc pre-fills default_source_url from live site_branding!
        corpus_create = self.client.https_request(
            "GET", "/dashboard/admin/rag/corpus/edit", query="mode=create&prefix=0&tab=tier2", headers=self.admin_auth
        )
        self.assertEqual(corpus_create.status_code, 200)
        self.assertIn("https://east.lib.stu.edu.cn/docs", corpus_create.text)

if __name__ == "__main__":
    unittest.main()
