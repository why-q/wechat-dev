from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile
import unittest
from support_backend.db import SupportStore
from support_backend.filters import classify_message
from support_backend.pipeline import SupportPipeline

if __package__:
    from tests._multimodal_store_pipeline_fixtures import (
        _FakeClock,
        _link_payload,
        _text_payload,
    )
else:
    from _multimodal_store_pipeline_fixtures import (
        _FakeClock,
        _link_payload,
        _text_payload,
    )

class StickerAndLinkRoutingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.clock = _FakeClock()

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def test_sticker_placeholder_filtered_silently_with_clean_notification_preview(self) -> None:
        store = SupportStore(self.root / "sticker.sqlite", clock=self.clock)
        sent_texts: list[tuple[str, str]] = []
        pipeline = SupportPipeline(
            store,
            send_text_fn=lambda r, c: (sent_texts.append((r, c)), {"ok": True})[1],
            auto_reply_enabled=True,
        )
        try:
            cursor = store.poll_inbound_message_notifications(after_seq=None)["latest_seq"]
            payload = _text_payload("[收到不支持的消息类型，暂无法显示]", msg_id="stk-1")
            res = pipeline.ingest_sync(payload)
            asyncio.run(pipeline.process_ingest_side_effects(res, payload))

            self.assertEqual(res.filter_decision.category, "invalid")
            self.assertEqual(res.filter_decision.reason, "wechat_unsupported_placeholder")
            self.assertIsNone(res.batch)
            self.assertIsNone(res.staff_case_id)
            self.assertEqual(sent_texts, [])

            notif = store.poll_inbound_message_notifications(after_seq=cursor)
            self.assertEqual(len(notif["items"]), 1)
            self.assertEqual(notif["items"][0]["message_preview"], "表情包或微信暂不支持的消息")

            inbox = store.list_librarian_inbox(limit=10)
            self.assertEqual(inbox[0]["filter_reason"], "wechat_unsupported_placeholder")

            hist = store.get_inbox_message_history(res.seq)
            assert hist is not None
            self.assertEqual(hist["items"][0]["filter_reason"], "wechat_unsupported_placeholder")
        finally:
            store.close()

    def test_isolated_link_consumed_within_window_and_attached_on_case_creation(self) -> None:
        store = SupportStore(
            self.root / "link_window.sqlite",
            merge_enabled=True,
            context_media_window_seconds=180.0,
            clock=self.clock,
        )
        try:
            boot_seq = store.poll_inbound_message_notifications(after_seq=None)["latest_seq"]

            # 1) Isolated link card stays silent
            lp = _link_payload(msg_id="link-1")
            r_link = store.ingest_event(lp, classify_message("link", ""))
            self.assertEqual(r_link.filter_decision.category, "unsupported")
            self.assertIsNone(r_link.batch)
            self.assertIsNone(r_link.staff_case_id)

            notif = store.poll_inbound_message_notifications(after_seq=boot_seq)
            self.assertEqual(notif["items"][0]["message_preview"], "[链接] 汕大图书馆数据库访问指南")

            # Link without title falls back to "[链接消息]"
            lp_notitle = _link_payload(
                msg_id="link-notitle",
                title="",
                description="",
                url="https://lib.stu.edu.cn/only-url",
                reader="openid_other",
            )
            store.ingest_event(lp_notitle, classify_message("link", ""))
            notif2 = store.poll_inbound_message_notifications(after_seq=notif["latest_seq"])
            self.assertEqual(notif2["items"][0]["message_preview"], "[链接消息]")

            # 2) Follow-up text within 180s consumes link and prepends title+desc+url into batch
            self.clock.advance(60.0)
            qp = _text_payload("请问这个校外访问怎么总是登录失败？", msg_id="q-after-link")
            r_q = store.ingest_event(qp, classify_message("text", qp["content"]))
            assert r_q.batch is not None
            outcome = store.flush_batch(r_q.batch.batch_id)
            assert outcome is not None
            merged = outcome.batch.merged_text or ""
            self.assertIn("[读者附带链接]", merged)
            self.assertIn("汕大图书馆数据库访问指南", merged)
            self.assertIn("校外访问知网与Web of Science操作说明", merged)
            self.assertIn("https://lib.stu.edu.cn/guide/vpn", merged)
            self.assertIn("请问这个校外访问怎么总是登录失败？", merged)

            # 3) Creating a staff case from that batch auto-attaches the link card
            case = store.create_staff_case(
                account_id="gh_lib",
                reader_id="openid_reader_1",
                summary="校外访问登录失败",
                latest_message=merged,
                source_batch_id=r_q.batch.batch_id,
                source_event_seq=r_q.seq,
            )
            detail = store.get_staff_case_with_messages(case.case_id)
            assert detail is not None
            link_msgs = [m for m in detail["messages"] if m["link_meta"] is not None]
            self.assertEqual(len(link_msgs), 1)
            self.assertEqual(link_msgs[0]["link_meta"]["url"], "https://lib.stu.edu.cn/guide/vpn")
            self.assertEqual(link_msgs[0]["link_meta"]["title"], "汕大图书馆数据库访问指南")

            # list_staff_cases also projects link_meta
            listed = store.list_staff_cases(limit=5)
            self.assertTrue(any(m["link_meta"] is not None for m in listed[0]["messages"]))

            # 4) Bare URL expired beyond 180s is NOT prepended
            store.close_staff_case(case.case_id, resolution_note="已处理", closed_by="admin")
            self.clock.advance(10.0)
            bare_p = _text_payload("https://lib.stu.edu.cn/old-link", msg_id="bare-old")
            r_bare = store.ingest_event(bare_p, classify_message("text", bare_p["content"]))
            self.assertEqual(r_bare.filter_decision.category, "unsupported")
            self.assertEqual(r_bare.filter_decision.reason, "text_only_url")

            self.clock.advance(181.0)
            late_q = _text_payload("图书馆明天几点开门？", msg_id="q-late")
            r_late = store.ingest_event(late_q, classify_message("text", late_q["content"]))
            assert r_late.batch is not None
            late_out = store.flush_batch(r_late.batch.batch_id)
            assert late_out is not None
            self.assertNotIn("old-link", late_out.batch.merged_text or "")
            self.assertEqual(late_out.batch.merged_text, "图书馆明天几点开门？")
        finally:
            store.close()

    def test_link_context_routing_active_batch_sent_clarification_and_staff_case(self) -> None:
        # 1) Active debounce batch
        store_db = SupportStore(
            self.root / "link_batch.sqlite",
            merge_enabled=True,
            replied_continuity_window_seconds=3600.0,
            clock=self.clock,
        )
        try:
            q1 = _text_payload("这个页面打不开", msg_id="lb-q1", reader="r_batch")
            res_q1 = store_db.ingest_event(q1, classify_message("text", q1["content"]))
            assert res_q1.batch is not None

            lp1 = _link_payload(msg_id="lb-l1", reader="r_batch", title="预约页面", url="https://lib.stu.edu.cn/book")
            res_l1 = store_db.ingest_event(lp1, classify_message("link", ""))
            self.assertEqual(res_l1.filter_decision.category, "question")
            self.assertEqual(res_l1.filter_decision.reason, "context_link_batch")
            assert res_l1.batch is not None
            self.assertEqual(res_l1.batch.batch_id, res_q1.batch.batch_id)
            self.assertEqual(res_l1.batch.message_count, 2)
            out1 = store_db.flush_batch(res_l1.batch.batch_id)
            assert out1 is not None
            self.assertIn("这个页面打不开", out1.batch.merged_text or "")
            self.assertIn("https://lib.stu.edu.cn/book", out1.batch.merged_text or "")

            # 2) A bare link can answer a sent clarification, not a shadow draft.
            original = _text_payload("打不开", msg_id="lc-question", reader="r_clarify")
            res_original = store_db.ingest_event(original, classify_message("text", original["content"]))
            assert res_original.batch is not None
            store_db.flush_batch(res_original.batch.batch_id)
            for status, mode, delay in (("shadow", "shadow", 0), ("sent", "direct_https", 31 * 60)):
                with self.subTest(clarification=status):
                    store_db.record_outbound_reply(
                        account_id="gh_lib", reader_id="r_clarify", trigger_kind="clarify",
                        trigger_ref_id=res_original.batch.batch_id, content="请发一下具体网址",
                        delivery_mode=mode, status=status,
                    )
                    self.clock.advance(delay)
                    bare_cl = _text_payload("https://lib.stu.edu.cn/seat", msg_id=f"lc-{status}", reader="r_clarify")
                    res_cl = store_db.ingest_event(bare_cl, classify_message("text", bare_cl["content"]))
                    if status == "shadow":
                        self.assertIsNone(res_cl.batch)
                        self.assertEqual(res_cl.filter_decision.reason, "text_only_url")
                        continue
                    self.assertEqual(res_cl.filter_decision.category, "question")
                    self.assertEqual(res_cl.filter_decision.reason, "context_link_clarify")
                    assert res_cl.batch is not None
                    out_cl = store_db.flush_batch(res_cl.batch.batch_id)
                    assert out_cl is not None
                    self.assertIn("https://lib.stu.edu.cn/seat", out_cl.batch.merged_text or "")

            # 3) Active open case -> appends directly
            open_case = store_db.create_staff_case(
                account_id="gh_lib",
                reader_id="r_case",
                summary="账号异常",
                latest_message="我的借书证登不上去",
            )
            lp_open = _link_payload(
                msg_id="lcase-open",
                reader="r_case",
                title="错误页链接",
                url="https://lib.stu.edu.cn/err1",
            )
            res_open = store_db.ingest_event(lp_open, classify_message("link", ""))
            self.assertEqual(res_open.staff_case_id, open_case.case_id)
            self.assertEqual(res_open.filter_decision.reason, "context_link_case")

            # 4) Replied case within continuity window -> appends and flips replied -> open
            self.assertTrue(store_db.mark_staff_case_replied(open_case.case_id, "请把页面链接发我", operator_username="lib1"))
            self.assertEqual(store_db.get_staff_case_with_messages(open_case.case_id)["status"], "replied")  # type: ignore[index]

            self.clock.advance(120.0)
            lp_replied = _link_payload(
                msg_id="lcase-replied",
                reader="r_case",
                title="补充链接",
                url="https://lib.stu.edu.cn/err2",
            )
            res_rep = store_db.ingest_event(lp_replied, classify_message("link", ""))
            self.assertEqual(res_rep.staff_case_id, open_case.case_id)
            reopened = store_db.get_staff_case_with_messages(open_case.case_id)
            assert reopened is not None
            self.assertEqual(reopened["status"], "open")
            link_urls = [m["link_meta"]["url"] for m in reopened["messages"] if m["link_meta"]]
            self.assertEqual(link_urls, ["https://lib.stu.edu.cn/err1", "https://lib.stu.edu.cn/err2"])

            # 5) After the rolling session ends an isolated link stays silent.
            self.assertTrue(store_db.mark_staff_case_replied(open_case.case_id, "再次回复", operator_username="lib1"))
            self.clock.advance(86401.0)
            lp_stale = _link_payload(msg_id="lcase-stale", reader="r_case", url="https://lib.stu.edu.cn/err3")
            res_stale = store_db.ingest_event(lp_stale, classify_message("link", ""))
            self.assertIsNone(res_stale.staff_case_id)
            self.assertIsNone(res_stale.batch)
            self.assertEqual(store_db.get_staff_case_with_messages(open_case.case_id)["status"], "replied")  # type: ignore[index]
            stale_clarification = _text_payload("https://lib.stu.edu.cn/seat", msg_id="lc-stale", reader="r_clarify")
            stale = store_db.ingest_event(stale_clarification, classify_message("text", stale_clarification["content"]))
            self.assertIsNone(stale.batch)
            self.assertEqual(stale.filter_decision.reason, "text_only_url")
        finally:
            store_db.close()

        # 6) Immediate-mode active `processing` batch merges arriving link & bumps generation
        store_imm = SupportStore(
            self.root / "link_imm.sqlite",
            merge_enabled=False,
            clock=self.clock,
        )
        try:
            q_imm = _text_payload("这个系统打不开", msg_id="imm-q1", reader="r_imm")
            r_q_imm = store_imm.ingest_event(q_imm, classify_message("text", q_imm["content"]))
            assert r_q_imm.batch is not None
            self.assertEqual(r_q_imm.batch.status, "processing")
            self.assertEqual(r_q_imm.batch.generation, 1)

            l_imm = _link_payload(msg_id="imm-l1", reader="r_imm", title="故障页", url="https://lib.stu.edu.cn/imm")
            r_l_imm = store_imm.ingest_event(l_imm, classify_message("link", ""))
            self.assertEqual(r_l_imm.filter_decision.category, "question")
            self.assertEqual(r_l_imm.filter_decision.reason, "context_link_batch")
            assert r_l_imm.batch is not None
            self.assertEqual(r_l_imm.batch.batch_id, r_q_imm.batch.batch_id)
            self.assertEqual(r_l_imm.batch.generation, 2)
            self.assertIn("https://lib.stu.edu.cn/imm", r_l_imm.batch.merged_text or "")
        finally:
            store_imm.close()

if __name__ == "__main__":
    unittest.main()
