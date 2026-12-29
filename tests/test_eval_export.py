"""Unit tests for Step 6 M3 read-only redacted evaluation candidate exporter."""

from __future__ import annotations

import unittest
from support_backend.eval_export import redact_eval_text

class RedactEvalTextTests(unittest.TestCase):
    def test_scrubs_all_pii_and_preserves_stu_library_phones(self) -> None:
        raw = (
            "你好，我的学号202310123456，手机号13812345678，邮箱202310123456@stu.edu.cn，"
            "openid是oUpF8uMuAJO_M2pxb1Q9zNjWeS6o，请问打0754-86502958或86502999可以咨询吗？"
        )
        redacted, tags = redact_eval_text(raw)

        self.assertNotIn("202310123456", redacted)
        self.assertNotIn("13812345678", redacted)
        self.assertNotIn("202310123456@stu.edu.cn", redacted)
        self.assertNotIn("oUpF8uMuAJO_M2pxb1Q9zNjWeS6o", redacted)
        self.assertIn("[REDACTED_ID]", redacted)
        self.assertIn("[REDACTED_PHONE]", redacted)
        self.assertIn("[REDACTED_EMAIL]", redacted)
        self.assertIn("[REDACTED_OPENID]", redacted)
        self.assertIn("0754-86502958", redacted)
        self.assertIn("86502999", redacted)
        self.assertEqual(tags, ("email", "long_id", "mobile_phone", "openid"))

    def test_preserves_library_phone_variants_and_short_numbers(self) -> None:
        raw = (
            "桑浦山0754-8650 2958，办公室0754―86502021，咨询台8650-3247，"
            "内线882958，3楼借书7天，2026年规定。"
        )
        redacted, tags = redact_eval_text(raw)
        self.assertEqual(redacted, raw)
        self.assertEqual(tags, ())

    def test_mobile_containing_8650_suffix_still_redacted_as_mobile(self) -> None:
        redacted, tags = redact_eval_text("请联系我13886502958")
        self.assertEqual(redacted, "请联系我[REDACTED_PHONE]")
        self.assertEqual(tags, ("mobile_phone",))

    def test_hyphen_and_space_separated_mobiles_redacted_while_preserving_landlines(self) -> None:
        for sample in (
            "电话138-1234-5678",
            "电话138 1234 5678",
            "电话138-86502958",
            "电话138 8650 2958",
        ):
            with self.subTest(sample=sample):
                redacted, tags = redact_eval_text(sample)
                self.assertEqual(redacted, "电话[REDACTED_PHONE]")
                self.assertEqual(tags, ("mobile_phone",))

        mixed = "我的手机138-86502958，想咨询0754-86502958和8650-3247"
        redacted_mixed, tags_mixed = redact_eval_text(mixed)
        self.assertEqual(
            redacted_mixed,
            "我的手机[REDACTED_PHONE]，想咨询0754-86502958和8650-3247",
        )
        self.assertEqual(tags_mixed, ("mobile_phone",))

        # Non-mobile patterns (mixed separators / room + landline / count + year range) are preserved
        for benign in (
            "房间138 86502958",
            "150 2024-2025学年借阅统计",
        ):
            with self.subTest(benign=benign):
                out_text, out_tags = redact_eval_text(benign)
                self.assertEqual(out_text, benign)
                self.assertEqual(out_tags, ())

    def test_chinese_id_with_trailing_x_and_empty_input(self) -> None:
        redacted, tags = redact_eval_text("身份证44050120000101123X办证")
        self.assertEqual(redacted, "身份证[REDACTED_ID]办证")
        self.assertEqual(tags, ("long_id",))
        self.assertEqual(redact_eval_text(""), ("", ()))

if __name__ == "__main__":
    from test_eval_export_candidate_formats_and_filters import ExportEvalCandidatesTests as _ExportEvalCandidatesTests
    from test_eval_export_snapshot_and_cli import ExportEvalCandidatesTestsSnapshotAndCli as _ExportEvalCandidatesTestsSnapshotAndCli
    unittest.main()
