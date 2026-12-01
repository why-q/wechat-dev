"""Tests for automated staged RAG document routing, dynamic corpus overlay, and hot-reload pipeline."""

from __future__ import annotations

import base64
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

from fastapi import FastAPI

from support_backend.dashboard import create_dashboard_router
from support_backend.dashboard_rag import save_uploaded_markdown_files
from support_backend.db import SupportStore
from support_backend.knowledge import list_tier2_source_files
from support_backend.pipeline import SupportPipeline
from support_backend.presets import PresetCatalog
from support_backend.rag_pipeline import RagPromotionManager, export_dynamic_corpus
from test_dashboard_rag import _HttpsASGIClient, _PUBLIC_ORIGIN, _basic_header


class RagPromotionPipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        root = Path(self.tmpdir.name)
        self.corpus_dir = root / "corpus"
        self.dynamic_corpus_dir = root / "dynamic_corpus"
        self.dynamic_presets_dir = root / "presets"
        self.baseline_index_dir = root / "baseline_index"
        self.runtime_index_dir = root / "runtime_index"
        self.staged_dir = root / "articles"
        for d in (
            self.corpus_dir,
            self.dynamic_corpus_dir,
            self.dynamic_presets_dir,
            self.baseline_index_dir,
            self.staged_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)

        (self.corpus_dir / "0. 常见问题.md").write_text(
            "---\ntitle: 常见问题\nsource: https://www.lib.stu.edu.cn/faq\n---\n\n## 借阅\n\n最多借 20 册。\n",
            encoding="utf-8",
        )
        (self.corpus_dir / "1. 开馆时间.md").write_text(
            "---\nid: opening-hours\ntitle: 开馆时间\naliases:\n  - 几点开门\n---\n\n8:00-22:30。\n",
            encoding="utf-8",
        )

        self.build_calls: list[tuple[Path, Path, Path | None]] = []
        self.reload_calls: list[Path] = []

        def fake_build_index(*, corpus_dir: Path, index_dir: Path, dynamic_corpus_dir: Path | None = None):
            self.build_calls.append((Path(corpus_dir), Path(index_dir), Path(dynamic_corpus_dir) if dynamic_corpus_dir else None))
            files = list_tier2_source_files(corpus_dir, dynamic_corpus_dir=dynamic_corpus_dir)
            index_dir.mkdir(parents=True, exist_ok=True)
            nodes = {}
            for idx, fpath in enumerate(files, start=1):
                nodes[f"n-{idx}"] = {
                    "__data__": {
                        "id_": f"n-{idx}",
                        "text": fpath.read_text(encoding="utf-8"),
                        "metadata": {
                            "doc_title": fpath.stem,
                            "file_name": fpath.name,
                            "source": "https://www.lib.stu.edu.cn/test",
                            "header_path": f"/{fpath.stem}/",
                            "section_title": fpath.stem,
                        },
                    }
                }
            (index_dir / "docstore.json").write_text(
                json.dumps({"docstore/data": nodes}, ensure_ascii=False),
                encoding="utf-8",
            )
            return len(files), len(nodes)

        def fake_reload_index(target_dir: Path) -> bool:
            self.reload_calls.append(Path(target_dir))
            return True

        self.store = SupportStore(root / "support.db")
        self.pipeline = SupportPipeline(self.store)
        self.manager = RagPromotionManager(
            corpus_dir=self.corpus_dir,
            dynamic_corpus_dir=self.dynamic_corpus_dir,
            runtime_index_dir=self.runtime_index_dir,
            staged_dir=self.staged_dir,
            build_index_fn=fake_build_index,
            reload_index_fn=fake_reload_index,
        )

        self.app = FastAPI()
        self.app.state.support_pipeline = self.pipeline
        self.app.state.support_responder = SimpleNamespace(
            corpus_dir=self.corpus_dir,
            dynamic_corpus_dir=self.dynamic_corpus_dir,
            dynamic_presets_dir=self.dynamic_presets_dir,
            runtime_index_dir=self.runtime_index_dir,
            preset_catalog=PresetCatalog.from_corpus_dirs(self.corpus_dir, self.dynamic_presets_dir),
            knowledge_responder=SimpleNamespace(index_dir=self.baseline_index_dir),
            reload_knowledge_index=fake_reload_index,
        )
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
        self.admin_headers = {
            "authorization": _basic_header("admin", "admin-long-password"),
            "origin": _PUBLIC_ORIGIN,
            "content-type": "application/x-www-form-urlencoded",
        }

    def tearDown(self):
        self.manager.wait_for_idle(timeout=5.0)
        self.store.close()
        self.tmpdir.cleanup()

    def test_promote_staged_to_tier2_triggers_async_rebuild_and_hot_reload(self):
        saved = save_uploaded_markdown_files(
            self.staged_dir,
            [
                (
                    "24h.md",
                    b"---\ntitle: \"\xe5\xbc\x80\xe6\x94\xbe24\xe5\xb0\x8f\xe6\x97\xb6\xe9\x98\x85\xe8\xa7\x88\xe5\x8c\xba\"\n"
                    b"source: \"https://mp.weixin.qq.com/s/24h\"\n---\n\n## \xe5\xbc\x80\xe6\x94\xbe\xe6\x97\xb6\xe9\x97\xb4\n\n\xe5\x85\xa8\xe5\xa4\xa9\xe5\xbc\x80\xe6\x94\xbe\xe3\x80\x82\n",
                )
            ],
            clean_obsidian=False,
        )
        fname = saved["files"][0]

        resp = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/staged/promote",
            body=urlencode({"filename": fname, "target": "tier2", "tab": "staged"}).encode("utf-8"),
            headers=self.admin_headers,
        )
        self.assertEqual(resp.status_code, 303)
        self.assertIn("result=promoted-tier2", resp.headers["location"])
        self.assertIn("tab=tier2", resp.headers["location"])

        status = self.manager.wait_for_idle(timeout=5.0)
        self.assertEqual(status.state, "succeeded")
        self.assertEqual(status.doc_count, 2)
        self.assertEqual(len(self.build_calls), 1)
        self.assertEqual(len(self.reload_calls), 1)
        self.assertEqual(list(self.staged_dir.glob("*.md")), [])

        promoted_files = list(self.dynamic_corpus_dir.glob("0.*.md"))
        self.assertEqual(len(promoted_files), 1)

        # Page should now display the dynamic 0. doc and live rebuilt index status.
        page = self.client.https_request(
            "GET",
            "/dashboard/admin/rag",
            query="tab=tier2",
            headers={"authorization": self.admin_headers["authorization"]},
        )
        self.assertEqual(page.status_code, 200)
        self.assertIn("开放24小时阅览区", page.text)
        self.assertIn("动态入库", page.text)
        self.assertIn("向量索引已就绪", page.text)

        # Deleting the dynamic 0. doc removes it and triggers another index rebuild.
        del_resp = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/dynamic/delete",
            body=urlencode({"filename": promoted_files[0].name, "tab": "tier2"}).encode("utf-8"),
            headers=self.admin_headers,
        )
        self.assertEqual(del_resp.status_code, 303)
        self.assertIn("result=dynamic-deleted", del_resp.headers["location"])
        status_after = self.manager.wait_for_idle(timeout=5.0)
        self.assertEqual(status_after.doc_count, 1)
        self.assertEqual(len(self.build_calls), 2)

        # Attempting to delete a static baseline corpus doc must fail safely.
        bad_del = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/dynamic/delete",
            body=urlencode({"filename": "0. 常见问题.md", "tab": "tier2"}).encode("utf-8"),
            headers=self.admin_headers,
        )
        self.assertIn("result=not-found", bad_del.headers["location"])
        self.assertTrue((self.corpus_dir / "0. 常见问题.md").is_file())

    def test_promote_to_preset_creates_draft_and_background_skips_rebuild(self):
        saved = save_uploaded_markdown_files(
            self.staged_dir,
            [
                ("card.md", b"---\ntitle: \"\xe5\xad\x98\xe5\x8c\x85\xe6\x9f\x9c\xe4\xbd\xbf\xe7\x94\xa8\"\n---\n\n\xe5\x88\xb7\xe6\xa0\xa1\xe5\x9b\xad\xe5\x8d\xa1\xe5\xad\x98\xe5\x8f\x96\xe3\x80\x82\n"),
                ("history.md", b"---\ntitle: \"\xe9\xa6\x86\xe5\x8f\xb2\xe4\xbb\x8b\xe7\xbb\x8d\"\n---\n\n\xe5\xa7\x8b\xe5\xbb\xba\xe4\xba\x8e1983\xe5\xb9\xb4\xe3\x80\x82\n"),
                ("empty.md", b"---\ntitle: \"\xe7\xba\xaf\xe5\x9b\xbe\"\nempty_content: true\n---\n\n"),
            ],
            clean_obsidian=False,
        )
        card_file, hist_file, empty_file = saved["files"]

        # Promote to 1. preset draft
        r_preset = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/staged/promote",
            body=urlencode({"filename": card_file, "target": "preset", "tab": "staged"}).encode("utf-8"),
            headers=self.admin_headers,
        )
        self.assertEqual(r_preset.status_code, 303)
        self.assertIn("result=promoted-preset", r_preset.headers["location"])
        drafts = self.store.list_preset_drafts(status="draft", limit=10)
        self.assertEqual(len(drafts), 1)
        self.assertIn("存包柜使用", drafts[0]["source_question"])
        self.assertEqual(len(self.build_calls), 0)

        # Batch promote history + empty -> background (empty skipped cleanly, no index rebuild)
        r_bg = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/staged/promote-batch",
            body=urlencode(
                [("target", "background"), ("tab", "staged"), ("filename", hist_file), ("filename", empty_file)]
            ).encode("utf-8"),
            headers=self.admin_headers,
        )
        self.assertEqual(r_bg.status_code, 303)
        self.assertIn("result=promoted-background", r_bg.headers["location"])
        self.assertIn("promoted=1", r_bg.headers["location"])
        self.assertEqual(len(list(self.dynamic_corpus_dir.glob("9.*.md"))), 1)
        self.assertEqual(len(self.build_calls), 0)

        # Export dynamic corpus CLI helper works cleanly
        export_dir = Path(self.tmpdir.name) / "exported"
        exported = export_dynamic_corpus(self.dynamic_corpus_dir, export_dir)
        self.assertEqual(len(exported), 1)

    def test_manual_rebuild_endpoint_requires_csrf_and_rebuilds(self):
        no_csrf = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/index/rebuild",
            body=b"tab=tier2",
            headers={"authorization": self.admin_headers["authorization"], "content-type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(no_csrf.status_code, 403)

        ok = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/index/rebuild",
            body=b"tab=tier2",
            headers=self.admin_headers,
        )
        self.assertEqual(ok.status_code, 303)
        self.assertIn("result=rebuild-started", ok.headers["location"])
        status = self.manager.wait_for_idle(timeout=5.0)
        self.assertEqual(status.state, "succeeded")
        self.assertEqual(len(self.build_calls), 1)

    def test_reload_index_returning_false_marks_rebuild_failed(self):
        fail_manager = RagPromotionManager(
            corpus_dir=self.corpus_dir,
            dynamic_corpus_dir=self.dynamic_corpus_dir,
            runtime_index_dir=self.runtime_index_dir,
            staged_dir=self.staged_dir,
            build_index_fn=self.manager._build_index_fn,
            reload_index_fn=lambda _dir: False,
        )
        status = fail_manager.trigger_index_rebuild(reason="test_reload_false", synchronous=True)
        self.assertEqual(status.state, "failed")
        self.assertIn("热加载", status.error_message)

    def test_promote_staged_isolates_malformed_yaml_and_invalid_utf8_files(self):
        (self.staged_dir / "bad_yaml.md").write_text(
            "---\ntitle: [unclosed yaml\n---\n\n坏文件正文\n",
            encoding="utf-8",
        )
        (self.staged_dir / "bad_utf8.md").write_bytes(b"\xff\xfe\xfd invalid utf8")
        (self.staged_dir / "good_doc.md").write_text(
            "---\ntitle: \"有效通知\"\nsource: \"https://www.lib.stu.edu.cn/ok\"\n---\n\n## 正文\n\n这是有效的公开通知。\n",
            encoding="utf-8",
        )

        outcome = self.manager.promote_staged_files(
            ["bad_yaml.md", "bad_utf8.md", "good_doc.md"],
            target="tier2",
            actor="admin",
            synchronous_rebuild=True,
        )
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.promoted_count, 1)
        self.assertEqual(outcome.skipped_count, 2)
        self.assertTrue(outcome.rebuild_triggered)
        self.assertEqual(len(outcome.errors), 2)
        self.assertEqual(len(self.build_calls), 1)
        self.assertEqual(self.manager.get_rebuild_status().state, "succeeded")
        # Valid file deleted from staged_dir; malformed files remain for operator inspection.
        self.assertFalse((self.staged_dir / "good_doc.md").exists())
        self.assertTrue((self.staged_dir / "bad_yaml.md").exists())
        self.assertTrue((self.staged_dir / "bad_utf8.md").exists())

    def test_rebuild_passes_model_router_to_build_index_fn(self):
        seen_routers: list[object] = []
        sentinel_router = object()

        def router_aware_build(*, corpus_dir: Path, index_dir: Path, dynamic_corpus_dir: Path | None = None, model_router=None):
            seen_routers.append(model_router)
            index_dir.mkdir(parents=True, exist_ok=True)
            (index_dir / "docstore.json").write_text("{}", encoding="utf-8")
            return 1, 1

        mgr = RagPromotionManager(
            corpus_dir=self.corpus_dir,
            dynamic_corpus_dir=self.dynamic_corpus_dir,
            runtime_index_dir=self.runtime_index_dir,
            staged_dir=self.staged_dir,
            build_index_fn=router_aware_build,
            reload_index_fn=lambda _dir: True,
            model_router=sentinel_router,
        )
        status = mgr.trigger_index_rebuild(reason="router_check", synchronous=True)
        self.assertEqual(status.state, "succeeded")
        self.assertEqual(seen_routers, [sentinel_router])


if __name__ == "__main__":
    unittest.main()
