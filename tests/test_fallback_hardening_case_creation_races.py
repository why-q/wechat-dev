from __future__ import annotations

import asyncio
from contextlib import closing
import unittest
from unittest.mock import Mock, patch
from support_backend.db import SupportStore
from support_backend.filters import classify_message
from support_backend.pipeline import SupportPipeline
from support_backend.responder import FALLBACK_TEMPLATE_REPLY
from support_backend.schema import FlushOutcome

if __package__:
    from tests._fallback_hardening_fixtures import (
        _FallbackHardeningTestsSupport,
    )
else:
    from _fallback_hardening_fixtures import (
        _FallbackHardeningTestsSupport,
    )

class FallbackHardeningTestsCaseCreationRaces(_FallbackHardeningTestsSupport):
    def test_6_escalate_failed_batch_sends_fallback_reply_after_creating_case(self):
        store = SupportStore(self.db_path, merge_enabled=False)
        try:
            sent: list[tuple[str, str]] = []

            def fake_send(to_user, content):
                sent.append((to_user, content))
                return {"ok": True, "errcode": 0, "errmsg": "ok"}

            pipeline = SupportPipeline(
                store=store,
                auto_reply_enabled=True,
                send_text_fn=fake_send,
            )
            res = store.ingest_event(
                {
                    "to_user": "gh_lib",
                    "from_user": "o_esc6",
                    "msg_type": "text",
                    "msg_id": "esc6",
                    "content": "系统崩溃测试问题",
                },
                classify_message("text", "系统崩溃测试问题"),
            )
            assert res.batch is not None
            outcome = FlushOutcome(batch=res.batch, event_seqs=(res.seq,), route_stage="ready_for_triage")
            asyncio.run(pipeline._escalate_failed_batch(outcome))

            cases = store.list_staff_cases(status="open")
            self.assertEqual(len(cases), 1)
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0], ("o_esc6", FALLBACK_TEMPLATE_REPLY))
        finally:
            store.close()

    def test_failed_batch_cannot_create_case_after_concurrent_update(self):
        for update in ("new_message", "processed", "replied", "handoff", "ignored"):
            path = self.db_path.with_name(f"{update}.db")
            with self.subTest(update=update), closing(SupportStore(
                path, merge_enabled=False, max_preempts=None,
            )) as store, closing(SupportStore(path, merge_enabled=False, max_preempts=None)) as writer:
                def ingest(target, msg_id, text):
                    return target.ingest_event({
                        "to_user": "gh_lib", "from_user": "reader", "msg_type": "text",
                        "msg_id": msg_id, "content": text,
                    }, classify_message("text", text))

                def flush(target, result):
                    batch = result.batch
                    assert batch is not None
                    outcome, _ = target.commit_batch_generation(
                        batch.batch_id, batch.generation, route_stage="ready_for_triage",
                    )
                    assert outcome is not None
                    return outcome

                first = ingest(store, "first", "图书馆几点开门？")
                outdated = flush(store, first)
                batch = outdated.batch
                send = Mock(return_value={"ok": True})
                pipeline = SupportPipeline(store=store, auto_reply_enabled=True, send_text_fn=send)
                create_case = store.create_staff_case
                newest = None
                handoff_case_id = None

                def create_after_update(**kwargs):
                    nonlocal newest, handoff_case_id
                    if update == "new_message":
                        newest = flush(writer, ingest(writer, "next", "我是问周末的开放时间"))
                    elif update == "processed":
                        writer.record_triage_run(
                            account_id=batch.account_id, reader_id=batch.reader_id, batch_id=batch.batch_id,
                            generation=batch.generation, clarified_already=False, stage_path="decision_unknown",
                        )
                    elif update == "replied":
                        writer.record_outbound_reply(
                            account_id=batch.account_id, reader_id=batch.reader_id, trigger_kind="staff_dashboard_reply",
                            trigger_ref_id=first.seq, outbox_event_seq=first.seq, outbox_reader_event_seq=first.seq,
                            content="图书馆八点开门。", delivery_mode="direct_https", status="sent",
                        )
                    elif update == "handoff":
                        handoff_case_id = ingest(writer, "next", "转人工").staff_case_id
                        assert handoff_case_id is not None
                    else:
                        writer.ignore_inbox_event(first.seq)
                    return create_case(**kwargs)

                with patch.object(store, "create_staff_case", side_effect=create_after_update):
                    asyncio.run(pipeline._escalate_failed_batch(outdated))

                self.assertEqual(
                    [case["case_id"] for case in store.list_staff_cases()],
                    [handoff_case_id] if update == "handoff" else [],
                )
                send.assert_not_called()
                current_batch = store.get_batch(batch.batch_id)
                assert current_batch is not None
                if update == "processed":
                    self.assertEqual([run["stage_path"] for run in store.list_triage_runs()], ["decision_unknown"])
                elif update == "replied":
                    self.assertEqual([reply["status"] for reply in store.list_outbound_replies()], ["sent"])
                elif update == "ignored":
                    self.assertEqual(current_batch.route_stage, "ignored_only")
                elif update == "handoff":
                    self.assertEqual(current_batch.staff_case_id, handoff_case_id)
                else:
                    assert newest is not None
                    self.assertEqual(newest.batch.batch_id, batch.batch_id)
                    self.assertGreater(newest.batch.generation, batch.generation)
                    self.assertIsNone(current_batch.staff_case_id)
                    asyncio.run(pipeline._escalate_failed_batch(newest))
                    send.assert_called_once_with("reader", FALLBACK_TEMPLATE_REPLY)
                    [case] = store.list_staff_cases()
                    self.assertIn("我是问周末的开放时间", case["summary"])
                    self.assertEqual(case["summary"], newest.batch.merged_text)

if __name__ == "__main__":
    unittest.main()
