from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from support_backend.dashboard_inbox import format_inbox_history_payload
from support_backend.db import SupportStore
from support_backend.filters import classify_message

if __package__:
    from tests._dashboard_inbox_fixtures import (
        _InboxProjectionTestsSupport,
    )
else:
    from _dashboard_inbox_fixtures import (
        _InboxProjectionTestsSupport,
    )

class InboxProjectionTestsHistoryChains(_InboxProjectionTestsSupport):
    def test_inbox_history_new_topic_only_returns_single_message_and_isolates_prior_topics(self):
        import json

        from support_backend.dashboard_inbox import format_inbox_history_payload

        now = [1_800_000_000.0]
        secret_reader = "o_secret_history_reader_99"
        secret_account = "gh_secret_acct_99"
        with tempfile.TemporaryDirectory() as temp:
            store = SupportStore(Path(temp) / "history_topics.db", clock=lambda: now[0])
            try:
                # 1) Earlier standalone topic (M0) + AI reply
                m0 = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "hist-m0",
                        "from_user": secret_reader,
                        "to_user": secret_account,
                        "content": "图书可以续借几次？",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="图书可以续借几次？"),
                    client_ip="",
                )
                assert m0.batch is not None
                store.commit_batch_generation(
                    m0.batch.batch_id,
                    m0.batch.generation,
                    route_stage="ready_for_triage",
                    now_epoch=now[0] + 1,
                )
                store.record_outbound_reply(
                    account_id=secret_account,
                    reader_id=secret_reader,
                    trigger_kind="preset_exact",
                    trigger_ref_id=m0.batch.batch_id,
                    content="普通图书可续借一次。",
                    delivery_mode="direct_https",
                    status="sent",
                    now_epoch=now[0] + 2,
                )

                # 2) Multi-turn staff case (M1 -> fallback -> staff reply -> M2 -> staff reply -> M3 ack close)
                now[0] += 60
                m1 = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "hist-m1",
                        "from_user": secret_reader,
                        "to_user": secret_account,
                        "content": "我的校园卡扣费有误，请帮查一下",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="我的校园卡扣费有误，请帮查一下"),
                    client_ip="",
                )
                assert m1.batch is not None
                store.commit_batch_generation(
                    m1.batch.batch_id,
                    m1.batch.generation,
                    route_stage="ready_for_triage",
                    now_epoch=now[0] + 0.5,
                )
                case = store.create_staff_case(
                    account_id=secret_account,
                    reader_id=secret_reader,
                    summary="校园卡扣费核查",
                    latest_message="我的校园卡扣费有误，请帮查一下",
                    source_batch_id=m1.batch.batch_id,
                    source_event_seq=m1.seq,
                    now_epoch=now[0] + 1,
                )
                store.record_outbound_reply(
                    account_id=secret_account,
                    reader_id=secret_reader,
                    trigger_kind="fallback_staff",
                    trigger_ref_id=case.case_id,
                    content="已为您转交馆员人工处理。",
                    delivery_mode="direct_https",
                    status="sent",
                    now_epoch=now[0] + 2,
                )
                now[0] += 30
                # Staff replies via case form -> written to BOTH outbound_replies AND staff_case_messages
                store.record_outbound_reply(
                    account_id=secret_account,
                    reader_id=secret_reader,
                    trigger_kind="staff_case_reply",
                    trigger_ref_id=case.case_id,
                    content="请提供您的学号以便核查。",
                    delivery_mode="direct_https",
                    status="sent",
                    operator_username="alice",
                    now_epoch=now[0],
                )
                store.mark_staff_case_replied(
                    case.case_id,
                    "请提供您的学号以便核查。",
                    operator_username="alice",
                    now_epoch=now[0] + 0.5,
                )

                now[0] += 60
                m2 = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "hist-m2",
                        "from_user": secret_reader,
                        "to_user": secret_account,
                        "content": "学号 2023001234",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="学号 2023001234"),
                    client_ip="",
                )
                assert m2.batch is not None
                store.commit_batch_generation(
                    m2.batch.batch_id,
                    m2.batch.generation,
                    route_stage="ready_for_triage",
                    now_epoch=now[0] + 0.5,
                )
                store.append_followup_to_staff_case(
                    case.case_id,
                    merged_text="学号 2023001234",
                    source_batch_id=m2.batch.batch_id,
                    source_event_seq=m2.seq,
                    now_epoch=now[0] + 1,
                )
                now[0] += 30
                # Staff replies via inbox form -> staff_dashboard_reply + mark_staff_case_replied
                store.record_outbound_reply(
                    account_id=secret_account,
                    reader_id=secret_reader,
                    trigger_kind="staff_dashboard_reply",
                    trigger_ref_id=m2.seq,
                    content="已核实并退回多扣费用。",
                    delivery_mode="direct_https",
                    status="sent",
                    operator_username="bob",
                    now_epoch=now[0],
                )
                store.mark_staff_case_replied(
                    case.case_id,
                    "已核实并退回多扣费用。",
                    operator_username="bob",
                    now_epoch=now[0] + 0.2,
                )

                now[0] += 40
                m3 = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "hist-m3",
                        "from_user": secret_reader,
                        "to_user": secret_account,
                        "content": "好的谢谢老师",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="好的谢谢老师"),
                    client_ip="",
                )
                # Closing ack auto-closes the replied case and links m3.staff_case_id == case.case_id
                self.assertEqual(m3.staff_case_id, case.case_id)

                # 3) Brand new unreplied topic from the SAME reader
                now[0] += 120
                m_new_only = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "hist-new-only",
                        "from_user": secret_reader,
                        "to_user": secret_account,
                        "content": "请问三楼自习室有电源插座吗？",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="请问三楼自习室有电源插座吗？"),
                    client_ip="",
                )
                assert m_new_only.batch is not None
                store.commit_batch_generation(
                    m_new_only.batch.batch_id,
                    m_new_only.batch.generation,
                    route_stage="ready_for_triage",
                    now_epoch=now[0] + 0.5,
                )

                # 4) Brand new AI-replied topic from the SAME reader
                now[0] += 120
                m_new_replied = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "hist-new-replied",
                        "from_user": secret_reader,
                        "to_user": secret_account,
                        "content": "周日几点闭馆？",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="周日几点闭馆？"),
                    client_ip="",
                )
                assert m_new_replied.batch is not None
                store.commit_batch_generation(
                    m_new_replied.batch.batch_id,
                    m_new_replied.batch.generation,
                    route_stage="ready_for_triage",
                    now_epoch=now[0] + 0.5,
                )
                store.record_outbound_reply(
                    account_id=secret_account,
                    reader_id=secret_reader,
                    trigger_kind="preset_exact",
                    trigger_ref_id=m_new_replied.batch.batch_id,
                    content="周日 22:00 闭馆。",
                    delivery_mode="direct_https",
                    status="sent",
                    now_epoch=now[0] + 1,
                )

                # A) Brand new unreplied topic -> literally ONLY this 1 record!
                h_only = format_inbox_history_payload(store.get_inbox_message_history(m_new_only.seq))  # type: ignore[arg-type]
                self.assertTrue(h_only["is_new_topic"])
                self.assertEqual(h_only["topic_kind"], "single")
                self.assertEqual(h_only["reader_message_count"], 1)
                self.assertEqual(h_only["total_items"], 1)
                self.assertEqual(len(h_only["items"]), 1)
                self.assertEqual(h_only["items"][0]["content"], "请问三楼自习室有电源插座吗？")
                self.assertTrue(h_only["items"][0]["is_current"])
                self.assertIn("仅此 1 条", h_only["summary_text"])
                self.assertNotIn(secret_reader, json.dumps(h_only, ensure_ascii=False))
                self.assertNotIn(secret_account, json.dumps(h_only, ensure_ascii=False))

                # B) Brand new replied topic -> ONLY this message + its own reply, isolated from old topics!
                h_new_rep = format_inbox_history_payload(store.get_inbox_message_history(m_new_replied.seq))  # type: ignore[arg-type]
                self.assertTrue(h_new_rep["is_new_topic"])
                self.assertEqual(h_new_rep["reader_message_count"], 1)
                self.assertEqual(
                    [(it["role"], it["content"]) for it in h_new_rep["items"]],
                    [
                        ("reader", "周日几点闭馆？"),
                        ("auto", "周日 22:00 闭馆。"),
                    ],
                )
                self.assertTrue(h_new_rep["items"][0]["is_current"])

                # C) Clicking ANY message in the multi-turn staff case returns the FULL deduplicated case timeline
                for clicked in (m1.seq, m2.seq, m3.seq):
                    h_case = format_inbox_history_payload(store.get_inbox_message_history(clicked))  # type: ignore[arg-type]
                    self.assertFalse(h_case["is_new_topic"])
                    self.assertEqual(h_case["topic_kind"], "staff_case")
                    self.assertEqual(h_case["reader_message_count"], 3)
                    self.assertEqual(h_case["case"]["case_id"], case.case_id)
                    self.assertEqual(h_case["case"]["status"], "closed")
                    self.assertEqual(
                        [(it["role"], it["content"]) for it in h_case["items"]],
                        [
                            ("reader", "我的校园卡扣费有误，请帮查一下"),
                            ("auto", "已为您转交馆员人工处理。"),
                            ("staff", "请提供您的学号以便核查。"),
                            ("reader", "学号 2023001234"),
                            ("staff", "已核实并退回多扣费用。"),
                            ("reader", "好的谢谢老师"),
                        ],
                    )
                    current_seqs = [it["seq"] for it in h_case["items"] if it["is_current"]]
                    self.assertEqual(current_seqs, [clicked])
                    serialized = json.dumps(h_case, ensure_ascii=False)
                    self.assertNotIn("图书可以续借几次", serialized)
                    self.assertNotIn("三楼自习室", serialized)
                    self.assertNotIn("周日几点闭馆", serialized)
                    self.assertNotIn(secret_reader, serialized)
                    self.assertNotIn(secret_account, serialized)
            finally:
                store.close()

    def test_inbox_history_clarification_chain_and_merged_batch(self):
        from support_backend.dashboard_inbox import format_inbox_history_payload

        now = [1_800_000_000.0]
        reader = "o_secret_clarify_reader"
        with tempfile.TemporaryDirectory() as temp:
            store = SupportStore(
                Path(temp) / "history_clarify.db",
                merge_enabled=True,
                clock=lambda: now[0],
            )
            try:
                # 1) Clarification 2-turn conversation without staff case
                c1 = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "cl-1",
                        "from_user": reader,
                        "to_user": "library",
                        "content": "预约",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="预约"),
                    client_ip="",
                )
                assert c1.batch is not None
                now[0] += 4
                store.flush_due_batches()
                store.record_outbound_reply(
                    account_id="library",
                    reader_id=reader,
                    trigger_kind="clarify",
                    trigger_ref_id=c1.batch.batch_id,
                    content="请问您想预约图书还是研讨室？",
                    delivery_mode="direct_https",
                    status="sent",
                    now_epoch=now[0] + 0.5,
                )

                now[0] += 10
                other_text = "请问今天几点闭馆？"
                other = store.ingest_event(
                    {"to_user": "library", "from_user": reader, "msg_type": "text", "msg_id": "cl-other",
                     "content": other_text},
                    classify_message("text", other_text),
                )
                assert other.batch is not None
                store.flush_batch(other.batch.batch_id)

                now[0] += 20
                c2 = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "cl-2",
                        "from_user": reader,
                        "to_user": "library",
                        "content": "研讨室",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="研讨室"),
                    client_ip="",
                )
                assert c2.batch is not None
                now[0] += 4
                store.flush_due_batches()
                store.record_triage_run(
                    batch_id=c2.batch.batch_id,
                    account_id="library",
                    reader_id=reader,
                    generation=1,
                    clarified_already=True,
                    stage_path="tier2_short",
                    now_epoch=now[0] + 0.5,
                )
                store.record_outbound_reply(
                    account_id="library",
                    reader_id=reader,
                    trigger_kind="tier2_short",
                    trigger_ref_id=c2.batch.batch_id,
                    content="研讨室可在公众号菜单提前预约。",
                    delivery_mode="direct_https",
                    status="sent",
                    now_epoch=now[0] + 1.0,
                )

                for clicked in (c1.seq, c2.seq):
                    h_cl = format_inbox_history_payload(store.get_inbox_message_history(clicked))  # type: ignore[arg-type]
                    self.assertFalse(h_cl["is_new_topic"])
                    self.assertEqual(h_cl["topic_kind"], "clarification")
                    self.assertEqual(h_cl["reader_message_count"], 2)
                    self.assertEqual(
                        [(it["role"], it["content"]) for it in h_cl["items"]],
                        [
                            ("reader", "预约"),
                            ("auto", "请问您想预约图书还是研讨室？"),
                            ("reader", "研讨室"),
                            ("auto", "研讨室可在公众号菜单提前预约。"),
                        ],
                    )
                    self.assertEqual([it["seq"] for it in h_cl["items"] if it["is_current"]], [clicked])

                h_other = format_inbox_history_payload(store.get_inbox_message_history(other.seq))  # type: ignore[arg-type]
                self.assertTrue(h_other["is_new_topic"])
                self.assertEqual([(it["role"], it["content"]) for it in h_other["items"]], [("reader", other_text)])

                # 2) A clarification followed by escalation remains visible in the case history.
                now[0] += 200
                e1 = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "ce-1",
                        "from_user": reader,
                        "to_user": "library",
                        "content": "那个刷不开",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="那个刷不开"),
                    client_ip="",
                )
                assert e1.batch is not None
                now[0] += 4
                store.flush_due_batches()
                store.record_outbound_reply(
                    account_id="library",
                    reader_id=reader,
                    trigger_kind="clarify",
                    trigger_ref_id=e1.batch.batch_id,
                    content="请问是闸机还是储物柜刷不开？",
                    delivery_mode="direct_https",
                    status="sent",
                    now_epoch=now[0] + 0.5,
                )

                now[0] += 20
                e2 = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "ce-2",
                        "from_user": reader,
                        "to_user": "library",
                        "content": "二楼东侧闸机刷不开校园卡",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="二楼东侧闸机刷不开校园卡"),
                    client_ip="",
                )
                assert e2.batch is not None
                now[0] += 4
                store.flush_due_batches()
                esc_case = store.create_staff_case(
                    account_id="library",
                    reader_id=reader,
                    summary="闸机刷卡异常",
                    latest_message="二楼东侧闸机刷不开校园卡",
                    source_batch_id=e2.batch.batch_id,
                    source_event_seq=e2.seq,
                    now_epoch=now[0] + 0.2,
                )
                store.record_triage_run(
                    batch_id=e2.batch.batch_id,
                    account_id="library",
                    reader_id=reader,
                    generation=1,
                    clarified_already=True,
                    stage_path="decision_staff",
                    staff_case_id=esc_case.case_id,
                    now_epoch=now[0] + 0.5,
                )
                store.record_outbound_reply(
                    account_id="library",
                    reader_id=reader,
                    trigger_kind="fallback_staff",
                    trigger_ref_id=esc_case.case_id,
                    content="已转交馆员处理。",
                    delivery_mode="direct_https",
                    status="sent",
                    now_epoch=now[0] + 1.0,
                )

                for clicked in (e1.seq, e2.seq):
                    h_esc = format_inbox_history_payload(store.get_inbox_message_history(clicked))  # type: ignore[arg-type]
                    self.assertFalse(h_esc["is_new_topic"])
                    self.assertEqual(h_esc["topic_kind"], "staff_case")
                    self.assertEqual(h_esc["reader_message_count"], 2)
                    self.assertEqual(
                        [(it["role"], it["content"]) for it in h_esc["items"]],
                        [
                            ("reader", "那个刷不开"),
                            ("auto", "请问是闸机还是储物柜刷不开？"),
                            ("reader", "二楼东侧闸机刷不开校园卡"),
                            ("auto", "已转交馆员处理。"),
                        ],
                    )

                # 3) Rapid multi-message burst merged into one batch
                now[0] += 300
                b1 = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "burst-1",
                        "from_user": reader,
                        "to_user": "library",
                        "content": "请问一下",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="请问一下"),
                    client_ip="",
                )
                now[0] += 1
                b2 = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "burst-2",
                        "from_user": reader,
                        "to_user": "library",
                        "content": "周末开馆时间是几点",
                        "create_time": str(int(now[0])),
                    },
                    classify_message(msg_type="text", content="周末开馆时间是几点"),
                    client_ip="",
                )
                assert b1.batch is not None and b2.batch is not None
                self.assertEqual(b1.batch.batch_id, b2.batch.batch_id)
                store.record_outbound_reply(
                    account_id="library",
                    reader_id=reader,
                    trigger_kind="preset_exact",
                    trigger_ref_id=b1.batch.batch_id,
                    content="周末 8:00-22:00 开馆。",
                    delivery_mode="direct_https",
                    status="sent",
                    now_epoch=now[0] + 4,
                )

                h_burst = format_inbox_history_payload(store.get_inbox_message_history(b2.seq))  # type: ignore[arg-type]
                self.assertFalse(h_burst["is_new_topic"])
                self.assertEqual(h_burst["topic_kind"], "merged_batch")
                self.assertEqual(h_burst["reader_message_count"], 2)
                self.assertEqual(
                    [(it["role"], it["content"]) for it in h_burst["items"]],
                    [
                        ("reader", "请问一下"),
                        ("reader", "周末开馆时间是几点"),
                        ("auto", "周末 8:00-22:00 开馆。"),
                    ],
                )
                self.assertEqual([it["seq"] for it in h_burst["items"] if it["is_current"]], [b2.seq])
            finally:
                store.close()

if __name__ == "__main__":
    unittest.main()
