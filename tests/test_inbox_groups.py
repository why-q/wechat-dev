from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from support_backend.db import SupportStore
from support_backend.filters import classify_message


class InboxGroupProjectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now = [1_800_000_000.0]
        self.store = SupportStore(Path(self.temp.name) / "inbox.db", clock=lambda: self.now[0])
        self.addCleanup(self.store.close)

    def ingest(self, account: str, reader: str, content: str):
        self.now[0] += 1
        return self.store.ingest_event(
            {
                "transport": "cloud",
                "msg_type": "text",
                "event": "",
                "msg_id": f"{account}-{reader}-{self.now[0]}",
                "from_user": reader,
                "to_user": account,
                "content": content,
                "create_time": str(int(self.now[0])),
            },
            classify_message(msg_type="text", content=content),
            client_ip="",
        )

    def test_grouped_count_and_pages_preserve_batch_scope_and_raw_compatibility(self):
        first = self.ingest("library", "reader", "图书可以续借几次？")
        second = self.ingest("library", "reader", "续借需要带证件吗？")
        other_account = self.ingest("branch", "reader", "分馆也能续借吗？")
        other_reader = self.ingest("library", "another-reader", "电子书怎么借？")
        unbatched = self.ingest("library", "greeter", "你好")
        self.assertEqual(first.batch.batch_id, second.batch.batch_id)
        self.assertIsNotNone(other_account.batch)
        self.assertIsNotNone(other_reader.batch)
        self.assertNotEqual(other_account.batch.batch_id, other_reader.batch.batch_id)

        self.assertEqual(self.store.count_librarian_inbox(), 5)
        self.assertEqual(self.store.count_librarian_inbox(group_batches=True), 4)
        rows = self.store.list_librarian_inbox(group_batches=True, limit=20)
        self.assertEqual([row["seq"] for row in rows], sorted([second.seq, other_account.seq, other_reader.seq, unbatched.seq], reverse=True))
        first_group = next(row for row in rows if row["seq"] == second.seq)
        self.assertEqual(first_group["message_count"], 2)
        self.assertEqual(first_group["content"], "图书可以续借几次？\n续借需要带证件吗？")
        self.assertEqual([message["seq"] for message in first_group["messages"]], [first.seq, second.seq])
        self.assertNotIn("messages", next(row for row in rows if row["seq"] == unbatched.seq))
        self.assertEqual(self.store.list_librarian_inbox(limit=20), self.store.list_librarian_inbox(group_batches=False, limit=20))

        page = self.store.list_librarian_inbox(group_batches=True, limit=1, offset=1)
        self.assertEqual(len(page), 1)
        self.assertEqual(page[0]["message_count"], 1)
        self.assertEqual(self.store.list_librarian_inbox(group_batches=True, before=unbatched.seq, limit=20)[0]["seq"], other_reader.seq)
        bounded = self.store.list_librarian_inbox(group_batches=True, through_seq=first.seq, limit=20)
        self.assertEqual(len(bounded), 1)
        bounded_first = bounded[0]
        self.assertEqual(bounded_first["message_count"], 1)

    def test_grouped_reply_logs_dedupe_and_filter_waits_for_every_member(self):
        first = self.ingest("library", "reader", "图书可以续借几次？")
        second = self.ingest("library", "reader", "续借需要带证件吗？")
        batch_id = first.batch.batch_id
        self.assertEqual(second.batch.batch_id, batch_id)
        draft_id = self.store.record_outbound_reply(
            account_id="library",
            reader_id="reader",
            trigger_kind="tier2_short",
            trigger_ref_id=batch_id,
            content="草稿回复",
            delivery_mode="shadow",
            status="shadow",
            now_epoch=self.now[0] + 1,
        )
        self.store.record_outbound_reply(
            account_id="library",
            reader_id="reader",
            trigger_kind="staff_feedback_receipt",
            trigger_ref_id=first.seq,
            content="已收到反馈",
            delivery_mode="direct_https",
            status="sent",
            now_epoch=self.now[0] + 2,
        )

        row = self.store.list_librarian_inbox(group_batches=True)[0]
        self.assertEqual(row["message_count"], 2)
        self.assertEqual(len(row["auto_replies"]), 1)
        self.assertEqual(row["auto_replies"][0]["reply_id"], draft_id)
        self.assertFalse(row["auto_replied"])
        self.assertEqual([message["staff_replied"] for message in row["messages"]], [True, False])
        self.assertEqual(self.store.count_librarian_inbox(group_batches=True, inbox_filter="hide_replied"), 1)

        self.store.record_outbound_reply(
            account_id="library",
            reader_id="reader",
            trigger_kind="tier2_short",
            trigger_ref_id=batch_id,
            content="已自动答复",
            delivery_mode="direct_https",
            status="sent",
            now_epoch=self.now[0] + 3,
        )
        self.assertEqual(self.store.count_librarian_inbox(group_batches=True, inbox_filter="unreplied"), 0)
        self.assertEqual(self.store.count_librarian_inbox(group_batches=True, inbox_filter="hide_replied"), 0)
        self.assertEqual(len(self.store.list_librarian_inbox(group_batches=True, inbox_filter="hide_replied")), 0)
        self.assertEqual(self.store.count_librarian_inbox(), 2)

    def test_mismatched_batch_owner_does_not_merge_other_account_event(self):
        first = self.ingest("library", "reader", "图书可以续借几次？")
        second = self.ingest("library", "reader", "续借需要带证件吗？")
        foreign = self.ingest("branch", "reader", "分馆也能续借吗？")
        self.assertEqual(first.batch.batch_id, second.batch.batch_id)
        with self.store._conn:
            self.store._conn.execute(
                "UPDATE inbound_events SET batch_id = ? WHERE seq = ?",
                (first.batch.batch_id, foreign.seq),
            )

        rows = self.store.list_librarian_inbox(group_batches=True, limit=20)
        first_group = next(row for row in rows if row["seq"] == second.seq)
        foreign_group = next(row for row in rows if row["seq"] == foreign.seq)
        self.assertEqual([message["seq"] for message in first_group["messages"]], [first.seq, second.seq])
        self.assertEqual(foreign_group["message_count"], 1)
        self.assertNotIn("messages", foreign_group)

    def test_history_action_metadata_is_opt_in_and_only_for_retained_reader_events(self):
        event = self.ingest("library", "reader", "你好")
        default_history = self.store.get_inbox_message_history(event.seq)
        action_history = self.store.get_inbox_message_history(event.seq, include_actions=True)
        self.assertNotIn("inbox_action", default_history["items"][0])
        reader_item = next(item for item in action_history["items"] if item["role"] == "reader")
        self.assertEqual(reader_item["inbox_action"]["can_manage"], True)
        self.assertEqual(reader_item["inbox_action"]["staff_case_id"], None)
        self.assertEqual(reader_item["inbox_action"]["feedback_id"], None)

        case_event = self.ingest("library", "case-reader", "图书可以续借几次？")
        case = self.store.create_staff_case(
            account_id="library",
            reader_id="case-reader",
            summary="核实借阅问题",
            latest_message="图书可以续借几次？",
            source_batch_id=case_event.batch.batch_id,
            source_event_seq=case_event.seq,
        )
        case_history = self.store.get_inbox_message_history(case_event.seq, include_actions=True)
        case_reader = next(item for item in case_history["items"] if item["role"] == "reader")
        self.assertFalse(case_reader["inbox_action"]["can_manage"])
        self.assertEqual(case_reader["inbox_action"]["staff_case_id"], case.case_id)


if __name__ == "__main__":
    unittest.main()
