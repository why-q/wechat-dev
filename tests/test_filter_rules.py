"""Tests for dynamic Markdown filter rules engine, 8 seed files, 100% parity, ReDoS safety, and CRUD."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from support_backend import filter_rules
from support_backend.filter_rules import (
    MAX_FILTER_FILE_BYTES,
    MAX_FILTER_PATTERN_LEN,
    VALID_FILTER_CATEGORIES,
    FilterRuleCatalog,
    delete_filter_rule_file,
    render_filter_rule_markdown,
    reset_filter_rule_to_default,
    save_filter_rule_markdown,
    test_filter_message,
    toggle_filter_rule_enabled,
    validate_filter_regex,
    validate_filter_rule_markdown,
)
from support_backend.filters import (
    _GREETING_EXACT_TOKENS,
    _INVALID_EXACT_TOKENS,
    _READER_ACK_CLOSE_RE,
    classify_message,
    default_same_case_matcher,
    is_reader_closing_ack,
    is_wechat_unsupported_placeholder,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SEED_FILTERS_DIR = REPO_ROOT / "data" / "seed-assets" / "filters"
V1_EVAL_CASES_PATH = REPO_ROOT / "data" / "seed-assets" / "eval" / "cases.jsonl"

EXPECTED_SEED_IDS = (
    "wechat_placeholder",
    "greeting",
    "invalid",
    "closing_ack",
    "emergency_safety",
    "emergency_trapped",
    "feedback",
    "same_case_fallback",
)


class SeedFilesAndParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.seeded_catalog = FilterRuleCatalog.from_dir(SEED_FILTERS_DIR)
        cls.default_catalog = FilterRuleCatalog.default()

    def test_seed_files_load_cleanly_and_all_regexes_pass_safety_check(self) -> None:
        self.assertEqual(self.seeded_catalog.load_errors, ())
        self.assertEqual(len(self.seeded_catalog.rules), 8)
        self.assertEqual(
            tuple(doc.rule_id for doc in self.seeded_catalog.rules),
            EXPECTED_SEED_IDS,
        )
        self.assertEqual(self.seeded_catalog.greeting_exact_tokens, _GREETING_EXACT_TOKENS)
        self.assertEqual(self.seeded_catalog.invalid_exact_tokens, _INVALID_EXACT_TOKENS)

        for doc in self.seeded_catalog.rules:
            self.assertIn(doc.category, VALID_FILTER_CATEGORIES)
            self.assertTrue(doc.enabled)
            for field_name in ("patterns", "exclude_patterns", "override_patterns", "new_topic_patterns"):
                for pat in getattr(doc, field_name):
                    ok, reason = validate_filter_regex(pat)
                    self.assertTrue(
                        ok,
                        f"{doc.rule_id}.{field_name} failed safety validator ({reason}): {pat!r}",
                    )

        # Round-trip render -> validate preserves all structured fields.
        for doc in self.seeded_catalog.rules:
            rendered = render_filter_rule_markdown(doc)
            validated = validate_filter_rule_markdown(rendered, allow_overwrite=True)
            self.assertTrue(validated.ok, f"round-trip failed for {doc.rule_id}: {validated.errors}")
            assert validated.document is not None
            rt = validated.document
            self.assertEqual(rt.rule_id, doc.rule_id)
            self.assertEqual(rt.category, doc.category)
            self.assertEqual(rt.reason, doc.reason)
            self.assertEqual(rt.priority, doc.priority)
            self.assertEqual(rt.enabled, doc.enabled)
            self.assertEqual(rt.exact_tokens, doc.exact_tokens)
            self.assertEqual(rt.patterns, doc.patterns)
            self.assertEqual(rt.exclude_patterns, doc.exclude_patterns)
            self.assertEqual(rt.override_patterns, doc.override_patterns)
            self.assertEqual(rt.case_insensitive, doc.case_insensitive)
            self.assertEqual(rt.max_length, doc.max_length)
            self.assertEqual(rt.reject_question_mark, doc.reject_question_mark)
            self.assertEqual(rt.strong_markers, doc.strong_markers)
            self.assertEqual(rt.generic_openers, doc.generic_openers)
            self.assertEqual(rt.new_topic_patterns, doc.new_topic_patterns)
            self.assertEqual(rt.bigram_stopwords, doc.bigram_stopwords)

    def test_from_dir_none_or_missing_falls_back_to_default(self) -> None:
        cat_none = FilterRuleCatalog.from_dir(None)
        self.assertEqual(cat_none.load_errors, ())
        self.assertEqual(tuple(d.rule_id for d in cat_none.rules), EXPECTED_SEED_IDS)

        with tempfile.TemporaryDirectory() as tmp:
            missing_dir = Path(tmp) / "does-not-exist"
            cat_missing = FilterRuleCatalog.from_dir(missing_dir)
            self.assertEqual(cat_missing.load_errors, ())
            self.assertEqual(tuple(d.rule_id for d in cat_missing.rules), EXPECTED_SEED_IDS)

    def test_empty_directory_uses_builtin_filters_with_warnings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            catalog = FilterRuleCatalog.from_dir(Path(tmp))

        self.assertEqual(tuple(doc.rule_id for doc in catalog.rules), EXPECTED_SEED_IDS)
        self.assertEqual(
            {error.filename for error in catalog.load_errors},
            {f"{rule_id}.md" for rule_id in EXPECTED_SEED_IDS},
        )

    def test_fallback_yaml_parser_loads_all_seed_files_identically(self) -> None:
        with patch.object(filter_rules, "_yaml", None):
            fallback_cat = FilterRuleCatalog.from_dir(SEED_FILTERS_DIR)
        self.assertEqual(fallback_cat.load_errors, ())
        self.assertEqual(len(fallback_cat.rules), 8)
        for seed_doc, fb_doc in zip(self.seeded_catalog.rules, fallback_cat.rules):
            self.assertEqual(fb_doc.rule_id, seed_doc.rule_id)
            self.assertEqual(fb_doc.category, seed_doc.category)
            self.assertEqual(fb_doc.priority, seed_doc.priority)
            self.assertEqual(fb_doc.enabled, seed_doc.enabled)
            self.assertEqual(fb_doc.case_insensitive, seed_doc.case_insensitive)
            self.assertEqual(fb_doc.max_length, seed_doc.max_length)
            self.assertEqual(fb_doc.reject_question_mark, seed_doc.reject_question_mark)
            self.assertEqual(fb_doc.exact_tokens, seed_doc.exact_tokens)
            self.assertEqual(fb_doc.patterns, seed_doc.patterns)
            self.assertEqual(fb_doc.exclude_patterns, seed_doc.exclude_patterns)
            self.assertEqual(fb_doc.override_patterns, seed_doc.override_patterns)
            self.assertEqual(fb_doc.strong_markers, seed_doc.strong_markers)
            self.assertEqual(fb_doc.generic_openers, seed_doc.generic_openers)
            self.assertEqual(fb_doc.new_topic_patterns, seed_doc.new_topic_patterns)
            self.assertEqual(fb_doc.bigram_stopwords, seed_doc.bigram_stopwords)

    def test_100_percent_parity_on_all_v1_eval_cases(self) -> None:
        lines = [
            line.strip()
            for line in V1_EVAL_CASES_PATH.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertGreaterEqual(len(lines), 68)
        for raw_line in lines:
            row = json.loads(raw_line)
            msg_type = str(row.get("msg_type") or "text")
            content = str(row.get("question") or "")
            event = str(row.get("event") or "")

            baseline = classify_message(msg_type=msg_type, content=content, event=event)
            seeded = classify_message(
                msg_type=msg_type,
                content=content,
                event=event,
                rule_catalog=self.seeded_catalog,
            )
            defaulted = classify_message(
                msg_type=msg_type,
                content=content,
                event=event,
                rule_catalog=self.default_catalog,
            )
            self.assertEqual(
                (seeded.category, seeded.reason, seeded.normalized_text),
                (baseline.category, baseline.reason, baseline.normalized_text),
                f"seeded parity mismatch on {row['case_id']}: {content!r}",
            )
            self.assertEqual(
                (defaulted.category, defaulted.reason, defaulted.normalized_text),
                (baseline.category, baseline.reason, baseline.normalized_text),
                f"default parity mismatch on {row['case_id']}: {content!r}",
            )
            self.assertEqual(
                is_reader_closing_ack(content, rule_catalog=self.seeded_catalog),
                is_reader_closing_ack(content),
                f"closing_ack parity mismatch on {row['case_id']}: {content!r}",
            )

    def test_100_percent_parity_on_rich_edge_case_matrix(self) -> None:
        edge_cases: list[tuple[str, str, str]] = [
            # Non-text events & media
            ("event", "", "VIEW"),
            ("event", "", "subscribe"),
            ("image", "", ""),
            ("voice", "", ""),
            # Empty, whitespace, URLs, emojis, punctuation
            ("text", "", ""),
            ("text", "   \t ", ""),
            ("text", "https://www.lib.stu.edu.cn/article-1.html", ""),
            ("text", "www.lib.stu.edu.cn", ""),
            ("text", "打不开 https://www.lib.stu.edu.cn/article-1.html", ""),
            ("text", "[微笑]", ""),
            ("text", "/::) /::D", ""),
            ("text", "...？？？!!!", ""),
            # WeChat unsupported placeholders
            ("text", "[收到不支持的消息类型，暂无法显示]", ""),
            ("text", "【暂不支持的消息类型, 暂无法显示。】", ""),
            ("text", "[Unsupported message type.]", ""),
            ("text", "[Received an unsupported message]", ""),
            ("text", "【RECEIVED A UNSUPPORTED MESSAGE TYPE】", ""),
            ("text", "[收到不支持的消息类型，暂无法显示] 这是什么意思", ""),
            # Greetings (all 13 tokens + variants + greeting with question)
            ("text", "你好", ""),
            ("text", "您好！", ""),
            ("text", "你好呀~", ""),
            ("text", "你好啊", ""),
            ("text", "在吗？", ""),
            ("text", "在不在", ""),
            ("text", "有人吗", ""),
            ("text", "有人在吗", ""),
            ("text", "在么", ""),
            ("text", "hi", ""),
            ("text", "Hello!", ""),
            ("text", "HEY", ""),
            ("text", "哈喽", ""),
            ("text", "[微笑] 你好！", ""),
            ("text", "你好，请问图书馆几点关门？", ""),
            # Invalid exact tokens
            ("text", "test", ""),
            ("text", "TESTING", ""),
            ("text", "测试", ""),
            ("text", "收到", ""),
            ("text", "谢谢", ""),
            ("text", "多谢", ""),
            ("text", "感谢", ""),
            ("text", "OK", ""),
            ("text", "好的", ""),
            ("text", "好吧", ""),
            ("text", "嗯", ""),
            ("text", "嗯嗯", ""),
            ("text", "哦", ""),
            ("text", "哦哦", ""),
            ("text", "1", ""),
            ("text", "0", ""),
            # Closing acks (positive and negative guards)
            ("text", "好的，谢谢老师！", ""),
            ("text", "明白了，非常感谢~", ""),
            ("text", "OK thank you!", ""),
            ("text", "解决啦，多谢啦", ""),
            ("text", "不用了，谢谢馆员", ""),
            ("text", "好的，谢谢？", ""),
            ("text", "好的好的好的好的好的好的好的好的好的好的好的好的好的", ""),
            ("text", "约上了，谢谢老师！", ""),
            ("text", "谢谢老师，请问还能续借吗", ""),
            # Emergency safety: trigger, lookbehind guard, book lookup exclusion, live override
            ("text", "救命", ""),
            ("text", "快来人啊", ""),
            ("text", "快打 110", ""),
            ("text", "需要 120", ""),
            ("text", "打 119", ""),
            ("text", "快叫救护车", ""),
            ("text", "着火了！", ""),
            ("text", "二楼卫生间水管爆管大量漏水了！", ""),
            ("text", "三楼阅览室有人晕倒了", ""),
            ("text", "我现在突然呼吸困难", ""),
            ("text", "突发心脏病", ""),
            ("text", "需要报警处理", ""),
            ("text", "门禁报警一直响怎么办", ""),
            ("text", "防盗门报警了", ""),
            ("text", "闸机报警是怎么回事", ""),
            ("text", "安全门报警响了", ""),
            ("text", "请问查火灾预防的书在几楼", ""),
            ("text", "想借一本急救知识手册", ""),
            ("text", "有没有《火灾逃生与消防》这本书", ""),
            ("text", "消防演练讲座什么时候开始", ""),
            ("text", "三楼阅览室着火了，书架上还有《消防手册》", ""),
            ("text", "救命！有人在借阅区晕倒了，不是查《急救手册》", ""),
            ("text", "二楼图书馆漏电了，不是查火灾的书", ""),
            # Emergency trapped: trigger, non-human/locker exclusions, explicit human override
            ("text", "我被锁在图书馆里面出不去了！", ""),
            ("text", "锁在图书馆", ""),
            ("text", "被锁在三楼自习室", ""),
            ("text", "门反锁打不开出不去了", ""),
            ("text", "闭馆了还在馆出不去", ""),
            ("text", "电梯出不来了", ""),
            ("text", "我的书包被锁在图书馆了", ""),
            ("text", "校园卡锁在里面了怎么办", ""),
            ("text", "我的借阅账号被锁定了怎么办", ""),
            ("text", "怎么锁定储物柜", ""),
            ("text", "存包柜门锁住了打不开", ""),
            ("text", "借还机卡住了", ""),
            ("text", "我被反锁在储物柜房间里出不去", ""),
            ("text", "同学被困在里面了，书包也锁在里面", ""),
            # Feedback vs purchase recommendation vs active question/incident
            ("text", "建议图书馆在二楼多增设几个充电插座", ""),
            ("text", "表扬一下二楼服务台的馆员阿姨，态度非常好", ""),
            ("text", "意见：希望能延长自习室开放时间", ""),
            ("text", "提个建议，阅览区可以多放一些台灯", ""),
            ("text", "反馈一下，今天馆内温度很舒适", ""),
            ("text", "反馈：AI回答错误，开馆时间与官网不一致", ""),
            ("text", "人工", ""),
            ("text", "转人工", ""),
            ("text", "人工客服", ""),
            ("text", "点赞图书馆新换的座椅", ""),
            ("text", "建议图书馆推荐购买新书", ""),
            ("text", "如何向图书馆荐购图书", ""),
            ("text", "建议图书馆多开点座位可以吗？", ""),
            ("text", "反馈一下研讨室预约系统报错", ""),
            ("text", "投诉！有人在阅览区占座吵死了", ""),
            ("text", "反馈：你刚才回答几点开门？", ""),
            ("text", "反馈:为什么借不了书?", ""),
            ("text", "反馈系统什么时候开放？", ""),
            ("text", "反馈：救命！有人晕倒了", ""),
            ("text", "意见：为什么不能延长借期？", ""),
        ]

        for msg_type, content, event in edge_cases:
            base = classify_message(msg_type=msg_type, content=content, event=event)
            seed = classify_message(
                msg_type=msg_type,
                content=content,
                event=event,
                rule_catalog=self.seeded_catalog,
            )
            dflt = classify_message(
                msg_type=msg_type,
                content=content,
                event=event,
                rule_catalog=self.default_catalog,
            )
            self.assertEqual(
                (seed.category, seed.reason, seed.normalized_text),
                (base.category, base.reason, base.normalized_text),
                f"seeded parity mismatch for ({msg_type!r}, {content!r}, {event!r})",
            )
            self.assertEqual(
                (dflt.category, dflt.reason, dflt.normalized_text),
                (base.category, base.reason, base.normalized_text),
                f"default parity mismatch for ({msg_type!r}, {content!r}, {event!r})",
            )
            if content in {
                "反馈：AI回答错误，开馆时间与官网不一致",
                "反馈：你刚才回答几点开门？",
                "反馈:为什么借不了书?",
            }:
                self.assertEqual((base.category, seed.category, dflt.category), ("feedback",) * 3)
            if content.startswith(("反馈：你", "反馈:")):
                feedback_rule = self.seeded_catalog.get("feedback")
                assert feedback_rule is not None
                legacy_catalog = self.seeded_catalog.with_draft_override(
                    replace(feedback_rule, override_patterns=())
                )
                legacy_decision = classify_message(
                    msg_type=msg_type,
                    content=content,
                    event=event,
                    rule_catalog=legacy_catalog,
                )
                self.assertEqual(legacy_decision.category, "feedback")
            if content == "反馈系统什么时候开放？":
                self.assertEqual((base.category, seed.category, dflt.category), ("question",) * 3)
            if content == "反馈：救命！有人晕倒了":
                self.assertEqual((base.category, seed.category, dflt.category), ("emergency",) * 3)
            if msg_type == "text":
                self.assertEqual(
                    is_reader_closing_ack(content, rule_catalog=self.seeded_catalog),
                    is_reader_closing_ack(content),
                    f"closing_ack mismatch for {content!r}",
                )
                self.assertEqual(
                    is_wechat_unsupported_placeholder(content, rule_catalog=self.seeded_catalog),
                    is_wechat_unsupported_placeholder(content),
                    f"placeholder mismatch for {content!r}",
                )

    def test_gray_enroll_and_learned_token_priority_parity(self) -> None:
        extra_g = frozenset({"早上好"})
        extra_i = frozenset({"哈哈哈"})
        for text in ("暗号测试", "你好", "早上好", "测试", "哈哈哈", "好的，谢谢", "如何续借"):
            base = classify_message(
                "text",
                text,
                gray_enroll_keyword="暗号测试",
                extra_greeting_tokens=extra_g,
                extra_invalid_tokens=extra_i,
            )
            seed = classify_message(
                "text",
                text,
                gray_enroll_keyword="暗号测试",
                extra_greeting_tokens=extra_g,
                extra_invalid_tokens=extra_i,
                rule_catalog=self.seeded_catalog,
            )
            self.assertEqual(seed, base, f"priority parity mismatch for {text!r}")

    def test_same_case_matcher_100_percent_parity(self) -> None:
        now = 1_800_000_000.0
        open_case = {
            "updated_at_epoch": now - 120.0,
            "summary": "静音舱预约操作咨询",
            "latest_message": "静音舱预约不了怎么办",
            "recent_messages_text": "微信空间预约小程序切换东海岸馆区后重试",
        }
        expired_case = {**open_case, "updated_at_epoch": now - 3600.0}

        samples = [
            ("", open_case),
            ("补充一下，还是不行", expired_case),
            ("我试过了还是不行", open_case),
            ("补充一下我的学号是20260001", open_case),
            ("请问图书馆几点关门", open_case),
            ("还有，图书馆wifi密码是多少", open_case),
            ("另外请问一下这个情况", open_case),
            ("静音舱小程序预约还是灰色的", open_case),
            ("图书馆老师请问可以吗", open_case),
            ("今天食堂吃什么", open_case),
        ]
        for text, case in samples:
            base = default_same_case_matcher(text, case, now_epoch=now)
            seed = default_same_case_matcher(text, case, now_epoch=now, rule_catalog=self.seeded_catalog)
            dflt = default_same_case_matcher(text, case, now_epoch=now, rule_catalog=self.default_catalog)
            self.assertEqual(seed, base, f"same_case seeded parity mismatch for {text!r}")
            self.assertEqual(dflt, base, f"same_case default parity mismatch for {text!r}")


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
