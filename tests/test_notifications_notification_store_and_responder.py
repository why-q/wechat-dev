from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from support_backend import SupportPipeline, SupportStore
from support_backend.filters import FilterDecision
from support_backend.presets import PresetCatalog
from support_backend.responder import SupportResponder

class NotificationStoreAndResponderTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.store = SupportStore(Path(self.tempdir.name) / "support.sqlite")

    def tearDown(self):
        self.store.close()
        self.tempdir.cleanup()

    def test_incremental_poll_fallback_emergency_followup_and_ack_exclusion(self):
        # Initial empty poll
        init = self.store.poll_manual_reply_notifications(after_id=None)
        self.assertEqual(init["latest_id"], 0)
        self.assertEqual(init["open_count"], 0)
        self.assertEqual(init["items"], [])

        # Historical case before client connects
        old_case = self.store.create_staff_case(
            account_id="acct-1",
            reader_id="secret-openid-old",
            summary="历史遗留问题",
            latest_message="历史遗留问题详情",
        )
        # Bootstrap without after_id should not flood historical items
        boot = self.store.poll_manual_reply_notifications(after_id=None)
        self.assertGreater(boot["latest_id"], 0)
        self.assertEqual(boot["open_count"], 1)
        self.assertEqual(boot["todo_count"], 1)
        self.assertEqual(boot["emergency_count"], 0)
        self.assertEqual(boot["items"], [])
        cursor = boot["latest_id"]

        # New fallback case via triage_runs + staff_cases
        ing = self.store.ingest_event(
            {
                "to_user": "acct-1",
                "from_user": "secret-openid-fallback",
                "msg_type": "text",
                "msg_id": "msg-fb-1",
                "content": "静音舱为什么预约不了？一直报错 500",
            },
            FilterDecision(category="question", reason="normal", normalized_text="静音舱为什么预约不了？一直报错 500"),
        )
        assert ing.batch is not None
        fb_case = self.store.create_staff_case(
            account_id="acct-1",
            reader_id="secret-openid-fallback",
            summary="静音舱预约报错",
            latest_message="静音舱为什么预约不了？一直报错 500",
            source_batch_id=ing.batch.batch_id,
            source_event_seq=ing.seq,
        )
        self.store.record_triage_run(
            batch_id=ing.batch.batch_id,
            account_id="acct-1",
            reader_id="secret-openid-fallback",
            generation=1,
            clarified_already=False,
            stage_path="tier2_fallback",
            reply_preview="已转人工处理",
            staff_case_id=fb_case.case_id,
        )

        # New emergency case
        self.store.ingest_event(
            {
                "to_user": "acct-1",
                "from_user": "secret-openid-emg",
                "msg_type": "text",
                "msg_id": "msg-emg-1",
                "content": "四楼电梯突然卡住了，请立刻派人来！",
            },
            FilterDecision(category="emergency", reason="emergency_keyword", normalized_text="四楼电梯突然卡住了，请立刻派人来！"),
        )

        # Mark old_case as replied, then auto-close via reader ack -> MUST NOT trigger alert
        self.store.mark_staff_case_replied(old_case.case_id, reply_content="已处理完毕", operator_username="admin")
        self.store.close_replied_staff_case_on_ack(old_case.case_id, ack_text="谢谢老师")

        polled = self.store.poll_manual_reply_notifications(after_id=cursor)
        self.assertEqual(polled["open_count"], 2)
        self.assertEqual(polled["emergency_count"], 1)
        self.assertEqual(polled["todo_count"], 1)
        self.assertEqual(len(polled["items"]), 2)

        fb_item, emg_item = polled["items"]
        self.assertEqual(fb_item["case_id"], fb_case.case_id)
        self.assertEqual(fb_item["reason_code"], "fallback")
        self.assertEqual(fb_item["reason_label"], "需人工解答")
        self.assertEqual(fb_item["stage_path"], "tier2_fallback")
        self.assertIn(
            fb_item["target_url"],
            (
                f"/dashboard/librarian?view=cases#case-{fb_case.case_id}",
                f"/dashboard/librarian?view=cases&focus_case={fb_case.case_id}#case-{fb_case.case_id}",
            ),
        )
        self.assertIn("静音舱", fb_item["message_preview"])

        self.assertEqual(emg_item["reason_code"], "emergency")
        self.assertEqual(emg_item["reason_label"], "紧急事项")

        # Strict PII check: never expose reader_id or account_id anywhere in payload
        serialized = json.dumps(polled, ensure_ascii=False)
        self.assertNotIn("secret-openid", serialized)
        self.assertNotIn("acct-1", serialized)

        # Advance cursor -> empty on repeat poll
        cursor = polled["latest_id"]
        again = self.store.poll_manual_reply_notifications(after_id=cursor)
        self.assertEqual(again["items"], [])

        # Staff replies to fb_case (status -> replied), then reader follows up (status -> open)
        self.store.mark_staff_case_replied(fb_case.case_id, reply_content="请提供学号", operator_username="admin")
        self.store.append_followup_to_staff_case(
            fb_case.case_id,
            merged_text="我的学号是 20240001，现在还是进不去",
        )
        followup_poll = self.store.poll_manual_reply_notifications(after_id=cursor)
        self.assertEqual(len(followup_poll["items"]), 1)
        fu_item = followup_poll["items"][0]
        self.assertEqual(fu_item["case_id"], fb_case.case_id)
        self.assertEqual(fu_item["reason_code"], "followup")
        self.assertEqual(fu_item["reason_label"], "读者追问")

    def test_responder_tier2_fallback_produces_notification(self):
        self.store.merge_enabled = False
        boot = self.store.poll_manual_reply_notifications(after_id=None)
        cursor = boot["latest_id"]

        responder = SupportResponder(
            store=self.store,
            preset_catalog=PresetCatalog([]),
            decision_client=None,
            knowledge_responder=None,
        )
        pipeline = SupportPipeline(
            self.store,
            auto_reply_enabled=False,
            triage_fn=responder.triage,
        )
        pipeline.commit_handler = lambda outcome, plan: responder.apply_committed_plan(
            outcome,
            plan,
            deliver_reply_fn=pipeline.deliver_reply,
        )

        async def _run():
            await pipeline.start()
            try:
                res = pipeline.ingest_sync(
                    {
                        "to_user": "acct-live",
                        "from_user": "openid-reader-99",
                        "msg_type": "text",
                        "msg_id": "msg-fallback-e2e",
                        "content": "我想咨询一个语料里没有的新设备预约流程",
                    }
                )
                await pipeline.process_ingest_side_effects(res, {"to_user": "acct-live", "from_user": "openid-reader-99"})
                await pipeline.wait_for_idle()
            finally:
                await pipeline.stop()

        asyncio.run(_run())

        polled = self.store.poll_manual_reply_notifications(after_id=cursor)
        self.assertEqual(polled["open_count"], 1)
        self.assertEqual(len(polled["items"]), 1)
        self.assertEqual(polled["items"][0]["reason_code"], "fallback")
        self.assertEqual(polled["items"][0]["reason_label"], "需人工解答")
        self.assertNotIn("openid-reader-99", json.dumps(polled, ensure_ascii=False))

    def test_inbound_message_poll_filters_events_masks_gray_enroll_and_paginates(self):
        init = self.store.poll_inbound_message_notifications(after_seq=None)
        self.assertEqual(init["latest_seq"], 0)
        self.assertEqual(init["items"], [])
        self.assertFalse(init["has_more"])

        # An old reader message still sets the bootstrap cursor after a week of inactivity.
        historical_epoch = 1_700_000_000.0
        historical = self.store.ingest_event(
            {
                "to_user": "acct-1",
                "from_user": "secret-openid-hist",
                "msg_type": "text",
                "msg_id": "msg-hist-1",
                "content": "历史消息",
            },
            FilterDecision(category="question", reason="normal", normalized_text="历史消息"),
            received_at_epoch=historical_epoch,
        )
        self.store.ingest_event(
            {
                "to_user": "acct-1",
                "from_user": "secret-openid-hist",
                "msg_type": "event",
                "event": "VIEW",
                "content": "",
            },
            FilterDecision(category="event", reason="event_push", normalized_text=""),
        )
        boot = self.store.poll_inbound_message_notifications(after_seq=None, now_epoch=historical_epoch + 8 * 86400)
        self.assertEqual(boot["latest_seq"], historical.seq)
        self.assertEqual(boot["items"], [])
        cursor = boot["latest_seq"]

        # New WeChat menu event -> MUST be excluded
        self.store.ingest_event(
            {
                "to_user": "acct-1",
                "from_user": "secret-openid-menu",
                "msg_type": "event",
                "event": "VIEW",
                "content": "",
            },
            FilterDecision(category="event", reason="event_push", normalized_text=""),
        )
        # 1) Regular text question
        q_ing = self.store.ingest_event(
            {
                "to_user": "acct-1",
                "from_user": "secret-openid-q",
                "msg_type": "text",
                "msg_id": "msg-inb-1",
                "content": "请问图书馆周末几点闭馆？",
            },
            FilterDecision(category="question", reason="normal", normalized_text="请问图书馆周末几点闭馆？"),
        )
        # 2) Gray enroll secret -> content MUST be masked
        self.store.ingest_event(
            {
                "to_user": "acct-1",
                "from_user": "secret-openid-gray",
                "msg_type": "text",
                "msg_id": "msg-inb-2",
                "content": "TOP_SECRET_GRAY_PASSPHRASE_2026",
            },
            FilterDecision(category="gray_enroll", reason="gray_enroll_keyword", normalized_text=""),
        )
        # 3) Non-text image message
        self.store.ingest_event(
            {
                "to_user": "acct-1",
                "from_user": "secret-openid-img",
                "msg_type": "image",
                "msg_id": "msg-inb-3",
                "content": "",
            },
            FilterDecision(category="unsupported", reason="non_text", normalized_text=""),
        )
        # 4) Emergency message (creates staff_case atomically)
        emg_ing = self.store.ingest_event(
            {
                "to_user": "acct-1",
                "from_user": "secret-openid-emg",
                "msg_type": "text",
                "msg_id": "msg-inb-4",
                "content": "三楼漏水了请尽快处理",
            },
            FilterDecision(category="emergency", reason="emergency_keyword", normalized_text="三楼漏水了请尽快处理"),
        )

        # Paginate 2 at a time
        page1 = self.store.poll_inbound_message_notifications(after_seq=cursor, limit=2)
        self.assertTrue(page1["has_more"])
        self.assertEqual(len(page1["items"]), 2)
        self.assertEqual(page1["latest_seq"], page1["items"][-1]["seq"])

        page2 = self.store.poll_inbound_message_notifications(after_seq=page1["latest_seq"], limit=2)
        self.assertFalse(page2["has_more"])
        self.assertEqual(len(page2["items"]), 2)

        all_items = page1["items"] + page2["items"]
        self.assertEqual(
            [(it["reason_code"], it["reason_label"]) for it in all_items],
            [
                ("inbound", "新私信"),
                ("gray_enroll", "测试名单"),
                ("media", "图片消息"),
                ("emergency", "紧急私信"),
            ],
        )
        self.assertEqual(all_items[0]["target_url"], f"/dashboard/librarian?view=inbox#inbox-{q_ing.seq}")
        self.assertEqual(all_items[1]["message_preview"], "测试名单口令消息，内容不展示")
        self.assertEqual(all_items[2]["message_preview"], "[图片消息]")
        self.assertEqual(all_items[3]["staff_case_id"], emg_ing.staff_case_id)
        self.assertEqual(
            all_items[3]["target_url"],
            f"/dashboard/librarian?view=cases&focus_case={emg_ing.staff_case_id}#case-{emg_ing.staff_case_id}",
        )

        # Strict PII & secret redaction check
        serialized = json.dumps({"p1": page1, "p2": page2}, ensure_ascii=False)
        self.assertNotIn("secret-openid", serialized)
        self.assertNotIn("acct-1", serialized)
        self.assertNotIn("TOP_SECRET_GRAY_PASSPHRASE_2026", serialized)

        # Next poll after page2 is empty
        empty_next = self.store.poll_inbound_message_notifications(after_seq=page2["latest_seq"])
        self.assertEqual(empty_next["items"], [])
        self.assertFalse(empty_next["has_more"])

if __name__ == "__main__":
    unittest.main()
