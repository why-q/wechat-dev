from __future__ import annotations

import unittest
from support_backend.dashboard_flow import (
    FLOW_EDGE_BY_ID,
    FLOW_GATE_BY_ID,
    FLOW_HUB_BY_ID,
    build_flow_feed_payload,
    render_flow_radar_panel,
    resolve_flight_plan,
)
from support_backend.notifications import classify_inbound_notification

if __package__:
    from tests._multimodal_ui_fixtures import (
        FRIENDLY_PLACEHOLDER,
        RAW_WECHAT_PLACEHOLDER,
    )
else:
    from _multimodal_ui_fixtures import (
        FRIENDLY_PLACEHOLDER,
        RAW_WECHAT_PLACEHOLDER,
    )

class FlowAndNotificationsMultimodalTests(unittest.TestCase):
    def test_dashboard_flow_placeholder_and_context_link_labels(self) -> None:
        sticker_plan = resolve_flight_plan(
            {
                "seq": 10,
                "msg_type": "text",
                "message_text": RAW_WECHAT_PLACEHOLDER,
                "excerpt": RAW_WECHAT_PLACEHOLDER,
                "filter_category": "invalid",
                "filter_reason": "wechat_unsupported_placeholder",
            }
        )
        self.assertEqual(sticker_plan["stage_label"], "表情包或暂不支持")
        self.assertEqual(sticker_plan["filter_reason_label"], "表情包或暂不支持")
        self.assertEqual(sticker_plan["message_text"], FRIENDLY_PLACEHOLDER)
        self.assertEqual(sticker_plan["excerpt"], FRIENDLY_PLACEHOLDER)
        self.assertNotIn(RAW_WECHAT_PLACEHOLDER, str(sticker_plan))

        for reason in ("context_link_batch", "context_link_clarify", "context_link_case"):
            cat = "unsupported" if reason == "context_link_case" else "question"
            plan = resolve_flight_plan(
                {
                    "seq": 11,
                    "msg_type": "link",
                    "message_text": "馆藏检索",
                    "filter_category": cat,
                    "filter_reason": reason,
                    "stage_path": "" if reason == "context_link_case" else "tier2_short",
                }
            )
            self.assertEqual(plan["filter_reason_label"], "链接上下文关联", msg=reason)
            all_nodes = set(FLOW_HUB_BY_ID) | set(FLOW_GATE_BY_ID)
            for nid in plan["waypoints"]:
                self.assertIn(nid, all_nodes)
            for idx, eid in enumerate(plan["edges"]):
                self.assertIn(eid, FLOW_EDGE_BY_ID)
                self.assertEqual(FLOW_EDGE_BY_ID[eid]["from"], plan["waypoints"][idx])
                self.assertEqual(FLOW_EDGE_BY_ID[eid]["to"], plan["waypoints"][idx + 1])

        panel_html = render_flow_radar_panel(
            build_flow_feed_payload(
                {
                    "snapshot_at_utc8": "2026-12-05 14:30:00",
                    "latest_seq": 10,
                    "latest_run_id": 0,
                    "items": [
                        {
                            "seq": 10,
                            "time_hms": "14:29:50",
                            "time_utc8": "12-05 14:29",
                            "msg_type": "text",
                            "message_text": RAW_WECHAT_PLACEHOLDER,
                            "excerpt": RAW_WECHAT_PLACEHOLDER,
                            "filter_category": "invalid",
                            "filter_reason": "wechat_unsupported_placeholder",
                        }
                    ],
                }
            )
        )
        self.assertIn(FRIENDLY_PLACEHOLDER, panel_html)
        self.assertIn("表情包或暂不支持", panel_html)
        self.assertNotIn(RAW_WECHAT_PLACEHOLDER, panel_html)

    def test_notifications_classify_placeholder_and_link_messages(self) -> None:
        # With explicit filter_reason
        code1, label1, prev1 = classify_inbound_notification(
            msg_type="text",
            filter_category="invalid",
            content=RAW_WECHAT_PLACEHOLDER,
            filter_reason="wechat_unsupported_placeholder",
        )
        self.assertEqual((label1, prev1), ("表情包/暂不支持", FRIENDLY_PLACEHOLDER))
        self.assertTrue(code1)

        # Without filter_reason (backward-compatible 3-arg call with raw placeholder)
        _, label2, prev2 = classify_inbound_notification(
            msg_type="text",
            filter_category="invalid",
            content=RAW_WECHAT_PLACEHOLDER,
        )
        self.assertEqual((label2, prev2), ("表情包/暂不支持", FRIENDLY_PLACEHOLDER))
        self.assertNotIn(RAW_WECHAT_PLACEHOLDER, prev2)

        # Link message adds [链接] prefix once
        code_l1, label_l1, prev_l1 = classify_inbound_notification(
            msg_type="link",
            filter_category="unsupported",
            content="电子资源远程访问说明",
        )
        self.assertEqual((code_l1, label_l1, prev_l1), ("media", "链接消息", "[链接] 电子资源远程访问说明"))

        # Already prefixed link avoids double [链接]
        _, _, prev_l2 = classify_inbound_notification(
            msg_type="link",
            filter_category="unsupported",
            content="[链接] 电子资源远程访问说明",
        )
        self.assertEqual(prev_l2, "[链接] 电子资源远程访问说明")

        # Empty link falls back cleanly
        _, _, prev_l3 = classify_inbound_notification(
            msg_type="link",
            filter_category="unsupported",
            content="",
        )
        self.assertEqual(prev_l3, "[链接消息]")

if __name__ == "__main__":
    unittest.main()
