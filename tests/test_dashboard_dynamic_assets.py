"""Comprehensive tests for Wave 2 Dashboard dynamic Markdown assets CRUD, live filter tester,
ZIP import/export, TemplateCatalog sync, and history backup/restore asset integration."""

from __future__ import annotations

import asyncio
import base64
import contextvars
import fcntl
import hashlib
import inspect
import io
import json
import os
import re
import sqlite3
import stat
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode
import zipfile

import httpx
from fastapi import FastAPI

from relay_receiver import RelayEventStore
from support_backend import dashboard as dashboard_module
from support_backend.asset_restore import pending_corpus_index_rebuild
from support_backend.assets_migration import EVAL_CASES_FILENAME, is_category_seeded, migrate_runtime_assets
from support_backend.dashboard import create_dashboard_router
from support_backend.db import SupportStore
from support_backend.eval_workspace import EvalWorkspace
from support_backend.filter_rules import FilterRuleCatalog, render_filter_rule_markdown
from support_backend.filters import FilterDecision
from support_backend.knowledge import KnowledgeError, list_tier2_source_files
from support_backend.pipeline import SupportPipeline
from support_backend.presets import PresetCatalog
from support_backend.rag_pipeline import RagPromotionManager
from support_backend.templates import TemplateCatalog, render_template_markdown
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
    """Test double exposing Wave 2 responder runtime asset hooks and reload counters."""

    def __init__(
        self,
        *,
        corpus_dir: Path,
        dynamic_corpus_dir: Path,
        dynamic_presets_dir: Path,
        templates_dir: Path,
        filters_dir: Path,
        seed_assets_dir: Path,
        index_dir: Path,
    ) -> None:
        self.corpus_dir = corpus_dir
        self.dynamic_corpus_dir = dynamic_corpus_dir
        self.dynamic_presets_dir = dynamic_presets_dir
        self.templates_dir = templates_dir
        self.filters_dir = filters_dir
        self.seed_assets_dir = seed_assets_dir
        self.knowledge_responder = SimpleNamespace(index_dir=index_dir)
        self.preset_catalog = PresetCatalog.from_dir(dynamic_presets_dir, is_dynamic=True)
        self.template_catalog = TemplateCatalog.from_dir(templates_dir)
        self.filter_rule_catalog = FilterRuleCatalog.from_dir(filters_dir)

        self.preset_reloads = 0
        self.template_reloads = 0
        self.filter_reloads = 0
        self.fail_next_preset_reload = False

    def reload_presets(self) -> PresetCatalog:
        if self.fail_next_preset_reload:
            self.fail_next_preset_reload = False
            raise ValueError("simulated reload failure")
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


