"""Tests for Wave 2 PromptCatalog & PolicyCatalog Dashboard UI, CRUD routes, branding, ZIP import/export, and backup/restore."""

from __future__ import annotations

import base64
import hashlib
import html
import io
import json
import re
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode
import zipfile

from fastapi import FastAPI

from relay_receiver import RelayEventStore
from support_backend.assets_migration import migrate_runtime_assets
from support_backend.dashboard import create_dashboard_router
from support_backend.dashboard_rag import VALID_RAG_TABS
from support_backend.db import SupportStore
from support_backend.filter_rules import FilterRuleCatalog
from support_backend.filters import FilterDecision
from support_backend.pipeline import SupportPipeline
from support_backend.policies import (
    REQUIRED_SYSTEM_POLICY_IDS,
    SYSTEM_POLICY_MAP,
    PolicyCatalog,
    render_policy_markdown,
)
from support_backend.presets import PresetCatalog
from support_backend.prompts import (
    BASE_CONTEXT_FILENAME,
    MAX_PROMPT_BODY_CHARS,
    REQUIRED_SYSTEM_PROMPT_IDS,
    SYSTEM_PROMPT_MAP,
    PromptCatalog,
    render_prompt_markdown,
)
from support_backend.rag_pipeline import RagPromotionManager
from support_backend.templates import TemplateCatalog
from tests.test_history_restore_transaction import _make_asset_backup

try:
    from tests.test_dashboard_rag import _HttpsASGIClient, _editor_revision, _multipart_body
except ImportError:
    from test_dashboard_rag import _HttpsASGIClient, _editor_revision, _multipart_body


_PUBLIC_ORIGIN = "https://dashboard.example.test"
_SCRIPT_BLOCK_RE = re.compile(r"<script(?:\s[^>]*)?>(.*?)</script>", re.IGNORECASE | re.DOTALL)
_INLINE_HANDLER_RE = re.compile(r"<[^>]+\s+on(?:click|change|submit|input|error|load)\s*=", re.IGNORECASE)


def _basic_header(username: str, password: str) -> str:
    encoded = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {encoded}"


