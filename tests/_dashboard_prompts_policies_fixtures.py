from __future__ import annotations

import base64
import hashlib
import io
import re
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode
import zipfile
from fastapi import FastAPI
from support_backend.assets_migration import migrate_runtime_assets
from support_backend.dashboard import create_dashboard_router
from support_backend.db import SupportStore
from support_backend.filter_rules import FilterRuleCatalog
from support_backend.pipeline import SupportPipeline
from support_backend.policies import PolicyCatalog
from support_backend.presets import PresetCatalog
from support_backend.prompts import PromptCatalog
from support_backend.rag_pipeline import RagPromotionManager
from support_backend.templates import TemplateCatalog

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

class _DashboardPromptsPoliciesTestsSupport(unittest.TestCase):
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

    def _asset_revision(self, tab: str, **query: str) -> str:
        editor = self.client.https_request(
            "GET", f"/dashboard/admin/rag/{tab}/edit", query=urlencode(query), headers=self.admin_auth
        )
        self.assertEqual(editor.status_code, 200)
        return _editor_revision(editor.text)
