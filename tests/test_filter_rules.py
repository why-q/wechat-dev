"""Tests for dynamic Markdown filter rules engine, 8 seed files, 100% parity, ReDoS safety, and CRUD."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from support_backend import filter_rules
from support_backend.filter_rules import (
    VALID_FILTER_CATEGORIES,
    FilterRuleCatalog,
    render_filter_rule_markdown,
    validate_filter_regex,
    validate_filter_rule_markdown,
)
from support_backend.filters import (
    _GREETING_EXACT_TOKENS,
    _INVALID_EXACT_TOKENS,
    classify_message,
    default_same_case_matcher,
    is_reader_closing_ack,
    is_wechat_unsupported_placeholder,
)

if __package__:
    from tests._filter_rules_fixtures import (
        EXPECTED_SEED_IDS,
        SEED_FILTERS_DIR,
        V1_EVAL_CASES_PATH,
    )
else:
    from _filter_rules_fixtures import (
        EXPECTED_SEED_IDS,
        SEED_FILTERS_DIR,
        V1_EVAL_CASES_PATH,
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

if __name__ == "__main__":
    from test_filter_rules_filter_rule_safety_and_crud import FilterRuleSafetyAndCrudTests as _FilterRuleSafetyAndCrudTests
    unittest.main()
