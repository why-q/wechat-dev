"""Unit and ASGI route tests for the standalone live airport flight-map page (/dashboard/flow)."""

from __future__ import annotations

import json
from pathlib import Path
import re
import tempfile
import unittest
import xml.etree.ElementTree as ET
from support_backend import SupportPipeline, SupportStore
from support_backend.dashboard_flow import (
    FLOW_EXTRA_CSS,
    FLOW_GATE_BY_ID,
    FLOW_SCRIPT,
    _STAGE_SPECS,
    build_flow_feed_payload,
    compute_corridor_counts,
    render_flow_radar_panel,
    resolve_flight_plan,
)
from support_backend.filters import GRAY_ENROLL_ADDED_REPLY

if __package__:
    from tests._dashboard_flow_fixtures import (
        _DashboardFlowUnitTestsSupport,
    )
else:
    from _dashboard_flow_fixtures import (
        _DashboardFlowUnitTestsSupport,
    )

class DashboardFlowUnitTests(_DashboardFlowUnitTestsSupport):
    def test_every_filter_category_and_stage_path_resolves_to_valid_contiguous_corridor(self) -> None:
        for cat, expected_gate in (
            ("invalid", "gate_silent"),
            ("unsupported", "gate_silent"),
            ("greeting", "gate_instant"),
            ("feedback", "gate_instant"),
            ("gray_enroll", "gate_instant"),
            ("emergency", "gate_emergency"),
            ("human_request", "gate_staff"),
        ):
            plan = resolve_flight_plan({"seq": 1, "filter_category": cat})
            self.assertEqual(plan["status"], "landed")
            self.assertEqual(plan["gate_id"], expected_gate)
            self._assert_contiguous_plan(plan)

        for stage_path in _STAGE_SPECS:
            plan = resolve_flight_plan(
                {"seq": 2, "filter_category": "question", "stage_path": stage_path}
            )
            self.assertEqual(plan["status"], "landed", msg=stage_path)
            self.assertIn(plan["gate_id"], FLOW_GATE_BY_ID, msg=stage_path)
            self._assert_contiguous_plan(plan)

        holding_sch = resolve_flight_plan(
            {"seq": 3, "filter_category": "question", "batch_status": "open"}
        )
        self.assertEqual(holding_sch["status"], "in_flight")
        self.assertEqual(holding_sch["hold_node"], "scheduler")
        self._assert_contiguous_plan(holding_sch)

        holding_t1b = resolve_flight_plan(
            {"seq": 4, "filter_category": "question", "batch_status": "processing"}
        )
        self.assertEqual(holding_t1b["status"], "in_flight")
        self.assertEqual(holding_t1b["hold_node"], "tier1b")
        self._assert_contiguous_plan(holding_t1b)

        unknown_plan = resolve_flight_plan(
            {"seq": 5, "filter_category": "question", "stage_path": "future_experimental_stage"}
        )
        self.assertEqual(unknown_plan["status"], "landed")
        self._assert_contiguous_plan(unknown_plan)

    def test_explicit_handoff_is_counted_in_both_dashboard_views(self) -> None:
        from support_backend.dashboard_charts import render_admin_overview

        with tempfile.TemporaryDirectory() as root, SupportStore(Path(root) / "support.db") as store:
            pipeline = SupportPipeline(store)
            pipeline.ingest_sync({"to_user": "library", "from_user": "reader", "msg_type": "text",
                                  "content": "人工", "msg_id": "ask-staff"})
            counts = build_flow_feed_payload(store.list_flow_events())["counts"]
            self.assertEqual(counts["gates"]["gate_staff"], 1)
            self.assertEqual(counts["edges"]["e_flt_handoff"], 1)
            self.assertEqual(counts["hubs"]["scheduler"], 0)
            analytics = store.dashboard_admin_analytics()
            self.assertEqual(analytics["filter_7d"]["total_non_gray"], 1)
            self.assertIn("人工请求1条", render_admin_overview(analytics, reply_mode_text="影子模式"))

    def test_corridor_counts_svg_xml_speed_controls_in_place_detail_and_xss_escaping(self) -> None:
        counts = compute_corridor_counts(
            {"question": 5, "greeting": 2, "emergency": 1, "invalid": 1},
            {"exact_alias": 1, "tier2_short": 2, "decision_staff": 1},
        )
        self.assertEqual(counts["gates"]["gate_instant"], 3)
        self.assertEqual(counts["gates"]["gate_rag"], 2)
        self.assertEqual(counts["gates"]["gate_staff"], 1)
        self.assertEqual(counts["gates"]["gate_emergency"], 1)
        self.assertEqual(counts["gates"]["gate_silent"], 1)
        self.assertEqual(counts["edges"]["e_in_flt"], 9)

        payload = build_flow_feed_payload(
            {
                "snapshot_at_utc8": "2026-12-03 09:10:00",
                "latest_seq": 7,
                "latest_run_id": 3,
                "active_batches": {"open": 0, "processing": 1, "queued": 0, "active_total": 1},
                "filter_counts_7d": {"question": 2, "greeting": 1},
                "stage_counts_7d": {"tier2_short": 1},
                "items": [
                    {
                        "seq": 7,
                        "time_hms": "09:09:58",
                        "time_utc8": "12-03 09:09",
                        "reader_tag": "r#abcd1234",
                        "msg_type": "text",
                        "message_text": '<script>alert("xss")</script>',
                        "excerpt": '<script>alert("xss")</script>',
                        "reply_text": "可通过公众号预约研讨室。",
                        "filter_category": "question",
                        "stage_path": "tier2_short",
                        "section_title": "<b>预约规则</b>",
                        "outbound_status": "sent",
                    }
                ],
            }
        )
        html_out = render_flow_radar_panel(payload)
        self.assertNotIn("<script>alert", html_out)
        self.assertIn("&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;", html_out)
        self.assertIn("可通过公众号预约研讨室。", html_out)
        # Speed selector controls present
        for sp in ("0.25", "0.5", "1", "2", "4"):
            self.assertIn(f'data-speed="{sp}"', html_out)
        # No cryptic callsigns, no fullscreen button, and no cross-tab navigation links inside the flow panel
        self.assertNotIn("FLT-0007", html_out)
        self.assertNotIn("flow-expand-btn", html_out)
        self.assertNotIn("/dashboard/admin/logs", html_out)
        self.assertNotIn("/dashboard/librarian", html_out)
        self.assertNotIn("innerHTML", FLOW_SCRIPT)

        svg_match = re.search(r"<svg\b.*?</svg>", html_out, re.DOTALL)
        self.assertIsNotNone(svg_match)
        assert svg_match is not None
        root = ET.fromstring(svg_match.group(0))
        self.assertTrue(root.tag.endswith("svg"))

    def test_resolve_flight_plan_masks_gray_enroll_keyword(self) -> None:
        secret_kw = "STU_BETA_2026"
        plan = resolve_flight_plan(
            {
                "seq": 11,
                "filter_category": "gray_enroll",
                "filter_reason": "gray_allowlist_keyword",
                "message_text": secret_kw,
                "excerpt": secret_kw,
                "reply_text": GRAY_ENROLL_ADDED_REPLY,
                "outbound_status": "sent",
            }
        )
        self.assertEqual(plan["message_text"], "灰度名单口令消息，内容不展示")
        self.assertEqual(plan["excerpt"], "灰度名单口令消息，内容不展示")
        self.assertNotIn(secret_kw, json.dumps(plan, ensure_ascii=False))

        payload = build_flow_feed_payload(
            {
                "snapshot_at_utc8": "2026-12-03 09:10:00",
                "latest_seq": 11,
                "latest_run_id": 0,
                "active_batches": {"open": 0, "processing": 0, "queued": 0, "active_total": 0},
                "filter_counts_7d": {"gray_enroll": 1},
                "stage_counts_7d": {},
                "items": [
                    {
                        "seq": 11,
                        "time_hms": "09:10:00",
                        "time_utc8": "12-03 09:10",
                        "reader_tag": "r#abcd1234",
                        "msg_type": "text",
                        "message_text": secret_kw,
                        "excerpt": secret_kw,
                        "reply_text": GRAY_ENROLL_ADDED_REPLY,
                        "filter_category": "gray_enroll",
                        "filter_reason": "gray_allowlist_keyword",
                        "outbound_status": "sent",
                    }
                ],
            }
        )
        html_out = render_flow_radar_panel(payload)
        self.assertIn("灰度名单口令消息，内容不展示", html_out)
        self.assertNotIn(secret_kw, json.dumps(payload, ensure_ascii=False))
        self.assertNotIn(secret_kw, html_out)

    def test_flow_scroll_css_rules_and_strip_hint(self) -> None:
        self.assertIn("scroll-margin-top: 16px;", FLOW_EXTRA_CSS)
        self.assertRegex(
            FLOW_EXTRA_CSS,
            r"\.sidebar-toggle-input:checked\s*~\s*\.workspace\s+\.flow-panel\s*\{[^}]*scroll-margin-top:\s*64px;",
        )
        self.assertRegex(
            FLOW_EXTRA_CSS,
            r"@media\s*\(max-width:\s*960px\)\s*\{[^}]*\.flow-panel\s*\{[^}]*scroll-margin-top:\s*64px;",
        )
        html_out = render_flow_radar_panel({"items": []})
        self.assertIn(
            "最近进港消息明细（点击任意消息自动回到航图重放并查看详情）",
            html_out,
        )
        self.assertNotIn(
            "最近进港消息明细（点击任意消息原地重放与查看详情）",
            html_out,
        )

    def test_flow_reduced_motion_css_preserves_essential_radar_animations(self) -> None:
        reduced_block = re.search(
            r"@media\s*\(prefers-reduced-motion:\s*reduce\)\s*\{(.*)\}\s*$",
            FLOW_EXTRA_CSS,
            re.DOTALL,
        )
        self.assertIsNotNone(reduced_block)
        assert reduced_block is not None
        block = reduced_block.group(1)
        self.assertNotIn("animation: none", block)
        self.assertRegex(block, r"\.flow-live-dot\s*\{[^}]*animation-duration:\s*2\.2s\s*!important;")
        self.assertRegex(
            block,
            r"\.flow-corridor\.is-busy\s+\.flow-corridor-flow\s*\{[^}]*animation-duration:\s*var\(--flow-airway-dur\)\s*!important;",
        )
        self.assertRegex(
            block,
            r"\.flow-hold-orbit\.is-holding\s*\{[^}]*animation-duration:\s*var\(--flow-orbit-dur\)\s*!important;",
        )

if __name__ == "__main__":
    from test_dashboard_flow_flow_script import DashboardFlowUnitTestsFlowScript as _DashboardFlowUnitTestsFlowScript
    from test_dashboard_flow_flow_reply_and_feed import DashboardFlowStoreAndRouteTests as _DashboardFlowStoreAndRouteTests
    from test_dashboard_flow_event_collisions import DashboardFlowStoreAndRouteTestsEventCollisions as _DashboardFlowStoreAndRouteTestsEventCollisions
    unittest.main()
