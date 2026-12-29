from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from support_backend.articles import (
    ArticleArchiveStore,
    clean_wechat_html_to_markdown,
    normalize_wechat_article_items,
)
from support_backend.assets_migration import migrate_runtime_assets
from support_backend.db import SupportStore
from support_backend.eval_export import export_eval_candidates, redact_eval_text
from support_backend.knowledge import format_grounded_answer
from support_backend.learned_rules import validate_exact_candidate
from support_backend.obsidian_cleaner import clean_obsidian_clipper_markdown
from support_backend.policies import PolicyCatalog, write_policy_file
from support_backend.preset_workflow import deterministic_preset_guardrails
from support_backend.presets import PresetCatalog

if __package__:
    from tests._runtime_prompts_policies_fixtures import (
        _SEED_ASSETS_DIR,
    )
else:
    from _runtime_prompts_policies_fixtures import (
        _SEED_ASSETS_DIR,
    )

class PoliciesRuntimeWiringTests(unittest.IsolatedAsyncioTestCase):
    """Verify all 4 required system policy slots affect runtime modules and hot-reload."""

    async def test_learned_guardrails_preset_redaction_and_eval_export(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            policies_dir = root / "policies"
            migrate_runtime_assets(
                runtime_root=root,
                seed_assets_dir=_SEED_ASSETS_DIR,
                categories=("policies",),
            )

            # 1) Customize learned_guardrails: raise min_pattern_len=4 and add custom block token
            write_policy_file(
                policies_dir,
                policy_id="learned_guardrails",
                title="定制自学习护栏",
                config={
                    "min_pattern_len": 4,
                    "max_pattern_len": 12,
                    "max_regex_len": 100,
                    "personal_case_patterns": [r"秘密暗号"],
                    "hard_safety_block_patterns": [r"紧急代号"],
                    "incident_or_error_block_patterns": [r"故障代号"],
                },
            )

            # 2) Customize preset_and_redaction_guardrails: custom phone, email, one_off_phrases, eval phone
            write_policy_file(
                policies_dir,
                policy_id="preset_and_redaction_guardrails",
                title="定制预设与脱敏护栏",
                config={
                    "official_phone_patterns": [r"(?<!\d)9999-\d{4}(?!\d)"],
                    "eval_preserve_phone_patterns": [r"(?<!\d)9999-\d{4}(?!\d)"],
                    "official_emails": ["help@customlib.edu"],
                    "official_email_domains": ["dept.customlib.edu"],
                    "official_email_domain_prefixes": ["svc_@customlib.edu"],
                    "one_off_phrases": ["独家特办"],
                },
            )

            policy_cat = PolicyCatalog.from_dir(policies_dir)

            # Learned guardrails verification
            ok_short, r_short, _ = validate_exact_candidate(
                "开馆",
                target_kind="preset",
                target_id="preset_hours",
                policy_catalog=policy_cat,
            )
            self.assertFalse(ok_short)
            self.assertEqual(r_short, "too_short")

            ok_pers, r_pers, _ = validate_exact_candidate(
                "查看秘密暗号",
                target_kind="preset",
                target_id="preset_hours",
                policy_catalog=policy_cat,
            )
            self.assertFalse(ok_pers)
            self.assertEqual(r_pers, "personal_or_case_specific")

            ok_safe, r_safe, _ = validate_exact_candidate(
                "触发紧急代号",
                target_kind="preset",
                target_id="preset_hours",
                policy_catalog=policy_cat,
            )
            self.assertFalse(ok_safe)
            self.assertEqual(r_safe, "safety_keyword_blocked")

            # Preset redaction guardrails verification
            reasons_ok = deterministic_preset_guardrails(
                mode="create",
                target_preset_id="",
                preset_id="preset_custom_contact",
                title="联系馆方",
                aliases=("联系服务台",),
                applicability="适用于读者咨询公开联系方式的场景",
                body="请拨打 9999-1234 或发邮件至 help@customlib.edu 。",
                catalog=PresetCatalog(()),
                policy_catalog=policy_cat,
            )
            self.assertEqual(reasons_ok, [])

            reasons_bad = deterministic_preset_guardrails(
                mode="create",
                target_preset_id="",
                preset_id="preset_custom_bad",
                title="联系馆方",
                aliases=("联系服务台",),
                applicability="适用于读者咨询公开联系方式的场景",
                body="独家特办：请发邮件至 private@other.com 或拨打 0754-86503247。",
                catalog=PresetCatalog(()),
                policy_catalog=policy_cat,
            )
            joined_reasons = " ".join(reasons_bad)
            self.assertIn("电子邮箱", joined_reasons)
            self.assertIn("独家特办", joined_reasons)
            # 0754-86503247 was NOT in custom official_phone_patterns so 8 digits got flagged too
            self.assertIn("8-18 位连续数字", joined_reasons)

            # Eval export phone preservation override
            redacted, tags = redact_eval_text(
                "服务电话 9999-5678，学号 2026123456，旧电话 0754-86503247",
                policy_catalog=policy_cat,
            )
            self.assertIn("9999-5678", redacted)
            self.assertNotIn("2026123456", redacted)
            self.assertIn("[REDACTED_ID]", redacted)
            self.assertEqual(tags, ("long_id",))

            db_path = root / "eval_export.db"
            store = SupportStore(db_path)
            try:
                store.create_staff_case(
                    account_id="gh_lib",
                    reader_id="r_exp",
                    summary="咨询",
                    latest_message="电话 9999-5678 学号 2026123456",
                )
            finally:
                store.close()
            out_jsonl = root / "candidates.jsonl"
            exp_summary = export_eval_candidates(
                db_path=db_path,
                out_path=out_jsonl,
                policy_catalog=policy_cat,
            )
            self.assertEqual(exp_summary["exported_count"], 1)
            exported_q = json.loads(out_jsonl.read_text(encoding="utf-8").strip())["question"]
            self.assertIn("9999-5678", exported_q)
            self.assertIn("[REDACTED_ID]", exported_q)

    def test_article_cleaning_rules_and_site_branding_citation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            policies_dir = root / "policies"
            migrate_runtime_assets(
                runtime_root=root,
                seed_assets_dir=_SEED_ASSETS_DIR,
                categories=("policies",),
            )

            write_policy_file(
                policies_dir,
                policy_id="article_cleaning_rules",
                title="定制文章清洗规则",
                config={
                    "chrome_patterns": [r"^CUSTOM_CHROME_LINE$"],
                    "unambiguous_credit_roles": ["特邀编辑"],
                    "casual_paren_fillers": ["定制口语后缀"],
                    "plain_list_headings": ["定制列表标题"],
                    "excluded_pseudo_headings": ["排除伪标题"],
                },
            )
            write_policy_file(
                policies_dir,
                policy_id="site_branding",
                title="定制站点品牌",
                config={
                    "site_name": "定制图书馆客服",
                    "organization_name": "定制机构",
                    "footer_brand": "定制页脚",
                    "login_title": "定制登录",
                    "default_source_url": "https://custom.lib.edu/",
                    "long_citation_with_section": "详情见 {source_url} [{section_title}]。",
                    "long_citation_url_only": "详情见 {source_url}。",
                },
            )
            policy_cat = PolicyCatalog.from_dir(policies_dir)

            # Obsidian cleaner with custom PolicyCatalog
            raw_obs = (
                "---\n"
                "title: 测试推文\n"
                "source: https://mp.weixin.qq.com/s/test123\n"
                "---\n"
                "CUSTOM_CHROME_LINE\n\n"
                "**排除伪标题**\n\n"
                "**定制标题** （定制口语后缀！）\n\n"
                "正文段落内容。\n\n"
                "定制列表标题\n"
                "- 第一条清单\n\n"
                "特邀编辑：张三\n"
            )
            cleaned_obs = clean_obsidian_clipper_markdown(raw_obs, policy_catalog=policy_cat)
            self.assertNotIn("CUSTOM_CHROME_LINE", cleaned_obs.body_markdown)
            self.assertNotIn("特邀编辑", cleaned_obs.body_markdown)
            self.assertIn("## 定制标题", cleaned_obs.body_markdown)
            self.assertIn("## 定制列表标题", cleaned_obs.body_markdown)
            self.assertNotIn("## 排除伪标题", cleaned_obs.body_markdown)

            # WeChat HTML cleaner & ArticleArchiveStore with policy_catalog_getter
            raw_html = (
                "<p>CUSTOM_CHROME_LINE</p>"
                "<p><strong>排除伪标题</strong></p>"
                "<p><strong>可提升标题</strong></p>"
                "<p>这里是详细活动说明正文。</p>"
            )
            cleaned_html_md = clean_wechat_html_to_markdown(raw_html, policy_catalog=policy_cat)
            self.assertNotIn("CUSTOM_CHROME_LINE", cleaned_html_md)
            self.assertNotIn("## 排除伪标题", cleaned_html_md)
            self.assertIn("## 可提升标题", cleaned_html_md)

            archive_dir = root / "articles"
            store = ArticleArchiveStore(archive_dir, policy_catalog_getter=lambda: policy_cat)
            records = normalize_wechat_article_items({
                "articles": [
                    {
                        "article_id": "art1",
                        "title": "活动通知",
                        "content": raw_html,
                        "url": "https://mp.weixin.qq.com/s/art1",
                        "update_timestamp": 1700000000,
                    }
                ]
            })
            ingest_res = store.ingest_articles(records)
            self.assertEqual(ingest_res.created, 1)
            stored_md = next(archive_dir.glob("*.md")).read_text(encoding="utf-8")
            self.assertNotIn("CUSTOM_CHROME_LINE", stored_md)
            self.assertIn("## 可提升标题", stored_md)

            # Site branding long citation override in format_grounded_answer
            formatted, is_long = format_grounded_answer(
                answer="A" * 50,
                short_conclusion="简短结论。",
                source_url="https://custom.lib.edu/doc",
                section_title="借阅须知",
                long_threshold=10,
                site_branding=policy_cat.site_branding,
            )
            self.assertTrue(is_long)
            self.assertEqual(
                formatted,
                "简短结论。\n\n详情见 https://custom.lib.edu/doc [借阅须知]。",
            )

if __name__ == "__main__":
    unittest.main()
