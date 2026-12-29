from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from support_backend import SupportStore
from support_backend.dashboard_flow import FLOW_FEED_PATH, FLOW_PAGE_PATH
from support_backend.filters import GRAY_ENROLL_ADDED_REPLY, FilterDecision, classify_message

if __package__:
    from tests._dashboard_flow_fixtures import (
        _DashboardFlowStoreAndRouteTestsSupport,
    )
else:
    from _dashboard_flow_fixtures import (
        _DashboardFlowStoreAndRouteTestsSupport,
    )

class DashboardFlowStoreAndRouteTestsEventCollisions(_DashboardFlowStoreAndRouteTestsSupport):
    def test_flow_events_outbound_collision_batch_vs_case_with_and_without_triage(self) -> None:
        # Scenario A: Reader A batch_id=1 (preset_exact, sent) collides with Reader B batch_id=2 / case_id=1
        # (decision_staff + fallback_staff, shadow), WITH triage_runs.
        a_res = self.store.ingest_event(
            {"to_user": "gh_x", "from_user": "o_reader_a", "msg_type": "text", "msg_id": "c-a1", "content": "图书续借"},
            FilterDecision(category="question", reason="valid_text", normalized_text="图书续借"),
        )
        assert a_res.batch is not None and a_res.batch.batch_id == 1
        self.store.record_triage_run(
            batch_id=1,
            account_id="gh_x",
            reader_id="o_reader_a",
            generation=1,
            clarified_already=False,
            stage_path="exact_alias",
            preset_id="renew",
            reply_preview="图书续借方法：登录读者证在线办理。",
        )
        self.store.record_outbound_reply(
            account_id="gh_x",
            reader_id="o_reader_a",
            trigger_kind="preset_exact",
            trigger_ref_id=1,
            content="图书续借方法：登录读者证在线办理。",
            delivery_mode="direct_https",
            status="sent",
        )

        b_res = self.store.ingest_event(
            {"to_user": "gh_x", "from_user": "o_reader_b", "msg_type": "text", "msg_id": "c-b1", "content": "我的账号扣费异常"},
            FilterDecision(category="question", reason="valid_text", normalized_text="我的账号扣费异常"),
        )
        assert b_res.batch is not None and b_res.batch.batch_id == 2
        case1 = self.store.create_staff_case(
            account_id="gh_x",
            reader_id="o_reader_b",
            summary="账号扣费异常",
            latest_message="我的账号扣费异常",
            source_batch_id=2,
            source_event_seq=b_res.seq,
        )
        self.assertEqual(case1.case_id, 1)
        self.store.record_triage_run(
            batch_id=2,
            account_id="gh_x",
            reader_id="o_reader_b",
            generation=1,
            clarified_already=False,
            stage_path="decision_staff",
            decision_route="staff_action",
            reply_preview="已为您转交人工馆员核查扣费记录。",
            staff_case_id=1,
        )
        self.store.record_outbound_reply(
            account_id="gh_x",
            reader_id="o_reader_b",
            trigger_kind="fallback_staff",
            trigger_ref_id=1,
            content="已为您转交人工馆员核查扣费记录。",
            delivery_mode="shadow",
            status="shadow",
        )

        # Scenario B: Same collision WITHOUT triage_runs (simulating _escalate_failed_batch) across two readers
        # AND for the same reader so neither cross-reader nor same-reader batch/case IDs can cross-contaminate.
        with tempfile.TemporaryDirectory() as tmp2:
            store2 = SupportStore(Path(tmp2) / "flow_escalate.sqlite")
            try:
                ra = store2.ingest_event(
                    {"to_user": "gh_x", "from_user": "o_ra_priv", "msg_type": "text", "msg_id": "e-a1", "content": "图书续借"},
                    FilterDecision(category="question", reason="valid_text", normalized_text="图书续借"),
                )
                assert ra.batch is not None and ra.batch.batch_id == 1
                store2.record_outbound_reply(
                    account_id="gh_x",
                    reader_id="o_ra_priv",
                    trigger_kind="preset_exact",
                    trigger_ref_id=1,
                    content="读者A的续借回复内容",
                    delivery_mode="direct_https",
                    status="sent",
                )
                rb = store2.ingest_event(
                    {"to_user": "gh_x", "from_user": "o_rb_priv", "msg_type": "text", "msg_id": "e-b1", "content": "扣费失败"},
                    FilterDecision(category="question", reason="valid_text", normalized_text="扣费失败"),
                )
                assert rb.batch is not None and rb.batch.batch_id == 2
                c1 = store2.create_staff_case(
                    account_id="gh_x",
                    reader_id="o_rb_priv",
                    summary="扣费失败",
                    latest_message="扣费失败",
                    source_batch_id=2,
                    source_event_seq=rb.seq,
                )
                self.assertEqual(c1.case_id, 1)
                store2.record_outbound_reply(
                    account_id="gh_x",
                    reader_id="o_rb_priv",
                    trigger_kind="fallback_tier2_error",
                    trigger_ref_id=1,
                    content="读者B的异常兜底提示",
                    delivery_mode="direct_https",
                    status="failed",
                )
                out2 = store2.list_flow_events(limit=20)
                serialized2 = json.dumps(out2, ensure_ascii=False)
                self.assertNotIn("gh_x", serialized2)
                self.assertNotIn("o_ra_priv", serialized2)
                self.assertNotIn("o_rb_priv", serialized2)
                by_seq2 = {it["seq"]: it for it in out2["items"]}
                self.assertEqual(by_seq2[ra.seq]["outbound_status"], "sent")
                self.assertEqual(by_seq2[ra.seq]["reply_text"], "读者A的续借回复内容")
                self.assertEqual(by_seq2[rb.seq]["outbound_status"], "failed")
                self.assertEqual(by_seq2[rb.seq]["reply_text"], "读者B的异常兜底提示")
            finally:
                store2.close()

        # Scenario C: Same reader owns both batch_id=1 (preset_exact, sent) and batch_id=2 / case_id=1
        # (escalated without triage_runs, fallback_tier2_error, shadow) -> namespace split keeps them distinct.
        with tempfile.TemporaryDirectory() as tmp3:
            store3 = SupportStore(Path(tmp3) / "flow_same_reader.sqlite", merge_enabled=True)
            try:
                m1 = store3.ingest_event(
                    {"to_user": "gh_x", "from_user": "o_same", "msg_type": "text", "msg_id": "sr1", "content": "图书续借"},
                    FilterDecision(category="question", reason="valid_text", normalized_text="图书续借"),
                )
                assert m1.batch is not None and m1.batch.batch_id == 1
                store3.record_outbound_reply(
                    account_id="gh_x",
                    reader_id="o_same",
                    trigger_kind="preset_exact",
                    trigger_ref_id=1,
                    content="同读者续借模板",
                    delivery_mode="direct_https",
                    status="sent",
                )
                store3.flush_batch(1)
                m2 = store3.ingest_event(
                    {"to_user": "gh_x", "from_user": "o_same", "msg_type": "text", "msg_id": "sr2", "content": "扣费异常"},
                    FilterDecision(category="question", reason="valid_text", normalized_text="扣费异常"),
                )
                assert m2.batch is not None and m2.batch.batch_id == 2
                sc1 = store3.create_staff_case(
                    account_id="gh_x",
                    reader_id="o_same",
                    summary="扣费异常",
                    latest_message="扣费异常",
                    source_batch_id=2,
                    source_event_seq=m2.seq,
                )
                self.assertEqual(sc1.case_id, 1)
                store3.record_outbound_reply(
                    account_id="gh_x",
                    reader_id="o_same",
                    trigger_kind="fallback_tier2_error",
                    trigger_ref_id=1,
                    content="同读者异常兜底提示",
                    delivery_mode="shadow",
                    status="shadow",
                )
                by_seq3 = {it["seq"]: it for it in store3.list_flow_events(limit=20)["items"]}
                self.assertEqual(by_seq3[m1.seq]["outbound_status"], "sent")
                self.assertEqual(by_seq3[m1.seq]["reply_text"], "同读者续借模板")
                self.assertEqual(by_seq3[m2.seq]["outbound_status"], "shadow")
                self.assertEqual(by_seq3[m2.seq]["reply_text"], "同读者异常兜底提示")
            finally:
                store3.close()

        out = self.store.list_flow_events(limit=20)
        serialized = json.dumps(out, ensure_ascii=False)
        self.assertNotIn("gh_x", serialized)
        self.assertNotIn("o_reader_a", serialized)
        self.assertNotIn("o_reader_b", serialized)
        by_seq = {it["seq"]: it for it in out["items"]}
        self.assertEqual(by_seq[a_res.seq]["outbound_status"], "sent")
        self.assertEqual(by_seq[a_res.seq]["outbound_mode"], "direct_https")
        self.assertEqual(by_seq[b_res.seq]["outbound_status"], "shadow")
        self.assertEqual(by_seq[b_res.seq]["outbound_mode"], "shadow")
        self.assertEqual(by_seq[b_res.seq]["reply_text"], "已为您转交人工馆员核查扣费记录。")

    def test_flow_events_outbound_collision_seq1_greeting_vs_batch1_unknown_and_decision_greeting(self) -> None:
        fixed_t = 1764720000.0
        # Case 1: seq=1 filter greeting ('sent') vs seq=2 batch_id=1 fallback_unknown ('shadow'),
        # even under identical timestamps and both before and after triage_runs.
        with tempfile.TemporaryDirectory() as tmp1:
            s1 = SupportStore(Path(tmp1) / "g_unknown.sqlite", clock=lambda: fixed_t)
            try:
                g1 = s1.ingest_event(
                    {"to_user": "gh_g", "from_user": "o_same_user", "msg_type": "text", "msg_id": "g1", "content": "你好"},
                    FilterDecision(category="greeting", reason="reader_greeting", normalized_text="你好"),
                )
                self.assertEqual(g1.seq, 1)
                s1.record_outbound_reply(
                    account_id="gh_g",
                    reader_id="o_same_user",
                    trigger_kind="greeting",
                    trigger_ref_id=1,
                    content="欢迎来到图书馆！",
                    delivery_mode="direct_https",
                    status="sent",
                )
                q1 = s1.ingest_event(
                    {"to_user": "gh_g", "from_user": "o_same_user", "msg_type": "text", "msg_id": "q1", "content": "火星门票多少钱"},
                    FilterDecision(category="question", reason="valid_text", normalized_text="火星门票多少钱"),
                )
                assert q1.batch is not None and q1.batch.batch_id == 1

                # While q1 is still in-flight (no outbound reply yet), it MUST NOT steal seq=1's filter greeting!
                inflight = {it["seq"]: it for it in s1.list_flow_events(limit=20)["items"]}
                self.assertEqual(inflight[g1.seq]["outbound_status"], "sent")
                self.assertEqual(inflight[q1.seq]["outbound_status"], "")
                self.assertEqual(inflight[q1.seq]["reply_text"], "")

                # Once batch_id=1 writes fallback_unknown ('shadow'), even before triage_runs it matches fallback_unknown.
                s1.record_outbound_reply(
                    account_id="gh_g",
                    reader_id="o_same_user",
                    trigger_kind="fallback_unknown",
                    trigger_ref_id=1,
                    content="该问题暂不在本馆服务范围内。",
                    delivery_mode="shadow",
                    status="shadow",
                )
                before_triage = {it["seq"]: it for it in s1.list_flow_events(limit=20)["items"]}
                self.assertEqual(before_triage[g1.seq]["outbound_status"], "sent")
                self.assertEqual(before_triage[g1.seq]["reply_text"], "欢迎来到图书馆！")
                self.assertEqual(before_triage[q1.seq]["outbound_status"], "shadow")
                self.assertEqual(before_triage[q1.seq]["reply_text"], "该问题暂不在本馆服务范围内。")

                s1.record_triage_run(
                    batch_id=1,
                    account_id="gh_g",
                    reader_id="o_same_user",
                    generation=1,
                    clarified_already=False,
                    stage_path="decision_unknown_fallback",
                    decision_route="unknown",
                    reply_preview="该问题暂不在本馆服务范围内。",
                )
                after_triage = {it["seq"]: it for it in s1.list_flow_events(limit=20)["items"]}
                self.assertEqual(after_triage[g1.seq]["outbound_status"], "sent")
                self.assertEqual(after_triage[q1.seq]["outbound_status"], "shadow")
            finally:
                s1.close()

        # Case 2: seq=1 filter greeting ('sent') vs seq=2 batch_id=1 decision_greeting ('shadow') for the SAME
        # reader under identical timestamps -> both ('greeting', 1) rows coexist without overwriting each other.
        with tempfile.TemporaryDirectory() as tmp2:
            s2 = SupportStore(Path(tmp2) / "g_decision.sqlite", clock=lambda: fixed_t)
            try:
                g1 = s2.ingest_event(
                    {"to_user": "gh_g", "from_user": "o_same_user", "msg_type": "text", "msg_id": "gd1", "content": "你好"},
                    FilterDecision(category="greeting", reason="reader_greeting", normalized_text="你好"),
                )
                self.assertEqual(g1.seq, 1)
                s2.record_outbound_reply(
                    account_id="gh_g",
                    reader_id="o_same_user",
                    trigger_kind="greeting",
                    trigger_ref_id=1,
                    content="前置过滤问候回复",
                    delivery_mode="direct_https",
                    status="sent",
                )
                q1 = s2.ingest_event(
                    {"to_user": "gh_g", "from_user": "o_same_user", "msg_type": "text", "msg_id": "gd2", "content": "哈喽呀同学"},
                    FilterDecision(category="question", reason="valid_text", normalized_text="哈喽呀同学"),
                )
                assert q1.batch is not None and q1.batch.batch_id == 1
                s2.record_triage_run(
                    batch_id=1,
                    account_id="gh_g",
                    reader_id="o_same_user",
                    generation=1,
                    clarified_already=False,
                    stage_path="decision_greeting",
                    decision_route="greeting",
                    reply_preview="决策问候回复",
                )
                s2.record_outbound_reply(
                    account_id="gh_g",
                    reader_id="o_same_user",
                    trigger_kind="greeting",
                    trigger_ref_id=1,
                    content="决策问候回复",
                    delivery_mode="shadow",
                    status="shadow",
                )
                rows = {it["seq"]: it for it in s2.list_flow_events(limit=20)["items"]}
                self.assertEqual(rows[g1.seq]["outbound_status"], "sent")
                self.assertEqual(rows[g1.seq]["reply_text"], "前置过滤问候回复")
                self.assertEqual(rows[q1.seq]["outbound_status"], "shadow")
                self.assertEqual(rows[q1.seq]["reply_text"], "决策问候回复")
            finally:
                s2.close()

    def test_flow_events_failed_batch_reply_escalated_to_staff_case_keeps_failed_status_even_after_reopen(self) -> None:
        now_t = [1764721000.0]
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SupportStore(Path(tmpdir) / "failed_escalate.sqlite", merge_enabled=True, clock=lambda: now_t[0])
            try:
                # 1) Failed tier2_short reply escalated via _escalate_failed_outbound (create_staff_case)
                q_rag = store.ingest_event(
                    {"to_user": "gh_f", "from_user": "o_rag_reader", "msg_type": "text", "msg_id": "fe1", "content": "研讨室预约流程"},
                    FilterDecision(category="question", reason="valid_text", normalized_text="研讨室预约流程"),
                )
                assert q_rag.batch is not None
                store.flush_batch(q_rag.batch.batch_id)
                store.record_triage_run(
                    batch_id=q_rag.batch.batch_id,
                    account_id="gh_f",
                    reader_id="o_rag_reader",
                    generation=1,
                    clarified_already=False,
                    stage_path="tier2_short",
                    decision_route="public_qa",
                    reply_preview="请在微信公众号菜单点击研讨室预约。",
                )
                store.record_outbound_reply(
                    account_id="gh_f",
                    reader_id="o_rag_reader",
                    trigger_kind="tier2_short",
                    trigger_ref_id=q_rag.batch.batch_id,
                    content="请在微信公众号菜单点击研讨室预约。",
                    delivery_mode="direct_https",
                    status="failed",
                    errcode=45015,
                    errmsg="response time out",
                )
                esc_case = store.create_staff_case(
                    account_id="gh_f",
                    reader_id="o_rag_reader",
                    summary="[自动回复送达失败:errcode_45015] 研讨室预约流程",
                    latest_message="研讨室预约流程",
                    source_batch_id=q_rag.batch.batch_id,
                    source_event_seq=q_rag.seq,
                    case_kind="staff_todo",
                )

                # 2) Failed exact_alias/preset_exact reply also escalated via create_staff_case
                q_pre = store.ingest_event(
                    {"to_user": "gh_f", "from_user": "o_pre_reader", "msg_type": "text", "msg_id": "fe2", "content": "开馆时间"},
                    FilterDecision(category="question", reason="valid_text", normalized_text="开馆时间"),
                )
                assert q_pre.batch is not None
                store.flush_batch(q_pre.batch.batch_id)
                store.record_triage_run(
                    batch_id=q_pre.batch.batch_id,
                    account_id="gh_f",
                    reader_id="o_pre_reader",
                    generation=1,
                    clarified_already=False,
                    stage_path="exact_alias",
                    preset_id="hours",
                    reply_preview="每日 08:00-22:30 开放。",
                )
                store.record_outbound_reply(
                    account_id="gh_f",
                    reader_id="o_pre_reader",
                    trigger_kind="preset_exact",
                    trigger_ref_id=q_pre.batch.batch_id,
                    content="每日 08:00-22:30 开放。",
                    delivery_mode="direct_https",
                    status="failed",
                )
                store.create_staff_case(
                    account_id="gh_f",
                    reader_id="o_pre_reader",
                    summary="[自动回复送达失败:rejected] 开馆时间",
                    latest_message="开馆时间",
                    source_batch_id=q_pre.batch.batch_id,
                    source_event_seq=q_pre.seq,
                    case_kind="staff_todo",
                )

                # Before any follow-up: both escalated failed batch replies MUST keep outbound_status == 'failed'
                before = {it["seq"]: it for it in store.list_flow_events(limit=20)["items"]}
                self.assertEqual(before[q_rag.seq]["outbound_status"], "failed")
                self.assertEqual(before[q_rag.seq]["staff_case_id"], esc_case.case_id)
                self.assertEqual(before[q_pre.seq]["outbound_status"], "failed")

                # 3) Silent follow-up appended while esc_case is open -> MUST stay '' even after later reopen
                now_t[0] += 10.0
                q_silent = store.ingest_event(
                    {"to_user": "gh_f", "from_user": "o_rag_reader", "msg_type": "text", "msg_id": "fe3", "content": "请问有人吗"},
                    FilterDecision(category="question", reason="valid_text", normalized_text="请问有人吗"),
                )
                assert q_silent.batch is not None
                store.flush_batch(q_silent.batch.batch_id)
                store.append_followup_to_staff_case(
                    esc_case.case_id,
                    merged_text="请问有人吗",
                    source_batch_id=q_silent.batch.batch_id,
                    source_event_seq=q_silent.seq,
                )
                store.record_triage_run(
                    batch_id=q_silent.batch.batch_id,
                    account_id="gh_f",
                    reader_id="o_rag_reader",
                    generation=1,
                    clarified_already=False,
                    stage_path="decision_case_followup",
                    decision_route="staff_action",
                    reply_preview="",
                    staff_case_id=esc_case.case_id,
                )

                # 4) Staff replies, then reader reopens esc_case triggering staff_case_reopened ('sent')
                now_t[0] += 10.0
                store.mark_staff_case_replied(esc_case.case_id, reply_content="已人工回复", operator_username="admin")
                now_t[0] += 10.0
                q_reopen = store.ingest_event(
                    {"to_user": "gh_f", "from_user": "o_rag_reader", "msg_type": "text", "msg_id": "fe4", "content": "还是预约不了"},
                    FilterDecision(category="question", reason="valid_text", normalized_text="还是预约不了"),
                )
                assert q_reopen.batch is not None
                store.flush_batch(q_reopen.batch.batch_id)
                store.append_followup_to_staff_case(
                    esc_case.case_id,
                    merged_text="还是预约不了",
                    source_batch_id=q_reopen.batch.batch_id,
                    source_event_seq=q_reopen.seq,
                )
                store.record_triage_run(
                    batch_id=q_reopen.batch.batch_id,
                    account_id="gh_f",
                    reader_id="o_rag_reader",
                    generation=1,
                    clarified_already=False,
                    stage_path="decision_case_followup",
                    decision_route="staff_action",
                    reply_preview="您的补充已记录并转交馆员继续跟进。",
                    staff_case_id=esc_case.case_id,
                )
                store.record_outbound_reply(
                    account_id="gh_f",
                    reader_id="o_rag_reader",
                    trigger_kind="staff_case_reopened",
                    trigger_ref_id=esc_case.case_id,
                    content="您的补充已记录并转交馆员继续跟进。",
                    delivery_mode="direct_https",
                    status="sent",
                )

                after = {it["seq"]: it for it in store.list_flow_events(limit=20)["items"]}
                self.assertEqual(after[q_rag.seq]["outbound_status"], "failed")
                self.assertEqual(after[q_pre.seq]["outbound_status"], "failed")
                self.assertEqual(after[q_silent.seq]["outbound_status"], "")
                self.assertEqual(after[q_reopen.seq]["outbound_status"], "sent")
            finally:
                store.close()

    def test_gray_enroll_secret_keyword_masked_in_flow_store_page_and_feed(self) -> None:
        secret_kw = "STU_BETA_2026"
        decision = classify_message("text", secret_kw, gray_enroll_keyword=secret_kw)
        self.assertEqual(decision.category, "gray_enroll")
        ev = self.store.ingest_event(
            {
                "to_user": "gh_acc",
                "from_user": "o_secret_gray_tester_1",
                "msg_type": "text",
                "msg_id": "m-gray-1",
                "content": secret_kw,
            },
            decision,
        )
        self.store.record_outbound_reply(
            account_id="gh_acc",
            reader_id="o_secret_gray_tester_1",
            trigger_kind="gray_enroll",
            trigger_ref_id=ev.seq,
            content=GRAY_ENROLL_ADDED_REPLY,
            delivery_mode="direct_https",
            status="sent",
        )

        raw_with_content = self.store.list_flow_events(limit=20, include_content=True)
        self.assertNotIn(secret_kw, json.dumps(raw_with_content, ensure_ascii=False))
        self.assertEqual(len(raw_with_content["items"]), 1)
        raw_item = raw_with_content["items"][0]
        self.assertEqual(raw_item["filter_category"], "gray_enroll")
        self.assertEqual(raw_item["message_text"], "灰度名单口令消息，内容不展示")
        self.assertEqual(raw_item["excerpt"], "灰度名单口令消息，内容不展示")
        self.assertEqual(raw_item["reply_text"], GRAY_ENROLL_ADDED_REPLY)

        raw_without_content = self.store.list_flow_events(limit=20, include_content=False)
        self.assertNotIn(secret_kw, json.dumps(raw_without_content, ensure_ascii=False))
        self.assertEqual(raw_without_content["items"][0]["message_text"], "")
        self.assertEqual(raw_without_content["items"][0]["excerpt"], "")

        for role_hdr in (self.lib_hdr, self.admin_hdr):
            page = self.client.request("GET", FLOW_PAGE_PATH, headers=role_hdr)
            self.assertEqual(page.status_code, 200)
            self.assertIn("灰度名单口令消息，内容不展示", page.text)
            self.assertNotIn(secret_kw, page.text)

            feed = self.client.request("GET", FLOW_FEED_PATH, headers=role_hdr)
            self.assertEqual(feed.status_code, 200)
            self.assertNotIn(secret_kw, feed.text)
            body = json.loads(feed.text)
            self.assertEqual(len(body["items"]), 1)
            self.assertEqual(body["items"][0]["filter_category"], "gray_enroll")
            self.assertEqual(body["items"][0]["message_text"], "灰度名单口令消息，内容不展示")
            self.assertEqual(body["items"][0]["excerpt"], "灰度名单口令消息，内容不展示")

if __name__ == "__main__":
    unittest.main()
