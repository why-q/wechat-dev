"""Unit tests for dynamic Markdown policy catalog (`support_backend.policies`)."""

from __future__ import annotations

from pathlib import Path
import re
import shutil
import tempfile
import unittest
from unittest.mock import patch

from support_backend import (
    articles,
    eval_export,
    knowledge,
    learned_rules,
    obsidian_cleaner,
    policies as policies_mod,
    preset_workflow,
)
from support_backend.policies import (
    MAX_POLICY_FILE_BYTES,
    REQUIRED_SYSTEM_POLICY_IDS,
    SYSTEM_POLICY_MAP,
    SYSTEM_POLICY_SPECS,
    PolicyCatalog,
    delete_policy_file,
    render_policy_markdown,
    reset_system_policy_to_default,
    restore_policy_files,
    save_policy_markdown,
    snapshot_policy_files,
    validate_policy_markdown,
    write_policy_file,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SEED_POLICIES_DIR = REPO_ROOT / "data" / "seed-assets" / "policies"

CANONICAL_SYSTEM_IDS: tuple[str, ...] = (
    "learned_guardrails",
    "preset_and_redaction_guardrails",
    "article_cleaning_rules",
    "site_branding",
)


def _copy_seed_dir(root: Path) -> Path:
    dest = root / "policies"
    shutil.copytree(SEED_POLICIES_DIR, dest)
    return dest


class PolicyCatalogTests(unittest.TestCase):
    def test_seed_files_load_cleanly_and_match_specs(self) -> None:
        self.assertEqual(
            tuple(spec.policy_id for spec in SYSTEM_POLICY_SPECS),
            CANONICAL_SYSTEM_IDS,
        )
        self.assertEqual(set(SYSTEM_POLICY_MAP.keys()), set(CANONICAL_SYSTEM_IDS))
        self.assertEqual(REQUIRED_SYSTEM_POLICY_IDS, frozenset(CANONICAL_SYSTEM_IDS))

        seed_files = sorted(SEED_POLICIES_DIR.glob("*.md"))
        self.assertEqual(len(seed_files), 4)
        self.assertEqual({p.stem for p in seed_files}, set(CANONICAL_SYSTEM_IDS))

        for spec in SYSTEM_POLICY_SPECS:
            with self.subTest(policy_id=spec.policy_id):
                seed_path = SEED_POLICIES_DIR / f"{spec.policy_id}.md"
                raw = seed_path.read_text(encoding="utf-8")
                rendered = render_policy_markdown(
                    policy_id=spec.policy_id,
                    title=spec.title,
                    slot=spec.slot,
                    required=True,
                    enabled=True,
                    description=spec.description,
                    config=spec.default_config,
                    notes=spec.default_notes,
                )
                self.assertEqual(raw, rendered)
                self.assertEqual(raw.encode("utf-8"), rendered.encode("utf-8"))

                validation = validate_policy_markdown(
                    raw,
                    expected_policy_id=spec.policy_id,
                )
                self.assertTrue(validation.ok, f"{spec.policy_id}: {validation.errors}")
                self.assertTrue(validation.required)
                self.assertTrue(validation.enabled)
                self.assertEqual(validation.slot, spec.policy_id)

        catalog = PolicyCatalog.from_dir(SEED_POLICIES_DIR)
        self.assertEqual(catalog.load_errors, ())
        self.assertEqual(len(catalog.policies), 4)
        self.assertEqual(len(catalog.system_policies), 4)
        self.assertEqual(catalog.custom_policies, ())
        self.assertEqual(
            tuple(doc.policy_id for doc in catalog.policies),
            CANONICAL_SYSTEM_IDS,
        )

        for spec in SYSTEM_POLICY_SPECS:
            doc = catalog.get(spec.policy_id)
            self.assertIsNotNone(doc)
            assert doc is not None
            self.assertFalse(doc.is_custom)
            self.assertFalse(doc.is_modified_from_default)
            self.assertFalse(catalog.is_overridden(spec.policy_id))
            self.assertEqual(doc.source_path, SEED_POLICIES_DIR / f"{spec.policy_id}.md")

    def test_parity_with_learned_rules(self) -> None:
        catalog = PolicyCatalog.from_dir(SEED_POLICIES_DIR)
        cfg = catalog.learned_guardrails

        self.assertEqual(cfg.min_pattern_len, learned_rules.DEFAULT_LEARN_MIN_PATTERN_LEN)
        self.assertEqual(cfg.max_pattern_len, learned_rules.DEFAULT_LEARN_MAX_PATTERN_LEN)
        self.assertEqual(cfg.max_regex_len, learned_rules.DEFAULT_LEARN_MAX_REGEX_LEN)

        personal_samples = [
            "帮我查一下借书记录",
            "我的学号是2023001",
            "一卡通丢失怎么挂失",
            "昨天刚还的书怎么还有",
            "开放时间是什么时候",
            "图书馆WiFi怎么连",
        ]
        for text in personal_samples:
            self.assertEqual(
                cfg.matches_personal_case(text),
                learned_rules._PERSONAL_CASE_RE.search(text) is not None,
                text,
            )

        safety_samples = [
            "二楼着火了快来人",
            "卫生间爆管漏水了",
            "有人在阅览室晕倒了",
            "被反锁在自习室出不去",
            "请问几点闭馆",
        ]
        for text in safety_samples:
            self.assertEqual(
                cfg.matches_hard_safety_block(text),
                learned_rules._HARD_SAFETY_BLOCK_RE.search(text) is not None,
                text,
            )

        incident_samples = [
            "门禁一直报错进不去",
            "有人占座好久不回来",
            "我要投诉空调坏了",
            "借阅机扣钱了",
            "如何预约研讨室",
        ]
        for text in incident_samples:
            self.assertEqual(
                cfg.matches_incident_or_error_block(text),
                learned_rules._INCIDENT_OR_ERROR_BLOCK_RE.search(text) is not None,
                text,
            )

    def test_parity_with_preset_workflow_and_eval_export(self) -> None:
        catalog = PolicyCatalog.from_dir(SEED_POLICIES_DIR)
        cfg = catalog.preset_and_redaction_guardrails

        self.assertEqual(cfg.one_off_phrases, preset_workflow._ONE_OFF_PHRASES)

        email_samples = [
            "o_refslib@stu.edu.cn",
            "O_LIB@STU.EDU.CN",
            "lib@stu.edu.cn",
            "library@stu.edu.cn",
            "refslib@stu.edu.cn",
            "stunic@stu.edu.cn",
            "help@lib.stu.edu.cn",
            "o_circ@stu.edu.cn",
            "student@stu.edu.cn",
            "personal@gmail.com",
            "not-an-email",
            "",
        ]
        for email in email_samples:
            self.assertEqual(
                cfg.is_official_email(email),
                preset_workflow._is_official_library_email(email),
                email,
            )

        token_samples = [
            "请访问 https://www.lib.stu.edu.cn/ 或致电 0754-8650 3247（内线 86503247），邮箱 o_refslib@stu.edu.cn。",
            "联系我 13800138000 或 student@stu.edu.cn，或办公室 0754-86502021。",
            "参考网址 https://opac.lib.stu.edu.cn/book?id=123 与咨询邮箱 o_custom@stu.edu.cn 和 staff@lib.stu.edu.cn。",
        ]
        for sample in token_samples:
            self.assertEqual(
                cfg.strip_allowed_public_tokens(sample),
                preset_workflow._strip_allowed_public_tokens(sample),
                sample,
            )

        eval_phone_samples = [
            "0754-86502958",
            "0754-8650 2958",
            "0754―86502021",
            "8650-3247",
            "86502999",
            "13886502958",
            "138-86502958",
            "房间138 86502958",
        ]
        for sample in eval_phone_samples:
            expected_matches = [m.group(0) for m in eval_export._LIB_PHONE_RE.finditer(sample)]
            actual_matches = [
                m.group(0)
                for rx in cfg.eval_preserve_phone_regexes
                for m in rx.finditer(sample)
            ]
            self.assertEqual(actual_matches, expected_matches, sample)

        # Optional `eval_preserve_phone_patterns` falls back to `official_phone_patterns` when omitted.
        without_eval_phones = render_policy_markdown(
            policy_id="preset_and_redaction_guardrails",
            title="预设与脱敏护栏",
            config={
                "official_phone_patterns": [r"(?<!\d)8650\d{4}(?!\d)"],
                "official_emails": ["lib@stu.edu.cn"],
                "official_email_domains": ["lib.stu.edu.cn"],
                "official_email_domain_prefixes": ["o_@stu.edu.cn"],
                "one_off_phrases": ["已帮您"],
            },
        )
        # Strip `eval_preserve_phone_patterns` line block that render_policy_markdown includes from spec
        stripped_md = re.sub(
            r"eval_preserve_phone_patterns:\n(?:  - .*\n)+",
            "",
            without_eval_phones,
        )
        val = validate_policy_markdown(stripped_md, allow_overwrite=True)
        self.assertTrue(val.ok, val.errors)
        self.assertEqual(
            val.config["eval_preserve_phone_patterns"],
            [r"(?<!\d)8650\d{4}(?!\d)"],
        )

    def test_missing_required_policy_lists_keep_builtin_guardrails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdir = _copy_seed_dir(Path(tmp))
            for policy_id, config in (
                ("learned_guardrails", "max_regex_len: 99\n"),
                ("preset_and_redaction_guardrails", 'official_emails:\n  - "custom@example.org"\n'),
            ):
                raw = f'---\nid: {policy_id}\ntitle: "策略"\n{config}---\n'
                ok, validation, _ = save_policy_markdown(pdir, raw, allow_overwrite=True)
                self.assertTrue(ok, validation.errors)

            catalog = PolicyCatalog.from_dir(pdir)
            self.assertEqual(catalog.load_errors, ())
            learned = catalog.learned_guardrails
            self.assertEqual(learned.max_regex_len, 99)
            self.assertTrue(learned.matches_personal_case("帮我查一下借书记录"))
            self.assertTrue(learned.matches_hard_safety_block("阅览室有人晕倒了"))
            self.assertTrue(learned.matches_incident_or_error_block("门禁报错了"))
            self.assertTrue(
                catalog.preset_and_redaction_guardrails.is_official_email("custom@example.org")
            )
            reasons = preset_workflow.preset_pii_and_oneoff_guardrails(
                title="借阅说明",
                aliases=(),
                applicability="图书借阅",
                body="已帮您处理借阅记录。",
                policy_catalog=catalog,
            )
            self.assertTrue(any("已帮您" in reason for reason in reasons), reasons)

    def test_required_policy_lists_reject_explicit_empty_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdir = _copy_seed_dir(Path(tmp))
            for policy_id, fields in (
                ("learned_guardrails", (
                    "personal_case_patterns",
                    "hard_safety_block_patterns",
                    "incident_or_error_block_patterns",
                )),
                ("preset_and_redaction_guardrails", ("one_off_phrases",)),
            ):
                path = pdir / f"{policy_id}.md"
                original = path.read_text(encoding="utf-8")
                for field in fields:
                    for value in (" []", " null", "", ' ""', ' " "', '\n  - ""', '\n  - " "'):
                        with self.subTest(field=field, value=value):
                            raw = f'---\nid: {policy_id}\ntitle: "策略"\n{field}:{value}\n---\n'
                            ok, validation, written = save_policy_markdown(
                                pdir, raw, allow_overwrite=True
                            )
                            self.assertFalse(ok)
                            self.assertIsNone(written)
                            self.assertTrue(
                                any(field in error for error in validation.errors),
                                validation.errors,
                            )
                            self.assertEqual(path.read_text(encoding="utf-8"), original)

            path = pdir / "preset_and_redaction_guardrails.md"
            path.write_text(
                '---\nid: preset_and_redaction_guardrails\ntitle: "策略"\none_off_phrases: []\n---\n',
                encoding="utf-8",
            )
            catalog = PolicyCatalog.from_dir(pdir)
            self.assertEqual([error.filename for error in catalog.load_errors], [path.name])
            self.assertIn("one_off_phrases", catalog.load_errors[0].error)
            self.assertIn("已帮您", catalog.preset_and_redaction_guardrails.one_off_phrases)

    def test_optional_policy_lists_accept_explicit_empty_lists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdir = _copy_seed_dir(Path(tmp))
            raw = render_policy_markdown(
                policy_id="preset_and_redaction_guardrails",
                title="预设与脱敏护栏",
                config={
                    "eval_preserve_phone_patterns": [],
                    "official_emails": [],
                    "one_off_phrases": ["为您特办"],
                },
            )
            ok, validation, _ = save_policy_markdown(pdir, raw, allow_overwrite=True)
            self.assertTrue(ok, validation.errors)
            catalog = PolicyCatalog.from_dir(pdir)
            self.assertEqual(catalog.load_errors, ())
            cfg = catalog.preset_and_redaction_guardrails
            self.assertEqual(cfg.eval_preserve_phone_regexes, ())
            self.assertFalse(cfg.is_official_email("lib@stu.edu.cn"))
            self.assertEqual(cfg.one_off_phrases, ("为您特办",))

    def test_parity_with_obsidian_cleaner_and_articles(self) -> None:
        catalog = PolicyCatalog.from_dir(SEED_POLICIES_DIR)
        cfg = catalog.article_cleaning_rules

        chrome_samples = [
            "Read more",
            "read more.",
            "READ MORE",
            "阅读原文",
            "点击阅读原文，即刻开启选书之旅～",
            '点击“阅读原文”查看详情',
            "汕头大学图书馆宗旨",
            "阅读原文说明如下",
            "正文第一段。",
        ]
        for line in chrome_samples:
            expected = any(p.match(line) is not None for p in obsidian_cleaner._CLIPPER_CHROME_PATTERNS)
            self.assertEqual(cfg.is_chrome_line(line), expected, line)

        self.assertEqual(cfg.unambiguous_credit_roles, obsidian_cleaner._UNAMBIGUOUS_CREDIT_ROLES)
        self.assertEqual(len(cfg.unambiguous_credit_roles), 15)

        filler_samples = [
            "超简单！",
            "很简单~",
            "限时福利！！",
            "免费参加",
            "工作日 8:00-22:00",
            "每人限续2次",
        ]
        for text in filler_samples:
            expected = obsidian_cleaner._CASUAL_PAREN_FILLER_RE.match(text) is not None
            self.assertEqual(cfg.is_casual_paren_filler(text), expected, text)

        self.assertEqual(cfg.plain_list_headings, obsidian_cleaner._PLAIN_LIST_HEADINGS)
        self.assertEqual(len(cfg.plain_list_headings), 8)
        self.assertEqual(cfg.excluded_pseudo_headings, frozenset({"图书馆", "汕头大学图书馆"}))
        self.assertFalse(articles._is_promotable_pseudo_heading("图书馆", global_bold=False))
        self.assertFalse(articles._is_promotable_pseudo_heading("汕头大学图书馆", global_bold=False))

    def test_parity_with_site_branding_and_safe_citation_formatting(self) -> None:
        catalog = PolicyCatalog.from_dir(SEED_POLICIES_DIR)
        branding = catalog.site_branding

        self.assertEqual(branding.site_name, "图书馆智能客服")
        self.assertEqual(branding.organization_name, "汕头大学图书馆")
        self.assertEqual(branding.footer_brand, "汕头大学图书馆智能客服")
        self.assertEqual(branding.login_title, "图书馆智能客服 · 登录工作台")
        self.assertEqual(branding.default_source_url, "https://www.lib.stu.edu.cn/")

        _, expected_with_sec = knowledge.format_grounded_answer(
            answer="A" * (knowledge.DEFAULT_LONG_ANSWER_CHARS + 10),
            short_conclusion="简短结论。",
            source_url="https://www.lib.stu.edu.cn/guide",
            section_title="借阅规则",
        )
        self.assertTrue(expected_with_sec)
        self.assertEqual(
            branding.format_long_citation("https://www.lib.stu.edu.cn/guide", "借阅规则"),
            "具体请参考 https://www.lib.stu.edu.cn/guide 下的「借阅规则」节。",
        )
        self.assertEqual(
            branding.format_long_citation("https://www.lib.stu.edu.cn/guide", ""),
            "具体请参考 https://www.lib.stu.edu.cn/guide 。",
        )
        self.assertEqual(branding.format_long_citation("", "借阅规则"), "")

        # Safe token replacement must not interpret format strings or double-replace tokens.
        weird_url = "https://www.lib.stu.edu.cn/{section_title}/{0}"
        weird_section = "规则{source_url}{__class__}"
        rendered = branding.format_long_citation(weird_url, weird_section)
        self.assertEqual(
            rendered,
            f"具体请参考 {weird_url} 下的「{weird_section}」节。",
        )

    def test_validation_rejects_redos_bounds_placeholders_and_disabled_system(self) -> None:
        # 1. ReDoS & invalid regex rejected in system and custom policies
        for bad_regex in ("(a+)+", ".*foo", "[unclosed"):
            with self.subTest(bad_regex=bad_regex):
                md_learned = render_policy_markdown(
                    policy_id="learned_guardrails",
                    title="自学习规则护栏",
                    config={"personal_case_patterns": [bad_regex]},
                )
                val1 = validate_policy_markdown(md_learned, allow_overwrite=True)
                self.assertFalse(val1.ok)

                md_preset = render_policy_markdown(
                    policy_id="preset_and_redaction_guardrails",
                    title="预设与脱敏护栏",
                    config={"official_phone_patterns": [bad_regex]},
                )
                val2 = validate_policy_markdown(md_preset, allow_overwrite=True)
                self.assertFalse(val2.ok)

                md_article = render_policy_markdown(
                    policy_id="article_cleaning_rules",
                    title="推文清洗与标题提升规则",
                    config={"chrome_patterns": [bad_regex]},
                )
                val3 = validate_policy_markdown(md_article, allow_overwrite=True)
                self.assertFalse(val3.ok)

                md_custom = render_policy_markdown(
                    policy_id="custom_regex_policy",
                    title="自定义正则策略",
                    config={"custom_patterns": [bad_regex]},
                )
                val4 = validate_policy_markdown(md_custom, allow_overwrite=True)
                self.assertFalse(val4.ok)

        # 2. Invalid learned_guardrails numeric bounds rejected
        for bad_cfg in (
            {"min_pattern_len": 0, "max_pattern_len": 18, "max_regex_len": 120},
            {"min_pattern_len": 21, "max_pattern_len": 30, "max_regex_len": 120},
            {"min_pattern_len": 10, "max_pattern_len": 5, "max_regex_len": 120},
            {"min_pattern_len": 2, "max_pattern_len": 201, "max_regex_len": 120},
            {"min_pattern_len": 2, "max_pattern_len": 18, "max_regex_len": 9},
            {"min_pattern_len": 2, "max_pattern_len": 18, "max_regex_len": 2001},
            {"min_pattern_len": True, "max_pattern_len": 18, "max_regex_len": 120},
        ):
            md = render_policy_markdown(
                policy_id="learned_guardrails",
                title="自学习规则护栏",
                config=bad_cfg,
            )
            val = validate_policy_markdown(md, allow_overwrite=True)
            self.assertFalse(val.ok, bad_cfg)

        # 3. site_branding missing placeholders or bad URL rejected
        val_no_section = validate_policy_markdown(
            render_policy_markdown(
                policy_id="site_branding",
                title="站点品牌与引用模板",
                config={"long_citation_with_section": "请参考 {source_url}。"},
            ),
            allow_overwrite=True,
        )
        self.assertFalse(val_no_section.ok)

        val_no_url = validate_policy_markdown(
            render_policy_markdown(
                policy_id="site_branding",
                title="站点品牌与引用模板",
                config={"long_citation_url_only": "请参考官网。"},
            ),
            allow_overwrite=True,
        )
        self.assertFalse(val_no_url.ok)

        val_bad_url = validate_policy_markdown(
            render_policy_markdown(
                policy_id="site_branding",
                title="站点品牌与引用模板",
                config={"default_source_url": "javascript:alert(1)"},
            ),
            allow_overwrite=True,
        )
        self.assertFalse(val_bad_url.ok)

        # 4. Disabling required system policy rejected
        val_disabled = validate_policy_markdown(
            render_policy_markdown(
                policy_id="site_branding",
                title="站点品牌与引用模板",
                enabled=False,
            ),
            allow_overwrite=True,
        )
        self.assertFalse(val_disabled.ok)

        # 5. Oversized file rejected
        oversized = render_policy_markdown(
            policy_id="custom_big",
            title="超大策略",
            notes="x" * (MAX_POLICY_FILE_BYTES + 100),
        )
        self.assertFalse(validate_policy_markdown(oversized).ok)

    def test_corrupt_or_missing_required_policy_falls_back_with_load_errors(self) -> None:
        self.assertEqual(PolicyCatalog.from_dir(None).load_errors, ())
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(PolicyCatalog.from_dir(root / "nonexistent").load_errors, ())

            file_not_dir = root / "not_a_dir.md"
            file_not_dir.write_text("hi", encoding="utf-8")
            bad_dir_cat = PolicyCatalog.from_dir(file_not_dir)
            self.assertEqual(len(bad_dir_cat.load_errors), 1)
            self.assertEqual(len(bad_dir_cat.system_policies), 4)

            pdir = _copy_seed_dir(root)
            # Remove one required file and corrupt another
            (pdir / "site_branding.md").unlink()
            (pdir / "learned_guardrails.md").write_text("---\nbad_yaml: [unclosed\n---\n", encoding="utf-8")

            cat = PolicyCatalog.from_dir(pdir)
            error_files = {err.filename for err in cat.load_errors}
            self.assertEqual(error_files, {"site_branding.md", "learned_guardrails.md"})
            # Built-in defaults remain operational
            self.assertEqual(cat.site_branding.site_name, "图书馆智能客服")
            self.assertEqual(cat.learned_guardrails.min_pattern_len, 2)
            # Healthy files still loaded from disk
            self.assertIsNotNone(cat.get("article_cleaning_rules").source_path)

    def test_custom_policy_crud_system_delete_protection_reset_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdir = _copy_seed_dir(Path(tmp))

            custom_md = (
                "---\n"
                'id: "semester_notice_policy"\n'
                'title: "学期服务策略"\n'
                'slot: "custom"\n'
                "required: false\n"
                "enabled: true\n"
                'description: "自定义扩展策略"\n'
                'owner: "reader_service"\n'
                "patterns:\n"
                '  - "^学期开放.*$"\n'
                "---\n\n"
                "## 说明\n\n学期初执行特殊开放策略。\n"
            )
            #Wait: `^学期开放.*$` has `.*`! Let's ensure our test uses `[^\n]*` for valid and tests `.*` rejection.
            valid_custom_md = custom_md.replace(".*$", r"[^\\n]*$")

            ok, val, path = save_policy_markdown(pdir, valid_custom_md, allow_overwrite=False)
            self.assertTrue(ok, val.errors)
            self.assertIsNotNone(path)
            assert path is not None
            self.assertEqual(path, pdir / "semester_notice_policy.md")
            self.assertEqual(val.slot, "custom")
            self.assertFalse(val.required)

            # Duplicate without allow_overwrite rejected
            dup_ok, _, dup_path = save_policy_markdown(pdir, valid_custom_md, allow_overwrite=False)
            self.assertFalse(dup_ok)
            self.assertIsNone(dup_path)

            # Custom policy cannot claim a reserved system slot
            bad_slot_md = render_policy_markdown(
                policy_id="hijack_slot",
                title="越权槽位",
                slot="site_branding",
                config={"note": "x"},
            )
            self.assertFalse(validate_policy_markdown(bad_slot_md).ok)

            cat = PolicyCatalog.from_dir(pdir)
            self.assertEqual(cat.load_errors, ())
            self.assertEqual(len(cat.policies), 5)
            self.assertEqual(len(cat.custom_policies), 1)
            custom_doc = cat.get("semester_notice_policy")
            self.assertIsNotNone(custom_doc)
            assert custom_doc is not None
            self.assertTrue(custom_doc.is_custom)
            self.assertEqual(custom_doc.config["owner"], "reader_service")

            # System delete protection
            for sys_id in REQUIRED_SYSTEM_POLICY_IDS:
                deleted, reason = delete_policy_file(pdir, sys_id)
                self.assertFalse(deleted)
                self.assertEqual(reason, "system_policy_protected")

            # Custom delete succeeds
            deleted, reason = delete_policy_file(pdir, "semester_notice_policy")
            self.assertTrue(deleted)
            self.assertEqual(reason, "deleted")

            # Modify system policy -> is_modified_from_default True -> reset restores default
            write_policy_file(
                pdir,
                policy_id="site_branding",
                title="站点品牌与引用模板",
                config={
                    "site_name": "新馆客服",
                    "organization_name": "汕头大学图书馆",
                    "footer_brand": "新馆页脚",
                    "login_title": "新馆登录",
                    "default_source_url": "https://www.lib.stu.edu.cn/",
                    "long_citation_with_section": "详见 {source_url}「{section_title}」。",
                    "long_citation_url_only": "详见 {source_url}。",
                },
            )
            mod_cat = PolicyCatalog.from_dir(pdir)
            self.assertTrue(mod_cat.is_overridden("site_branding"))
            self.assertEqual(mod_cat.site_branding.site_name, "新馆客服")

            reset_system_policy_to_default(pdir, "site_branding")
            reset_cat = PolicyCatalog.from_dir(pdir)
            self.assertFalse(reset_cat.is_overridden("site_branding"))
            self.assertEqual(reset_cat.site_branding.site_name, "图书馆智能客服")

            # Atomic rollback test when post-write verification fails
            original_raw = (pdir / "site_branding.md").read_text(encoding="utf-8")
            snap = snapshot_policy_files(pdir, "site_branding")
            self.assertIn(pdir / "site_branding.md", snap)

            real_validate = policies_mod.validate_policy_markdown
            call_count = 0

            def _fail_second_validate(*args, **kwargs):
                nonlocal call_count
                call_count += 1
                if call_count == 2:
                    raise RuntimeError("simulated disk verification failure")
                return real_validate(*args, **kwargs)

            with patch.object(policies_mod, "validate_policy_markdown", side_effect=_fail_second_validate):
                with self.assertRaises(RuntimeError):
                    write_policy_file(
                        pdir,
                        policy_id="site_branding",
                        title="站点品牌与引用模板",
                        config={
                            "site_name": "不应落盘",
                            "organization_name": "汕头大学图书馆",
                            "footer_brand": "汕头大学图书馆智能客服",
                            "login_title": "图书馆智能客服 · 登录工作台",
                            "default_source_url": "https://www.lib.stu.edu.cn/",
                            "long_citation_with_section": "具体请参考 {source_url} 下的「{section_title}」节。",
                            "long_citation_url_only": "具体请参考 {source_url} 。",
                        },
                    )

            self.assertEqual((pdir / "site_branding.md").read_text(encoding="utf-8"), original_raw)

            # Direct restore_policy_files helper smoke test
            (pdir / "site_branding.md").write_text("corrupted", encoding="utf-8")
            restore_policy_files(pdir, "site_branding", snap)
            self.assertEqual((pdir / "site_branding.md").read_text(encoding="utf-8"), original_raw)


if __name__ == "__main__":
    unittest.main()
