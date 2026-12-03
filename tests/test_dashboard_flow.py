"""Unit and ASGI route tests for the standalone live airport flight-map page (/dashboard/flow)."""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
import re
import tempfile
from types import SimpleNamespace
import unittest
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET

from fastapi import FastAPI

from support_backend import SupportPipeline, SupportStore
from support_backend.auth import PERM_DRAFT_PRESET
from support_backend.dashboard import create_dashboard_router
from support_backend.dashboard_flow import (
    FLOW_EDGE_BY_ID,
    FLOW_FEED_PATH,
    FLOW_GATE_BY_ID,
    FLOW_HUB_BY_ID,
    FLOW_PAGE_PATH,
    FLOW_SCRIPT,
    FLOW_SCRIPT_SHA256,
    _STAGE_SPECS,
    build_flow_feed_payload,
    compute_corridor_counts,
    render_flow_radar_panel,
    resolve_flight_plan,
)
from support_backend.filters import FilterDecision


class _ASGIClient:
    def __init__(self, app: FastAPI):
        self.app = app

    def request(
        self,
        method: str,
        target: str,
        *,
        headers: dict[str, str] | None = None,
        scheme: str = "https",
    ) -> SimpleNamespace:
        parsed = urlsplit(target)
        path = parsed.path or "/"
        provided = {name.lower(): value for name, value in (headers or {}).items()}
        raw_headers = []
        if "host" not in provided:
            raw_headers.append((b"host", b"dashboard.example"))
        raw_headers.extend(
            (name.encode("ascii"), value.encode("utf-8"))
            for name, value in provided.items()
        )
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": method,
            "scheme": scheme,
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": parsed.query.encode("ascii"),
            "root_path": "",
            "headers": raw_headers,
            "client": ("127.0.0.1", 12345),
            "server": ("dashboard.example", 443 if scheme == "https" else 80),
            "state": {},
        }
        response_start: dict[str, object] = {}
        response_body = bytearray()
        delivered = False

        async def receive():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": b"", "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                response_start.update(message)
            elif message["type"] == "http.response.body":
                response_body.extend(message.get("body", b""))

        asyncio.run(self.app(scope, receive, send))
        response_headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in response_start.get("headers", [])
        }
        return SimpleNamespace(
            status_code=response_start["status"],
            headers=response_headers,
            text=response_body.decode("utf-8", errors="replace"),
        )


def _basic_auth(username: str, password: str) -> str:
    encoded = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {encoded}"


