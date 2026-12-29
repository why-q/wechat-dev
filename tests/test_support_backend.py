"""Tests for Step 2 Filter rules, SQLite merge store, recovery, and relay support APIs."""

from __future__ import annotations

import unittest
import relay_receiver
from support_backend import classify_message

if __package__:
    from tests._support_backend_fixtures import (
        _async_asgi_request,
    )
else:
    from _support_backend_fixtures import (
        _async_asgi_request,
    )

class FilterClassificationTests(unittest.TestCase):
    def test_unsupported_events_media_and_bare_urls(self):
        view = classify_message("event", event="VIEW")
        self.assertEqual((view.category, view.reason), ("unsupported", "wechat_event:VIEW"))

        image = classify_message("image")
        self.assertEqual((image.category, image.reason), ("unsupported", "media:image"))

        bare_url = classify_message("text", " https://mp.weixin.qq.com/s/test123 ")
        self.assertEqual((bare_url.category, bare_url.reason), ("unsupported", "text_only_url"))

        mixed = classify_message("text", "这个链接打不开 https://www.lib.stu.edu.cn/article-1.html")
        self.assertEqual(mixed.category, "question")

    def test_invalid_noise_and_bare_greetings(self):
        for content in ("", "   ", "？", "...", "[微笑]", "/::)", "1", "测试", "嗯"):
            decision = classify_message("text", content)
            self.assertEqual(decision.category, "invalid", f"expected invalid for {content!r}")

        for content in ("你好", "您好", "在吗", "hello", "Hi!", "哈喽"):
            decision = classify_message("text", content)
            self.assertEqual(
                (decision.category, decision.reason),
                ("greeting", "reader_greeting"),
                f"expected greeting for {content!r}",
            )

        greet_with_question = classify_message("text", "你好，请问图书馆几点关门？")
        self.assertEqual(greet_with_question.category, "question")

    def test_emergency_vs_account_or_locker_lock_guards(self):
        trapped = classify_message("text", "我被锁在图书馆了。")
        self.assertEqual(trapped.category, "emergency")

        medical = classify_message("text", "三楼阅览室有人晕倒了")
        self.assertEqual(medical.category, "emergency")

        locker = classify_message("text", "怎么锁定储物柜")
        self.assertEqual(locker.category, "question")

        card_lock = classify_message("text", "我的借阅账号被锁定了怎么办")
        self.assertEqual(card_lock.category, "question")

    def test_feedback_vs_purchase_recommendation_and_complaints(self):
        suggestion = classify_message("text", "建议二楼多加几个电源插座")
        self.assertEqual(suggestion.category, "feedback")

        praise = classify_message("text", "表扬服务台的馆员老师，非常耐心")
        self.assertEqual(praise.category, "feedback")

        recommend_book = classify_message("text", "如何向图书馆推荐购买新书？")
        self.assertEqual(recommend_book.category, "question")

        complaint = classify_message("text", "投诉 国际生在安静区大声喧哗，没人管吗")
        self.assertEqual(complaint.category, "question")

        cooling_q = classify_message("text", "白天图书馆好热啊，能不能调低一点空调？")
        self.assertEqual(cooling_q.category, "question")

    def test_gray_enroll_keyword_classification_and_default_disabled(self):
        test_kw = "灰度测试暗号"
        # Disabled by default when no keyword is configured.
        self.assertEqual(classify_message("text", test_kw).category, "question")
        self.assertEqual(classify_message("text", test_kw, gray_enroll_keyword="").category, "question")

        for text in (test_kw, f"  {test_kw}！ ", f"「{test_kw}」", f"[微笑] {test_kw}。"):
            decision = classify_message("text", text, gray_enroll_keyword=test_kw)
            self.assertEqual(
                (decision.category, decision.reason),
                ("gray_enroll", "gray_allowlist_keyword"),
                f"expected gray_enroll for {text!r}",
            )

        for non_command in (f"请问{test_kw}是什么意思", f"{test_kw}怎么用", "灰度 测试暗号"):
            decision = classify_message("text", non_command, gray_enroll_keyword=test_kw)
            self.assertEqual(decision.category, "question", f"unexpected enroll for {non_command!r}")

if __name__ == "__main__":
    from test_support_backend_support_store_and_merge import SupportStoreAndMergeTests as _SupportStoreAndMergeTests
    from test_support_backend_pipeline_lifecycle_and_http import AsyncPipelineAndHttpTests as _AsyncPipelineAndHttpTests
    from test_support_backend_batch_handoff_and_recovery import AsyncPipelineAndHttpTestsBatchHandoffAndRecovery as _AsyncPipelineAndHttpTestsBatchHandoffAndRecovery
    from test_support_backend_allowlist_and_gray_enroll import AsyncPipelineAndHttpTestsAllowlistAndGrayEnroll as _AsyncPipelineAndHttpTestsAllowlistAndGrayEnroll
    from test_support_backend_expiry_and_purge import ExpiryPurgeAndDashboardAnalyticsTests as _ExpiryPurgeAndDashboardAnalyticsTests
    from test_support_backend_analytics_and_isolation import ExpiryPurgeAndDashboardAnalyticsTestsAnalyticsAndIsolation as _ExpiryPurgeAndDashboardAnalyticsTestsAnalyticsAndIsolation
    from test_support_backend_indexes_and_permissions import ExpiryPurgeAndDashboardAnalyticsTestsIndexesAndPermissions as _ExpiryPurgeAndDashboardAnalyticsTestsIndexesAndPermissions
    from test_support_backend_collision_and_pipeline_recovery import ExpiryPurgeAndDashboardAnalyticsTestsCollisionAndPipelineRecovery as _ExpiryPurgeAndDashboardAnalyticsTestsCollisionAndPipelineRecovery
    unittest.main()
