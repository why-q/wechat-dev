"""Unit tests for dynamic Markdown fixed-reply templates (`support_backend.templates`)."""

from __future__ import annotations

from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from support_backend import filters, responder, templates as templates_mod
from support_backend.templates import (
    MAX_TEMPLATE_BODY_BYTES,
    MAX_TEMPLATE_FILE_BYTES,
    REQUIRED_SYSTEM_TEMPLATE_IDS,
    SYSTEM_TEMPLATE_MAP,
    SYSTEM_TEMPLATE_SPECS,
    TemplateCatalog,
    delete_template_file,
    render_template_markdown,
    reset_system_template_to_default,
    restore_template_files,
    save_template_markdown,
    snapshot_template_files,
    validate_template_markdown,
    write_template_file,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SEED_TEMPLATES_DIR = REPO_ROOT / "data" / "seed-assets" / "templates"

EXPECTED_CODE_DEFAULTS: dict[str, str] = {
    "greeting": filters.GREETING_REPLY,
    "vague_complaint": responder.VAGUE_COMPLAINT_REPLY,
    "unknown": responder.UNKNOWN_SCOPE_TEMPLATE_REPLY,
    "emergency": filters.EMERGENCY_CONTACT_REPLY,
    "feedback": filters.FEEDBACK_RECEIVED_REPLY,
    "fallback": responder.FALLBACK_TEMPLATE_REPLY,
    "reopened_case_followup": responder.REOPENED_CASE_FOLLOWUP_REPLY,
    "default_clarify": responder.DEFAULT_CLARIFY_QUESTION,
    "gray_enroll_added": filters.GRAY_ENROLL_ADDED_REPLY,
    "gray_enroll_removed": filters.GRAY_ENROLL_REMOVED_REPLY,
    "ai_disclosure": SYSTEM_TEMPLATE_MAP["ai_disclosure"].default_body,
}

CANONICAL_SYSTEM_IDS: tuple[str, ...] = (
    "greeting",
    "vague_complaint",
    "unknown",
    "emergency",
    "feedback",
    "fallback",
    "reopened_case_followup",
    "default_clarify",
    "gray_enroll_added",
    "gray_enroll_removed",
    "ai_disclosure",
)


def _copy_seed_dir(root: Path) -> Path:
    dest = root / "templates"
    shutil.copytree(SEED_TEMPLATES_DIR, dest)
    return dest


class TemplateCatalogTests(unittest.TestCase):
    def test_seed_files_match_system_specs_and_legacy_constants_byte_for_byte(self) -> None:
        self.assertEqual(
            tuple(spec.template_id for spec in SYSTEM_TEMPLATE_SPECS),
            CANONICAL_SYSTEM_IDS,
        )
        self.assertEqual(set(SYSTEM_TEMPLATE_MAP.keys()), set(CANONICAL_SYSTEM_IDS))
        self.assertEqual(REQUIRED_SYSTEM_TEMPLATE_IDS, frozenset(CANONICAL_SYSTEM_IDS))

        seed_files = sorted(SEED_TEMPLATES_DIR.glob("*.md"))
        self.assertEqual(len(seed_files), len(CANONICAL_SYSTEM_IDS))
        self.assertEqual({p.stem for p in seed_files}, set(CANONICAL_SYSTEM_IDS))

        for spec in SYSTEM_TEMPLATE_SPECS:
            with self.subTest(template_id=spec.template_id):
                expected_reply = EXPECTED_CODE_DEFAULTS[spec.template_id]
                self.assertEqual(spec.slot, spec.template_id)
                self.assertEqual(spec.default_body, expected_reply)
                self.assertEqual(
                    spec.default_body.encode("utf-8"),
                    expected_reply.encode("utf-8"),
                )

                seed_path = SEED_TEMPLATES_DIR / f"{spec.template_id}.md"
                raw = seed_path.read_text(encoding="utf-8")
                rendered = render_template_markdown(
                    template_id=spec.template_id,
                    title=spec.title,
                    body=spec.default_body,
                    slot=spec.slot,
                    required=True,
                    enabled=True,
                    description=spec.description,
                )
                self.assertEqual(raw, rendered)
                self.assertEqual(raw.encode("utf-8"), rendered.encode("utf-8"))

                validation = validate_template_markdown(
                    raw,
                    expected_template_id=spec.template_id,
                )
                self.assertTrue(validation.ok, f"{spec.template_id}: {validation.errors}")
                self.assertEqual(validation.template_id, spec.template_id)
                self.assertEqual(validation.title, spec.title)
                self.assertEqual(validation.slot, spec.slot)
                self.assertTrue(validation.required)
                self.assertTrue(validation.enabled)
                self.assertEqual(validation.description, spec.description)
                self.assertEqual(validation.body, expected_reply)
                self.assertEqual(
                    validation.body.encode("utf-8"),
                    expected_reply.encode("utf-8"),
                )
                self.assertEqual(
                    validation.body_utf8_bytes,
                    len(expected_reply.encode("utf-8")),
                )
                self.assertLessEqual(validation.body_utf8_bytes, MAX_TEMPLATE_BODY_BYTES)

    def test_legacy_gray_receipt_is_not_listed_as_custom(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpl_dir = _copy_seed_dir(Path(tmp))
            removed = tpl_dir / "gray_enroll_removed.md"
            legacy = removed.read_text(encoding="utf-8").replace("gray_enroll_removed", "gray_enroll_already")
            removed.unlink()
            (tpl_dir / "gray_enroll_already.md").write_text(legacy, encoding="utf-8")
            catalog = TemplateCatalog.from_dir(tpl_dir)
            self.assertEqual(catalog.load_errors, ())
            self.assertIsNone(catalog.get("gray_enroll_already"))
            self.assertEqual(catalog.get("gray_enroll_removed").body, filters.GRAY_ENROLL_REMOVED_REPLY)

    def test_catalog_loads_seed_dir_cleanly(self) -> None:
        catalog = TemplateCatalog.from_dir(SEED_TEMPLATES_DIR)

        self.assertEqual(catalog.load_errors, ())
        self.assertEqual(len(catalog.templates), len(CANONICAL_SYSTEM_IDS))
        self.assertEqual(len(catalog.system_templates), len(CANONICAL_SYSTEM_IDS))
        self.assertEqual(catalog.custom_templates, ())
        self.assertEqual(
            tuple(doc.template_id for doc in catalog.templates),
            CANONICAL_SYSTEM_IDS,
        )

        for spec in SYSTEM_TEMPLATE_SPECS:
            doc = catalog.get(spec.template_id)
            self.assertIsNotNone(doc)
            assert doc is not None
            self.assertEqual(doc.title, spec.title)
            self.assertEqual(doc.slot, spec.slot)
            self.assertTrue(doc.required)
            self.assertTrue(doc.enabled)
            self.assertFalse(doc.is_custom)
            self.assertFalse(doc.is_modified_from_default)
            self.assertEqual(doc.source_path, SEED_TEMPLATES_DIR / f"{spec.template_id}.md")
            self.assertFalse(catalog.is_overridden(spec.template_id))
            self.assertEqual(catalog.get_reply(spec.template_id), spec.default_body)
            self.assertEqual(
                catalog.get_reply(spec.template_id).encode("utf-8"),
                EXPECTED_CODE_DEFAULTS[spec.template_id].encode("utf-8"),
            )

        self.assertIsNone(catalog.get("nonexistent_id"))
        self.assertEqual(catalog.get_reply("nonexistent_id"), "")
        self.assertFalse(catalog.is_overridden("nonexistent_id"))

    def test_custom_template_create_edit_toggle_ordering_and_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpl_dir = _copy_seed_dir(Path(tmp))

            raw_z = render_template_markdown(
                template_id="holiday_notice",
                title="节假日通知",
                body="国庆节期间正常开放，欢迎到馆学习。",
                description="假期临时通知",
            )
            ok, validation, path_z = save_template_markdown(
                tpl_dir,
                raw_z,
                allow_overwrite=False,
            )
            self.assertTrue(ok)
            self.assertTrue(validation.ok)
            self.assertEqual(validation.slot, "custom")
            self.assertFalse(validation.required)
            self.assertTrue(validation.enabled)
            self.assertEqual(path_z, tpl_dir / "holiday_notice.md")

            path_a = write_template_file(
                tpl_dir,
                template_id="exam_week_tip",
                title="考试周提醒",
                body="考试周 24 小时自习室持续开放。",
                description="考试周温馨提示",
            )
            self.assertEqual(path_a, tpl_dir / "exam_week_tip.md")

            catalog = TemplateCatalog.from_dir(tpl_dir)
            self.assertEqual(catalog.load_errors, ())
            self.assertEqual(len(catalog.templates), len(CANONICAL_SYSTEM_IDS) + 2)
            self.assertEqual(
                tuple(d.template_id for d in catalog.templates[:len(CANONICAL_SYSTEM_IDS)]),
                CANONICAL_SYSTEM_IDS,
            )
            self.assertEqual(
                tuple(d.template_id for d in catalog.custom_templates),
                ("exam_week_tip", "holiday_notice"),
            )
            doc = catalog.get("holiday_notice")
            self.assertIsNotNone(doc)
            assert doc is not None
            self.assertTrue(doc.is_custom)
            self.assertFalse(doc.required)
            self.assertTrue(doc.enabled)
            self.assertFalse(doc.is_modified_from_default)
            self.assertEqual(
                catalog.get_reply("holiday_notice"),
                "国庆节期间正常开放，欢迎到馆学习。",
            )

            # Duplicate creation without allow_overwrite is rejected.
            dup_ok, dup_val, dup_path = save_template_markdown(
                tpl_dir,
                raw_z,
                allow_overwrite=False,
            )
            self.assertFalse(dup_ok)
            self.assertIsNone(dup_path)
            self.assertTrue(any("已存在" in err for err in dup_val.errors))

            # Edit and disable custom template.
            edited_raw = render_template_markdown(
                template_id="holiday_notice",
                title="节假日通知（已更新）",
                body="寒暑假开放时间另行通知。",
                enabled=False,
                description="暂停使用",
            )
            edit_ok, edit_val, edit_path = save_template_markdown(
                tpl_dir,
                edited_raw,
                expected_template_id="holiday_notice",
                allow_overwrite=True,
            )
            self.assertTrue(edit_ok)
            self.assertFalse(edit_val.enabled)
            self.assertEqual(edit_path, tpl_dir / "holiday_notice.md")

            catalog_disabled = TemplateCatalog.from_dir(tpl_dir)
            self.assertEqual(catalog_disabled.load_errors, ())
            disabled_doc = catalog_disabled.get("holiday_notice")
            self.assertIsNotNone(disabled_doc)
            assert disabled_doc is not None
            self.assertFalse(disabled_doc.enabled)
            self.assertEqual(disabled_doc.title, "节假日通知（已更新）")
            self.assertEqual(catalog_disabled.get_reply("holiday_notice"), "")

            # Re-enable custom template.
            write_template_file(
                tpl_dir,
                template_id="holiday_notice",
                title="节假日通知（已更新）",
                body="寒暑假开放时间另行通知。",
                enabled=True,
                description="重新启用",
            )
            catalog_reenabled = TemplateCatalog.from_dir(tpl_dir)
            self.assertEqual(
                catalog_reenabled.get_reply("holiday_notice"),
                "寒暑假开放时间另行通知。",
            )

            # Delete custom template.
            self.assertEqual(
                delete_template_file(tpl_dir, "holiday_notice"),
                (True, "deleted"),
            )
            self.assertFalse((tpl_dir / "holiday_notice.md").exists())
            self.assertEqual(
                delete_template_file(tpl_dir, "holiday_notice"),
                (False, "not_found"),
            )
            self.assertEqual(
                delete_template_file(tpl_dir, "../escape"),
                (False, "invalid_template_id"),
            )

            catalog_after = TemplateCatalog.from_dir(tpl_dir)
            self.assertIsNone(catalog_after.get("holiday_notice"))
            self.assertEqual(len(catalog_after.custom_templates), 1)

    def test_all_ten_system_templates_cannot_be_deleted_or_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpl_dir = _copy_seed_dir(Path(tmp))
            for system_id in CANONICAL_SYSTEM_IDS:
                with self.subTest(system_id=system_id):
                    spec = SYSTEM_TEMPLATE_MAP[system_id]
                    self.assertEqual(
                        delete_template_file(tpl_dir, system_id),
                        (False, "system_template_protected"),
                    )
                    self.assertEqual(
                        delete_template_file(tpl_dir, system_id.upper()),
                        (False, "system_template_protected"),
                    )
                    self.assertTrue((tpl_dir / f"{system_id}.md").is_file())

                    disabled_md = render_template_markdown(
                        template_id=system_id,
                        title=spec.title,
                        body=spec.default_body,
                        slot=spec.slot,
                        required=True,
                        enabled=False,
                        description=spec.description,
                    )
                    validation = validate_template_markdown(
                        disabled_md,
                        expected_template_id=system_id,
                        allow_overwrite=True,
                    )
                    self.assertFalse(validation.ok)
                    self.assertIn("系统必需固定模板不可停用", validation.errors)

                    saved, save_val, saved_path = save_template_markdown(
                        tpl_dir,
                        disabled_md,
                        expected_template_id=system_id,
                        allow_overwrite=True,
                    )
                    self.assertFalse(saved)
                    self.assertIsNone(saved_path)
                    self.assertIn("系统必需固定模板不可停用", save_val.errors)

                    with self.assertRaisesRegex(ValueError, "系统必需固定模板不可停用"):
                        write_template_file(
                            tpl_dir,
                            template_id=system_id,
                            title=spec.title,
                            body=spec.default_body,
                            enabled=False,
                        )

            catalog = TemplateCatalog.from_dir(tpl_dir)
            self.assertEqual(catalog.load_errors, ())
            for spec in SYSTEM_TEMPLATE_SPECS:
                self.assertEqual(catalog.get_reply(spec.template_id), spec.default_body)

    def test_corrupt_missing_and_duplicate_files_fallback_safely_with_load_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpl_dir = _copy_seed_dir(Path(tmp))

            # 1. Missing required system file (`greeting.md`).
            (tpl_dir / "greeting.md").unlink()

            # 2. Corrupt YAML in `emergency.md`.
            (tpl_dir / "emergency.md").write_text(
                '---\nid: [broken\ntitle: "unclosed\n---\n坏文件\n',
                encoding="utf-8",
            )

            # 3. Invalid UTF-8 bytes in `fallback.md`.
            (tpl_dir / "fallback.md").write_bytes(b"\xff\xfe\x00invalid utf-8")

            # 4. Disabled system template on disk (`feedback.md`).
            (tpl_dir / "feedback.md").write_text(
                render_template_markdown(
                    template_id="feedback",
                    title="意见反馈回执",
                    body="被停用的反馈",
                    enabled=False,
                ),
                encoding="utf-8",
            )

            # 5. Duplicate custom template ID across two files.
            (tpl_dir / "a_dup_notice.md").write_text(
                render_template_markdown(
                    template_id="dup_notice",
                    title="重复通知",
                    body="第一份生效。",
                ),
                encoding="utf-8",
            )
            (tpl_dir / "z_dup_notice.md").write_text(
                render_template_markdown(
                    template_id="dup_notice",
                    title="重复通知副本",
                    body="第二份应报错。",
                ),
                encoding="utf-8",
            )

            catalog = TemplateCatalog.from_dir(tpl_dir)

            self.assertEqual(len(catalog.system_templates), len(CANONICAL_SYSTEM_IDS))
            self.assertEqual(catalog.get_reply("greeting"), filters.GREETING_REPLY)
            self.assertEqual(catalog.get_reply("emergency"), filters.EMERGENCY_CONTACT_REPLY)
            self.assertEqual(catalog.get_reply("fallback"), responder.FALLBACK_TEMPLATE_REPLY)
            self.assertEqual(catalog.get_reply("feedback"), filters.FEEDBACK_RECEIVED_REPLY)
            greeting_doc = catalog.get("greeting")
            self.assertIsNotNone(greeting_doc)
            assert greeting_doc is not None
            self.assertIsNone(greeting_doc.source_path)

            self.assertEqual(catalog.get_reply("dup_notice"), "第一份生效。")

            errors_by_file = {err.filename: err.error for err in catalog.load_errors}
            self.assertIn("greeting.md", errors_by_file)
            self.assertIn("缺少系统必需固定模板文件", errors_by_file["greeting.md"])
            self.assertIn("emergency.md", errors_by_file)
            self.assertIn("fallback.md", errors_by_file)
            self.assertIn("feedback.md", errors_by_file)
            self.assertIn("系统必需固定模板不可停用", errors_by_file["feedback.md"])
            self.assertIn("z_dup_notice.md", errors_by_file)
            self.assertIn("已存在", errors_by_file["z_dup_notice.md"])

            filenames = [err.filename for err in catalog.load_errors]
            self.assertEqual(filenames.count("emergency.md"), 1)
            self.assertEqual(filenames.count("fallback.md"), 1)
            self.assertEqual(filenames.count("feedback.md"), 1)

    def test_validate_template_markdown_rejects_all_invalid_inputs(self) -> None:
        # Empty content.
        self.assertFalse(validate_template_markdown("").ok)
        self.assertFalse(validate_template_markdown("   \n\t  ").ok)

        # Oversized raw file (> 64 KiB).
        huge_raw = '---\nid: "custom_big"\ntitle: "大文件"\n---\n' + (
            "a" * (MAX_TEMPLATE_FILE_BYTES + 1)
        )
        huge_res = validate_template_markdown(huge_raw)
        self.assertFalse(huge_res.ok)
        self.assertTrue(any("过大" in err for err in huge_res.errors))

        # Missing / malformed / non-dict frontmatter.
        self.assertFalse(validate_template_markdown("纯正文没有 frontmatter").ok)
        self.assertFalse(validate_template_markdown('---\nid: "abc"\ntitle: "t"\n无闭合').ok)
        self.assertFalse(validate_template_markdown("---\n---\n正文").ok)
        self.assertFalse(validate_template_markdown("---\n- item1\n- item2\n---\n正文").ok)
        self.assertFalse(validate_template_markdown("---\nid: [broken\n---\n正文").ok)

        # Invalid ID formats.
        for bad_id in (
            "",
            "A",
            "a",
            "Upper_Case",
            "_leading",
            "-leading",
            "bad space",
            "../evil",
            "中文id",
            "a" * 49,
        ):
            raw = render_template_markdown(template_id=bad_id, title="测试", body="正文")
            res = validate_template_markdown(raw)
            self.assertFalse(res.ok, f"Expected bad id {bad_id!r} to be rejected")

        # Mismatched expected_template_id.
        valid_custom = render_template_markdown(template_id="custom_one", title="测试", body="正文")
        mismatch = validate_template_markdown(valid_custom, expected_template_id="custom_two")
        self.assertFalse(mismatch.ok)
        self.assertTrue(any("不一致" in err for err in mismatch.errors))

        # Duplicate ID when allow_overwrite=False vs True.
        dup = validate_template_markdown(
            valid_custom,
            existing_ids=("custom_one",),
            allow_overwrite=False,
        )
        self.assertFalse(dup.ok)
        self.assertTrue(any("已存在" in err for err in dup.errors))
        overwrite_ok = validate_template_markdown(
            valid_custom,
            existing_ids=("custom_one",),
            allow_overwrite=True,
        )
        self.assertTrue(overwrite_ok.ok)

        # Missing title & empty body.
        self.assertFalse(validate_template_markdown('---\nid: "custom_one"\n---\n正文\n').ok)
        empty_body = render_template_markdown(template_id="custom_one", title="有标题", body="   ")
        self.assertFalse(validate_template_markdown(empty_body).ok)

        # Oversized body (> 1800 UTF-8 bytes) vs exact boundary (1800 UTF-8 bytes).
        exact_1800 = "中" * 600  # 600 * 3 == 1800 UTF-8 bytes
        over_1800 = exact_1800 + "a"
        ok_boundary = validate_template_markdown(
            render_template_markdown(template_id="boundary_ok", title="边界测试", body=exact_1800)
        )
        self.assertTrue(ok_boundary.ok)
        self.assertEqual(ok_boundary.body_utf8_bytes, MAX_TEMPLATE_BODY_BYTES)

        too_long = validate_template_markdown(
            render_template_markdown(template_id="boundary_over", title="超长测试", body=over_1800)
        )
        self.assertFalse(too_long.ok)
        self.assertEqual(too_long.body_utf8_bytes, MAX_TEMPLATE_BODY_BYTES + 1)
        self.assertTrue(any("1800" in err for err in too_long.errors))

        # Dangerous HTML tags (raw and unicode-escaped in YAML scalar).
        for payload in (
            "请看 <script>alert(1)</script>",
            "嵌入 <IFRAME src='x'></iframe>",
            "样式 <style>body{display:none}</style>",
            "对象 <object data='x'></object>",
            "媒体 <embed src='x'/>",
        ):
            res = validate_template_markdown(
                render_template_markdown(template_id="xss_test", title="安全测试", body=payload)
            )
            self.assertFalse(res.ok, f"Expected dangerous HTML to be rejected: {payload}")
            self.assertTrue(any("HTML" in err for err in res.errors))

        escaped_title = '---\nid: "xss_escaped"\ntitle: "\\u003cscript\\u003e"\n---\n正常正文\n'
        res_escaped = validate_template_markdown(escaped_title)
        self.assertFalse(res_escaped.ok)
        self.assertTrue(any("HTML" in err for err in res_escaped.errors))

        # Custom template cannot claim a reserved system slot.
        reserved_slot = render_template_markdown(
            template_id="my_custom",
            title="自定义",
            body="正文",
            slot="greeting",
        )
        res_slot = validate_template_markdown(reserved_slot)
        self.assertFalse(res_slot.ok)
        self.assertTrue(any("系统必需槽位" in err for err in res_slot.errors))

        # System template forces slot=id and required=True even when frontmatter disagrees.
        loose_system = (
            '---\nid: "greeting"\ntitle: "自定义问候"\nslot: "custom"\nrequired: false\n---\n您好！\n'
        )
        res_sys = validate_template_markdown(loose_system)
        self.assertTrue(res_sys.ok)
        self.assertEqual(res_sys.slot, "greeting")
        self.assertTrue(res_sys.required)
        self.assertGreaterEqual(len(res_sys.warnings), 2)

    def test_fallback_yaml_parser_when_pyyaml_unavailable(self) -> None:
        raw = render_template_markdown(
            template_id="custom_fallback_yaml",
            title='含引号"标题"',
            body="正文内容",
            enabled=False,
            description="说明文字",
        )
        with patch.object(templates_mod, "_yaml", None):
            res = validate_template_markdown(raw)
            self.assertTrue(res.ok, res.errors)
            self.assertEqual(res.template_id, "custom_fallback_yaml")
            self.assertEqual(res.title, '含引号"标题"')
            self.assertFalse(res.enabled)
            self.assertEqual(res.description, "说明文字")

            bad = '---\nid: "unclosed\ntitle: "x"\n---\n正文\n'
            self.assertFalse(validate_template_markdown(bad).ok)

    def test_reset_system_template_to_default_restores_exact_body(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpl_dir = _copy_seed_dir(Path(tmp))

            write_template_file(
                tpl_dir,
                template_id="greeting",
                title="临时问候",
                body="寒假特别问候语！",
                description="临时修改",
            )
            modified = TemplateCatalog.from_dir(tpl_dir)
            self.assertEqual(modified.load_errors, ())
            self.assertTrue(modified.is_overridden("greeting"))
            self.assertEqual(modified.get_reply("greeting"), "寒假特别问候语！")

            reset_path = reset_system_template_to_default(tpl_dir, "greeting")
            self.assertEqual(reset_path, tpl_dir / "greeting.md")
            self.assertEqual(
                reset_path.read_text(encoding="utf-8"),
                (SEED_TEMPLATES_DIR / "greeting.md").read_text(encoding="utf-8"),
            )

            restored = TemplateCatalog.from_dir(tpl_dir)
            self.assertEqual(restored.load_errors, ())
            self.assertFalse(restored.is_overridden("greeting"))
            self.assertEqual(restored.get_reply("greeting"), filters.GREETING_REPLY)

            with self.assertRaisesRegex(ValueError, "Unknown system template"):
                reset_system_template_to_default(tpl_dir, "not_a_system_template")

    def test_fallback_overrides_when_dir_is_none_or_missing(self) -> None:
        overrides = {
            "greeting": "来自 SQLite 覆写的问候语",
            "unknown": "自定义超范围回复\r\n第二行",
            "feedback": "   ",  # blank override falls back to built-in default
        }

        catalog_none = TemplateCatalog.from_dir(None, fallback_overrides=overrides)
        self.assertEqual(catalog_none.load_errors, ())
        self.assertEqual(len(catalog_none.templates), len(CANONICAL_SYSTEM_IDS))
        self.assertEqual(catalog_none.get_reply("greeting"), "来自 SQLite 覆写的问候语")
        self.assertTrue(catalog_none.is_overridden("greeting"))
        self.assertEqual(catalog_none.get_reply("unknown"), "自定义超范围回复\n第二行")
        self.assertTrue(catalog_none.is_overridden("unknown"))
        self.assertEqual(catalog_none.get_reply("feedback"), filters.FEEDBACK_RECEIVED_REPLY)
        self.assertFalse(catalog_none.is_overridden("feedback"))

        greeting_doc = catalog_none.get("greeting")
        self.assertIsNotNone(greeting_doc)
        assert greeting_doc is not None
        self.assertIsNone(greeting_doc.source_path)
        self.assertTrue(validate_template_markdown(greeting_doc.raw_markdown).ok)

        with tempfile.TemporaryDirectory() as tmp:
            missing_dir = Path(tmp) / "does_not_exist"
            catalog_missing = TemplateCatalog.from_dir(
                missing_dir,
                fallback_overrides=overrides,
            )
            self.assertEqual(catalog_missing.load_errors, ())
            self.assertEqual(catalog_missing.get_reply("greeting"), "来自 SQLite 覆写的问候语")

    def test_snapshot_restore_and_stale_file_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpl_dir = _copy_seed_dir(Path(tmp))

            stale_path = tpl_dir / "old_holiday_name.md"
            stale_content = render_template_markdown(
                template_id="holiday_notice",
                title="旧文件名通知",
                body="旧内容",
            )
            stale_path.write_text(stale_content, encoding="utf-8")

            snap = snapshot_template_files(tpl_dir, "holiday_notice")
            self.assertEqual(snap, {stale_path: stale_content})

            canonical_path = write_template_file(
                tpl_dir,
                template_id="holiday_notice",
                title="新通知",
                body="新内容",
            )
            self.assertEqual(canonical_path, tpl_dir / "holiday_notice.md")
            self.assertTrue(canonical_path.is_file())
            self.assertFalse(stale_path.exists())

            restore_template_files(tpl_dir, "holiday_notice", snap, canonical_path)
            self.assertEqual(stale_path.read_text(encoding="utf-8"), stale_content)
            self.assertFalse(canonical_path.exists())

    def test_write_template_file_rolls_back_on_verification_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpl_dir = _copy_seed_dir(Path(tmp))
            original_raw = (tpl_dir / "greeting.md").read_text(encoding="utf-8")

            real_validate = templates_mod.validate_template_markdown
            call_count = {"n": 0}

            def fail_on_second_call(*args, **kwargs):
                call_count["n"] += 1
                if call_count["n"] == 2:
                    raise RuntimeError("simulated post-write verification failure")
                return real_validate(*args, **kwargs)

            with patch.object(templates_mod, "validate_template_markdown", side_effect=fail_on_second_call):
                with self.assertRaisesRegex(RuntimeError, "simulated post-write verification failure"):
                    write_template_file(
                        tpl_dir,
                        template_id="greeting",
                        title="修改后问候",
                        body="会被回滚的内容",
                    )

            self.assertEqual((tpl_dir / "greeting.md").read_text(encoding="utf-8"), original_raw)


if __name__ == "__main__":
    unittest.main()
