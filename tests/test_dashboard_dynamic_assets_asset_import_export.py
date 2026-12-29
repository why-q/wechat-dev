from __future__ import annotations

import asyncio
import fcntl
import io
import os
import threading
import unittest
from unittest.mock import patch
import zipfile
import httpx
from support_backend.filter_rules import render_filter_rule_markdown
from support_backend.templates import render_template_markdown

if __package__:
    from tests._dashboard_dynamic_assets_fixtures import (
        _DashboardDynamicAssetsTestsSupport,
        _PUBLIC_ORIGIN,
        _make_zip_bytes,
        _multipart_body,
    )
else:
    from _dashboard_dynamic_assets_fixtures import (
        _DashboardDynamicAssetsTestsSupport,
        _PUBLIC_ORIGIN,
        _make_zip_bytes,
        _multipart_body,
    )

class DashboardDynamicAssetsTestsAssetImportExport(_DashboardDynamicAssetsTestsSupport):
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

if __name__ == "__main__":
    unittest.main()