def _make_zip_bytes(entries: dict[str, bytes], *, symlink_entries: dict[str, bytes] | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
        for name, data in (symlink_entries or {}).items():
            info = zipfile.ZipInfo(name)
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(info, data)
    return buf.getvalue()


class _FakeResponder:
    """Test double exposing prompt & policy catalog hooks alongside other asset catalogs."""

    def __init__(
        self,
        *,
        corpus_dir: Path,
        dynamic_corpus_dir: Path,
        dynamic_presets_dir: Path,
        templates_dir: Path,
        filters_dir: Path,
        prompts_dir: Path,
        policies_dir: Path,
        seed_assets_dir: Path,
        index_dir: Path,
    ) -> None:
        self.corpus_dir = corpus_dir
        self.dynamic_corpus_dir = dynamic_corpus_dir
        self.dynamic_presets_dir = dynamic_presets_dir
        self.templates_dir = templates_dir
        self.filters_dir = filters_dir
        self.prompts_dir = prompts_dir
        self.policies_dir = policies_dir
        self.seed_assets_dir = seed_assets_dir
        self.knowledge_responder = SimpleNamespace(index_dir=index_dir)
        self.preset_catalog = PresetCatalog.from_dir(dynamic_presets_dir, is_dynamic=True)
        self.template_catalog = TemplateCatalog.from_dir(templates_dir)
        self.filter_rule_catalog = FilterRuleCatalog.from_dir(filters_dir)
        self.prompt_catalog = PromptCatalog.from_dir(prompts_dir)
        self.policy_catalog = PolicyCatalog.from_dir(policies_dir)

        self.preset_reloads = 0
        self.template_reloads = 0
        self.filter_reloads = 0
        self.prompt_reloads = 0
        self.policy_reloads = 0

    def reload_presets(self) -> PresetCatalog:
        self.preset_catalog = PresetCatalog.from_dir(self.dynamic_presets_dir, is_dynamic=True)
        self.preset_reloads += 1
        return self.preset_catalog

    def reload_templates(self) -> TemplateCatalog:
        self.template_catalog = TemplateCatalog.from_dir(self.templates_dir)
        self.template_reloads += 1
        return self.template_catalog

    def get_template_catalog(self) -> TemplateCatalog:
        return self.template_catalog

    def reload_filter_rules(self) -> FilterRuleCatalog:
        self.filter_rule_catalog = FilterRuleCatalog.from_dir(self.filters_dir)
        self.filter_reloads += 1
        return self.filter_rule_catalog

    def get_filter_rule_catalog(self) -> FilterRuleCatalog:
        return self.filter_rule_catalog

    def reload_prompts(self) -> PromptCatalog:
        self.prompt_catalog = PromptCatalog.from_dir(self.prompts_dir)
        self.prompt_reloads += 1
        return self.prompt_catalog

    def get_prompt_catalog(self) -> PromptCatalog:
        return self.prompt_catalog

    def reload_policies(self) -> PolicyCatalog:
        self.policy_catalog = PolicyCatalog.from_dir(self.policies_dir)
        self.policy_reloads += 1
        return self.policy_catalog

    def get_policy_catalog(self) -> PolicyCatalog:
        return self.policy_catalog


class DashboardPromptsPoliciesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)

        self.static_corpus_dir = self.root / "static_corpus"
        self.static_corpus_dir.mkdir()
        (self.static_corpus_dir / "0. 常见问题.md").write_text(
            '---\ntitle: "常见问题"\nsource: "https://www.lib.stu.edu.cn/faq"\n---\n\n'
            "## 借阅规则\n\n本科生最多可借 20 册图书。\n",
            encoding="utf-8",
        )
        (self.static_corpus_dir / "1. 开馆时间.md").write_text(
            "---\n"
            'id: "opening-hours"\n'
            'title: "开馆时间"\n'
            "aliases:\n"
            '  - "几点开门"\n'
            'applicability: "仅适用于询问常规开闭馆时间说明"\n'
            "---\n"
            "每天 8:00-22:30 开放。\n",
            encoding="utf-8",
        )
        (self.static_corpus_dir / "9. 本馆简介.md").write_text(
            '---\ntitle: "本馆简介"\nsource: "https://www.lib.stu.edu.cn/about"\n---\n\n'
            "汕头大学图书馆建于 1983 年。\n",
            encoding="utf-8",
        )

        self.runtime_root = self.root / "runtime"
        self.runtime_root.mkdir()
        self.dynamic_corpus_dir = self.runtime_root / "corpus"
        self.dynamic_presets_dir = self.runtime_root / "presets"
        self.templates_dir = self.runtime_root / "templates"
        self.filters_dir = self.runtime_root / "filters"
        self.prompts_dir = self.runtime_root / "prompts"
        self.policies_dir = self.runtime_root / "policies"
        self.runtime_index_dir = self.runtime_root / "index_v2"
        self.staged_dir = self.runtime_root / "articles"
        self.runtime_index_dir.mkdir()
        self.staged_dir.mkdir()

        self.seed_assets_dir = Path(__file__).resolve().parents[1] / "data" / "seed-assets"
        migrate_runtime_assets(
            runtime_root=self.runtime_root,
            static_corpus_dir=self.static_corpus_dir,
            dynamic_corpus_dir=self.dynamic_corpus_dir,
            dynamic_presets_dir=self.dynamic_presets_dir,
            templates_dir=self.templates_dir,
            filters_dir=self.filters_dir,
            seed_assets_dir=self.seed_assets_dir,
        )

        # Materialize canonical system prompts and policies in runtime dirs.
        self.prompts_dir.mkdir(parents=True, exist_ok=True)
        for doc in PromptCatalog.from_dir(None).prompts:
            (self.prompts_dir / f"{doc.prompt_id}.md").write_text(doc.raw_markdown, encoding="utf-8")
        self.policies_dir.mkdir(parents=True, exist_ok=True)
        for doc in PolicyCatalog.default().policies:
            (self.policies_dir / f"{doc.policy_id}.md").write_text(doc.raw_markdown, encoding="utf-8")

        self.store = SupportStore(self.runtime_root / "support.sqlite")
        self.pipeline = SupportPipeline(self.store)
        self.responder = _FakeResponder(
            corpus_dir=self.static_corpus_dir,
            dynamic_corpus_dir=self.dynamic_corpus_dir,
            dynamic_presets_dir=self.dynamic_presets_dir,
            templates_dir=self.templates_dir,
            filters_dir=self.filters_dir,
            prompts_dir=self.prompts_dir,
            policies_dir=self.policies_dir,
            seed_assets_dir=self.seed_assets_dir,
            index_dir=self.runtime_index_dir,
        )

        self.rebuild_calls: list[dict[str, object]] = []

        def fake_build_index(corpus_dir: Path, index_dir: Path, dynamic_corpus_dir: Path | None = None):
            self.rebuild_calls.append(
                {
                    "corpus_dir": Path(corpus_dir),
                    "index_dir": Path(index_dir),
                    "dynamic_corpus_dir": Path(dynamic_corpus_dir) if dynamic_corpus_dir else None,
                }
            )
            return 2, 4

        self.manager = RagPromotionManager(
            corpus_dir=self.static_corpus_dir,
            dynamic_corpus_dir=self.dynamic_corpus_dir,
            runtime_index_dir=self.runtime_index_dir,
            staged_dir=self.staged_dir,
            build_index_fn=fake_build_index,
            reload_index_fn=lambda _: True,
        )

        self.app = FastAPI()
        self.app.state.support_pipeline = self.pipeline
        self.app.state.support_responder = self.responder
        self.app.state.article_store = SimpleNamespace(root_dir=self.staged_dir)
        self.app.state.rag_promotion_manager = self.manager
        self.app.include_router(
            create_dashboard_router(
                admin_password="admin-long-password",
                librarian_password="librarian-long-password",
                public_origin=_PUBLIC_ORIGIN,
            )
        )
        self.client = _HttpsASGIClient(self.app)
        self.admin_auth = {"authorization": _basic_header("admin", "admin-long-password")}
        self.librarian_auth = {"authorization": _basic_header("librarian", "librarian-long-password")}
        self.admin_post_headers = {
            **self.admin_auth,
            "origin": _PUBLIC_ORIGIN,
            "content-type": "application/x-www-form-urlencoded",
        }

    def tearDown(self) -> None:
        self.manager.wait_for_idle(timeout=5.0)
        self.store.close()
        self.tmpdir.cleanup()

    def _assert_csp_clean(self, html_text: str, headers: dict[str, str]) -> None:
        csp = headers.get("content-security-policy", "")
        self.assertIn("script-src 'sha256-", csp)
        self.assertEqual(headers.get("cache-control"), "no-store")
        for match in _SCRIPT_BLOCK_RE.finditer(html_text):
            digest = base64.b64encode(hashlib.sha256(match.group(1).encode("utf-8")).digest()).decode("ascii")
            self.assertIn(f"'sha256-{digest}'", csp, "Inline <script> block missing SHA-256 hash in CSP")
        html_without_scripts = _SCRIPT_BLOCK_RE.sub("", html_text)
        self.assertIsNone(
            _INLINE_HANDLER_RE.search(html_without_scripts),
            "Found inline HTML event handler attribute in SSR HTML",
        )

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

    def _asset_revision(self, tab: str, **query: str) -> str:
        editor = self.client.https_request(
            "GET", f"/dashboard/admin/rag/{tab}/edit", query=urlencode(query), headers=self.admin_auth
        )
        self.assertEqual(editor.status_code, 200)
        return _editor_revision(editor.text)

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

    def test_direct_upload_zip_auto_import_and_scoped_export_prompts_policies(self) -> None:
        # 1) Direct upload with target_layer=prompts and target_layer=policies
        good_prompt_md = render_prompt_markdown(
            prompt_id="uploaded_prompt_one",
            title="直接上传提示词",
            slot="custom",
            required=False,
            enabled=True,
            body="直接上传测试提示词正文。",
        ).encode("utf-8")
        bad_prompt_md = "---\nid: \"bad\"\ntitle: \"缺失正文\"\n---\n".encode("utf-8")
        mp_p, ct_p = _multipart_body(
            {"target_layer": "prompts", "tab": "prompts"},
            [
                ("files", "uploaded_prompt_one.md", good_prompt_md),
                ("files", "bad_prompt.md", bad_prompt_md),
            ],
        )
        r_up_p = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/upload",
            body=mp_p,
            headers={**self.admin_auth, "origin": _PUBLIC_ORIGIN, "content-type": ct_p},
        )
        self.assertEqual(r_up_p.status_code, 303)
        self.assertIn("result=imported", r_up_p.headers["location"])
        self.assertIn("saved=1", r_up_p.headers["location"])
        self.assertIn("skipped=1", r_up_p.headers["location"])
        self.assertIsNotNone(self.responder.prompt_catalog.get("uploaded_prompt_one"))

        good_policy_md = render_policy_markdown(
            policy_id="uploaded_policy_one",
            title="直接上传策略",
            slot="custom",
            required=False,
            enabled=True,
            config={"patterns": [r"^直接上传策略词$"]},
        ).encode("utf-8")
        bad_policy_md = render_policy_markdown(
            policy_id="bad_redos_upload",
            title="危险正则上传",
            slot="custom",
            required=False,
            enabled=True,
            config={"patterns": [r"(a+)+$"]},
        ).encode("utf-8")
        mp_pol, ct_pol = _multipart_body(
            {"target_layer": "policies", "tab": "policies"},
            [
                ("files", "uploaded_policy_one.md", good_policy_md),
                ("files", "bad_policy.md", bad_policy_md),
            ],
        )
        r_up_pol = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/upload",
            body=mp_pol,
            headers={**self.admin_auth, "origin": _PUBLIC_ORIGIN, "content-type": ct_pol},
        )
        self.assertEqual(r_up_pol.status_code, 303)
        self.assertIn("result=imported", r_up_pol.headers["location"])
        self.assertIn("saved=1", r_up_pol.headers["location"])
        self.assertIn("skipped=1", r_up_pol.headers["location"])
        self.assertIsNotNone(self.responder.policy_catalog.get("uploaded_policy_one"))
        self.assertIsNone(self.responder.policy_catalog.get("bad_redos_upload"))

        # 2) ZIP auto-import using both directory path (`prompts/`, `policies/`) and YAML key auto-detection!
        zip_bundle = _make_zip_bytes(
            {
                "prompts/zip_dir_prompt.md": render_prompt_markdown(
                    prompt_id="zip_dir_prompt",
                    title="ZIP目录提示词",
                    slot="custom",
                    required=False,
                    enabled=True,
                    body="来自 ZIP prompts/ 目录的提示词。",
                ).encode("utf-8"),
                "policies/zip_dir_policy.md": render_policy_markdown(
                    policy_id="zip_dir_policy",
                    title="ZIP目录策略",
                    slot="custom",
                    required=False,
                    enabled=True,
                    config={"patterns": [r"^目录策略$"]},
                ).encode("utf-8"),
                # No directory prefix: auto-detect via YAML keys!
                "clarify_question.md": render_prompt_markdown(
                    prompt_id="clarify_question",
                    title="模糊咨询澄清提问提示词",
                    slot="clarify_question",
                    required=True,
                    enabled=True,
                    body="请通过一句话补充校区或问题详情（ZIP自动更新）。",
                ).encode("utf-8"),
                "yaml_detected_policy.md": render_policy_markdown(
                    policy_id="yaml_detected_policy",
                    title="YAML识别策略",
                    slot="custom",
                    required=False,
                    enabled=True,
                    config={"patterns": [r"^自动识别正则$"]},
                ).encode("utf-8"),
            }
        )
        mp_zip, ct_zip = _multipart_body(
            {"target_layer": "auto", "tab": "all"},
            [("files", "prompts-policies.zip", zip_bundle)],
        )
        r_zip = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/upload",
            body=mp_zip,
            headers={**self.admin_auth, "origin": _PUBLIC_ORIGIN, "content-type": ct_zip},
        )
        self.assertEqual(r_zip.status_code, 303)
        self.assertIn("result=imported", r_zip.headers["location"])
        self.assertIn("saved=4", r_zip.headers["location"])
        self.assertIsNotNone(self.responder.prompt_catalog.get("zip_dir_prompt"))
        self.assertIsNotNone(self.responder.policy_catalog.get("zip_dir_policy"))
        self.assertIsNotNone(self.responder.policy_catalog.get("yaml_detected_policy"))
        self.assertEqual(
            self.responder.prompt_catalog.get_prompt_text("clarify_question"),
            "请通过一句话补充校区或问题详情（ZIP自动更新）。",
        )

        # 3) Scoped export for prompts, policies, and all!
        for scope, expected_prefix, expected_member, forbidden_prefix in (
            ("prompts", "prompts/", "prompts/tier1_decision.md", "policies/"),
            ("policies", "policies/", "policies/site_branding.md", "prompts/"),
        ):
            r_exp = self.client.https_request(
                "GET", "/dashboard/admin/rag/export", query=f"scope={scope}", headers=self.admin_auth
            )
            self.assertEqual(r_exp.status_code, 200)
            self.assertEqual(r_exp.headers.get("cache-control"), "no-store")
            with zipfile.ZipFile(io.BytesIO(r_exp.body), "r") as zf:
                names = set(zf.namelist())
            self.assertIn(expected_member, names)
            self.assertTrue(all(n.startswith(expected_prefix) for n in names))
            self.assertFalse(any(n.startswith(forbidden_prefix) for n in names))

        r_all = self.client.https_request(
            "GET", "/dashboard/admin/rag/export", query="scope=all", headers=self.admin_auth
        )
        self.assertEqual(r_all.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(r_all.body), "r") as zf:
            all_names = set(zf.namelist())
        self.assertIn("prompts/zip_dir_prompt.md", all_names)
        self.assertIn("policies/zip_dir_policy.md", all_names)
        self.assertIn("templates/greeting.md", all_names)
        self.assertIn("filters/emergency_safety.md", all_names)

    def test_history_backup_and_restore_preserves_prompts_and_policies(self) -> None:
        # Customize one prompt and one policy (site_branding) before backup.
        custom_clarify = "备份前自定义的澄清提问提示词。"
        (self.prompts_dir / "clarify_question.md").write_text(
            render_prompt_markdown(
                prompt_id="clarify_question",
                title="模糊咨询澄清提问提示词",
                slot="clarify_question",
                required=True,
                enabled=True,
                body=custom_clarify,
            ),
            encoding="utf-8",
        )
        custom_brand_cfg = dict(SYSTEM_POLICY_MAP["site_branding"].default_config)
        custom_brand_cfg["site_name"] = "备份前定制品牌名"
        (self.policies_dir / "site_branding.md").write_text(
            render_policy_markdown(
                policy_id="site_branding",
                title="站点品牌与引用模板",
                slot="site_branding",
                required=True,
                enabled=True,
                config=custom_brand_cfg,
            ),
            encoding="utf-8",
        )
        self.responder.reload_prompts()
        self.responder.reload_policies()

        backup_resp = self.client.https_request(
            "POST",
            "/dashboard/admin/history/backup",
            body=urlencode({"include_assets": "yes"}).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(backup_resp.status_code, 200)
        self.assertEqual(backup_resp.headers.get("cache-control"), "no-store")
        backup_zip_bytes = backup_resp.body
        with zipfile.ZipFile(io.BytesIO(backup_zip_bytes), "r") as zf:
            names = set(zf.namelist())
            manifest = json.loads(zf.read("backup-manifest.json").decode("utf-8"))
        self.assertTrue(manifest["includes_assets"])
        self.assertIn("assets/prompts/clarify_question.md", names)
        self.assertIn("assets/prompts/BASE.md", names)
        self.assertIn("assets/policies/site_branding.md", names)

        # Overwrite prompt & policy on disk after backup.
        (self.prompts_dir / "clarify_question.md").write_text(
            render_prompt_markdown(
                prompt_id="clarify_question",
                title="模糊咨询澄清提问提示词",
                slot="clarify_question",
                required=True,
                enabled=True,
                body="被临时覆盖的澄清词",
            ),
            encoding="utf-8",
        )
        tmp_brand_cfg = dict(SYSTEM_POLICY_MAP["site_branding"].default_config)
        tmp_brand_cfg["site_name"] = "临时被覆盖品牌"
        (self.policies_dir / "site_branding.md").write_text(
            render_policy_markdown(
                policy_id="site_branding",
                title="站点品牌与引用模板",
                slot="site_branding",
                required=True,
                enabled=True,
                config=tmp_brand_cfg,
            ),
            encoding="utf-8",
        )
        self.responder.reload_prompts()
        self.responder.reload_policies()

        mp_restore, ct_restore = _multipart_body(
            {"confirm": "yes", "restore_assets": "yes"},
            [("backup_file", "backup.zip", backup_zip_bytes)],
        )
        reloads_prm_before = self.responder.prompt_reloads
        reloads_pol_before = self.responder.policy_reloads
        r_restore = self.client.https_request(
            "POST",
            "/dashboard/admin/history/restore",
            body=mp_restore,
            headers={**self.admin_auth, "origin": _PUBLIC_ORIGIN, "content-type": ct_restore},
        )
        self.assertEqual(r_restore.status_code, 303)
        self.assertIn("result=history-restored", r_restore.headers["location"])
        self.manager.wait_for_idle(timeout=5.0)
        self.assertEqual(self.responder.prompt_catalog.get_prompt_text("clarify_question"), custom_clarify)
        self.assertEqual(self.responder.policy_catalog.site_branding.site_name, "备份前定制品牌名")
        self.assertGreater(self.responder.prompt_reloads, reloads_prm_before)
        self.assertGreater(self.responder.policy_reloads, reloads_pol_before)

        # Seed distinct post-restore live DB, media, relay, and prompt/policy state before rejecting corrupt asset ZIP!
        relay_store = RelayEventStore(self.runtime_root / "relay-events.jsonl")
        relay_store.record_event({"msg_id": "live-relay-after-restore", "content": "live"}, client_ip="127.0.0.1")
        self.app.state.relay_store = relay_store
        self.store.ingest_event(
            {
                "to_user": "official-acct",
                "from_user": "reader-live-policy",
                "msg_type": "text",
                "msg_id": "live-msg-after-restore",
                "content": "恢复后的新增读者咨询",
            },
            FilterDecision(category="question", reason="normal", normalized_text="恢复后的新增读者咨询"),
        )
        assert self.store.media_store is not None
        live_png = b"\x89PNG\r\n\x1a\n" + b"P" * 48
        live_stored = self.store.media_store.save_bytes(live_png)
        self.store.create_outbound_image_attachment(
            account_id="official-acct",
            reader_id="reader-live-policy",
            mime_type=live_stored.mime_type,
            byte_size=live_stored.byte_size,
            storage_name=live_stored.storage_name,
            sha256=live_stored.sha256,
            fetch_status="ready",
        )
        live_brand_cfg = dict(SYSTEM_POLICY_MAP["site_branding"].default_config)
        live_brand_cfg["site_name"] = "当前线上品牌名"
        (self.policies_dir / "site_branding.md").write_text(
            render_policy_markdown(
                policy_id="site_branding",
                title="站点品牌与引用模板",
                slot="site_branding",
                required=True,
                enabled=True,
                config=live_brand_cfg,
            ),
            encoding="utf-8",
        )
        self.responder.reload_policies()
        expected_counts = self.store.history_table_counts()
        expected_relay_snap = relay_store.snapshot_bytes()
        expected_media_files = self.store.media_store.list_existing_files()

        # Reject corrupt prompt/policy asset in backup ZIP without touching live DB/media/relay/assets!
        with zipfile.ZipFile(io.BytesIO(backup_zip_bytes), "r") as orig:
            entries = {info.filename: orig.read(info.filename) for info in orig.infolist() if not info.is_dir()}
        entries["assets/policies/evil_redos.md"] = render_policy_markdown(
            policy_id="evil_redos",
            title="恶意正则",
            slot="custom",
            required=False,
            enabled=True,
            config={"patterns": [r"(a+)+$"]},
        ).encode("utf-8")
        bad_zip = _make_asset_backup(entries)
        mp_bad, ct_bad = _multipart_body(
            {"confirm": "yes", "restore_assets": "yes"},
            [("backup_file", "bad.zip", bad_zip)],
        )
        r_bad_restore = self.client.https_request(
            "POST",
            "/dashboard/admin/history/restore",
            body=mp_bad,
            headers={**self.admin_auth, "origin": _PUBLIC_ORIGIN, "content-type": ct_bad},
        )
        self.assertEqual(r_bad_restore.status_code, 303)
        self.assertIn("result=history-restore-corrupt", r_bad_restore.headers["location"])
        self.assertEqual(self.store.history_table_counts(), expected_counts)
        with self.store._lock:
            live_row = self.store._conn.execute(
                "SELECT content FROM inbound_events WHERE msg_id = ?", ("live-msg-after-restore",)
            ).fetchone()
        self.assertIsNotNone(live_row)
        self.assertEqual(live_row["content"], "恢复后的新增读者咨询")
        self.assertEqual(self.store.media_store.list_existing_files(), expected_media_files)
        self.assertEqual(self.store.media_store.read_bytes(live_stored.storage_name), live_png)
        self.assertEqual(relay_store.snapshot_bytes(), expected_relay_snap)
        self.assertEqual(self.responder.policy_catalog.site_branding.site_name, "当前线上品牌名")


if __name__ == "__main__":
    unittest.main()
