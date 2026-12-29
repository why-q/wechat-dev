"""Tests for Wave 2 PromptCatalog & PolicyCatalog Dashboard UI, CRUD routes, branding, ZIP import/export, and backup/restore."""

from __future__ import annotations

import html
import re
import unittest
from urllib.parse import urlencode
from support_backend.dashboard_rag import VALID_RAG_TABS
from support_backend.prompts import (
    BASE_CONTEXT_FILENAME,
    MAX_PROMPT_BODY_CHARS,
    REQUIRED_SYSTEM_PROMPT_IDS,
    SYSTEM_PROMPT_MAP,
    render_prompt_markdown,
)

if __package__:
    from tests._dashboard_prompts_policies_fixtures import (
        _DashboardPromptsPoliciesTestsSupport,
    )
else:
    from _dashboard_prompts_policies_fixtures import (
        _DashboardPromptsPoliciesTestsSupport,
    )

class DashboardPromptsPoliciesTests(_DashboardPromptsPoliciesTestsSupport):
    def test_nine_tabs_render_csp_auth_csrf_and_load_warnings(self) -> None:
        self.assertEqual(
            VALID_RAG_TABS,
            frozenset({"all", "tier2", "presets", "templates", "filters", "prompts", "policies", "background", "staged"}),
        )

        # Librarian denied on prompt/policy editor routes.
        for method, path in (
            ("GET", "/dashboard/admin/rag/prompts/edit"),
            ("POST", "/dashboard/admin/rag/prompts/edit"),
            ("GET", "/dashboard/admin/rag/policies/edit"),
            ("POST", "/dashboard/admin/rag/policies/edit"),
        ):
            r = self.client.https_request(method, path, headers=self.librarian_auth)
            self.assertEqual(r.status_code, 403, f"expected 403 for librarian on {method} {path}")

        # CSRF enforced on POST prompt/policy routes.
        for path in (
            "/dashboard/admin/rag/prompts/edit",
            "/dashboard/admin/rag/policies/edit",
        ):
            r = self.client.https_request(
                "POST",
                path,
                body=b"action=validate",
                headers={**self.admin_auth, "content-type": "application/x-www-form-urlencoded"},
            )
            self.assertEqual(r.status_code, 403, f"expected CSRF 403 on {path}")

        # Broken prompt & policy files trigger isolated load warning banner without crashing.
        (self.prompts_dir / "broken_prompt.md").write_text("---\nid: [unclosed\n---\nbody\n", encoding="utf-8")
        (self.policies_dir / "broken_policy.md").write_text("---\nid: [unclosed\n---\nnotes\n", encoding="utf-8")

        for tab_key in ("all", "tier2", "presets", "templates", "filters", "prompts", "policies", "background", "staged"):
            resp = self.client.https_request("GET", "/dashboard/admin/rag", query=f"tab={tab_key}", headers=self.admin_auth)
            self.assertEqual(resp.status_code, 200, f"tab={tab_key} failed")
            self._assert_csp_clean(resp.text, resp.headers)

        all_page = self.client.https_request("GET", "/dashboard/admin/rag", query="tab=all", headers=self.admin_auth)
        for label in ("全部资产", "0. 向量检索", "1. 标准卡片", "固定模板", "过滤规则", "LLM 提示词", "策略规则", "9. 背景资料", "暂存文档"):
            self.assertIn(label, all_page.text)
        self.assertIn("broken_prompt.md", all_page.text)
        self.assertIn("broken_policy.md", all_page.text)
        self.assertIn("+ 新建提示词", all_page.text)
        self.assertIn("+ 新建策略", all_page.text)
        self.assertNotIn("rag-kpi-strip", all_page.text)

        # Search works in prompts & policies tabs.
        p_search = self.client.https_request(
            "GET", "/dashboard/admin/rag", query="tab=prompts&q=tier2_rag_synthesis", headers=self.admin_auth
        )
        self.assertEqual(p_search.status_code, 200)
        self.assertIn("tier2_rag_synthesis", p_search.text)
        self.assertNotIn("eval_semantic_judge", p_search.text)
        self.assertNotIn("prompt_id=clarify_question", p_search.text)

        pol_search = self.client.https_request(
            "GET", "/dashboard/admin/rag", query="tab=policies&q=site_branding", headers=self.admin_auth
        )
        self.assertEqual(pol_search.status_code, 200)
        self.assertIn("site_branding", pol_search.text)
        self.assertNotIn("learned_guardrails", pol_search.text)

    def test_base_context_editor_fallback_validation_save_and_conflict(self) -> None:
        path = "/dashboard/admin/rag/prompts/edit"
        query = "prompt_id=BASE.md&tab=prompts"
        runtime_base = self.prompts_dir / BASE_CONTEXT_FILENAME
        runtime_base.unlink(missing_ok=True)
        default = (self.seed_assets_dir / "prompts" / BASE_CONTEXT_FILENAME).read_text(encoding="utf-8-sig").strip()
        reloads = self.responder.prompt_reloads

        def editor_content(page: str) -> str:
            textarea = re.search(r'<textarea\b[^>]*\bname="markdown_content"[^>]*>(.*?)</textarea>', page, re.DOTALL)
            self.assertIsNotNone(textarea)
            return html.unescape(textarea.group(1)).strip()

        tab = self.client.https_request("GET", "/dashboard/admin/rag", query="tab=prompts", headers=self.admin_auth)
        self.assertEqual(tab.status_code, 200)
        self.assertIn(f'href="{path}?{query}"', html.unescape(tab.text))
        denied = self.client.https_request("GET", path, query=query, headers=self.librarian_auth)
        self.assertEqual(denied.status_code, 403)
        editor = self.client.https_request("GET", path, query=query, headers=self.admin_auth)
        self.assertEqual(editor.status_code, 200)
        self.assertEqual(editor_content(editor.text), default)
        self.assertFalse(runtime_base.exists())
        revision = _editor_revision(editor.text)

        def save(markdown: str, headers: dict[str, str]):
            return self.client.https_request(
                "POST", path,
                body=urlencode({
                    "mode": "edit", "action": "save", "prompt_id": BASE_CONTEXT_FILENAME,
                    "tab": "prompts", "revision": revision, "markdown_content": markdown,
                }).encode("utf-8"),
                headers=headers,
            )

        custom = "# 自定义馆情\n\n- **总馆** & 分馆\n"
        no_origin = {**self.admin_auth, "content-type": "application/x-www-form-urlencoded"}
        self.assertEqual(save(custom, no_origin).status_code, 403)
        for label, invalid in (("blank", " \n\t"), ("over limit", "a" * (MAX_PROMPT_BODY_CHARS + 1))):
            with self.subTest(label=label):
                self.assertEqual(save(invalid, self.admin_post_headers).status_code, 422)
                self.assertFalse(runtime_base.exists())
                self.assertEqual(self.responder.prompt_reloads, reloads)

        saved = save(custom, self.admin_post_headers)
        self.assertEqual(saved.status_code, 303)
        self.assertIn("result=base-context-saved", saved.headers["location"])
        self.assertEqual(runtime_base.read_text(encoding="utf-8"), custom)
        self.assertEqual(self.responder.prompt_reloads, reloads + 1)
        self.assertEqual(self.responder.prompt_catalog.base_context, custom.strip())

        draft = "# 陈旧草稿\n\n- 保留 **这段** & 原文"
        conflict = save(draft, self.admin_post_headers)
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(editor_content(conflict.text), draft)
        self.assertEqual(runtime_base.read_text(encoding="utf-8"), custom)
        self.assertEqual(self.responder.prompt_reloads, reloads + 1)
        self.assertEqual(self.responder.prompt_catalog.base_context, custom.strip())

    def test_prompt_crud_validation_protection_reset_delete_and_reload(self) -> None:
        # Prompts tab lists all 8 system slots and never shows delete button for system slots.
        prompts_tab = self.client.https_request("GET", "/dashboard/admin/rag", query="tab=prompts", headers=self.admin_auth)
        self.assertEqual(prompts_tab.status_code, 200)
        self._assert_csp_clean(prompts_tab.text, prompts_tab.headers)
        for pid in REQUIRED_SYSTEM_PROMPT_IDS:
            self.assertIn(pid, prompts_tab.text)
        self.assertNotIn('<input type="hidden" name="action" value="delete">', prompts_tab.text)

        # Editor GET pages (create + edit) pass CSP.
        r_get_create = self.client.https_request(
            "GET", "/dashboard/admin/rag/prompts/edit", query="mode=create&tab=prompts", headers=self.admin_auth
        )
        self.assertEqual(r_get_create.status_code, 200)
        self._assert_csp_clean(r_get_create.text, r_get_create.headers)

        r_get_edit = self.client.https_request(
            "GET", "/dashboard/admin/rag/prompts/edit", query="prompt_id=tier2_rag_synthesis&tab=prompts", headers=self.admin_auth
        )
        self.assertEqual(r_get_edit.status_code, 200)
        self._assert_csp_clean(r_get_edit.text, r_get_edit.headers)

        # Reject missing placeholder on tier2_rag_synthesis (422) and missing key on tier1_decision (422).
        bad_tier2_md = render_prompt_markdown(
            prompt_id="tier2_rag_synthesis",
            title="Tier 2 知识检索答案综合提示词",
            slot="tier2_rag_synthesis",
            required=True,
            enabled=True,
            body="Only {source_count} and {question} without context_text/extra_ctx/clarify_rule",
            extra_meta=SYSTEM_PROMPT_MAP["tier2_rag_synthesis"].default_extra_meta,
        )
        r_bad_t2 = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/prompts/edit",
            body=urlencode(
                {
                    "mode": "edit",
                    "prompt_id": "tier2_rag_synthesis",
                    "tab": "prompts",
                    "action": "save",
                    "revision": _editor_revision(r_get_edit.text),
                    "markdown_content": bad_tier2_md,
                }
            ).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_bad_t2.status_code, 422)
        self.assertIn("{context_text}", r_bad_t2.text)

        bad_t1_meta = dict(SYSTEM_PROMPT_MAP["tier1_decision"].default_extra_meta)
        bad_route = dict(bad_t1_meta["route_criteria"])
        bad_route.pop("emergency", None)
        bad_t1_meta["route_criteria"] = bad_route
        bad_t1_md = render_prompt_markdown(
            prompt_id="tier1_decision",
            title="Tier 1b 路由与预设决策提示词",
            slot="tier1_decision",
            required=True,
            enabled=True,
            body=SYSTEM_PROMPT_MAP["tier1_decision"].default_body,
            extra_meta=bad_t1_meta,
        )
        r_bad_t1 = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/prompts/edit",
            body=urlencode(
                {
                    "mode": "edit",
                    "prompt_id": "tier1_decision",
                    "tab": "prompts",
                    "action": "save",
                    "revision": self._asset_revision("prompts", prompt_id="tier1_decision"),
                    "markdown_content": bad_t1_md,
                }
            ).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_bad_t1.status_code, 422)
        self.assertIn("emergency", r_bad_t1.text)

        # Valid edit of clarify_question -> saves, reloads responder, logs prompt.updated, shows 已修改 + 恢复默认.
        custom_clarify = "您好！请补充您想咨询的具体校区或服务名称（不超过45字，无链接）。"
        good_clarify_md = render_prompt_markdown(
            prompt_id="clarify_question",
            title="模糊咨询澄清提问提示词",
            slot="clarify_question",
            required=True,
            enabled=True,
            description="已自定义澄清提示词",
            body=custom_clarify,
        )
        r_save = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/prompts/edit",
            body=urlencode(
                {
                    "mode": "edit",
                    "prompt_id": "clarify_question",
                    "tab": "prompts",
                    "action": "save",
                    "revision": self._asset_revision("prompts", prompt_id="clarify_question"),
                    "markdown_content": good_clarify_md,
                }
            ).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_save.status_code, 303)
        self.assertIn("result=prompt-saved", r_save.headers["location"])
        self.assertEqual(self.responder.prompt_reloads, 1)
        self.assertEqual(self.responder.prompt_catalog.get_prompt_text("clarify_question"), custom_clarify)

        tab_mod = self.client.https_request("GET", "/dashboard/admin/rag", query="tab=prompts", headers=self.admin_auth)
        self.assertIn("已修改", tab_mod.text)
        self.assertIn("恢复默认", tab_mod.text)

        # System prompt delete MUST be refused with prompt-protected!
        for sys_pid in ("clarify_question", "tier1_decision", "eval_semantic_judge"):
            r_del_sys = self.client.https_request(
                "POST",
                "/dashboard/admin/rag/prompts/edit",
                body=urlencode({"prompt_id": sys_pid, "tab": "prompts", "action": "delete"}).encode("utf-8"),
                headers=self.admin_post_headers,
            )
            self.assertEqual(r_del_sys.status_code, 303)
            self.assertIn("result=prompt-protected", r_del_sys.headers["location"])
            self.assertTrue((self.prompts_dir / f"{sys_pid}.md").is_file())

        # Reset clarify_question back to default.
        r_reset = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/prompts/edit",
            body=urlencode({"prompt_id": "clarify_question", "tab": "prompts", "action": "reset"}).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_reset.status_code, 303)
        self.assertIn("result=prompt-reset", r_reset.headers["location"])
        self.assertFalse(self.responder.prompt_catalog.is_overridden("clarify_question"))
        self.assertEqual(self.responder.prompt_reloads, 2)

        # Create, edit, and delete a custom prompt!
        custom_prompt_md = render_prompt_markdown(
            prompt_id="custom_guide_prompt",
            title="自定义导览提示词",
            slot="custom",
            required=False,
            enabled=True,
            description="用于专题导览助手",
            body="请礼貌介绍新馆阅览室分布。",
        )
        r_create = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/prompts/edit",
            body=urlencode(
                {"mode": "create", "tab": "prompts", "action": "create", "markdown_content": custom_prompt_md}
            ).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_create.status_code, 303)
        self.assertIn("result=prompt-created", r_create.headers["location"])
        self.assertIsNotNone(self.responder.prompt_catalog.get("custom_guide_prompt"))

        # Custom prompt shows delete confirm in tab=prompts.
        tab_with_custom = self.client.https_request("GET", "/dashboard/admin/rag", query="tab=prompts", headers=self.admin_auth)
        self.assertIn('name="prompt_id" value="custom_guide_prompt"', tab_with_custom.text)

        r_del_custom = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/prompts/edit",
            body=urlencode({"prompt_id": "custom_guide_prompt", "tab": "prompts", "action": "delete"}).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_del_custom.status_code, 303)
        self.assertIn("result=prompt-deleted", r_del_custom.headers["location"])
        self.assertIsNone(self.responder.prompt_catalog.get("custom_guide_prompt"))

        # Verify audit logs recorded.
        events = {getattr(item, "event", None) for item in self.store.query_system_logs(limit=50)["items"]}
        for ev in ("prompt.updated", "prompt.reset", "prompt.created", "prompt.deleted"):
            self.assertIn(ev, events)

if __name__ == "__main__":
    from test_dashboard_prompts_policies_policy_editor import DashboardPromptsPoliciesTestsPolicyEditor as _DashboardPromptsPoliciesTestsPolicyEditor
    from test_dashboard_prompts_policies_backup_restore import DashboardPromptsPoliciesTestsBackupRestore as _DashboardPromptsPoliciesTestsBackupRestore
    unittest.main()
