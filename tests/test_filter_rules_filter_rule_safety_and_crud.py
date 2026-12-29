from __future__ import annotations

from pathlib import Path
import shutil
import tempfile
import unittest
from support_backend.filter_rules import (
    MAX_FILTER_FILE_BYTES,
    MAX_FILTER_PATTERN_LEN,
    FilterRuleCatalog,
    delete_filter_rule_file,
    render_filter_rule_markdown,
    reset_filter_rule_to_default,
    save_filter_rule_markdown,
    test_filter_message,
    toggle_filter_rule_enabled,
    validate_filter_regex,
)
from support_backend.filters import (
    _READER_ACK_CLOSE_RE,
    classify_message,
    default_same_case_matcher,
)

if __package__:
    from tests._filter_rules_fixtures import (
        EXPECTED_SEED_IDS,
        SEED_FILTERS_DIR,
    )
else:
    from _filter_rules_fixtures import (
        EXPECTED_SEED_IDS,
        SEED_FILTERS_DIR,
    )

class FilterRuleSafetyAndCrudTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.filters_dir = Path(self.tmpdir.name) / "filters"
        shutil.copytree(SEED_FILTERS_DIR, self.filters_dir)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_regex_safety_validator_rejects_redos_and_accepts_bounded_patterns(self) -> None:
        rejected_cases = [
            ("", "empty_pattern"),
            ("   ", "empty_pattern"),
            ("abc\ndef", "multiline_pattern"),
            ("abc\rdef", "multiline_pattern"),
            ("a" * (MAX_FILTER_PATTERN_LEN + 1), "pattern_too_long"),
            ("[unclosed", "invalid_regex:"),
            (r"(a+)+$", "nested_quantifier_forbidden"),
            (r"(a*)+", "nested_quantifier_forbidden"),
            (r"((a+))+", "nested_quantifier_forbidden"),
            (r"(?:(a+))+", "nested_quantifier_forbidden"),
            (r"(?:a+[b]*)+", "nested_quantifier_forbidden"),
            (r"(?:a{1,5})+", "nested_quantifier_forbidden"),
            (r"(a+){2,}", "nested_quantifier_forbidden"),
            (r"(a+){1,10}", "nested_quantifier_forbidden"),
            (r"(a?)+", "nested_quantifier_forbidden"),
            (r"(?:foo|bar+)+?", "nested_quantifier_forbidden"),
            (r".*", "unguarded_wildcard_forbidden"),
            (r".+", "unguarded_wildcard_forbidden"),
            (r"foo.*bar", "unguarded_wildcard_forbidden"),
            (r"\\.*", "unguarded_wildcard_forbidden"),
            (r".{0,}", "unguarded_wildcard_forbidden"),
            (r".{1,}", "unguarded_wildcard_forbidden"),
        ]
        for pattern, expected_prefix in rejected_cases:
            ok, reason = validate_filter_regex(pattern)
            self.assertFalse(ok, f"expected rejection for {pattern!r}, got ok")
            self.assertTrue(
                reason.startswith(expected_prefix),
                f"expected reason starting with {expected_prefix!r} for {pattern!r}, got {reason!r}",
            )

        accepted_cases = [
            r"(?:楼|馆).{0,6}(?:着火|起火)",
            r"(?:打不开门).{0,12}(?:出不去|出不来)",
            r"《[^》]{1,30}》",
            r"图书馆[^关于有关？?《》]{0,6}着火",
            r"[，,。.！!~～\s]*",
            r"\.+",
            r"[.*]+",
            r"unsupported\s+message(?:\s+type)?\.?",
            _READER_ACK_CLOSE_RE.pattern,
        ]
        for pattern in accepted_cases:
            ok, reason = validate_filter_regex(pattern)
            self.assertTrue(ok, f"expected acceptance for {pattern!r}, got {reason!r}")

    def test_custom_rule_crud_toggle_and_reset(self) -> None:
        # 1. Add custom spam.md (invalid)
        spam_md = render_filter_rule_markdown(
            rule_id="spam",
            title="垃圾广告过滤",
            category="invalid",
            reason="spam_keyword",
            priority=22,
            enabled=True,
            patterns=(r"加微信(?:领资料|代写)",),
            notes="拦截校园广告导流消息。",
        )
        ok, validation, saved_path = save_filter_rule_markdown(self.filters_dir, spam_md)
        self.assertTrue(ok, validation.errors)
        self.assertEqual(saved_path, self.filters_dir / "spam.md")

        # Duplicate create without allow_overwrite fails.
        ok_dup, val_dup, _ = save_filter_rule_markdown(self.filters_dir, spam_md, allow_overwrite=False)
        self.assertFalse(ok_dup)
        self.assertIn("duplicate_rule_id:spam", val_dup.errors)

        # expected_rule_id mismatch fails.
        ok_mis, val_mis, _ = save_filter_rule_markdown(
            self.filters_dir,
            spam_md,
            expected_rule_id="other_rule",
            allow_overwrite=True,
        )
        self.assertFalse(ok_mis)
        self.assertTrue(any(err.startswith("rule_id_mismatch:") for err in val_mis.errors))

        # 2. Add custom power_outage.md (emergency)
        outage_md = render_filter_rule_markdown(
            rule_id="power_outage",
            title="全馆突发停电",
            category="emergency",
            reason="power_outage",
            priority=32,
            enabled=True,
            patterns=(r"(?:全馆|整栋楼|阅览室).{0,4}停电",),
            notes="全馆停电时立即推送值班联系方式。",
        )
        ok2, val2, saved_path2 = save_filter_rule_markdown(self.filters_dir, outage_md)
        self.assertTrue(ok2, val2.errors)
        self.assertEqual(saved_path2, self.filters_dir / "power_outage.md")

        cat = FilterRuleCatalog.from_dir(self.filters_dir)
        self.assertEqual(cat.load_errors, ())
        self.assertEqual(len(cat.rules), 10)

        spam_dec = classify_message("text", "加微信代写毕业论文", rule_catalog=cat)
        self.assertEqual((spam_dec.category, spam_dec.reason), ("invalid", "spam_keyword"))

        outage_dec = classify_message("text", "三楼阅览室突然停电了", rule_catalog=cat)
        self.assertEqual((outage_dec.category, outage_dec.reason), ("emergency", "power_outage"))

        # 3. Toggle spam -> enabled=False -> stops matching
        t_ok, new_enabled, err_msg = toggle_filter_rule_enabled(self.filters_dir, "spam")
        self.assertTrue(t_ok, err_msg)
        self.assertFalse(new_enabled)
        cat_disabled = FilterRuleCatalog.from_dir(self.filters_dir)
        self.assertFalse(cat_disabled.get("spam").enabled)  # type: ignore[union-attr]
        self.assertEqual(
            classify_message("text", "加微信代写毕业论文", rule_catalog=cat_disabled).category,
            "question",
        )

        # Toggle back -> enabled=True
        t_ok2, new_enabled2, err_msg2 = toggle_filter_rule_enabled(self.filters_dir, "spam")
        self.assertTrue(t_ok2, err_msg2)
        self.assertTrue(new_enabled2)

        # 4. Delete custom rules + path traversal guard
        self.assertFalse(delete_filter_rule_file(self.filters_dir, "../etc/passwd"))
        self.assertTrue(delete_filter_rule_file(self.filters_dir, "spam"))
        self.assertFalse(delete_filter_rule_file(self.filters_dir, "spam"))
        self.assertTrue(delete_filter_rule_file(self.filters_dir, "power_outage"))

        # 5. Modify greeting.md then reset to seed default
        modified_greeting = render_filter_rule_markdown(
            rule_id="greeting",
            title="纯问候短语",
            category="greeting",
            reason="reader_greeting",
            priority=10,
            enabled=True,
            exact_tokens=("你好",),
        )
        ok_mod, _, _ = save_filter_rule_markdown(
            self.filters_dir,
            modified_greeting,
            expected_rule_id="greeting",
            allow_overwrite=True,
        )
        self.assertTrue(ok_mod)
        cat_mod = FilterRuleCatalog.from_dir(self.filters_dir)
        self.assertEqual(classify_message("text", "hello", rule_catalog=cat_mod).category, "question")

        restored = reset_filter_rule_to_default(self.filters_dir, SEED_FILTERS_DIR, "greeting")
        self.assertEqual(restored, self.filters_dir / "greeting.md")
        cat_reset = FilterRuleCatalog.from_dir(self.filters_dir)
        self.assertEqual(classify_message("text", "hello", rule_catalog=cat_reset).category, "greeting")
        self.assertIsNone(reset_filter_rule_to_default(self.filters_dir, SEED_FILTERS_DIR, "nonexistent_custom"))

    def test_builtin_filters_are_protected_by_id_and_when_renamed(self) -> None:
        for rule_id in EXPECTED_SEED_IDS:
            with self.subTest(rule_id=rule_id):
                path = self.filters_dir / f"{rule_id}.md"
                before = path.read_bytes()
                self.assertFalse(delete_filter_rule_file(self.filters_dir, rule_id))
                self.assertEqual(path.read_bytes(), before)

        alias = self.filters_dir / "renamed_safety.md"
        (self.filters_dir / "emergency_safety.md").rename(alias)
        self.assertFalse(delete_filter_rule_file(self.filters_dir, alias.stem))
        self.assertTrue(alias.is_file())

    def test_missing_builtin_id_stays_reserved_for_editing(self) -> None:
        path = self.filters_dir / "emergency_safety.md"
        path.unlink()
        draft = render_filter_rule_markdown(
            rule_id="emergency_safety", category="greeting", exact_tokens=("早安",),
        )
        ok, validation, _ = save_filter_rule_markdown(self.filters_dir, draft)
        self.assertFalse(ok)
        self.assertIn("duplicate_rule_id:emergency_safety", validation.errors)
        self.assertFalse(path.exists())

    def test_regression_gate_blocks_save_and_toggle_preserving_disk(self) -> None:
        original_text = (self.filters_dir / "emergency_trapped.md").read_text(encoding="utf-8")

        def regression_guard(preview_catalog: FilterRuleCatalog) -> list[dict[str, str]]:
            dec = classify_message("text", "我被锁在图书馆里面出不去了！", rule_catalog=preview_catalog)
            if dec.category != "emergency":
                return [
                    {
                        "case_id": "eval_051",
                        "question": "我被锁在图书馆里面出不去了！",
                        "expected": "emergency",
                        "actual": dec.category,
                        "reason": "emergency_trapped_regression",
                    }
                ]
            return []

        broken_md = render_filter_rule_markdown(
            rule_id="emergency_trapped",
            title="人身被困与反锁紧急事件",
            category="emergency",
            reason="physical_trapped",
            priority=35,
            enabled=True,
            patterns=(r"仅匹配不可能出现的词XYZ",),
        )
        ok, validation, saved_path = save_filter_rule_markdown(
            self.filters_dir,
            broken_md,
            expected_rule_id="emergency_trapped",
            allow_overwrite=True,
            regression_check_fn=regression_guard,
        )
        self.assertFalse(ok)
        self.assertIsNone(saved_path)
        self.assertEqual(len(validation.regression_failures), 1)
        self.assertEqual(validation.regression_failures[0]["case_id"], "eval_051")
        self.assertTrue(any("regression_failed:" in err for err in validation.errors))
        # Original file untouched on disk.
        self.assertEqual(
            (self.filters_dir / "emergency_trapped.md").read_text(encoding="utf-8"),
            original_text,
        )

        # Toggle disable also blocked by regression gate.
        t_ok, still_enabled, err_msg = toggle_filter_rule_enabled(
            self.filters_dir,
            "emergency_trapped",
            regression_check_fn=regression_guard,
        )
        self.assertFalse(t_ok)
        self.assertTrue(still_enabled)
        self.assertIn("regression_failed:", err_msg)
        self.assertEqual(
            (self.filters_dir / "emergency_trapped.md").read_text(encoding="utf-8"),
            original_text,
        )

    def test_corrupt_files_isolated_without_breaking_valid_rules(self) -> None:
        # 1. Missing frontmatter
        (self.filters_dir / "zz_no_frontmatter.md").write_text("just plain markdown", encoding="utf-8")
        # 2. Invalid YAML syntax
        (self.filters_dir / "zz_bad_yaml.md").write_text("---\nid: [unclosed\n---\n", encoding="utf-8")
        # 3. Bad ReDoS regex
        (self.filters_dir / "zz_redos.md").write_text(
            '---\nid: "zz_redos"\ntitle: "Bad"\ncategory: "invalid"\npatterns:\n  - "(a+)+$"\n---\n',
            encoding="utf-8",
        )
        # 4. Duplicate rule_id (conflicts with greeting.md)
        (self.filters_dir / "zz_dup_greeting.md").write_text(
            '---\nid: "greeting"\ntitle: "Dup"\ncategory: "greeting"\nexact_tokens:\n  - "早安"\n---\n',
            encoding="utf-8",
        )
        # 5. Oversized file (> 64KB)
        (self.filters_dir / "zz_oversized.md").write_text(
            '---\nid: "zz_oversized"\ncategory: "invalid"\n---\n' + ("x" * (MAX_FILTER_FILE_BYTES + 128)),
            encoding="utf-8",
        )

        cat = FilterRuleCatalog.from_dir(self.filters_dir)
        # All 8 valid seed rules still loaded and functional.
        self.assertEqual(len(cat.rules), 8)
        self.assertEqual(classify_message("text", "我被锁在图书馆里面出不去了！", rule_catalog=cat).category, "emergency")
        self.assertEqual(classify_message("text", "你好", rule_catalog=cat).category, "greeting")

        error_files = {err.filename: err.error for err in cat.load_errors}
        self.assertEqual(
            set(error_files.keys()),
            {
                "zz_no_frontmatter.md",
                "zz_bad_yaml.md",
                "zz_redos.md",
                "zz_dup_greeting.md",
                "zz_oversized.md",
            },
        )
        self.assertIn("nested_quantifier_forbidden", error_files["zz_redos.md"])
        self.assertIn("duplicate_rule_id:greeting", error_files["zz_dup_greeting.md"])
        self.assertIn("file_too_large:", error_files["zz_oversized.md"])

    def test_missing_or_corrupt_builtin_filters_serve_defaults_alongside_valid_rules(self) -> None:
        missing = self.filters_dir / "emergency_safety.md"
        missing.unlink()
        corrupt = self.filters_dir / "emergency_trapped.md"
        corrupt.write_bytes(b"\xff")
        (self.filters_dir / "greeting.md").write_text(render_filter_rule_markdown(
            rule_id="greeting", category="greeting", exact_tokens=("早安",),
        ), encoding="utf-8")
        seed_feedback = FilterRuleCatalog.default().get("feedback")
        assert seed_feedback is not None
        (self.filters_dir / "feedback.md").write_text(
            render_filter_rule_markdown(seed_feedback, enabled=False), encoding="utf-8",
        )
        (self.filters_dir / "custom_spam.md").write_text(render_filter_rule_markdown(
            rule_id="custom_spam", category="invalid", exact_tokens=("广告暗号",),
        ), encoding="utf-8")

        catalog = FilterRuleCatalog.from_dir(self.filters_dir)
        for text, category in (
            ("图书馆着火了", "emergency"),
            ("我被锁在图书馆里面出不去了！", "emergency"),
            ("早安", "greeting"),
            ("hello", "question"),
            ("建议图书馆增加座位", "question"),
            ("广告暗号", "invalid"),
        ):
            with self.subTest(text=text):
                self.assertEqual(classify_message("text", text, rule_catalog=catalog).category, category)
        errors = {error.filename: error.error for error in catalog.load_errors}
        self.assertEqual(set(errors), {missing.name, corrupt.name})
        self.assertIn("缺少内置规则", errors[missing.name])
        self.assertIn("read_failed", errors[corrupt.name])
        self.assertTrue(all("已使用默认规则" in error for error in errors.values()))
        self.assertFalse(missing.exists())
        self.assertEqual(corrupt.read_bytes(), b"\xff")

    def test_malformed_builtin_filter_fields_do_not_abort_loading(self) -> None:
        path = self.filters_dir / "emergency_safety.md"
        for bad_field, expected_error in (
            ('patterns:\n  - "a{4294967296}"', "invalid_regex"),
            (f'priority: "{"9" * 5000}"', "priority_must_be_int"),
        ):
            with self.subTest(expected_error=expected_error):
                path.write_text(
                    f'---\nid: "emergency_safety"\ncategory: "emergency"\n{bad_field}\n---\n',
                    encoding="utf-8",
                )
                catalog = FilterRuleCatalog.from_dir(self.filters_dir)
                self.assertEqual(
                    classify_message("text", "图书馆着火了", rule_catalog=catalog).category, "emergency",
                )
                error = next(error.error for error in catalog.load_errors if error.filename == path.name)
                self.assertIn(expected_error, error)
                self.assertIn("已使用默认规则", error)

    def test_live_preview_test_filter_message_with_unsaved_draft(self) -> None:
        cat = FilterRuleCatalog.from_dir(self.filters_dir)

        # Baseline without draft.
        res_base = test_filter_message("加微信领考研资料", catalog=cat)
        self.assertTrue(res_base["ok"])
        self.assertEqual(res_base["category"], "question")
        self.assertFalse(res_base["draft_applied"])
        self.assertFalse(res_base["is_closing_ack"])
        self.assertEqual(res_base["validation_errors"], [])

        # Valid unsaved draft overlays catalog in-memory.
        draft_md = render_filter_rule_markdown(
            rule_id="spam_preview",
            title="广告预览",
            category="invalid",
            reason="spam_ad",
            priority=21,
            enabled=True,
            patterns=(r"加微信领",),
        )
        res_draft = test_filter_message("加微信领考研资料", catalog=cat, draft_markdown=draft_md)
        self.assertTrue(res_draft["ok"])
        self.assertEqual(res_draft["category"], "invalid")
        self.assertEqual(res_draft["reason"], "spam_ad")
        self.assertTrue(res_draft["draft_applied"])
        self.assertEqual(res_draft["validation_errors"], [])
        # Original catalog remains unmodified.
        self.assertIsNone(cat.get("spam_preview"))

        # Closing ack preview.
        res_ack = test_filter_message("好的，谢谢老师！", catalog=cat)
        self.assertTrue(res_ack["ok"])
        self.assertEqual(res_ack["category"], "invalid")
        self.assertTrue(res_ack["is_closing_ack"])

        # Invalid draft returns validation_errors without applying.
        bad_draft = '---\nid: "bad"\ncategory: "invalid"\npatterns:\n  - ".*"\n---\n'
        res_bad = test_filter_message("加微信领考研资料", catalog=cat, draft_markdown=bad_draft)
        self.assertFalse(res_bad["ok"])
        self.assertFalse(res_bad["draft_applied"])
        self.assertTrue(any("unguarded_wildcard_forbidden" in e for e in res_bad["validation_errors"]))

        # Non-text event preview.
        res_evt = test_filter_message("", catalog=cat, msg_type="event", event="VIEW")
        self.assertTrue(res_evt["ok"])
        self.assertEqual(res_evt["category"], "unsupported")
        self.assertEqual(res_evt["reason"], "wechat_event:VIEW")
        self.assertFalse(res_evt["is_closing_ack"])

    def test_permissions_invalid_utf8_and_custom_same_case_and_regex_greeting(self) -> None:
        # 1. File permissions on saved rule (0o600)
        custom_greeting = render_filter_rule_markdown(
            rule_id="morning_greeting",
            title="早安问候",
            category="greeting",
            reason="morning_greeting",
            priority=15,
            enabled=True,
            patterns=(r"^早安",),
            exclude_patterns=(r"请问|怎么|几点",),
        )
        ok, _, saved = save_filter_rule_markdown(self.filters_dir, custom_greeting)
        self.assertTrue(ok)
        assert saved is not None
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)

        # 2. Invalid UTF-8 bytes file isolated cleanly
        (self.filters_dir / "zz_bad_utf8.md").write_bytes(b"\xff\xfe\x00invalid")

        cat = FilterRuleCatalog.from_dir(self.filters_dir)
        self.assertTrue(any(err.filename == "zz_bad_utf8.md" for err in cat.load_errors))
        self.assertEqual(
            classify_message("text", "早安呀", rule_catalog=cat).reason,
            "morning_greeting",
        )
        self.assertEqual(
            classify_message("text", "早安，请问几点开馆", rule_catalog=cat).category,
            "question",
        )

        # 3. Disabled same_case_fallback never crashes default_same_case_matcher
        ok_t, new_enabled, err = toggle_filter_rule_enabled(self.filters_dir, "same_case_fallback")
        self.assertTrue(ok_t, err)
        self.assertFalse(new_enabled)
        cat_no_sc = FilterRuleCatalog.from_dir(self.filters_dir)
        self.assertIsNone(cat_no_sc.same_case_config().bigram_stopword_re)
        now = 1_800_000_000.0
        matched, reason = default_same_case_matcher(
            "还是不行",
            {"updated_at_epoch": now - 60.0, "summary": "静音舱预约", "latest_message": "约不了"},
            now_epoch=now,
            rule_catalog=cat_no_sc,
        )
        self.assertFalse(matched)
        self.assertEqual(reason, "distinct_new_topic")

if __name__ == "__main__":
    unittest.main()
