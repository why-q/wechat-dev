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

class InboxProjectionTestsHandoffAndSensitiveCases(_InboxProjectionTestsSupport):
    def test_replying_to_gray_enroll_inbox_item_skips_preset_draft_scan_and_redacts_target(self):
        import asyncio
        import base64
        from types import SimpleNamespace
        from urllib.parse import urlencode, urlsplit

        from fastapi import FastAPI

        from support_backend import PresetCatalog, SupportPipeline, SupportResponder
        from support_backend.auth import PERM_DRAFT_PRESET, PERM_REPLY_READER, PERM_VIEW_WORKBENCH
        from support_backend.dashboard import create_dashboard_router

        def _post(app: FastAPI, target: str, body: bytes, headers: dict[str, str]) -> SimpleNamespace:
            parsed = urlsplit(target)
            raw_headers = [(b"host", b"dashboard.example")]
            raw_headers.extend(
                (k.lower().encode("ascii"), v.encode("utf-8")) for k, v in headers.items()
            )
            scope = {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": "2.3"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "https",
                "path": parsed.path,
                "raw_path": parsed.path.encode("ascii"),
                "query_string": parsed.query.encode("ascii"),
                "root_path": "",
                "headers": raw_headers,
                "client": ("127.0.0.1", 12345),
                "server": ("dashboard.example", 443),
                "state": {},
            }
            response_start: dict[str, object] = {}
            response_body = bytearray()
            delivered = False

            async def receive():
                nonlocal delivered
                if not delivered:
                    delivered = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return {"type": "http.disconnect"}

            async def send(message):
                if message["type"] == "http.response.start":
                    response_start.update(message)
                elif message["type"] == "http.response.body":
                    response_body.extend(message.get("body", b""))

            asyncio.run(app(scope, receive, send))
            resp_headers = {
                k.decode("latin-1").lower(): v.decode("latin-1")
                for k, v in response_start.get("headers", [])
            }
            return SimpleNamespace(
                status_code=response_start["status"],
                headers=resp_headers,
                text=response_body.decode("utf-8", errors="replace"),
            )

        now = [1_800_000_000.0]
        secret_kw = "STU_BETA_2026"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            static_corpus = root / "static_corpus"
            dynamic_presets = root / "dynamic_presets"
            static_corpus.mkdir()
            (static_corpus / "1. 开馆时间.md").write_text(
                '---\nid: "preset_hours"\ntitle: "开馆时间"\naliases:\n  - "开馆时间"\napplicability: "查询开馆时间。"\n---\n每日 08:00-22:30 开放。\n',
                encoding="utf-8",
            )
            store = SupportStore(root / "gray_reply.db", clock=lambda: now[0])
            try:
                sent_messages: list[tuple[str, str]] = []
                llm_calls: list[tuple[str, str]] = []

                def fake_send(to_user: str, content: str) -> dict[str, object]:
                    sent_messages.append((to_user, content))
                    return {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 10}

                def recording_generator(sys_p: str, user_p: str) -> dict[str, object]:
                    llm_calls.append((sys_p, user_p))
                    return {
                        "should_create_draft": True,
                        "mode": "create",
                        "target_preset_id": "",
                        "preset_id": "preset_silent_pod",
                        "title": "静音舱预约",
                        "aliases": ["静音舱", "静音舱怎么预约"],
                        "applicability": "适用于读者咨询图书馆静音舱预约规则与时长。",
                        "body": "静音舱可通过公众号预约系统提前 1 天预约，每次最长 2 小时。",
                        "note": "自动生成草稿。",
                    }

                catalog = PresetCatalog.from_corpus_dirs(static_corpus, dynamic_presets)
                responder = SupportResponder(
                    store=store,
                    preset_catalog=catalog,
                    corpus_dir=static_corpus,
                    dynamic_presets_dir=dynamic_presets,
                )
                pipeline = SupportPipeline(
                    store,
                    send_text_fn=fake_send,
                    auto_reply_enabled=False,
                    gray_enroll_keyword=secret_kw,
                )
                app = FastAPI()
                app.include_router(
                    create_dashboard_router(
                        admin_password="admin-secret-pw",
                        librarian_password="",
                        public_origin="https://dashboard.example",
                        preset_generator_llm_fn=recording_generator,
                    )
                )
                app.state.support_pipeline = pipeline
                app.state.support_responder = responder

                store.create_dashboard_user(
                    username="lib_drafter",
                    display_name="馆员草稿员",
                    password="lib-drafter-pw",
                    role="librarian",
                    permissions=(PERM_VIEW_WORKBENCH, PERM_REPLY_READER, PERM_DRAFT_PRESET),
                )
                basic = "Basic " + base64.b64encode(b"lib_drafter:lib-drafter-pw").decode("ascii")
                post_headers = {
                    "authorization": basic,
                    "content-type": "application/x-www-form-urlencoded",
                    "origin": "https://dashboard.example",
                    "sec-fetch-site": "same-origin",
                }

                gray_decision = classify_message("text", secret_kw, gray_enroll_keyword=secret_kw)
                self.assertEqual(gray_decision.category, "gray_enroll")
                gray_ev = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "gray-1",
                        "from_user": "o_reader_gray_1",
                        "to_user": "library",
                        "content": secret_kw,
                        "create_time": str(int(now[0])),
                    },
                    gray_decision,
                    client_ip="",
                )

                target = store.get_inbox_event_target(gray_ev.seq)
                assert target is not None
                self.assertEqual(target["filter_category"], "gray_enroll")
                self.assertEqual(target["content"], "")
                self.assertNotIn(secret_kw, str(target))

                resp_gray = _post(
                    app,
                    f"/dashboard/librarian/inbox/{gray_ev.seq}/reply",
                    urlencode({"reply_text": "您好，测试权限已生效，欢迎随时提问。"}).encode("utf-8"),
                    post_headers,
                )
                self.assertEqual(resp_gray.status_code, 303)
                self.assertIn("result=replied", resp_gray.headers["location"])
                self.assertEqual(len(sent_messages), 1)
                self.assertEqual(llm_calls, [])
                self.assertEqual(store.list_preset_drafts(limit=50), [])

                # Control: normal question inbox item still triggers preset-draft auto-scan
                now[0] += 5
                q_text = "静音舱怎么预约？"
                q_ev = store.ingest_event(
                    {
                        "transport": "cloud",
                        "msg_type": "text",
                        "event": "",
                        "msg_id": "q-1",
                        "from_user": "o_reader_normal_1",
                        "to_user": "library",
                        "content": q_text,
                        "create_time": str(int(now[0])),
                    },
                    classify_message("text", q_text, gray_enroll_keyword=secret_kw),
                    client_ip="",
                )
                resp_q = _post(
                    app,
                    f"/dashboard/librarian/inbox/{q_ev.seq}/reply",
                    urlencode({"reply_text": "静音舱可通过公众号预约系统提前 1 天预约。"}).encode("utf-8"),
                    post_headers,
                )
                self.assertEqual(resp_q.status_code, 303)
                self.assertIn("result=replied", resp_q.headers["location"])
                self.assertEqual(len(llm_calls), 1)
                self.assertNotIn(secret_kw, llm_calls[0][1])
                drafts = store.list_preset_drafts(limit=50)
                self.assertEqual(len(drafts), 1)
                self.assertEqual(drafts[0]["source_question"], q_text)
                self.assertNotIn(secret_kw, str(drafts))
            finally:
                store.close()

    def test_explicit_handoff_history_includes_answered_previous_topic(self):
        from support_backend.dashboard_inbox import format_inbox_history_payload

        now = [1_800_000_000.0]
        with tempfile.TemporaryDirectory() as temp:
            store = SupportStore(Path(temp) / "handoff_history.db", clock=lambda: now[0], merge_enabled=False)
            try:
                def ingest(text, msg_id, reader="reader", account="library"):
                    return store.ingest_event(
                        {"transport": "cloud", "msg_type": "text", "event": "",
                         "msg_id": msg_id, "from_user": reader, "to_user": account,
                         "content": text, "create_time": str(int(now[0]))},
                        classify_message(msg_type="text", content=text), client_ip="",
                    )

                old = ingest("你好", "old")
                now[0] += 172801
                question = ingest("续借为什么失败？", "question")
                committed, _ = store.commit_batch_generation(
                    question.batch.batch_id, question.batch.generation,
                    route_stage="ready_for_triage", now_epoch=now[0] + 1,
                )
                self.assertIsNotNone(committed)
                store.record_triage_run(
                    batch_id=question.batch.batch_id, account_id="library", reader_id="reader",
                    generation=question.batch.generation, clarified_already=False, stage_path="tier2_short",
                    now_epoch=now[0] + 2,
                )
                store.record_outbound_reply(
                    account_id="library", reader_id="reader", trigger_kind="tier2_short",
                    trigger_ref_id=question.batch.batch_id, content="请检查借阅状态。",
                    delivery_mode="direct_https", status="sent", now_epoch=now[0] + 3,
                )
                original_batch = store.get_batch(question.batch.batch_id).to_dict()
                original_runs = store.list_triage_runs(limit=10)
                now[0] += 4 * 3600
                ingest("其他读者隐私", "other-reader", reader="other")
                ingest("其他账号隐私", "other-account", account="other-library")
                handoff = ingest("人工", "handoff")
                now[0] += 1
                followup = ingest("我仍然无法续借", "followup")
                store.commit_batch_generation(
                    followup.batch.batch_id, followup.batch.generation,
                    route_stage="staff_case_appended", staff_case_id=handoff.staff_case_id,
                )

                expected = [
                    ("reader", "续借为什么失败？"),
                    ("auto", "请检查借阅状态。"),
                    ("reader", "人工"),
                    ("reader", "我仍然无法续借"),
                ]
                for clicked in (handoff.seq, followup.seq):
                    history = format_inbox_history_payload(store.get_inbox_message_history(clicked))
                    self.assertEqual([(item["role"], item["content"]) for item in history["items"]], expected)
                    self.assertEqual([item["seq"] for item in history["items"] if item["is_current"]], [clicked])
                    self.assertEqual(history["case"]["case_id"], handoff.staff_case_id)
                self.assertEqual(store.get_batch(question.batch.batch_id).to_dict(), original_batch)
                self.assertEqual(store.list_triage_runs(limit=10), original_runs)
                self.assertEqual(
                    [item["content"] for item in store.get_inbox_message_history(question.seq)["items"]],
                    ["续借为什么失败？", "请检查借阅状态。"],
                )
                self.assertEqual(
                    [item["content"] for item in store.get_inbox_message_history(old.seq)["items"]],
                    ["你好"],
                )
                now[0] += 24 * 3600
                ingest("你好", "unrelated-after-handoff")
                now[0] += 24 * 3600
                again = ingest("人工", "handoff-again")
                repeated = format_inbox_history_payload(store.get_inbox_message_history(again.seq))
                self.assertEqual(
                    [(item["role"], item["content"]) for item in repeated["items"]],
                    expected + [("reader", "人工")],
                )
            finally:
                store.close()

    def test_explicit_handoff_context_respects_window_retention_and_other_cases(self):
        for retention, age, previous_case in (
            (604800, 172801, False), (604800, 172800, False),
            (1200, 1300, False), (604800, 1300, True),
        ):
            with self.subTest(retention=retention, age=age, previous_case=previous_case), tempfile.TemporaryDirectory() as temp:
                now = [1_800_000_000.0]
                store = SupportStore(Path(temp) / "handoff_boundary.db", clock=lambda: now[0],
                                     retention_seconds=retention)
                try:
                    def ingest(text, msg_id):
                        return store.ingest_event(
                            {"msg_type": "text", "msg_id": msg_id, "from_user": "reader",
                             "to_user": "library", "content": text},
                            classify_message(msg_type="text", content=text), client_ip="",
                        )

                    ingest("你好", "outside")
                    now[0] += age - 100
                    if previous_case:
                        previous_handoff = ingest("人工", "previous-handoff")
                        store.close_staff_case(previous_handoff.staff_case_id)
                    now[0] += 50
                    ingest("您好", "retained")
                    now[0] += 50
                    handoff = ingest("人工", "handoff")
                    history = store.get_inbox_message_history(handoff.seq)
                    self.assertEqual(
                        [item["content"] for item in history["items"]],
                        (["你好"] if age == 172800 else []) + ["您好", "人工"],
                    )
                finally:
                    store.close()

    def test_explicit_handoff_context_has_no_hidden_message_limit(self):
        with tempfile.TemporaryDirectory() as temp:
            store = SupportStore(Path(temp) / "handoff_many.db", clock=lambda: 1_800_000_000.0)
            try:
                def ingest(text, msg_id):
                    return store.ingest_event(
                        {"msg_type": "text", "msg_id": msg_id, "from_user": "reader",
                         "to_user": "library", "content": text},
                        classify_message(msg_type="text", content=text), client_ip="",
                    )

                for index in range(51):
                    ingest("你好", str(index))
                handoff = ingest("人工", "handoff")
                history = store.get_inbox_message_history(handoff.seq)
                self.assertEqual([item["content"] for item in history["items"]], ["你好"] * 51 + ["人工"])
            finally:
                store.close()

if __name__ == "__main__":
    unittest.main()
