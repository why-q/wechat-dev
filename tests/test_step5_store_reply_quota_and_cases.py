from __future__ import annotations

import json
import unittest
from support_backend.db import (
    WECHAT_INTERACTION_QUOTA_LIMIT,
    WECHAT_INTERACTION_WINDOW_SECONDS,
    SupportStore,
)
from support_backend.filters import classify_message

if __package__:
    from tests._step5_store_fixtures import (
        FakeClock,
        _Step5StoreTestsSupport,
    )
else:
    from _step5_store_fixtures import (
        FakeClock,
        _Step5StoreTestsSupport,
    )

class Step5StoreTestsReplyQuotaAndCases(_Step5StoreTestsSupport):
    def test_reader_reply_quota_window_exhaustion_and_menu_events(self):
        clock = FakeClock(1_800_000_000.0)
        store = SupportStore(self.db_path, clock=clock)
        try:
            # No inbound messages at all.
            q0 = store.get_reader_reply_quota("gh_lib", "o_reader_1")
            self.assertEqual(
                q0,
                {
                    "window_open": False,
                    "window_remaining_seconds": 0,
                    "sent_in_window": 0,
                    "quota_limit": WECHAT_INTERACTION_QUOTA_LIMIT,
                    "quota_remaining": 0,
                    "remaining_quota": 0,
                    "can_reply": False,
                    "blocked_reason": "no_inbound",
                },
            )
            self.assertNotIn("reader_id", q0)

            # Menu / subscribe events must NOT open the 48h reply window.
            store.ingest_event(
                {
                    "transport": "cloud",
                    "msg_type": "event",
                    "event": "CLICK",
                    "from_user": "o_reader_1",
                    "to_user": "gh_lib",
                    "content": "",
                },
                classify_message(msg_type="event", content="", event="CLICK"),
            )
            q_event = store.get_reader_reply_quota("gh_lib", "o_reader_1")
            self.assertFalse(q_event["can_reply"])
            self.assertEqual(q_event["blocked_reason"], "no_inbound")

            # Reader sends a real text message -> opens 48h window with 5/5 quota.
            ing = store.ingest_event(
                {
                    "transport": "cloud",
                    "msg_type": "text",
                    "event": "",
                    "msg_id": "m1",
                    "from_user": "o_reader_1",
                    "to_user": "gh_lib",
                    "content": "请问借书证丢了怎么办",
                },
                classify_message("text", "请问借书证丢了怎么办"),
            )
            q_fresh = store.get_reader_reply_quota("gh_lib", "o_reader_1")
            self.assertTrue(q_fresh["window_open"])
            self.assertEqual(q_fresh["window_remaining_seconds"], WECHAT_INTERACTION_WINDOW_SECONDS)
            self.assertEqual(q_fresh["sent_in_window"], 0)
            self.assertEqual(q_fresh["quota_remaining"], 5)
            self.assertTrue(q_fresh["can_reply"])
            self.assertEqual(q_fresh["blocked_reason"], "")

            # Shadow and failed replies leave the quota unchanged.
            store.record_outbound_reply(
                account_id="gh_lib",
                reader_id="o_reader_1",
                trigger_kind="staff_dashboard_reply",
                trigger_ref_id=ing.seq,
                content="shadow reply",
                delivery_mode="shadow",
                status="shadow",
                operator_username="lib_a",
            )
            store.record_outbound_reply(
                account_id="gh_lib",
                reader_id="o_reader_1",
                trigger_kind="staff_dashboard_reply",
                trigger_ref_id=ing.seq,
                content="failed reply",
                delivery_mode="live",
                status="failed",
                operator_username="lib_a",
            )
            self.assertEqual(store.get_reader_reply_quota("gh_lib", "o_reader_1")["sent_in_window"], 0)
            self.assertEqual(store.get_reader_reply_quota("gh_lib", "o_reader_1")["quota_remaining"], 5)

            # Send 5 successful replies -> exhausts 5/5 quota.
            for idx in range(5):
                clock.advance(10)
                store.record_outbound_reply(
                    account_id="gh_lib",
                    reader_id="o_reader_1",
                    trigger_kind="staff_dashboard_reply",
                    trigger_ref_id=ing.seq,
                    content=f"回复{idx + 1}",
                    delivery_mode="live",
                    status="sent",
                    operator_username="lib_a",
                )
            q_exhausted = store.get_reader_reply_quota("gh_lib", "o_reader_1")
            self.assertTrue(q_exhausted["window_open"])
            self.assertEqual(q_exhausted["sent_in_window"], 5)
            self.assertEqual(q_exhausted["quota_remaining"], 0)
            self.assertFalse(q_exhausted["can_reply"])
            self.assertEqual(q_exhausted["blocked_reason"], "quota_exhausted")

            # Verify inbox projects reply_quota & staff_replies without leaking reader_id.
            inbox = store.list_librarian_inbox(limit=10)
            self.assertEqual(len(inbox), 1)
            self.assertEqual(inbox[0]["reply_quota"]["blocked_reason"], "quota_exhausted")
            self.assertEqual(len(inbox[0]["staff_replies"]), 7)
            self.assertEqual(inbox[0]["staff_replies"][-1]["operator_username"], "lib_a")
            self.assertNotIn("reader_id", json.dumps(inbox, ensure_ascii=False))
            self.assertNotIn("o_reader_1", json.dumps(inbox, ensure_ascii=False))

            # Advance past 48h -> window_expired.
            clock.advance(WECHAT_INTERACTION_WINDOW_SECONDS)
            q_expired = store.get_reader_reply_quota("gh_lib", "o_reader_1")
            self.assertFalse(q_expired["window_open"])
            self.assertEqual(q_expired["window_remaining_seconds"], 0)
            self.assertFalse(q_expired["can_reply"])
            self.assertEqual(q_expired["blocked_reason"], "window_expired")

            # Target lookup helpers.
            ev_target = store.get_inbox_event_target(ing.seq)
            self.assertIsNotNone(ev_target)
            assert ev_target is not None
            self.assertEqual(ev_target["reader_id"], "o_reader_1")
            # Menu event seq must return None from get_inbox_event_target.
            self.assertIsNone(store.get_inbox_event_target(1))
        finally:
            store.close()

    def test_reader_reply_quota_reserves_unconfirmed_deliveries_until_next_message(self):
        clock = FakeClock()
        store = SupportStore(self.db_path, clock=clock)
        try:
            event = {
                "transport": "cloud",
                "msg_type": "text",
                "event": "",
                "msg_id": "m1",
                "from_user": "o_reader_1",
                "to_user": "gh_lib",
                "content": "如何续借？",
            }
            category = classify_message("text", event["content"])
            inbound = store.ingest_event(event, category)
            reply = {
                "account_id": "gh_lib",
                "reader_id": "o_reader_1",
                "trigger_kind": "staff_dashboard_reply",
                "trigger_ref_id": inbound.seq,
                "content": "请在借阅记录中续借。",
                "delivery_mode": "direct_https",
            }
            for _ in range(4):
                store.record_outbound_reply(**reply, status="sent")

            attempt = store.record_outbound_reply(**reply, status="sending")
            sending = store.get_reader_reply_quota("gh_lib", "o_reader_1")
            self.assertEqual(sending["sent_in_window"], 4)
            self.assertEqual(sending["remaining_quota"], 0)
            self.assertFalse(sending["can_reply"])

            self.assertTrue(store.finish_outbound_reply(attempt, status="failed"))
            failed = store.get_reader_reply_quota("gh_lib", "o_reader_1")
            self.assertEqual(failed["sent_in_window"], 4)
            self.assertEqual(failed["remaining_quota"], 1)
            self.assertTrue(failed["can_reply"])

            attempt = store.record_outbound_reply(**reply, status="sending")
            self.assertTrue(store.finish_outbound_reply(attempt, status="unknown"))
            unconfirmed = store.get_reader_reply_quota("gh_lib", "o_reader_1")
            self.assertEqual(unconfirmed["sent_in_window"], 4)
            self.assertEqual(unconfirmed["quota_remaining"], 0)
            self.assertEqual(unconfirmed["remaining_quota"], 0)
            self.assertFalse(unconfirmed["can_reply"])
            self.assertEqual(unconfirmed["blocked_reason"], "quota_exhausted")

            clock.advance(60)
            inbound = store.ingest_event({**event, "msg_id": "m2"}, category)
            fresh = store.get_reader_reply_quota("gh_lib", "o_reader_1")
            self.assertEqual(fresh["sent_in_window"], 0)
            self.assertEqual(fresh["remaining_quota"], 5)
            self.assertEqual(fresh["window_remaining_seconds"], WECHAT_INTERACTION_WINDOW_SECONDS)
            self.assertTrue(fresh["can_reply"])

            reply["trigger_ref_id"] = inbound.seq
            attempt = store.record_outbound_reply(**reply, status="sending")
            self.assertTrue(store.finish_outbound_reply(attempt, status="sent"))
            confirmed = store.get_reader_reply_quota("gh_lib", "o_reader_1")
            self.assertEqual(confirmed["sent_in_window"], 1)
            self.assertEqual(confirmed["remaining_quota"], 4)
        finally:
            store.close()

    def test_append_case_reply_open_and_closed_and_analytics_privacy(self):
        now_ep = self._epoch_utc8(2026, 11, 28, 15, 0)
        clock = FakeClock(now_ep)
        store = SupportStore(self.db_path, clock=clock)
        try:
            # Ingest reader messages so 48h window is open for both readers.
            store.ingest_event(
                {
                    "transport": "cloud",
                    "msg_type": "text",
                    "event": "",
                    "msg_id": "m_open",
                    "from_user": "o_secret_open",
                    "to_user": "gh_lib",
                    "content": "自习室门禁卡打不开",
                },
                classify_message("text", "自习室门禁卡打不开"),
                received_at_epoch=now_ep - 600,
            )
            store.ingest_event(
                {
                    "transport": "cloud",
                    "msg_type": "text",
                    "event": "",
                    "msg_id": "m_closed",
                    "from_user": "o_secret_closed",
                    "to_user": "gh_lib",
                    "content": "查收电子资源权限",
                },
                classify_message("text", "查收电子资源权限"),
                received_at_epoch=now_ep - 1800,
            )

            c_open = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_secret_open",
                summary="门禁问题",
                latest_message="自习室门禁卡打不开",
                now_epoch=now_ep - 600,
            )
            c_closed = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_secret_closed",
                summary="电子资源权限",
                latest_message="查收电子资源权限",
                now_epoch=now_ep - 1800,
            )
            store.close_staff_case(
                c_closed.case_id,
                resolution_note="已核对开通",
                closed_by="lib_li",
                now_epoch=now_ep - 1200,
            )

            # Append replies to BOTH open and closed cases.
            self.assertTrue(
                store.append_staff_case_reply(
                    c_open.case_id, "请到一楼总台刷新校园卡", operator_username="lib_zhang", now_epoch=now_ep - 300
                )
            )
            self.assertTrue(
                store.append_staff_case_reply(
                    c_closed.case_id, "补充说明：VPN 登录后即可访问", operator_username="lib_li", now_epoch=now_ep - 60
                )
            )
            self.assertFalse(store.append_staff_case_reply(999999, "不存在工单"))
            self.assertFalse(store.append_staff_case_reply(c_open.case_id, "   "))

            # Verify get_staff_case_target returns reader_id for backend sending.
            target = store.get_staff_case_target(c_closed.case_id)
            self.assertIsNotNone(target)
            assert target is not None
            self.assertEqual(target["reader_id"], "o_secret_closed")
            self.assertEqual(target["status"], "closed")

            # Default include_closed=False returns empty closed_cases.
            a_default = store.dashboard_librarian_analytics(now_epoch=now_ep)
            self.assertEqual(a_default["closed_cases"], [])
            self.assertEqual(len(a_default["open_todo"]), 1)
            self.assertTrue(a_default["open_todo"][0]["reply_quota"]["can_reply"])
            self.assertEqual(a_default["open_todo"][0]["messages"][-1]["operator_username"], "lib_zhang")

            # include_closed=True returns closed_cases with closed_by, messages, and reply_quota.
            a_full = store.dashboard_librarian_analytics(now_epoch=now_ep, include_closed=True)
            self.assertEqual(len(a_full["closed_cases"]), 1)
            cc = a_full["closed_cases"][0]
            self.assertEqual(cc["case_id"], c_closed.case_id)
            self.assertEqual(cc["status"], "closed")
            self.assertEqual(cc["closed_by"], "lib_li")
            self.assertEqual(cc["resolution_note"], "已核对开通")
            self.assertTrue(cc["reply_quota"]["can_reply"])
            self.assertEqual(len(cc["messages"]), 3)
            self.assertEqual(cc["messages"][-1]["content"], "补充说明：VPN 登录后即可访问")
            self.assertEqual(cc["messages"][-1]["operator_username"], "lib_li")

            # Zero reader_id / OpenID leakage in analytics payload!
            dumped = json.dumps(a_full, ensure_ascii=False)
            self.assertNotIn("reader_id", dumped)
            self.assertNotIn("o_secret_", dumped)
        finally:
            store.close()

if __name__ == "__main__":
    unittest.main()
