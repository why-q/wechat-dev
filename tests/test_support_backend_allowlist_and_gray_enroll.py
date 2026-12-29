from __future__ import annotations

import asyncio
import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch
import relay_receiver
from support_backend import (
    GRAY_ENROLL_ADDED_REPLY,
    GRAY_ENROLL_REMOVED_REPLY,
    PresetCatalog,
    SupportPipeline,
    SupportResponder,
    SupportStore,
)

if __package__:
    from tests._support_backend_fixtures import (
        _AsyncPipelineAndHttpTestsSupport,
        _async_asgi_request,
    )
else:
    from _support_backend_fixtures import (
        _AsyncPipelineAndHttpTestsSupport,
        _async_asgi_request,
    )

class AsyncPipelineAndHttpTestsAllowlistAndGrayEnroll(_AsyncPipelineAndHttpTestsSupport):
    def test_http_relay_wechat_with_merge_disabled_switch(self):
        token = "immediate-http-token"
        auth = {"authorization": f"Bearer {token}"}

        async def run_http():
            with (
                patch.object(relay_receiver, "_AUTH_TOKEN", token),
                patch.object(relay_receiver, "_LOG_PATH", self.log_path),
                patch.object(relay_receiver, "_SUPPORT_DB_PATH_RAW", str(self.db_path)),
                patch.object(relay_receiver, "_SUPPORT_MERGE_ENABLED", False),
                patch.object(relay_receiver, "_SUPPORT_IMMEDIATE_MAX_PREEMPTS", 2),
                patch.object(relay_receiver, "_SUPPORT_AUTO_REPLY_ENABLED", False),
            ):
                async with relay_receiver._lifespan(relay_receiver.app):
                    p = {"msg_type": "text", "msg_id": "hi1", "from_user": "o_fast", "to_user": "gh_1", "content": "怎么借书"}
                    code, _ = await _async_asgi_request(
                        relay_receiver.app,
                        "POST",
                        "/relay/wechat",
                        body=json.dumps(p, ensure_ascii=False).encode("utf-8"),
                        headers=auth,
                    )
                    self.assertEqual(code, 200)
                    await relay_receiver.app.state.support_pipeline.wait_for_idle(timeout=2.0)

                    _, ov_text = await _async_asgi_request(
                        relay_receiver.app, "GET", "/relay/support/overview", headers=auth
                    )
                    overview = json.loads(ov_text)
                    self.assertFalse(overview["merge_enabled"])
                    self.assertEqual(overview["max_preempts"], 2)
                    self.assertEqual(overview["open_batches"], 0)
                    self.assertEqual(overview["flushed_batches"], 1)

        asyncio.run(run_http())

    def test_auto_reply_allowlist_sends_only_to_allowed_readers_and_shadows_others(self):
        sent_calls: list[tuple[str, str]] = []

        def fake_send(to_user: str, content: str) -> dict[str, object]:
            sent_calls.append((to_user, content))
            return {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 8, "mode": "direct_https"}

        store = SupportStore(self.db_path, merge_enabled=False)
        pipeline = SupportPipeline(
            store,
            send_text_fn=fake_send,
            auto_reply_enabled=True,
            auto_reply_allowlist=["o_allowed_tester"],
        )

        async def scenario():
            await pipeline.start()
            try:
                for mid, reader, content in [
                    ("a1", "o_allowed_tester", "建议三楼增加电源"),
                    ("a2", "o_regular_reader", "建议四楼增加座位"),
                ]:
                    payload = {
                        "to_user": "gh_lib",
                        "from_user": reader,
                        "msg_type": "text",
                        "msg_id": mid,
                        "content": content,
                    }
                    res = pipeline.ingest_sync(payload)
                    await pipeline.process_ingest_side_effects(res, payload)
                await pipeline.wait_for_idle(timeout=2.0)
            finally:
                await pipeline.stop()

        asyncio.run(scenario())
        self.assertEqual(len(sent_calls), 1)
        self.assertEqual(sent_calls[0][0], "o_allowed_tester")
        replies = store.list_outbound_replies(limit=10)
        statuses_by_reader = {r["reader_id"]: r["status"] for r in replies}
        self.assertEqual(statuses_by_reader["o_allowed_tester"], "sent")
        self.assertEqual(statuses_by_reader["o_regular_reader"], "shadow")
        store.close()

    def test_http_templates_sends_fixed_answers_inside_and_outside_allowlist(self):
        token = "allowlist-http-token"
        auth = {"authorization": f"Bearer {token}"}
        sent_calls: list[tuple[str, str]] = []

        def fake_send(to_user: str, content: str) -> dict[str, object]:
            sent_calls.append((to_user, content))
            return {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 11, "mode": "direct_https"}

        async def run_http():
            parsed = relay_receiver._parse_allowlist("o_tester_vip, o_tester_2")
            self.assertEqual(parsed, frozenset({"o_tester_vip", "o_tester_2"}))
            with (
                patch.object(relay_receiver, "_AUTH_TOKEN", token),
                patch.object(relay_receiver, "_LOG_PATH", self.log_path),
                patch.object(relay_receiver, "_SUPPORT_DB_PATH_RAW", str(self.db_path)),
                patch.object(relay_receiver, "_SUPPORT_MERGE_ENABLED", False),
                patch.object(relay_receiver, "_SUPPORT_AUTO_REPLY_ENABLED", True),
                patch.object(relay_receiver, "_SUPPORT_AUTO_REPLY_SHADOW_LEVEL", "templates"),
                patch.object(relay_receiver, "_SUPPORT_AUTO_REPLY_ALLOWLIST", parsed),
                patch.object(relay_receiver._DIRECT_CLIENT, "send_text", side_effect=fake_send),
            ):
                async with relay_receiver._lifespan(relay_receiver.app):
                    with self.assertLogs("uvicorn.error", level="INFO") as captured:
                        for mid, reader, text in [
                            ("vip1", "o_tester_vip", "开馆时间？"),
                            ("reg1", "o_public_user", "开馆时间？"),
                        ]:
                            await _asgi_req_payload(mid, reader, text)
                        await relay_receiver.app.state.support_pipeline.wait_for_idle(timeout=2.0)

                    logs_joined = "\n".join(captured.output)
                    self.assertNotIn("o_tester_vip", logs_joined)
                    self.assertNotIn("o_public_user", logs_joined)

                    _, ov_text = await _async_asgi_request(
                        relay_receiver.app, "GET", "/relay/support/overview", headers=auth
                    )
                    self.assertNotIn("o_tester_vip", ov_text)
                    overview = json.loads(ov_text)
                    self.assertTrue(overview["auto_reply_enabled"])
                    self.assertEqual(overview["auto_reply_shadow_level"], "templates")
                    self.assertEqual(overview["auto_reply_allowlist_count"], 2)
                    self.assertEqual(overview["outbound_replies"], {"sent": 2})

        async def _asgi_req_payload(mid: str, reader: str, text: str):
            body = json.dumps(
                {"msg_type": "text", "msg_id": mid, "from_user": reader, "to_user": "gh_lib", "content": text},
                ensure_ascii=False,
            ).encode("utf-8")
            code, _ = await _async_asgi_request(relay_receiver.app, "POST", "/relay/wechat", body=body, headers=auth)
            self.assertEqual(code, 200)

        asyncio.run(run_http())
        self.assertCountEqual([reader for reader, _ in sent_calls], ["o_tester_vip", "o_public_user"])

    def test_gray_enroll_keyword_persists_allowlist_and_unlocks_live_replies(self):
        sent_calls: list[tuple[str, str]] = []

        def fake_send(to_user: str, content: str) -> dict[str, object]:
            sent_calls.append((to_user, content))
            return {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 6, "mode": "direct_https"}

        test_kw = "灰度测试暗号"
        catalog = PresetCatalog.from_corpus_dir(Path("rag-poc/corpus"))
        store1 = SupportStore(self.db_path, merge_enabled=False)
        try:
            responder1 = SupportResponder(store=store1, preset_catalog=catalog)
            pipeline1 = SupportPipeline(
                store1,
                send_text_fn=fake_send,
                auto_reply_enabled=True,
                auto_reply_allowlist=["o_static_admin"],
                gray_enroll_keyword=test_kw,
                triage_fn=responder1.triage,
            )
            pipeline1.commit_handler = lambda outcome, plan: responder1.apply_committed_plan(
                outcome, plan, deliver_reply_fn=pipeline1.deliver_reply
            )

            async def run_phase1():
                await pipeline1.start()
                try:
                    # Before enrolling, o_guest stays in shadow mode.
                    p_before = {
                        "to_user": "gh_lib",
                        "from_user": "o_guest",
                        "msg_type": "text",
                        "msg_id": "g1",
                        "content": "开馆时间？",
                    }
                    res_before = pipeline1.ingest_sync(p_before)
                    await pipeline1.process_ingest_side_effects(res_before, p_before)
                    await pipeline1.wait_for_idle(timeout=2.0)

                    store1.create_staff_case(
                        account_id="gh_lib",
                        reader_id="o_guest",
                        summary="读者储物柜故障",
                        latest_message="储物柜打不开",
                    )

                    for mid, reader, content in [
                        ("g2", "o_guest", f"「{test_kw}」"),
                        ("g2", "o_guest", f"「{test_kw}」"),  # duplicate MsgId retry ignored
                        ("g3", "o_guest", f"{test_kw}！"),
                        ("g3", "o_guest", f"{test_kw}！"),
                        ("g3-off", "o_guest", "你好"),
                        ("g3-on", "o_guest", test_kw),
                        ("g4", "o_static_admin", test_kw),
                        ("g4-off", "o_static_admin", "你好"),
                    ]:
                        payload = {
                            "to_user": "gh_lib",
                            "from_user": reader,
                            "msg_type": "text",
                            "msg_id": mid,
                            "content": content,
                        }
                        res = pipeline1.ingest_sync(payload)
                        await pipeline1.process_ingest_side_effects(res, payload)
                    await pipeline1.wait_for_idle(timeout=2.0)

                    # Enrollment commands must not append to the open staff case.
                    open_cases = store1.list_staff_cases(status="open")
                    self.assertEqual(len(open_cases[0]["messages"]), 1)
                    store1.close_staff_case(open_cases[0]["case_id"], resolution_note="测试结案")

                    for mid, reader, content in [
                        ("g5", "o_guest", "开馆时间？"),
                        ("g6", "o_bystander", "开馆时间？"),
                    ]:
                        payload = {
                            "to_user": "gh_lib",
                            "from_user": reader,
                            "msg_type": "text",
                            "msg_id": mid,
                            "content": content,
                        }
                        res = pipeline1.ingest_sync(payload)
                        await pipeline1.process_ingest_side_effects(res, payload)
                    await pipeline1.wait_for_idle(timeout=2.0)
                finally:
                    await pipeline1.stop()

            asyncio.run(run_phase1())
            self.assertEqual(
                sent_calls,
                [
                    ("o_guest", GRAY_ENROLL_ADDED_REPLY),
                    ("o_guest", GRAY_ENROLL_REMOVED_REPLY),
                    ("o_guest", GRAY_ENROLL_ADDED_REPLY),
                    ("o_static_admin", GRAY_ENROLL_REMOVED_REPLY),
                    ("o_guest", catalog.get_by_id("preset_opening_hours").body),
                ],
            )
        finally:
            store1.close()

        # Re-open SQLite across restart and verify dynamic allowlist survives.
        sent_after_restart: list[tuple[str, str]] = []

        def fake_send_2(to_user: str, content: str) -> dict[str, object]:
            sent_after_restart.append((to_user, content))
            return {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 5, "mode": "direct_https"}

        store2 = SupportStore(self.db_path, merge_enabled=False)
        try:
            responder2 = SupportResponder(store=store2, preset_catalog=catalog)
            pipeline2 = SupportPipeline(
                store2,
                send_text_fn=fake_send_2,
                auto_reply_enabled=True,
                auto_reply_allowlist=["o_static_admin"],
                triage_fn=responder2.triage,
            )
            pipeline2.commit_handler = lambda outcome, plan: responder2.apply_committed_plan(
                outcome, plan, deliver_reply_fn=pipeline2.deliver_reply
            )

            self.assertFalse(store2.is_allowlisted("gh_lib", "o_static_admin", static_member=True))
            self.assertTrue(store2.is_allowlisted("other", "o_static_admin", static_member=True))
            self.assertFalse(store2.active_static_readers(pipeline2.auto_reply_allowlist))

            async def run_phase2():
                await pipeline2.start()
                try:
                    p = {
                        "to_user": "gh_lib",
                        "from_user": "o_guest",
                        "msg_type": "text",
                        "msg_id": "g7",
                        "content": "图书续借？",
                    }
                    res = pipeline2.ingest_sync(p)
                    await pipeline2.process_ingest_side_effects(res, p)
                    await pipeline2.wait_for_idle(timeout=2.0)
                finally:
                    await pipeline2.stop()

            asyncio.run(run_phase2())
            self.assertEqual(
                sent_after_restart,
                [("o_guest", catalog.get_by_id("preset_book_renewal").body)],
            )
        finally:
            store2.close()

    def test_http_gray_enroll_overview_list_and_remove(self):
        token = "gray-enroll-http-token"
        auth = {"authorization": f"Bearer {token}"}
        sent_calls: list[tuple[str, str]] = []
        test_kw = "test-gray-passphrase"

        def fake_send(to_user: str, content: str) -> dict[str, object]:
            sent_calls.append((to_user, content))
            return {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 7, "mode": "direct_https"}

        async def run_default_disabled():
            with (
                patch.object(relay_receiver, "_AUTH_TOKEN", token),
                patch.object(relay_receiver, "_LOG_PATH", self.log_path),
                patch.object(relay_receiver, "_SUPPORT_DB_PATH_RAW", str(self.db_path)),
                patch.object(relay_receiver, "_SUPPORT_CORPUS_DIR_RAW", "rag-poc/corpus"),
                patch.object(relay_receiver, "_SUPPORT_INDEX_DIR_RAW", str(Path(self.tmpdir.name) / "no_index")),
                patch.dict(os.environ, {"SUPPORT_DECISION_BASE_URL": "", "SUPPORT_DECISION_API_KEY": ""}, clear=False),
                patch.object(relay_receiver, "_SUPPORT_MERGE_ENABLED", False),
                patch.object(relay_receiver, "_SUPPORT_AUTO_REPLY_ENABLED", True),
                patch.object(relay_receiver, "_SUPPORT_AUTO_REPLY_ALLOWLIST", frozenset({"o_admin"})),
            ):
                async with relay_receiver._lifespan(relay_receiver.app):
                    self.assertEqual(relay_receiver._SUPPORT_GRAY_ENROLL_KEYWORD, "")
                    _, ov_text = await _async_asgi_request(
                        relay_receiver.app, "GET", "/relay/support/overview", headers=auth
                    )
                    ov = json.loads(ov_text)
                    self.assertFalse(ov["gray_enroll_enabled"])
                    self.assertEqual(ov["dynamic_allowlist_count"], 0)

        asyncio.run(run_default_disabled())

        async def run_http():
            with (
                patch.object(relay_receiver, "_AUTH_TOKEN", token),
                patch.object(relay_receiver, "_LOG_PATH", self.log_path),
                patch.object(relay_receiver, "_SUPPORT_DB_PATH_RAW", str(self.db_path)),
                patch.object(relay_receiver, "_SUPPORT_CORPUS_DIR_RAW", "rag-poc/corpus"),
                patch.object(relay_receiver, "_SUPPORT_INDEX_DIR_RAW", str(Path(self.tmpdir.name) / "no_index")),
                patch.dict(os.environ, {"SUPPORT_DECISION_BASE_URL": "", "SUPPORT_DECISION_API_KEY": ""}, clear=False),
                patch.object(relay_receiver, "_SUPPORT_MERGE_ENABLED", False),
                patch.object(relay_receiver, "_SUPPORT_AUTO_REPLY_ENABLED", True),
                patch.object(relay_receiver, "_SUPPORT_AUTO_REPLY_ALLOWLIST", frozenset({"o_admin"})),
                patch.object(relay_receiver, "_SUPPORT_GRAY_ENROLL_KEYWORD", test_kw),
                patch.object(relay_receiver._DIRECT_CLIENT, "send_text", side_effect=fake_send),
            ):
                async with relay_receiver._lifespan(relay_receiver.app):
                    with self.assertLogs("uvicorn.error", level="INFO") as captured:
                        for mid, reader, content in [
                            ("h1", "o_tester_new", test_kw),
                            ("h2", "o_tester_new", "开馆时间？"),
                        ]:
                            code, _ = await _async_asgi_request(
                                relay_receiver.app,
                                "POST",
                                "/relay/wechat",
                                body=json.dumps(
                                    {
                                        "msg_type": "text",
                                        "msg_id": mid,
                                        "from_user": reader,
                                        "to_user": "gh_lib",
                                        "content": content,
                                    },
                                    ensure_ascii=False,
                                ).encode("utf-8"),
                                headers=auth,
                            )
                            self.assertEqual(code, 200)
                        await relay_receiver.app.state.support_pipeline.wait_for_idle(timeout=2.0)

                    logs_joined = "\n".join(captured.output)
                    self.assertNotIn("o_tester_new", logs_joined)
                    self.assertNotIn(test_kw, logs_joined)

                    _, ov_text = await _async_asgi_request(
                        relay_receiver.app, "GET", "/relay/support/overview", headers=auth
                    )
                    self.assertNotIn("o_tester_new", ov_text)
                    self.assertNotIn(test_kw, ov_text)
                    ov = json.loads(ov_text)
                    self.assertEqual(ov["auto_reply_allowlist_count"], 2)
                    self.assertEqual(ov["dynamic_allowlist_count"], 1)
                    self.assertTrue(ov["gray_enroll_enabled"])
                    self.assertEqual(ov["inbound_categories"]["gray_enroll"], 1)

                    _, al_text = await _async_asgi_request(
                        relay_receiver.app, "GET", "/relay/support/allowlist", headers=auth
                    )
                    al = json.loads(al_text)
                    self.assertEqual(al["static_count"], 1)
                    self.assertEqual(al["count"], 1)
                    self.assertEqual(al["entries"][0]["reader_id"], "o_tester_new")

                    rm_code, rm_text = await _async_asgi_request(
                        relay_receiver.app,
                        "POST",
                        "/relay/support/allowlist/remove",
                        body=json.dumps({"reader_id": "o_tester_new"}).encode("utf-8"),
                        headers=auth,
                    )
                    self.assertEqual(rm_code, 200)
                    self.assertEqual(json.loads(rm_text), {"removed": 1})

                    # Once removed, subsequent messages go back to shadow mode.
                    code3, _ = await _async_asgi_request(
                        relay_receiver.app,
                        "POST",
                        "/relay/wechat",
                        body=json.dumps(
                            {
                                "msg_type": "text",
                                "msg_id": "h3",
                                "from_user": "o_tester_new",
                                "to_user": "gh_lib",
                                "content": "开馆时间？",
                            },
                            ensure_ascii=False,
                        ).encode("utf-8"),
                        headers=auth,
                    )
                    self.assertEqual(code3, 200)
                    await relay_receiver.app.state.support_pipeline.wait_for_idle(timeout=2.0)

                    # Re-enroll and verify clear removes all entries.
                    await _async_asgi_request(
                        relay_receiver.app,
                        "POST",
                        "/relay/wechat",
                        body=json.dumps(
                            {
                                "msg_type": "text",
                                "msg_id": "h4",
                                "from_user": "o_tester_new",
                                "to_user": "gh_lib",
                                "content": test_kw,
                            },
                            ensure_ascii=False,
                        ).encode("utf-8"),
                        headers=auth,
                    )
                    await relay_receiver.app.state.support_pipeline.wait_for_idle(timeout=2.0)
                    clr_code, clr_text = await _async_asgi_request(
                        relay_receiver.app, "POST", "/relay/support/allowlist/clear", body=b"", headers=auth
                    )
                    self.assertEqual(clr_code, 200)
                    self.assertEqual(json.loads(clr_text), {"removed": 1})

        asyncio.run(run_http())
        self.assertEqual(len(sent_calls), 3)
        self.assertEqual(sent_calls[0][1], GRAY_ENROLL_ADDED_REPLY)

    def test_empty_static_allowlist_still_gates_when_gray_enroll_keyword_set(self):
        sent_calls: list[tuple[str, str]] = []
        test_kw = "test-empty-static-passphrase"

        def fake_send(to_user: str, content: str) -> dict[str, object]:
            sent_calls.append((to_user, content))
            return {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 5, "mode": "direct_https"}

        catalog = PresetCatalog.from_corpus_dir(Path("rag-poc/corpus"))
        store = SupportStore(self.db_path, merge_enabled=False)
        try:
            responder = SupportResponder(store=store, preset_catalog=catalog)
            pipeline = SupportPipeline(
                store,
                send_text_fn=fake_send,
                auto_reply_enabled=True,
                auto_reply_allowlist=[],
                gray_enroll_keyword=test_kw,
                triage_fn=responder.triage,
            )
            pipeline.commit_handler = lambda outcome, plan: responder.apply_committed_plan(
                outcome, plan, deliver_reply_fn=pipeline.deliver_reply
            )

            async def run():
                await pipeline.start()
                try:
                    for mid, reader, content in [
                        ("e1", "o_user_1", "开馆时间？"),
                        ("e2", "o_stranger", "开馆时间？"),
                    ]:
                        p = {"to_user": "gh_lib", "from_user": reader, "msg_type": "text", "msg_id": mid, "content": content}
                        res = pipeline.ingest_sync(p)
                        await pipeline.process_ingest_side_effects(res, p)
                    await pipeline.wait_for_idle(timeout=2.0)
                    self.assertEqual(sent_calls, [])

                    for mid, reader, content in [
                        ("e3", "o_user_1", test_kw),
                        ("e4", "o_user_1", "开馆时间？"),
                        ("e5", "o_stranger", "开馆时间？"),
                    ]:
                        p = {"to_user": "gh_lib", "from_user": reader, "msg_type": "text", "msg_id": mid, "content": content}
                        res = pipeline.ingest_sync(p)
                        await pipeline.process_ingest_side_effects(res, p)
                    await pipeline.wait_for_idle(timeout=2.0)
                finally:
                    await pipeline.stop()

            asyncio.run(run())
            self.assertEqual(
                sent_calls,
                [
                    ("o_user_1", GRAY_ENROLL_ADDED_REPLY),
                    ("o_user_1", catalog.get_by_id("preset_opening_hours").body),
                ],
            )
            replies = store.list_outbound_replies(limit=10)
            shadow_readers = [r["reader_id"] for r in replies if r["status"] == "shadow"]
            self.assertEqual(shadow_readers.count("o_stranger"), 2)
            self.assertEqual(shadow_readers.count("o_user_1"), 1)
        finally:
            store.close()

if __name__ == "__main__":
    unittest.main()
