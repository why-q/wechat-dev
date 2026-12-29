from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from support_backend.prompts import (
    SYSTEM_PROMPT_MAP,
    SYSTEM_PROMPT_SPECS,
    PromptCatalog,
    delete_prompt_file,
    render_prompt_markdown,
    save_prompt_markdown,
    validate_prompt_markdown,
    write_prompt_file,
)

if __package__:
    from tests._prompts_catalog_fixtures import (
        CANONICAL_SYSTEM_IDS,
        _PromptCatalogTestsSupport,
        _copy_seed_dir,
    )
else:
    from _prompts_catalog_fixtures import (
        CANONICAL_SYSTEM_IDS,
        _PromptCatalogTestsSupport,
        _copy_seed_dir,
    )

class PromptCatalogTestsCustomPrompts(_PromptCatalogTestsSupport):
    def test_custom_prompt_create_edit_toggle_ordering_and_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prompts_dir = _copy_seed_dir(Path(tmp))

            raw_z = render_prompt_markdown(
                prompt_id="z_holiday_prompt",
                title="节假日提示词",
                body="假期值班规则：{question}",
                description="自定义提示词",
            )
            ok, validation, path_z = save_prompt_markdown(
                prompts_dir,
                raw_z,
                allow_overwrite=False,
            )
            self.assertTrue(ok)
            self.assertTrue(validation.ok)
            self.assertEqual(validation.slot, "custom")
            self.assertFalse(validation.required)
            self.assertTrue(validation.enabled)
            self.assertEqual(path_z, prompts_dir / "z_holiday_prompt.md")

            path_a = write_prompt_file(
                prompts_dir,
                prompt_id="a_exam_prompt",
                title="考试周提示词",
                body="考试周开放规则",
                description="考试周说明",
            )
            self.assertEqual(path_a, prompts_dir / "a_exam_prompt.md")

            catalog = PromptCatalog.from_dir(prompts_dir)
            self.assertEqual(catalog.load_errors, ())
            self.assertEqual(len(catalog.prompts), 10)
            self.assertEqual(
                tuple(d.prompt_id for d in catalog.prompts[:8]),
                CANONICAL_SYSTEM_IDS,
            )
            self.assertEqual(
                tuple(d.prompt_id for d in catalog.custom_prompts),
                ("a_exam_prompt", "z_holiday_prompt"),
            )

            dup_ok, dup_val, dup_path = save_prompt_markdown(
                prompts_dir,
                raw_z,
                allow_overwrite=False,
            )
            self.assertFalse(dup_ok)
            self.assertIsNone(dup_path)
            self.assertTrue(any("已存在" in err for err in dup_val.errors))

            edited_raw = render_prompt_markdown(
                prompt_id="z_holiday_prompt",
                title="节假日提示词（停用）",
                body="已停用正文",
                enabled=False,
                description="暂停使用",
            )
            edit_ok, edit_val, _ = save_prompt_markdown(
                prompts_dir,
                edited_raw,
                expected_prompt_id="z_holiday_prompt",
                allow_overwrite=True,
            )
            self.assertTrue(edit_ok)
            self.assertFalse(edit_val.enabled)

            catalog_disabled = PromptCatalog.from_dir(prompts_dir)
            self.assertEqual(catalog_disabled.load_errors, ())
            self.assertEqual(catalog_disabled.get_prompt_text("z_holiday_prompt"), "")

            write_prompt_file(
                prompts_dir,
                prompt_id="z_holiday_prompt",
                title="节假日提示词（恢复）",
                body="已恢复正文",
                enabled=True,
                description="重新启用",
            )
            self.assertEqual(
                PromptCatalog.from_dir(prompts_dir).get_prompt_text("z_holiday_prompt"),
                "已恢复正文",
            )

            self.assertEqual(delete_prompt_file(prompts_dir, "z_holiday_prompt"), (True, "deleted"))
            self.assertFalse((prompts_dir / "z_holiday_prompt.md").exists())
            self.assertEqual(delete_prompt_file(prompts_dir, "z_holiday_prompt"), (False, "not_found"))
            self.assertEqual(delete_prompt_file(prompts_dir, "../escape"), (False, "invalid_prompt_id"))

    def test_all_eight_system_prompts_cannot_be_deleted_or_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prompts_dir = _copy_seed_dir(Path(tmp))
            for system_id in CANONICAL_SYSTEM_IDS:
                with self.subTest(system_id=system_id):
                    spec = SYSTEM_PROMPT_MAP[system_id]
                    self.assertEqual(
                        delete_prompt_file(prompts_dir, system_id),
                        (False, "system_prompt_protected"),
                    )
                    self.assertEqual(
                        delete_prompt_file(prompts_dir, system_id.upper()),
                        (False, "system_prompt_protected"),
                    )
                    self.assertTrue((prompts_dir / f"{system_id}.md").is_file())

                    disabled_md = render_prompt_markdown(
                        prompt_id=system_id,
                        title=spec.title,
                        body=spec.default_body,
                        slot=spec.slot,
                        required=True,
                        enabled=False,
                        description=spec.description,
                        extra_meta=spec.default_extra_meta,
                    )
                    validation = validate_prompt_markdown(
                        disabled_md,
                        expected_prompt_id=system_id,
                        allow_overwrite=True,
                    )
                    self.assertFalse(validation.ok)
                    self.assertIn("系统必需提示词不可停用", validation.errors)

                    saved, save_val, saved_path = save_prompt_markdown(
                        prompts_dir,
                        disabled_md,
                        expected_prompt_id=system_id,
                        allow_overwrite=True,
                    )
                    self.assertFalse(saved)
                    self.assertIsNone(saved_path)
                    self.assertIn("系统必需提示词不可停用", save_val.errors)

                    with self.assertRaisesRegex(ValueError, "系统必需提示词不可停用"):
                        write_prompt_file(
                            prompts_dir,
                            prompt_id=system_id,
                            title=spec.title,
                            body=spec.default_body,
                            enabled=False,
                            extra_meta=spec.default_extra_meta,
                        )

            catalog = PromptCatalog.from_dir(prompts_dir)
            self.assertEqual(catalog.load_errors, ())
            for spec in SYSTEM_PROMPT_SPECS:
                self.assertEqual(catalog.get_prompt_text(spec.prompt_id), spec.default_body)

if __name__ == "__main__":
    unittest.main()
