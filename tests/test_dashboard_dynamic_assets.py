"""Comprehensive tests for Wave 2 Dashboard dynamic Markdown assets CRUD, live filter tester,
ZIP import/export, TemplateCatalog sync, and history backup/restore asset integration."""

from __future__ import annotations

import re
import unittest
from urllib.parse import urlencode
from support_backend.assets_migration import migrate_runtime_assets
from support_backend.presets import PresetCatalog
from support_backend.templates import TemplateCatalog, render_template_markdown

if __package__:
    from tests._dashboard_dynamic_assets_fixtures import (
        _DashboardDynamicAssetsTestsSupport,
        _PUBLIC_ORIGIN,
        _basic_header,
    )
else:
    from _dashboard_dynamic_assets_fixtures import (
        _DashboardDynamicAssetsTestsSupport,
        _PUBLIC_ORIGIN,
        _basic_header,
    )

class DashboardDynamicAssetsTests(_DashboardDynamicAssetsTestsSupport):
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

if __name__ == "__main__":
    from test_dashboard_dynamic_assets_filter_rules import DashboardDynamicAssetsTestsFilterRules as _DashboardDynamicAssetsTestsFilterRules
    from test_dashboard_dynamic_assets_asset_import_export import DashboardDynamicAssetsTestsAssetImportExport as _DashboardDynamicAssetsTestsAssetImportExport
    from test_dashboard_dynamic_assets_backup_restore import DashboardDynamicAssetsTestsBackupRestore as _DashboardDynamicAssetsTestsBackupRestore
    from test_dashboard_dynamic_assets_restore_transactions import DashboardDynamicAssetsTestsRestoreTransactions as _DashboardDynamicAssetsTestsRestoreTransactions
    from test_dashboard_dynamic_assets_restore_safety import DashboardDynamicAssetsTestsRestoreSafety as _DashboardDynamicAssetsTestsRestoreSafety
    unittest.main()