class DashboardFlowUnitTests(unittest.TestCase):
    def _assert_contiguous_plan(self, plan: dict[str, object]) -> None:
        all_nodes = set(FLOW_HUB_BY_ID) | set(FLOW_GATE_BY_ID)
        waypoints = plan["waypoints"]
        edges = plan["edges"]
        assert isinstance(waypoints, list) and isinstance(edges, list)
        self.assertGreaterEqual(len(waypoints), 2)
        self.assertEqual(len(edges), len(waypoints) - 1)
        for nid in waypoints:
            self.assertIn(nid, all_nodes)
        for idx, eid in enumerate(edges):
            self.assertIn(eid, FLOW_EDGE_BY_ID)
            edge = FLOW_EDGE_BY_ID[eid]
            self.assertEqual(edge["from"], waypoints[idx])
            self.assertEqual(edge["to"], waypoints[idx + 1])

    def test_every_filter_category_and_stage_path_resolves_to_valid_contiguous_corridor(self) -> None:
        for cat, expected_gate in (
            ("invalid", "gate_silent"),
            ("unsupported", "gate_silent"),
            ("greeting", "gate_instant"),
            ("feedback", "gate_instant"),
            ("gray_enroll", "gate_instant"),
            ("emergency", "gate_emergency"),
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


class DashboardFlowStoreAndRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = SupportStore(Path(self._tmp.name) / "flow.sqlite")
        self.pipeline = SupportPipeline(self.store)
        self.app = FastAPI()
        self.app.include_router(
            create_dashboard_router(
                admin_password="admin-secret-pw",
                librarian_password="lib-secret-pw",
                public_origin="https://dashboard.example",
            )
        )
        self.app.state.support_pipeline = self.pipeline
        self.client = _ASGIClient(self.app)
        self.admin_hdr = {"authorization": _basic_auth("admin", "admin-secret-pw")}
        self.lib_hdr = {"authorization": _basic_auth("librarian", "lib-secret-pw")}

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_store_flow_events_rich_details_privacy_and_incremental_polling(self) -> None:
        secret_openid = "oSecretOpenID_DoNotExpose_999"
        # Menu event excluded
        self.store.ingest_event(
            {"to_user": "gh_acc", "from_user": secret_openid, "msg_type": "event", "event": "VIEW", "content": ""},
            FilterDecision(category="unsupported", reason="event", normalized_text=""),
        )
        # Greeting message captures outbound reply content even without triage_runs
        g_res = self.store.ingest_event(
            {"to_user": "gh_acc", "from_user": secret_openid, "msg_type": "text", "msg_id": "m-g", "content": "早上好呀"},
            FilterDecision(category="greeting", reason="reader_greeting", normalized_text="早上好呀"),
        )
        self.store.record_outbound_reply(
            account_id="gh_acc",
            reader_id=secret_openid,
            trigger_kind="greeting",
            trigger_ref_id=g_res.seq,
            content="您好！欢迎咨询图书馆智能客服。",
            delivery_mode="live",
            status="sent",
        )
        # Invalid noise message must never collide with outbound replies
        self.store.ingest_event(
            {"to_user": "gh_acc", "from_user": secret_openid, "msg_type": "text", "msg_id": "m-inv", "content": "..."},
            FilterDecision(category="invalid", reason="punctuation_only", normalized_text="..."),
        )
        # Question starts in-flight (immediate-preempt -> processing -> tier1b hold)
        q_res = self.store.ingest_event(
            {"to_user": "gh_acc", "from_user": secret_openid, "msg_type": "text", "msg_id": "m-q1", "content": "研讨室怎么预约"},
            FilterDecision(category="question", reason="valid_text", normalized_text="研讨室怎么预约"),
        )
        assert q_res.batch is not None
        self.store.record_outbound_reply(
            account_id="gh_acc",
            reader_id=secret_openid,
            trigger_kind="tier2_short",
            trigger_ref_id=q_res.batch.batch_id,
            content="可通过微信公众号预约研讨室。",
            delivery_mode="live",
            status="sent",
        )

        initial = build_flow_feed_payload(self.store.list_flow_events(limit=20))
        serialized = json.dumps(initial, ensure_ascii=False)
        self.assertNotIn(secret_openid, serialized)
        self.assertNotIn("gh_acc", serialized)

        self.assertEqual(len(initial["items"]), 3)
        by_seq = {it["seq"]: it for it in initial["items"]}
        self.assertEqual(by_seq[g_res.seq]["reply_text"], "您好！欢迎咨询图书馆智能客服。")
        self.assertEqual(by_seq[q_res.seq]["status"], "in_flight")
        self.assertEqual(by_seq[q_res.seq]["hold_node"], "tier1b")
        invalid_item = [it for it in initial["items"] if it["filter_category"] == "invalid"][0]
        self.assertEqual(invalid_item["gate_id"], "gate_silent")
        self.assertEqual(invalid_item["outbound_status"], "")
        self.assertEqual(invalid_item["reply_text"], "")

        prev_seq = initial["latest_seq"]
        prev_run = initial["latest_run_id"]
        self.store.record_triage_run(
            batch_id=q_res.batch.batch_id,
            account_id="gh_acc",
            reader_id=secret_openid,
            generation=1,
            clarified_already=False,
            stage_path="tier2_short",
            decision_route="public_qa",
            decision_confidence=0.91,
            decision_duration_ms=840,
            section_title="研讨室预约规则",
            reply_preview="可通过微信公众号预约研讨室。",
        )
        delta = build_flow_feed_payload(
            self.store.list_flow_events(after_seq=prev_seq, after_run_id=prev_run, limit=20)
        )
        self.assertEqual(len(delta["items"]), 1)
        landed = delta["items"][0]
        self.assertEqual(landed["seq"], q_res.seq)
        self.assertEqual(landed["status"], "landed")
        self.assertEqual(landed["gate_id"], "gate_rag")
        self.assertEqual(landed["message_text"], "研讨室怎么预约")
        self.assertEqual(landed["reply_text"], "可通过微信公众号预约研讨室。")
        self.assertEqual(landed["outbound_status"], "sent")

        empty_delta = build_flow_feed_payload(
            self.store.list_flow_events(
                after_seq=delta["latest_seq"], after_run_id=delta["latest_run_id"], limit=20
            )
        )
        self.assertEqual(empty_delta["items"], [])

    def test_standalone_flow_tab_accessible_to_both_librarian_and_admin(self) -> None:
        self.store.ingest_event(
            {"to_user": "gh_acc", "from_user": "oSecretReader42", "msg_type": "text", "msg_id": "m-g1", "content": "你好"},
            FilterDecision(category="greeting", reason="reader_greeting", normalized_text="你好"),
        )
        # Create a restricted user WITHOUT view_workbench permission
        self.store.create_dashboard_user(
            username="preset_only",
            display_name="仅草稿员",
            password="preset-only-pw",
            role="librarian",
            permissions=(PERM_DRAFT_PRESET,),
        )
        restricted_hdr = {"authorization": _basic_auth("preset_only", "preset-only-pw")}

        # Unauthenticated -> 401; lacking view_workbench -> 403
        self.assertEqual(self.client.request("GET", FLOW_PAGE_PATH).status_code, 401)
        self.assertEqual(self.client.request("GET", FLOW_FEED_PATH).status_code, 401)
        self.assertEqual(self.client.request("GET", FLOW_PAGE_PATH, headers=restricted_hdr).status_code, 403)
        self.assertEqual(self.client.request("GET", FLOW_FEED_PATH, headers=restricted_hdr).status_code, 403)

        # Both Admin AND Librarian can open /dashboard/flow and poll /dashboard/flow/feed
        for role_hdr in (self.admin_hdr, self.lib_hdr):
            page = self.client.request("GET", FLOW_PAGE_PATH, headers=role_hdr)
            self.assertEqual(page.status_code, 200)
            self.assertIn("flow-radar-panel", page.text)
            self.assertIn("实时消息分流航图", page.text)
            self.assertIn(f'href="{FLOW_PAGE_PATH}" aria-current="page"', page.text)
            self.assertIn("flow-speed-group", page.text)
            self.assertIn(f"'sha256-{FLOW_SCRIPT_SHA256}'", page.headers.get("content-security-policy", ""))
            self.assertIn(FLOW_SCRIPT, page.text)
            self.assertNotIn("oSecretReader42", page.text)

            feed = self.client.request("GET", FLOW_FEED_PATH, headers=role_hdr)
            self.assertEqual(feed.status_code, 200)
            self.assertEqual(feed.headers.get("cache-control"), "no-store")
            self.assertNotIn("oSecretReader42", feed.text)
            body = json.loads(feed.text)
            self.assertEqual(len(body["items"]), 1)
            self.assertEqual(body["items"][0]["message_text"], "你好")

        # Sidebar link appears on both /dashboard/librarian and /dashboard/admin,
        # and /dashboard/admin no longer embeds the radar panel directly.
        lib_home = self.client.request("GET", "/dashboard/librarian", headers=self.lib_hdr)
        self.assertEqual(lib_home.status_code, 200)
        self.assertIn(f'href="{FLOW_PAGE_PATH}"', lib_home.text)

        admin_home = self.client.request("GET", "/dashboard/admin", headers=self.admin_hdr)
        self.assertEqual(admin_home.status_code, 200)
        self.assertIn(f'href="{FLOW_PAGE_PATH}"', admin_home.text)
        self.assertNotIn("flow-radar-panel", admin_home.text)


if __name__ == "__main__":
    unittest.main()