class DashboardDynamicAssetsTests(unittest.TestCase):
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
            '  - "开放时间"\n'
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

        self.store = SupportStore(self.runtime_root / "support.sqlite")
        self.pipeline = SupportPipeline(self.store)
        self.responder = _FakeResponder(
            corpus_dir=self.static_corpus_dir,
            dynamic_corpus_dir=self.dynamic_corpus_dir,
            dynamic_presets_dir=self.dynamic_presets_dir,
            templates_dir=self.templates_dir,
            filters_dir=self.filters_dir,
            seed_assets_dir=self.seed_assets_dir,
            index_dir=self.runtime_index_dir,
        )

        self.rebuild_calls: list[dict[str, object]] = []

        def fake_build_index(
            corpus_dir: Path,
            index_dir: Path,
            dynamic_corpus_dir: Path | None = None,
            *,
            restore_generation: int | None = None,
        ) -> tuple[int, int]:
            self.rebuild_calls.append(
                {
                    "corpus_dir": Path(corpus_dir),
                    "index_dir": Path(index_dir),
                    "dynamic_corpus_dir": Path(dynamic_corpus_dir) if dynamic_corpus_dir else None,
                    "restore_generation": restore_generation,
                }
            )
            try:
                count = len(list_tier2_source_files(corpus_dir, dynamic_corpus_dir))
            except KnowledgeError as exc:
                if exc.code != "corpus_empty":
                    raise
                count = 0
            return count, count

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

    def test_seven_tabs_rendering_search_csp_auth_csrf_and_load_error_banner(self) -> None:
        # Librarian cannot access admin asset routes.
        for method, path in (
            ("GET", "/dashboard/admin/rag"),
            ("GET", "/dashboard/admin/rag/export"),
            ("GET", "/dashboard/admin/rag/corpus/edit"),
            ("GET", "/dashboard/admin/rag/templates/edit"),
            ("GET", "/dashboard/admin/rag/filters/edit"),
        ):
            r = self.client.https_request(method, path, headers=self.librarian_auth)
            self.assertEqual(r.status_code, 403, f"expected 403 for librarian on {path}")

        # Write one broken template file to trigger the subtle load-error warning banner.
        (self.templates_dir / "broken_tpl.md").write_text("---\nid: [unclosed\n---\nbody\n", encoding="utf-8")

        resp = self.client.https_request("GET", "/dashboard/admin/rag", headers=self.admin_auth)
        self.assertEqual(resp.status_code, 200)
        self._assert_csp_clean(resp.text, resp.headers)

        # Sidebar label updated to 知识与规则, 7 tabs present, export & create links present.
        self.assertIn("知识与规则", resp.text)
        for label in ("全部资产", "0. 向量检索", "1. 标准卡片", "固定模板", "过滤规则", "9. 背景资料", "暂存文档"):
            self.assertIn(label, resp.text)
        self.assertIn('/dashboard/admin/rag/export?scope=all', resp.text)
        self.assertIn("新建 0. 文档", resp.text)
        self.assertIn("新建 1. 卡片", resp.text)
        self.assertIn("新建自定义模板", resp.text)
        self.assertIn("新建过滤规则", resp.text)
        self.assertIn("新建 9. 背景", resp.text)
        self.assertIn("broken_tpl.md", resp.text)

        # Search filters across templates and filters cleanly.
        t_search = self.client.https_request(
            "GET", "/dashboard/admin/rag", query="tab=templates&q=gray_enroll_added", headers=self.admin_auth
        )
        self.assertEqual(t_search.status_code, 200)
        self.assertIn("gray_enroll_added", t_search.text)
        self.assertNotIn("vague_complaint", t_search.text)

        # CSRF enforced across all new POST endpoints.
        for path in (
            "/dashboard/admin/rag/corpus/edit",
            "/dashboard/admin/rag/presets/delete",
            "/dashboard/admin/rag/templates/edit",
            "/dashboard/admin/rag/filters/edit",
            "/dashboard/admin/rag/filters/test",
        ):
            no_origin = self.client.https_request(
                "POST",
                path,
                body=b"action=validate",
                headers={**self.admin_auth, "content-type": "application/x-www-form-urlencoded"},
            )
            self.assertEqual(no_origin.status_code, 403, f"expected CSRF 403 on {path}")

    def test_corpus_stale_editor_cannot_overwrite_saved_changes(self) -> None:
        self.store.create_dashboard_user(username="second-admin", password="second-admin-password", role="admin")
        second_auth = {"authorization": _basic_header("second-admin", "second-admin-password")}
        path = "/dashboard/admin/rag/corpus/edit"
        filename = "0. 常见问题.md"
        target = self.dynamic_corpus_dir / filename
        audit = self.dynamic_corpus_dir / "promotion-log.jsonl"
        query = urlencode({"filename": filename, "tab": "tier2"})

        def open_editor(auth):
            response = self.client.https_request("GET", path, query=query, headers=auth)
            self.assertEqual(response.status_code, 200)
            return response

        def save(auth, revision, book_limit):
            return self.client.https_request(
                "POST", path,
                body=urlencode({
                    "filename": filename, "action": "save", "revision": revision,
                    "markdown_content": f"---\ntitle: 常见问题\n---\n\n本科生最多可借 {book_limit} 册图书。\n",
                }).encode(),
                headers={**self.admin_post_headers, **auth},
            )

        editor_a = open_editor(self.admin_auth)
        editor_b = open_editor(second_auth)
        saved = save(self.admin_auth, _editor_revision(editor_a.text), 30)
        self.assertEqual(saved.status_code, 303)
        self.assertIn("result=corpus-saved-rebuild", saved.headers["location"])
        self.manager.wait_for_idle(timeout=5.0)
        self.assertEqual(len(self.rebuild_calls), 1)
        first_bytes = target.read_bytes()
        first_audit = audit.read_bytes()
        self.assertIn("30 册", first_bytes.decode())

        conflict = save(second_auth, _editor_revision(editor_b.text), 40)
        self.assertEqual(conflict.status_code, 409)
        self.assertIn("保存冲突", conflict.text)
        self.assertIn("40 册", conflict.text)
        self.assertEqual(target.read_bytes(), first_bytes)
        self.assertEqual(audit.read_bytes(), first_audit)
        self.manager.wait_for_idle(timeout=5.0)
        self.assertEqual(len(self.rebuild_calls), 1)

        missing_revision = save(second_auth, "", 40)
        self.assertEqual(missing_revision.status_code, 409)
        refreshed = open_editor(second_auth)
        self.assertIn("30 册", refreshed.text)
        retry = save(second_auth, _editor_revision(refreshed.text), 40)
        self.assertEqual(retry.status_code, 303)
        self.assertIn("result=corpus-saved-rebuild", retry.headers["location"])
        self.assertIn("40 册", target.read_text(encoding="utf-8"))
        self.manager.wait_for_idle(timeout=5.0)
        self.assertEqual(len(self.rebuild_calls), 2)

    def test_corpus_0_and_9_create_edit_validate_delete_seeded_files_and_rebuild(self) -> None:
        # Seeded formerly-static 0. and 9. files both expose Edit and Remove links!
        page = self.client.https_request("GET", "/dashboard/admin/rag", query="tab=all", headers=self.admin_auth)
        self.assertEqual(page.status_code, 200)
        self.assertIn("/dashboard/admin/rag/corpus/edit?filename=0.", page.text)
        self.assertIn("/dashboard/admin/rag/corpus/edit?filename=9.", page.text)

        # GET create editor for 0.
        get_create = self.client.https_request(
            "GET", "/dashboard/admin/rag/corpus/edit", query="mode=create&prefix=0&tab=tier2", headers=self.admin_auth
        )
        self.assertEqual(get_create.status_code, 200)
        self._assert_csp_clean(get_create.text, get_create.headers)

        # Validation rejects dangerous <script> HTML.
        bad_post = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/corpus/edit",
            body=urlencode(
                {
                    "mode": "create",
                    "prefix": "0",
                    "tab": "tier2",
                    "action": "create",
                    "markdown_content": '---\ntitle: "危险文档"\n---\n\n<script>alert(1)</script>\n',
                }
            ).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(bad_post.status_code, 422)
        self.assertIn("HTML", bad_post.text)
        self.assertEqual(len(self.rebuild_calls), 0)

        # Valid create of 0. doc writes to dynamic_corpus_dir and triggers vector rebuild!
        ok_create_0 = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/corpus/edit",
            body=urlencode(
                {
                    "mode": "create",
                    "prefix": "0",
                    "filename": "0. 馆际互借指南.md",
                    "tab": "tier2",
                    "action": "create",
                    "markdown_content": (
                        '---\ntitle: "馆际互借指南"\nsource: "https://www.lib.stu.edu.cn/ill"\n---\n\n'
                        "## 办理流程\n\n通过文献传递系统提交馆际互借申请。\n"
                    ),
                }
            ).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(ok_create_0.status_code, 303)
        self.assertIn("result=corpus-created-rebuild", ok_create_0.headers["location"])
        self.manager.wait_for_idle(timeout=5.0)
        self.assertEqual(len(self.rebuild_calls), 1)
        self.assertTrue((self.dynamic_corpus_dir / "0. 馆际互借指南.md").is_file())

        # Valid create of 9. doc writes without triggering vector index rebuild!
        ok_create_9 = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/corpus/edit",
            body=urlencode(
                {
                    "mode": "create",
                    "prefix": "9",
                    "filename": "9. 历史大事记.md",
                    "tab": "background",
                    "action": "create",
                    "markdown_content": '---\ntitle: "历史大事记"\n---\n\n## 2026年\n\n东海岸校区新馆启用。\n',
                }
            ).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(ok_create_9.status_code, 303)
        self.assertIn("result=corpus-created", ok_create_9.headers["location"])
        self.assertNotIn("rebuild", ok_create_9.headers["location"])
        self.assertEqual(len(self.rebuild_calls), 1)
        self.assertTrue((self.dynamic_corpus_dir / "9. 历史大事记.md").is_file())

        # Edit seeded formerly-static `0. 常见问题.md` -> saves & triggers rebuild.
        edit_page = self.client.https_request(
            "GET", "/dashboard/admin/rag/corpus/edit",
            query=urlencode({"filename": "0. 常见问题.md", "tab": "tier2"}), headers=self.admin_auth,
        )
        self.assertEqual(edit_page.status_code, 200)
        edit_0 = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/corpus/edit",
            body=urlencode(
                {
                    "mode": "edit",
                    "filename": "0. 常见问题.md",
                    "tab": "tier2",
                    "action": "save",
                    "revision": _editor_revision(edit_page.text),
                    "markdown_content": (
                        '---\ntitle: "常见问题（新版）"\nsource: "https://www.lib.stu.edu.cn/faq"\n---\n\n'
                        "## 借阅规则\n\n本科生最多可借 30 册图书。\n"
                    ),
                }
            ).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(edit_0.status_code, 303)
        self.assertIn("result=corpus-saved-rebuild", edit_0.headers["location"])
        self.manager.wait_for_idle(timeout=5.0)
        self.assertEqual(len(self.rebuild_calls), 2)
        self.assertIn("30 册", (self.dynamic_corpus_dir / "0. 常见问题.md").read_text(encoding="utf-8"))

        # Delete seeded `0. 常见问题.md` -> removed & does NOT reappear from static_corpus_dir!
        del_0 = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/dynamic/delete",
            body=urlencode({"filename": "0. 常见问题.md", "tab": "tier2"}).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(del_0.status_code, 303)
        self.assertIn("result=dynamic-deleted", del_0.headers["location"])
        self.manager.wait_for_idle(timeout=5.0)
        self.assertEqual(len(self.rebuild_calls), 3)
        self.assertFalse((self.dynamic_corpus_dir / "0. 常见问题.md").exists())
        after_page = self.client.https_request("GET", "/dashboard/admin/rag", query="tab=tier2", headers=self.admin_auth)
        self.assertNotIn("0. 常见问题.md", after_page.text)
        self.assertIn("0. 馆际互借指南.md", after_page.text)

        # Seeded baseline 9. 本馆简介.md can transfer to 0. 本馆简介.md and back without ghosting!
        bg_page = self.client.https_request("GET", "/dashboard/admin/rag", query="tab=background", headers=self.admin_auth)
        self.assertEqual(bg_page.status_code, 200)
        self.assertIn("转向量检索", bg_page.text)
        self.assertIn("批量转向量检索", bg_page.text)

        move_to_t2 = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/corpus/move",
            body=urlencode({"filename": "9. 本馆简介.md", "target": "tier2", "tab": "background"}).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(move_to_t2.status_code, 303)
        self.assertIn("result=corpus-moved-tier2", move_to_t2.headers["location"])
        self.manager.wait_for_idle(timeout=5.0)
        self.assertEqual(len(self.rebuild_calls), 4)
        self.assertFalse((self.dynamic_corpus_dir / "9. 本馆简介.md").exists())
        self.assertTrue((self.dynamic_corpus_dir / "0. 本馆简介.md").is_file())
        t2_after_move = self.client.https_request("GET", "/dashboard/admin/rag", query="tab=tier2", headers=self.admin_auth)
        self.assertIn("0. 本馆简介.md", t2_after_move.text)
        self.assertIn("转背景资料", t2_after_move.text)
        bg_after_move = self.client.https_request("GET", "/dashboard/admin/rag", query="tab=background", headers=self.admin_auth)
        self.assertNotIn("9. 本馆简介.md", bg_after_move.text)

        move_back_bg = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/corpus/move",
            body=urlencode({"filename": "0. 本馆简介.md", "target": "background", "tab": "tier2"}).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(move_back_bg.status_code, 303)
        self.assertIn("result=corpus-moved-background", move_back_bg.headers["location"])
        self.manager.wait_for_idle(timeout=5.0)
        self.assertEqual(len(self.rebuild_calls), 5)
        self.assertTrue((self.dynamic_corpus_dir / "9. 本馆简介.md").is_file())
        self.assertFalse((self.dynamic_corpus_dir / "0. 本馆简介.md").exists())

    def test_presets_create_guardrails_direct_import_delete_and_rollback(self) -> None:
        # GET create preset editor
        r_get = self.client.https_request(
            "GET", "/dashboard/admin/rag/presets/edit", query="mode=create&tab=presets", headers=self.admin_auth
        )
        self.assertEqual(r_get.status_code, 200)
        self._assert_csp_clean(r_get.text, r_get.headers)

        # Reject PII, alias conflict, single-char alias, and >1800 B body!
        for label, bad_md in (
            (
                "pii_phone",
                '---\nid: "preset_pii"\ntitle: "联系测试"\naliases:\n  - "联系测试"\n'
                'applicability: "仅适用于联系测试说明场景"\n---\n请联系老师 13812345678 处理。\n',
            ),
            (
                "alias_conflict",
                '---\nid: "preset_conf"\ntitle: "重复开门"\naliases:\n  - "几点开门"\n'
                'applicability: "仅适用于重复测试冲突说明"\n---\n每天早上八点开馆。\n',
            ),
            (
                "single_char_alias",
                '---\nid: "preset_short"\ntitle: "单字别名"\naliases:\n  - "借"\n'
                'applicability: "仅适用于单字别名校验拦截测试"\n---\n请携带校园卡借阅图书。\n',
            ),
            (
                "too_long_body",
                '---\nid: "preset_long"\ntitle: "超长正文"\naliases:\n  - "超长测试"\n'
                'applicability: "仅适用于正文长度超限校验拦截测试"\n---\n' + ("长正文内容测试" * 200) + "\n",
            ),
        ):
            res = self.client.https_request(
                "POST",
                "/dashboard/admin/rag/presets/edit",
                body=urlencode(
                    {"mode": "create", "tab": "presets", "action": "create", "markdown_content": bad_md}
                ).encode("utf-8"),
                headers=self.admin_post_headers,
            )
            self.assertEqual(res.status_code, 422, f"expected 422 for {label}")

        # Valid direct create succeeds & hot-reloads responder.
        good_md = (
            "---\n"
            'id: "preset_wifi_guide"\n'
            'title: "馆内 WiFi 连接"\n'
            "aliases:\n"
            '  - "图书馆wifi怎么连"\n'
            '  - "无线网络密码"\n'
            'applicability: "仅适用于读者询问图书馆无线网络名称与连接认证方式"\n'
            "---\n"
            "请连接校园无线网 STU-WiFi 并使用校园网账号完成网页认证。\n"
        )
        ok_create = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/presets/edit",
            body=urlencode(
                {"mode": "create", "tab": "presets", "action": "create", "markdown_content": good_md}
            ).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(ok_create.status_code, 303)
        self.assertIn("result=preset-created", ok_create.headers["location"])
        self.assertEqual(self.responder.preset_reloads, 1)
        self.assertIsNotNone(self.responder.preset_catalog.get_by_id("preset_wifi_guide"))

        # Direct validated `.md` upload with target_layer=presets: accepts valid, skips PII!
        good_upload_md = (
            "---\n"
            'id: "preset_print_copy"\n'
            'title: "自助打印复印"\n'
            "aliases:\n"
            '  - "哪里可以打印"\n'
            'applicability: "仅适用于读者询问图书馆自助文印设备位置与刷卡方式"\n'
            "---\n"
            "请前往一楼大厅文印区，使用校园一卡通刷卡自助打印复印。\n"
        ).encode("utf-8")
        bad_upload_md = (
            "---\n"
            'id: "preset_bad_email"\n'
            'title: "违规邮箱"\n'
            "aliases:\n"
            '  - "违规测试"\n'
            'applicability: "仅适用于邮箱拦截测试说明"\n'
            "---\n"
            "请发邮件给 private_person@gmail.com 处理。\n"
        ).encode("utf-8")
        mp_body, mp_ct = _multipart_body(
            {"target_layer": "presets", "tab": "presets"},
            [
                ("files", "1. 自助打印复印.md", good_upload_md),
                ("files", "1. 违规邮箱.md", bad_upload_md),
            ],
        )
        r_imp = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/upload",
            body=mp_body,
            headers={**self.admin_auth, "origin": _PUBLIC_ORIGIN, "content-type": mp_ct},
        )
        self.assertEqual(r_imp.status_code, 303)
        self.assertIn("result=imported", r_imp.headers["location"])
        self.assertIn("saved=1", r_imp.headers["location"])
        self.assertIn("skipped=1", r_imp.headers["location"])
        self.assertIsNotNone(self.responder.preset_catalog.get_by_id("preset_print_copy"))
        self.assertIsNone(self.responder.preset_catalog.get_by_id("preset_bad_email"))

        # Delete rollback when reload_presets raises ValueError.
        self.responder.fail_next_preset_reload = True
        r_del_fail = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/presets/delete",
            body=urlencode({"preset_id": "preset_wifi_guide", "tab": "presets"}).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_del_fail.status_code, 303)
        self.assertIn("result=preset-delete-failed", r_del_fail.headers["location"])
        # File must have been rolled back!
        self.assertIsNotNone(PresetCatalog.from_dir(self.dynamic_presets_dir).get_by_id("preset_wifi_guide"))

        # Normal delete removes card, reloads catalog, and logs `preset.deleted`!
        r_del_ok = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/presets/delete",
            body=urlencode({"preset_id": "preset_wifi_guide", "tab": "presets"}).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_del_ok.status_code, 303)
        self.assertIn("result=preset-deleted", r_del_ok.headers["location"])
        self.assertIsNone(self.responder.preset_catalog.get_by_id("preset_wifi_guide"))
        logs = self.store.query_system_logs(q="preset.deleted")["items"]
        self.assertTrue(any(getattr(item, "event", None) == "preset.deleted" for item in logs))

    def test_ai_disclosure_editor_on_already_seeded_catalog(self) -> None:
        disclosure_path = self.templates_dir / "ai_disclosure.md"
        disclosure_path.unlink()
        greeting_path = self.templates_dir / "greeting.md"
        greeting_before = greeting_path.read_text(encoding="utf-8")
        report = migrate_runtime_assets(
            runtime_root=self.runtime_root,
            seed_assets_dir=self.seed_assets_dir,
            categories=("templates",),
        )
        self.assertTrue(report["categories"]["templates"]["already_seeded"])
        self.responder.reload_templates()
        self.assertEqual(self.responder.template_catalog.load_errors, ())
        self.assertEqual(greeting_path.read_text(encoding="utf-8"), greeting_before)
        tab = self.client.https_request(
            "GET", "/dashboard/admin/rag", query="tab=templates", headers=self.admin_auth
        )
        self.assertIn("AI 答复提示", tab.text)
        for template_id, limit in (("ai_disclosure", 600), ("greeting", 1800)):
            card = re.search(
                rf'<article class="rag-doc-row">(?:(?!</article>).)*?title="{template_id}"'
                r'(?:(?!</article>).)*?</article>',
                tab.text,
                re.DOTALL,
            )
            self.assertIsNotNone(card, template_id)
            self.assertRegex(card.group(), rf'\b[\d,]+ / {limit} B')
        editor = self.client.https_request(
            "GET", "/dashboard/admin/rag/templates/edit",
            query="template_id=ai_disclosure&tab=templates", headers=self.admin_auth,
        )
        self.assertEqual(editor.status_code, 200)
        self.assertIn("600 UTF-8 字节", editor.text)

        def save(body: str):
            markdown = render_template_markdown(
                template_id="ai_disclosure", title="AI 答复提示", body=body,
                slot="ai_disclosure", required=True, enabled=True,
            )
            return self.client.https_request(
                "POST", "/dashboard/admin/rag/templates/edit",
                body=urlencode({
                    "mode": "edit", "template_id": "ai_disclosure", "tab": "templates",
                    "action": "save", "markdown_content": markdown,
                    "revision": _editor_revision(editor.text),
                }).encode("utf-8"),
                headers=self.admin_post_headers,
            )

        self.assertEqual(save("提" * 201).status_code, 422)
        self.assertFalse(disclosure_path.exists())
        custom = "AI 生成，如有问题请发送「反馈：具体问题」。"
        self.assertEqual(save(custom).status_code, 303)
        self.assertEqual(self.responder.template_catalog.get_reply("ai_disclosure"), custom)
        self.assertEqual(TemplateCatalog.from_dir(self.templates_dir).get_reply("ai_disclosure"), custom)
        self.assertEqual(greeting_path.read_text(encoding="utf-8"), greeting_before)

    def test_fixed_templates_crud_protection_reset_and_presets_sync(self) -> None:
        # Fixed templates tab renders system slots without delete buttons.
        tab_resp = self.client.https_request(
            "GET", "/dashboard/admin/rag", query="tab=templates", headers=self.admin_auth
        )
        self.assertEqual(tab_resp.status_code, 200)
        self._assert_csp_clean(tab_resp.text, tab_resp.headers)
        self.assertIn("系统必选槽位", tab_resp.text)
        self.assertNotIn('<input type="hidden" name="action" value="delete">', tab_resp.text)

        # Reject >1800 bytes and <script> on template edit.
        greeting_editor = self.client.https_request(
            "GET", "/dashboard/admin/rag/templates/edit", query="template_id=greeting", headers=self.admin_auth
        )
        greeting_revision = _editor_revision(greeting_editor.text)
        for bad_body in ("超长正文内容" * 200, "<script>alert(1)</script>"):
            bad_md = render_template_markdown(
                template_id="greeting",
                title="读者问候",
                slot="greeting",
                required=True,
                enabled=True,
                body=bad_body,
            )
            r_bad = self.client.https_request(
                "POST",
                "/dashboard/admin/rag/templates/edit",
                body=urlencode(
                    {
                        "mode": "edit",
                        "template_id": "greeting",
                        "tab": "templates",
                        "action": "save",
                        "revision": greeting_revision,
                        "markdown_content": bad_md,
                    }
                ).encode("utf-8"),
                headers=self.admin_post_headers,
            )
            self.assertEqual(r_bad.status_code, 422)

        # Valid edit of greeting system slot -> saves, reloads, displays 已修改 & 恢复默认.
        custom_greeting = "您好！欢迎光临汕头大学图书馆，请直接发送问题。"
        good_md = render_template_markdown(
            template_id="greeting",
            title="读者问候",
            slot="greeting",
            required=True,
            enabled=True,
            body=custom_greeting,
        )
        r_save = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/templates/edit",
            body=urlencode(
                {
                    "mode": "edit",
                    "template_id": "greeting",
                    "tab": "templates",
                    "action": "save",
                    "revision": greeting_revision,
                    "markdown_content": good_md,
                }
            ).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_save.status_code, 303)
        self.assertIn("result=template-saved", r_save.headers["location"])
        self.assertEqual(self.responder.template_reloads, 1)
        self.assertEqual(self.responder.template_catalog.get_reply("greeting"), custom_greeting)

        tab_mod = self.client.https_request(
            "GET", "/dashboard/admin/rag", query="tab=templates", headers=self.admin_auth
        )
        self.assertIn("已修改", tab_mod.text)
        self.assertIn("恢复默认", tab_mod.text)

        # Deleting a required system slot MUST be refused!
        r_del_sys = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/templates/edit",
            body=urlencode({"template_id": "greeting", "tab": "templates", "action": "delete"}).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_del_sys.status_code, 303)
        self.assertIn("result=template-protected", r_del_sys.headers["location"])
        self.assertTrue((self.templates_dir / "greeting.md").is_file())

        # Reset greeting back to default.
        r_reset = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/templates/edit",
            body=urlencode({"template_id": "greeting", "tab": "templates", "action": "reset"}).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_reset.status_code, 303)
        self.assertIn("result=template-reset", r_reset.headers["location"])
        self.assertFalse(self.responder.template_catalog.is_overridden("greeting"))

        # Create, edit, and delete a custom template!
        custom_md = render_template_markdown(
            template_id="custom_holiday",
            title="节假日值班提示",
            slot="custom",
            required=False,
            enabled=True,
            description="节假日人工值班通知",
            body="节假日期间馆员值班时间为 9:00-17:00。",
        )
        r_create = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/templates/edit",
            body=urlencode(
                {"mode": "create", "tab": "templates", "action": "create", "markdown_content": custom_md}
            ).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_create.status_code, 303)
        self.assertIn("result=template-created", r_create.headers["location"])
        self.assertIsNotNone(self.responder.template_catalog.get("custom_holiday"))

        r_del_custom = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/templates/edit",
            body=urlencode({"template_id": "custom_holiday", "tab": "templates", "action": "delete"}).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_del_custom.status_code, 303)
        self.assertIn("result=template-deleted", r_del_custom.headers["location"])
        self.assertIsNone(self.responder.template_catalog.get("custom_holiday"))

        # Sync with /dashboard/presets: edit & reset builtin greeting writes templates/greeting.md & reloads!
        r_presets_page = self.client.https_request(
            "GET", "/dashboard/presets", query="tab=active", headers=self.admin_auth
        )
        self.assertEqual(r_presets_page.status_code, 200)
        self.assertIn("Markdown 原文编辑", r_presets_page.text)
        self.assertIn("/dashboard/admin/rag/presets/edit?preset_id=opening-hours", r_presets_page.text)
        self.assertIn("/dashboard/admin/rag/templates/edit?template_id=greeting", r_presets_page.text)

        reloads_before = self.responder.template_reloads
        r_sync_edit = self.client.https_request(
            "POST",
            "/dashboard/admin/learned-rules/templates/edit",
            body=urlencode(
                {
                    "target_key": "greeting:greeting",
                    "body": "您好！这是通过模板与词库同步写入的问候语。",
                }
            ).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_sync_edit.status_code, 303)
        self.assertIn("result=tpl-saved", r_sync_edit.headers["location"])
        self.assertGreater(self.responder.template_reloads, reloads_before)
        self.assertIn("同步写入的问候语", (self.templates_dir / "greeting.md").read_text(encoding="utf-8"))

        r_sync_reset = self.client.https_request(
            "POST",
            "/dashboard/admin/learned-rules/templates/reset",
            body=urlencode({"target_key": "greeting:greeting"}).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_sync_reset.status_code, 303)
        self.assertIn("result=tpl-reset", r_sync_reset.headers["location"])
        self.assertFalse(self.responder.template_catalog.is_overridden("greeting"))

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

    def test_zip_auto_import_export_and_zip_slip_rejection(self) -> None:
        # 1) Export all assets as ZIP
        exp_resp = self.client.https_request(
            "GET", "/dashboard/admin/rag/export", query="scope=all", headers=self.admin_auth
        )
        self.assertEqual(exp_resp.status_code, 200)
        self.assertEqual(exp_resp.headers.get("cache-control"), "no-store")
        self.assertIn("wechat-support-assets-", exp_resp.headers.get("content-disposition", ""))
        with zipfile.ZipFile(io.BytesIO(exp_resp.body), "r") as zf:
            names = set(zf.namelist())
        self.assertIn("corpus/0. 常见问题.md", names)
        self.assertIn("corpus/9. 本馆简介.md", names)
        self.assertIn("presets/1. 开馆时间.md", names)
        self.assertIn("templates/greeting.md", names)
        self.assertIn("filters/emergency_safety.md", names)

        # 2) Auto-import a valid multi-layer ZIP bundle!
        bundle_zip = _make_zip_bytes(
            {
                "corpus/0. 电子资源指南.md": (
                    '---\ntitle: "电子资源指南"\nsource: "https://www.lib.stu.edu.cn/eres"\n---\n\n'
                    "## 访问方式\n\n校外可通过 WebVPN 访问知网等数据库。\n"
                ).encode("utf-8"),
                "corpus/9. 馆舍分布.md": (
                    '---\ntitle: "馆舍分布"\n---\n\n桑浦山与东海岸两校区均设阅览馆。\n'
                ).encode("utf-8"),
                "presets/1. 座位预约说明.md": (
                    "---\n"
                    'id: "preset_seat_book"\n'
                    'title: "座位预约说明"\n'
                    "aliases:\n"
                    '  - "怎么预约自习座位"\n'
                    'applicability: "仅适用于读者询问自习座位在线预约方式"\n'
                    "---\n"
                    "请通过图书馆微信公众号「座位预约」菜单提前预约自习座位。\n"
                ).encode("utf-8"),
                "templates/custom_zip_tpl.md": render_template_markdown(
                    template_id="custom_zip_tpl",
                    title="压缩包导入模板",
                    slot="custom",
                    required=False,
                    enabled=True,
                    body="这是通过 ZIP 导入的固定模板文案。",
                ).encode("utf-8"),
                "filters/custom_zip_flt.md": (
                    "---\n"
                    'id: "custom_zip_flt"\n'
                    'title: "压缩包过滤规则"\n'
                    'category: "invalid"\n'
                    'reason: "zip_imported_noise"\n'
                    "priority: 70\n"
                    "enabled: true\n"
                    "patterns:\n"
                    '  - "^测试导入词$"\n'
                    "---\n"
                ).encode("utf-8"),
            }
        )
        mp_body, mp_ct = _multipart_body(
            {"target_layer": "auto", "tab": "all"},
            [("files", "assets-bundle.zip", bundle_zip)],
        )
        r_zip = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/upload",
            body=mp_body,
            headers={**self.admin_auth, "origin": _PUBLIC_ORIGIN, "content-type": mp_ct},
        )
        self.assertEqual(r_zip.status_code, 303)
        self.assertIn("result=imported-rebuild", r_zip.headers["location"])
        self.assertIn("saved=5", r_zip.headers["location"])
        self.manager.wait_for_idle(timeout=5.0)
        self.assertEqual(len(self.rebuild_calls), 1)
        self.assertTrue((self.dynamic_corpus_dir / "0. 电子资源指南.md").is_file())
        self.assertTrue((self.dynamic_corpus_dir / "9. 馆舍分布.md").is_file())
        self.assertIsNotNone(self.responder.preset_catalog.get_by_id("preset_seat_book"))
        self.assertIsNotNone(self.responder.template_catalog.get("custom_zip_tpl"))
        self.assertIsNotNone(self.responder.filter_rule_catalog.get("custom_zip_flt"))

        # 3) Zip Slip traversal & symlink ZIPs MUST be rejected with zero files written!
        evil_slip_zip = _make_zip_bytes(
            {"../escaped.md": b'---\ntitle: "evil"\n---\n\nbody\n'}
        )
        mp_evil, ct_evil = _multipart_body(
            {"target_layer": "auto", "tab": "all"},
            [("files", "evil.zip", evil_slip_zip)],
        )
        r_evil = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/upload",
            body=mp_evil,
            headers={**self.admin_auth, "origin": _PUBLIC_ORIGIN, "content-type": ct_evil},
        )
        self.assertEqual(r_evil.status_code, 303)
        self.assertIn("result=upload-unsafe-zip", r_evil.headers["location"])
        self.assertFalse((self.runtime_root / "escaped.md").exists())

        evil_sym_zip = _make_zip_bytes({}, symlink_entries={"templates/link.md": b"/etc/passwd"})
        mp_sym, ct_sym = _multipart_body(
            {"target_layer": "auto", "tab": "all"},
            [("files", "sym.zip", evil_sym_zip)],
        )
        r_sym = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/upload",
            body=mp_sym,
            headers={**self.admin_auth, "origin": _PUBLIC_ORIGIN, "content-type": ct_sym},
        )
        self.assertEqual(r_sym.status_code, 303)
        self.assertIn("result=upload-unsafe-zip", r_sym.headers["location"])

    def test_auto_import_rejects_conflicting_targets_before_writing(self) -> None:
        original = b'---\ntitle: "Guide"\n---\n\nOriginal guide.\n'
        changed = original.replace(b"Original", b"Updated")
        other = b'---\ntitle: "Other"\n---\n\nOther guide.\n'
        existing = self.dynamic_corpus_dir / "0. Guide.md"
        existing.write_bytes(original)
        before = {p.name: p.read_bytes() for p in self.dynamic_corpus_dir.glob("*.md")}
        repeated_member = io.BytesIO()
        with zipfile.ZipFile(repeated_member, "w") as archive:
            archive.writestr("corpus/0. Other.md", other)
            archive.writestr("corpus/0. Guide.md", original)
            with self.assertWarns(UserWarning):
                archive.writestr("corpus/0. Guide.md", changed)
        cases = {
            "zip repeats the exact member name": [("files", "assets.zip", repeated_member.getvalue())],
            "zip paths collapse to the same destination": [
                ("files", "assets.zip", _make_zip_bytes({
                    "corpus/0. Other.md": other,
                    "a/corpus/0. Guide.md": changed,
                    "b/corpus/0. Guide.md": original,
                })),
            ],
            "multipart title generates an existing batch destination": [
                ("files", "0. Other.md", other),
                ("files", "0. Guide.md", changed),
                ("files", "0. Source.markdown", original),
            ],
            "staging fallback repeats a destination": [
                ("files", "0. Other.md", other),
                ("files", "article.md", b"# Unclassified article\n\nArticle body.\n"),
                ("files", "article.md", b"# Unclassified article\n\nArticle body.\n"),
            ],
        }
        for case, files in cases.items():
            with self.subTest(case=case):
                body, content_type = _multipart_body({"target_layer": "auto"}, files)
                response = self.client.https_request(
                    "POST", "/dashboard/admin/rag/upload", body=body,
                    headers={**self.admin_post_headers, "content-type": content_type},
                )
                self.assertEqual(response.status_code, 303)
                self.assertIn("result=upload-conflict", response.headers["location"])
                self.assertEqual({p.name: p.read_bytes() for p in self.dynamic_corpus_dir.glob("*.md")}, before)
                self.assertEqual(list(self.staged_dir.glob("*.md")), [])
        notice = self.client.https_request(
            "GET", "/dashboard/admin/rag", query="result=upload-conflict", headers=self.admin_auth,
        )
        self.assertIn("多个文件指向同一资产，未写入任何文件", notice.text)
        self.manager.wait_for_idle(timeout=5.0)
        self.assertEqual(self.rebuild_calls, [])

    def test_corpus_import_waits_for_move_and_rejects_the_entire_batch(self) -> None:
        source = self.dynamic_corpus_dir / "0. Guide.md"
        target = self.dynamic_corpus_dir / "9. Guide.md"
        other = self.dynamic_corpus_dir / "0. New guide.md"
        original = b'---\ntitle: "Guide"\n---\n\nOriginal guide.\n'
        source.write_bytes(original)
        body, content_type = _multipart_body({"target_layer": "auto"}, [
            ("files", other.name, original),
            ("files", target.name, original.replace(b"Original", b"Imported")),
            ("files", "article.md", b"# Unclassified article\n\nArticle body.\n"),
        ])
        linked = threading.Event()
        resume_move = threading.Event()
        original_link = os.link
        original_flock = fcntl.flock

        def pause_after_link(src, dst, *args, **kwargs):
            original_link(src, dst, *args, **kwargs)
            if src == source and dst == target:
                linked.set()
                if not resume_move.wait(5):
                    raise TimeoutError("move did not resume")

        async def overlap_requests():
            loop = asyncio.get_running_loop()
            waiting_for_lock = asyncio.Event()

            def observe_lock(fd, operation):
                if linked.is_set() and operation == fcntl.LOCK_EX:
                    loop.call_soon_threadsafe(waiting_for_lock.set)
                return original_flock(fd, operation)

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app), base_url=_PUBLIC_ORIGIN,
            ) as client:
                with patch.object(os, "link", pause_after_link), patch.object(fcntl, "flock", observe_lock):
                    move = asyncio.create_task(asyncio.to_thread(
                        self.manager.move_corpus_files, [source.name], target="background", actor="test",
                    ))
                    lock_attempt = asyncio.create_task(waiting_for_lock.wait())
                    try:
                        self.assertTrue(await asyncio.to_thread(linked.wait, 5))
                        upload = asyncio.create_task(client.post(
                            "/dashboard/admin/rag/upload", content=body,
                            headers={**self.admin_post_headers, "content-type": content_type},
                        ))
                        done, _ = await asyncio.wait(
                            (upload, lock_attempt), timeout=5, return_when=asyncio.FIRST_COMPLETED,
                        )
                        self.assertTrue(done, "upload neither finished nor reached the corpus lock")
                        waited = lock_attempt in done and not upload.done()
                    finally:
                        resume_move.set()
                        lock_attempt.cancel()
                    return await move, await upload, waited

        move, response, waited = asyncio.run(overlap_requests())
        self.assertEqual(move.moved_files, ((source.name, target.name),))
        self.assertFalse(source.exists())
        self.assertEqual(target.read_bytes(), original)
        self.assertEqual(response.status_code, 303)
        self.assertIn("result=upload-conflict", response.headers["location"])
        self.assertTrue(waited, "upload must wait without blocking the request loop")
        self.assertFalse(other.exists())
        self.assertEqual(list(self.staged_dir.glob("*.md")), [])
        self.manager.wait_for_idle(timeout=5.0)
        self.assertEqual(len(self.rebuild_calls), 1)

    def test_corpus_import_rejects_dangling_link_with_no_partial_writes(self) -> None:
        occupied = self.dynamic_corpus_dir / "0. Occupied.md"
        missing = self.root / "missing.md"
        occupied.symlink_to(missing)
        new = self.dynamic_corpus_dir / "0. New guide.md"
        markdown = b'---\ntitle: "Guide"\n---\n\nNew guide.\n'
        body, content_type = _multipart_body({"target_layer": "tier2"}, [
            ("files", new.name, markdown),
            ("files", occupied.name, markdown),
        ])
        response = self.client.https_request(
            "POST", "/dashboard/admin/rag/upload", body=body,
            headers={**self.admin_post_headers, "content-type": content_type},
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("result=upload-conflict", response.headers["location"])
        self.assertEqual(occupied.readlink(), missing)
        self.assertFalse(missing.exists())
        self.assertFalse(new.exists())
        self.manager.wait_for_idle(timeout=5.0)
        self.assertEqual(self.rebuild_calls, [])

    def test_zip_auto_import_matches_asset_id_and_keeps_same_name_in_distinct_targets(self) -> None:
        template = render_template_markdown(
            template_id="shared_id", title="导入模板", slot="custom", required=False,
            enabled=True, body="这是固定模板文案。",
        ).encode("utf-8")
        rule = render_filter_rule_markdown(
            rule_id="shared_id", category="invalid", exact_tokens=("同名规则词",),
        ).encode("utf-8")
        for duplicate in (True, False):
            with self.subTest(duplicate=duplicate):
                entries = {"a/templates/shared_id.md": template, "b/filters/shared_id.md": rule}
                if duplicate:
                    entries["another/templates/renamed.md"] = template.replace(
                        "这是固定模板文案。".encode(), "这是另一段模板文案。".encode(),
                    )
                body, content_type = _multipart_body(
                    {"target_layer": "auto"}, [("files", "assets.zip", _make_zip_bytes(entries))],
                )
                response = self.client.https_request(
                    "POST", "/dashboard/admin/rag/upload", body=body,
                    headers={**self.admin_post_headers, "content-type": content_type},
                )
                self.assertEqual(response.status_code, 303)
                location = response.headers["location"]
                template_path = self.templates_dir / "shared_id.md"
                rule_path = self.filters_dir / "shared_id.md"
                if duplicate:
                    self.assertIn("result=upload-conflict", location)
                    self.assertFalse(template_path.exists())
                    self.assertFalse(rule_path.exists())
                else:
                    self.assertIn("result=imported", location)
                    self.assertIn("saved=2", location)
                    self.assertIn("这是固定模板文案。", template_path.read_text(encoding="utf-8"))
                    self.assertIn("同名规则词", rule_path.read_text(encoding="utf-8"))

    def test_auto_import_rejects_same_preset_id_under_different_titles(self) -> None:
        card = (
            '---\nid: "preset_auto_seat"\ntitle: "座位说明"\naliases:\n'
            '  - "怎么预约自习座位"\napplicability: "适用于咨询自习座位预约的读者"\n'
            '---\n请在图书馆微信公众号预约自习座位。\n'
        )
        renamed = card.replace("座位说明", "预约流程")
        body, content_type = _multipart_body({"target_layer": "auto"}, [
            ("files", "1. Seat.md", card.encode()),
            ("files", "1. Reservation.md", renamed.encode()),
        ])
        response = self.client.https_request(
            "POST", "/dashboard/admin/rag/upload", body=body,
            headers={**self.admin_post_headers, "content-type": content_type},
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("result=upload-conflict", response.headers["location"])
        self.assertFalse((self.dynamic_presets_dir / "1. 座位说明.md").exists())
        self.assertFalse((self.dynamic_presets_dir / "1. 预约流程.md").exists())
        self.assertEqual(self.responder.preset_reloads, 0)

    def test_backup_keeps_template_version_from_before_compression(self) -> None:
        greeting = self.templates_dir / "greeting.md"
        original = greeting.read_bytes()
        write = zipfile.ZipFile.write

        def replace_after_snapshot(archive, *args, **kwargs):
            write(archive, *args, **kwargs)
            greeting.write_bytes(original + b"\nupdated during compression\n")

        with patch.object(zipfile.ZipFile, "write", replace_after_snapshot):
            response = self.client.https_request(
                "POST", "/dashboard/admin/history/backup", body=b"include_assets=yes",
                headers=self.admin_post_headers,
            )
        self.assertEqual(response.status_code, 200)
        self.assertNotEqual(greeting.read_bytes(), original)
        with zipfile.ZipFile(io.BytesIO(response.body)) as archive:
            self.assertEqual(archive.read("assets/templates/greeting.md"), original)

    def test_history_backup_keeps_database_and_assets_consistent_during_restore(self) -> None:
        greeting = self.templates_dir / "greeting.md"
        asset_before_restore = render_template_markdown(
            template_id="greeting", title="读者问候", slot="greeting",
            required=True, enabled=True, body="restore-version",
        ).encode("utf-8")
        greeting.write_bytes(asset_before_restore)
        self.store.ingest_event(
            {
                "to_user": "official-acct",
                "from_user": "reader-restore-version",
                "msg_type": "text",
                "msg_id": "restore-version-message",
                "content": "restore-version",
            },
            FilterDecision(category="question", reason="normal", normalized_text="restore-version"),
        )

        route = next(
            route
            for candidate in self.app.routes
            for route in getattr(getattr(candidate, "original_router", candidate), "routes", (candidate,))
            if getattr(route, "path", None) == "/dashboard/admin/history/backup"
        )
        closure = inspect.getclosurevars(route.endpoint).nonlocals
        shared_locks = tuple(
            closure[name]
            for name in ("preset_publish_lock", "templates_lock", "filters_lock", "prompts_lock", "policies_lock")
        )

        async def exercise_backup_and_restore() -> None:
            auth_headers = {**self.admin_auth, "origin": _PUBLIC_ORIGIN}
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app), base_url=_PUBLIC_ORIGIN,
            ) as client:
                restore_source = await client.post(
                    "/dashboard/admin/history/backup",
                    content=b"include_assets=yes",
                    headers={**auth_headers, "content-type": "application/x-www-form-urlencoded"},
                )
                self.assertEqual(restore_source.status_code, 200)

                self.store.ingest_event(
                    {
                        "to_user": "official-acct",
                        "from_user": "reader-snapshot-version",
                        "msg_type": "text",
                        "msg_id": "snapshot-version-message",
                        "content": "snapshot-version",
                    },
                    FilterDecision(category="question", reason="normal", normalized_text="snapshot-version"),
                )
                asset_during_backup = render_template_markdown(
                    template_id="greeting", title="读者问候", slot="greeting",
                    required=True, enabled=True, body="snapshot-version",
                ).encode("utf-8")
                greeting.write_bytes(asset_during_backup)

                compression_started = threading.Event()
                resume_compression = threading.Event()
                restore_waiting_for_lock = asyncio.Event()
                request_role = contextvars.ContextVar("backup_restore_role", default="")
                original_write = zipfile.ZipFile.write
                original_acquire = asyncio.Lock.acquire

                def pause_compression(archive, *args, **kwargs):
                    if kwargs.get("arcname") == "support.sqlite":
                        compression_started.set()
                        if not resume_compression.wait(5):
                            raise TimeoutError("backup compression was not released")
                    return original_write(archive, *args, **kwargs)

                async def observe_lock_acquire(lock):
                    if (
                        lock in shared_locks and request_role.get() == "restore" and lock.locked()
                    ):
                        restore_waiting_for_lock.set()
                    return await original_acquire(lock)

                async def create_snapshot():
                    token = request_role.set("backup")
                    try:
                        return await client.post(
                            "/dashboard/admin/history/backup",
                            content=b"include_assets=yes",
                            headers={**auth_headers, "content-type": "application/x-www-form-urlencoded"},
                        )
                    finally:
                        request_role.reset(token)

                async def restore_snapshot():
                    token = request_role.set("restore")
                    try:
                        return await client.post(
                            "/dashboard/admin/history/restore",
                            data={"confirm": "yes", "restore_assets": "yes"},
                            files={"backup_file": ("restore.zip", restore_source.content, "application/zip")},
                            headers=auth_headers,
                        )
                    finally:
                        request_role.reset(token)

                backup_task = restore_task = None
                try:
                    with (
                        patch.object(zipfile.ZipFile, "write", pause_compression),
                        patch.object(asyncio.Lock, "acquire", observe_lock_acquire),
                    ):
                        backup_task = asyncio.create_task(create_snapshot(), name="history-backup")
                        self.assertTrue(
                            await asyncio.to_thread(compression_started.wait, 5),
                            "backup did not reach compression after taking its snapshot",
                        )
                        restore_task = asyncio.create_task(restore_snapshot(), name="history-restore")
                        await asyncio.wait_for(restore_waiting_for_lock.wait(), timeout=5)
                        self.assertFalse(restore_task.done(), "restore must wait for backup compression")
                finally:
                    resume_compression.set()
                    tasks = [task for task in (backup_task, restore_task) if task is not None]
                    if tasks:
                        await asyncio.gather(*tasks, return_exceptions=True)

                self.assertIsNotNone(backup_task)
                self.assertIsNotNone(restore_task)
                backup_response = backup_task.result()
                restore_response = restore_task.result()
                self.assertEqual(backup_response.status_code, 200)
                self.assertEqual(restore_response.status_code, 303)
                self.assertIn("result=history-restored", restore_response.headers["location"])

                snapshot_db = self.root / "snapshot.sqlite"
                with zipfile.ZipFile(io.BytesIO(backup_response.content)) as archive:
                    self.assertEqual(
                        archive.read("assets/templates/greeting.md"), asset_during_backup,
                    )
                    snapshot_db.write_bytes(archive.read("support.sqlite"))
                with closing(sqlite3.connect(snapshot_db)) as snapshot:
                    snapshot_message = snapshot.execute(
                        "SELECT content FROM inbound_events WHERE msg_id = ?",
                        ("snapshot-version-message",),
                    ).fetchone()
                self.assertEqual(snapshot_message[0], "snapshot-version")

        asyncio.run(exercise_backup_and_restore())
        with self.store._lock:
            restore_message = self.store._conn.execute(
                "SELECT content FROM inbound_events WHERE msg_id = ?",
                ("restore-version-message",),
            ).fetchone()
            snapshot_message = self.store._conn.execute(
                "SELECT content FROM inbound_events WHERE msg_id = ?",
                ("snapshot-version-message",),
            ).fetchone()
        self.assertEqual(restore_message[0], "restore-version")
        self.assertIsNone(snapshot_message)
        self.assertEqual(greeting.read_bytes(), asset_before_restore)

    def test_history_restore_rejects_symlinked_asset_directory(self) -> None:
        from support_backend.asset_restore import stage_asset_restore

        target = self.root / "asset-target"
        target.mkdir()
        keep = target / "0. keep.md"
        remove = target / "0. remove.md"
        keep.write_text("keep", encoding="utf-8")
        remove.write_text("remove", encoding="utf-8")
        linked = self.root / "asset-link"
        linked.symlink_to(target, target_is_directory=True)

        with self.assertRaisesRegex(OSError, "unsafe_asset_path"):
            stage_asset_restore(
                self.store.db_path, self.store.maintenance_epoch + 1, {"corpus": {}}, None,
                {"corpus": linked}, max_bytes=1024, max_files=10,
            )

        self.assertEqual(keep.read_text(encoding="utf-8"), "keep")
        self.assertEqual(remove.read_text(encoding="utf-8"), "remove")

    def test_backup_asset_count_includes_eval_and_seed_files(self) -> None:
        from support_backend import dashboard_backup

        asset_dirs = {"eval": self.runtime_root / "eval", "runtime_root": self.runtime_root}
        with (
            patch.object(dashboard_backup, "_MAX_BACKUP_ASSET_FILES", 1),
            self.assertRaisesRegex(ValueError, "backup_too_large"),
        ):
            dashboard_backup._collect_backup_asset_entries(asset_dirs)

    def _backup_assets(self):
        return self.client.https_request(
            "POST", "/dashboard/admin/history/backup", body=b"include_assets=yes",
            headers=self.admin_post_headers,
        )

    def test_history_backup_rejects_symlinked_asset_directories(self) -> None:
        message = "history remains available without assets"
        self.store.ingest_event(
            {
                "to_user": "official-acct",
                "from_user": "reader-symlink-backup",
                "msg_type": "text",
                "msg_id": "symlink-backup-message",
                "content": message,
            },
            FilterDecision(category="question", reason="normal", normalized_text=message),
        )
        history_db = self.root / "history-only.sqlite"
        for directory, dangling in (
            (self.templates_dir, False),
            (self.templates_dir, True),
            (self.dynamic_corpus_dir, False),
            (self.dynamic_corpus_dir, True),
        ):
            with self.subTest(category=directory.name, dangling=dangling), ExitStack() as cleanup:
                original = directory.rename(self.root / f"original-{directory.name}")
                cleanup.callback(original.rename, directory)
                contents = {path.name: path.read_bytes() for path in original.iterdir()}
                target = self.root / "missing-asset-directory" if dangling else original
                directory.symlink_to(target, target_is_directory=True)
                cleanup.callback(directory.unlink, missing_ok=True)

                rejected = self._backup_assets()
                self.assertEqual(rejected.status_code, 409)
                self.assertNotIn("content-disposition", rejected.headers)
                self.assertFalse(zipfile.is_zipfile(io.BytesIO(rejected.body)))

                history_only = self.client.https_request(
                    "POST", "/dashboard/admin/history/backup", body=b"", headers=self.admin_post_headers,
                )
                self.assertEqual(history_only.status_code, 200)
                with zipfile.ZipFile(io.BytesIO(history_only.body)) as archive:
                    self.assertFalse(any(name.startswith("assets/") for name in archive.namelist()))
                    history_db.write_bytes(archive.read("support.sqlite"))
                with closing(sqlite3.connect(history_db)) as snapshot:
                    row = snapshot.execute(
                        "SELECT content FROM inbound_events WHERE msg_id = ?", ("symlink-backup-message",),
                    ).fetchone()
                self.assertEqual(row, (message,))
                self.assertEqual(directory.readlink(), target)
                self.assertEqual({path.name: path.read_bytes() for path in original.iterdir()}, contents)
                if dangling:
                    self.assertFalse(os.path.lexists(target))

    def test_history_backup_assets_rejects_invalid_sources(self) -> None:
        private_text = b"private-backup-asset-content"
        self.assertTrue((self.dynamic_presets_dir / "1. 开馆时间.md").is_file())
        self.app.state.eval_dir = self.runtime_root / "eval"
        conflicts = {
            f"templates/duplicate-{suffix}.md": render_template_markdown(
                template_id="backup_conflict", title="临时问候", slot="custom",
                required=False, enabled=True, body=f"{private_text.decode()} {suffix}",
            ).encode()
            for suffix in ("a", "b")
        }
        for case, files in (
            ("legacy_blank_preset", {
                "presets/1. legacy-empty.md": b"---\nid: legacy-empty\ntitle: " + private_text + b"\n---\n \n",
            }),
            ("invalid_utf8", {"corpus/0. invalid-encoding.md": private_text + b"\xff\n"}),
            ("nul", {"corpus/0. nul.md": private_text + b"\x00\n"}),
            ("template", {"templates/broken.md": b"---\nid: [unclosed\n---\n" + private_text + b"\n"}),
            ("eval", {f"eval/{EVAL_CASES_FILENAME}": b'{"private":"' + private_text + b'"\n'}),
            ("seed_state", {".seed-state.json": b'{"private":"' + private_text + b'"\n'}),
            ("catalog_conflict", conflicts),
        ):
            with self.subTest(case=case), ExitStack() as restore_files:
                for relative_path, content in files.items():
                    path = self.runtime_root / relative_path
                    if path.exists():
                        restore_files.callback(path.write_bytes, path.read_bytes())
                    else:
                        restore_files.callback(path.unlink, missing_ok=True)
                    path.write_bytes(content)

                rejected = self._backup_assets()
                self.assertEqual(rejected.status_code, 409)
                self.assertNotIn("content-disposition", rejected.headers)
                self.assertFalse(zipfile.is_zipfile(io.BytesIO(rejected.body)))
                self.assertTrue(any(name in rejected.text for name in files), rejected.text)
                self.assertNotIn(private_text, rejected.body)
                self.assertNotIn(str(self.root), rejected.text)
                self.assertNotIn(str(self.root).encode(), rejected.body)

                history_only = self.client.https_request(
                    "POST", "/dashboard/admin/history/backup", body=b"", headers=self.admin_post_headers,
                )
                self.assertEqual(history_only.status_code, 200)
                with zipfile.ZipFile(io.BytesIO(history_only.body)) as archive:
                    names = archive.namelist()
                    self.assertIn("support.sqlite", names)
                    self.assertFalse(any(name.startswith("assets/") for name in names))

    def test_history_export_rejects_background_only_corpus(self) -> None:
        for path in self.dynamic_corpus_dir.iterdir():
            path.unlink()
        (self.dynamic_corpus_dir / "9. xxx.txt").write_bytes(b"Background notes\n")
        self.assertTrue(is_category_seeded(self.runtime_root, "corpus"))

        rejected = self._backup_assets()
        self.assertEqual(rejected.status_code, 409)
        self.assertNotIn("content-disposition", rejected.headers)
        self.assertFalse(zipfile.is_zipfile(io.BytesIO(rejected.body)))

    def test_history_backup_rejects_non_discoverable_markdown_assets(self) -> None:
        database = self.root / "backup.sqlite"
        self.store.export_sqlite_backup(database)
        sqlite = database.read_bytes()
        greeting = self.templates_dir / "greeting.md"
        preset = self.dynamic_presets_dir / "1. 开馆时间.md"
        for category, original, filename in (
            ("templates", greeting, "greeting.MD"),
            ("presets", preset, "1.md"),
            ("presets", preset, "1. 开馆时间.MD"),
        ):
            with self.subTest(category=category, filename=filename):
                content = original.read_bytes()
                invalid = original.with_name(filename)
                original.rename(invalid)
                try:
                    rejected = self._backup_assets()
                finally:
                    invalid.rename(original)
                self.assertEqual(rejected.status_code, 409)
                self.assertNotIn("content-disposition", rejected.headers)

                backup = _make_asset_backup({"support.sqlite": sqlite, f"assets/{category}/{filename}": content})
                with zipfile.ZipFile(io.BytesIO(backup)) as archive:
                    self.assertEqual(json.loads(archive.read("backup-manifest.json")), {
                        "includes_assets": True, "asset_file_count": 1, "asset_total_bytes": len(content),
                        "empty_asset_categories": [], "asset_truncated": False, "asset_omitted_count": 0,
                    })
                epoch = self.store.maintenance_epoch
                self.assertIn("result=history-restore-corrupt", self._restore_backup(backup))
                self.assertEqual(self.store.maintenance_epoch, epoch)
                self.assertEqual(original.read_bytes(), content)
                self.assertFalse(invalid.exists())

    def test_hidden_template_blocks_incomplete_backup_and_survives_older_restore(self) -> None:
        original = self._backup_assets()
        self.assertEqual(original.status_code, 200)
        hidden = self.templates_dir / ".custom-reply.md"
        content = render_template_markdown(
            template_id="custom_reply", title="临时通知", slot="custom", required=False,
            enabled=True, body="周五闭馆。",
        ).encode()
        hidden.write_bytes(content)
        self.assertEqual(self.responder.reload_templates().get_reply("custom_reply"), "周五闭馆。")
        rejected = self._backup_assets()
        self.assertEqual(rejected.status_code, 409)
        self.assertNotIn("content-disposition", rejected.headers)

        self.assertIn("result=history-restored", self._restore_backup(original.body))
        self.assertEqual(hidden.read_bytes(), content)
        self.assertEqual(self.responder.template_catalog.get_reply("custom_reply"), "周五闭馆。")

    def test_restore_does_not_replace_a_local_symlink(self) -> None:
        original = self._backup_assets()
        self.assertEqual(original.status_code, 200)
        template = self.templates_dir / "greeting.md"
        target = self.root / "local.md"
        template.rename(target)
        template.symlink_to(target)
        epoch = self.store.maintenance_epoch
        self.assertIn("result=history-restore-corrupt", self._restore_backup(original.body))
        self.assertEqual(self.store.maintenance_epoch, epoch)
        self.assertEqual(template.readlink(), target)

    def test_backup_rejects_unrestorable_runtime_asset_names_and_links(self) -> None:
        from support_backend.dashboard_backup import _collect_backup_asset_entries

        for name in ("0. guide.txt", "0. bad\\name.md", "9. line\nbreak.md", "0. link.md"):
            with self.subTest(name=name):
                path = self.dynamic_corpus_dir / name
                if name == "0. link.md":
                    path.symlink_to(self.dynamic_corpus_dir / "0. 常见问题.md")
                else:
                    path.write_text("内容", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "unsafe_backup_asset"):
                    _collect_backup_asset_entries({"corpus": self.dynamic_corpus_dir})
                path.unlink()

    def test_history_backup_rejects_excess_asset_file_count(self) -> None:
        from support_backend import dashboard_backup

        with patch.object(dashboard_backup, "_MAX_BACKUP_ASSET_FILES", 1):
            (self.dynamic_corpus_dir / "0. backup-limit-a.md").write_text("a", encoding="utf-8")
            (self.dynamic_corpus_dir / "9. backup-limit-b.md").write_text("b", encoding="utf-8")
            response = self.client.https_request(
                "POST", "/dashboard/admin/history/backup", body=b"include_assets=yes",
                headers=self.admin_post_headers,
            )
        self.assertEqual(response.status_code, 413)

    def test_history_backup_rejects_unrestorable_sizes(self) -> None:
        for setting in ("MAX_BACKUP_SQLITE_BYTES", "MAX_BACKUP_UPLOAD_BYTES",
                        "MAX_UPLOAD_FILE_BYTES", "_MAX_BACKUP_ASSETS_TOTAL_BYTES"):
            with self.subTest(setting=setting), patch(f"support_backend.dashboard_backup.{setting}", 100):
                response = self.client.https_request(
                    "POST", "/dashboard/admin/history/backup", body=b"include_assets=yes",
                    headers=self.admin_post_headers,
                )
                self.assertEqual(response.status_code, 413)
                self.assertNotIn("content-disposition", response.headers)

    def _restore_backup(self, archive: bytes, *, restore_assets: bool = True) -> str:
        body, content_type = _multipart_body(
            {"confirm": "yes", "restore_assets": "yes" if restore_assets else "no"},
            [("backup_file", "backup.zip", archive)],
        )
        result = self.client.https_request(
            "POST", "/dashboard/admin/history/restore", body=body,
            headers={**self.admin_post_headers, "content-type": content_type},
        )
        self.assertEqual(result.status_code, 303)
        return result.headers["location"]

    def test_history_restore_rejects_unmanaged_target_corpus(self) -> None:
        from support_backend.dashboard_backup import build_history_backup_zip, extract_backup_upload

        source = self.root / "backup-corpus"
        source.mkdir()
        incoming = source / "0. Archived.md"
        content = b"# Archived guide\n\nLibrary services.\n"
        live = {path: path.read_bytes() for path in self.dynamic_corpus_dir.iterdir() if path.is_file()}
        for empty in (True, False):
            if not empty:
                incoming.write_bytes(content)
            backup, *_ = build_history_backup_zip(
                self.store, relay_store=None, operator="admin", now_epoch=self.store.now(),
                include_assets=True, asset_dirs={"corpus": source},
            )
            extracted, empty_categories = {}, set()
            extract_backup_upload("backup.zip", backup, self.root,
                                  extracted_assets=extracted, empty_categories=empty_categories)
            self.assertEqual(extracted, {} if empty else {f"corpus/{incoming.name}": content})
            self.assertEqual(empty_categories, {"corpus"} if empty else set())

            for filename in ("0. Public.txt", "9. Background.TXT"):
                with self.subTest(empty=empty, filename=filename):
                    unsupported = self.dynamic_corpus_dir / filename
                    unsupported.write_bytes(b"Live text corpus\n")
                    epoch = self.store.maintenance_epoch
                    try:
                        self.assertIn("result=history-restore-corrupt", self._restore_backup(backup))
                        self.assertEqual(self.store.maintenance_epoch, epoch)
                        self.assertEqual({path: path.read_bytes() for path in live}, live)
                        self.assertEqual(unsupported.read_bytes(), b"Live text corpus\n")
                        self.assertFalse((self.dynamic_corpus_dir / incoming.name).exists())
                    finally:
                        unsupported.unlink(missing_ok=True)
        self.manager.wait_for_idle(timeout=5.0)
        self.assertFalse(self.rebuild_calls)
        self.assertIsNone(pending_corpus_index_rebuild(self.store.db_path))

    def test_history_restore_without_selected_corpus_preserves_unmanaged_files(self) -> None:
        for filename in ("0. Public.txt", "9. Background.TXT"):
            (self.dynamic_corpus_dir / filename).write_bytes(b"Live text corpus\n")
        live = {path: path.read_bytes() for path in self.dynamic_corpus_dir.iterdir() if path.is_file()}
        preset = self.dynamic_presets_dir / "1. 开馆时间.md"
        original = preset.read_bytes()
        archived = original + b"\nArchived opening hours.\n"
        database = self.root / "backup.sqlite"
        self.store.export_sqlite_backup(database)
        entries = {"support.sqlite": database.read_bytes(), f"assets/presets/{preset.name}": archived}
        for restore_assets in (False, True):
            with self.subTest(restore_assets=restore_assets):
                selected = entries if restore_assets else {**entries, "assets/corpus/0. Archived.md": b"Archive\n"}
                epoch = self.store.maintenance_epoch
                location = self._restore_backup(_make_asset_backup(selected), restore_assets=restore_assets)
                self.assertIn("result=history-restored", location)
                self.assertGreater(self.store.maintenance_epoch, epoch)
                self.assertEqual(
                    {path: path.read_bytes() for path in self.dynamic_corpus_dir.iterdir() if path.is_file()}, live,
                )
                self.assertEqual(preset.read_bytes(), archived if restore_assets else original)
        self.manager.wait_for_idle(timeout=5.0)
        self.assertFalse(self.rebuild_calls)
        self.assertIsNone(pending_corpus_index_rebuild(self.store.db_path))

    def test_restore_empty_corpus_and_presets_removes_new_files_and_refreshes_index(self) -> None:
        for directory in (self.dynamic_corpus_dir, self.dynamic_presets_dir):
            for path in directory.glob("*.md"):
                path.unlink()
        backup = self.client.https_request(
            "POST", "/dashboard/admin/history/backup", body=b"include_assets=yes",
            headers=self.admin_post_headers,
        )
        self.assertEqual(backup.status_code, 200)
        corpus = self.dynamic_corpus_dir / "0. 新资料.md"
        preset = self.dynamic_presets_dir / "1. 新模板.md"
        for path in (corpus, preset):
            path.write_text("新增内容", encoding="utf-8")
        self.assertIn("result=history-restored", self._restore_backup(backup.body))
        status = self.manager.wait_for_idle(timeout=5.0)
        self.assertEqual(status.state, "succeeded", status.error_message)
        self.assertEqual((status.doc_count, status.chunk_count), (0, 0))
        self.assertIsNone(pending_corpus_index_rebuild(self.store.db_path))
        self.assertFalse(corpus.exists())
        self.assertFalse(preset.exists())
        self.assertEqual(len(self.rebuild_calls), 1)
        self.assertIsNotNone(self.rebuild_calls[0]["restore_generation"])

    def test_only_explicitly_empty_categories_are_cleared_without_asset_files(self) -> None:
        from support_backend.dashboard_backup import build_history_backup_zip

        empty = self.root / "empty"
        empty.mkdir()
        backup, *_ = build_history_backup_zip(
            self.store, relay_store=None, operator="admin", now_epoch=self.store.now(),
            include_assets=True, asset_dirs={"corpus": empty},
        )
        with zipfile.ZipFile(io.BytesIO(backup)) as archive:
            entries = {name: archive.read(name) for name in archive.namelist()}
        manifest = json.loads(entries["backup-manifest.json"])
        manifest["includes_assets"] = False
        entries["backup-manifest.json"] = json.dumps(manifest).encode()
        self.assertIn("result=history-restore-corrupt", self._restore_backup(_make_zip_bytes(entries)))
        self.assertTrue((self.dynamic_corpus_dir / "0. 常见问题.md").exists())

        self.assertIn("result=history-restored", self._restore_backup(backup))
        status = self.manager.wait_for_idle(timeout=5.0)
        self.assertEqual(status.state, "succeeded", status.error_message)
        self.assertEqual((status.doc_count, status.chunk_count), (0, 0))
        self.assertIsNone(pending_corpus_index_rebuild(self.store.db_path))
        self.assertFalse(list(self.dynamic_corpus_dir.glob("*.md")))
        self.assertTrue((self.dynamic_presets_dir / "1. 开馆时间.md").exists())
        self.assertEqual(len(self.rebuild_calls), 1)
        self.assertIsNotNone(self.rebuild_calls[0]["restore_generation"])

    def test_restore_preserves_exact_asset_limits_for_next_backup(self) -> None:
        from support_backend.dashboard_backup import MAX_UPLOAD_FILE_BYTES, _MAX_BACKUP_ASSETS_TOTAL_BYTES

        def backup() -> bytes:
            response = self._backup_assets()
            self.assertEqual(response.status_code, 200)
            return response.body

        seed = self.runtime_root / ".seed-state.json"
        compact = json.dumps(json.loads(seed.read_bytes()), separators=(",", ":")).encode()
        seed.write_bytes(compact)
        with zipfile.ZipFile(io.BytesIO(backup())) as archive:
            used = json.loads(archive.read("backup-manifest.json"))["asset_total_bytes"]
        remaining = _MAX_BACKUP_ASSETS_TOTAL_BYTES - used
        block = b"a" * MAX_UPLOAD_FILE_BYTES
        for offset in range(0, remaining, len(block)):
            (self.dynamic_corpus_dir / f"9. {offset}.md").write_bytes(block[:remaining - offset])
        exact = backup()
        largest = self.dynamic_corpus_dir / "9. 0.md"
        largest.unlink()
        self.assertIn("result=history-restored", self._restore_backup(exact))
        self.assertEqual(largest.read_bytes(), block)
        self.assertEqual(seed.read_bytes(), compact)
        with zipfile.ZipFile(io.BytesIO(backup())) as archive:
            manifest = json.loads(archive.read("backup-manifest.json"))
            self.assertEqual(manifest["asset_total_bytes"], _MAX_BACKUP_ASSETS_TOTAL_BYTES)

    def test_corpus_edits_wait_for_restore_snapshot_and_publish_or_rollback(self) -> None:
        archived = "9. Archived.md"
        markdown = "# Handbook\n\nA guide to library services.\n"
        database = self.root / "restore-corpus.sqlite"
        self.store.export_sqlite_backup(database)
        archive = _make_asset_backup({
            "support.sqlite": database.read_bytes(), f"assets/corpus/{archived}": markdown.encode(),
        })
        body, content_type = _multipart_body(
            {"confirm": "yes", "restore_assets": "yes"}, [("backup_file", "backup.zip", archive)],
        )
        flock = fcntl.flock
        stage = dashboard_module.stage_asset_restore
        publish = dashboard_module._write_validated_backup_assets
        undo = dashboard_module._restore_backup_asset_targets

        for final_phase in ("publish", "rollback"):
            with self.subTest(final_phase=final_phase):
                corpus = self.runtime_root / f"initially-missing-{final_phase}"
                self.responder.dynamic_corpus_dir = self.manager.dynamic_corpus_dir = corpus
                phases = ("snapshot", final_phase)
                paused = {phase: threading.Event() for phase in phases}
                resume = {phase: threading.Event() for phase in phases}
                attempted = {phase: threading.Event() for phase in phases}
                blocked = {phase: threading.Event() for phase in phases}
                editor = threading.local()

                def pause(phase: str) -> None:
                    paused[phase].set()
                    self.assertTrue(resume[phase].wait(5), f"restore did not resume at {phase}")

                def pause_before_snapshot(*args, **kwargs):
                    pause("snapshot")
                    return stage(*args, **kwargs)

                def publish_backup(*args, **kwargs):
                    if final_phase == "publish":
                        pause("publish")
                    result = publish(*args, **kwargs)
                    if final_phase == "rollback":
                        raise OSError("asset publish interrupted")
                    return result

                def rollback_backup(*args, **kwargs):
                    pause("rollback")
                    return undo(*args, **kwargs)

                def observe_editor_lock(fd, operation):
                    phase = getattr(editor, "phase", None)
                    if phase is None or operation != fcntl.LOCK_EX:
                        return flock(fd, operation)
                    editor.phase = None
                    try:
                        flock(fd, operation | fcntl.LOCK_NB)
                    except BlockingIOError:
                        blocked[phase].set()
                        attempted[phase].set()
                        return flock(fd, operation)
                    attempted[phase].set()

                def edit_corpus(phase: str):
                    editor.phase = phase
                    return self.manager.write_corpus_document(f"9. Edit {phase}.md", markdown, actor="test")

                with (
                    patch.object(fcntl, "flock", observe_editor_lock),
                    patch.object(dashboard_module, "stage_asset_restore", side_effect=pause_before_snapshot),
                    patch.object(dashboard_module, "_write_validated_backup_assets", side_effect=publish_backup),
                    patch.object(dashboard_module, "_restore_backup_asset_targets", side_effect=rollback_backup),
                    ThreadPoolExecutor(max_workers=3) as workers,
                ):
                    restored = workers.submit(
                        self.client.https_request, "POST", "/dashboard/admin/history/restore", body=body,
                        headers={**self.admin_post_headers, "content-type": content_type},
                    )
                    editors = []
                    try:
                        for phase in phases:
                            self.assertTrue(paused[phase].wait(5), f"restore did not reach {phase}")
                            editors.append(workers.submit(edit_corpus, phase))
                            self.assertTrue(attempted[phase].wait(5), f"editor did not reach the lock at {phase}")
                            self.assertTrue(blocked[phase].is_set(), f"editor acquired the lock during {phase}")
                            if phase == "snapshot":
                                self.assertFalse(corpus.exists())
                            resume[phase].set()
                    finally:
                        for signal in resume.values():
                            signal.set()
                    response = restored.result(timeout=5)
                    for edit in editors:
                        path, _ = edit.result(timeout=5)
                        self.assertEqual(path.read_text(), markdown)
                outcome = "history-restored" if final_phase == "publish" else "history-restore-failed"
                self.assertIn(f"result={outcome}", response.headers["location"])
                self.assertEqual((corpus / archived).exists(), final_phase == "publish")
                self.manager.wait_for_idle(timeout=5.0)

    def test_incomplete_legacy_assets_allow_only_history_restore(self) -> None:
        database = self.root / "backup.sqlite"
        self.store.export_sqlite_backup(database)
        entries = {"support.sqlite": database.read_bytes(), "assets/corpus/9. 本馆简介.md": b"background"}
        live = {path: path.read_bytes() for path in self.dynamic_corpus_dir.glob("*.md")}
        for manifest in (None, b'{"asset_truncated":true,"asset_omitted_count":1}'):
            with self.subTest(manifest=manifest):
                if manifest is not None:
                    entries["backup-manifest.json"] = manifest
                archive = _make_zip_bytes(entries)
                epoch = self.store.maintenance_epoch
                self.assertIn("result=history-restore-corrupt", self._restore_backup(archive))
                self.assertEqual(self.store.maintenance_epoch, epoch)
                self.assertEqual({path: path.read_bytes() for path in live}, live)
                self.assertIn("result=history-restored", self._restore_backup(archive, restore_assets=False))
                self.assertGreater(self.store.maintenance_epoch, epoch)
                self.assertEqual({path: path.read_bytes() for path in live}, live)
        self.assertFalse(self.rebuild_calls)

    def test_ambiguous_or_inconsistent_asset_manifest_rejects_entire_restore(self) -> None:
        database = self.root / "backup.sqlite"
        self.store.export_sqlite_backup(database)
        entries = {"support.sqlite": database.read_bytes(), "assets/corpus/9. 本馆简介.md": b"background"}
        with zipfile.ZipFile(io.BytesIO(_make_asset_backup(entries))) as archive:
            raw = archive.read("backup-manifest.json")
        manifest = json.loads(raw)
        epoch = self.store.maintenance_epoch

        def reject(data: bytes) -> None:
            entries["backup-manifest.json"] = data
            self.assertIn("result=history-restore-corrupt", self._restore_backup(_make_zip_bytes(entries)))
            self.assertEqual(self.store.maintenance_epoch, epoch)

        reject(b"{invalid")
        reject(b'{"asset_truncated":true,' + raw[1:])
        for field in manifest:
            with self.subTest(missing=field):
                reject(json.dumps({k: v for k, v in manifest.items() if k != field}).encode())
        for field, value in (
            ("includes_assets", False), ("asset_truncated", True), ("asset_omitted_count", 1),
            ("asset_file_count", 2), ("asset_total_bytes", 0), ("asset_file_count", True),
            ("asset_omitted_count", False), ("asset_truncated", 0), ("asset_total_bytes", 10.0),
            ("empty_asset_categories", None), ("empty_asset_categories", ["corpus"]),
            ("empty_asset_categories", ["presets", "presets"]), ("empty_asset_categories", ["eval"]),
            ("empty_asset_categories", ["unknown"]),
        ):
            with self.subTest(field=field, value=value):
                reject(json.dumps({**manifest, field: value}).encode())

        entries["backup-manifest.json"] = raw
        duplicate = io.BytesIO(_make_zip_bytes(entries))
        with zipfile.ZipFile(duplicate, "a") as archive, self.assertWarns(UserWarning):
            archive.writestr("backup-manifest.json", raw)
        self.assertIn("result=history-restore-corrupt", self._restore_backup(duplicate.getvalue()))
        self.assertEqual(self.store.maintenance_epoch, epoch)
        self.assertTrue((self.dynamic_corpus_dir / "0. 常见问题.md").exists())
        self.assertTrue((self.dynamic_presets_dir / "1. 开馆时间.md").exists())

    def test_history_backup_and_restore_assets_round_trip(self) -> None:
        # 1) Customize a template and verify admin panel exposes both asset checkboxes.
        admin_page = self.client.https_request("GET", "/dashboard/admin", headers=self.admin_auth)
        self.assertEqual(admin_page.status_code, 200)
        self.assertIn('name="include_assets"', admin_page.text)
        self.assertIn('name="restore_assets"', admin_page.text)

        custom_greeting = "您好！这是备份前的专属问候文案。"
        (self.templates_dir / "greeting.md").write_text(
            render_template_markdown(
                template_id="greeting",
                title="读者问候",
                slot="greeting",
                required=True,
                enabled=True,
                body=custom_greeting,
            ),
            encoding="utf-8",
        )
        self.responder.reload_templates()

        # 2) Backup with include_assets=yes
        corpus = self.dynamic_corpus_dir / "0. 常见问题.MD"
        corpus.with_suffix(".md").rename(corpus)
        corpus_content = corpus.read_bytes()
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
            self.assertEqual(zf.read(f"assets/corpus/{corpus.name}"), corpus_content)
        self.assertTrue(manifest["includes_assets"])
        self.assertGreater(manifest["asset_file_count"], 10)
        self.assertIn("assets/presets/1. 开馆时间.md", names)
        self.assertIn("assets/templates/greeting.md", names)
        self.assertIn("assets/filters/emergency_safety.md", names)
        self.assertIn("assets/.seed-state.json", names)

        # 3) Mutate/delete runtime assets on disk after backup!
        corpus.unlink()
        (self.templates_dir / "greeting.md").write_text(
            render_template_markdown(
                template_id="greeting",
                title="读者问候",
                slot="greeting",
                required=True,
                enabled=True,
                body="被覆盖的临时问候文案",
            ),
            encoding="utf-8",
        )
        self.responder.reload_templates()
        self.assertEqual(self.responder.template_catalog.get_reply("greeting"), "被覆盖的临时问候文案")

        # 4) Restore with restore_assets=yes -> restores all assets, hot-reloads, and rebuilds index!
        mp_restore, ct_restore = _multipart_body(
            {"confirm": "yes", "restore_assets": "yes"},
            [("backup_file", "backup.zip", backup_zip_bytes)],
        )
        reloads_p_before = self.responder.preset_reloads
        reloads_t_before = self.responder.template_reloads
        reloads_f_before = self.responder.filter_reloads
        r_restore = self.client.https_request(
            "POST",
            "/dashboard/admin/history/restore",
            body=mp_restore,
            headers={**self.admin_auth, "origin": _PUBLIC_ORIGIN, "content-type": ct_restore},
        )
        self.assertEqual(r_restore.status_code, 303)
        self.assertIn("result=history-restored", r_restore.headers["location"])
        self.assertIn("assets=", r_restore.headers["location"])
        self.manager.wait_for_idle(timeout=5.0)
        self.assertEqual(corpus.read_bytes(), corpus_content)
        self.assertEqual(self.responder.template_catalog.get_reply("greeting"), custom_greeting)
        self.assertGreater(self.responder.preset_reloads, reloads_p_before)
        self.assertGreater(self.responder.template_reloads, reloads_t_before)
        self.assertGreater(self.responder.filter_reloads, reloads_f_before)
        self.assertEqual(len(self.rebuild_calls), 1)
        self.assertTrue(is_category_seeded(self.runtime_root, "corpus"))

        # 5) Malicious backup ZIP with invalid assets category path rejected as corrupt!
        with zipfile.ZipFile(io.BytesIO(backup_zip_bytes), "r") as orig:
            entries = {info.filename: orig.read(info.filename) for info in orig.infolist() if not info.is_dir()}
        entries["assets/evil_cat/hack.md"] = b"---\ntitle: x\n---\nbody\n"
        bad_zip = _make_zip_bytes(entries)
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

    def test_editor_csp_pending_dialogs_json_filter_test_and_scoped_export(self) -> None:
        # Template & Filter create/edit pages are strict CSP clean and embed draft tester.
        for path, query in (
            ("/dashboard/admin/rag/templates/edit", "mode=create&tab=templates"),
            ("/dashboard/admin/rag/templates/edit", "template_id=greeting&tab=templates"),
            ("/dashboard/admin/rag/filters/edit", "mode=create&tab=filters"),
            ("/dashboard/admin/rag/filters/edit", "rule_id=emergency_safety&tab=filters"),
            ("/dashboard/admin/rag/corpus/edit", "filename=0.%20%E5%B8%B8%E8%A7%81%E9%97%AE%E9%A2%98.md&tab=tier2"),
        ):
            r = self.client.https_request("GET", path, query=query, headers=self.admin_auth)
            self.assertEqual(r.status_code, 200, f"GET {path}?{query} failed")
            self._assert_csp_clean(r.text, r.headers)

        # Slow POST actions carry data-pending-immediate="1" for live progress dialog.
        rag_all = self.client.https_request("GET", "/dashboard/admin/rag", query="tab=all", headers=self.admin_auth)
        self.assertIn('action="/dashboard/admin/rag/upload"', rag_all.text)
        self.assertIn('action="/dashboard/admin/rag/presets/delete" data-pending-immediate="1"', rag_all.text)
        self.assertIn('action="/dashboard/admin/rag/dynamic/delete" data-pending-immediate="1"', rag_all.text)

        # JSON payload to POST /dashboard/admin/rag/filters/test works cleanly.
        r_json = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/filters/test",
            body=json.dumps({"sample_text": "好的，谢谢老师！"}).encode("utf-8"),
            headers={
                **self.admin_auth,
                "origin": _PUBLIC_ORIGIN,
                "content-type": "application/json",
            },
        )
        self.assertEqual(r_json.status_code, 200)
        parsed = json.loads(r_json.text)
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["category"], "invalid")
        self.assertTrue(parsed["is_closing_ack"])

        # Scoped export & invalid scope handling.
        r_tpl_exp = self.client.https_request(
            "GET", "/dashboard/admin/rag/export", query="scope=templates", headers=self.admin_auth
        )
        self.assertEqual(r_tpl_exp.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(r_tpl_exp.body), "r") as zf:
            names = set(zf.namelist())
        self.assertIn("templates/greeting.md", names)
        self.assertFalse(any(n.startswith("filters/") or n.startswith("corpus/") for n in names))

        r_bad_scope = self.client.https_request(
            "GET", "/dashboard/admin/rag/export", query="scope=unknown", headers=self.admin_auth
        )
        self.assertEqual(r_bad_scope.status_code, 400)

    def test_corrupt_backup_asset_preserves_live_state_and_rolls_back_post_commit_failure(self) -> None:
        relay_store = RelayEventStore(self.runtime_root / "relay-events.jsonl")
        relay_store.record_event({"msg_id": "pre-backup-relay-1", "content": "pre"}, client_ip="127.0.0.1")
        self.app.state.relay_store = relay_store

        self.store.ingest_event(
            {
                "to_user": "official-acct",
                "from_user": "reader-pre",
                "msg_type": "text",
                "msg_id": "pre-backup-msg-1",
                "content": "备份前的咨询",
            },
            FilterDecision(category="question", reason="normal", normalized_text="备份前的咨询"),
        )
        assert self.store.media_store is not None
        pre_png = b"\x89PNG\r\n\x1a\n" + b"A" * 64
        pre_stored = self.store.media_store.save_bytes(pre_png)
        self.store.create_outbound_image_attachment(
            account_id="official-acct",
            reader_id="reader-pre",
            mime_type=pre_stored.mime_type,
            byte_size=pre_stored.byte_size,
            storage_name=pre_stored.storage_name,
            sha256=pre_stored.sha256,
            fetch_status="ready",
        )

        backup_resp = self.client.https_request(
            "POST",
            "/dashboard/admin/history/backup",
            body=urlencode({"include_assets": "yes", "include_media": "yes"}).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(backup_resp.status_code, 200)
        backup_zip_bytes = backup_resp.body

        # Seed distinct post-backup live DB, media, relay, and Markdown asset state.
        live_ingest = self.store.ingest_event(
            {
                "to_user": "official-acct",
                "from_user": "reader-live",
                "msg_type": "text",
                "msg_id": "post-backup-live-msg",
                "content": "备份后新增的在线读者问题",
            },
            FilterDecision(category="question", reason="normal", normalized_text="备份后新增的在线读者问题"),
        )
        self.assertGreater(live_ingest.seq, 0)
        live_png = b"\x89PNG\r\n\x1a\n" + b"Z" * 128
        live_stored = self.store.media_store.save_bytes(live_png)
        live_att_id = self.store.create_outbound_image_attachment(
            account_id="official-acct",
            reader_id="reader-live",
            mime_type=live_stored.mime_type,
            byte_size=live_stored.byte_size,
            storage_name=live_stored.storage_name,
            sha256=live_stored.sha256,
            fetch_status="ready",
        )
        relay_store.record_event({"msg_id": "post-backup-live-relay", "content": "live"}, client_ip="127.0.0.1")
        live_greeting = "备份后在线运行的问候文案。"
        (self.templates_dir / "greeting.md").write_text(
            render_template_markdown(
                template_id="greeting",
                title="读者问候",
                slot="greeting",
                required=True,
                enabled=True,
                body=live_greeting,
            ),
            encoding="utf-8",
        )
        self.responder.reload_templates()

        expected_counts = self.store.history_table_counts()
        expected_relay_snap = relay_store.snapshot_bytes()
        expected_media_files = self.store.media_store.list_existing_files()

        # 1) Corrupt Markdown asset inside valid ZIP category must fail pre-commit and leave live state untouched.
        with zipfile.ZipFile(io.BytesIO(backup_zip_bytes), "r") as orig:
            entries = {info.filename: orig.read(info.filename) for info in orig.infolist() if not info.is_dir()}
        entries["assets/templates/broken_tpl.md"] = b"---\nid: [unclosed\n---\nbad\n"
        bad_zip = _make_asset_backup(entries)
        mp_bad, ct_bad = _multipart_body(
            {"confirm": "yes", "restore_assets": "yes"},
            [("backup_file", "bad_assets.zip", bad_zip)],
        )
        r_bad = self.client.https_request(
            "POST",
            "/dashboard/admin/history/restore",
            body=mp_bad,
            headers={**self.admin_auth, "origin": _PUBLIC_ORIGIN, "content-type": ct_bad},
        )
        self.assertEqual(r_bad.status_code, 303)
        self.assertIn("result=history-restore-corrupt", r_bad.headers["location"])

        self.assertEqual(self.store.history_table_counts(), expected_counts)
        with self.store._lock:
            live_row = self.store._conn.execute(
                "SELECT content FROM inbound_events WHERE msg_id = ?", ("post-backup-live-msg",)
            ).fetchone()
            att_row = self.store._conn.execute(
                "SELECT fetch_status, storage_name FROM media_attachments WHERE attachment_id = ?",
                (live_att_id,),
            ).fetchone()
        self.assertIsNotNone(live_row)
        self.assertEqual(live_row["content"], "备份后新增的在线读者问题")
        self.assertIsNotNone(att_row)
        self.assertEqual(att_row["fetch_status"], "ready")
        self.assertEqual(att_row["storage_name"], live_stored.storage_name)
        self.assertEqual(self.store.media_store.list_existing_files(), expected_media_files)
        self.assertEqual(self.store.media_store.read_bytes(live_stored.storage_name), live_png)
        self.assertEqual(relay_store.snapshot_bytes(), expected_relay_snap)
        self.assertEqual(self.responder.template_catalog.get_reply("greeting"), live_greeting)

        # 2) Post-DB-commit failure (simulated reload failure after asset write) rolls back DB, media, relay, and assets.
        self.responder.fail_next_preset_reload = True
        mp_ok, ct_ok = _multipart_body(
            {"confirm": "yes", "restore_assets": "yes"},
            [("backup_file", "backup.zip", backup_zip_bytes)],
        )
        r_fail_post = self.client.https_request(
            "POST",
            "/dashboard/admin/history/restore",
            body=mp_ok,
            headers={**self.admin_auth, "origin": _PUBLIC_ORIGIN, "content-type": ct_ok},
        )
        self.assertEqual(r_fail_post.status_code, 303)
        self.assertIn("result=history-restore-corrupt", r_fail_post.headers["location"])

        self.assertEqual(self.store.history_table_counts(), expected_counts)
        with self.store._lock:
            live_row2 = self.store._conn.execute(
                "SELECT content FROM inbound_events WHERE msg_id = ?", ("post-backup-live-msg",)
            ).fetchone()
            att_row2 = self.store._conn.execute(
                "SELECT fetch_status, storage_name FROM media_attachments WHERE attachment_id = ?",
                (live_att_id,),
            ).fetchone()
        self.assertIsNotNone(live_row2)
        self.assertIsNotNone(att_row2)
        self.assertEqual(att_row2["fetch_status"], "ready")
        self.assertEqual(self.store.media_store.list_existing_files(), expected_media_files)
        self.assertEqual(self.store.media_store.read_bytes(live_stored.storage_name), live_png)
        self.assertEqual(relay_store.snapshot_bytes(), expected_relay_snap)
        self.assertEqual(self.responder.template_catalog.get_reply("greeting"), live_greeting)

    def test_preset_draft_publish_respects_deleted_seeded_static_preset_alias(self) -> None:
        self.assertTrue(is_category_seeded(self.runtime_root, "presets"))

        # Delete seeded static preset `opening-hours` (alias "几点开门") and create a new dynamic preset reusing it.
        r_del = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/presets/delete",
            body=urlencode({"preset_id": "opening-hours", "tab": "presets"}).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_del.status_code, 303)
        self.assertIn("result=preset-deleted", r_del.headers["location"])

        new_preset_md = (
            "---\n"
            'id: "new_opening_hours"\n'
            'title: "新版开馆时间"\n'
            "aliases:\n"
            '  - "几点开门"\n'
            'applicability: "仅适用于读者询问图书馆开闭馆时间"\n'
            "---\n"
            "每天 8:00-22:00 开放。\n"
        )
        r_create = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/presets/edit",
            body=urlencode(
                {
                    "mode": "create",
                    "tab": "presets",
                    "action": "create",
                    "markdown_content": new_preset_md,
                }
            ).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_create.status_code, 303)
        self.assertIn("result=preset-created", r_create.headers["location"])

        # Publish an unrelated preset draft (and one reusing the old alias/id space) with AI auditor enabled.
        draft = self.store.create_preset_draft(
            mode="create",
            preset_id="wifi_help",
            title="校园网连接",
            aliases=("校园网怎么连",),
            applicability="适用于读者询问图书馆无线网络接入方法",
            body="请连接 STU-WLAN 并使用校园账号认证。",
            created_by="admin",
        )
        draft_app = FastAPI()
        draft_app.state.support_pipeline = self.pipeline
        draft_app.state.support_responder = self.responder
        draft_app.state.article_store = SimpleNamespace(root_dir=self.staged_dir)
        draft_app.state.rag_promotion_manager = self.manager
        draft_app.include_router(
            create_dashboard_router(
                admin_password="admin-long-password",
                librarian_password="librarian-long-password",
                public_origin=_PUBLIC_ORIGIN,
                preset_auditor_llm_fn=lambda *_: {"passed": True, "reasons": [], "suggestion": ""},
            )
        )
        draft_client = _HttpsASGIClient(draft_app)

        r_pub = draft_client.https_request(
            "POST",
            f"/dashboard/presets/drafts/{draft['draft_id']}/save",
            body=urlencode(
                {
                    "intent": "publish",
                    "mode": "create",
                    "preset_id": "wifi_help",
                    "title": "校园网连接",
                    "aliases": "校园网怎么连",
                    "applicability": "适用于读者询问图书馆无线网络接入方法",
                    "body": "请连接 STU-WLAN 并使用校园账号认证。",
                }
            ).encode("utf-8"),
            headers=self.admin_post_headers,
        )
        self.assertEqual(r_pub.status_code, 303)
        self.assertIn("result=published", r_pub.headers["location"])
        self.assertIsNotNone(self.responder.preset_catalog.match_exact("校园网怎么连"))
        self.assertIsNotNone(self.responder.preset_catalog.match_exact("几点开门"))


if __name__ == "__main__":
    unittest.main()
