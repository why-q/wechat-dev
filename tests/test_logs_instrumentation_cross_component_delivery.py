from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import relay_receiver
from support_backend.db import SupportStore
from support_backend.filters import classify_message
from support_backend.pipeline import SupportPipeline
from support_backend.runtime_logs import mask_reader_id

if __package__:
    from tests._logs_instrumentation_fixtures import (
        _FakeClock,
        _LogsInstrumentationFlowTestsSupport,
        _async_asgi_request,
        _dump_all_logs_text,
    )
else:
    from _logs_instrumentation_fixtures import (
        _FakeClock,
        _LogsInstrumentationFlowTestsSupport,
        _async_asgi_request,
        _dump_all_logs_text,
    )

class LogsInstrumentationFlowTestsCrossComponentDelivery(_LogsInstrumentationFlowTestsSupport):
    def test_relay_wechat_inbound_logs_share_sqlite_seq_after_store_divergence(self) -> None:
        """`wechat.inbound` and downstream logs must share SQLite `inbound_events.seq` even when JSONL resets."""
        from support_backend.filters import classify_message

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            log_path = root / "relay-events.jsonl"
            db_path = root / "support.db"
            articles_dir = root / "articles"
            token = "seq-corr-token"
            auth = {"authorization": f"Bearer {token}"}

            # Simulate 3 historical events purged after a 7-day quiet period:
            # SQLite AUTOINCREMENT continues at seq=4 while empty JSONL restarts relay_seq at 1.
            seed_store = SupportStore(db_path, retention_seconds=7 * 86400)
            try:
                old_epoch = 1_700_000_000.0
                for idx in range(1, 4):
                    seed_payload = {
                        "transport": "cloud",
                        "msg_type": "event",
                        "event": "VIEW",
                        "msg_id": f"old_msg_{idx}",
                        "from_user": f"o_old_{idx}",
                        "to_user": "gh_lib",
                        "content": "",
                    }
                    decision = classify_message(msg_type="event", content="", event="VIEW")
                    res = seed_store.ingest_event(seed_payload, decision, received_at_epoch=old_epoch)
                    self.assertEqual(res.seq, idx)
                seed_store.record_system_log(
                    level="info",
                    component="filter",
                    event="historical.marker",
                    summary="历史 seq=1 记录",
                    seq=1,
                )
                self.assertEqual(seed_store.purge_expired_events(now_epoch=old_epoch + 10 * 86400), 3)
            finally:
                seed_store.close()

            async def run_scenario() -> None:
                with (
                    patch.object(relay_receiver, "_AUTH_TOKEN", token),
                    patch.object(relay_receiver, "_INGEST_TOKEN", ""),
                    patch.object(relay_receiver, "_ADMIN_TOKEN", ""),
                    patch.object(relay_receiver, "_LOG_PATH", log_path),
                    patch.object(relay_receiver, "_SUPPORT_DB_PATH_RAW", str(db_path)),
                    patch.object(relay_receiver, "_SUPPORT_ARTICLES_DIR_RAW", str(articles_dir)),
                    patch.object(relay_receiver, "_SUPPORT_INDEX_DIR_RAW", str(root / "no_idx")),
                    patch.object(relay_receiver, "_SUPPORT_MONITOR_ENABLED", False),
                    patch.object(relay_receiver, "_SUPPORT_MERGE_ENABLED", False),
                    patch.object(relay_receiver, "_CLOUD_EXPECTED_SOURCE", ""),
                    patch.object(relay_receiver, "_CLOUD_EXPECTED_ENV", ""),
                    patch.object(relay_receiver, "_CLOUD_EXPECTED_APPID", ""),
                ):
                    async with relay_receiver._lifespan(relay_receiver.app):
                        live_store: SupportStore = relay_receiver.app.state.support_pipeline.store
                        inbound_body = json.dumps(
                            {
                                "transport": "cloud",
                                "msg_type": "text",
                                "msg_id": "post_holiday_1",
                                "from_user": "o_fresh_reader",
                                "to_user": "gh_lib",
                                "content": "请问图书馆几点开门",
                            },
                            ensure_ascii=False,
                        ).encode("utf-8")

                        c1, body1, err1 = await _async_asgi_request(
                            relay_receiver.app, "POST", "/relay/wechat", body=inbound_body, headers=auth
                        )
                        self.assertIsNone(err1)
                        self.assertEqual(c1, 200)
                        self.assertEqual(json.loads(body1), {"ok": True, "accepted": True, "duplicate": False, "seq": 1})
                        await relay_receiver.app.state.support_pipeline.wait_for_idle(timeout=3.0)

                        seq4_logs = live_store.query_system_logs(seq=4, limit=50, order="asc")["items"]
                        seq4_by_event = {item.event: item for item in seq4_logs}
                        self.assertIn("wechat.inbound", seq4_by_event)
                        self.assertIn("wechat.inbound.detail", seq4_by_event)
                        self.assertIn("filter.classified", seq4_by_event)
                        self.assertIn("ingest.detail", seq4_by_event)
                        self.assertEqual(seq4_by_event["wechat.inbound"].seq, seq4_by_event["filter.classified"].seq)
                        self.assertEqual(seq4_by_event["wechat.inbound"].detail.get("relay_seq"), 1)
                        self.assertEqual(seq4_by_event["wechat.inbound.detail"].detail.get("relay_seq"), 1)
                        self.assertIn("seq=4", seq4_by_event["wechat.inbound"].summary)
                        self.assertIn("seq=4", seq4_by_event["wechat.inbound.detail"].summary)

                        # Historical seq=1 trace must not be polluted by the new message's relay_seq=1.
                        seq1_logs = live_store.query_system_logs(seq=1, limit=50, order="asc")["items"]
                        self.assertEqual([item.event for item in seq1_logs], ["historical.marker"])

                        # Duplicate redelivery must also correlate under SQLite seq=4.
                        c2, body2, err2 = await _async_asgi_request(
                            relay_receiver.app, "POST", "/relay/wechat", body=inbound_body, headers=auth
                        )
                        self.assertIsNone(err2)
                        self.assertEqual(c2, 200)
                        self.assertEqual(json.loads(body2), {"ok": True, "accepted": True, "duplicate": True, "seq": 1})
                        await relay_receiver.app.state.support_pipeline.wait_for_idle(timeout=3.0)

                        seq4_after = live_store.query_system_logs(seq=4, limit=50, order="asc")["items"]
                        seq4_events = [item.event for item in seq4_after]
                        self.assertEqual(seq4_events.count("wechat.inbound"), 2)
                        self.assertEqual(seq4_events.count("wechat.inbound.detail"), 2)
                        self.assertEqual(seq4_events.count("filter.duplicate"), 1)
                        seq1_after = live_store.query_system_logs(seq=1, limit=50, order="asc")["items"]
                        self.assertEqual([item.event for item in seq1_after], ["historical.marker"])

            asyncio.run(run_scenario())

    def test_deliver_staff_reply_correlates_seq_and_case_id_across_all_outcomes(self) -> None:
        """`deliver_staff_reply` keeps inbox `event_seq` separate from `case_id` on every send outcome."""
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SupportStore(Path(tmpdir) / "support.db")
            try:
                # 1) Unlinked inbox direct reply (default trigger_kind="staff_dashboard_reply") -> seq only, case_id=None
                outcomes = iter(
                    [
                        {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 19, "mode": "direct_https"},
                        {"ok": False, "errcode": 45015, "errmsg": "out of time", "duration_ms": 22, "mode": "direct_https"},
                        RuntimeError("network_drop rid: synthetic-transport-request"),
                        {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 17, "mode": "direct_https"},
                        {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 15, "mode": "direct_https"},
                    ]
                )
                pre_send_statuses: list[str] = []
                reply_statuses: dict[str, str] = {}

                def fake_send(to_user: str, text: str) -> dict[str, object]:
                    pre_send_statuses.append(store.list_outbound_replies(limit=1)[0]["status"])
                    nxt = next(outcomes)
                    if isinstance(nxt, BaseException):
                        raise nxt
                    return nxt

                pipeline = SupportPipeline(store, send_text_fn=fake_send)
                no_client_pipeline = SupportPipeline(store, send_text_fn=None)

                async def run_all() -> dict[str, int]:
                    r_sent = await pipeline.deliver_staff_reply(
                        account_id="gh_lib",
                        reader_id="o_inbox_reader_1",
                        trigger_ref_id=42,
                        content="unlinked ok",
                        operator_username="lib_a",
                    )
                    r_rej = await pipeline.deliver_staff_reply(
                        account_id="gh_lib",
                        reader_id="o_inbox_reader_1",
                        trigger_ref_id=42,
                        content="unlinked rejected",
                        operator_username="lib_a",
                    )
                    r_exc = await pipeline.deliver_staff_reply(
                        account_id="gh_lib",
                        reader_id="o_inbox_reader_1",
                        trigger_ref_id=42,
                        content="unlinked exception",
                        operator_username="lib_a",
                    )
                    reply_statuses["exc"] = r_exc["status"]
                    r_unavail = await no_client_pipeline.deliver_staff_reply(
                        account_id="gh_lib",
                        reader_id="o_inbox_reader_1",
                        trigger_ref_id=42,
                        content="unlinked unavailable",
                        operator_username="lib_a",
                    )
                    r_linked = await pipeline.deliver_staff_reply(
                        account_id="gh_lib",
                        reader_id="o_inbox_reader_2",
                        trigger_ref_id=42,
                        content="case-linked inbox reply",
                        operator_username="lib_b",
                        seq=42,
                        case_id=7,
                        expected_department="circulation",
                    )
                    r_case = await pipeline.deliver_staff_reply(
                        account_id="gh_lib",
                        reader_id="o_case_reader_3",
                        trigger_ref_id=42,
                        content="case reply",
                        operator_username="lib_c",
                        trigger_kind="staff_case_reply",
                    )
                    return {
                        "sent": int(r_sent["reply_id"]),
                        "rejected": int(r_rej["reply_id"]),
                        "exc": int(r_exc["reply_id"]),
                        "unavail": int(r_unavail["reply_id"]),
                        "linked": int(r_linked["reply_id"]),
                        "case": int(r_case["reply_id"]),
                    }

                reply_ids = asyncio.run(run_all())
                self.assertEqual(pre_send_statuses, ["sending"] * 5)
                self.assertEqual(reply_statuses["exc"], "unknown")

                self.assertEqual(
                    store._conn.execute(
                        "SELECT status FROM outbound_replies WHERE reply_id = ?", (reply_ids["exc"],)
                    ).fetchone()["status"],
                    "unknown",
                )
                linked_outbox = store._conn.execute(
                    "SELECT outbox_event_seq, outbox_case_id, outbox_expected_department, "
                    "operator_username, outbox_clear_ignored_seq FROM outbound_replies WHERE reply_id = ?",
                    (reply_ids["linked"],),
                ).fetchone()
                self.assertEqual(tuple(linked_outbox), (42, None, "circulation", "lib_b", 42))

                # All unlinked inbox replies correlate under seq=42 with case_id=None and trace_id="seq:42".
                for key, expected_event in (
                    ("sent", "outbound.sent"),
                    ("rejected", "outbound.rejected"),
                    ("exc", "outbound.failed"),
                    ("unavail", "outbound.failed"),
                ):
                    rows = store.query_system_logs(reply_id=reply_ids[key])["items"]
                    self.assertEqual(len(rows), 1)
                    row = rows[0]
                    self.assertEqual(row.event, expected_event)
                    self.assertEqual(row.seq, 42)
                    self.assertIsNone(row.case_id)
                    self.assertEqual(row.trace_id, "seq:42")

                error_row = store.query_system_logs(reply_id=reply_ids["exc"])["items"][0]
                self.assertEqual(error_row.detail["error_type"], "RuntimeError")
                self.assertNotIn("synthetic-transport-request", _dump_all_logs_text([error_row]))

                # Only an explicit case reply may carry a case target.
                linked_rows = store.query_system_logs(reply_id=reply_ids["linked"])["items"]
                self.assertEqual(len(linked_rows), 1)
                self.assertEqual(linked_rows[0].seq, 42)
                self.assertIsNone(linked_rows[0].case_id)
                self.assertEqual(linked_rows[0].trace_id, "seq:42")

                # Explicit staff_case_reply correlates under case_id=42 with seq=None and trace_id="case:42".
                case_rows = store.query_system_logs(reply_id=reply_ids["case"])["items"]
                self.assertEqual(len(case_rows), 1)
                self.assertIsNone(case_rows[0].seq)
                self.assertEqual(case_rows[0].case_id, 42)
                self.assertEqual(case_rows[0].trace_id, "case:42")

                # Querying case_id=42 returns ONLY the true case reply, zero inbox replies.
                case42_logs = store.query_system_logs(case_id=42)["items"]
                self.assertEqual([x.reply_id for x in case42_logs], [reply_ids["case"]])
            finally:
                store.close()

    def test_dashboard_staff_replies_log_accurate_seq_and_case_id_without_cross_reader_collision(self) -> None:
        """Dashboard inbox and case replies keep cross-reader logs isolated when event_seq == another reader's case_id."""
        import base64
        from urllib.parse import urlencode
        from fastapi import FastAPI
        from support_backend.dashboard import create_dashboard_router
        from support_backend.filters import FilterDecision

        with tempfile.TemporaryDirectory() as tmpdir:
            clock = _FakeClock()
            store = SupportStore(Path(tmpdir) / "support.db", clock=clock, merge_enabled=False)
            try:
                send_results = iter(
                    [
                        {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 21, "mode": "direct_https"},
                        {"ok": False, "errcode": 45015, "errmsg": "out of time", "duration_ms": 14, "mode": "direct_https"},
                        {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 23, "mode": "direct_https"},
                        {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 25, "mode": "direct_https"},
                        {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 27, "mode": "direct_https"},
                    ]
                )
                pipeline = SupportPipeline(store, send_text_fn=lambda to_user, text: next(send_results))
                public_origin = "https://dashboard.example.test"
                app = FastAPI()
                app.state.support_pipeline = pipeline
                app.include_router(
                    create_dashboard_router(
                        public_origin=public_origin,
                        admin_password="admin-pass-strong-123",
                        librarian_password="lib-pass-strong-456",
                    )
                )

                store.create_dashboard_user(
                    username="librarian", password="lib-pass-strong-456", department="circulation"
                )
                # Seed colliding IDs:
                # - Reader C owns case #1 (linked to ev_c, seq=3)
                # - Reader A owns case #2 (collides with Reader B's unlinked ev_b, seq=2!)
                # - Reader D owns case #3 (open, not directly on ev_d.staff_case_id; collides with ev_c, seq=3!)
                q_dec = FilterDecision(category="question", reason="question", normalized_text="问题")
                ev_a = store.ingest_event(
                    {"to_user": "gh_lib", "from_user": "o_reader_a_secret", "msg_type": "text", "msg_id": "m_a", "content": "A的问题"},
                    q_dec,
                    received_at_epoch=clock(),
                )
                ev_b_unlinked = store.ingest_event(
                    {"to_user": "gh_lib", "from_user": "o_reader_b_secret", "msg_type": "text", "msg_id": "m_b", "content": "B的未关联消息"},
                    q_dec,
                    received_at_epoch=clock(),
                )
                ev_c_linked = store.ingest_event(
                    {"to_user": "gh_lib", "from_user": "o_reader_c_secret", "msg_type": "text", "msg_id": "m_c", "content": "C的关联工单消息"},
                    q_dec,
                    received_at_epoch=clock(),
                )
                ev_d_open_fallback = store.ingest_event(
                    {"to_user": "gh_lib", "from_user": "o_reader_d_secret", "msg_type": "text", "msg_id": "m_d", "content": "D的后续收件箱消息"},
                    q_dec,
                    received_at_epoch=clock(),
                )
                case_c = store.create_staff_case(
                    account_id="gh_lib",
                    reader_id="o_reader_c_secret",
                    summary="C的工单",
                    source_event_seq=ev_c_linked.seq,
                )
                case_a = store.create_staff_case(
                    account_id="gh_lib",
                    reader_id="o_reader_a_secret",
                    summary="A的工单",
                    source_event_seq=ev_a.seq,
                )
                case_d = store.create_staff_case(
                    account_id="gh_lib",
                    reader_id="o_reader_d_secret",
                    summary="D的待办工单",
                )
                # Confirm exact ID collisions matching R2-01.
                self.assertEqual(ev_b_unlinked.seq, case_a.case_id)
                self.assertEqual(ev_c_linked.seq, case_d.case_id)
                self.assertNotEqual(ev_c_linked.seq, case_c.case_id)

                auth_val = "Basic " + base64.b64encode(b"librarian:lib-pass-strong-456").decode("ascii")
                post_headers = {
                    "host": "dashboard.example.test",
                    "authorization": auth_val,
                    "origin": public_origin,
                    "sec-fetch-site": "same-origin",
                    "content-type": "application/x-www-form-urlencoded",
                }

                async def run_http() -> None:
                    # 1) Unlinked inbox reply to Reader B (seq == case_a.case_id)
                    s1, _, e1 = await _async_asgi_request(
                        app,
                        "POST",
                        f"/dashboard/librarian/inbox/{ev_b_unlinked.seq}/reply",
                        body=urlencode({"reply_text": "回复B的秘密内容"}).encode("utf-8"),
                        headers=post_headers,
                        scheme="https",
                    )
                    self.assertIsNone(e1)
                    self.assertEqual(s1, 303)

                    # 2) Rejected then successful case-linked inbox reply to Reader C (seq == case_d.case_id, linked to case_c)
                    s2_rej, _, e2_rej = await _async_asgi_request(
                        app,
                        "POST",
                        f"/dashboard/librarian/inbox/{ev_c_linked.seq}/reply",
                        body=urlencode({"reply_text": "回复C失败尝试"}).encode("utf-8"),
                        headers=post_headers,
                        scheme="https",
                    )
                    self.assertIsNone(e2_rej)
                    self.assertEqual(s2_rej, 303)
                    c_after_rej = store.get_staff_case_target(case_c.case_id)
                    assert c_after_rej is not None
                    self.assertEqual(c_after_rej["status"], "open")
                    s2_ok, _, e2_ok = await _async_asgi_request(
                        app,
                        "POST",
                        f"/dashboard/librarian/inbox/{ev_c_linked.seq}/reply",
                        body=urlencode({"reply_text": "回复C成功内容"}).encode("utf-8"),
                        headers=post_headers,
                        scheme="https",
                    )
                    self.assertIsNone(e2_ok)
                    self.assertEqual(s2_ok, 303)
                    c_after_ok = store.get_staff_case_target(case_c.case_id)
                    assert c_after_ok is not None
                    self.assertEqual(c_after_ok["status"], "open")

                    # 3) Inbox reply to Reader D whose event has staff_case_id=None but reader has open case_d
                    s3, _, e3 = await _async_asgi_request(
                        app,
                        "POST",
                        f"/dashboard/librarian/inbox/{ev_d_open_fallback.seq}/reply",
                        body=urlencode({"reply_text": "回复D的开放工单"}).encode("utf-8"),
                        headers=post_headers,
                        scheme="https",
                    )
                    self.assertIsNone(e3)
                    self.assertEqual(s3, 303)

                    # 4) Direct case reply to Reader A (case_a)
                    s4, _, e4 = await _async_asgi_request(
                        app,
                        "POST",
                        f"/dashboard/librarian/cases/{case_a.case_id}/reply",
                        body=urlencode({"reply_text": "回复A的工单内容", "reader_event_snapshot": ev_a.seq}).encode("utf-8"),
                        headers=post_headers,
                        scheme="https",
                    )
                    self.assertIsNone(e4)
                    self.assertEqual(s4, 303)

                asyncio.run(run_http())

                # Unlinked Reader B reply: seq=ev_b.seq, case_id=None, trace_id=f"seq:{ev_b.seq}"
                b_logs = store.query_system_logs(seq=ev_b_unlinked.seq, component="outbound")["items"]
                self.assertEqual(len(b_logs), 1)
                self.assertEqual(b_logs[0].event, "outbound.sent")
                self.assertEqual(b_logs[0].seq, ev_b_unlinked.seq)
                self.assertIsNone(b_logs[0].case_id)
                self.assertEqual(b_logs[0].trace_id, f"seq:{ev_b_unlinked.seq}")
                self.assertEqual(b_logs[0].detail["reader_hash"], mask_reader_id("o_reader_b_secret"))

                # Reader A's case_id logs contain ONLY Reader A's case reply — never Reader B's inbox reply!
                a_case_logs = store.query_system_logs(case_id=case_a.case_id, component="outbound")["items"]
                self.assertEqual(len(a_case_logs), 1)
                self.assertEqual(a_case_logs[0].event, "outbound.sent")
                self.assertIsNone(a_case_logs[0].seq)
                self.assertEqual(a_case_logs[0].case_id, case_a.case_id)
                self.assertEqual(a_case_logs[0].trace_id, f"case:{case_a.case_id}")
                self.assertEqual(a_case_logs[0].detail["reader_hash"], mask_reader_id("o_reader_a_secret"))

                # Inbox sends stay on the conversation even when the source has a linked case.
                self.assertEqual(store.query_system_logs(case_id=case_c.case_id, component="outbound")["items"], [])
                c_logs = store.query_system_logs(seq=ev_c_linked.seq, component="outbound", order="asc")["items"]
                self.assertEqual([x.event for x in c_logs], ["outbound.rejected", "outbound.sent"])
                for entry in c_logs:
                    self.assertIsNone(entry.case_id)
                    self.assertEqual(entry.trace_id, f"seq:{ev_c_linked.seq}")
                    self.assertEqual(entry.detail["reader_hash"], mask_reader_id("o_reader_c_secret"))

                # An open case alone does not link D's message, nor does C's matching sequence number.
                self.assertEqual(store.query_system_logs(case_id=case_d.case_id, component="outbound")["items"], [])
                d_logs = store.query_system_logs(seq=ev_d_open_fallback.seq, component="outbound")["items"]
                self.assertEqual(len(d_logs), 1)
                self.assertEqual(d_logs[0].event, "outbound.sent")
                self.assertEqual(d_logs[0].seq, ev_d_open_fallback.seq)
                self.assertIsNone(d_logs[0].case_id)
                self.assertEqual(d_logs[0].trace_id, f"seq:{ev_d_open_fallback.seq}")
                self.assertEqual(d_logs[0].detail["reader_hash"], mask_reader_id("o_reader_d_secret"))
                self.assertEqual(store.get_staff_case_target(case_d.case_id)["status"], "open")

                # Privacy: no raw OpenIDs or reply content leaked in any log row.
                dumped = _dump_all_logs_text(store.query_system_logs(limit=200)["items"])
                for forbidden in (
                    "o_reader_a_secret",
                    "o_reader_b_secret",
                    "o_reader_c_secret",
                    "o_reader_d_secret",
                    "回复B的秘密内容",
                    "回复C成功内容",
                    "回复A的工单内容",
                ):
                    self.assertNotIn(forbidden, dumped)
            finally:
                store.close()

if __name__ == "__main__":
    unittest.main()
