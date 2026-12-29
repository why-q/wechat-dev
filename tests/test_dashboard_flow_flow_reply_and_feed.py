from __future__ import annotations

import json
import unittest
from urllib.parse import urlencode
from support_backend.auth import PERM_DRAFT_PRESET
from support_backend.dashboard_flow import (
    FLOW_FEED_PATH,
    FLOW_PAGE_PATH,
    FLOW_SCRIPT,
    FLOW_SCRIPT_SHA256,
    build_flow_feed_payload,
)
from support_backend.filters import FilterDecision, classify_message

if __package__:
    from tests._dashboard_flow_fixtures import (
        _DashboardFlowStoreAndRouteTestsSupport,
        _basic_auth,
    )
else:
    from _dashboard_flow_fixtures import (
        _DashboardFlowStoreAndRouteTestsSupport,
        _basic_auth,
    )

class DashboardFlowStoreAndRouteTests(_DashboardFlowStoreAndRouteTestsSupport):
    def test_flow_reply_keeps_full_paragraphs_and_recovers_legacy_preview(self) -> None:
        result = self.store.ingest_event(
            {"to_user": "gh_acc", "from_user": "reader", "msg_type": "text", "msg_id": "long", "content": "如何预约？"},
            FilterDecision(category="question", reason="valid_text", normalized_text="如何预约？"),
        )
        assert result.batch is not None
        batch_id = result.batch.batch_id
        reply = "研讨室预约规则。" * 64 + "\n\n末段 <说明>"
        for saved in (reply, reply[:160]):
            self.store.record_triage_run(
                batch_id=batch_id, account_id="gh_acc", reader_id="reader", generation=1,
                clarified_already=False, stage_path="tier2_long", reply_preview=saved,
            )
            if saved != reply:
                self.store.record_outbound_reply(
                    account_id="gh_acc", reader_id="reader", trigger_kind="tier2_long",
                    trigger_ref_id=batch_id, content=reply, delivery_mode="shadow", status="shadow",
                )
            feed = self.client.request("GET", FLOW_FEED_PATH, headers=self.admin_hdr)
            item = json.loads(feed.text)["items"][0]
            self.assertEqual(item["reply_text"], reply)
            self.assertEqual(item["reply_excerpt"], reply[:95] + "…")
            page = self.client.request("GET", FLOW_PAGE_PATH, headers=self.admin_hdr)
            self.assertIn("\n\n末段 &lt;说明&gt;", page.text)
            hidden = self.store.list_flow_events(include_content=False)["items"][0]
            self.assertEqual((hidden["reply_text"], hidden["reply_excerpt"]), ("", ""))

    def test_store_flow_events_rich_details_privacy_and_incremental_polling(self) -> None:
        self.store.merge_enabled = False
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

    def test_feed_pages_bursts_of_messages_and_triage_in_one_fixed_window(self) -> None:
        self.store.merge_enabled = False

        def ingest(msg_id, category="greeting", *, msg_type="text"):
            return self.store.ingest_event(
                {"to_user": "gh_synthetic", "from_user": msg_id, "msg_type": msg_type,
                 "event": "VIEW" if msg_type == "event" else "", "msg_id": msg_id, "content": msg_id},
                FilterDecision(category=category, reason="valid_text", normalized_text=msg_id),
            )

        def triage(event, stage="exact_alias"):
            assert event.batch is not None
            return self.store.record_triage_run(
                batch_id=event.batch.batch_id, account_id=event.batch.account_id,
                reader_id=event.batch.reader_id, generation=1, clarified_already=False, stage_path=stage,
            )

        def feed(**params):
            resp = self.client.request(
                "GET", f"{FLOW_FEED_PATH}?{urlencode({'limit': 20, **params})}", headers=self.admin_hdr,
            )
            self.assertEqual(resp.status_code, 200)
            return json.loads(resp.text)

        questions = [ingest(f"question-{i}", "question") for i in range(43)]
        history = feed()
        self.assertEqual([it["seq"] for it in history["items"]], [ev.seq for ev in questions[-20:]][::-1])
        self.assertEqual(history["counts"]["edges"]["e_in_flt"], len(questions))
        cursors = {"after_seq": history["latest_seq"], "after_run_id": history["latest_run_id"]}
        expected = {ev.seq: triage(ev) for ev in reversed(questions)}
        expected.update((ingest(f"hello-{i}").seq, None) for i in range(43))
        new_question = ingest("new-question", "question")
        expected[new_question.seq] = triage(new_question)
        ignored = ingest("menu-view", "unsupported", msg_type="event")

        first = feed(**cursors)
        self.assertTrue(first.get("has_more"))
        window = {"through_seq": first["latest_seq"], "through_run_id": first["latest_run_id"]}
        self.assertEqual(window, {"through_seq": new_question.seq, "through_run_id": expected[new_question.seq]})
        late = ingest("late-hello")
        late_run_id = triage(questions[-1], "tier2_short")

        rows = []
        page = first
        for offset in range(0, len(expected), 20):
            self.assertNotIn("counts", page)
            self.assertEqual((page["latest_seq"], page["latest_run_id"]), tuple(window.values()))
            self.assertEqual(len(page["items"]), min(20, len(expected) - offset))
            rows.extend((it["seq"], it["run_id"]) for it in page["items"])
            has_more = offset + 20 < len(expected)
            self.assertEqual(page["has_more"], has_more)
            if has_more:
                page = feed(**cursors, **window, page_after_seq=page["next_page_after_seq"])
        self.assertEqual(rows, sorted(expected.items()))
        self.assertNotIn(ignored.seq, dict(rows))

        next_poll = feed(after_seq=window["through_seq"], after_run_id=window["through_run_id"], limit=2)
        self.assertFalse(next_poll["has_more"])
        self.assertEqual(
            [(it["seq"], it["run_id"]) for it in next_poll["items"]],
            [(questions[-1].seq, late_run_id), (late.seq, None)],
        )
        empty = feed(after_seq=late.seq, after_run_id=late_run_id)
        self.assertEqual((empty["items"], empty["has_more"]), ([], False))
        refreshed = feed()
        self.assertEqual(refreshed["counts"]["gates"]["gate_rag"], 1)
        # The shared inbound corridor counts both the late greeting and the additional triage run.
        self.assertEqual(refreshed["counts"]["edges"]["e_in_flt"], len(expected) + 2)
        light_history = feed(include_counts=0)
        self.assertNotIn("counts", light_history)
        self.assertEqual(light_history["items"], refreshed["items"])

    def test_explicit_handoff_shows_its_unconfirmed_ack_without_assigning_it_to_followup(self) -> None:
        self.store.ingest_event(
            {"to_user": "gh_acc", "from_user": "o_reader", "msg_type": "text", "msg_id": "issue", "content": "借阅记录有误"},
            classify_message("text", "借阅记录有误"),
        )
        first = self.store.ingest_event(
            {"to_user": "gh_acc", "from_user": "o_reader", "msg_type": "text", "msg_id": "ask-staff", "content": "人工"},
            classify_message("text", "人工"),
        )
        followup = self.store.ingest_event(
            {"to_user": "gh_acc", "from_user": "o_reader", "msg_type": "text", "msg_id": "add-detail", "content": "借阅记录还是有误"},
            classify_message("text", "借阅记录还是有误"),
        )
        outcome = self.store.flush_batch(followup.batch.batch_id)
        self.assertEqual(outcome.staff_case_id, first.staff_case_id)
        self.store.record_outbound_reply(
            account_id="gh_acc", reader_id="o_reader", trigger_kind="fallback_staff",
            trigger_ref_id=first.staff_case_id, content="已转人工", delivery_mode="direct_https", status="unknown",
        )
        flights = build_flow_feed_payload(self.store.list_flow_events())["items"]
        by_seq = {item["seq"]: item for item in flights}
        self.assertEqual(by_seq[first.seq]["gate_id"], "gate_staff")
        self.assertEqual(by_seq[first.seq]["outbound_label"], "发送结果未确认")
        self.assertEqual(by_seq[followup.seq]["gate_id"], "gate_staff")
        self.assertEqual(by_seq[followup.seq]["outbound_status"], "")

    def test_flow_uses_linked_outbound_status_for_the_current_triage_run(self) -> None:
        event = self.store.ingest_event(
            {"to_user": "gh_acc", "from_user": "o_reader", "msg_type": "text", "msg_id": "outbox-1", "content": "怎样预约研讨室"},
            FilterDecision(category="question", reason="valid_text", normalized_text="怎样预约研讨室"),
        )
        assert event.batch is not None
        batch_id = event.batch.batch_id
        self.store.flush_batch(batch_id)
        self.store.record_triage_run(
            batch_id=batch_id, account_id="gh_acc", reader_id="o_reader", generation=1,
            clarified_already=False, stage_path="tier2_short", reply_preview="可在线预约",
            outbound=("tier2_short", batch_id, event.seq),
        )
        # A legacy row sharing the trigger must not replace this run's own delivery status.
        self.store.record_outbound_reply(
            account_id="gh_acc", reader_id="o_reader", trigger_kind="tier2_short", trigger_ref_id=batch_id,
            content="旧回复", delivery_mode="direct_https", status="sent",
        )

        initial = build_flow_feed_payload(self.store.list_flow_events())["items"][0]
        self.assertEqual(initial["outbound_status"], "pending")
        self.assertEqual(initial["outbound_label"], "待发送")
        self.assertEqual(initial["reply_text"], "可在线预约")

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
