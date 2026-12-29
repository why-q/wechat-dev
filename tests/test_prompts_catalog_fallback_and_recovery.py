from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from support_backend import prompts as prompts_mod
from support_backend.prompts import (
    SYSTEM_PROMPT_MAP,
    PromptCatalog,
    render_prompt_markdown,
    reset_system_prompt_to_default,
    restore_prompt_files,
    snapshot_prompt_files,
    validate_prompt_markdown,
    write_prompt_file,
)

if __package__:
    from tests._prompts_catalog_fixtures import (
        SEED_PROMPTS_DIR,
        _PromptCatalogTestsSupport,
        _copy_seed_dir,
    )
else:
    from _prompts_catalog_fixtures import (
        SEED_PROMPTS_DIR,
        _PromptCatalogTestsSupport,
        _copy_seed_dir,
    )

class PromptCatalogTestsFallbackAndRecovery(_PromptCatalogTestsSupport):
    def test_corrupt_missing_and_duplicate_files_fallback_safely_with_load_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prompts_dir = _copy_seed_dir(Path(tmp))

            # 1. Missing required system file.
            (prompts_dir / "clarify_question.md").unlink()

            # 2. Corrupt YAML in tier1_decision.md.
            (prompts_dir / "tier1_decision.md").write_text(
                '---\nid: [broken\ntitle: "unclosed\n---\n坏文件\n',
                encoding="utf-8",
            )

            # 3. Invalid UTF-8 bytes in eval_semantic_judge.md.
            (prompts_dir / "eval_semantic_judge.md").write_bytes(b"\xff\xfe\x00invalid utf-8")

            # 4. Missing placeholder in tier1_decision_chat_wrapper.md.
            (prompts_dir / "tier1_decision_chat_wrapper.md").write_text(
                render_prompt_markdown(
                    prompt_id="tier1_decision_chat_wrapper",
                    title="被破坏的包装词",
                    body="Missing placeholder",
                ),
                encoding="utf-8",
            )

            # 5. Disabled system prompt on disk (preset_auto_scan.md).
            spec_scan = SYSTEM_PROMPT_MAP["preset_auto_scan"]
            (prompts_dir / "preset_auto_scan.md").write_text(
                render_prompt_markdown(
                    prompt_id="preset_auto_scan",
                    title=spec_scan.title,
                    body="被停用的提示词",
                    enabled=False,
                ),
                encoding="utf-8",
            )

            # 6. Duplicate custom prompt ID across two files.
            (prompts_dir / "a_dup_prompt.md").write_text(
                render_prompt_markdown(
                    prompt_id="dup_prompt",
                    title="重复提示词",
                    body="第一份生效。",
                ),
                encoding="utf-8",
            )
            (prompts_dir / "z_dup_prompt.md").write_text(
                render_prompt_markdown(
                    prompt_id="dup_prompt",
                    title="重复提示词副本",
                    body="第二份应报错。",
                ),
                encoding="utf-8",
            )

            catalog = PromptCatalog.from_dir(prompts_dir)

            self.assertEqual(len(catalog.system_prompts), 8)
            for sys_id in (
                "clarify_question",
                "tier1_decision",
                "eval_semantic_judge",
                "tier1_decision_chat_wrapper",
                "preset_auto_scan",
            ):
                self.assertEqual(
                    catalog.get_prompt_text(sys_id),
                    SYSTEM_PROMPT_MAP[sys_id].default_body,
                )
            clar_doc = catalog.get("clarify_question")
            self.assertIsNotNone(clar_doc)
            assert clar_doc is not None
            self.assertIsNone(clar_doc.source_path)

            self.assertEqual(catalog.get_prompt_text("dup_prompt"), "第一份生效。")

            errors_by_file = {err.filename: err.error for err in catalog.load_errors}
            self.assertIn("clarify_question.md", errors_by_file)
            self.assertIn("缺少系统必需提示词文件", errors_by_file["clarify_question.md"])
            self.assertIn("tier1_decision.md", errors_by_file)
            self.assertIn("eval_semantic_judge.md", errors_by_file)
            self.assertIn("tier1_decision_chat_wrapper.md", errors_by_file)
            self.assertIn("{schema_lines}", errors_by_file["tier1_decision_chat_wrapper.md"])
            self.assertIn("preset_auto_scan.md", errors_by_file)
            self.assertIn("系统必需提示词不可停用", errors_by_file["preset_auto_scan.md"])
            self.assertIn("z_dup_prompt.md", errors_by_file)
            self.assertIn("已存在", errors_by_file["z_dup_prompt.md"])

            filenames = [err.filename for err in catalog.load_errors]
            self.assertEqual(filenames.count("tier1_decision.md"), 1)
            self.assertEqual(filenames.count("eval_semantic_judge.md"), 1)
            self.assertEqual(filenames.count("preset_auto_scan.md"), 1)

    def test_reset_system_prompt_to_default_and_override_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prompts_dir = _copy_seed_dir(Path(tmp))

            # Modify plain system prompt body.
            write_prompt_file(
                prompts_dir,
                prompt_id="clarify_question",
                title="自定义澄清话术",
                body="请简短补充您的校区与具体问题。",
                description="临时修改",
            )
            # Modify structured extra_meta on tier1_decision.
            t1_spec = SYSTEM_PROMPT_MAP["tier1_decision"]
            custom_t1_meta = {
                k: (dict(v) if isinstance(v, dict) else v)
                for k, v in t1_spec.default_extra_meta.items()
            }
            custom_t1_meta["route_instructions"] = "自定义路由指令。"
            write_prompt_file(
                prompts_dir,
                prompt_id="tier1_decision",
                title=t1_spec.title,
                body=t1_spec.default_body,
                extra_meta=custom_t1_meta,
            )

            modified = PromptCatalog.from_dir(prompts_dir)
            self.assertEqual(modified.load_errors, ())
            self.assertTrue(modified.is_overridden("clarify_question"))
            self.assertTrue(modified.is_overridden("tier1_decision"))
            self.assertEqual(
                modified.get_prompt_text("clarify_question"),
                "请简短补充您的校区与具体问题。",
            )
            self.assertEqual(
                modified.render_tier1_decision_questions(
                    presets=[], has_active_case=False
                )["route"]["instructions"],
                "自定义路由指令。",
            )

            for sys_id in ("clarify_question", "tier1_decision"):
                reset_path = reset_system_prompt_to_default(prompts_dir, sys_id)
                self.assertEqual(reset_path, prompts_dir / f"{sys_id}.md")
                self.assertEqual(
                    reset_path.read_text(encoding="utf-8"),
                    (SEED_PROMPTS_DIR / f"{sys_id}.md").read_text(encoding="utf-8"),
                )

            restored = PromptCatalog.from_dir(prompts_dir)
            self.assertEqual(restored.load_errors, ())
            self.assertFalse(restored.is_overridden("clarify_question"))
            self.assertFalse(restored.is_overridden("tier1_decision"))

            with self.assertRaisesRegex(ValueError, "Unknown system prompt"):
                reset_system_prompt_to_default(prompts_dir, "not_a_system_prompt")

    def test_fallback_yaml_parser_supports_nested_tier1_decision_when_pyyaml_unavailable(self) -> None:
        raw_t1 = (SEED_PROMPTS_DIR / "tier1_decision.md").read_text(encoding="utf-8")
        with patch.object(prompts_mod, "_yaml", None):
            res = validate_prompt_markdown(raw_t1, expected_prompt_id="tier1_decision")
            self.assertTrue(res.ok, res.errors)
            self.assertEqual(res.extra_meta, dict(SYSTEM_PROMPT_MAP["tier1_decision"].default_extra_meta))

            bad = '---\nid: "unclosed\ntitle: "x"\n---\n正文\n'
            self.assertFalse(validate_prompt_markdown(bad).ok)

    def test_dir_none_missing_and_non_dir_plus_snapshot_rollback(self) -> None:
        cat_none = PromptCatalog.from_dir(None)
        self.assertEqual(cat_none.load_errors, ())
        self.assertEqual(len(cat_none.system_prompts), 8)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cat_missing = PromptCatalog.from_dir(root / "does_not_exist")
            self.assertEqual(cat_missing.load_errors, ())
            self.assertEqual(len(cat_missing.system_prompts), 8)

            not_a_dir = root / "file_instead_of_dir"
            not_a_dir.write_text("hi", encoding="utf-8")
            cat_file = PromptCatalog.from_dir(not_a_dir)
            self.assertEqual(len(cat_file.system_prompts), 8)
            self.assertEqual(len(cat_file.load_errors), 1)

            prompts_dir = _copy_seed_dir(root)
            stale_path = prompts_dir / "old_custom_name.md"
            stale_content = render_prompt_markdown(
                prompt_id="custom_notice",
                title="旧文件名",
                body="旧正文",
            )
            stale_path.write_text(stale_content, encoding="utf-8")

            snap = snapshot_prompt_files(prompts_dir, "custom_notice")
            self.assertEqual(snap, {stale_path: stale_content})

            canonical = write_prompt_file(
                prompts_dir,
                prompt_id="custom_notice",
                title="新文件名",
                body="新正文",
            )
            self.assertEqual(canonical, prompts_dir / "custom_notice.md")
            self.assertTrue(canonical.is_file())
            self.assertFalse(stale_path.exists())

            restore_prompt_files(prompts_dir, "custom_notice", snap, canonical)
            self.assertEqual(stale_path.read_text(encoding="utf-8"), stale_content)
            self.assertFalse(canonical.exists())

            # Rollback on simulated post-write verification failure.
            original_raw = (prompts_dir / "clarify_question.md").read_text(encoding="utf-8")
            real_validate = prompts_mod.validate_prompt_markdown
            call_count = {"n": 0}

            def fail_on_second_call(*args, **kwargs):
                call_count["n"] += 1
                if call_count["n"] == 2:
                    raise RuntimeError("simulated post-write verification failure")
                return real_validate(*args, **kwargs)

            with patch.object(
                prompts_mod, "validate_prompt_markdown", side_effect=fail_on_second_call
            ):
                with self.assertRaisesRegex(RuntimeError, "simulated post-write verification failure"):
                    write_prompt_file(
                        prompts_dir,
                        prompt_id="clarify_question",
                        title="修改后澄清",
                        body="会被回滚的正文",
                    )
            self.assertEqual(
                (prompts_dir / "clarify_question.md").read_text(encoding="utf-8"),
                original_raw,
            )

if __name__ == "__main__":
    unittest.main()
