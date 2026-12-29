from __future__ import annotations

import json
import unittest
from pathlib import Path
from support_backend.dashboard_rag import (
    save_uploaded_markdown_files,
    validate_preset_markdown,
    validate_staged_markdown,
)
from support_backend.policies import PolicyCatalog, render_policy_markdown
from support_backend.presets import PresetCatalog

if __package__:
    from tests._dashboard_rag_fixtures import (
        _DashboardRagTestsSupport,
        _PUBLIC_ORIGIN,
        _editor_revision,
    )
else:
    from _dashboard_rag_fixtures import (
        _DashboardRagTestsSupport,
        _PUBLIC_ORIGIN,
        _editor_revision,
    )

class DashboardRagTestsPresetAndValidation(_DashboardRagTestsSupport):
    def test_staged_markdown_validation_rules(self):
        # Missing frontmatter
        res_no_fm = validate_staged_markdown("## 只有正文没有头部\n\n内容。\n")
        self.assertFalse(res_no_fm.ok)
        self.assertTrue(any("Frontmatter" in e for e in res_no_fm.errors))

        # Unclosed frontmatter
        res_unclosed = validate_staged_markdown("---\ntitle: 测试\n\n没有结束分隔线\n")
        self.assertFalse(res_unclosed.ok)
        self.assertTrue(any("结束分隔线" in e for e in res_unclosed.errors))

        # Bad YAML syntax
        res_bad_yaml = validate_staged_markdown("---\ntitle: [broken\n---\n\n正文内容。\n")
        self.assertFalse(res_bad_yaml.ok)
        self.assertTrue(any("YAML" in e for e in res_bad_yaml.errors))

        # Missing title & invalid source URL
        res_bad_meta = validate_staged_markdown(
            "---\nsource: javascript:alert(1)\n---\n\n正文内容。\n"
        )
        self.assertFalse(res_bad_meta.ok)
        self.assertTrue(any("title" in e for e in res_bad_meta.errors))
        self.assertTrue(any("source" in e for e in res_bad_meta.errors))

        # Empty body
        res_empty_body = validate_staged_markdown("---\ntitle: 仅头部\n---\n\n   \n")
        self.assertFalse(res_empty_body.ok)
        self.assertTrue(any("正文为空" in e for e in res_empty_body.errors))

        # Unclosed code fence
        res_fence = validate_staged_markdown(
            "---\ntitle: 未闭合代码\n---\n\n## 章节\n\n```python\nprint(1)\n"
        )
        self.assertFalse(res_fence.ok)
        self.assertTrue(any("未闭合" in e for e in res_fence.errors))

        # Valid markdown with warning (no source, heading missing space)
        res_ok = validate_staged_markdown(
            "---\ntitle: \"读者指南\"\n---\n\n##入馆须知\n\n请刷一卡通进馆。\n"
        )
        self.assertTrue(res_ok.ok)
        self.assertEqual(res_ok.title, "读者指南")
        self.assertGreaterEqual(len(res_ok.preview_chunks), 1)
        self.assertTrue(any("缺少空格" in w for w in res_ok.warnings))
        self.assertTrue(any("source" in w for w in res_ok.warnings))

    def test_staged_markdown_editor_validate_and_save_flow(self):
        from urllib.parse import quote, urlencode

        initial_md = "---\ntitle: \"初始标题\"\nsource: \"https://www.lib.stu.edu.cn/init\"\n---\n\n## 初始章节\n\n初始正文内容。\n"
        outcome = save_uploaded_markdown_files(
            self.staged_dir,
            [("guide.md", initial_md.encode("utf-8"))],
            clean_obsidian=False,
        )
        self.assertEqual(outcome["saved"], 1)
        filename = outcome["files"][0]

        # 1) Staged list links to the selected Markdown editor.
        list_page = self.client.https_request(
            "GET", "/dashboard/admin/rag", query="tab=staged", headers=self.admin_auth
        )
        self.assertEqual(list_page.status_code, 200)
        self.assertIn('aria-label="编辑此文档"', list_page.text)
        self.assertIn(f"/dashboard/admin/rag/staged/edit?filename={quote(filename, safe='')}&tab=staged", list_page.text)

        # 2) Access control & traversal checks
        denied_get = self.client.https_request(
            "GET",
            "/dashboard/admin/rag/staged/edit",
            query=f"filename={quote(filename, safe='')}",
            headers=self.librarian_auth,
        )
        self.assertEqual(denied_get.status_code, 403)

        traversal = self.client.https_request(
            "GET",
            "/dashboard/admin/rag/staged/edit",
            query="filename=..%2F0.%20%E5%B8%B8%E8%A7%81%E9%97%AE%E9%A2%98.md",
            headers=self.admin_auth,
        )
        self.assertEqual(traversal.status_code, 303)
        self.assertIn("result=not-found", traversal.headers["location"])

        # 3) Open editor page
        edit_page = self.client.https_request(
            "GET",
            "/dashboard/admin/rag/staged/edit",
            query=f"filename={quote(filename, safe='')}&tab=staged",
            headers=self.admin_auth,
        )
        self.assertEqual(edit_page.status_code, 200)
        self.assertIn("编辑暂存 Markdown", edit_page.text)
        self.assertIn("初始正文内容。", edit_page.text)
        self.assertIn("校验格式", edit_page.text)

        # 4) CSRF check on POST
        valid_edited_md = (
            "---\n"
            'title: "更新后标题"\n'
            'source: "https://www.lib.stu.edu.cn/updated"\n'
            'published: "2026-11-30"\n'
            "---\n\n"
            "## 新章节\n\n"
            "更新后的图书馆服务说明。\n"
        )
        validate_body = urlencode(
            {
                "filename": filename,
                "tab": "staged",
                "action": "validate",
                "revision": _editor_revision(edit_page.text),
                "markdown_content": valid_edited_md,
            }
        ).encode("utf-8")
        csrf_fail = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/staged/edit",
            body=validate_body,
            headers={**self.admin_auth, "content-type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(csrf_fail.status_code, 403)

        # 5) Validate step passes and previews chunks WITHOUT saving to disk yet
        val_resp = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/staged/edit",
            body=validate_body,
            headers={
                **self.admin_auth,
                "origin": _PUBLIC_ORIGIN,
                "content-type": "application/x-www-form-urlencoded",
            },
        )
        self.assertEqual(val_resp.status_code, 200)
        self.assertIn("格式校验通过", val_resp.text)
        self.assertIn("确认保存", val_resp.text)
        self.assertIn("模拟切块预览", val_resp.text)
        # Disk still holds initial content!
        self.assertIn("初始正文内容。", (self.staged_dir / filename).read_text(encoding="utf-8"))

        # 6) Attempting to save invalid Markdown is blocked and preserves user draft
        invalid_body = urlencode(
            {
                "filename": filename,
                "tab": "staged",
                "action": "save",
                "revision": _editor_revision(edit_page.text),
                "markdown_content": "---\ntitle: \"\"\n---\n\n```python\nunclosed\n",
            }
        ).encode("utf-8")
        bad_save = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/staged/edit",
            body=invalid_body,
            headers={
                **self.admin_auth,
                "origin": _PUBLIC_ORIGIN,
                "content-type": "application/x-www-form-urlencoded",
            },
        )
        self.assertEqual(bad_save.status_code, 200)
        self.assertIn("格式校验未通过，未保存更改", bad_save.text)
        self.assertIn("title", bad_save.text)
        self.assertIn("未闭合", bad_save.text)
        self.assertIn("unclosed", bad_save.text)
        # Disk STILL holds initial content!
        self.assertIn("初始正文内容。", (self.staged_dir / filename).read_text(encoding="utf-8"))

        # 7) Saving valid Markdown writes atomically and updates manifest.json
        save_body = urlencode(
            {
                "filename": filename,
                "tab": "staged",
                "action": "save",
                "revision": _editor_revision(val_resp.text),
                "markdown_content": valid_edited_md,
            }
        ).encode("utf-8")
        ok_save = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/staged/edit",
            body=save_body,
            headers={
                **self.admin_auth,
                "origin": _PUBLIC_ORIGIN,
                "content-type": "application/x-www-form-urlencoded",
            },
        )
        self.assertEqual(ok_save.status_code, 303)
        self.assertIn("result=edited", ok_save.headers["location"])
        self.assertIn("tab=staged", ok_save.headers["location"])

        saved_disk = (self.staged_dir / filename).read_text(encoding="utf-8")
        self.assertIn("更新后的图书馆服务说明。", saved_disk)
        manifest = json.loads((self.staged_dir / "manifest.json").read_text(encoding="utf-8"))
        article_meta = next(iter(manifest["articles"].values()))
        self.assertEqual(article_meta["title"], "更新后标题")
        self.assertEqual(article_meta["source"], "https://www.lib.stu.edu.cn/updated")

        after_page = self.client.https_request(
            "GET",
            "/dashboard/admin/rag",
            query="tab=staged&result=edited",
            headers=self.admin_auth,
        )
        self.assertEqual(after_page.status_code, 200)
        self.assertIn("格式校验通过，已保存暂存 Markdown 文档。", after_page.text)
        self.assertIn("更新后标题", after_page.text)

    def test_validate_preset_markdown_strict_rules(self):
        # Add a second preset to test cross-preset alias collision.
        (self.corpus_dir / "1. 图书续借.md").write_text(
            "---\nid: book-renewal\ntitle: 图书续借\naliases:\n  - 怎么续借\n"
            "applicability: 图书续借\n---\n在线续借一次 15 天。\n",
            encoding="utf-8",
        )
        catalog = PresetCatalog.from_corpus_dirs(self.corpus_dir, self.dynamic_presets_dir)

        valid_md = (
            "---\n"
            'id: "opening-hours"\n'
            'title: "开馆时间"\n'
            "aliases:\n"
            '  - "几点开门"\n'
            '  - "周末开馆时间"\n'
            'applicability: "常规开闭馆时间咨询"\n'
            "---\n"
            "## 日常开放\n\n"
            "每天 **8:00-22:30** 开放，详情见 [图书馆官网](https://www.lib.stu.edu.cn/)。\n\n"
            "| 区域 | 时间 |\n"
            "| --- | --- |\n"
            "| 主馆 | 8:00-22:30 |\n"
        )
        ok_res = validate_preset_markdown(
            valid_md,
            expected_preset_id="opening-hours",
            catalog=catalog,
        )
        self.assertTrue(ok_res.ok, ok_res.errors)
        self.assertEqual(ok_res.title, "开馆时间")
        self.assertEqual(ok_res.aliases, ("几点开门", "周末开馆时间"))

        # Every built-in production 1.*.md preset must pass strict validation.
        repo_corpus = Path(__file__).resolve().parent.parent / "rag-poc" / "corpus"
        if repo_corpus.is_dir():
            prod_catalog = PresetCatalog.from_corpus_dir(repo_corpus)
            for preset in prod_catalog.presets:
                raw_text = preset.source_path.read_text(encoding="utf-8")
                res = validate_preset_markdown(
                    raw_text,
                    expected_preset_id=preset.preset_id,
                    catalog=prod_catalog,
                )
                self.assertTrue(res.ok, f"{preset.preset_id} failed: {res.errors}")

        # Mismatched id + alias collision + multiple Markdown syntax errors must all be caught.
        bad_md = (
            "---\n"
            'id: "hijacked-id"\n'
            'title: "开馆时间"\n'
            "aliases:\n"
            '  - "怎么续借"\n'
            'applicability: "测试"\n'
            "---\n"
            "#无空格标题\n"
            "####### 超深标题\n"
            "行内代码 `未闭合\n"
            "未闭合 **加粗\n"
            "空链接 [点击]() 和 [危险](javascript:alert(1))\n"
            "<script>alert(1)</script>\n"
            "| A | B |\n"
            "| --- | --- |\n"
            "| 只有一列 |\n"
            "```text\n未闭合围栏\n"
        )
        bad_res = validate_preset_markdown(
            bad_md,
            expected_preset_id="opening-hours",
            catalog=catalog,
        )
        self.assertFalse(bad_res.ok)
        joined = "\n".join(bad_res.errors)
        self.assertIn("不允许篡改卡片 ID", joined)
        self.assertIn("冲突", joined)
        self.assertIn("缺少空格", joined)
        self.assertIn("超过 6 级", joined)
        self.assertIn("反引号", joined)
        self.assertIn("加粗标记", joined)
        self.assertIn("空目标", joined)
        self.assertIn("javascript:", joined)
        self.assertIn("原始 HTML", joined)
        self.assertIn("表格列数", joined)
        self.assertIn("围栏", joined)

        # Bad YAML syntax fails cleanly with line/column.
        bad_yaml = "---\nid: opening-hours\ntitle: [unclosed\n---\n正文内容。\n"
        yaml_res = validate_preset_markdown(
            bad_yaml,
            expected_preset_id="opening-hours",
            catalog=catalog,
        )
        self.assertFalse(yaml_res.ok)
        self.assertTrue(any("YAML" in err for err in yaml_res.errors))

        # Non-blocking warnings: image + duplicate alias + empty applicability (<= 1800 B).
        warn_md = (
            "---\n"
            'id: "opening-hours"\n'
            'title: "开馆时间"\n'
            "aliases:\n"
            '  - "几点开门"\n'
            '  - "几点开门？"\n'
            'applicability: ""\n'
            "---\n"
            "![示意图](https://www.lib.stu.edu.cn/pic.png)\n\n"
            "每天 8:00-22:30 开放，欢迎到馆自习。\n"
        )
        warn_res = validate_preset_markdown(
            warn_md,
            expected_preset_id="opening-hours",
            catalog=catalog,
        )
        self.assertTrue(warn_res.ok, warn_res.errors)
        self.assertEqual(warn_res.aliases, ("几点开门",))
        warn_joined = "\n".join(warn_res.warnings)
        self.assertIn("图片", warn_joined)
        self.assertIn("applicability", warn_joined)

        # Exceeding 1800 UTF-8 bytes, PII (phone/email/long digits), and one-off phrasing must block.
        oversized_md = (
            "---\n"
            'id: "opening-hours"\n'
            'title: "开馆时间"\n'
            "aliases:\n"
            '  - "几点开门"\n'
            'applicability: "常规开闭馆时间咨询"\n'
            "---\n"
            + ("馆藏开放时间说明" * 120)
            + "\n"
        )
        oversized_res = validate_preset_markdown(
            oversized_md,
            expected_preset_id="opening-hours",
            catalog=catalog,
        )
        self.assertFalse(oversized_res.ok)
        self.assertIn("1800", "\n".join(oversized_res.errors))

        policy_cat = PolicyCatalog.default()
        for label, bad_guard_md, expected_substr in (
            (
                "mobile",
                '---\nid: "opening-hours"\ntitle: "开馆时间"\naliases:\n  - "几点开门"\n'
                'applicability: "常规开闭馆时间咨询"\n---\n请联系管理员 13812345678。\n',
                "手机号",
            ),
            (
                "email",
                '---\nid: "opening-hours"\ntitle: "开馆时间"\naliases:\n  - "几点开门"\n'
                'applicability: "常规开闭馆时间咨询"\n---\n请发邮件至 reader@example.com 咨询。\n',
                "邮箱",
            ),
            (
                "long_digits",
                '---\nid: "opening-hours"\ntitle: "开馆时间"\naliases:\n  - "几点开门"\n'
                'applicability: "常规开闭馆时间咨询"\n---\n请核对学号 2024123456 信息。\n',
                "学号",
            ),
            (
                "one_off",
                '---\nid: "opening-hours"\ntitle: "开馆时间"\naliases:\n  - "几点开门"\n'
                'applicability: "常规开闭馆时间咨询"\n---\n已为您办理开放预约登记。\n',
                "一次性",
            ),
        ):
            guard_res = validate_preset_markdown(
                bad_guard_md,
                expected_preset_id="opening-hours",
                catalog=catalog,
                policy_catalog=policy_cat,
            )
            self.assertFalse(guard_res.ok, f"expected {label} to fail")
            self.assertIn(expected_substr, "\n".join(guard_res.errors), f"missing {label} msg")

        # Allowlisted official STU library email & phone pass PII guardrails cleanly.
        official_ok_md = (
            "---\n"
            'id: "opening-hours"\n'
            'title: "开馆时间"\n'
            "aliases:\n"
            '  - "几点开门"\n'
            'applicability: "常规开闭馆时间咨询"\n'
            "---\n"
            "如有疑问请致电 0754-86503212 或发邮件至 library@stu.edu.cn 咨询。\n"
        )
        official_res = validate_preset_markdown(
            official_ok_md,
            expected_preset_id="opening-hours",
            catalog=catalog,
            policy_catalog=policy_cat,
        )
        self.assertTrue(official_res.ok, official_res.errors)

    def test_preset_manual_edit_readonly_validate_save_and_hot_reload(self):
        from urllib.parse import urlencode

        reload_calls: list[int] = []

        def _reload_presets():
            reload_calls.append(1)
            self.app.state.support_responder.preset_catalog = PresetCatalog.from_corpus_dirs(
                self.corpus_dir,
                self.dynamic_presets_dir,
            )

        self.app.state.support_responder.reload_presets = _reload_presets

        # 1) The list links to the editor but does not expose the preset body for editing.
        list_resp = self.client.https_request(
            "GET",
            "/dashboard/admin/rag",
            query="tab=presets",
            headers=self.admin_auth,
        )
        self.assertEqual(list_resp.status_code, 200)
        self.assertNotIn('name="markdown_content"', list_resp.text)
        self.assertIn(
            "/dashboard/admin/rag/presets/edit?preset_id=opening-hours&tab=presets",
            list_resp.text,
        )

        # 2) Librarian cannot access preset editor.
        lib_resp = self.client.https_request(
            "GET",
            "/dashboard/admin/rag/presets/edit",
            query="preset_id=opening-hours",
            headers=self.librarian_auth,
        )
        self.assertEqual(lib_resp.status_code, 403)

        # 3) Admin opens preset editor with existing Markdown prefilled.
        edit_get = self.client.https_request(
            "GET",
            "/dashboard/admin/rag/presets/edit",
            query="preset_id=opening-hours&tab=presets",
            headers=self.admin_auth,
        )
        self.assertEqual(edit_get.status_code, 200)
        self.assertIn('name="markdown_content"', edit_get.text)
        self.assertIn("每天 8:00-22:30 开放。", edit_get.text)

        # 4) Missing Origin header fails CSRF check.
        csrf_fail = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/presets/edit",
            body=urlencode(
                {
                    "preset_id": "opening-hours",
                    "tab": "presets",
                    "action": "save",
                    "markdown_content": "invalid",
                }
            ).encode("utf-8"),
            headers={
                **self.admin_auth,
                "content-type": "application/x-www-form-urlencoded",
            },
        )
        self.assertEqual(csrf_fail.status_code, 403)

        # 5) Attempting to save invalid Markdown returns 422, refuses disk write, keeps user draft.
        invalid_md = (
            "---\n"
            "id: opening-hours\n"
            "title: 开馆时间\n"
            "aliases:\n"
            "  - 几点开门\n"
            "applicability: 常规开馆\n"
            "---\n"
            "#缺少空格\n"
            "未闭合 **加粗文本\n"
        )
        bad_save = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/presets/edit",
            body=urlencode(
                {
                    "preset_id": "opening-hours",
                    "tab": "presets",
                    "action": "save",
                    "revision": _editor_revision(edit_get.text),
                    "markdown_content": invalid_md,
                }
            ).encode("utf-8"),
            headers={
                **self.admin_auth,
                "origin": _PUBLIC_ORIGIN,
                "content-type": "application/x-www-form-urlencoded",
            },
        )
        self.assertEqual(bad_save.status_code, 422)
        self.assertIn("Markdown 格式校验未通过，未保存更改", bad_save.text)
        self.assertIn("缺少空格", bad_save.text)
        self.assertIn("加粗标记", bad_save.text)
        self.assertIn("未闭合 **加粗文本", bad_save.text)
        self.assertEqual(list(self.dynamic_presets_dir.glob("1.*.md")), [])
        self.assertEqual(reload_calls, [])

        # 6) Validate-only passes (200) without touching disk or reloading.
        valid_md = (
            "---\n"
            'id: "opening-hours"\n'
            'title: "开馆时间"\n'
            "aliases:\n"
            '  - "几点开门"\n'
            '  - "周日几点开馆"\n'
            'applicability: "常规开闭馆时间咨询"\n'
            "---\n"
            "## 日常开放时间\n\n"
            "每天 **7:30-22:30** 开放（手工修订版）。\n"
        )
        val_ok = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/presets/edit",
            body=urlencode(
                {
                    "preset_id": "opening-hours",
                    "tab": "presets",
                    "action": "validate",
                    "revision": _editor_revision(edit_get.text),
                    "markdown_content": valid_md,
                }
            ).encode("utf-8"),
            headers={
                **self.admin_auth,
                "origin": _PUBLIC_ORIGIN,
                "content-type": "application/x-www-form-urlencoded",
            },
        )
        self.assertEqual(val_ok.status_code, 200)
        self.assertIn("Markdown 与 Frontmatter 校验通过", val_ok.text)
        self.assertIn("周日几点开馆", val_ok.text)
        self.assertEqual(list(self.dynamic_presets_dir.glob("1.*.md")), [])
        self.assertEqual(reload_calls, [])

        # 7) Valid save writes dynamic overlay, hot-reloads catalog, leaves static file untouched.
        static_before = (self.corpus_dir / "1. 开馆时间.md").read_text(encoding="utf-8")
        save_ok = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/presets/edit",
            body=urlencode(
                {
                    "preset_id": "opening-hours",
                    "tab": "presets",
                    "action": "save",
                    "revision": _editor_revision(val_ok.text),
                    "markdown_content": valid_md,
                }
            ).encode("utf-8"),
            headers={
                **self.admin_auth,
                "origin": _PUBLIC_ORIGIN,
                "content-type": "application/x-www-form-urlencoded",
            },
        )
        self.assertEqual(save_ok.status_code, 303)
        self.assertIn("result=preset-saved", save_ok.headers["location"])
        self.assertIn("tab=presets", save_ok.headers["location"])
        self.assertEqual(len(reload_calls), 1)
        self.assertEqual((self.corpus_dir / "1. 开馆时间.md").read_text(encoding="utf-8"), static_before)

        dyn_files = list(self.dynamic_presets_dir.glob("1.*.md"))
        self.assertEqual(len(dyn_files), 1)
        self.assertIn("手工修订版", dyn_files[0].read_text(encoding="utf-8"))

        reloaded_hit = self.app.state.support_responder.preset_catalog.match_exact("周日几点开馆")
        self.assertIsNotNone(reloaded_hit)
        assert reloaded_hit is not None
        self.assertIn("手工修订版", reloaded_hit.body)

        after_list = self.client.https_request(
            "GET",
            "/dashboard/admin/rag",
            query="tab=presets&result=preset-saved",
            headers=self.admin_auth,
        )
        self.assertEqual(after_list.status_code, 200)
        self.assertIn("固定答案卡片已通过 Markdown 校验并保存，已热重载生效。", after_list.text)
        self.assertIn("动态热更", after_list.text)
        self.assertIn("周日几点开馆", after_list.text)

    def test_preset_manual_edit_blocks_1800_bytes_pii_and_oneoff_with_policy_allowlist(self):
        from urllib.parse import urlencode

        reload_calls: list[int] = []
        self.app.state.support_responder.reload_presets = lambda: reload_calls.append(1)

        # Configure dynamic PolicyCatalog with a custom official email domain & phone regex.
        policies_dir = Path(self.tmpdir.name) / "policies"
        policies_dir.mkdir(exist_ok=True)
        (policies_dir / "preset_and_redaction_guardrails.md").write_text(
            render_policy_markdown(
                policy_id="preset_and_redaction_guardrails",
                title="预设防泄漏与官方白名单",
                slot="preset_and_redaction_guardrails",
                required=True,
                enabled=True,
                config={
                    "official_phone_patterns": [r"0754-8650\d{4}"],
                    "eval_preserve_phone_patterns": [r"0754-8650\d{4}"],
                    "official_emails": ["libdesk@example.edu.cn"],
                    "official_email_domains": [],
                    "official_email_domain_prefixes": [],
                    "one_off_phrases": ["已为您办理"],
                },
            ),
            encoding="utf-8",
        )
        self.app.state.support_responder.policy_catalog = PolicyCatalog.from_dir(policies_dir)
        editor = self.client.https_request(
            "GET", "/dashboard/admin/rag/presets/edit", query="preset_id=opening-hours", headers=self.admin_auth
        )
        revision = _editor_revision(editor.text)

        blocked_cases = (
            (
                "over_1800b",
                '---\nid: "opening-hours"\ntitle: "开馆时间"\naliases:\n  - "几点开门"\n'
                'applicability: "常规开闭馆时间咨询"\n---\n' + ("开馆说明" * 300) + "\n",
                "1800",
            ),
            (
                "mobile",
                '---\nid: "opening-hours"\ntitle: "开馆时间"\naliases:\n  - "几点开门"\n'
                'applicability: "常规开闭馆时间咨询"\n---\n请联系 13900139000。\n',
                "手机号",
            ),
            (
                "email",
                '---\nid: "opening-hours"\ntitle: "开馆时间"\naliases:\n  - "几点开门"\n'
                'applicability: "常规开闭馆时间咨询"\n---\n请发邮件到 reader@gmail.com。\n',
                "邮箱",
            ),
            (
                "long_digits",
                '---\nid: "opening-hours"\ntitle: "开馆时间"\naliases:\n  - "几点开门"\n'
                'applicability: "常规开闭馆时间咨询"\n---\n工号 2024998877。\n',
                "学号",
            ),
            (
                "one_off",
                '---\nid: "opening-hours"\ntitle: "开馆时间"\naliases:\n  - "几点开门"\n'
                'applicability: "常规开闭馆时间咨询"\n---\n已为您办理加急登记。\n',
                "一次性",
            ),
        )
        for label, bad_md, expected_msg in blocked_cases:
            for action in ("validate", "save"):
                resp = self.client.https_request(
                    "POST",
                    "/dashboard/admin/rag/presets/edit",
                    body=urlencode(
                        {
                            "mode": "edit",
                            "preset_id": "opening-hours",
                            "tab": "presets",
                            "action": action,
                            "revision": revision,
                            "markdown_content": bad_md,
                        }
                    ).encode("utf-8"),
                    headers={
                        **self.admin_auth,
                        "origin": _PUBLIC_ORIGIN,
                        "content-type": "application/x-www-form-urlencoded",
                    },
                )
                self.assertEqual(resp.status_code, 422, f"{label}/{action} expected 422")
                self.assertIn(expected_msg, resp.text, f"{label}/{action} missing hint")
        self.assertEqual(list(self.dynamic_presets_dir.glob("1.*.md")), [])
        self.assertEqual(reload_calls, [])

        # Dynamic PolicyCatalog allowlisted email & phone must be accepted when saving edit.
        allowlisted_md = (
            "---\n"
            'id: "opening-hours"\n'
            'title: "开馆时间"\n'
            "aliases:\n"
            '  - "几点开门"\n'
            'applicability: "常规开闭馆时间咨询"\n'
            "---\n"
            "总服务台电话 0754-86503212，咨询邮箱 libdesk@example.edu.cn。\n"
        )
        save_resp = self.client.https_request(
            "POST",
            "/dashboard/admin/rag/presets/edit",
            body=urlencode(
                {
                    "mode": "edit",
                    "preset_id": "opening-hours",
                    "tab": "presets",
                    "action": "save",
                    "revision": revision,
                    "markdown_content": allowlisted_md,
                }
            ).encode("utf-8"),
            headers={
                **self.admin_auth,
                "origin": _PUBLIC_ORIGIN,
                "content-type": "application/x-www-form-urlencoded",
            },
        )
        self.assertEqual(save_resp.status_code, 303)
        self.assertIn("result=preset-saved", save_resp.headers["location"])
        self.assertEqual(len(reload_calls), 1)

if __name__ == "__main__":
    unittest.main()
