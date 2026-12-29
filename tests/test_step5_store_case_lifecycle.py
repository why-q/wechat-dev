from __future__ import annotations

import unittest
from support_backend.db import SupportStore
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

class Step5StoreTestsCaseLifecycle(_Step5StoreTestsSupport):
    def test_reopen_recent_closed_staff_case_preserves_continuity_without_hijacking_new_topics(self):
        now = [1_800_000_000.0]
        store = SupportStore(self.db_path, clock=lambda: now[0])
        try:
            case = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_reader_cont",
                summary="静音舱怎么预约",
                latest_message="静音舱怎么预约？",
            )
            assert case is not None
            self._send_staff_case_reply(
                store,
                case,
                "静音舱可以通过图书馆微信小程序提前一天预约，每次最多2小时。",
                operator_username="test_lib",
            )
            self.assertTrue(
                store.append_staff_case_reply(case.case_id, "银杏服务台", operator_username="test_lib")
            )
            store.close_staff_case(case.case_id, resolution_note="已在工作台回复", closed_by="test_lib")
            self.assertEqual(len(store.list_staff_cases(status="open")), 0)

            # Distinct new topic must NOT reopen the closed silent-pod case.
            now[0] += 120.0
            unrelated = store.reopen_recent_closed_staff_case_if_matching(
                account_id="gh_lib",
                reader_id="o_reader_cont",
                merged_text="请问图书馆几点关门？",
            )
            self.assertIsNone(unrelated)
            self.assertEqual(len(store.list_staff_cases(status="open")), 0)

            # Enough topic overlap to reopen if the internal-only note were used for matching.
            self.assertIsNone(
                store.reopen_recent_closed_staff_case_if_matching(
                    account_id="gh_lib",
                    reader_id="o_reader_cont",
                    merged_text="银杏服务台在哪里？",
                )
            )

            # Follow-up referencing term from the librarian's reply ("小程序") reopens the SAME case!
            reopened = store.reopen_recent_closed_staff_case_if_matching(
                account_id="gh_lib",
                reader_id="o_reader_cont",
                merged_text="那个微信小程序叫什么名字呀？",
            )
            self.assertIsNotNone(reopened)
            assert reopened is not None
            self.assertEqual(reopened.case_id, case.case_id)
            self.assertEqual(reopened.status, "open")
            self.assertIsNone(reopened.closed_at_utc)

            open_cases = store.list_staff_cases(status="open")
            self.assertEqual(len(open_cases), 1)
            self.assertEqual(open_cases[0]["case_id"], case.case_id)
            self.assertGreaterEqual(len(open_cases[0]["messages"]), 3)
            self.assertEqual(open_cases[0]["messages"][-1]["content"], "那个微信小程序叫什么名字呀？")

            # After 48h (still inside 72h default reopen window), closed case IS reopened
            # (proving default_same_case_matcher no longer clips at 1800s).
            store.close_staff_case(case.case_id, resolution_note="已告知小程序名称", closed_by="test_lib")
            now[0] += 48 * 3600.0
            active_48h = store.get_latest_active_staff_case("gh_lib", "o_reader_cont")
            self.assertIsNotNone(active_48h)
            assert active_48h is not None
            self.assertEqual(active_48h["case_id"], case.case_id)
            self.assertEqual(active_48h["status"], "closed")
            self.assertIsNone(
                store.get_latest_active_staff_case("gh_lib", "o_reader_cont", closed_window_seconds=0.0)
            )

            reopened_48h = store.reopen_recent_closed_staff_case_if_matching(
                account_id="gh_lib",
                reader_id="o_reader_cont",
                merged_text="那个微信小程序还是找不到",
            )
            self.assertIsNotNone(reopened_48h)
            assert reopened_48h is not None
            self.assertEqual(reopened_48h.case_id, case.case_id)
            self.assertEqual(reopened_48h.status, "open")

            # After 73h (outside 72h default window), closed case is neither returned nor reopened.
            store.close_staff_case(case.case_id, resolution_note="已再次协助", closed_by="test_lib")
            now[0] += 73 * 3600.0
            self.assertIsNone(store.get_latest_active_staff_case("gh_lib", "o_reader_cont"))
            too_late = store.reopen_recent_closed_staff_case_if_matching(
                account_id="gh_lib",
                reader_id="o_reader_cont",
                merged_text="那个微信小程序还是找不到",
            )
            self.assertIsNone(too_late)
        finally:
            store.close()

    def test_replied_lifecycle_reader_ack_followup_and_timeout_auto_close(self):
        from support_backend.filters import is_reader_closing_ack

        self.assertTrue(is_reader_closing_ack("谢谢"))
        self.assertTrue(is_reader_closing_ack("好的，谢谢老师！"))
        self.assertTrue(is_reader_closing_ack("收到，明白了"))
        self.assertFalse(is_reader_closing_ack("谢谢，那周末也能预约吗？"))
        self.assertFalse(is_reader_closing_ack("静音舱怎么预约"))
        # Compound gratitude phrases must be classified as invalid (never trigger AI fallback or bogus staff cases)
        self.assertEqual(classify_message("text", "好的，谢谢").category, "invalid")
        self.assertEqual(classify_message("text", "好的谢谢").category, "invalid")
        self.assertEqual(classify_message("text", "收到，谢谢老师！").category, "invalid")
        self.assertEqual(classify_message("text", "谢谢，那周末也能预约吗？").category, "question")

        now = [1_800_000_000.0]
        store = SupportStore(self.db_path, clock=lambda: now[0], merge_enabled=True)
        try:
            # 1) Create case -> send reply -> follow-up flips replied -> open
            case1 = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_reader_lifecycle_1",
                summary="静音舱怎么预约",
                latest_message="静音舱怎么预约？",
            )
            assert case1 is not None
            self._send_staff_case_reply(
                store,
                case1,
                "静音舱可以通过图书馆微信小程序提前一天预约。",
                operator_username="lib_a",
            )
            self.assertEqual(len(store.list_staff_cases(status="open")), 0)
            self.assertEqual(len(store.list_staff_cases(status="replied")), 1)

            # Follow-up question from same reader matches replied case & reopens it back to open
            now[0] += 300.0
            ev_fu = store.ingest_event(
                {
                    "to_user": "gh_lib",
                    "from_user": "o_reader_lifecycle_1",
                    "msg_type": "text",
                    "msg_id": "m_fu_1",
                    "content": "那个微信小程序叫什么名字？",
                },
                classify_message("text", "那个微信小程序叫什么名字？"),
            )
            self.assertIsNotNone(ev_fu.batch)
            outcome = store.flush_batch(ev_fu.batch.batch_id)
            self.assertIsNotNone(outcome)
            assert outcome is not None
            self.assertEqual(outcome.route_stage, "staff_case_appended")
            self.assertEqual(outcome.staff_case_id, case1.case_id)
            open_cases = store.list_staff_cases(status="open")
            self.assertEqual(len(open_cases), 1)
            self.assertEqual(open_cases[0]["case_id"], case1.case_id)
            self.assertEqual(open_cases[0]["status"], "open")

            # 2) Reply again -> reader says "好的谢谢老师" -> auto-closes without creating triage batch
            now[0] += 60.0
            self._send_staff_case_reply(
                store,
                case1,
                "微信搜索汕头大学图书馆微服务小程序即可预约。",
                operator_username="lib_a",
            )
            self.assertEqual(len(store.list_staff_cases(status="replied")), 1)

            now[0] += 60.0
            ev_ack = store.ingest_event(
                {
                    "to_user": "gh_lib",
                    "from_user": "o_reader_lifecycle_1",
                    "msg_type": "text",
                    "msg_id": "m_ack_1",
                    "content": "好的，谢谢老师！",
                },
                classify_message("text", "好的，谢谢老师！"),
            )
            self.assertIsNone(ev_ack.batch)
            self.assertEqual(ev_ack.staff_case_id, case1.case_id)
            closed_list = store.list_staff_cases(status="closed")
            self.assertEqual(len(closed_list), 1)
            self.assertEqual(closed_list[0]["case_id"], case1.case_id)
            self.assertEqual(closed_list[0]["closed_by"], "auto:reader_ack")
            self.assertEqual(closed_list[0]["messages"][-1]["content"], "好的，谢谢老师！")

            # 3) Timeout auto-close after 24h with no reader reply
            case2 = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_reader_lifecycle_2",
                summary="研习室插座问题",
                latest_message="三楼研习室插座没电了",
            )
            assert case2 is not None
            self._send_staff_case_reply(
                store,
                case2,
                "已安排电工老师前往三楼研习室检查处理。",
                operator_username="lib_b",
            )
            # 12h later: still replied
            now[0] += 12 * 3600.0
            self.assertEqual(store.auto_close_stale_replied_cases(), 0)
            self.assertEqual(len(store.list_staff_cases(status="replied")), 1)

            # 25h later: auto-closed with closed_by='auto:timeout'
            now[0] += 13 * 3600.0
            self.assertEqual(store.auto_close_stale_replied_cases(), 1)
            self.assertEqual(len(store.list_staff_cases(status="replied")), 0)
            closed2 = next(c for c in store.list_staff_cases(status="closed") if c["case_id"] == case2.case_id)
            self.assertEqual(closed2["closed_by"], "auto:timeout")
        finally:
            store.close()

    def test_reopen_closed_case_clears_closed_by_and_resolution_note(self):
        clock = FakeClock(1_800_000_000.0)
        with SupportStore(self.db_path, clock=clock, merge_enabled=True) as store:
            # 1) reopen_recent_closed_staff_case_if_matching clears closed_by and resolution_note
            case1 = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_reopen_1",
                summary="静音舱预约",
                latest_message="静音舱怎么预约？",
            )
            store.close_staff_case(
                case1.case_id,
                resolution_note="已在工作台告知预约方式",
                closed_by="lib_zhang",
            )
            clock.advance(60.0)
            reopened1 = store.reopen_recent_closed_staff_case_if_matching(
                account_id="gh_lib",
                reader_id="o_reopen_1",
                merged_text="静音舱预约入口在哪？",
            )
            self.assertIsNotNone(reopened1)
            assert reopened1 is not None
            self.assertEqual(reopened1.status, "open")
            self.assertIsNone(reopened1.closed_at_utc)
            self.assertEqual(reopened1.closed_by, "")
            self.assertEqual(reopened1.resolution_note, "")

            # 2) append_followup_to_staff_case clears auto:timeout closed_by and resolution_note
            case2 = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_reopen_2",
                summary="研习室报修",
                latest_message="研习室空调不制冷",
            )
            store.mark_staff_case_replied(case2.case_id, "已报修后勤处理", operator_username="lib_li")
            clock.advance(25 * 3600.0)
            self.assertEqual(store.auto_close_stale_replied_cases(), 1)
            reopened2 = store.append_followup_to_staff_case(
                case2.case_id,
                merged_text="空调还是不制冷",
            )
            self.assertIsNotNone(reopened2)
            assert reopened2 is not None
            self.assertEqual(reopened2.status, "open")
            self.assertIsNone(reopened2.closed_at_utc)
            self.assertEqual(reopened2.closed_by, "")
            self.assertEqual(reopened2.resolution_note, "")

            # 3) Batch flush match (_commit_batch_locked) also clears stale closed_by / resolution_note
            case3 = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_reopen_3",
                summary="借书证挂失",
                latest_message="借书证丢了怎么办",
            )
            with store._conn:
                store._conn.execute(
                    "UPDATE staff_cases SET status = 'replied', closed_by = 'auto:timeout', resolution_note = '旧结案备注' WHERE case_id = ?",
                    (case3.case_id,),
                )
            clock.advance(60.0)
            ing = store.ingest_event(
                {
                    "to_user": "gh_lib",
                    "from_user": "o_reopen_3",
                    "msg_type": "text",
                    "msg_id": "m_reopen_3",
                    "content": "借书证挂失需要带身份证吗",
                },
                classify_message("text", "借书证挂失需要带身份证吗"),
            )
            assert ing.batch is not None
            outcome = store.flush_batch(ing.batch.batch_id)
            self.assertIsNotNone(outcome)
            assert outcome is not None
            self.assertEqual(outcome.staff_case_id, case3.case_id)
            case3_row = store.get_staff_case_with_messages(case3.case_id)
            self.assertIsNotNone(case3_row)
            assert case3_row is not None
            self.assertEqual(case3_row["status"], "open")
            self.assertIsNone(case3_row["closed_at_utc"])
            self.assertEqual(case3_row["closed_by"], "")
            self.assertEqual(case3_row["resolution_note"], "")

    def test_count_preset_drafts_by_status_open_todo_order_and_session_default(self):
        clock = FakeClock(1_800_000_000.0)
        with SupportStore(self.db_path, clock=clock) as store:
            # Empty draft counts
            self.assertEqual(
                store.count_preset_drafts_by_status(),
                {"draft": 0, "published": 0, "rejected": 0},
            )
            drafts = [
                store.create_preset_draft(
                    source_question=f"问题{i}",
                    staff_reply=f"回复{i}",
                    preset_id=f"p_{i}",
                    title=f"标题{i}",
                    body=f"正文{i}",
                    created_by="lib_a",
                )
                for i in range(6)
            ]
            store.mark_preset_draft_published(drafts[0]["draft_id"], reviewed_by="admin_a")
            store.reject_preset_draft(drafts[1]["draft_id"], reviewed_by="admin_a", reason="重复")
            store.reject_preset_draft(drafts[2]["draft_id"], reviewed_by="admin_a", reason="过时")
            self.assertEqual(
                store.count_preset_drafts_by_status(),
                {"draft": 3, "published": 1, "rejected": 2},
            )

            # Open non-emergency cases follow dashboard_librarian_analytics ordering (created_at_epoch ASC, case_id ASC)
            store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_e",
                summary="紧急电梯故障",
                latest_message="被困电梯",
                case_kind="emergency",
                now_epoch=clock.now - 500,
            )
            closed_c = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_closed",
                summary="已结案",
                latest_message="已解决",
                now_epoch=clock.now - 400,
            )
            store.close_staff_case(closed_c.case_id, closed_by="lib_a")
            replied_c = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_replied",
                summary="已回复",
                latest_message="待确认",
                now_epoch=clock.now - 300,
            )
            store.mark_staff_case_replied(replied_c.case_id, "已处理", operator_username="lib_a")

            c1 = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_1",
                summary="待办1",
                latest_message="问题1",
                now_epoch=clock.now + 100,
            )
            c2 = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_2",
                summary="待办2(同时间戳)",
                latest_message="问题2",
                now_epoch=clock.now + 100,
            )
            c3 = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_3",
                summary="待办3",
                latest_message="问题3",
                now_epoch=clock.now + 200,
            )

            self.assertFalse(hasattr(store, "find_open_case_rank"))
            analytics = store.dashboard_librarian_analytics(now_epoch=clock.now + 300)
            todo_ids = [item["case_id"] for item in analytics["open_todo"]]
            self.assertEqual(todo_ids, [c1.case_id, c2.case_id, c3.case_id])

            # dashboard_sessions.last_seen_epoch defaults to 0 when omitted
            with store._conn:
                store._conn.execute(
                    """
                    INSERT INTO dashboard_sessions(token_hash, username, role, created_at_epoch, expires_at_epoch)
                    VALUES ('tok_default_test', 'admin_a', 'admin', ?, ?)
                    """,
                    (clock.now, clock.now + 3600),
                )
            sess_row = store._conn.execute(
                "SELECT last_seen_epoch FROM dashboard_sessions WHERE token_hash = 'tok_default_test'"
            ).fetchone()
            self.assertEqual(float(sess_row["last_seen_epoch"]), 0.0)

    def test_get_latest_active_staff_case_priority_order_and_recent_messages_limit(self):
        clock = FakeClock(1_800_000_000.0)
        with SupportStore(self.db_path, clock=clock) as store:
            # Create closed case (newest), replied case (middle), open case (oldest) for same reader
            c_open = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_prio",
                summary="未回复旧工单",
                latest_message="问题1",
            )
            clock.advance(100)
            c_replied = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_prio",
                summary="已回复工单",
                latest_message="问题2",
            )
            store.mark_staff_case_replied(c_replied.case_id, "已回复内容", operator_username="lib_a")
            clock.advance(100)
            c_closed = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_prio",
                summary="最新已结案工单",
                latest_message="问题3",
            )
            for idx in range(4):
                store.record_outbound_reply(
                    account_id="gh_lib", reader_id="o_prio", trigger_kind="staff_case_reply",
                    trigger_ref_id=c_closed.case_id, content=f"回复{idx}", delivery_mode="direct_https", status="sent",
                    operator_username="lib_a",
                )
                store.append_staff_case_reply(c_closed.case_id, f"回复{idx}", operator_username="lib_a")
            store.close_staff_case(c_closed.case_id, closed_by="lib_a")

            # Priority 1: open beats newer replied & closed
            got = store.get_latest_active_staff_case("gh_lib", "o_prio")
            assert got is not None
            self.assertEqual(got["case_id"], c_open.case_id)
            self.assertEqual(got["status"], "open")

            # Close open case far in the past (80h ago) -> Priority 2: recent replied beats newer closed
            store.close_staff_case(c_open.case_id, closed_by="lib_a", now_epoch=clock.now - 80 * 3600.0)
            got2 = store.get_latest_active_staff_case("gh_lib", "o_prio")
            assert got2 is not None
            self.assertEqual(got2["case_id"], c_replied.case_id)
            self.assertEqual(got2["status"], "replied")

            # Advance 30h: replied (>24h) expires, closed (30h < 72h) is returned!
            clock.advance(30 * 3600.0)
            got3 = store.get_latest_active_staff_case("gh_lib", "o_prio", recent_messages_limit=2)
            assert got3 is not None
            self.assertEqual(got3["case_id"], c_closed.case_id)
            self.assertEqual(got3["status"], "closed")
            self.assertEqual(len(got3["recent_messages"]), 2)

            # Advance another 43h (73h total > 72h): returns None
            clock.advance(43 * 3600.0)
            self.assertIsNone(store.get_latest_active_staff_case("gh_lib", "o_prio"))

if __name__ == "__main__":
    unittest.main()
