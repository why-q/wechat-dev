from __future__ import annotations

import unittest
from urllib.parse import urlencode

if __package__:
    from tests._rag_pipeline_fixtures import (
        _PUBLIC_ORIGIN,
        _RagPromotionPipelineTestsSupport,
        _basic_header,
    )
else:
    from _rag_pipeline_fixtures import (
        _PUBLIC_ORIGIN,
        _RagPromotionPipelineTestsSupport,
        _basic_header,
    )

class RagPromotionPipelineTestsBatchMoveAndDelete(_RagPromotionPipelineTestsSupport):
    def test_batch_delete_dynamic_tier2_and_background_coalesces_rebuild_and_renders_controls(self):
        # Seed two dynamic tier2 docs and two dynamic background docs.
        dyn_t2_a = "0. 动态通知A-111111.md"
        dyn_t2_b = "0. 动态通知B-222222.md"
        dyn_bg_a = "9. 动态背景A-333333.md"
        dyn_bg_b = "9. 动态背景B-444444.md"
        for name, title in (
            (dyn_t2_a, "动态通知A"),
            (dyn_t2_b, "动态通知B"),
            (dyn_bg_a, "动态背景A"),
            (dyn_bg_b, "动态背景B"),
        ):
            (self.dynamic_corpus_dir / name).write_text(
                f'---\ntitle: "{title}"\n---\n\n正文内容：{title}。\n',
                encoding="utf-8",
            )

        # Page renders scoped batch controls for both tier2 and background sections.
        page = self.client.https_request(
            "GET",
            "/dashboard/admin/rag",
            query="tab=all",
            headers={"authorization": self.admin_headers["authorization"]},
        )
        self.assertEqual(page.status_code, 200)
        self.assertIn('data-rag-batch-scope="tier2"', page.text)
        self.assertIn('data-rag-batch-scope="background"', page.text)
        self.assertIn('id="rag-tier2-select-all"', page.text)
        self.assertIn('id="rag-background-select-all"', page.text)
        self.assertIn('action="/dashboard/admin/rag/dynamic/delete-batch"', page.text)
        self.assertIn(f'form="rag-tier2-batch-form" name="filename" value="{dyn_t2_a}"', page.text)
        self.assertIn(f'form="rag-background-batch-form" name="filename" value="{dyn_bg_a}"', page.text)
        # Static baseline corpus doc must NOT get a batch checkbox.
        self.assertNotIn('name="filename" value="0. 常见问题.md"', page.text)

        # CSRF & RBAC checks on batch dynamic delete route.
        body_t2 = urlencode(
            [
                ("tab", "tier2"),
                ("filename", dyn_t2_a),
                ("filename", dyn_t2_b),
                ("filename", "0. 常见问题.md"),
                ("filename", "../0. 常见问题.md"),
            ]
        ).encode("utf-8")
        no_csrf = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/dynamic/delete-batch",
            body=body_t2,
            headers={
                "authorization": self.admin_headers["authorization"],
                "content-type": "application/x-www-form-urlencoded",
            },
        )
        self.assertEqual(no_csrf.status_code, 403)

        lib_denied = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/dynamic/delete-batch",
            body=body_t2,
            headers={
                "authorization": _basic_header("librarian", "librarian-long-password"),
                "origin": _PUBLIC_ORIGIN,
                "content-type": "application/x-www-form-urlencoded",
            },
        )
        self.assertEqual(lib_denied.status_code, 403)

        # Empty selection redirects with dynamic-batch-empty.
        empty_resp = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/dynamic/delete-batch",
            body=urlencode({"tab": "tier2"}).encode("utf-8"),
            headers=self.admin_headers,
        )
        self.assertEqual(empty_resp.status_code, 303)
        self.assertIn("result=dynamic-batch-empty", empty_resp.headers["location"])

        # Batch delete 2 dynamic tier2 docs -> deletes both, ignores static/traversal, triggers ONE rebuild.
        del_t2 = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/dynamic/delete-batch",
            body=body_t2,
            headers=self.admin_headers,
        )
        self.assertEqual(del_t2.status_code, 303)
        self.assertIn("result=dynamic-batch-deleted", del_t2.headers["location"])
        self.assertIn("deleted=2", del_t2.headers["location"])
        status = self.manager.wait_for_idle(timeout=5.0)
        self.assertEqual(status.state, "succeeded")
        self.assertEqual(len(self.build_calls), 1)
        self.assertFalse((self.dynamic_corpus_dir / dyn_t2_a).exists())
        self.assertFalse((self.dynamic_corpus_dir / dyn_t2_b).exists())
        self.assertTrue((self.corpus_dir / "0. 常见问题.md").is_file())

        # Batch delete 2 dynamic background docs -> deletes both, does NOT trigger index rebuild.
        body_bg = urlencode(
            [
                ("tab", "background"),
                ("filename", dyn_bg_a),
                ("filename", dyn_bg_b),
            ]
        ).encode("utf-8")
        del_bg = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/dynamic/delete-batch",
            body=body_bg,
            headers=self.admin_headers,
        )
        self.assertEqual(del_bg.status_code, 303)
        self.assertIn("result=dynamic-batch-deleted", del_bg.headers["location"])
        self.assertIn("deleted=2", del_bg.headers["location"])
        self.assertEqual(len(self.build_calls), 1)
        self.assertFalse((self.dynamic_corpus_dir / dyn_bg_a).exists())
        self.assertFalse((self.dynamic_corpus_dir / dyn_bg_b).exists())

        # Notice copy renders cleanly.
        notice_page = self.client.https_request(
            "GET",
            "/dashboard/admin/rag",
            query="tab=tier2&result=dynamic-batch-deleted&deleted=2",
            headers={"authorization": self.admin_headers["authorization"]},
        )
        self.assertEqual(notice_page.status_code, 200)
        self.assertIn("已批量移除 2 篇动态入库文档", notice_page.text)

    def test_bidirectional_corpus_move_single_batch_guards_and_rebuilds(self) -> None:
        bg_doc = "9. 可检索指南-a1b2c3.md"
        t2_doc = "0. 可检索指南-a1b2c3.md"
        orig_text = '---\ntitle: "可检索指南"\nsource: "https://www.lib.stu.edu.cn/guide"\n---\n\n## 说明\n\n全文内容完整保留。\n'
        (self.dynamic_corpus_dir / bg_doc).write_text(orig_text, encoding="utf-8")

        # 1) Page renders move buttons & batch move controls on dynamic docs, NOT on static baseline docs
        page = self.client.https_request(
            "GET",
            "/dashboard/admin/rag",
            query="tab=all",
            headers={"authorization": self.admin_headers["authorization"]},
        )
        self.assertEqual(page.status_code, 200)
        self.assertIn("转向量检索", page.text)
        self.assertIn('action="/dashboard/admin/rag/corpus/move"', page.text)
        self.assertIn('formaction="/dashboard/admin/rag/corpus/move-batch"', page.text)
        self.assertIn("批量转向量检索", page.text)
        self.assertNotIn('name="filename" value="0. 常见问题.md"', page.text)

        # 2) CSRF & RBAC guards on /corpus/move and /corpus/move-batch
        for path in ("/dashboard/admin/rag/corpus/move", "/dashboard/admin/rag/corpus/move-batch"):
            no_csrf = self.client.https_request(
                "POST",
                path,
                body=urlencode({"filename": bg_doc, "target": "tier2", "tab": "background"}).encode("utf-8"),
                headers={
                    "authorization": self.admin_headers["authorization"],
                    "content-type": "application/x-www-form-urlencoded",
                },
            )
            self.assertEqual(no_csrf.status_code, 403)
            lib_denied = self.client.https_request(
                "POST",
                path,
                body=urlencode({"filename": bg_doc, "target": "tier2", "tab": "background"}).encode("utf-8"),
                headers={
                    "authorization": _basic_header("librarian", "librarian-long-password"),
                    "origin": _PUBLIC_ORIGIN,
                    "content-type": "application/x-www-form-urlencoded",
                },
            )
            self.assertEqual(lib_denied.status_code, 403)

        # 3) Move 9.* -> 0.* (tier2) atomically, triggers rebuild, writes audit log, preserves content
        res_to_t2 = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/corpus/move",
            body=urlencode({"filename": bg_doc, "target": "tier2", "tab": "background"}).encode("utf-8"),
            headers=self.admin_headers,
        )
        self.assertEqual(res_to_t2.status_code, 303)
        self.assertIn("result=corpus-moved-tier2", res_to_t2.headers["location"])
        self.assertIn("tab=tier2", res_to_t2.headers["location"])
        self.assertIn("moved=1", res_to_t2.headers["location"])
        self.assertEqual(self.manager.wait_for_idle(timeout=5.0).state, "succeeded")
        self.assertEqual(len(self.build_calls), 1)
        self.assertFalse((self.dynamic_corpus_dir / bg_doc).exists())
        self.assertTrue((self.dynamic_corpus_dir / t2_doc).is_file())
        self.assertEqual((self.dynamic_corpus_dir / t2_doc).read_text(encoding="utf-8"), orig_text)
        audit_lines = (self.dynamic_corpus_dir / "promotion-log.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertTrue(any('"action":"move_corpus_layer"' in ln and '"target":"tier2"' in ln for ln in audit_lines))

        # 4) Move 0.* -> 9.* (background) atomically, triggers rebuild to drop stale chunks
        res_to_bg = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/corpus/move",
            body=urlencode({"filename": t2_doc, "target": "background", "tab": "tier2"}).encode("utf-8"),
            headers=self.admin_headers,
        )
        self.assertEqual(res_to_bg.status_code, 303)
        self.assertIn("result=corpus-moved-background", res_to_bg.headers["location"])
        self.assertIn("tab=background", res_to_bg.headers["location"])
        self.assertEqual(self.manager.wait_for_idle(timeout=5.0).state, "succeeded")
        self.assertEqual(len(self.build_calls), 2)
        self.assertFalse((self.dynamic_corpus_dir / t2_doc).exists())
        self.assertTrue((self.dynamic_corpus_dir / bg_doc).is_file())
        self.assertEqual((self.dynamic_corpus_dir / bg_doc).read_text(encoding="utf-8"), orig_text)

        # 5) Conflict guard: dynamic collision & unseeded static baseline collision never overwrite
        (self.dynamic_corpus_dir / t2_doc).write_text('---\ntitle: "已存在"\n---\n\n保留旧版。\n', encoding="utf-8")
        res_conflict = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/corpus/move",
            body=urlencode({"filename": bg_doc, "target": "tier2", "tab": "background"}).encode("utf-8"),
            headers=self.admin_headers,
        )
        self.assertEqual(res_conflict.status_code, 303)
        self.assertIn("result=corpus-move-conflict", res_conflict.headers["location"])
        self.assertTrue((self.dynamic_corpus_dir / bg_doc).is_file())
        self.assertIn("保留旧版", (self.dynamic_corpus_dir / t2_doc).read_text(encoding="utf-8"))
        self.assertEqual(len(self.build_calls), 2)

        static_collide = "9. 常见问题.md"
        (self.dynamic_corpus_dir / static_collide).write_text('---\ntitle: "同名冲突"\n---\n\n正文。\n', encoding="utf-8")
        res_static_conflict = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/corpus/move",
            body=urlencode({"filename": static_collide, "target": "tier2", "tab": "background"}).encode("utf-8"),
            headers=self.admin_headers,
        )
        self.assertEqual(res_static_conflict.status_code, 303)
        self.assertIn("result=corpus-move-conflict", res_static_conflict.headers["location"])
        self.assertTrue((self.dynamic_corpus_dir / static_collide).is_file())

        # 6) Corrupt YAML 9.* cannot move to tier2, but corrupt 0.* CAN move to background to quarantine it
        bad_bg = "9. 损坏背景.md"
        (self.dynamic_corpus_dir / bad_bg).write_text("---\ntitle: [broken\n---\n\n正文\n", encoding="utf-8")
        res_invalid = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/corpus/move",
            body=urlencode({"filename": bad_bg, "target": "tier2", "tab": "background"}).encode("utf-8"),
            headers=self.admin_headers,
        )
        self.assertEqual(res_invalid.status_code, 303)
        self.assertIn("result=corpus-move-invalid", res_invalid.headers["location"])
        self.assertTrue((self.dynamic_corpus_dir / bad_bg).is_file())
        self.assertEqual(len(self.build_calls), 2)

        bad_t2 = "0. 损坏语料.md"
        (self.dynamic_corpus_dir / bad_t2).write_text("---\ntitle: [broken\n---\n\n正文\n", encoding="utf-8")
        res_quarantine = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/corpus/move",
            body=urlencode({"filename": bad_t2, "target": "background", "tab": "tier2"}).encode("utf-8"),
            headers=self.admin_headers,
        )
        self.assertEqual(res_quarantine.status_code, 303)
        self.assertIn("result=corpus-moved-background", res_quarantine.headers["location"])
        self.assertEqual(self.manager.wait_for_idle(timeout=5.0).state, "succeeded")
        self.assertEqual(len(self.build_calls), 3)
        self.assertTrue((self.dynamic_corpus_dir / "9. 损坏语料.md").is_file())

        # 7) Path traversal, 1.* preset, symlink, and same-layer no-op are safely rejected
        symlink_src = self.dynamic_corpus_dir / "9. 软链测试.md"
        try:
            symlink_src.symlink_to(self.dynamic_corpus_dir / bg_doc)
            has_symlink = True
        except OSError:
            has_symlink = False
        if has_symlink:
            out_sym = self.manager.move_corpus_file("9. 软链测试.md", target="tier2", actor="admin")
            self.assertFalse(out_sym.ok)
            self.assertGreater(out_sym.invalid_count, 0)
        for bad_name, tgt in (("../0. 常见问题.md", "background"), ("1. 开馆时间.md", "background"), (bg_doc, "background")):
            out_bad = self.manager.move_corpus_file(bad_name, target=tgt, actor="admin")
            self.assertFalse(out_bad.ok)
            self.assertEqual(out_bad.moved_count, 0)

        # 8) Batch move coalesces into ONE rebuild + partial skip notice
        batch_bg_a = "9. 批量A.md"
        batch_bg_b = "9. 批量B.md"
        for fname in (batch_bg_a, batch_bg_b):
            (self.dynamic_corpus_dir / fname).write_text(f'---\ntitle: "{fname}"\n---\n\n## 内容\n\n正文。\n', encoding="utf-8")
        res_batch_t2 = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/corpus/move-batch",
            body=urlencode(
                [("tab", "background"), ("target", "tier2"), ("filename", batch_bg_a), ("filename", batch_bg_b), ("filename", bad_bg)]
            ).encode("utf-8"),
            headers=self.admin_headers,
        )
        self.assertEqual(res_batch_t2.status_code, 303)
        self.assertIn("result=corpus-moved-tier2", res_batch_t2.headers["location"])
        self.assertIn("moved=2", res_batch_t2.headers["location"])
        self.assertIn("skipped=1", res_batch_t2.headers["location"])
        self.assertEqual(self.manager.wait_for_idle(timeout=5.0).state, "succeeded")
        self.assertEqual(len(self.build_calls), 4)
        self.assertTrue((self.dynamic_corpus_dir / "0. 批量A.md").is_file())
        self.assertTrue((self.dynamic_corpus_dir / "0. 批量B.md").is_file())

        res_batch_bg = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/corpus/move-batch",
            body=urlencode(
                [("tab", "all"), ("target", "background"), ("filename", "0. 批量A.md"), ("filename", "0. 批量B.md")]
            ).encode("utf-8"),
            headers=self.admin_headers,
        )
        self.assertEqual(res_batch_bg.status_code, 303)
        self.assertIn("result=corpus-moved-background", res_batch_bg.headers["location"])
        self.assertIn("tab=all", res_batch_bg.headers["location"])
        self.assertEqual(self.manager.wait_for_idle(timeout=5.0).state, "succeeded")
        self.assertEqual(len(self.build_calls), 5)

        notice_warn = self.client.https_request(
            "GET",
            "/dashboard/admin/rag",
            query="tab=tier2&result=corpus-moved-tier2&moved=2&skipped=1",
            headers={"authorization": self.admin_headers["authorization"]},
        )
        self.assertEqual(notice_warn.status_code, 200)
        self.assertIn("已转移 2 篇文档至 0. 向量检索语料并启动后台索引重建，跳过 1 篇", notice_warn.text)

if __name__ == "__main__":
    unittest.main()
