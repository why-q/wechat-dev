"""Unit, store, responder-fallback, and route tests for browser notifications & manual-reply alerts."""

from __future__ import annotations

import unittest
from support_backend.notifications import (
    DEFAULT_NOTIFICATION_LEVEL,
    FALLBACK_STAGE_PATHS,
    FOLLOWUP_STAGE_PATHS,
    NOTIFICATION_LEVEL_ALL,
    NOTIFICATION_LEVEL_EMERGENCY,
    NOTIFICATION_LEVEL_MANUAL,
    STAFF_ACTION_STAGE_PATHS,
    build_inbox_target_url,
    classify_inbound_notification,
    classify_notification_reason,
    normalize_notification_level,
    should_notify_for_level,
)

class NotificationClassificationTests(unittest.TestCase):
    def test_reason_classification_covers_all_manual_reply_paths(self):
        code, label, _ = classify_notification_reason(case_kind="emergency", stage_path="tier2_fallback")
        self.assertEqual((code, label), ("emergency", "紧急事项"))

        for stage in FALLBACK_STAGE_PATHS:
            code, label, _ = classify_notification_reason(case_kind="staff_todo", stage_path=stage)
            self.assertEqual((code, label), ("fallback", "需人工解答"), msg=stage)

        for stage in STAFF_ACTION_STAGE_PATHS:
            code, label, _ = classify_notification_reason(case_kind="staff_todo", stage_path=stage)
            self.assertEqual((code, label), ("staff_action", "需人工跟进"), msg=stage)

        for stage in FOLLOWUP_STAGE_PATHS:
            code, label, _ = classify_notification_reason(case_kind="staff_todo", stage_path=stage)
            self.assertEqual((code, label), ("followup", "读者追问"), msg=stage)

        code, label, _ = classify_notification_reason(case_kind="staff_todo", stage_path="", reader_msg_index=2)
        self.assertEqual((code, label), ("followup", "读者追问"))

        code, label, _ = classify_notification_reason(case_kind="staff_todo", stage_path="", reader_msg_index=1)
        self.assertEqual((code, label), ("staff_todo", "待人工回复"))

    def test_notification_level_helpers_and_inbound_classification(self):
        self.assertEqual(DEFAULT_NOTIFICATION_LEVEL, 2)
        self.assertEqual(normalize_notification_level("1"), NOTIFICATION_LEVEL_ALL)
        self.assertEqual(normalize_notification_level(2), NOTIFICATION_LEVEL_MANUAL)
        self.assertEqual(normalize_notification_level(" 3 "), NOTIFICATION_LEVEL_EMERGENCY)
        for invalid in (None, "", "0", "4", "abc", -1):
            self.assertEqual(normalize_notification_level(invalid), DEFAULT_NOTIFICATION_LEVEL, msg=str(invalid))

        # Level 1: everything notifies
        self.assertTrue(should_notify_for_level(level=1, item_kind="inbound_message"))
        self.assertTrue(should_notify_for_level(level=1, item_kind="manual_reply", reason_code="fallback"))
        self.assertTrue(should_notify_for_level(level=1, item_kind="manual_reply", reason_code="emergency"))
        self.assertTrue(should_notify_for_level(level=1, item_kind="monitor_alert"))

        # Level 2 (default): manual replies + emergency + monitor alerts; NOT ordinary inbound messages
        self.assertFalse(should_notify_for_level(level=2, item_kind="inbound_message"))
        self.assertTrue(should_notify_for_level(level=2, item_kind="manual_reply", reason_code="fallback"))
        self.assertTrue(should_notify_for_level(level=2, item_kind="manual_reply", reason_code="staff_todo"))
        self.assertTrue(should_notify_for_level(level=2, item_kind="manual_reply", reason_code="emergency"))
        self.assertTrue(should_notify_for_level(level=2, item_kind="monitor_alert"))

        # Level 3: ONLY emergency manual replies + monitor alerts
        self.assertFalse(should_notify_for_level(level=3, item_kind="inbound_message"))
        self.assertFalse(should_notify_for_level(level=3, item_kind="manual_reply", reason_code="fallback"))
        self.assertFalse(should_notify_for_level(level=3, item_kind="manual_reply", reason_code="staff_action"))
        self.assertFalse(should_notify_for_level(level=3, item_kind="manual_reply", reason_code="followup"))
        self.assertFalse(should_notify_for_level(level=3, item_kind="manual_reply", reason_code="staff_todo"))
        self.assertTrue(should_notify_for_level(level=3, item_kind="manual_reply", reason_code="emergency"))
        self.assertTrue(should_notify_for_level(level=3, item_kind="monitor_alert"))

        # Inbound classification + passphrase masking + non-text labels
        self.assertEqual(
            classify_inbound_notification(msg_type="text", filter_category="gray_enroll", content="SECRET_KEYWORD_999"),
            ("gray_enroll", "测试名单", "测试名单口令消息，内容不展示"),
        )
        self.assertEqual(
            classify_inbound_notification(msg_type="text", filter_category="emergency", content="电梯停电"),
            ("emergency", "紧急私信", "电梯停电"),
        )
        self.assertEqual(
            classify_inbound_notification(msg_type="text", filter_category="feedback", content="建议延长开放时间"),
            ("feedback", "意见反馈", "建议延长开放时间"),
        )
        self.assertEqual(
            classify_inbound_notification(msg_type="image", filter_category="unsupported", content=""),
            ("media", "图片消息", "[图片消息]"),
        )
        self.assertEqual(
            classify_inbound_notification(msg_type="text", filter_category="greeting", content="你好"),
            ("greeting", "读者问候", "你好"),
        )
        self.assertEqual(
            classify_inbound_notification(msg_type="text", filter_category="question", content="几点开馆"),
            ("inbound", "新私信", "几点开馆"),
        )
        self.assertEqual(build_inbox_target_url(88), "/dashboard/librarian?view=inbox#inbox-88")

if __name__ == "__main__":
    from test_notifications_notification_store_and_responder import NotificationStoreAndResponderTests as _NotificationStoreAndResponderTests
    from test_notifications_poll_and_access import NotificationRouteAndCSPTests as _NotificationRouteAndCSPTests
    from test_notifications_notification_client import NotificationRouteAndCSPTestsNotificationClient as _NotificationRouteAndCSPTestsNotificationClient
    from test_notifications_feedback_modal import NotificationRouteAndCSPTestsFeedbackModal as _NotificationRouteAndCSPTestsFeedbackModal
    from test_notifications_service_outages import NotificationRouteAndCSPTestsServiceOutages as _NotificationRouteAndCSPTestsServiceOutages
    from test_notifications_notification_levels import NotificationRouteAndCSPTestsNotificationLevels as _NotificationRouteAndCSPTestsNotificationLevels
    unittest.main()
