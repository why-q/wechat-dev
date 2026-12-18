"""Tests for Step 3: presets, `/v1/systemone` client, `0.` chunking, clarification, and fallback."""

from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("WECHAT_TOKEN", "test-only-token")

import relay_receiver
from support_backend import (
    DEFAULT_CLARIFY_QUESTION,
    DecisionAnswer,
    DecisionClientError,
    FALLBACK_TEMPLATE_REPLY,
    PresetCatalog,
    PresetDocument,
    SupportPipeline,
    SupportResponder,
    SupportStore,
    SystemOneClient,
    Tier2KnowledgeResponder,
    Tier2Result,
    build_chunks_from_corpus,
    build_systemone_url,
    format_grounded_answer,
    normalize_alias_text,
)
from support_backend.knowledge import KnowledgeError, list_tier2_source_files
from support_backend.templates import SYSTEM_TEMPLATE_MAP


async def _asgi_req(
    application,
    method: str,
    path: str,
    *,
    body: bytes = b"",
    headers: dict[str, str] | None = None,
) -> tuple[int, str]:
    raw_headers = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": raw_headers,
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 80),
        "state": {},
    }
    sent_done = False
    code = 500
    chunks: list[bytes] = []

    async def receive():
        nonlocal sent_done
        if sent_done:
            return {"type": "http.disconnect"}
        sent_done = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(msg):
        nonlocal code
        if msg["type"] == "http.response.start":
            code = msg["status"]
        elif msg["type"] == "http.response.body":
            chunks.append(msg.get("body", b""))

    await application(scope, receive, send)
    return code, b"".join(chunks).decode("utf-8")


def _commit_ready_for_triage(store, outcome):
    store.defer_case_routing_to_triage = True
    batch = store.get_batch(outcome.batch.batch_id)
    if batch is None:
        raise AssertionError("triage test batch disappeared")
    if batch.status == "processing":
        committed, _ = store.commit_batch_generation(
            batch.batch_id, batch.generation, route_stage="ready_for_triage",
        )
    elif batch.status == "open":
        committed = store.flush_batch(batch.batch_id)
    elif batch.status == "flushed":
        committed = outcome.__class__(
            batch=batch, event_seqs=outcome.event_seqs, route_stage=batch.route_stage,
            staff_case_id=batch.staff_case_id, same_case_reason=outcome.same_case_reason,
        )
    else:
        committed = None
    if committed is None or committed.route_stage != "ready_for_triage":
        raise AssertionError("triage test batch did not reach ready_for_triage")
    return committed


class FakeTier2Responder:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[dict[str, object]] = []

    def query(self, question: str, *, clarification_context: str = "", allow_clarify: bool = True) -> Tier2Result:
        self.calls.append(
            {
                "question": question,
                "clarification_context": clarification_context,
                "allow_clarify": allow_clarify,
            }
        )
        return self.handler(question, clarification_context, allow_clarify)


class PresetsAndKnowledgeTests(unittest.TestCase):
    def test_exact_alias_normalization_and_collision_guard(self):
        self.assertEqual(normalize_alias_text("　图书续借？？！～～... "), "图书续借")
        catalog = PresetCatalog.from_corpus_dir(Path("rag-poc/corpus"))
        self.assertGreaterEqual(len(catalog.presets), 3)

        self.assertEqual(catalog.match_exact("图书续借？！").preset_id, "preset_book_renewal")
        self.assertEqual(catalog.match_exact("  图书馆几点关门？ ").preset_id, "preset_opening_hours")
        self.assertEqual(catalog.match_exact("我要预约图书～").preset_id, "preset_book_reservation")

        # Troubleshooting or ambiguous queries MUST NOT falsely match exact aliases.
        self.assertIsNone(catalog.match_exact("图书续借出问题了"))
        self.assertIsNone(catalog.match_exact("预约"))
        self.assertIsNone(catalog.match_exact("静音舱怎么预约"))
        self.assertIsNone(catalog.match_exact("校外读者证续借"))

        with self.assertRaises(ValueError):
            PresetCatalog(
                [
                    PresetDocument("p1", "A", ("续借",), "", "body1", Path("1.a.md")),
                    PresetDocument("p2", "B", ("续借？",), "", "body2", Path("1.b.md")),
                ]
            )

    def test_zero_only_corpus_chunking_strips_yaml_and_preserves_citations(self):
        chunks = build_chunks_from_corpus(Path("rag-poc/corpus"))
        self.assertGreater(len(chunks), 20)
        file_names = {c.file_name for c in chunks}
        self.assertTrue(all(name.startswith("0.") for name in file_names))
        self.assertNotIn("1. 图书续借.md", file_names)
        self.assertNotIn("9. 本馆简介.md", file_names)

        for c in chunks:
            self.assertTrue(c.source_url.startswith("https://"))
            self.assertTrue(c.header_path.startswith("/"))
            self.assertTrue(c.section_title)
            self.assertNotIn("tags:\n", c.text)

    def test_corpus_discovery_and_chunk_reads_do_not_follow_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            corpus = root / "corpus"
            dynamic = root / "dynamic"
            corpus.mkdir()
            dynamic.mkdir()
            outside = root / "private.md"
            outside.write_text("private fixture", encoding="utf-8")
            public = corpus / "0. public.md"
            public.write_text("public opening hours", encoding="utf-8")
            (dynamic / public.name).symlink_to(outside)
            (corpus / "0. internal.md").symlink_to(public)
            swapped = corpus / "0. swapped.md"
            swapped.write_text("normal document before discovery", encoding="utf-8")

            with self.assertRaises(KnowledgeError) as rejected_link:
                list_tier2_source_files(corpus, dynamic)
            self.assertEqual(rejected_link.exception.code, "corpus_symlink")
            (dynamic / public.name).unlink()
            (corpus / "0. internal.md").unlink()
            self.assertEqual(list_tier2_source_files(corpus, dynamic), [public, swapped])

            def swap_after_discovery(*args, **kwargs):
                files = list_tier2_source_files(*args, **kwargs)
                swapped.unlink()
                swapped.symlink_to(outside)
                return files

            with patch("support_backend.knowledge.list_tier2_source_files", side_effect=swap_after_discovery):
                chunks = build_chunks_from_corpus(corpus, dynamic_corpus_dir=dynamic)
            self.assertEqual({chunk.file_name for chunk in chunks}, {public.name})
            self.assertIn("public opening hours", chunks[0].text)

            alias = root / "alias"
            alias.symlink_to(root, target_is_directory=True)
            with self.assertRaises(KnowledgeError) as rejected:
                list_tier2_source_files(alias / "corpus")
            self.assertEqual(rejected.exception.code, "corpus_missing")

    def test_empty_frontmatter_preserves_sections_across_horizontal_rule(self):
        with tempfile.TemporaryDirectory() as tmp:
            corpus = Path(tmp)
            (corpus / "0. 时刻表.md").write_bytes(
                "\ufeff--- \r\n---\t\r\n# 开馆\r\n\r\n周一开门。\r\n\r\n---\r\n\r\n# 闭馆\r\n\r\n周日闭馆。\r\n".encode("utf-8")
            )
            chunks = build_chunks_from_corpus(corpus)
        sections = {chunk.section_title: chunk.text for chunk in chunks}
        self.assertIn("周一开门。", sections.get("开馆", ""))
        self.assertIn("周日闭馆。", sections.get("闭馆", ""))

    def test_long_and_short_grounded_answer_formatting(self):
        short_out, is_long_1 = format_grounded_answer(
            answer="日常每天 8:00 至 22:00 开放。",
            short_conclusion="日常 8:00–22:00 开放。",
            source_url="https://www.lib.stu.edu.cn/article-11.html",
            section_title="图书借还",
            long_threshold=100,
        )
        self.assertFalse(is_long_1)
        self.assertEqual(short_out, "日常每天 8:00 至 22:00 开放。")

        long_out, is_long_2 = format_grounded_answer(
            answer="这是一段很长的详细说明。" * 30 + " 还带了模型瞎编链接 https://fake.example/123",
            short_conclusion="预约图书归还后保留3天，请登录系统操作（详见 https://fake.example/123）。",
            source_url="https://www.lib.stu.edu.cn/article-11.html",
            section_title="预约图书",
            long_threshold=80,
        )
        self.assertTrue(is_long_2)
        self.assertNotIn("fake.example", long_out)
        self.assertIn("具体请参考 https://www.lib.stu.edu.cn/article-11.html 下的「预约图书」节。", long_out)

    def test_strip_model_urls_preserves_adjacent_chinese_text(self):
        from support_backend.knowledge import strip_model_urls

        self.assertEqual(
            strip_model_urls("详见https://fake.example/123，请携带校园卡办理"),
            "详见[链接已核对省略]，请携带校园卡办理",
        )
        self.assertEqual(
            strip_model_urls("访问www.fake.example/path了解详情"),
            "访问[链接已核对省略]了解详情",
        )
        self.assertEqual(
            strip_model_urls("（详见 https://fake.example/guide?a=1&b=2）。"),
            "（详见 [链接已核对省略]）。",
        )


class SystemOneClientLoopbackTests(unittest.TestCase):
    def test_url_normalization(self):
        self.assertEqual(build_systemone_url("https://api.example.com"), "https://api.example.com/v1/systemone")
        self.assertEqual(build_systemone_url("https://api.example.com/"), "https://api.example.com/v1/systemone")
        self.assertEqual(build_systemone_url("https://api.example.com/v1"), "https://api.example.com/v1/systemone")
        self.assertEqual(build_systemone_url("https://api.example.com/v1/systemone"), "https://api.example.com/v1/systemone")
        with self.assertRaises(ValueError):
            build_systemone_url("https://user:pass@api.example.com")

    def test_systemone_http_loopback_and_timeout(self):
        received: list[tuple[str, dict]] = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("content-length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                received.append((self.path, body))
                if body.get("state") == "slow":
                    time.sleep(0.35)
                resp = {
                    "answers": {
                        "route": {"choice": "public_qa", "confidence": 0.92, "probabilities": {"public_qa": 0.92}},
                        "preset_id": {"choice": "none", "confidence": 0.88, "probabilities": {"none": 0.88}},
                    }
                }
                encoded = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(encoded)))
                self.end_headers()
                try:
                    self.wfile.write(encoded)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.dict(os.environ, {"SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "1"}, clear=False):
                client = SystemOneClient(
                    base_url=f"http://127.0.0.1:{port}",
                    api_key="test-key",
                    model="decision-model-preview",
                    timeout_seconds=0.15,
                )
                answers, duration_ms = client.evaluate(
                    state="图书续借失败怎么办",
                    questions={"route": {"type": "choice", "instructions": "r", "criteria": {"public_qa": "qa"}}, "preset_id": {"type": "choice", "instructions": "p", "criteria": {"none": "n"}}},
                )
                self.assertEqual(received[0][0], "/v1/systemone")
                self.assertEqual(received[0][1]["model"], "decision-model-preview")
                self.assertEqual(answers["route"].choice, "public_qa")
                self.assertAlmostEqual(answers["route"].confidence or 0.0, 0.92)
                self.assertGreaterEqual(duration_ms, 0)

                with self.assertRaises(Exception) as ctx:
                    client.evaluate(state="slow", questions={"route": {"type": "choice", "instructions": "r", "criteria": {"public_qa": "qa"}}})
                self.assertEqual(ctx.exception.reason_code, "timeout")
        finally:
            server.shutdown()
            server.server_close()

    def test_systemone_ssrf_dns_pinning_allow_private_and_http_exception(self):
        import http.client
        import socket
        from support_backend.decision_client import DecisionClientError

        q = {"route": {"type": "choice", "instructions": "r", "criteria": {"public_qa": "qa"}}}

        # 1) DNS rebinding to loopback is blocked at connection time when allow_private=False.
        rebind_client = SystemOneClient(
            base_url="https://rebind.example.com",
            api_key="test-key",
            allow_private=False,
        )
        fake_loopback_dns = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
        with (
            patch("support_backend.shared.socket.getaddrinfo", return_value=fake_loopback_dns),
            patch("support_backend.shared.socket.create_connection") as mock_connect,
        ):
            with self.assertRaises(DecisionClientError) as ctx_ssrf:
                rebind_client.evaluate(state="hello", questions=q)
        self.assertTrue(ctx_ssrf.exception.reason_code.startswith("transport_"))
        mock_connect.assert_not_called()

        # 2) Metadata IP is blocked even when allow_private=True.
        priv_rebind_client = SystemOneClient(
            base_url="https://meta.example.com",
            api_key="test-key",
            allow_private=True,
        )
        fake_meta_dns = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))]
        with (
            patch("support_backend.shared.socket.getaddrinfo", return_value=fake_meta_dns),
            patch("support_backend.shared.socket.create_connection") as mock_meta_connect,
        ):
            with self.assertRaises(DecisionClientError) as ctx_meta:
                priv_rebind_client.evaluate(state="hello", questions=q)
        self.assertTrue(ctx_meta.exception.reason_code.startswith("transport_"))
        mock_meta_connect.assert_not_called()

        # 3) Explicit allow_private=True succeeds against loopback even if env disables private URLs.
        class OkHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("content-length") or 0)
                if length:
                    self.rfile.read(length)
                encoded = json.dumps({"answers": {"route": {"choice": "public_qa", "confidence": 0.9}}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        server = ThreadingHTTPServer(("127.0.0.1", 0), OkHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.dict(os.environ, {"SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "0"}, clear=False):
                priv_client = SystemOneClient(
                    base_url=f"http://127.0.0.1:{port}",
                    api_key="test-key",
                    allow_private=True,
                )
                answers, _ = priv_client.evaluate(state="hello", questions=q)
                self.assertEqual(answers["route"].choice, "public_qa")
        finally:
            server.shutdown()
            server.server_close()

        # 4) http.client.HTTPException (IncompleteRead / BadStatusLine) maps to DecisionClientError.
        for exc_obj, expected_code in (
            (http.client.IncompleteRead(b"partial"), "transport_IncompleteRead"),
            (http.client.BadStatusLine("garbage"), "transport_BadStatusLine"),
        ):
            with patch("support_backend.decision_client._NO_REDIRECT_OPENER.open", side_effect=exc_obj):
                with self.assertRaises(DecisionClientError) as ctx_http:
                    rebind_client.evaluate(state="hello", questions=q)
            self.assertEqual(ctx_http.exception.reason_code, expected_code)


class Step3OrchestrationTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "step3.db"
        self.log_path = Path(self.tmpdir.name) / "relay.jsonl"
        self.catalog = PresetCatalog.from_corpus_dir(Path("rag-poc/corpus"))

    def tearDown(self):
        self.tmpdir.cleanup()

    def _run_question(self, pipeline: SupportPipeline, msg_id: str, reader: str, text: str) -> None:
        payload = {
            "to_user": "gh_lib",
            "from_user": reader,
            "msg_type": "text",
            "msg_id": msg_id,
            "content": text,
        }
        res = pipeline.ingest_sync(payload)
        return res, payload

    def test_explicit_feedback_records_question_and_sends_receipt(self):
        sent = []

        def send(reader_id, content):
            sent.append((reader_id, content))
            return {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 1}

        store = SupportStore(self.db_path, merge_enabled=False)
        try:
            pipeline = SupportPipeline(store, send_text_fn=send, auto_reply_enabled=True)
            text = "反馈：为什么刚才说的开馆时间不对？"
            result, payload = self._run_question(pipeline, "feedback1", "reader", text)
            self.assertEqual(result.filter_decision.category, "feedback")
            self.assertIsNotNone(result.feedback_id)
            self.assertIsNone(result.batch)
            asyncio.run(pipeline.process_ingest_side_effects(result, payload))
            self.assertEqual(store.list_feedbacks()[0]["content"], text)
            self.assertIn("感谢您的意见与反馈", sent[0][1])
        finally:
            store.close()

    def test_decision_timeout_degrades_to_tier2_and_delivery_failure_keeps_staff_todo(self):
        sent: list[tuple[str, str]] = []

        def flaky_send(to_user: str, content: str) -> dict[str, object]:
            sent.append((to_user, content))
            if "登记至馆员待办队列" in content:
                raise RuntimeError("wechat timeout")
            return {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 5, "mode": "direct_https"}

        class TimeoutDecisionClient:
            def evaluate(self, *, state, questions):
                from support_backend import DecisionClientError
                raise DecisionClientError("timeout")

        def tier2_handler(q: str, ctx: str, allow_clarify: bool) -> Tier2Result:
            if "续借出问题" in q:
                return Tier2Result(
                    outcome="answered",
                    reply_text=(
                        "请先检查图书是否已逾期或被他人预约，若仍失败可联系总服务台。"
                        + "图书馆规则说明。" * 400
                    ),
                    short_conclusion="检查是否逾期或被预约。",
                    source_url="https://www.lib.stu.edu.cn/faq-page",
                    section_title="书刊借阅",
                )
            return Tier2Result(outcome="unsupported")

        tier2 = FakeTier2Responder(tier2_handler)
        store = SupportStore(self.db_path, merge_enabled=False)
        responder = SupportResponder(
            store=store,
            preset_catalog=self.catalog,
            decision_client=TimeoutDecisionClient(),
            knowledge_responder=tier2,
        )
        pipeline = SupportPipeline(
            store,
            send_text_fn=flaky_send,
            auto_reply_enabled=True,
            triage_fn=responder.triage,
        )
        pipeline.commit_handler = lambda outcome, plan: responder.apply_committed_plan(
            outcome, plan, deliver_reply_fn=pipeline.deliver_reply
        )

        async def scenario():
            await pipeline.start()
            try:
                for mid, reader, text in [
                    ("d1", "o_exact", "图书续借？"),
                    ("d2", "o_timeout_ok", "图书续借出问题了怎么排查"),
                    ("d3", "o_fallback_fail", "怎么查询我在学校图书馆的个人欠款详情"),
                ]:
                    res, payload = self._run_question(pipeline, mid, reader, text)
                    await pipeline.process_ingest_side_effects(res, payload)
                await pipeline.wait_for_idle(timeout=2.0)
            finally:
                await pipeline.stop()
                store.close()

        asyncio.run(scenario())

        # Re-open store to verify persisted audit & staff to-do despite send exception.
        verify_store = SupportStore(self.db_path, merge_enabled=False)
        try:
            runs_by_batch = {r["batch_id"]: r for r in verify_store.list_triage_runs(limit=10)}
            self.assertEqual(
                [runs_by_batch[1]["stage_path"], runs_by_batch[2]["stage_path"], runs_by_batch[3]["stage_path"]],
                ["exact_alias", "tier2_short", "tier2_fallback"],
            )
            self.assertEqual(runs_by_batch[2]["decision_route"], "timeout")
            tier2_reply = next(content for user, content in sent if user == "o_timeout_ok")
            self.assertTrue(tier2_reply.endswith("\n\n" + SYSTEM_TEMPLATE_MAP["ai_disclosure"].default_body))
            self.assertIn("反馈：具体问题", tier2_reply)
            self.assertIn("需人工协助，请发送「人工」。", tier2_reply)
            self.assertLessEqual(len(tier2_reply.encode("utf-8")), relay_receiver.MAX_CUSTOMER_MESSAGE_BYTES)
            cases = verify_store.list_staff_cases(status="open")
            self.assertEqual(len(cases), 1)
            self.assertIn("个人欠款详情", cases[0]["summary"])
            replies = verify_store.list_outbound_replies(limit=10)
            unconfirmed = [r for r in replies if r["status"] == "unknown"]
            self.assertEqual([r["reader_id"] for r in unconfirmed], ["o_fallback_fail"])
            self.assertIn("o_exact", {user for user, _ in sent})
        finally:
            verify_store.close()

    def test_single_clarification_limit_and_preemption_do_not_consume_early(self):
        class ClarifyDecisionClient:
            def __init__(self) -> None:
                self.calls = 0

            def evaluate(self, *, state, questions):
                from support_backend import DecisionAnswer
                self.calls += 1
                q_text = state["question"]
                if "静音舱" in q_text and "东海岸" in q_text:
                    return ({"route": DecisionAnswer(choice="public_qa"), "preset_id": DecisionAnswer(choice="none", confidence=0.1)}, 10)
                return ({"route": DecisionAnswer(choice="clarify", confidence=0.9), "preset_id": DecisionAnswer(choice="none", confidence=0.1)}, 12)

        async def slow_tier2_handler_wrap(outcome):
            return await responder.triage(outcome)

        class SlowTier2:
            def query(self, question: str, *, clarification_context: str = "", allow_clarify: bool = True):
                if "静音舱" in question and "东海岸" in question:
                    return Tier2Result(
                        outcome="answered",
                        reply_text="东海岸静音舱请通过图书馆空间预约系统办理。",
                        source_url="https://www.lib.stu.edu.cn/article-11.html",
                        section_title="空间预约",
                    )
                return Tier2Result(outcome="need_clarify", clarify_question="请问需要哪方面的详情？")

        decision = ClarifyDecisionClient()
        store = SupportStore(self.db_path, merge_enabled=False, max_preempts=2)
        responder = SupportResponder(
            store=store,
            preset_catalog=self.catalog,
            decision_client=decision,
            knowledge_responder=SlowTier2(),
            clarify_generator=lambda q, sys_p: "请问您想预约图书，还是预约静音舱/研讨室等空间？",
        )
        pipeline = SupportPipeline(store, auto_reply_enabled=False, triage_fn=slow_tier2_handler_wrap)
        pipeline.commit_handler = lambda outcome, plan: responder.apply_committed_plan(
            outcome, plan, deliver_reply_fn=pipeline.deliver_reply
        )

        async def run():
            await pipeline.start()
            try:
                # User 1: asks ambiguous "预约" -> single clarification prompt stored.
                res1, p1 = self._run_question(pipeline, "c1", "o_c1", "预约")
                await pipeline.process_ingest_side_effects(res1, p1)
                await pipeline.wait_for_idle(timeout=2.0)
                self.assertEqual(store.overview_metrics()["active_clarifications"], 1)

                # User 1 replies with two quick split bubbles ("静音舱" then "东海岸"), exercising preemption.
                res2, p2 = self._run_question(pipeline, "c2", "o_c1", "静音舱")
                await pipeline.process_ingest_side_effects(res2, p2)
                res3, p3 = self._run_question(pipeline, "c3", "o_c1", "东海岸")
                await pipeline.process_ingest_side_effects(res3, p3)
                await pipeline.wait_for_idle(timeout=2.0)

                self.assertEqual(store.overview_metrics()["active_clarifications"], 0)

                # User 2: hits clarify ONCE, replies ambiguously again -> hits 1-clarification limit -> Fallback + staff_todo!
                res4, p4 = self._run_question(pipeline, "c4", "o_c2", "请问一下那个")
                await pipeline.process_ingest_side_effects(res4, p4)
                await pipeline.wait_for_idle(timeout=2.0)

                res5, p5 = self._run_question(pipeline, "c5", "o_c2", "就是那个")
                await pipeline.process_ingest_side_effects(res5, p5)
                await pipeline.wait_for_idle(timeout=2.0)
            finally:
                await pipeline.stop()

        asyncio.run(run())
        try:
            runs = list(reversed(store.list_triage_runs(limit=10)))
            self.assertEqual(runs[0]["stage_path"], "decision_clarify")
            self.assertEqual(runs[1]["stage_path"], "tier2_short")
            self.assertIn("东海岸", runs[1]["reply_preview"])
            self.assertEqual(runs[2]["stage_path"], "decision_clarify")
            self.assertEqual(runs[3]["stage_path"], "clarify_limit_fallback")
            self.assertEqual(store.overview_metrics()["open_staff_cases"], 1)
        finally:
            store.close()

    def test_http_endpoints_triage_runs_and_presets(self):
        token = "step3-http-tok"
        auth = {"authorization": f"Bearer {token}"}

        async def run_http():
            with (
                patch.object(relay_receiver, "_AUTH_TOKEN", token),
                patch.object(relay_receiver, "_LOG_PATH", self.log_path),
                patch.object(relay_receiver, "_SUPPORT_DB_PATH_RAW", str(self.db_path)),
                patch.object(relay_receiver, "_SUPPORT_CORPUS_DIR_RAW", "rag-poc/corpus"),
                patch.object(relay_receiver, "_SUPPORT_INDEX_DIR_RAW", str(Path(self.tmpdir.name) / "no_index")),
                patch.dict(os.environ, {"SUPPORT_DECISION_BASE_URL": "", "SUPPORT_DECISION_API_KEY": ""}, clear=False),
                patch.object(relay_receiver, "_SUPPORT_MERGE_ENABLED", False),
                patch.object(relay_receiver, "_SUPPORT_AUTO_REPLY_ENABLED", False),
            ):
                async with relay_receiver._lifespan(relay_receiver.app):
                    _, p_text = await _asgi_req(relay_receiver.app, "GET", "/relay/support/presets", headers=auth)
                    presets_body = json.loads(p_text)
                    self.assertGreaterEqual(presets_body["count"], 3)

                    code, _ = await _asgi_req(
                        relay_receiver.app,
                        "POST",
                        "/relay/wechat",
                        body=json.dumps(
                            {
                                "msg_type": "text",
                                "msg_id": "step3_exact_1",
                                "from_user": "o_http",
                                "to_user": "gh_lib",
                                "content": "开馆时间？",
                            },
                            ensure_ascii=False,
                        ).encode("utf-8"),
                        headers=auth,
                    )
                    self.assertEqual(code, 200)
                    await relay_receiver.app.state.support_pipeline.wait_for_idle(timeout=2.0)

                    _, runs_text = await _asgi_req(
                        relay_receiver.app, "GET", "/relay/support/triage-runs", headers=auth
                    )
                    runs = json.loads(runs_text)
                    self.assertEqual(runs["count"], 1)
                    self.assertEqual(runs["runs"][0]["stage_path"], "exact_alias")
                    self.assertEqual(runs["runs"][0]["preset_id"], "preset_opening_hours")

        asyncio.run(run_http())

    def test_joint_systemone_case_relation_followup_new_topic_ack_exact_alias_and_timeout_fallback(self):
        from support_backend.decision_client import DecisionAnswer, DecisionClientError

        async def scenario():
            store = SupportStore(
                self.db_path,
                merge_enabled=False,
                defer_case_routing_to_triage=True,
            )
            sent: list[tuple[str, str]] = []
            decision_calls: list[dict[str, object]] = []
            next_decision: dict[str, object] = {"mode": "ok", "answers": {}}

            class FakeDecisionClient:
                def evaluate(self, *, state, questions, timeout_seconds=None):
                    decision_calls.append({"state": state, "questions": questions})
                    if next_decision["mode"] == "timeout":
                        raise DecisionClientError("timeout")
                    return next_decision["answers"], 120

            class FakeKnowledge:
                def query(self, question, *, clarification_context="", allow_clarify=True):
                    if "打印机" in question:
                        return Tier2Result(
                            outcome="answered",
                            reply_text="三楼自助打印黑白每页 0.2 元。",
                            source_url="https://lib.stu.edu.cn/print",
                            section_title="自助打印",
                            is_long_formatted=False,
                        )
                    return Tier2Result(outcome="no_evidence", reply_text="")

            responder = SupportResponder(
                store=store,
                preset_catalog=self.catalog,
                decision_client=FakeDecisionClient(),
                knowledge_responder=FakeKnowledge(),
            )

            def fake_send(to_user: str, content: str):
                sent.append((to_user, content))
                return {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 5}

            pipeline = SupportPipeline(
                store,
                send_text_fn=fake_send,
                auto_reply_enabled=True,
                triage_fn=responder.triage,
            )
            pipeline.commit_handler = lambda outcome, plan: responder.apply_committed_plan(
                outcome, plan, deliver_reply_fn=pipeline.deliver_reply
            )
            await pipeline.start()
            try:
                # Seed an active `replied` case for reader o_rel
                case = store.create_staff_case(
                    account_id="gh_lib",
                    reader_id="o_rel",
                    summary="静音舱怎么预约",
                    latest_message="静音舱怎么预约？",
                )
                store.mark_staff_case_replied(
                    case.case_id,
                    "静音舱可以通过预约系统提前一天预约。",
                    operator_username="lib_staff",
                )

                # 1) Layer 0 exact alias ("开馆时间") must NOT hijack old replied case or call SystemOne
                res0, p0 = self._run_question(pipeline, "rel_0", "o_rel", "开馆时间")
                await pipeline.process_ingest_side_effects(res0, p0)
                await pipeline.wait_for_idle(timeout=2.0)
                self.assertEqual(len(decision_calls), 0)
                self.assertIn("8:00", sent[-1][1])
                self.assertEqual(len(store.list_staff_cases(status="replied")), 1)

                # 2) Layer 1 new_topic: unrelated short question within minutes goes to Tier 2, keeps old case untouched
                next_decision["mode"] = "ok"
                next_decision["answers"] = {
                    "route": DecisionAnswer(choice="public_qa", confidence=0.92),
                    "preset_id": DecisionAnswer(choice="none", confidence=0.95),
                    "case_relation": DecisionAnswer(choice="new_topic", confidence=0.94),
                }
                res1, p1 = self._run_question(pipeline, "rel_1", "o_rel", "三楼打印机怎么收费")
                await pipeline.process_ingest_side_effects(res1, p1)
                await pipeline.wait_for_idle(timeout=2.0)
                self.assertEqual(len(decision_calls), 1)
                self.assertIn("active_staff_case", decision_calls[-1]["state"])
                self.assertIn("case_relation", decision_calls[-1]["questions"])
                self.assertIn("每页 0.2 元", sent[-1][1])
                # Old silent-pod case remains replied and unpolluted
                self.assertEqual(len(store.list_staff_cases(status="replied")), 1)
                self.assertEqual(len(store.list_staff_cases(status="open")), 0)

                # 3) Layer 1 same_case_followup: zero-overlap follow-up flips replied -> open & appends to SAME case
                next_decision["answers"] = {
                    "route": DecisionAnswer(choice="clarify", confidence=0.60),
                    "preset_id": DecisionAnswer(choice="none", confidence=0.90),
                    "case_relation": DecisionAnswer(choice="same_case_followup", confidence=0.5),
                }
                sent_before_followup = len(sent)
                res2, p2 = self._run_question(pipeline, "rel_2", "o_rel", "那周末也能约吗？")
                await pipeline.process_ingest_side_effects(res2, p2)
                await pipeline.wait_for_idle(timeout=2.0)
                self.assertEqual(len(sent), sent_before_followup)
                open_cases = store.list_staff_cases(status="open")
                self.assertEqual(len(open_cases), 1)
                self.assertEqual(open_cases[0]["case_id"], case.case_id)
                self.assertEqual(open_cases[0]["messages"][-1]["content"], "那周末也能约吗？")

                # Staff replies again -> replied
                store.mark_staff_case_replied(
                    case.case_id,
                    "周末同样开放预约，规则一致。",
                    operator_username="lib_staff",
                )

                # 4) Layer 1 same_case_ack: natural-language resolution closes replied case silently
                sent_before_ack = len(sent)
                next_decision["answers"] = {
                    "route": DecisionAnswer(choice="unknown", confidence=0.80),
                    "preset_id": DecisionAnswer(choice="none", confidence=0.95),
                    "case_relation": DecisionAnswer(choice="same_case_ack", confidence=0.93),
                }
                res3, p3 = self._run_question(pipeline, "rel_3", "o_rel", "刚约上了，太棒了")
                await pipeline.process_ingest_side_effects(res3, p3)
                await pipeline.wait_for_idle(timeout=2.0)
                self.assertEqual(len(sent), sent_before_ack)
                closed_cases = store.list_staff_cases(status="closed")
                self.assertEqual(len(closed_cases), 1)
                self.assertEqual(closed_cases[0]["case_id"], case.case_id)
                self.assertEqual(closed_cases[0]["closed_by"], "auto:reader_ack")

                # 5) Layer 2 timeout fallback: blind time window is GONE (new short topic NOT hijacked),
                #    while explicit follow-up marker STILL attaches cleanly.
                case2 = store.create_staff_case(
                    account_id="gh_lib",
                    reader_id="o_rel_timeout",
                    summary="静音舱刷卡打不开",
                    latest_message="静音舱门禁刷卡打不开",
                )
                store.mark_staff_case_replied(
                    case2.case_id,
                    "请重新刷校园卡试一下。",
                    operator_username="lib_staff",
                )
                next_decision["mode"] = "timeout"

                # Unrelated short topic during timeout -> answered by Tier 2, NOT hijacked!
                res4, p4 = self._run_question(pipeline, "rel_4", "o_rel_timeout", "三楼打印机怎么收费")
                await pipeline.process_ingest_side_effects(res4, p4)
                await pipeline.wait_for_idle(timeout=2.0)
                self.assertIn("每页 0.2 元", sent[-1][1])
                self.assertEqual(len(store.list_staff_cases(status="replied")), 1)

                # Explicit follow-up marker during timeout -> attaches to case2 & flips replied -> open
                sent_before_followup = len(sent)
                res5, p5 = self._run_question(pipeline, "rel_5", "o_rel_timeout", "试过了还是不行")
                await pipeline.process_ingest_side_effects(res5, p5)
                await pipeline.wait_for_idle(timeout=2.0)
                self.assertEqual(len(sent), sent_before_followup)
                open_after = store.list_staff_cases(status="open")
                self.assertEqual(len(open_after), 1)
                self.assertEqual(open_after[0]["case_id"], case2.case_id)
            finally:
                await pipeline.stop()
                store.close()

        asyncio.run(scenario())


class StaffChatResponderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = Mock(spec=SupportStore)
        self.store.list_active_learned_rules.return_value = []
        self.store.get_builtin_template_overrides.return_value = {}
        self.decision = Mock(spec=SystemOneClient)
        self.decision.evaluate.return_value = ({"route": DecisionAnswer(choice="public_qa", confidence=0.9)}, 1)
        self.knowledge = Mock(spec=Tier2KnowledgeResponder)
        self.responder = SupportResponder(
            store=self.store,
            preset_catalog=PresetCatalog([
                PresetDocument("renewal", "图书续借", ("图书续借",), "", "从读者中心办理续借。", Path("1.续借.md")),
            ]),
            decision_client=self.decision,
            knowledge_responder=self.knowledge,
        )
        self.store.reset_mock()

    def tearDown(self):
        self.assertEqual(self.store.mock_calls, [])

    async def test_staff_chat_current_exact_alias_ignores_history(self):
        reply = await self.responder.answer_staff_chat("　图书续借？！", [("几点关门？", "晚上十点。")])

        self.assertEqual(reply, "从读者中心办理续借。")
        self.decision.evaluate.assert_not_called()
        self.knowledge.query.assert_not_called()

    async def test_staff_chat_explicit_handoff_and_feedback_skip_models(self):
        for question, notice in (
            ("转人工客服！", "不会转人工"),
            ("请帮我转人工客服。", "不会转人工"),
            ("转人工：我需要核实借阅明细", "不会转人工"),
            ("我要反馈", "不会记录"),
            ("反馈：你刚才答错了", "不会记录"),
            ("反馈：昨天我被多扣费了", "不会记录"),
        ):
            with self.subTest(question=question):
                reply = await self.responder.answer_staff_chat(question, [])
                self.assertIn("试问", reply)
                self.assertIn(notice, reply)
        self.decision.evaluate.assert_not_called()
        self.knowledge.query.assert_not_called()

    async def test_staff_chat_follow_up_uses_prior_questions_and_answers(self):
        history = [("外校师生能办理哪种证？", "可以申请校外读者证。"), ("在哪办理？", "在服务台办理。")]

        def decide(*, state, questions):
            has_context = state.get("staff_chat_history") == [
                {"question": q, "answer": a} for q, a in history
            ]
            self.assertNotIn("active_staff_case", state)
            self.assertNotIn("case_relation", questions)
            return ({"route": DecisionAnswer(choice="public_qa" if has_context else "clarify", confidence=0.9)}, 1)

        def retrieve(question, *, clarification_context, allow_clarify):
            if question == "要交押金吗？" and "校外读者证" in clarification_context:
                return Tier2Result(outcome="answered", reply_text="校外读者证借阅需要交押金。")
            return Tier2Result(outcome="unsupported")

        self.decision.evaluate.side_effect = decide
        self.knowledge.query.side_effect = retrieve
        self.assertEqual(
            await self.responder.answer_staff_chat("要交押金吗？", history),
            "校外读者证借阅需要交押金。",
        )

    async def test_staff_chat_action_routes_do_not_claim_to_create_records(self):
        for route, notice in (("staff_action", "不会创建工单"), ("feedback", "不会记录"), ("emergency", "未通知馆员")):
            with self.subTest(route=route):
                self.decision.evaluate.return_value = ({"route": DecisionAnswer(choice=route, confidence=0.9)}, 1)
                reply = await self.responder.answer_staff_chat("想核实一项馆内服务。", [])
                self.assertIn("试问", reply)
                self.assertIn(notice, reply)

        self.decision.evaluate.return_value = ({"route": DecisionAnswer(choice="public_qa", confidence=0.9)}, 1)
        for receipt in ("已为您转接人工。", "已记录您的反馈。"):
            with self.subTest(receipt=receipt):
                self.knowledge.query.return_value = Tier2Result(outcome="answered", reply_text=receipt)
                reply = await self.responder.answer_staff_chat("想核实一项馆内服务。", [])
                self.assertNotIn(receipt, reply)
                self.assertIn("暂未找到", reply)

    async def test_staff_chat_no_answer_is_distinct_from_upstream_failure(self):
        question = "能查到某一项服务的具体明细吗？"
        self.knowledge.query.return_value = Tier2Result(outcome="unsupported")
        self.assertIn("暂未找到", await self.responder.answer_staff_chat(question, []))

        for method, error in (
            (self.knowledge.query, KnowledgeError("llm_synthesis_failed", question)),
            (self.decision.evaluate, DecisionClientError("timeout")),
        ):
            with self.subTest(error=type(error).__name__):
                method.side_effect = error
                with self.assertRaises(RuntimeError) as caught:
                    await self.responder.answer_staff_chat(question, [])
                self.assertNotIn(question, str(caught.exception))
                method.side_effect = None


class PipelineFiltersAndKnowledgeRegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "regression.db"
        self.catalog = PresetCatalog.from_corpus_dir(Path("rag-poc/corpus"))

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_emergency_filter_book_queries_vs_trapped_with_phone_and_card(self):
        from support_backend.filters import classify_message

        # Book / equipment / locker / card lookup queries MUST NOT trigger emergency.
        for non_emergency in (
            "火灾预防的书",
            "急救知识的书",
            "消防安全方面的书",
            "急救箱在哪借",
            "请问图书馆有没有关于火灾逃生和急救方面的书籍？",
            "请问图书馆现在有急救知识的书可以借吗？",
            "请问哪里可以快速找到关于火灾逃生的书籍？",
            "《火灾发生时的应急处理》这本书在几楼？",
            "我正在写一篇关于校园火灾预防的论文，怎么查相关文献？",
            "请问急救箱现在在几楼服务台？",
            "请问有关晕倒急救科普的书在几楼？",
            "储物柜打不开，书包被锁在里面了",
            "存包柜坏了，我的书包锁在里面，能帮我开一下吗？",
            "我的书包被锁在自习室了，怎么找阿姨开门？",
            "校园卡被锁在自助借还机里了",
            "请问如果闭馆了书包还锁在储物柜里怎么办？",
            "我的书包被锁在储物柜里面了",
            "怎么锁定储物柜",
        ):
            decision = classify_message("text", non_emergency)
            self.assertEqual(decision.category, "question", f"false emergency for {non_emergency!r}")

        # Unambiguous live physical / medical / trapped emergencies MUST trigger emergency.
        for emergency in (
            "三楼期刊室起火！",
            "图书区着火！",
            "二楼文献阅览室漏电！",
            "二楼卫生间水管爆管大量漏水了！",
            "我被锁在图书馆里面出不去了！",
            "我被锁在图书馆里面了，门禁卡刷不开，手机快没电了",
            "二楼有同学晕倒了",
            "我被反锁在洗手间里了，手机快没电了",
            "门打不开出不去了，刷校园卡也没用",
            "图书馆着火了！",
            "三楼有人晕倒了，急救箱在哪借",
            "救命！电梯困住了",
            "快打120，这边有人突发心脏病",
        ):
            decision = classify_message("text", emergency)
            self.assertEqual(decision.category, "emergency", f"missed emergency for {emergency!r}")

    def test_default_same_case_matcher_new_topic_stopwords_and_window_expiry(self):
        from support_backend.filters import default_same_case_matcher

        open_case = {
            "summary": "东海岸图书馆静音舱预约失败",
            "latest_message": "请问老师东海岸图书馆静音舱怎么预约不了",
            "updated_at_epoch": 1000.0,
        }

        # Distinct new topics starting with generic polite openers MUST NOT hijack the case.
        for msg in (
            "请问一下图书馆几点关门？",
            "还有饮水机在哪里",
            "另外怎么借书",
        ):
            is_same, reason = default_same_case_matcher(msg, open_case, now_epoch=1100.0)
            self.assertFalse(is_same, f"expected new topic for {msg!r}, got {reason}")
            self.assertEqual(reason, "distinct_new_topic")

        # Shared domain stopwords ("东海岸", "图书馆", "请问", "老师", "怎么") MUST NOT trigger bigram overlap.
        is_same, reason = default_same_case_matcher(
            "东海岸图书馆打印机怎么收费",
            open_case,
            now_epoch=1100.0,
        )
        self.assertFalse(is_same)
        self.assertEqual(reason, "distinct_new_topic")

        # Expired continuation window MUST return False even with a strong follow-up marker.
        expired, exp_reason = default_same_case_matcher(
            "试过了还是不行",
            open_case,
            now_epoch=1000.0 + 1801.0,
            continuation_window_seconds=1800.0,
        )
        self.assertFalse(expired)
        self.assertEqual(exp_reason, "continuation_window_expired")

        # Within window, strong follow-up marker still matches.
        valid, valid_reason = default_same_case_matcher(
            "试过了还是不行",
            open_case,
            now_epoch=1000.0 + 300.0,
            continuation_window_seconds=1800.0,
        )
        self.assertTrue(valid)
        self.assertEqual(valid_reason, "follow_up_marker")

    def test_sync_clarify_generator_offloaded_to_thread_and_async_supported(self):
        store = SupportStore(self.db_path, merge_enabled=False)
        try:
            loop_thread_id: list[int] = []
            gen_thread_id: list[int] = []
            concurrent_ticks: list[int] = []

            def blocking_clarify(question: str, system_prompt: str) -> str:
                gen_thread_id.append(threading.get_ident())
                time.sleep(0.08)
                return "请问您具体想咨询哪项图书馆业务？"

            responder = SupportResponder(
                store=store,
                preset_catalog=self.catalog,
                clarify_generator=blocking_clarify,
            )

            async def run_sync_check():
                loop_thread_id.append(threading.get_ident())

                async def ticker():
                    for i in range(3):
                        await asyncio.sleep(0.015)
                        concurrent_ticks.append(i)

                q_res, _ = await asyncio.gather(
                    responder._generate_clarify_question("预约"),
                    ticker(),
                )
                return q_res

            reply = asyncio.run(run_sync_check())
            self.assertEqual(reply, "请问您具体想咨询哪项图书馆业务？")
            self.assertNotEqual(gen_thread_id[0], loop_thread_id[0])
            self.assertEqual(len(concurrent_ticks), 3)

            async def async_clarify(question: str, system_prompt: str) -> str:
                await asyncio.sleep(0)
                return "请问是哪个校区？"

            responder.clarify_generator = async_clarify
            self.assertEqual(asyncio.run(responder._generate_clarify_question("预约")), "请问是哪个校区？")
        finally:
            store.close()

    def test_out_of_order_immediate_spawn_never_cancels_newer_generation(self):
        store = SupportStore(self.db_path, merge_enabled=False, max_preempts=2)
        completed_gens: list[int] = []
        cancelled_gens: list[int] = []

        async def slow_triage(outcome):
            gen = outcome.batch.generation
            try:
                await asyncio.sleep(0.08)
            except asyncio.CancelledError:
                cancelled_gens.append(gen)
                raise
            completed_gens.append(gen)
            return None

        pipeline = SupportPipeline(store, triage_fn=slow_triage)

        async def scenario():
            await pipeline.start()
            try:
                p1 = {"to_user": "gh_lib", "from_user": "o_ooo", "msg_type": "text", "msg_id": "ooo1", "content": "第一句"}
                res1 = pipeline.ingest_sync(p1)
                p2 = {"to_user": "gh_lib", "from_user": "o_ooo", "msg_type": "text", "msg_id": "ooo2", "content": "第二句"}
                res2 = pipeline.ingest_sync(p2)
                self.assertEqual(res1.batch.batch_id, res2.batch.batch_id)
                self.assertEqual((res1.batch.generation, res2.batch.generation), (1, 2))

                # Deliver newer gen=2 side effects FIRST, then stale gen=1 side effects SECOND.
                await pipeline.process_ingest_side_effects(res2, p2)
                await asyncio.sleep(0.01)
                await pipeline.process_ingest_side_effects(res1, p1)
                await pipeline.wait_for_idle(timeout=2.0)
            finally:
                await pipeline.stop()

        asyncio.run(scenario())
        try:
            self.assertEqual(cancelled_gens, [])
            self.assertEqual(completed_gens, [2])
            batch = store.get_batch(1)
            self.assertEqual(batch.status, "flushed")
            self.assertEqual(batch.generation, 2)
        finally:
            store.close()

    def test_triage_exception_escalates_instead_of_silently_dropping(self):
        store = SupportStore(self.db_path, merge_enabled=False)

        async def crashing_triage(_outcome):
            raise RuntimeError("triage boom")

        responder = SupportResponder(store=store, preset_catalog=self.catalog)
        pipeline = SupportPipeline(store, triage_fn=crashing_triage)
        pipeline.commit_handler = lambda outcome, plan: responder.apply_committed_plan(
            outcome, plan, deliver_reply_fn=pipeline.deliver_reply
        )

        async def scenario():
            await pipeline.start()
            try:
                p = {"to_user": "gh_lib", "from_user": "o_err", "msg_type": "text", "msg_id": "err1", "content": "借书记录异常"}
                res = pipeline.ingest_sync(p)
                await pipeline.process_ingest_side_effects(res, p)
                await pipeline.wait_for_idle(timeout=2.0)
            finally:
                await pipeline.stop()

        asyncio.run(scenario())
        try:
            cases = store.list_staff_cases(status="open")
            self.assertEqual(len(cases), 1)
            self.assertIn("借书记录异常", cases[0]["summary"])
            runs = store.list_triage_runs(limit=5)
            self.assertEqual(len(runs), 1)
            self.assertEqual(runs[0]["stage_path"], "tier2_error_fallback")
            self.assertEqual(store.get_batch(1).status, "flushed")
        finally:
            store.close()

    def test_scheduler_survives_transient_errors_backs_off_and_purges_sessions(self):
        import sqlite3

        store = SupportStore(self.db_path, quiet_seconds=0.02, max_wait_seconds=0.05, merge_enabled=True)
        pipeline = SupportPipeline(store, purge_interval_seconds=0.0, poll_interval_seconds=0.03)

        # Create an expired dashboard session to confirm purge_expired_now cleans sessions too.
        store.create_dashboard_user(
            username="sched_admin",
            password="admin-long-password",
            role="admin",
        )
        store.create_dashboard_session(
            username="sched_admin",
            role="admin",
            ttl_seconds=10.0,
            now_epoch=time.time() - 60.0,
        )
        self.assertEqual(
            store._conn.execute("SELECT COUNT(*) FROM dashboard_sessions").fetchone()[0], 1
        )

        deadline_calls = [0]
        orig_next_deadline = store.next_open_deadline

        def flaky_deadline():
            deadline_calls[0] += 1
            if deadline_calls[0] <= 2:
                raise sqlite3.OperationalError("database is locked")
            return orig_next_deadline()

        flush_calls = [0]
        orig_flush = store.flush_due_batches

        def flaky_flush(*args, **kwargs):
            flush_calls[0] += 1
            if flush_calls[0] <= 2:
                raise sqlite3.OperationalError("database is locked")
            return orig_flush(*args, **kwargs)

        async def scenario():
            await pipeline.start()
            try:
                with (
                    patch.object(store, "next_open_deadline", side_effect=flaky_deadline),
                    patch.object(store, "flush_due_batches", side_effect=flaky_flush),
                ):
                    # Scheduler must still be alive after transient errors and flush once recovered.
                    p = {"to_user": "gh_lib", "from_user": "o_sched", "msg_type": "text", "msg_id": "sc1", "content": "恢复测试问题"}
                    res = pipeline.ingest_sync(p)
                    await pipeline.process_ingest_side_effects(res, p)
                    await asyncio.sleep(0.25)
                    self.assertFalse(pipeline._scheduler_task.done())
                    self.assertEqual(store.overview_metrics()["open_batches"], 0)
                    # Backoff prevents tight CPU spin while actually exercising flaky retries.
                    self.assertGreaterEqual(flush_calls[0], 3)
                    self.assertLess(flush_calls[0], 15)
            finally:
                await pipeline.stop()

            await pipeline.purge_expired_now()

        try:
            asyncio.run(scenario())
            self.assertEqual(
                store._conn.execute("SELECT COUNT(*) FROM dashboard_sessions").fetchone()[0], 0
            )
        finally:
            store.close()

    def test_malformed_route_degrades_to_tier2_and_unknown_copy_is_honest(self):
        from support_backend.decision_client import DecisionAnswer
        from support_backend.filters import classify_message
        from support_backend.responder import UNKNOWN_SCOPE_TEMPLATE_REPLY
        from support_backend.schema import FlushOutcome

        store = SupportStore(self.db_path, merge_enabled=False)
        try:
            class MalformedRouteClient:
                def __init__(self, choice, confidence: float = 0.85):
                    self.choice = choice
                    self.confidence = confidence

                def evaluate(self, *, state, questions):
                    return (
                        {
                            "route": DecisionAnswer(choice=self.choice, confidence=self.confidence),
                            "preset_id": DecisionAnswer(choice="none", confidence=self.confidence),
                        },
                        10,
                    )

            tier2 = FakeTier2Responder(
                lambda q, ctx, allow: Tier2Result(
                    outcome="answered",
                    reply_text="Tier 2 兜底回答内容。",
                    source_url="https://www.lib.stu.edu.cn/faq",
                    section_title="常见问题",
                )
            )
            responder = SupportResponder(
                store=store,
                preset_catalog=self.catalog,
                decision_client=MalformedRouteClient("   "),
                knowledge_responder=tier2,
            )
            res = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_mal", "msg_type": "text", "msg_id": "mal1", "content": "借几本书"},
                classify_message("text", "借几本书"),
            )
            plan = asyncio.run(
                responder.triage(FlushOutcome(batch=res.batch, event_seqs=(res.seq,), route_stage="ready_for_triage"))
            )
            self.assertEqual(plan.decision_route, "error")
            self.assertEqual(plan.stage_path, "tier2_short")

            # Explicit unknown route must NOT claim it created a staff todo.
            responder.decision_client = MalformedRouteClient("unknown")
            unknown_plan = asyncio.run(
                responder.triage(FlushOutcome(batch=res.batch, event_seqs=(res.seq,), route_stage="ready_for_triage"))
            )
            self.assertEqual(unknown_plan.stage_path, "decision_unknown_fallback")
            self.assertFalse(unknown_plan.create_staff_todo)
            self.assertEqual(unknown_plan.reply_text, UNKNOWN_SCOPE_TEMPLATE_REPLY)
            self.assertNotIn("登记至馆员待办队列", unknown_plan.reply_text)

            # Explicit greeting route replies with friendly welcome without creating staff todo.
            from support_backend.filters import GREETING_REPLY
            from support_backend.responder import VAGUE_COMPLAINT_REPLY

            responder.decision_client = MalformedRouteClient("greeting")
            greeting_plan = asyncio.run(
                responder.triage(FlushOutcome(batch=res.batch, event_seqs=(res.seq,), route_stage="ready_for_triage"))
            )
            self.assertEqual(greeting_plan.stage_path, "decision_greeting")
            self.assertEqual(greeting_plan.trigger_kind, "greeting")
            self.assertFalse(greeting_plan.create_staff_todo)
            self.assertEqual(greeting_plan.reply_text, GREETING_REPLY)

            # Explicit vague_complaint route comforts reader and guides detailed feedback without creating staff todo.
            responder.decision_client = MalformedRouteClient("vague_complaint")
            vague_plan = asyncio.run(
                responder.triage(FlushOutcome(batch=res.batch, event_seqs=(res.seq,), route_stage="ready_for_triage"))
            )
            self.assertEqual(vague_plan.stage_path, "decision_vague_complaint")
            self.assertEqual(vague_plan.trigger_kind, "vague_complaint")
            self.assertFalse(vague_plan.create_staff_todo)
            self.assertEqual(vague_plan.reply_text, VAGUE_COMPLAINT_REPLY)
            self.assertIn("反馈：", vague_plan.reply_text)
        finally:
            store.close()

    def test_knowledge_build_and_reload_use_model_router_embedding_and_url_validation(self):
        from unittest.mock import MagicMock
        from support_backend.knowledge import KnowledgeError, Tier2KnowledgeResponder, build_tier2_index, load_knowledge_api_config
        from support_backend.llm_client import UnifiedModelRouter
        from support_backend.model_config import ModelRegistry, SLOT_RAG_EMBEDDING

        # SSRF URL validation via validate_http_base_url blocks metadata/loopback by default.
        with patch.dict(os.environ, {"SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "0"}, clear=False):
            with self.assertRaises(KnowledgeError):
                load_knowledge_api_config(
                    {
                        "RAG_EMBEDDING_API_BASE": "http://169.254.169.254/latest",
                        "RAG_EMBEDDING_API_KEY": "sk-test",
                        "RAG_EMBEDDING_MODEL": "emb-1",
                    },
                    require_llm=False,
                )

        root = Path(self.tmpdir.name)
        corpus_dir = root / "corpus"
        corpus_dir.mkdir()
        (corpus_dir / "0. 测试.md").write_text(
            "---\ntitle: 测试文档\nsource: https://www.lib.stu.edu.cn/test\n---\n\n## 第一节\n\n测试正文内容。\n",
            encoding="utf-8",
        )
        index_dir = root / "index_v2"
        models_path = root / "models.json"
        registry = ModelRegistry(models_path, env={})
        registry.upsert_provider(
            provider_id="emb_prov",
            name="Embed Provider",
            protocol="openai_chat",
            base_url="https://embed.example.com/v1",
            api_key="sk-emb-v1",
        )
        registry.upsert_model(
            {
                "id": "emb_v1",
                "provider_id": "emb_prov",
                "model_name": "text-embedding-v1",
                "capabilities": ["embedding"],
            }
        )
        registry.update_slots({SLOT_RAG_EMBEDDING: {"primary": "emb_v1", "fallbacks": []}})

        embed_calls: list[dict[str, object]] = []

        def fake_embed_caller(resolved, texts, *, timeout_seconds):
            embed_calls.append(
                {
                    "model_id": resolved.id,
                    "model_name": resolved.model.model_name,
                    "api_key": resolved.provider.api_key,
                    "texts": list(texts),
                }
            )
            return [[0.1] * 8 for _ in texts]

        router = UnifiedModelRouter(registry, embedding_caller=fake_embed_caller)

        def fake_vector_index(nodes, storage_context, embed_model, show_progress=False):
            embed_model.get_text_embedding_batch([n.get_content() for n in nodes])
            idx = MagicMock()
            def persist(persist_dir):
                Path(persist_dir).mkdir(parents=True, exist_ok=True)
                (Path(persist_dir) / "docstore.json").write_text("{}", encoding="utf-8")
            idx.storage_context.persist.side_effect = persist
            return idx

        with (
            patch("support_backend.knowledge._configure_nltk_if_present"),
            patch("llama_index.core.VectorStoreIndex", side_effect=fake_vector_index),
        ):
            docs_n, chunks_n = build_tier2_index(
                corpus_dir=corpus_dir,
                index_dir=index_dir,
                env={},
                model_router=router,
            )
        self.assertEqual(docs_n, 1)
        self.assertGreaterEqual(chunks_n, 1)
        self.assertEqual(embed_calls[-1]["model_name"], "text-embedding-v1")
        self.assertEqual(embed_calls[-1]["api_key"], "sk-emb-v1")

        # Now initialize Tier2KnowledgeResponder and verify reload_from_dir refreshes embedding model after router update!
        loaded_embeds: list[object] = []

        def fake_load_index(storage_context, embed_model):
            loaded_embeds.append(embed_model)
            idx = MagicMock()
            idx.as_retriever.return_value = MagicMock()
            return idx

        with (
            patch("support_backend.knowledge._configure_nltk_if_present"),
            patch("llama_index.core.StorageContext.from_defaults", return_value=MagicMock()),
            patch("llama_index.core.load_index_from_storage", side_effect=fake_load_index),
        ):
            t2 = Tier2KnowledgeResponder(index_dir=index_dir, env={}, model_router=router)
            self.assertEqual(t2._embed_model.model_name, "text-embedding-v1")
            t2._embed_model.get_query_embedding("v1查询")
            self.assertEqual(embed_calls[-1]["model_name"], "text-embedding-v1")

            # Switch SLOT_RAG_EMBEDDING to a new model on disk/registry.
            registry.upsert_model(
                {
                    "id": "emb_v2",
                    "provider_id": "emb_prov",
                    "model_name": "text-embedding-v2",
                    "capabilities": ["embedding"],
                }
            )
            registry.update_slots({SLOT_RAG_EMBEDDING: {"primary": "emb_v2", "fallbacks": []}})

            t2.reload_from_dir(index_dir)
            self.assertEqual(t2._embed_model.model_name, "text-embedding-v2")
            t2._embed_model.get_query_embedding("v2查询")
            self.assertEqual(embed_calls[-1]["model_name"], "text-embedding-v2")
            self.assertIsNot(loaded_embeds[0], loaded_embeds[1])

    def test_pipeline_stop_drains_fast_task_and_cancels_hung_task(self):
        async def scenario():
            now = [1_764_500_000.0]
            store = SupportStore(
                Path(self.tmpdir.name) / "drain.db",
                merge_enabled=False,
                clock=lambda: now[0],
            )
            fast_started = asyncio.Event()
            hung_started = asyncio.Event()
            hung_cancelled = False
            committed_texts: list[str] = []

            async def triage_fn(outcome):
                text = outcome.batch.merged_text or ""
                if "快任务" in text:
                    fast_started.set()
                    await asyncio.sleep(0.05)
                    return "fast_ok"
                hung_started.set()
                nonlocal hung_cancelled
                try:
                    await asyncio.sleep(30.0)
                except asyncio.CancelledError:
                    hung_cancelled = True
                    raise
                return "never"

            async def commit_handler(outcome, triage_result):
                committed_texts.append(f"{outcome.batch.merged_text}:{triage_result}")

            pipeline = SupportPipeline(
                store,
                triage_fn=triage_fn,
                commit_handler=commit_handler,
                purge_interval_seconds=0.0,
            )
            try:
                await pipeline.start()
                p_fast = {
                    "to_user": "gh_lib",
                    "from_user": "o_fast",
                    "msg_type": "text",
                    "msg_id": "drain-fast-1",
                    "content": "这是快任务查询",
                }
                p_hung = {
                    "to_user": "gh_lib",
                    "from_user": "o_hung",
                    "msg_type": "text",
                    "msg_id": "drain-hung-1",
                    "content": "这是卡住任务查询",
                }
                await pipeline.process_ingest_side_effects(pipeline.ingest_sync(p_fast), p_fast)
                await pipeline.process_ingest_side_effects(pipeline.ingest_sync(p_hung), p_hung)
                await asyncio.wait_for(fast_started.wait(), timeout=2.0)
                await asyncio.wait_for(hung_started.wait(), timeout=2.0)

                started_stop = asyncio.get_running_loop().time()
                await pipeline.stop(drain_timeout_seconds=0.25)
                elapsed = asyncio.get_running_loop().time() - started_stop

                self.assertEqual(committed_texts, ["这是快任务查询:fast_ok"])
                self.assertTrue(hung_cancelled)
                self.assertLess(elapsed, 2.0)
                self.assertEqual(pipeline._active_tasks, {})
            finally:
                store.close()

        asyncio.run(scenario())

    def test_get_active_clarification_read_only_when_empty_and_expires_when_due(self):
        now = [1_764_500_000.0]
        store = SupportStore(Path(self.tmpdir.name) / "clarify_ro.db", clock=lambda: now[0])
        try:
            traced: list[str] = []
            store._conn.set_trace_callback(traced.append)

            # Empty lookup must NOT execute any write statement.
            traced.clear()
            self.assertIsNone(store.get_active_clarification("gh_lib", "o_no_clarify"))
            self.assertFalse(
                any(sql.lstrip().upper().startswith(("UPDATE", "INSERT", "DELETE", "BEGIN")) for sql in traced),
                f"unexpected write statements on empty clarification lookup: {traced}",
            )

            # Active unexpired clarification also avoids writes on read.
            store.set_active_clarification(
                account_id="gh_lib",
                reader_id="o_clarify_1",
                original_batch_id=None,
                original_question="怎么预约？",
                clarify_prompt="请问您想预约座位还是研习室？",
                ttl_seconds=600.0,
            )
            traced.clear()
            active = store.get_active_clarification("gh_lib", "o_clarify_1")
            self.assertIsNotNone(active)
            assert active is not None
            self.assertEqual(active.status, "awaiting_reply")
            self.assertFalse(
                any(sql.lstrip().upper().startswith(("UPDATE", "INSERT", "DELETE", "BEGIN")) for sql in traced),
                f"unexpected write statements on unexpired clarification lookup: {traced}",
            )

            # Once expired, lookup expires the stale row and returns None.
            now[0] += 601.0
            traced.clear()
            self.assertIsNone(store.get_active_clarification("gh_lib", "o_clarify_1"))
            self.assertTrue(
                any("UPDATE clarification_states" in sql for sql in traced),
                f"expected expiry UPDATE when clarification elapsed: {traced}",
            )
            row = store._conn.execute(
                "SELECT status FROM clarification_states WHERE clarify_id = ?",
                (active.clarify_id,),
            ).fetchone()
            self.assertEqual(row["status"], "expired")

            # Subsequent lookup after expiry is again strictly read-only.
            traced.clear()
            self.assertIsNone(store.get_active_clarification("gh_lib", "o_clarify_1"))
            self.assertFalse(
                any(sql.lstrip().upper().startswith(("UPDATE", "INSERT", "DELETE", "BEGIN")) for sql in traced),
            )
        finally:
            store._conn.set_trace_callback(None)
            store.close()

    def test_decision_route_emergency_overrides_active_case_and_creates_emergency_case(self):
        from support_backend.decision_client import DecisionAnswer
        from support_backend.filters import EMERGENCY_CONTACT_REPLY, classify_message
        from support_backend.schema import FlushOutcome

        store = SupportStore(self.db_path, merge_enabled=False, defer_case_routing_to_triage=True)
        try:
            # Seed an active replied staff_todo case for the same reader.
            prior_case = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_emg",
                summary="静音舱预约咨询",
                latest_message="静音舱怎么预约",
            )
            store.mark_staff_case_replied(
                prior_case.case_id,
                "请通过空间预约系统办理。",
                operator_username="lib_staff",
            )

            seen_questions: list[dict[str, object]] = []

            class EmergencyDecisionClient:
                def evaluate(self, *, state, questions):
                    seen_questions.append(questions)
                    return (
                        {
                            "route": DecisionAnswer(choice="emergency", confidence=0.96),
                            "preset_id": DecisionAnswer(choice="none", confidence=0.95),
                            "case_relation": DecisionAnswer(choice="same_case_followup", confidence=0.80),
                        },
                        42,
                    )

            responder = SupportResponder(
                store=store,
                preset_catalog=self.catalog,
                decision_client=EmergencyDecisionClient(),
            )
            delivered: list[dict[str, object]] = []

            async def fake_deliver(**kwargs):
                delivered.append(kwargs)
                return 1

            res = store.ingest_event(
                {
                    "to_user": "gh_lib",
                    "from_user": "o_emg",
                    "msg_type": "text",
                    "msg_id": "emg_dec_1",
                    "content": "四楼天井好像有焦味冒烟了，工作人员快来看看",
                },
                classify_message("text", "四楼天井好像有焦味，工作人员快来看看"),
            )
            outcome = FlushOutcome(batch=res.batch, event_seqs=(res.seq,), route_stage="ready_for_triage")
            plan = asyncio.run(responder.triage(outcome))

            self.assertIn("emergency", seen_questions[0]["route"]["criteria"])
            self.assertEqual(plan.stage_path, "decision_emergency")
            self.assertEqual(plan.reply_text, EMERGENCY_CONTACT_REPLY)
            self.assertEqual(plan.trigger_kind, "emergency")
            self.assertTrue(plan.create_staff_todo)
            self.assertEqual(plan.staff_case_kind, "emergency")

            asyncio.run(responder.apply_committed_plan(_commit_ready_for_triage(store, outcome), plan, deliver_reply_fn=fake_deliver))

            open_cases = store.list_staff_cases(status="open")
            self.assertEqual(len(open_cases), 1)
            self.assertEqual(open_cases[0]["case_kind"], "emergency")
            self.assertNotEqual(open_cases[0]["case_id"], prior_case.case_id)
            # Prior replied case remains untouched.
            replied_cases = store.list_staff_cases(status="replied")
            self.assertEqual([c["case_id"] for c in replied_cases], [prior_case.case_id])
            self.assertEqual(len(delivered), 1)
            self.assertEqual(delivered[0]["trigger_kind"], "emergency")
            self.assertEqual(delivered[0]["content"], EMERGENCY_CONTACT_REPLY)
        finally:
            store.close()

    def test_decision_route_emergency_overrides_same_case_ack_across_active_statuses(self):
        from support_backend.decision_client import DecisionAnswer
        from support_backend.filters import EMERGENCY_CONTACT_REPLY, classify_message
        from support_backend.schema import FlushOutcome

        for idx, prior_status in enumerate(("open", "replied", "closed"), start=1):
            with self.subTest(prior_status=prior_status):
                db_path = Path(self.tmpdir.name) / f"emg_ack_{prior_status}.db"
                store = SupportStore(db_path, merge_enabled=False, defer_case_routing_to_triage=True)
                try:
                    reader_id = f"o_emg_ack_{prior_status}"
                    prior_case = store.create_staff_case(
                        account_id="gh_lib",
                        reader_id=reader_id,
                        summary="静音舱预约咨询",
                        latest_message="静音舱怎么预约",
                    )
                    if prior_status == "replied":
                        store.mark_staff_case_replied(
                            prior_case.case_id,
                            "请通过空间预约系统办理。",
                            operator_username="lib_staff",
                        )
                    elif prior_status == "closed":
                        store.close_staff_case(
                            prior_case.case_id,
                            resolution_note="已处理",
                            closed_by="lib_staff",
                        )

                    class EmergencyWithSameCaseAckClient:
                        def evaluate(self, *, state, questions):
                            return (
                                {
                                    "route": DecisionAnswer(choice="emergency", confidence=0.95),
                                    "preset_id": DecisionAnswer(choice="none", confidence=0.95),
                                    "case_relation": DecisionAnswer(choice="same_case_ack", confidence=0.85),
                                },
                                35,
                            )

                    tier2_calls: list[str] = []

                    class Tier2Recorder:
                        def query(self, question, **kwargs):
                            tier2_calls.append(question)
                            return Tier2Result(outcome="answered", reply_text="无关知识库回答")

                    responder = SupportResponder(
                        store=store,
                        preset_catalog=self.catalog,
                        decision_client=EmergencyWithSameCaseAckClient(),
                        knowledge_responder=Tier2Recorder(),
                    )
                    delivered: list[dict[str, object]] = []

                    async def fake_deliver(**kwargs):
                        delivered.append(kwargs)
                        return len(delivered)

                    msg = "刚才预约的事不用管了，四楼天花板一直往下滴水滴到配电箱，闻到焦味了快来看看"
                    decision = classify_message("text", msg)
                    self.assertEqual(decision.category, "question")
                    res = store.ingest_event(
                        {
                            "to_user": "gh_lib",
                            "from_user": reader_id,
                            "msg_type": "text",
                            "msg_id": f"emg_ack_msg_{idx}",
                            "content": msg,
                        },
                        decision,
                    )
                    outcome = FlushOutcome(
                        batch=res.batch,
                        event_seqs=(res.seq,),
                        route_stage="ready_for_triage",
                    )
                    plan = asyncio.run(responder.triage(outcome))

                    self.assertEqual(plan.stage_path, "decision_emergency")
                    self.assertEqual(plan.reply_text, EMERGENCY_CONTACT_REPLY)
                    self.assertEqual(plan.trigger_kind, "emergency")
                    self.assertTrue(plan.create_staff_todo)
                    self.assertEqual(plan.staff_case_kind, "emergency")
                    self.assertFalse(plan.close_case_on_ack)
                    self.assertEqual(tier2_calls, [])

                    asyncio.run(responder.apply_committed_plan(_commit_ready_for_triage(store, outcome), plan, deliver_reply_fn=fake_deliver))

                    emergency_cases = [
                        c for c in store.list_staff_cases(status="open") if c["case_kind"] == "emergency"
                    ]
                    self.assertEqual(len(emergency_cases), 1)
                    self.assertNotEqual(emergency_cases[0]["case_id"], prior_case.case_id)

                    prior_rows = [
                        c for c in store.list_staff_cases(status=prior_status) if c["case_id"] == prior_case.case_id
                    ]
                    self.assertEqual(len(prior_rows), 1)
                    self.assertEqual(len(delivered), 1)
                    self.assertEqual(delivered[0]["trigger_kind"], "emergency")
                    self.assertEqual(delivered[0]["content"], EMERGENCY_CONTACT_REPLY)
                finally:
                    store.close()

    def test_open_case_same_case_ack_auto_closes_and_gates_tier1b_log_dest(self):
        from support_backend.decision_client import DecisionAnswer
        from support_backend.filters import classify_message
        from support_backend.schema import FlushOutcome

        # 1) High-confidence same_case_ack on an unanswered open case must auto-close
        #    identically to replied cases across all generic routes (no wrong reply, no duplicate case).
        for idx, route in enumerate(("unknown", "clarify", "staff_action", "public_qa")):
            with self.subTest(route=route):
                db_path = Path(self.tmpdir.name) / f"open_ack_{route}.db"
                store = SupportStore(db_path, merge_enabled=False, defer_case_routing_to_triage=True)
                try:
                    reader_id = f"o_open_ack_{idx}"
                    open_case = store.create_staff_case(
                        account_id="gh_lib",
                        reader_id=reader_id,
                        summary="静音舱预约不了",
                        latest_message="静音舱一直约不上怎么回事",
                        case_kind="staff_todo",
                    )

                    class OpenAckDecisionClient:
                        def evaluate(self, *, state, questions):
                            return (
                                {
                                    "route": DecisionAnswer(choice=route, confidence=0.82),
                                    "preset_id": DecisionAnswer(choice="none", confidence=0.95),
                                    "case_relation": DecisionAnswer(choice="same_case_ack", confidence=0.93),
                                },
                                15,
                            )

                    tier2_calls: list[str] = []

                    class FailIfCalledTier2:
                        is_ready = True

                        def query(self, question: str):
                            tier2_calls.append(question)
                            raise AssertionError("Tier 2 must not run for high-confidence same_case_ack")

                    responder = SupportResponder(
                        store=store,
                        preset_catalog=self.catalog,
                        decision_client=OpenAckDecisionClient(),
                        knowledge_responder=FailIfCalledTier2(),
                    )
                    delivered: list[dict[str, object]] = []

                    async def fake_deliver(**kwargs):
                        delivered.append(kwargs)
                        return len(delivered)

                    msg = "我自己约上了，不用麻烦老师了"
                    res = store.ingest_event(
                        {
                            "to_user": "gh_lib",
                            "from_user": reader_id,
                            "msg_type": "text",
                            "msg_id": f"open_ack_msg_{idx}",
                            "content": msg,
                        },
                        classify_message("text", msg),
                    )
                    outcome = FlushOutcome(
                        batch=res.batch,
                        event_seqs=(res.seq,),
                        route_stage="ready_for_triage",
                    )
                    plan = asyncio.run(responder.triage(outcome))
                    self.assertEqual(plan.stage_path, "decision_case_ack_close")
                    self.assertEqual(plan.reply_text, "")
                    self.assertEqual(plan.trigger_kind, "case_ack_close")
                    self.assertEqual(plan.target_staff_case_id, open_case.case_id)
                    self.assertTrue(plan.close_case_on_ack)
                    self.assertFalse(plan.create_staff_todo)
                    self.assertEqual(tier2_calls, [])

                    asyncio.run(responder.apply_committed_plan(_commit_ready_for_triage(store, outcome), plan, deliver_reply_fn=fake_deliver))

                    self.assertEqual(delivered, [])
                    self.assertEqual(store.list_staff_cases(status="open"), [])
                    closed_cases = store.list_staff_cases(status="closed")
                    self.assertEqual(len(closed_cases), 1)
                    self.assertEqual(closed_cases[0]["case_id"], open_case.case_id)
                    self.assertEqual(closed_cases[0]["closed_by"], "auto:reader_ack")
                    self.assertEqual(closed_cases[0]["messages"][-1]["content"], msg)

                    logs = store.query_system_logs(seq=res.seq, limit=50)["items"]
                    decided_logs = [x for x in logs if x.event == "tier1b.decided"]
                    self.assertEqual(len(decided_logs), 1)
                    self.assertEqual(decided_logs[0].flow_stage, "Tier 1b 决策 → 工单致谢结案")
                    transition_logs = [x for x in logs if x.event == "case.transition"]
                    self.assertEqual(len(transition_logs), 1)
                    self.assertEqual(transition_logs[0].detail.get("action"), "auto_close_on_ack")
                finally:
                    store.close()

        # 2) Low-confidence same_case_ack / same_case_followup must NOT auto-close/attach
        #    and tier1b.decided flow_stage must reflect the actual fallback route.
        for idx, (rel, route, expected_stage, expected_dest) in enumerate(
            (
                ("same_case_ack", "unknown", "decision_unknown_fallback", "超出范围"),
                ("same_case_followup", "staff_action", "decision_staff", "人工待办"),
            )
        ):
            with self.subTest(low_conf_rel=rel):
                db_path = Path(self.tmpdir.name) / f"low_conf_{rel}.db"
                store = SupportStore(db_path, merge_enabled=False, defer_case_routing_to_triage=True)
                try:
                    reader_id = f"o_low_conf_{idx}"
                    open_case = store.create_staff_case(
                        account_id="gh_lib",
                        reader_id=reader_id,
                        summary="静音舱预约不了",
                        latest_message="静音舱一直约不上怎么回事",
                        case_kind="staff_todo",
                    )

                    class LowConfDecisionClient:
                        def evaluate(self, *, state, questions):
                            return (
                                {
                                    "route": DecisionAnswer(choice=route, confidence=0.85),
                                    "preset_id": DecisionAnswer(choice="none", confidence=0.95),
                                    "case_relation": DecisionAnswer(choice=rel, confidence=0.40),
                                },
                                12,
                            )

                    responder = SupportResponder(
                        store=store,
                        preset_catalog=self.catalog,
                        decision_client=LowConfDecisionClient(),
                    )
                    msg = "帮我查一下今天的安排"
                    res = store.ingest_event(
                        {
                            "to_user": "gh_lib",
                            "from_user": reader_id,
                            "msg_type": "text",
                            "msg_id": f"low_conf_msg_{idx}",
                            "content": msg,
                        },
                        classify_message("text", msg),
                    )
                    outcome = FlushOutcome(
                        batch=res.batch,
                        event_seqs=(res.seq,),
                        route_stage="ready_for_triage",
                    )
                    plan = asyncio.run(responder.triage(outcome))
                    self.assertEqual(plan.stage_path, expected_stage)
                    self.assertFalse(plan.close_case_on_ack)

                    logs = store.query_system_logs(seq=res.seq, limit=50)["items"]
                    decided_logs = [x for x in logs if x.event == "tier1b.decided"]
                    self.assertEqual(len(decided_logs), 1)
                    self.assertEqual(decided_logs[0].flow_stage, f"Tier 1b 决策 → {expected_dest}")
                    # Original open case remains open
                    still_open = [c for c in store.list_staff_cases(status="open") if c["case_id"] == open_case.case_id]
                    self.assertEqual(len(still_open), 1)
                finally:
                    store.close()

    def test_decision_payload_excludes_closure_notes_from_reopened_case(self):
        from io import BytesIO
        from support_backend.filters import classify_message
        from support_backend.schema import FlushOutcome

        now = [1_764_500_000.0]
        reader_id = "o_closed"
        original = "我的借阅证刷闸机失败进不去"
        public_reply = "请在服务台重新激活借阅证"
        inbox_reply = "办理时需要出示校园卡"
        closure_note = "私有结案记录，只供馆员查看"
        followup = "补充一下，激活后借阅证还是刷不了"
        with SupportStore(self.db_path, merge_enabled=False, defer_case_routing_to_triage=True, clock=lambda: now[0]) as store:
            case = store.create_staff_case(
                account_id="gh_lib", reader_id=reader_id, summary="借阅证门禁故障", latest_message=original,
            )
            now[0] += 1
            for status, content in (
                ("sent", public_reply), ("sending", "尚未确认的答复"),
                ("failed", "发送失败的答复"), ("shadow", "影子答复"),
            ):
                store.record_outbound_reply(
                    account_id="gh_lib", reader_id=reader_id, trigger_kind="staff_case_reply",
                    trigger_ref_id=case.case_id, content=content, delivery_mode="direct_https", status=status,
                    operator_username="staff",
                )
                store.append_staff_case_reply(case.case_id, content, operator_username="staff")
            for account, reader, case_id in (
                ("other_account", reader_id, case.case_id),
                ("gh_lib", "other_reader", case.case_id),
                ("gh_lib", reader_id, case.case_id + 1),
            ):
                store.record_outbound_reply(
                    account_id=account, reader_id=reader, trigger_kind="staff_case_reply",
                    trigger_ref_id=case_id, content="不属于此工单的答复", delivery_mode="direct_https", status="sent",
                )
            now[0] += 1
            for linked_case_id, content in ((case.case_id, inbox_reply), (None, "未关联工单的答复")):
                store.record_outbound_reply(
                    account_id="gh_lib", reader_id=reader_id, trigger_kind="staff_dashboard_reply",
                    trigger_ref_id=case.case_id, content=content, delivery_mode="direct_https", status="sent",
                    outbox_case_id=linked_case_id,
                )
            store.transfer_staff_case(
                case.case_id, expected_department="circulation", target_department="technology", actor="staff",
            )
            store.close_staff_case(case.case_id, resolution_note=closure_note, closed_by="staff")

            responder = SupportResponder(
                store=store, preset_catalog=self.catalog,
                decision_client=SystemOneClient(base_url="http://127.0.0.1", api_key="test-key", allow_private=True),
            )
            response_body = json.dumps({"answers": {
                name: {"choice": choice, "confidence": 0.95}
                for name, choice in (
                    ("route", "staff_action"), ("preset_id", "none"),
                    ("case_relation", "same_case_followup"), ("campus", "none"),
                )
            }}).encode()

            def triage(text, msg_id):
                result = store.ingest_event(
                    {"to_user": "gh_lib", "from_user": reader_id, "msg_type": "text", "msg_id": msg_id, "content": text},
                    classify_message("text", text),
                )
                return asyncio.run(responder.triage(FlushOutcome(
                    batch=result.batch, event_seqs=(result.seq,), route_stage="ready_for_triage",
                )))

            with patch("support_backend.decision_client._NO_REDIRECT_OPENER.open", side_effect=lambda *args, **kwargs: BytesIO(response_body)) as send:
                now[0] += 1
                closed_plan = triage(followup, "before_reopen")
                self.assertEqual(closed_plan.target_staff_case_id, case.case_id)
                store.append_followup_to_staff_case(case.case_id, merged_text=followup)
                now[0] += 1
                triage("借阅证今天仍然刷不进去", "after_reopen")

            closed_payload, open_payload = (json.loads(call.args[0].data) for call in send.call_args_list)
            expected = [
                {"role": "reader", "content": original},
                {"role": "staff", "content": public_reply},
                {"role": "staff", "content": inbox_reply},
            ]
            for payload, status, messages in (
                (closed_payload, "closed", expected),
                (open_payload, "open", [*expected, {"role": "reader", "content": followup}]),
            ):
                with self.subTest(status=status):
                    self.assertNotIn(closure_note, json.dumps(payload, ensure_ascii=False))
                    self.assertEqual(payload["state"]["active_staff_case"], {
                        "case_id": case.case_id,
                        "status": status,
                        "summary": "借阅证门禁故障",
                        "recent_messages": messages,
                    })

    def test_closed_case_relation_72h_windows_fallback_and_plan_none_consumes_clarification(self):
        from support_backend.decision_client import DecisionAnswer, DecisionClientError
        from support_backend.filters import classify_message
        from support_backend.responder import (
            DEFAULT_CLOSED_REOPEN_WINDOW_SECONDS,
        )
        from support_backend.schema import FlushOutcome

        now = [1_764_500_000.0]
        store = SupportStore(
            self.db_path,
            merge_enabled=False,
            defer_case_routing_to_triage=True,
            clock=lambda: now[0],
        )
        try:
            closed_case = store.create_staff_case(
                account_id="gh_lib",
                reader_id="o_closed",
                summary="静音舱刷卡失败",
                latest_message="静音舱门禁打不开",
            )
            store.close_staff_case(closed_case.case_id, resolution_note="已处理", closed_by="staff")
            closed_at = now[0]

            # Advance 48 hours (> 24h replied window, > 1800s default, < 72h closed window).
            now[0] = closed_at + 48 * 3600.0

            lookup_calls: list[dict[str, object]] = []

            def fake_get_latest(
                account_id: str,
                reader_id: str,
                *,
                replied_window_seconds: float = 86400.0,
                closed_window_seconds: float = DEFAULT_CLOSED_REOPEN_WINDOW_SECONDS,
            ):
                lookup_calls.append(
                    {
                        "replied_window_seconds": replied_window_seconds,
                        "closed_window_seconds": closed_window_seconds,
                    }
                )
                return {
                    "case_id": closed_case.case_id,
                    "status": "closed",
                    "summary": "静音舱刷卡失败",
                    "latest_message": "静音舱门禁打不开",
                    "updated_at_epoch": closed_at,
                    "recent_messages": [{"role": "reader", "content": "静音舱门禁打不开"}],
                    "recent_messages_text": "静音舱门禁打不开",
                }

            decision_mode: dict[str, object] = {"mode": "ack"}

            class ClosedCaseDecisionClient:
                def evaluate(self, *, state, questions):
                    self.last_questions = questions
                    if decision_mode["mode"] == "timeout":
                        raise DecisionClientError("timeout")
                    if decision_mode["mode"] == "ack":
                        return (
                            {
                                "route": DecisionAnswer(choice="unknown", confidence=0.8),
                                "preset_id": DecisionAnswer(choice="none", confidence=0.9),
                                "case_relation": DecisionAnswer(choice="same_case_ack", confidence=0.91),
                            },
                            20,
                        )
                    return (
                        {
                            "route": DecisionAnswer(choice="clarify", confidence=0.7),
                            "preset_id": DecisionAnswer(choice="none", confidence=0.9),
                            "case_relation": DecisionAnswer(choice="same_case_followup", confidence=0.89),
                        },
                        25,
                    )

            client = ClosedCaseDecisionClient()
            responder = SupportResponder(
                store=store,
                preset_catalog=self.catalog,
                decision_client=client,
            )
            self.assertEqual(responder.closed_reopen_window_seconds, 72 * 3600.0)

            delivered: list[dict[str, object]] = []

            async def fake_deliver(**kwargs):
                delivered.append(kwargs)
                return len(delivered)

            with patch.object(store, "get_latest_active_staff_case", side_effect=fake_get_latest):
                # 1) same_case_ack on already-closed case -> silent no-op, no new case!
                res_ack = store.ingest_event(
                    {"to_user": "gh_lib", "from_user": "o_closed", "msg_type": "text", "msg_id": "cl_ack", "content": "搞定了谢谢馆员"},
                    classify_message("text", "搞定了谢谢馆员"),
                )
                out_ack = FlushOutcome(batch=res_ack.batch, event_seqs=(res_ack.seq,), route_stage="ready_for_triage")
                plan_ack = asyncio.run(responder.triage(out_ack))
                self.assertEqual(lookup_calls[-1]["closed_window_seconds"], 72 * 3600.0)
                self.assertIn("closed", client.last_questions["case_relation"]["instructions"])
                self.assertEqual(plan_ack.stage_path, "decision_case_ack_close")
                self.assertEqual(plan_ack.reply_text, "")
                self.assertFalse(plan_ack.close_case_on_ack)
                self.assertFalse(plan_ack.create_staff_todo)
                asyncio.run(responder.apply_committed_plan(_commit_ready_for_triage(store, out_ack), plan_ack, deliver_reply_fn=fake_deliver))
                self.assertEqual(len(delivered), 0)
                self.assertEqual(len(store.list_staff_cases(status="open")), 0)

                # 2) Layer 2 timeout fallback at 48h (< 72h) MUST NOT be clipped by 1800s default!
                decision_mode["mode"] = "timeout"
                res_fb = store.ingest_event(
                    {"to_user": "gh_lib", "from_user": "o_closed", "msg_type": "text", "msg_id": "cl_fb", "content": "试过了还是不行"},
                    classify_message("text", "试过了还是不行"),
                )
                out_fb = FlushOutcome(batch=res_fb.batch, event_seqs=(res_fb.seq,), route_stage="ready_for_triage")
                plan_fb = asyncio.run(responder.triage(out_fb))
                self.assertEqual(plan_fb.stage_path, "fallback_case_followup")
                self.assertTrue(plan_fb.append_to_staff_case)
                self.assertEqual(plan_fb.target_staff_case_id, closed_case.case_id)
                self.assertEqual(plan_fb.reply_text, "")

                # 3) same_case_followup on closed case -> reopens to open & appends message!
                decision_mode["mode"] = "followup"
                res_fu = store.ingest_event(
                    {"to_user": "gh_lib", "from_user": "o_closed", "msg_type": "text", "msg_id": "cl_fu", "content": "今天又刷不开了"},
                    classify_message("text", "今天又刷不开了"),
                )
                out_fu = FlushOutcome(batch=res_fu.batch, event_seqs=(res_fu.seq,), route_stage="ready_for_triage")
                plan_fu = asyncio.run(responder.triage(out_fu))
                self.assertEqual(plan_fu.stage_path, "decision_case_followup")
                self.assertTrue(plan_fu.append_to_staff_case)
                self.assertEqual(plan_fu.reply_text, "")
                self.assertEqual(plan_fu.trigger_kind, "staff_case_reopened")
                asyncio.run(responder.apply_committed_plan(_commit_ready_for_triage(store, out_fu), plan_fu, deliver_reply_fn=fake_deliver))
                open_cases = store.list_staff_cases(status="open")
                self.assertEqual([c["case_id"] for c in open_cases], [closed_case.case_id])
                self.assertEqual(delivered, [])

            # 4) Layer 2 fallback on `replied` case 6h old (> 1800s, < 24h) MUST attach.
            replied_at = now[0] - 6 * 3600.0
            with patch.object(
                store,
                "get_latest_active_staff_case",
                return_value={
                    "case_id": 999,
                    "status": "replied",
                    "summary": "借书证异常",
                    "latest_message": "借书证刷不了",
                    "updated_at_epoch": replied_at,
                    "recent_messages": [],
                    "recent_messages_text": "借书证刷不了",
                },
            ):
                decision_mode["mode"] = "timeout"
                res_rep = store.ingest_event(
                    {"to_user": "gh_lib", "from_user": "o_rep6h", "msg_type": "text", "msg_id": "rep6h", "content": "试过了还是不行"},
                    classify_message("text", "试过了还是不行"),
                )
                out_rep = FlushOutcome(batch=res_rep.batch, event_seqs=(res_rep.seq,), route_stage="ready_for_triage")
                plan_rep = asyncio.run(responder.triage(out_rep))
                self.assertEqual(plan_rep.stage_path, "fallback_case_followup")
                self.assertEqual(plan_rep.target_staff_case_id, 999)

            # 5) apply_committed_plan(plan=None) consumes active clarification so it never hangs open.
            store.set_active_clarification(
                account_id="gh_lib",
                reader_id="o_null_plan",
                original_batch_id=None,
                original_question="预约",
                clarify_prompt="请问预约什么？",
                ttl_seconds=1800.0,
            )
            self.assertIsNotNone(store.get_active_clarification("gh_lib", "o_null_plan"))
            res_np = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_null_plan", "msg_type": "text", "msg_id": "np1", "content": "静音舱"},
                classify_message("text", "静音舱"),
            )
            out_np = FlushOutcome(batch=res_np.batch, event_seqs=(res_np.seq,), route_stage="ready_for_triage")
            asyncio.run(responder.apply_committed_plan(_commit_ready_for_triage(store, out_np), None, deliver_reply_fn=fake_deliver))
            self.assertIsNone(store.get_active_clarification("gh_lib", "o_null_plan"))
        finally:
            store.close()

    def test_closed_case_new_topic_does_not_reopen_on_clarify_staff_or_tier2_fallback(self):
        from support_backend.decision_client import DecisionAnswer
        from support_backend.filters import classify_message
        from support_backend.schema import FlushOutcome

        now = [1_764_500_000.0]
        store = SupportStore(
            self.db_path,
            merge_enabled=False,
            defer_case_routing_to_triage=True,
            clock=lambda: now[0],
        )
        try:
            def seed_closed_case(reader_id: str) -> int:
                case = store.create_staff_case(
                    account_id="gh_lib",
                    reader_id=reader_id,
                    summary="借阅证刷闸机失败",
                    latest_message="我的借阅证刷闸机失败进不去",
                )
                store.close_staff_case(
                    case.case_id,
                    resolution_note="已重置借阅证门禁权限",
                    closed_by="lib_staff",
                )
                return case.case_id

            case_clarify = seed_closed_case("o_nt_clarify")
            case_staff = seed_closed_case("o_nt_staff")
            case_tier2 = seed_closed_case("o_nt_tier2")
            case_low_conf = seed_closed_case("o_nt_lowconf")

            # Advance 12h (inside the 72h closed reopen window).
            now[0] += 12 * 3600.0

            next_answers: dict[str, DecisionAnswer] = {}

            class ScriptedDecisionClient:
                def evaluate(self, *, state, questions):
                    return dict(next_answers), 18

            tier2 = FakeTier2Responder(
                lambda q, ctx, allow: Tier2Result(outcome="staff_action")
            )
            responder = SupportResponder(
                store=store,
                preset_catalog=self.catalog,
                decision_client=ScriptedDecisionClient(),
                knowledge_responder=tier2,
                clarify_generator=lambda q, p: "请问您想预约图书还是研习室空间？",
            )
            delivered: list[dict[str, object]] = []

            async def fake_deliver(**kwargs):
                delivered.append(kwargs)
                return len(delivered)

            def assert_closed_case_untouched(case_id: int) -> None:
                snap = store.get_staff_case_with_messages(case_id)
                self.assertIsNotNone(snap)
                assert snap is not None
                self.assertEqual(snap["status"], "closed")
                self.assertEqual(snap["closed_by"], "lib_staff")
                self.assertEqual(snap["resolution_note"], "已重置借阅证门禁权限")
                self.assertEqual(
                    [m["content"] for m in snap["messages"]],
                    ["我的借阅证刷闸机失败进不去", "已重置借阅证门禁权限"],
                )

            # 1) clarify route + new_topic with "请问一下..." must clarify, NOT reopen closed case.
            next_answers.clear()
            next_answers.update(
                {
                    "route": DecisionAnswer(choice="clarify", confidence=0.90),
                    "preset_id": DecisionAnswer(choice="none", confidence=0.95),
                    "case_relation": DecisionAnswer(choice="new_topic", confidence=0.95),
                }
            )
            res1 = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_nt_clarify", "msg_type": "text", "msg_id": "nt_c1", "content": "请问一下那个预约"},
                classify_message("text", "请问一下那个预约"),
            )
            out1 = FlushOutcome(batch=res1.batch, event_seqs=(res1.seq,), route_stage="ready_for_triage")
            plan1 = asyncio.run(responder.triage(out1))
            self.assertEqual(plan1.stage_path, "decision_clarify")
            self.assertFalse(plan1.create_staff_todo)
            self.assertFalse(plan1.allow_closed_case_reopen)
            asyncio.run(responder.apply_committed_plan(_commit_ready_for_triage(store, out1), plan1, deliver_reply_fn=fake_deliver))
            self.assertEqual(delivered[-1]["content"], "请问您想预约图书还是研习室空间？")
            self.assertIsNotNone(store.get_active_clarification("gh_lib", "o_nt_clarify"))
            assert_closed_case_untouched(case_clarify)

            # 2) clarify_limit_fallback on Turn 2 + new_topic must create a NEW staff case, NOT reopen closed case.
            res2 = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_nt_clarify", "msg_type": "text", "msg_id": "nt_c2", "content": "就是那个"},
                classify_message("text", "就是那个"),
            )
            out2 = FlushOutcome(batch=res2.batch, event_seqs=(res2.seq,), route_stage="ready_for_triage")
            plan2 = asyncio.run(responder.triage(out2))
            self.assertEqual(plan2.stage_path, "clarify_limit_fallback")
            self.assertTrue(plan2.create_staff_todo)
            self.assertFalse(plan2.allow_closed_case_reopen)
            asyncio.run(responder.apply_committed_plan(_commit_ready_for_triage(store, out2), plan2, deliver_reply_fn=fake_deliver))
            self.assertEqual(delivered[-1]["content"], FALLBACK_TEMPLATE_REPLY)
            assert_closed_case_untouched(case_clarify)
            clarify_open = [c for c in store.list_staff_cases(status="open") if c["reader_id"] == "o_nt_clarify"]
            self.assertEqual(len(clarify_open), 1)
            self.assertNotEqual(clarify_open[0]["case_id"], case_clarify)

            # 3) staff_action route + new_topic with "请问一下..." must create a NEW case, NOT hijack closed case.
            next_answers.clear()
            next_answers.update(
                {
                    "route": DecisionAnswer(choice="staff_action", confidence=0.94),
                    "preset_id": DecisionAnswer(choice="none", confidence=0.95),
                    "case_relation": DecisionAnswer(choice="new_topic", confidence=0.95),
                }
            )
            res3 = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_nt_staff", "msg_type": "text", "msg_id": "nt_s1", "content": "请问一下我的账号莫名其妙被扣费了怎么退？"},
                classify_message("text", "请问一下我的账号莫名其妙被扣费了怎么退？"),
            )
            out3 = FlushOutcome(batch=res3.batch, event_seqs=(res3.seq,), route_stage="ready_for_triage")
            plan3 = asyncio.run(responder.triage(out3))
            self.assertEqual(plan3.stage_path, "decision_staff")
            self.assertTrue(plan3.create_staff_todo)
            self.assertFalse(plan3.allow_closed_case_reopen)
            asyncio.run(responder.apply_committed_plan(_commit_ready_for_triage(store, out3), plan3, deliver_reply_fn=fake_deliver))
            self.assertEqual(delivered[-1]["content"], FALLBACK_TEMPLATE_REPLY)
            assert_closed_case_untouched(case_staff)
            staff_open = [c for c in store.list_staff_cases(status="open") if c["reader_id"] == "o_nt_staff"]
            self.assertEqual(len(staff_open), 1)
            self.assertNotEqual(staff_open[0]["case_id"], case_staff)
            self.assertIn("扣费", staff_open[0]["summary"])
            runs_staff = [r for r in store.list_triage_runs(limit=20) if r["reader_id"] == "o_nt_staff"]
            self.assertEqual(runs_staff[0]["stage_path"], "decision_staff")
            self.assertEqual(runs_staff[0]["staff_case_id"], staff_open[0]["case_id"])

            # 4) public_qa -> Tier 2 staff_action + new_topic must also create a NEW case, NOT hijack closed case.
            next_answers.clear()
            next_answers.update(
                {
                    "route": DecisionAnswer(choice="public_qa", confidence=0.88),
                    "preset_id": DecisionAnswer(choice="none", confidence=0.95),
                    "case_relation": DecisionAnswer(choice="new_topic", confidence=0.93),
                }
            )
            res4 = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_nt_tier2", "msg_type": "text", "msg_id": "nt_t2", "content": "请问一下我的账号莫名其妙被扣费了怎么查？"},
                classify_message("text", "请问一下我的账号莫名其妙被扣费了怎么查？"),
            )
            out4 = FlushOutcome(batch=res4.batch, event_seqs=(res4.seq,), route_stage="ready_for_triage")
            plan4 = asyncio.run(responder.triage(out4))
            self.assertEqual(plan4.stage_path, "tier2_staff")
            self.assertTrue(plan4.create_staff_todo)
            self.assertFalse(plan4.allow_closed_case_reopen)
            asyncio.run(responder.apply_committed_plan(_commit_ready_for_triage(store, out4), plan4, deliver_reply_fn=fake_deliver))
            self.assertEqual(delivered[-1]["content"], FALLBACK_TEMPLATE_REPLY)
            assert_closed_case_untouched(case_tier2)
            tier2_open = [c for c in store.list_staff_cases(status="open") if c["reader_id"] == "o_nt_tier2"]
            self.assertEqual(len(tier2_open), 1)
            self.assertNotEqual(tier2_open[0]["case_id"], case_tier2)

            # 5) Low-confidence new_topic (< case_relation_min_confidence) still permits fallback reopen.
            next_answers.clear()
            next_answers.update(
                {
                    "route": DecisionAnswer(choice="staff_action", confidence=0.85),
                    "preset_id": DecisionAnswer(choice="none", confidence=0.95),
                    "case_relation": DecisionAnswer(choice="new_topic", confidence=0.40),
                }
            )
            res5 = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_nt_lowconf", "msg_type": "text", "msg_id": "nt_lc", "content": "请问一下门禁还是刷不开"},
                classify_message("text", "请问一下门禁还是刷不开"),
            )
            out5 = FlushOutcome(batch=res5.batch, event_seqs=(res5.seq,), route_stage="ready_for_triage")
            plan5 = asyncio.run(responder.triage(out5))
            delivered.clear()
            self.assertTrue(plan5.allow_closed_case_reopen)
            asyncio.run(responder.apply_committed_plan(_commit_ready_for_triage(store, out5), plan5, deliver_reply_fn=fake_deliver))
            self.assertEqual(delivered, [])
            reopened = store.get_staff_case_with_messages(case_low_conf)
            assert reopened is not None
            self.assertEqual(reopened["status"], "open")
        finally:
            store.close()

    def test_coexisting_open_or_replied_and_closed_case_never_hijacks_older_closed_case(self):
        from support_backend.decision_client import DecisionAnswer
        from support_backend.filters import classify_message
        from support_backend.schema import FlushOutcome

        now = [1_764_500_000.0]
        store = SupportStore(
            self.db_path,
            merge_enabled=False,
            defer_case_routing_to_triage=True,
            clock=lambda: now[0],
        )
        try:
            def seed_closed_and_active(reader_id: str, *, active_status: str) -> tuple[int, int]:
                closed_case = store.create_staff_case(
                    account_id="gh_lib",
                    reader_id=reader_id,
                    summary="借阅证刷闸机失败",
                    latest_message="我的借阅证刷闸机失败进不去",
                )
                store.close_staff_case(
                    closed_case.case_id,
                    resolution_note="已重置借阅证门禁权限",
                    closed_by="lib_staff",
                )
                now[0] += 11 * 3600.0
                active_case = store.create_staff_case(
                    account_id="gh_lib",
                    reader_id=reader_id,
                    summary="账号莫名扣费退费",
                    latest_message="我的账号被扣费了怎么退",
                )
                if active_status == "replied":
                    store.mark_staff_case_replied(
                        active_case.case_id,
                        "正在后台为您核查扣费记录。",
                        operator_username="lib_staff",
                    )
                now[0] += 3600.0
                return closed_case.case_id, active_case.case_id

            closed_o_c, open_o_c = seed_closed_and_active("o_co_open_c", active_status="open")
            closed_o_s, open_o_s = seed_closed_and_active("o_co_open_s", active_status="open")
            closed_r_c, rep_r_c = seed_closed_and_active("o_co_rep_c", active_status="replied")
            closed_r_s, rep_r_s = seed_closed_and_active("o_co_rep_s", active_status="replied")

            next_answers: dict[str, DecisionAnswer] = {}

            class ScriptedDecisionClient:
                def evaluate(self, *, state, questions):
                    return dict(next_answers), 15

            responder = SupportResponder(
                store=store,
                preset_catalog=self.catalog,
                decision_client=ScriptedDecisionClient(),
                clarify_generator=lambda q, p: "请问您想预约图书还是研习室空间？",
            )
            delivered: list[dict[str, object]] = []

            async def fake_deliver(**kwargs):
                delivered.append(kwargs)
                return len(delivered)

            def assert_closed_untouched(case_id: int) -> None:
                snap = store.get_staff_case_with_messages(case_id)
                assert snap is not None
                self.assertEqual(snap["status"], "closed")
                self.assertEqual(snap["closed_by"], "lib_staff")
                self.assertEqual(snap["resolution_note"], "已重置借阅证门禁权限")
                self.assertEqual(
                    [m["content"] for m in snap["messages"]],
                    ["我的借阅证刷闸机失败进不去", "已重置借阅证门禁权限"],
                )

            # Clarify with "请问一下..." alongside an open or replied case must clarify, not hijack older closed case.
            next_answers.update(
                {
                    "route": DecisionAnswer(choice="clarify", confidence=0.92),
                    "preset_id": DecisionAnswer(choice="none", confidence=0.95),
                    "case_relation": DecisionAnswer(choice="new_topic", confidence=0.95),
                }
            )
            for idx, (reader_id, closed_id, active_id, expected_active_status) in enumerate(
                [
                    ("o_co_open_c", closed_o_c, open_o_c, "open"),
                    ("o_co_rep_c", closed_r_c, rep_r_c, "replied"),
                ],
                start=1,
            ):
                res = store.ingest_event(
                    {"to_user": "gh_lib", "from_user": reader_id, "msg_type": "text", "msg_id": f"co_c_{idx}", "content": "请问一下那个预约"},
                    classify_message("text", "请问一下那个预约"),
                )
                out = FlushOutcome(batch=res.batch, event_seqs=(res.seq,), route_stage="ready_for_triage")
                plan = asyncio.run(responder.triage(out))
                self.assertEqual(plan.stage_path, "decision_clarify")
                self.assertFalse(plan.create_staff_todo)
                self.assertFalse(plan.allow_closed_case_reopen)
                asyncio.run(responder.apply_committed_plan(_commit_ready_for_triage(store, out), plan, deliver_reply_fn=fake_deliver))
                self.assertEqual(delivered[-1]["content"], "请问您想预约图书还是研习室空间？")
                assert_closed_untouched(closed_id)
                active_snap = store.get_staff_case_with_messages(active_id)
                assert active_snap is not None
                self.assertEqual(active_snap["status"], expected_active_status)

            # staff_action with "请问一下..." alongside an open or replied case must create a NEW case, not hijack older closed case.
            next_answers.clear()
            next_answers.update(
                {
                    "route": DecisionAnswer(choice="staff_action", confidence=0.94),
                    "preset_id": DecisionAnswer(choice="none", confidence=0.95),
                    "case_relation": DecisionAnswer(choice="new_topic", confidence=0.95),
                }
            )
            for idx, (reader_id, closed_id, active_id) in enumerate(
                [
                    ("o_co_open_s", closed_o_s, open_o_s),
                    ("o_co_rep_s", closed_r_s, rep_r_s),
                ],
                start=1,
            ):
                res = store.ingest_event(
                    {"to_user": "gh_lib", "from_user": reader_id, "msg_type": "text", "msg_id": f"co_s_{idx}", "content": "请问一下二楼插座坏了"},
                    classify_message("text", "请问一下二楼插座坏了"),
                )
                out = FlushOutcome(batch=res.batch, event_seqs=(res.seq,), route_stage="ready_for_triage")
                plan = asyncio.run(responder.triage(out))
                self.assertEqual(plan.stage_path, "decision_staff")
                self.assertTrue(plan.create_staff_todo)
                self.assertFalse(plan.allow_closed_case_reopen)
                asyncio.run(responder.apply_committed_plan(_commit_ready_for_triage(store, out), plan, deliver_reply_fn=fake_deliver))
                self.assertEqual(delivered[-1]["content"], FALLBACK_TEMPLATE_REPLY)
                assert_closed_untouched(closed_id)
                new_open = [
                    c for c in store.list_staff_cases(status="open")
                    if c["reader_id"] == reader_id and c["case_id"] not in (closed_id, active_id)
                ]
                self.assertEqual(len(new_open), 1)
                self.assertIn("插座坏了", new_open[0]["summary"])
        finally:
            store.close()

    def test_turn2_clarification_synthetic_prefix_never_hijacks_closed_case_on_timeout_or_low_conf(self):
        from support_backend.decision_client import DecisionAnswer, DecisionClientError
        from support_backend.filters import classify_message
        from support_backend.schema import FlushOutcome

        now = [1_764_500_000.0]
        store = SupportStore(
            self.db_path,
            merge_enabled=False,
            defer_case_routing_to_triage=True,
            clock=lambda: now[0],
        )
        try:
            def seed_closed_and_clarify(reader_id: str, *, orig_q: str) -> int:
                closed_case = store.create_staff_case(
                    account_id="gh_lib",
                    reader_id=reader_id,
                    summary="借阅证刷闸机失败",
                    latest_message="我的借阅证刷闸机失败进不去",
                )
                store.close_staff_case(
                    closed_case.case_id,
                    resolution_note="已重置借阅证门禁权限",
                    closed_by="lib_staff",
                )
                store.set_active_clarification(
                    account_id="gh_lib",
                    reader_id=reader_id,
                    original_batch_id=None,
                    original_question=orig_q,
                    clarify_prompt="请问具体想咨询哪项业务？",
                    ttl_seconds=1800.0,
                    now_epoch=now[0] + 12 * 3600.0,
                )
                return closed_case.case_id

            case_timeout = seed_closed_and_clarify("o_t2_to", orig_q="预约")
            case_lowconf_new = seed_closed_and_clarify("o_t2_lc_new", orig_q="预约")
            case_lowconf_real = seed_closed_and_clarify("o_t2_lc_real", orig_q="那个进不去")

            # Advance 12h (inside 72h closed window; clarification still active).
            now[0] += 12 * 3600.0 + 30.0

            mode: dict[str, object] = {"kind": "timeout", "answers": {}}

            class ScriptedDecisionClient:
                def evaluate(self, *, state, questions):
                    if mode["kind"] == "timeout":
                        raise DecisionClientError("timeout")
                    return dict(mode["answers"]), 20

            tier2 = FakeTier2Responder(lambda q, ctx, allow: Tier2Result(outcome="unsupported"))
            responder = SupportResponder(
                store=store,
                preset_catalog=self.catalog,
                decision_client=ScriptedDecisionClient(),
                knowledge_responder=tier2,
            )
            delivered: list[dict[str, object]] = []

            async def fake_deliver(**kwargs):
                delivered.append(kwargs)
                return len(delivered)

            def assert_closed_untouched(case_id: int) -> None:
                snap = store.get_staff_case_with_messages(case_id)
                assert snap is not None
                self.assertEqual(snap["status"], "closed")
                self.assertEqual(snap["closed_by"], "lib_staff")
                self.assertEqual(snap["resolution_note"], "已重置借阅证门禁权限")
                self.assertEqual(
                    [m["content"] for m in snap["messages"]],
                    ["我的借阅证刷闸机失败进不去", "已重置借阅证门禁权限"],
                )

            # 1) Turn-2 clarification + Decision Model timeout -> Layer 2 rejects "研习室座位" against closed case,
            #    so Tier 2 fallback must NOT hijack closed case via synthetic "补充说明".
            res1 = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_t2_to", "msg_type": "text", "msg_id": "t2_to_1", "content": "研习室座位"},
                classify_message("text", "研习室座位"),
            )
            out1 = FlushOutcome(batch=res1.batch, event_seqs=(res1.seq,), route_stage="ready_for_triage")
            plan1 = asyncio.run(responder.triage(out1))
            self.assertEqual(plan1.stage_path, "tier2_fallback")
            self.assertTrue(plan1.create_staff_todo)
            self.assertFalse(plan1.allow_closed_case_reopen)
            asyncio.run(responder.apply_committed_plan(_commit_ready_for_triage(store, out1), plan1, deliver_reply_fn=fake_deliver))
            self.assertEqual(delivered[-1]["content"], FALLBACK_TEMPLATE_REPLY)
            assert_closed_untouched(case_timeout)
            to_open = [c for c in store.list_staff_cases(status="open") if c["reader_id"] == "o_t2_to"]
            self.assertEqual(len(to_open), 1)
            self.assertNotEqual(to_open[0]["case_id"], case_timeout)
            self.assertIn("研习室座位", to_open[0]["latest_message"])

            # 2) Turn-2 clarification + low-confidence new_topic on clarify_limit_fallback:
            #    must match on reader's actual text ("研习室座位"), NOT synthetic "补充说明", so closed case stays untouched.
            mode["kind"] = "ok"
            mode["answers"] = {
                "route": DecisionAnswer(choice="clarify", confidence=0.80),
                "preset_id": DecisionAnswer(choice="none", confidence=0.95),
                "case_relation": DecisionAnswer(choice="new_topic", confidence=0.45),
            }
            res2 = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_t2_lc_new", "msg_type": "text", "msg_id": "t2_lc_1", "content": "研习室座位"},
                classify_message("text", "研习室座位"),
            )
            out2 = FlushOutcome(batch=res2.batch, event_seqs=(res2.seq,), route_stage="ready_for_triage")
            plan2 = asyncio.run(responder.triage(out2))
            self.assertEqual(plan2.stage_path, "clarify_limit_fallback")
            self.assertTrue(plan2.create_staff_todo)
            self.assertTrue(plan2.allow_closed_case_reopen)
            asyncio.run(responder.apply_committed_plan(_commit_ready_for_triage(store, out2), plan2, deliver_reply_fn=fake_deliver))
            self.assertEqual(delivered[-1]["content"], FALLBACK_TEMPLATE_REPLY)
            assert_closed_untouched(case_lowconf_new)
            lc_new_open = [c for c in store.list_staff_cases(status="open") if c["reader_id"] == "o_t2_lc_new"]
            self.assertEqual(len(lc_new_open), 1)
            self.assertNotEqual(lc_new_open[0]["case_id"], case_lowconf_new)
            self.assertIn("预约\n补充说明：研习室座位", lc_new_open[0]["latest_message"])

            # 3) Turn-2 clarification + low-confidence new_topic where actual Turn-2 text genuinely matches closed case:
            #    reopens the closed case and preserves full combined question in staff_case_messages.
            mode["answers"] = {
                "route": DecisionAnswer(choice="staff_action", confidence=0.88),
                "preset_id": DecisionAnswer(choice="none", confidence=0.95),
                "case_relation": DecisionAnswer(choice="new_topic", confidence=0.45),
            }
            res3 = store.ingest_event(
                {"to_user": "gh_lib", "from_user": "o_t2_lc_real", "msg_type": "text", "msg_id": "t2_lc_2", "content": "借阅证刷闸机还是失败"},
                classify_message("text", "借阅证刷闸机还是失败"),
            )
            out3 = FlushOutcome(batch=res3.batch, event_seqs=(res3.seq,), route_stage="ready_for_triage")
            plan3 = asyncio.run(responder.triage(out3))
            delivered.clear()
            self.assertTrue(plan3.allow_closed_case_reopen)
            asyncio.run(responder.apply_committed_plan(_commit_ready_for_triage(store, out3), plan3, deliver_reply_fn=fake_deliver))
            self.assertEqual(delivered, [])
            reopened = store.get_staff_case_with_messages(case_lowconf_real)
            assert reopened is not None
            self.assertEqual(reopened["status"], "open")
            self.assertEqual(reopened["messages"][-1]["content"], "那个进不去\n补充说明：借阅证刷闸机还是失败")
        finally:
            store.close()

    def test_pipeline_bounded_scheduler_drain_draining_tasks_on_purge_and_sqlite_recovery(self):
        import sqlite3

        async def scenario():
            now = [1_764_500_000.0]
            store = SupportStore(
                Path(self.tmpdir.name) / "bounded_sched.db",
                merge_enabled=True,
                quiet_seconds=0.01,
                max_wait_seconds=0.02,
                clock=lambda: now[0],
            )
            purge_hook_calls: list[str] = []

            async def on_purge_hook():
                purge_hook_calls.append("ran")

            scheduler_hung_started = asyncio.Event()
            scheduler_cancelled = False

            async def hanging_triage(_outcome):
                nonlocal scheduler_cancelled
                scheduler_hung_started.set()
                try:
                    await asyncio.sleep(30.0)
                except asyncio.CancelledError:
                    scheduler_cancelled = True
                    raise

            pipeline = SupportPipeline(
                store,
                triage_fn=hanging_triage,
                on_purge=on_purge_hook,
                purge_interval_seconds=0.0,
                poll_interval_seconds=0.02,
            )
            try:
                await pipeline.start()
                self.assertEqual(purge_hook_calls, ["ran"])

                # Trigger debounce flush inside _scheduler_task which hangs in triage.
                p = {"to_user": "gh_lib", "from_user": "o_sched_hang", "msg_type": "text", "msg_id": "sh1", "content": "卡住调度器"}
                res = pipeline.ingest_sync(p)
                await pipeline.process_ingest_side_effects(res, p)
                now[0] += 1.0
                pipeline.notify_scheduler()
                await asyncio.wait_for(scheduler_hung_started.wait(), timeout=2.0)

                t0 = asyncio.get_running_loop().time()
                await pipeline.stop(drain_timeout_seconds=0.2)
                elapsed = asyncio.get_running_loop().time() - t0
                self.assertTrue(scheduler_cancelled)
                self.assertLess(elapsed, 1.5)
                self.assertIsNone(pipeline._scheduler_task)
            finally:
                store.close()

            # Immediate mode: verify _draining_tasks drains cancelled predecessors, SQLite retry works,
            # and stale processing recovery respawns wedged batches.
            now2 = [1_764_600_000.0]
            store2 = SupportStore(
                Path(self.tmpdir.name) / "sqlite_retry.db",
                merge_enabled=False,
                max_preempts=2,
                clock=lambda: now2[0],
            )
            pred_cancelled = asyncio.Event()
            pred_cleanup_done = False
            committed_batches: list[int] = []

            async def preempt_triage(outcome):
                nonlocal pred_cleanup_done
                if outcome.batch.generation == 1 and "抢占测试" in (outcome.batch.merged_text or ""):
                    try:
                        await asyncio.sleep(30.0)
                    except asyncio.CancelledError:
                        pred_cancelled.set()
                        await asyncio.sleep(0.03)
                        pred_cleanup_done = True
                        raise
                return "ok"

            async def on_commit(outcome, _plan):
                committed_batches.append(outcome.batch.batch_id)

            pipeline2 = SupportPipeline(
                store2,
                triage_fn=preempt_triage,
                commit_handler=on_commit,
                purge_interval_seconds=0.0,
            )
            try:
                await pipeline2.start()

                # 1) Preempted predecessor task is tracked in _draining_tasks and drained cleanly on stop().
                p1 = {"to_user": "gh_lib", "from_user": "o_pre", "msg_type": "text", "msg_id": "pre1", "content": "抢占测试一"}
                r1 = pipeline2.ingest_sync(p1)
                await pipeline2.process_ingest_side_effects(r1, p1)
                await asyncio.sleep(0.02)
                p2 = {"to_user": "gh_lib", "from_user": "o_pre", "msg_type": "text", "msg_id": "pre2", "content": "抢占测试二"}
                r2 = pipeline2.ingest_sync(p2)
                await pipeline2.process_ingest_side_effects(r2, p2)
                await asyncio.wait_for(pred_cancelled.wait(), timeout=2.0)

                # 2) Transient sqlite3.OperationalError during prepare_immediate_generation retries once and succeeds.
                prep_calls = [0]
                orig_prepare = store2.prepare_immediate_generation

                p3 = {"to_user": "gh_lib", "from_user": "o_retry", "msg_type": "text", "msg_id": "ret1", "content": "重试测试"}
                r3 = pipeline2.ingest_sync(p3)

                def flaky_prepare(batch_id, expected_generation, **kwargs):
                    if batch_id == r3.batch.batch_id:
                        prep_calls[0] += 1
                        if prep_calls[0] == 1:
                            raise sqlite3.OperationalError("database is locked")
                    return orig_prepare(batch_id, expected_generation, **kwargs)

                with patch.object(store2, "prepare_immediate_generation", side_effect=flaky_prepare):
                    await pipeline2.process_ingest_side_effects(r3, p3)
                    await pipeline2.wait_for_idle(timeout=2.0)
                self.assertEqual(prep_calls[0], 2)
                self.assertEqual(store2.get_batch(r3.batch.batch_id).status, "flushed")

                # 3) Stale wedged processing batch with no active task is recovered by recover_stale_processing_now().
                p4 = {"to_user": "gh_lib", "from_user": "o_stale", "msg_type": "text", "msg_id": "st1", "content": "卡死恢复测试"}
                r4 = pipeline2.ingest_sync(p4)  # Deliberately skip spawning task to simulate crashed task.
                self.assertEqual(store2.get_batch(r4.batch.batch_id).status, "processing")
                # Too fresh (< 5s grace) -> skipped to avoid racing ingest.
                self.assertEqual(await pipeline2.recover_stale_processing_now(), 0)
                # After grace period -> respawned and flushed cleanly!
                now2[0] += 10.0
                self.assertEqual(await pipeline2.recover_stale_processing_now(), 1)
                await pipeline2.wait_for_idle(timeout=2.0)
                self.assertEqual(store2.get_batch(r4.batch.batch_id).status, "flushed")

                await pipeline2.stop(drain_timeout_seconds=1.0)
                self.assertTrue(pred_cleanup_done)
                self.assertEqual(pipeline2._draining_tasks, set())
            finally:
                store2.close()

        asyncio.run(scenario())

    def test_knowledge_query_rotates_embedding_key_reload_propagates_invalid_url_and_cold_reload_thresholds(self):
        from unittest.mock import MagicMock
        from llama_index.core.embeddings import MockEmbedding
        from support_backend.knowledge import KnowledgeError, Tier2KnowledgeResponder
        from support_backend.llm_client import UnifiedModelRouter
        from support_backend.model_config import ModelRegistry, SLOT_RAG_EMBEDDING, SLOT_TIER2_RAG_CHAT

        root = Path(self.tmpdir.name)
        index_dir = root / "index_rot"
        index_dir.mkdir()
        (index_dir / "docstore.json").write_text("{}", encoding="utf-8")

        registry = ModelRegistry(root / "models_rot.json", env={})
        registry.upsert_provider(
            provider_id="emb_p",
            name="Embed Provider",
            protocol="openai_chat",
            base_url="https://embed.example.com/v1",
            api_key="sk-key-old",
        )
        registry.upsert_model(
            {
                "id": "emb_m",
                "provider_id": "emb_p",
                "model_name": "text-embedding-v1",
                "capabilities": ["embedding"],
            }
        )
        registry.upsert_model(
            {
                "id": "chat_m",
                "provider_id": "emb_p",
                "model_name": "chat-v1",
                "capabilities": ["chat"],
            }
        )
        registry.update_slots(
            {
                SLOT_RAG_EMBEDDING: {"primary": "emb_m", "fallbacks": []},
                SLOT_TIER2_RAG_CHAT: {"primary": "chat_m", "fallbacks": []},
            }
        )
        embed_calls: list[dict[str, object]] = []

        def fake_embed_caller(resolved, texts, *, timeout_seconds):
            embed_calls.append({"api_key": resolved.provider.api_key, "texts": list(texts)})
            return [[0.1] * 8 for _ in texts]

        router = UnifiedModelRouter(registry, embedding_caller=fake_embed_caller)

        fake_retriever = MagicMock()
        fake_retriever._embed_model = None

        def _fake_retrieve(q):
            fake_retriever._embed_model.get_query_embedding(q)
            return []

        fake_retriever.retrieve.side_effect = _fake_retrieve

        def fake_load_index(storage_context, embed_model):
            fake_retriever._embed_model = embed_model
            idx = MagicMock()
            idx.as_retriever.return_value = fake_retriever
            return idx

        with (
            patch("support_backend.knowledge._configure_nltk_if_present"),
            patch("llama_index.core.StorageContext.from_defaults", return_value=MagicMock()),
            patch("llama_index.core.load_index_from_storage", side_effect=fake_load_index),
        ):
            t2 = Tier2KnowledgeResponder(index_dir=index_dir, env={}, model_router=router)
            t2._embed_model.get_query_embedding("init")
            self.assertEqual(embed_calls[-1]["api_key"], "sk-key-old")
            old_embed = t2._embed_model

            # Rotate API key in ModelRegistry (no index rebuild, no reload_from_dir).
            registry.upsert_provider(
                provider_id="emb_p",
                name="Embed Provider",
                protocol="openai_chat",
                base_url="https://embed.example.com/v1",
                api_key="sk-key-rotated",
            )
            res = t2.query("图书馆几点关门")
            self.assertEqual(res.outcome, "unsupported")
            self.assertEqual(embed_calls[-1]["api_key"], "sk-key-rotated")
            self.assertIsNot(t2._embed_model, old_embed)
            self.assertIs(fake_retriever._embed_model, t2._embed_model)
            self.assertEqual(t2._router_version, registry.version)

            # Invalid SSRF URL on reload_from_dir() MUST raise KnowledgeError(rag_config_invalid), not silently swallow!
            with patch.dict(os.environ, {"SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "1"}, clear=False):
                registry.upsert_provider(
                    provider_id="emb_p",
                    name="Embed Provider",
                    protocol="openai_chat",
                    base_url="http://127.0.0.1:9999/v1",
                    api_key="sk-key-bad",
                )
            with patch.dict(os.environ, {"SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "0"}, clear=False):
                with self.assertRaises(KnowledgeError) as ctx:
                    t2.reload_from_dir(index_dir)
                self.assertEqual(ctx.exception.code, "rag_config_invalid")

        # Cold reload on SupportResponder preserves startup top_k / min_score / long_threshold and logs warning on error.
        store = SupportStore(self.db_path, merge_enabled=False)
        try:
            responder = SupportResponder(
                store=store,
                preset_catalog=self.catalog,
                knowledge_responder=None,
                tier2_top_k=7,
                tier2_min_score=0.42,
                tier2_long_threshold=310,
                model_router=router,
            )
            seen_init_kwargs: list[dict[str, object]] = []

            def fake_t2_ctor(**kwargs):
                seen_init_kwargs.append(kwargs)
                obj = MagicMock()
                obj.generate_clarify_question = lambda q, p: "clarify"
                return obj

            with patch("support_backend.responder.Tier2KnowledgeResponder", side_effect=fake_t2_ctor):
                self.assertTrue(responder.reload_knowledge_index(index_dir))
            self.assertEqual(seen_init_kwargs[-1]["top_k"], 7)
            self.assertAlmostEqual(seen_init_kwargs[-1]["min_score"], 0.42)
            self.assertEqual(seen_init_kwargs[-1]["long_threshold"], 310)

            responder.knowledge_responder = None
            with (
                patch(
                    "support_backend.responder.Tier2KnowledgeResponder",
                    side_effect=KnowledgeError("rag_config_invalid", "bad url"),
                ),
                self.assertLogs("uvicorn.error", level="WARNING") as logs,
            ):
                self.assertFalse(responder.reload_knowledge_index(index_dir))
            self.assertTrue(any("cold-init reload failed" in msg for msg in logs.output))
        finally:
            store.close()

    def test_disabled_models_json_embedding_blocks_env_fallback_and_clears_stale_client(self):
        from unittest.mock import MagicMock
        from llama_index.core.embeddings import MockEmbedding
        from support_backend.knowledge import KnowledgeError, Tier2KnowledgeResponder, build_tier2_index
        from support_backend.llm_client import UnifiedModelRouter
        from support_backend.model_config import ModelRegistry, SLOT_RAG_EMBEDDING, SLOT_TIER2_RAG_CHAT

        root = Path(self.tmpdir.name)
        corpus_dir = root / "corpus_dis"
        corpus_dir.mkdir()
        (corpus_dir / "0. 测试.md").write_text(
            "---\ntitle: 测试\nsource: https://www.lib.stu.edu.cn/test\n---\n\n## 规则\n\n测试正文。\n",
            encoding="utf-8",
        )
        index_dir = root / "index_dis"
        index_dir.mkdir()
        (index_dir / "docstore.json").write_text("{}", encoding="utf-8")

        legacy_env = {
            "RAG_EMBEDDING_API_BASE": "https://legacy-emb.example.com/v1",
            "RAG_EMBEDDING_API_KEY": "sk-legacy-emb",
            "RAG_EMBEDDING_MODEL": "legacy-emb-model",
        }
        registry = ModelRegistry(root / "models_dis.json", env={})
        registry.upsert_provider(
            provider_id="emb_p",
            name="Embed Provider",
            protocol="openai_chat",
            base_url="https://embed.example.com/v1",
            api_key="sk-key-active",
        )
        registry.upsert_model(
            {
                "id": "emb_m",
                "provider_id": "emb_p",
                "model_name": "text-embedding-v1",
                "capabilities": ["embedding"],
            }
        )
        registry.upsert_model(
            {
                "id": "chat_m",
                "provider_id": "emb_p",
                "model_name": "chat-v1",
                "capabilities": ["chat"],
            }
        )
        registry.update_slots(
            {
                SLOT_RAG_EMBEDDING: {"primary": "emb_m", "fallbacks": []},
                SLOT_TIER2_RAG_CHAT: {"primary": "chat_m", "fallbacks": []},
            }
        )
        embed_calls: list[dict[str, object]] = []

        def fake_embed_caller(resolved, texts, *, timeout_seconds):
            embed_calls.append({"api_key": resolved.provider.api_key, "texts": list(texts)})
            return [[0.1] * 8 for _ in texts]

        router = UnifiedModelRouter(registry, embedding_caller=fake_embed_caller)

        fake_retriever = MagicMock()
        fake_retriever._embed_model = None

        def _fake_retrieve(q):
            fake_retriever._embed_model.get_query_embedding(q)
            return []

        fake_retriever.retrieve.side_effect = _fake_retrieve

        def fake_load_index(storage_context, embed_model):
            fake_retriever._embed_model = embed_model
            idx = MagicMock()
            idx.as_retriever.return_value = fake_retriever
            return idx

        with (
            patch("support_backend.knowledge._configure_nltk_if_present"),
            patch("llama_index.core.StorageContext.from_defaults", return_value=MagicMock()),
            patch("llama_index.core.load_index_from_storage", side_effect=fake_load_index),
        ):
            t2 = Tier2KnowledgeResponder(index_dir=index_dir, env=legacy_env, model_router=router)
            t2._embed_model.get_query_embedding("init")
            self.assertEqual(embed_calls[-1]["api_key"], "sk-key-active")

            # Disable provider in models.json while legacy .env still holds RAG_EMBEDDING_*.
            registry.upsert_provider(
                provider_id="emb_p",
                name="Embed Provider",
                protocol="openai_chat",
                base_url="https://embed.example.com/v1",
                api_key="sk-key-active",
                enabled=False,
            )

            # 1) build_tier2_index must fail closed with rag_config_missing (never use legacy .env)
            with self.assertRaises(KnowledgeError) as build_ctx:
                build_tier2_index(
                    corpus_dir=corpus_dir,
                    index_dir=root / "index_out",
                    env=legacy_env,
                    model_router=router,
                )
            self.assertEqual(build_ctx.exception.code, "rag_config_missing")

            # 2) query() must propagate rag_config_missing, drop stale embed client, and never invoke retriever
            for _ in range(2):
                with self.assertRaises(KnowledgeError) as query_ctx:
                    t2.query("图书馆几点关门")
                self.assertEqual(query_ctx.exception.code, "rag_config_missing")
            fake_retriever.retrieve.assert_not_called()
            self.assertIsNone(t2._embed_model)
            self.assertIsNone(fake_retriever._embed_model)

            # 3) reload_from_dir() must also propagate rag_config_missing
            with self.assertRaises(KnowledgeError) as reload_ctx:
                t2.reload_from_dir(index_dir)
            self.assertEqual(reload_ctx.exception.code, "rag_config_missing")

            # 4) Re-enabling provider with rotated key transparently recovers live query()
            registry.upsert_provider(
                provider_id="emb_p",
                name="Embed Provider",
                protocol="openai_chat",
                base_url="https://embed.example.com/v1",
                api_key="sk-key-reenabled",
                enabled=True,
            )
            res = t2.query("图书馆几点关门")
            self.assertEqual(res.outcome, "unsupported")
            self.assertEqual(embed_calls[-1]["api_key"], "sk-key-reenabled")
            self.assertIsNotNone(t2._embed_model)
            self.assertIs(fake_retriever._embed_model, t2._embed_model)
            fake_retriever.retrieve.assert_called_once()

    def test_restart_recovers_orphaned_flushed_batches_in_merge_and_immediate_modes(self):
        from support_backend.filters import classify_message

        async def scenario():
            root = Path(self.tmpdir.name)

            # 1) Merge mode: two due batches but only one slot; stop() cancels batch #1 mid-triage.
            # Batch #2 must stay `open` (not prematurely marked flushed), and restart must recover both once.
            now_m = [1_765_000_000.0]
            merge_db = root / "recover_merge.db"
            store_m1 = SupportStore(
                merge_db,
                quiet_seconds=1.0,
                max_wait_seconds=3.0,
                merge_enabled=True,
                defer_case_routing_to_triage=True,
                clock=lambda: now_m[0],
            )
            try:
                b1_started = asyncio.Event()
                b1_cancelled = False

                async def hanging_merge_triage(_outcome):
                    nonlocal b1_cancelled
                    b1_started.set()
                    try:
                        await asyncio.sleep(30.0)
                    except asyncio.CancelledError:
                        b1_cancelled = True
                        raise

                responder_m1 = SupportResponder(store=store_m1, preset_catalog=self.catalog)
                pipe_m1 = SupportPipeline(
                    store_m1,
                    triage_fn=hanging_merge_triage,
                    max_concurrent_triage=1,
                    purge_interval_seconds=0.0,
                    poll_interval_seconds=0.02,
                )
                pipe_m1.commit_handler = lambda out, plan: responder_m1.apply_committed_plan(
                    out, plan, deliver_reply_fn=pipe_m1.deliver_reply
                )
                await pipe_m1.start()

                pm1 = {"to_user": "gh_lib", "from_user": "o_m1", "msg_type": "text", "msg_id": "rm1", "content": "开馆时间"}
                pm2 = {"to_user": "gh_lib", "from_user": "o_m2", "msg_type": "text", "msg_id": "rm2", "content": "开馆时间"}
                rm1 = pipe_m1.ingest_sync(pm1)
                rm2 = pipe_m1.ingest_sync(pm2)
                now_m[0] += 5.0
                pipe_m1.notify_scheduler()
                await asyncio.wait_for(b1_started.wait(), timeout=2.0)

                await pipe_m1.stop(drain_timeout_seconds=0.1)
                self.assertTrue(b1_cancelled)
                self.assertEqual(store_m1.get_batch(rm1.batch.batch_id).status, "flushed")
                self.assertEqual(store_m1.get_batch(rm2.batch.batch_id).status, "open")
                self.assertEqual(store_m1.list_triage_runs(limit=10), [])
            finally:
                store_m1.close()

            # Simulate restart: start() must recover orphaned flushed batch #1 AND open batch #2.
            store_m2 = SupportStore(
                merge_db,
                quiet_seconds=1.0,
                max_wait_seconds=3.0,
                merge_enabled=True,
                defer_case_routing_to_triage=True,
                clock=lambda: now_m[0],
            )
            try:
                responder_m2 = SupportResponder(store=store_m2, preset_catalog=self.catalog)
                pipe_m2 = SupportPipeline(
                    store_m2,
                    triage_fn=responder_m2.triage,
                    purge_interval_seconds=0.0,
                )
                pipe_m2.commit_handler = lambda out, plan: responder_m2.apply_committed_plan(
                    out, plan, deliver_reply_fn=pipe_m2.deliver_reply
                )
                recovered_m2 = await pipe_m2.start()
                await pipe_m2.stop()

                self.assertEqual([o.batch.batch_id for o in recovered_m2], [rm1.batch.batch_id, rm2.batch.batch_id])
                runs_m = store_m2.list_triage_runs(limit=10)
                self.assertEqual({r["batch_id"] for r in runs_m}, {rm1.batch.batch_id, rm2.batch.batch_id})
                self.assertEqual(store_m2.overview_metrics()["open_batches"], 0)

                # Subsequent restart must be idempotent (no duplicate replay).
                pipe_m3 = SupportPipeline(
                    store_m2,
                    triage_fn=responder_m2.triage,
                    purge_interval_seconds=0.0,
                )
                pipe_m3.commit_handler = lambda out, plan: responder_m2.apply_committed_plan(
                    out, plan, deliver_reply_fn=pipe_m3.deliver_reply
                )
                recovered_m3 = await pipe_m3.start()
                await pipe_m3.stop()
                self.assertEqual(recovered_m3, [])
                self.assertEqual(len(store_m2.list_triage_runs(limit=10)), 2)
            finally:
                store_m2.close()

            # 2) Immediate mode: commit_batch_generation marks status='flushed', then commit_handler
            # is cancelled during stop() before writing triage_runs/staff_cases -> restart must recover it.
            now_i = [1_765_100_000.0]
            imm_db = root / "recover_immediate.db"
            store_i1 = SupportStore(
                imm_db,
                merge_enabled=False,
                defer_case_routing_to_triage=True,
                clock=lambda: now_i[0],
            )
            try:
                commit_entered = asyncio.Event()
                commit_cancelled = False

                async def hanging_commit(_outcome, _plan):
                    nonlocal commit_cancelled
                    commit_entered.set()
                    try:
                        await asyncio.sleep(30.0)
                    except asyncio.CancelledError:
                        commit_cancelled = True
                        raise

                responder_i1 = SupportResponder(store=store_i1, preset_catalog=self.catalog)
                pipe_i1 = SupportPipeline(
                    store_i1,
                    triage_fn=responder_i1.triage,
                    commit_handler=hanging_commit,
                    purge_interval_seconds=0.0,
                )
                await pipe_i1.start()
                pi1 = {"to_user": "gh_lib", "from_user": "o_i1", "msg_type": "text", "msg_id": "ri1", "content": "开馆时间"}
                ri1 = pipe_i1.ingest_sync(pi1)
                await pipe_i1.process_ingest_side_effects(ri1, pi1)
                await asyncio.wait_for(commit_entered.wait(), timeout=2.0)

                await pipe_i1.stop(drain_timeout_seconds=0.1)
                self.assertTrue(commit_cancelled)
                self.assertEqual(store_i1.get_batch(ri1.batch.batch_id).status, "flushed")
                self.assertEqual(store_i1.list_triage_runs(limit=10), [])
            finally:
                store_i1.close()

            store_i2 = SupportStore(
                imm_db,
                merge_enabled=False,
                defer_case_routing_to_triage=True,
                clock=lambda: now_i[0],
            )
            try:
                responder_i2 = SupportResponder(store=store_i2, preset_catalog=self.catalog)
                pipe_i2 = SupportPipeline(
                    store_i2,
                    triage_fn=responder_i2.triage,
                    purge_interval_seconds=0.0,
                )
                pipe_i2.commit_handler = lambda out, plan: responder_i2.apply_committed_plan(
                    out, plan, deliver_reply_fn=pipe_i2.deliver_reply
                )
                recovered_i2 = await pipe_i2.start()
                await pipe_i2.stop()

                self.assertEqual([o.batch.batch_id for o in recovered_i2], [ri1.batch.batch_id])
                runs_i = store_i2.list_triage_runs(limit=10)
                self.assertEqual(len(runs_i), 1)
                self.assertEqual(runs_i[0]["batch_id"], ri1.batch.batch_id)
                self.assertEqual(runs_i[0]["stage_path"], "exact_alias")

                # Subsequent restart must not replay already-committed batch.
                pipe_i3 = SupportPipeline(
                    store_i2,
                    triage_fn=responder_i2.triage,
                    purge_interval_seconds=0.0,
                )
                pipe_i3.commit_handler = lambda out, plan: responder_i2.apply_committed_plan(
                    out, plan, deliver_reply_fn=pipe_i3.deliver_reply
                )
                self.assertEqual(await pipe_i3.start(), [])
                await pipe_i3.stop()
            finally:
                store_i2.close()

            # 3) Promoted queued batch preserves per-reader causal ordering (Batch #1 commits before
            # Batch #2 runs triage and Batch #2 observes Batch #1's committed state) AND still spawns
            # even when Batch #1's commit_handler fails.
            store_p = SupportStore(root / "promoted_spawn.db", merge_enabled=False, max_preempts=0)
            try:
                triage1_entered = asyncio.Event()
                release_triage1 = asyncio.Event()
                dispatch1_entered = asyncio.Event()
                release_dispatch1 = asyncio.Event()
                batch2_triage_entered = asyncio.Event()
                batch2_observed_case_id: list[int | None] = []
                committed_order: list[str] = []

                async def staged_triage(outcome):
                    text = outcome.batch.merged_text or ""
                    if text == "第一条消息":
                        triage1_entered.set()
                        await release_triage1.wait()
                    elif text == "第二条排队消息":
                        batch2_triage_entered.set()
                        active_case = store_p.get_latest_active_staff_case("gh_lib", "o_prom")
                        batch2_observed_case_id.append(
                            int(active_case["case_id"]) if active_case is not None else None
                        )
                    return text

                async def staged_commit(outcome, plan):
                    if plan == "第一条消息":
                        dispatch1_entered.set()
                        await release_dispatch1.wait()
                        store_p.create_staff_case(
                            account_id="gh_lib",
                            reader_id="o_prom",
                            summary="第一条消息工单",
                            latest_message="第一条消息",
                            source_batch_id=outcome.batch.batch_id,
                        )
                    store_p.record_triage_run(
                        batch_id=outcome.batch.batch_id,
                        account_id=outcome.batch.account_id,
                        reader_id=outcome.batch.reader_id,
                        generation=outcome.batch.generation,
                        clarified_already=False,
                        stage_path="exact_alias",
                    )
                    committed_order.append(str(plan))

                pipe_p = SupportPipeline(
                    store_p,
                    triage_fn=staged_triage,
                    commit_handler=staged_commit,
                    purge_interval_seconds=0.0,
                )
                await pipe_p.start()
                try:
                    q1 = {"to_user": "gh_lib", "from_user": "o_prom", "msg_type": "text", "msg_id": "pr1", "content": "第一条消息"}
                    q2 = {"to_user": "gh_lib", "from_user": "o_prom", "msg_type": "text", "msg_id": "pr2", "content": "第二条排队消息"}
                    rq1 = pipe_p.ingest_sync(q1)
                    await pipe_p.process_ingest_side_effects(rq1, q1)
                    await asyncio.wait_for(triage1_entered.wait(), timeout=2.0)

                    rq2 = pipe_p.ingest_sync(q2)
                    self.assertEqual(rq2.batch.status, "queued")
                    await pipe_p.process_ingest_side_effects(rq2, q2)

                    release_triage1.set()
                    await asyncio.wait_for(dispatch1_entered.wait(), timeout=2.0)
                    # While Batch #1 is still committing, Batch #2 MUST NOT start triage concurrently.
                    await asyncio.sleep(0.04)
                    self.assertFalse(batch2_triage_entered.is_set())

                    release_dispatch1.set()
                    await pipe_p.wait_for_idle(timeout=2.0)
                    self.assertEqual(committed_order, ["第一条消息", "第二条排队消息"])
                    self.assertEqual(len(batch2_observed_case_id), 1)
                    self.assertIsNotNone(batch2_observed_case_id[0])
                finally:
                    await pipe_p.stop()

                # Also verify promoted batch still spawns when Batch #1's commit_handler raises an error.
                fail_triage1_entered = asyncio.Event()
                fail_release_triage1 = asyncio.Event()
                fail_committed: list[str] = []

                async def failing_batch1_triage(outcome):
                    text = outcome.batch.merged_text or ""
                    if text == "异常第一条":
                        fail_triage1_entered.set()
                        await fail_release_triage1.wait()
                    return text

                async def failing_batch1_commit(_outcome, plan):
                    if plan == "异常第一条":
                        raise RuntimeError("commit handler boom")
                    fail_committed.append(str(plan))

                pipe_pf = SupportPipeline(
                    store_p,
                    triage_fn=failing_batch1_triage,
                    commit_handler=failing_batch1_commit,
                    purge_interval_seconds=0.0,
                )
                await pipe_pf.start()
                try:
                    fq1 = {"to_user": "gh_lib", "from_user": "o_prom_fail", "msg_type": "text", "msg_id": "pf1", "content": "异常第一条"}
                    fq2 = {"to_user": "gh_lib", "from_user": "o_prom_fail", "msg_type": "text", "msg_id": "pf2", "content": "后续第二条"}
                    rfq1 = pipe_pf.ingest_sync(fq1)
                    await pipe_pf.process_ingest_side_effects(rfq1, fq1)
                    await asyncio.wait_for(fail_triage1_entered.wait(), timeout=2.0)

                    rfq2 = pipe_pf.ingest_sync(fq2)
                    self.assertEqual(rfq2.batch.status, "queued")
                    await pipe_pf.process_ingest_side_effects(rfq2, fq2)

                    fail_release_triage1.set()
                    await pipe_pf.wait_for_idle(timeout=2.0)
                    self.assertEqual(fail_committed, ["后续第二条"])
                    self.assertEqual(store_p.get_batch(rfq2.batch.batch_id).status, "flushed")
                finally:
                    await pipe_pf.stop()
            finally:
                store_p.close()

            # 4) Recency cutoff: recover_uncommitted_flushed_batches skips stale (>48h or >retention_seconds)
            # historical flushed batches while still recovering recent orphaned flushed batches.
            now_age = [1_765_200_000.0]
            age_db = root / "recover_recency.db"
            store_age = SupportStore(
                age_db,
                merge_enabled=False,
                defer_case_routing_to_triage=True,
                clock=lambda: now_age[0],
            )
            try:
                r_old = store_age.ingest_event(
                    {"to_user": "gh_lib", "from_user": "o_old", "msg_type": "text", "msg_id": "old1", "content": "开馆时间"},
                    classify_message("text", "开馆时间"),
                )
                old_committed, _ = store_age.commit_batch_generation(
                    r_old.batch.batch_id, r_old.batch.generation, route_stage="ready_for_triage"
                )
                assert old_committed is not None

                # Advance past the 48h WeChat interaction window and create a recent orphaned flushed batch.
                now_age[0] += (48 * 3600) + 120.0
                r_new = store_age.ingest_event(
                    {"to_user": "gh_lib", "from_user": "o_new", "msg_type": "text", "msg_id": "new1", "content": "开馆时间"},
                    classify_message("text", "开馆时间"),
                )
                new_committed, _ = store_age.commit_batch_generation(
                    r_new.batch.batch_id, r_new.batch.generation, route_stage="ready_for_triage"
                )
                assert new_committed is not None

                responder_age = SupportResponder(store=store_age, preset_catalog=self.catalog)
                pipe_age = SupportPipeline(
                    store_age,
                    triage_fn=responder_age.triage,
                    purge_interval_seconds=0.0,
                )
                pipe_age.commit_handler = lambda out, plan: responder_age.apply_committed_plan(
                    out, plan, deliver_reply_fn=pipe_age.deliver_reply
                )
                recovered_age = await pipe_age.start()
                await pipe_age.stop()

                self.assertEqual([o.batch.batch_id for o in recovered_age], [r_new.batch.batch_id])
                runs_age = store_age.list_triage_runs(limit=10)
                self.assertEqual([r["batch_id"] for r in runs_age], [r_new.batch.batch_id])
                self.assertIsNone(store_age.get_batch(r_old.batch.batch_id).staff_case_id)
            finally:
                store_age.close()

            # Retention cap: shorter retention_seconds (< 48h) further bounds recovery window.
            now_ret = [1_765_300_000.0]
            store_ret = SupportStore(
                root / "recover_retention_cap.db",
                merge_enabled=False,
                retention_seconds=600.0,
                defer_case_routing_to_triage=True,
                clock=lambda: now_ret[0],
            )
            try:
                r_exp = store_ret.ingest_event(
                    {"to_user": "gh_lib", "from_user": "o_rexp", "msg_type": "text", "msg_id": "rexp1", "content": "开馆时间"},
                    classify_message("text", "开馆时间"),
                )
                store_ret.commit_batch_generation(
                    r_exp.batch.batch_id, r_exp.batch.generation, route_stage="ready_for_triage"
                )
                now_ret[0] += 700.0  # > retention_seconds (600s), < 48h
                r_fresh = store_ret.ingest_event(
                    {"to_user": "gh_lib", "from_user": "o_rfresh", "msg_type": "text", "msg_id": "rfresh1", "content": "开馆时间"},
                    classify_message("text", "开馆时间"),
                )
                store_ret.commit_batch_generation(
                    r_fresh.batch.batch_id, r_fresh.batch.generation, route_stage="ready_for_triage"
                )
                recovered_ret = store_ret.recover_uncommitted_flushed_batches()
                self.assertEqual([o.batch.batch_id for o in recovered_ret], [r_fresh.batch.batch_id])
            finally:
                store_ret.close()

        asyncio.run(scenario())

    def test_rag_embedding_mirror_failover_across_index_build_live_query_and_ssrf_guard(self):
        from support_backend.knowledge import KnowledgeError, Tier2KnowledgeResponder, build_tier2_index
        from support_backend.llm_client import UnifiedModelRouter
        from support_backend.model_config import ModelRegistry, SLOT_RAG_EMBEDDING, SLOT_TIER2_RAG_CHAT

        root = Path(self.tmpdir.name)
        corpus_dir = root / "corpus_failover"
        corpus_dir.mkdir()
        (corpus_dir / "0. 借阅规则.md").write_text(
            "---\ntitle: 借阅规则\nsource: https://www.lib.stu.edu.cn/borrow\n---\n\n"
            "## 书刊借阅\n\n本科生一次最多可借 20 册图书，借期 30 天。\n",
            encoding="utf-8",
        )
        index_dir = root / "index_failover"

        registry = ModelRegistry(root / "models_failover.json", env={})
        registry.upsert_provider(
            provider_id="emb_prov_a",
            name="Mirror A",
            protocol="openai_chat",
            base_url="https://emb-a.example.com/v1",
            api_key="sk-mirror-a",
        )
        registry.upsert_provider(
            provider_id="emb_prov_b",
            name="Mirror B",
            protocol="openai_chat",
            base_url="https://emb-b.example.com/v1",
            api_key="sk-mirror-b",
        )
        registry.upsert_model(
            {
                "id": "emb_mirror_a",
                "provider_id": "emb_prov_a",
                "model_name": "BAAI/bge-m3",
                "capabilities": ["embedding"],
            }
        )
        registry.upsert_model(
            {
                "id": "emb_mirror_b",
                "provider_id": "emb_prov_b",
                "model_name": "BAAI/bge-m3",
                "capabilities": ["embedding"],
            }
        )
        registry.upsert_model(
            {
                "id": "chat_m",
                "provider_id": "emb_prov_b",
                "model_name": "deepseek-chat",
                "capabilities": ["chat"],
            }
        )
        registry.update_slots(
            {
                SLOT_RAG_EMBEDDING: {"primary": "emb_mirror_a", "fallbacks": ["emb_mirror_b"]},
                SLOT_TIER2_RAG_CHAT: {"primary": "chat_m", "fallbacks": []},
            }
        )

        class _StatusErr(Exception):
            def __init__(self, msg: str, status_code: int) -> None:
                super().__init__(msg)
                self.status_code = status_code

        fail_b = {"enabled": False}
        embed_trace: list[str] = []

        def mirror_embed(resolved, texts, *, timeout_seconds):
            embed_trace.append(resolved.id)
            if resolved.id == "emb_mirror_a":
                raise _StatusErr("502 Bad Gateway", 502)
            if fail_b["enabled"]:
                raise TimeoutError("mirror b timed out")
            return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

        def fake_chat(resolved, messages, *, json_mode, temperature, timeout_seconds):
            return json.dumps(
                {
                    "outcome": "answered",
                    "source_index": 1,
                    "short_conclusion": "本科生一次最多可借 20 册图书，借期 30 天。",
                    "answer": "本科生一次最多可借 20 册图书，借期 30 天。",
                },
                ensure_ascii=False,
            )

        router = UnifiedModelRouter(
            registry,
            chat_caller=fake_chat,
            embedding_caller=mirror_embed,
            sleep_fn=lambda _: None,
        )

        # 1) build_tier2_index fails over from failing Mirror A (502) to healthy Mirror B and persists real index
        docs_n, chunks_n = build_tier2_index(
            corpus_dir=corpus_dir,
            index_dir=index_dir,
            env={},
            model_router=router,
        )
        self.assertEqual(docs_n, 1)
        self.assertGreaterEqual(chunks_n, 1)
        self.assertEqual(embed_trace[:2], ["emb_mirror_a", "emb_mirror_b"])

        # 2) Live Tier2KnowledgeResponder.query() fails over from Mirror A (502) to Mirror B and answers with citation
        embed_trace.clear()
        t2 = Tier2KnowledgeResponder(index_dir=index_dir, env={}, model_router=router)
        res = t2.query("本科生一次最多可以借几本书？")
        self.assertEqual(embed_trace, ["emb_mirror_a", "emb_mirror_b"])
        self.assertEqual(res.outcome, "answered")
        self.assertIn("20 册", res.reply_text)
        self.assertEqual(res.source_url, "https://www.lib.stu.edu.cn/borrow")

        # 3) Both mirrors failing retries retryable Mirror A (502) and raises KnowledgeError with detail_code
        embed_trace.clear()
        fail_b["enabled"] = True
        with self.assertRaises(KnowledgeError) as ctx_all:
            t2.query("借期多久？")
        self.assertEqual(ctx_all.exception.code, "embedding_retrieval_failed")
        self.assertEqual(ctx_all.exception.detail_code, "http_502")
        self.assertEqual(ctx_all.exception.full_code, "embedding_retrieval_failed:http_502")
        self.assertEqual(embed_trace, ["emb_mirror_a", "emb_mirror_b", "emb_mirror_a"])
        fail_b["enabled"] = False

        # 4) Invalid SSRF URL on fallback mirror B is rejected on reload_from_dir
        with patch.dict(os.environ, {"SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "1"}, clear=False):
            registry.upsert_provider(
                provider_id="emb_prov_b",
                name="Mirror B Private",
                protocol="openai_chat",
                base_url="http://127.0.0.1:9999/v1",
                api_key="sk-mirror-b",
            )
        with patch.dict(os.environ, {"SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "0"}, clear=False):
            with self.assertRaises(KnowledgeError) as ctx_ssrf:
                t2.reload_from_dir(index_dir)
            self.assertEqual(ctx_ssrf.exception.code, "rag_config_invalid")

    def test_tier2_query_concurrent_embeddings_nonblocking_reload_and_safe_swap(self):
        from concurrent.futures import ThreadPoolExecutor
        from types import SimpleNamespace
        from support_backend.knowledge import KnowledgeError, Tier2KnowledgeResponder, build_tier2_index
        from support_backend.llm_client import ModelRouterError, UnifiedModelRouter
        from support_backend.model_config import ModelRegistry, SLOT_RAG_EMBEDDING, SLOT_TIER2_RAG_CHAT

        root = Path(self.tmpdir.name)
        corpus_dir = root / "corpus_conc"
        corpus_dir.mkdir()
        (corpus_dir / "0. 借阅规则.md").write_text(
            "---\ntitle: 借阅规则\nsource: https://www.lib.stu.edu.cn/borrow\n---\n\n"
            "## 书刊借阅\n\n本科生一次最多可借 20 册图书，借期 30 天。\n",
            encoding="utf-8",
        )
        index_dir = root / "index_conc"

        registry = ModelRegistry(root / "models_conc.json", env={})
        registry.upsert_provider(
            provider_id="emb_p",
            name="Embed Provider",
            protocol="openai_chat",
            base_url="https://emb.example.com/v1",
            api_key="sk-key-v1",
            max_concurrency=4,
        )
        registry.upsert_model(
            {
                "id": "emb_m",
                "provider_id": "emb_p",
                "model_name": "BAAI/bge-m3",
                "capabilities": ["embedding"],
            }
        )
        registry.upsert_model(
            {
                "id": "chat_m",
                "provider_id": "emb_p",
                "model_name": "deepseek-chat",
                "capabilities": ["chat"],
            }
        )
        registry.update_slots(
            {
                SLOT_RAG_EMBEDDING: {"primary": "emb_m", "fallbacks": []},
                SLOT_TIER2_RAG_CHAT: {"primary": "chat_m", "fallbacks": []},
            }
        )

        mode: dict[str, object] = {"kind": "fast"}
        barrier = threading.Barrier(2, timeout=3.0)
        in_embed = threading.Event()
        release_embed = threading.Event()
        seen_keys: list[str] = []

        def embed_caller(resolved, texts, *, timeout_seconds):
            seen_keys.append(resolved.provider.api_key)
            kind = mode["kind"]
            if kind == "barrier":
                barrier.wait()
            elif kind == "hold":
                in_embed.set()
                self.assertTrue(release_embed.wait(timeout=3.0))
            return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

        def chat_caller(resolved, messages, *, json_mode, temperature, timeout_seconds):
            return json.dumps(
                {
                    "outcome": "answered",
                    "source_index": 1,
                    "short_conclusion": "本科生一次最多可借 20 册图书，借期 30 天。",
                    "answer": "本科生一次最多可借 20 册图书，借期 30 天。",
                },
                ensure_ascii=False,
            )

        router = UnifiedModelRouter(
            registry,
            chat_caller=chat_caller,
            embedding_caller=embed_caller,
            sleep_fn=lambda _: None,
        )
        build_tier2_index(corpus_dir=corpus_dir, index_dir=index_dir, env={}, model_router=router)
        t2 = Tier2KnowledgeResponder(index_dir=index_dir, env={}, model_router=router)

        # 1) Two Tier 2 queries overlap concurrently inside embedding retrieval (deadlocks if self._lock held).
        mode["kind"] = "barrier"
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(t2.query, "借书上限是多少？")
            f2 = pool.submit(t2.query, "借期是几天？")
            r1, r2 = f1.result(timeout=5.0), f2.result(timeout=5.0)
        self.assertEqual(r1.outcome, "answered")
        self.assertEqual(r2.outcome, "answered")

        # 2) Hot-reload completes immediately while an in-flight embedding call is stalled.
        mode["kind"] = "hold"
        in_embed.clear()
        release_embed.clear()
        with ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(t2.query, "借书规则是什么？")
            self.assertTrue(in_embed.wait(timeout=3.0))
            t2.reload_from_dir(index_dir)  # Must not block on stalled query!
            release_embed.set()
            res_hold = fut.result(timeout=5.0)
        self.assertEqual(res_hold.outcome, "answered")

        # 3) Rotating embed config swaps in a fresh retriever without mutating the previous retriever in place.
        mode["kind"] = "fast"
        old_retriever = t2._retriever
        old_embed = old_retriever._embed_model
        registry.upsert_provider(
            provider_id="emb_p",
            name="Embed Provider",
            protocol="openai_chat",
            base_url="https://emb.example.com/v1",
            api_key="sk-key-v2",
            max_concurrency=4,
        )
        res_rot = t2.query("借期多久？")
        self.assertEqual(res_rot.outcome, "answered")
        self.assertEqual(seen_keys[-1], "sk-key-v2")
        self.assertIsNot(t2._retriever, old_retriever)
        self.assertIs(old_retriever._embed_model, old_embed)
        self.assertIs(t2._retriever._embed_model, t2._embed_model)

        # 4) Stale slot_unconfigured from an older retriever does not clear a newer reloaded retriever.
        in_embed.clear()
        release_embed.clear()
        stale_retriever = t2._retriever

        def _stale_retrieve(q: str):
            in_embed.set()
            self.assertTrue(release_embed.wait(timeout=3.0))
            raise ModelRouterError("slot_unconfigured", "disabled")

        with patch.object(stale_retriever, "retrieve", side_effect=_stale_retrieve):
            with ThreadPoolExecutor(max_workers=1) as pool:
                stale_fut = pool.submit(t2.query, "旧检索器请求")
                self.assertTrue(in_embed.wait(timeout=3.0))
                t2.reload_from_dir(index_dir)
                new_retriever = t2._retriever
                release_embed.set()
                with self.assertRaises(KnowledgeError) as stale_ctx:
                    stale_fut.result(timeout=5.0)
        self.assertEqual(stale_ctx.exception.code, "rag_config_missing")
        self.assertIs(t2._retriever, new_retriever)
        self.assertIsNotNone(t2._embed_model)

        # 5) Legacy non-router mode (router is None) also releases self._lock across llm.chat().
        legacy_barrier = threading.Barrier(2, timeout=3.0)

        class _LegacyStubNode:
            metadata = {
                "doc_title": "借阅规则",
                "section_title": "书刊借阅",
                "source": "https://www.lib.stu.edu.cn/borrow",
                "header_path": "/书刊借阅/",
            }

            def get_content(self) -> str:
                return "本科生一次最多可借 20 册图书。"

        class _LegacyStubRetriever:
            def retrieve(self, q: str):
                return [SimpleNamespace(node=_LegacyStubNode(), score=0.9)]

        class _LegacyStubLLM:
            def chat(self, messages, **kwargs):
                legacy_barrier.wait()
                return SimpleNamespace(
                    message=SimpleNamespace(
                        content=json.dumps(
                            {
                                "outcome": "answered",
                                "source_index": 1,
                                "short_conclusion": "本科生最多借20册。",
                                "answer": "本科生最多借20册。",
                            },
                            ensure_ascii=False,
                        )
                    )
                )

        legacy_t2 = Tier2KnowledgeResponder.__new__(Tier2KnowledgeResponder)
        legacy_t2._lock = threading.Lock()
        legacy_t2._model_router = None
        legacy_t2._index = None
        legacy_t2._retriever = _LegacyStubRetriever()
        legacy_t2._llm = _LegacyStubLLM()
        legacy_t2.top_k = 4
        legacy_t2.min_score = 0.2
        legacy_t2.long_threshold = 220

        with ThreadPoolExecutor(max_workers=2) as pool:
            lf1 = pool.submit(legacy_t2.query, "问题一")
            lf2 = pool.submit(legacy_t2.query, "问题二")
            lr1, lr2 = lf1.result(timeout=5.0), lf2.result(timeout=5.0)
        self.assertEqual(lr1.outcome, "answered")
        self.assertEqual(lr2.outcome, "answered")

    def test_tier2_query_drops_empty_markdown_link_and_non_finite_scores(self):
        from types import SimpleNamespace
        from support_backend.knowledge import Tier2KnowledgeResponder

        class _StubNode:
            def __init__(self, title: str, body: str) -> None:
                self.metadata = {
                    "doc_title": title,
                    "section_title": "测试章节",
                    "source": "https://www.lib.stu.edu.cn/test",
                    "header_path": "/测试章节/",
                }
                self._body = body

            def get_content(self) -> str:
                return self._body

        # 1) Empty Markdown link answer strips to empty -> MUST become outcome='unsupported'.
        class _EmptyLinkLLM:
            def chat(self, messages, **kwargs):
                return SimpleNamespace(
                    message=SimpleNamespace(
                        content=json.dumps(
                            {
                                "outcome": "answered",
                                "source_index": 1,
                                "short_conclusion": "[   ](https://fake.example/1)",
                                "answer": "[ ](https://fake.example/1)",
                            },
                            ensure_ascii=False,
                        )
                    )
                )

        t2 = Tier2KnowledgeResponder.__new__(Tier2KnowledgeResponder)
        t2._lock = threading.Lock()
        t2._model_router = None
        t2._index = None
        t2._retriever = SimpleNamespace(
            retrieve=lambda _q: [SimpleNamespace(node=_StubNode("文档A", "正文内容"), score=0.88)]
        )
        t2._llm = _EmptyLinkLLM()
        t2.top_k = 4
        t2.min_score = 0.2
        t2.long_threshold = 220

        res_empty = t2.query("测试空链接")
        self.assertEqual(res_empty.outcome, "unsupported")
        self.assertEqual(res_empty.reply_text, "")

        # 2) NaN / +Inf / -Inf scores are excluded from selected and recorded as None in debug logs.
        logged_details: list[dict[str, object]] = []

        def _capture_debug(category, event, summary, **kwargs):
            if event == "tier2.retrieved":
                logged_details.append(kwargs["detail"])

        t2._retriever = SimpleNamespace(
            retrieve=lambda _q: [
                SimpleNamespace(node=_StubNode("NaN文档", "坏分数"), score=float("nan")),
                SimpleNamespace(node=_StubNode("Inf文档", "正无穷"), score=float("inf")),
                SimpleNamespace(node=_StubNode("NegInf文档", "负无穷"), score=float("-inf")),
            ]
        )
        with patch("support_backend.knowledge.log_debug", side_effect=_capture_debug):
            res_all_bad = t2.query("测试非有限分数")
        self.assertEqual(res_all_bad.outcome, "unsupported")
        self.assertEqual(len(logged_details), 1)
        self.assertEqual(logged_details[0]["passed_count"], 0)
        for cand in logged_details[0]["candidates"]:
            self.assertIsNone(cand["score"])
            self.assertFalse(cand["passed"])
        # Strict JSON serialization MUST succeed (no NaN/Infinity tokens).
        json.dumps(logged_details[0], allow_nan=False)

        # Mixed finite + non-finite: only the finite score >= min_score enters context.
        seen_prompts: list[str] = []

        class _RecordingLLM:
            def chat(self, messages, **kwargs):
                seen_prompts.append(messages[0].content)
                return SimpleNamespace(
                    message=SimpleNamespace(
                        content=json.dumps(
                            {
                                "outcome": "answered",
                                "source_index": 1,
                                "short_conclusion": "有效答案。",
                                "answer": "有效答案。",
                            },
                            ensure_ascii=False,
                        )
                    )
                )

        t2._llm = _RecordingLLM()
        t2._retriever = SimpleNamespace(
            retrieve=lambda _q: [
                SimpleNamespace(node=_StubNode("Inf文档", "不应进入上下文"), score=float("inf")),
                SimpleNamespace(node=_StubNode("正常文档", "正常正文内容"), score=0.75),
            ]
        )
        logged_details.clear()
        with patch("support_backend.knowledge.log_debug", side_effect=_capture_debug):
            res_mixed = t2.query("测试混合分数")
        self.assertEqual(res_mixed.outcome, "answered")
        self.assertEqual(logged_details[0]["passed_count"], 1)
        self.assertIsNone(logged_details[0]["candidates"][0]["score"])
        self.assertFalse(logged_details[0]["candidates"][0]["passed"])
        self.assertEqual(logged_details[0]["candidates"][1]["score"], 0.75)
        self.assertTrue(logged_details[0]["candidates"][1]["passed"])
        self.assertNotIn("不应进入上下文", seen_prompts[0])
        self.assertIn("正常正文内容", seen_prompts[0])

    def test_legacy_knowledge_clients_use_ssrf_safe_no_redirect_httpx_and_close(self):
        from unittest.mock import MagicMock
        import httpx
        from support_backend.knowledge import KnowledgeApiConfig, Tier2KnowledgeResponder, _build_embed_model
        from support_backend.shared import SSRFBlockedError

        redirect_hits: list[str] = []

        class RedirectHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_POST(self):
                redirect_hits.append(self.path)
                if "redirect" in self.path:
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{self.server.server_address[1]}/leaked")
                    self.end_headers()
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")

        server = ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            # 1) _build_embed_model attaches a non-redirecting SSRF-safe httpx.Client.
            cfg_block = KnowledgeApiConfig(
                embedding_api_base=f"http://127.0.0.1:{port}/v1",
                embedding_api_key="sk-test",
                embedding_model="emb-1",
                allow_private=False,
            )
            emb_block = _build_embed_model(cfg_block, timeout_seconds=2.0)
            self.assertIsInstance(emb_block._http_client, httpx.Client)
            self.assertFalse(emb_block._http_client.follow_redirects)
            try:
                with self.assertRaises(SSRFBlockedError):
                    emb_block.get_query_embedding("ssrf test")
                self.assertEqual(redirect_hits, [])
            finally:
                emb_block._http_client.close()

            # 2) Redirects are refused even when allow_private=True.
            cfg_redir = KnowledgeApiConfig(
                embedding_api_base=f"http://127.0.0.1:{port}/redirect",
                embedding_api_key="sk-test",
                embedding_model="emb-1",
                allow_private=True,
            )
            emb_redir = _build_embed_model(cfg_redir, timeout_seconds=2.0)
            try:
                with self.assertRaises(Exception):
                    emb_redir.get_query_embedding("redirect test")
                self.assertEqual(redirect_hits, ["/redirect/embeddings"])
            finally:
                emb_redir._http_client.close()
        finally:
            server.shutdown()
            server.server_close()

        # 3) Legacy Tier2KnowledgeResponder (model_router=None) passes SSRF-safe httpx.Client
        #    to BOTH OpenAILikeEmbedding and OpenAILike, and close() closes both cleanly.
        idx_dir = Path(self.tmpdir.name) / "legacy_idx"
        idx_dir.mkdir()
        (idx_dir / "docstore.json").write_text("{}", encoding="utf-8")
        legacy_env = {
            "RAG_EMBEDDING_API_BASE": "https://embed.example.com/v1",
            "RAG_EMBEDDING_API_KEY": "sk-emb",
            "RAG_EMBEDDING_MODEL": "emb-model",
            "RAG_LLM_API_BASE": "https://llm.example.com/v1",
            "RAG_LLM_API_KEY": "sk-llm",
            "RAG_LLM_MODEL": "llm-model",
        }
        fake_index = MagicMock()
        fake_index.as_retriever.return_value = MagicMock()
        with (
            patch("support_backend.knowledge._configure_nltk_if_present"),
            patch("llama_index.core.StorageContext.from_defaults", return_value=MagicMock()),
            patch("llama_index.core.load_index_from_storage", return_value=fake_index),
        ):
            t2_legacy = Tier2KnowledgeResponder(index_dir=idx_dir, env=legacy_env, model_router=None)
        emb_client = t2_legacy._embed_model._http_client
        llm_client = t2_legacy._llm._http_client
        self.assertIsInstance(emb_client, httpx.Client)
        self.assertIsInstance(llm_client, httpx.Client)
        self.assertFalse(emb_client.follow_redirects)
        self.assertFalse(llm_client.follow_redirects)
        self.assertFalse(emb_client.is_closed)
        self.assertFalse(llm_client.is_closed)
        t2_legacy.close()
        self.assertTrue(emb_client.is_closed)
        self.assertTrue(llm_client.is_closed)

    def test_prepare_nltk_data_cache_populates_empty_or_partial_dir_and_rejects_symlink_or_unowned(self):
        import stat
        from support_backend.knowledge import KnowledgeError, _prepare_nltk_data_cache

        root = Path(self.tmpdir.name) / "nltk_cases"
        root.mkdir()

        # 1) Pre-existing EMPTY dir is populated with both resources and restrictive perms.
        empty_dir = root / "empty_cache"
        empty_dir.mkdir(mode=0o700)
        _prepare_nltk_data_cache(empty_dir)
        self.assertTrue((empty_dir / "corpora/stopwords/english").is_file())
        self.assertTrue((empty_dir / "tokenizers/punkt_tab/english").is_dir())
        self.assertEqual(stat.S_IMODE(empty_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((empty_dir / "corpora/stopwords/english").stat().st_mode), 0o600)

        # 2) Pre-existing PARTIAL dir (unrelated file + empty punkt_tab subdir) gets missing resources copied.
        partial_dir = root / "partial_cache"
        (partial_dir / "tokenizers/punkt_tab").mkdir(parents=True)
        marker = partial_dir / "keep_me.txt"
        marker.write_text("keep", encoding="utf-8")
        _prepare_nltk_data_cache(partial_dir)
        self.assertTrue(marker.is_file())
        self.assertTrue((partial_dir / "corpora/stopwords/english").is_file())
        self.assertTrue((partial_dir / "tokenizers/punkt_tab/english").is_dir())
        self.assertEqual(stat.S_IMODE((partial_dir / "corpora/stopwords").stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((partial_dir / "tokenizers/punkt_tab").stat().st_mode), 0o700)

        # 3) Symlink (both valid target and dangling) MUST be rejected with nltk_cache_unowned.
        sym_real = root / "sym_real"
        sym_real.symlink_to(empty_dir)
        with self.assertRaises(KnowledgeError) as ctx_sym1:
            _prepare_nltk_data_cache(sym_real)
        self.assertEqual(ctx_sym1.exception.code, "nltk_cache_unowned")

        sym_dangling = root / "sym_dangling"
        sym_dangling.symlink_to(root / "nonexistent_target")
        with self.assertRaises(KnowledgeError) as ctx_sym2:
            _prepare_nltk_data_cache(sym_dangling)
        self.assertEqual(ctx_sym2.exception.code, "nltk_cache_unowned")

        # 4) Existing directory whose st_uid != os.geteuid() MUST be rejected with nltk_cache_unowned.
        unowned_dir = root / "unowned_empty"
        unowned_dir.mkdir(mode=0o700)
        with patch("support_backend.knowledge.os.geteuid", return_value=os.geteuid() + 1):
            with self.assertRaises(KnowledgeError) as ctx_uid:
                _prepare_nltk_data_cache(unowned_dir)
        self.assertEqual(ctx_uid.exception.code, "nltk_cache_unowned")

    def test_reload_knowledge_index_respects_tier2_enabled_false(self):
        from unittest.mock import MagicMock

        root = Path(self.tmpdir.name)
        baseline_dir = root / "baseline_idx"
        runtime_dir = root / "runtime_idx"
        new_dir = root / "new_idx"
        for d in (baseline_dir, runtime_dir, new_dir):
            d.mkdir()
            (d / "docstore.json").write_text("{}", encoding="utf-8")

        store = SupportStore(self.db_path, merge_enabled=False)
        try:
            # Cold responder (knowledge_responder=None) with tier2_enabled=False
            responder = SupportResponder(
                store=store,
                preset_catalog=self.catalog,
                knowledge_responder=None,
                baseline_index_dir=baseline_dir,
                runtime_index_dir=runtime_dir,
                tier2_enabled=False,
            )
            with patch(
                "support_backend.responder.Tier2KnowledgeResponder",
                side_effect=AssertionError("Tier2KnowledgeResponder must not be constructed when tier2_enabled=False"),
            ):
                # Reloading baseline_dir preserves existing distinct runtime_index_dir.
                self.assertTrue(responder.reload_knowledge_index(baseline_dir))
                self.assertEqual(responder.runtime_index_dir, runtime_dir)
                self.assertIsNone(responder.knowledge_responder)

                # Reloading a new runtime dir updates runtime_index_dir without constructing Tier 2.
                self.assertTrue(responder.reload_knowledge_index(new_dir))
                self.assertEqual(responder.runtime_index_dir, new_dir)
                self.assertIsNone(responder.knowledge_responder)

            # Warm responder (existing stub knowledge_responder) with tier2_enabled=False also skips reload_from_dir.
            stub_t2 = MagicMock()
            responder.knowledge_responder = stub_t2
            self.assertTrue(responder.reload_knowledge_index(runtime_dir))
            self.assertEqual(responder.runtime_index_dir, runtime_dir)
            stub_t2.reload_from_dir.assert_not_called()
        finally:
            store.close()


class RagPresetAutoScanTests(unittest.TestCase):
    """Tier 2 (RAG) auto-replies can sediment 1. preset drafts when opted in."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.db_path = self.root / "rag_scan.db"
        self.catalog = PresetCatalog.from_corpus_dir(Path("rag-poc/corpus"))

    def tearDown(self):
        self.tmpdir.cleanup()

    @staticmethod
    def _fake_tier2(question: str, ctx: str, allow_clarify: bool) -> Tier2Result:
        return Tier2Result(
            outcome="answered",
            reply_text="东海岸静音舱请通过图书馆空间预约系统提前一天预约，凭校园卡刷卡进入。",
            short_conclusion="通过空间预约系统预约。",
            source_url="https://www.lib.stu.edu.cn/article-11.html",
            section_title="空间预约",
        )

    def _build_router(self, *, on_call=None, payload_fn=None):
        from support_backend.llm_client import UnifiedModelRouter
        from support_backend.model_config import SLOT_PRESET_WORKFLOW, ModelRegistry

        reg = ModelRegistry(self.root / "rag_scan_models.json", env={})
        reg.upsert_provider(
            provider_id="p_chat",
            name="Mock Chat",
            protocol="openai_chat",
            base_url="https://mock.example.com/v1",
            api_key="sk-mock-key-1234",
            enabled=True,
        )
        reg.upsert_model(
            {
                "id": "m_preset",
                "name": "Preset Model",
                "provider_id": "p_chat",
                "model_name": "mock-preset-llm",
                "capabilities": ["chat"],
                "enabled": True,
            }
        )
        reg.update_slots({SLOT_PRESET_WORKFLOW: {"primary": "m_preset", "fallbacks": []}})
        calls: list[str] = []

        def fake_chat_caller(*args, **kwargs) -> str:
            calls.append("called")
            if on_call is not None:
                on_call(*args, **kwargs)
            payload = (
                payload_fn(*args, **kwargs)
                if payload_fn is not None
                else {
                    "should_create_draft": True,
                    "mode": "create",
                    "target_preset_id": "",
                    "preset_id": "preset_east_coast_quiet_room",
                    "title": "东海岸静音舱预约",
                    "aliases": ["东海岸静音舱", "静音舱预约"],
                    "applicability": "适用于咨询东海岸校区静音舱预约方式。",
                    "body": "东海岸静音舱请通过图书馆空间预约系统提前一天预约，凭校园卡刷卡进入。",
                    "note": "RAG 自动命中沉淀",
                }
            )
            return json.dumps(payload, ensure_ascii=False)

        return UnifiedModelRouter(reg, chat_caller=fake_chat_caller), calls

    async def _drive_one_hit(self, pipeline, msg_id: str, reader: str, text: str) -> None:
        payload = {
            "to_user": "gh_lib",
            "from_user": reader,
            "msg_type": "text",
            "msg_id": msg_id,
            "content": text,
        }
        res = pipeline.ingest_sync(payload)
        await pipeline.process_ingest_side_effects(res, payload)

    def _scenario(self, *, enabled: bool, texts: list[tuple[str, str]]) -> list[str]:
        router, calls = self._build_router()
        store = SupportStore(self.db_path, merge_enabled=False)
        responder = SupportResponder(
            store=store,
            preset_catalog=self.catalog,
            knowledge_responder=FakeTier2Responder(self._fake_tier2),
            model_router=router,
            rag_preset_scan_enabled=enabled,
        )
        pipeline = SupportPipeline(store, auto_reply_enabled=False, triage_fn=responder.triage)
        pipeline.commit_handler = lambda outcome, plan: responder.apply_committed_plan(
            outcome, plan, deliver_reply_fn=pipeline.deliver_reply
        )

        async def scenario():
            await pipeline.start()
            try:
                for msg_id, text in texts:
                    await self._drive_one_hit(pipeline, msg_id, f"o_{msg_id}", text)
                await pipeline.wait_for_idle(timeout=2.0)
            finally:
                await pipeline.stop()
                store.close()

        asyncio.run(scenario())
        return calls

    def test_rag_hit_with_flag_creates_single_rag_auto_draft(self):
        calls = self._scenario(enabled=True, texts=[("r1", "东海岸静音舱怎么预约？开放到几点？")])
        self.assertEqual(len(calls), 1)
        verify = SupportStore(self.db_path, merge_enabled=False)
        try:
            drafts = verify.list_preset_drafts(status="draft", limit=50)
            self.assertEqual(len(drafts), 1)
            self.assertEqual(drafts[0]["created_by"], "rag_auto")
            self.assertEqual(drafts[0]["preset_id"], "preset_east_coast_quiet_room")
            self.assertIn("RAG 自动命中", drafts[0]["ai_generation_note"])
        finally:
            verify.close()

    def test_rag_hit_dedupes_repeated_question(self):
        calls = self._scenario(
            enabled=True,
            texts=[("r1", "东海岸静音舱怎么预约？开放到几点？"), ("r2", "东海岸静音舱怎么预约？开放到几点？")],
        )
        self.assertEqual(len(calls), 1)
        verify = SupportStore(self.db_path, merge_enabled=False)
        try:
            self.assertEqual(len(verify.list_preset_drafts(status="draft", limit=50)), 1)
        finally:
            verify.close()

    def test_rag_hit_flag_off_creates_no_draft(self):
        calls = self._scenario(enabled=False, texts=[("r1", "东海岸静音舱怎么预约？开放到几点？")])
        self.assertEqual(calls, [])
        verify = SupportStore(self.db_path, merge_enabled=False)
        try:
            self.assertEqual(verify.list_preset_drafts(status="draft", limit=50), [])
        finally:
            verify.close()

    def test_tier2_preset_scan_receives_raw_answer_after_outbound_footer(self):
        from support_backend.filters import classify_message
        from support_backend.responder import TriagePlan
        from support_backend.schema import FlushOutcome

        store = SupportStore(self.db_path, merge_enabled=False)
        try:
            question = "东海岸静音舱怎么预约？开放到几点？"
            payload = {"to_user": "gh_lib", "from_user": "o_scan_footer", "msg_type": "text", "msg_id": "scan-footer", "content": question}
            event = store.ingest_event(payload, classify_message("text", question))
            self.assertIsNotNone(event.batch)
            outcome = FlushOutcome(batch=event.batch, event_seqs=(event.seq,), route_stage="ready_for_triage")
            responder = SupportResponder(
                store=store,
                preset_catalog=self.catalog,
                rag_preset_scan_enabled=True,
            )
            responder.auto_learn_enabled = False
            raw_answer = "东海岸静音舱需提前预约。"
            delivered: list[dict[str, object]] = []
            scanned: list[dict[str, object]] = []

            async def fake_deliver(**kwargs):
                delivered.append(kwargs)
                return 1

            with patch.object(responder, "_schedule_rag_preset_scan", side_effect=lambda **kwargs: scanned.append(kwargs)):
                asyncio.run(
                    responder.apply_committed_plan(
                        _commit_ready_for_triage(store, outcome),
                        TriagePlan(
                            stage_path="tier2_short",
                            clarified_already=False,
                            combined_question=question,
                            reply_text=raw_answer,
                        ),
                        deliver_reply_fn=fake_deliver,
                    )
                )

            self.assertEqual(delivered[0]["content"], raw_answer + "\n\n" + SYSTEM_TEMPLATE_MAP["ai_disclosure"].default_body)
            self.assertEqual(scanned[0]["reply_text"], raw_answer)
        finally:
            store.close()

    def test_disclosure_reload_and_fixed_reply_boundary(self):
        from support_backend.filters import classify_message
        from support_backend.responder import TriagePlan
        from support_backend.schema import FlushOutcome
        from support_backend.templates import write_template_file

        store = SupportStore(self.db_path, merge_enabled=False)
        try:
            templates_dir = self.root / "templates"
            responder = SupportResponder(store=store, preset_catalog=self.catalog, templates_dir=templates_dir)
            responder.auto_learn_enabled = False
            footer = "新提" * 100
            write_template_file(templates_dir, template_id="ai_disclosure", title="AI 答复提示", body=footer)
            responder.reload_templates()
            delivered = []

            async def deliver(**kwargs):
                delivered.append(kwargs["content"])
                return 1

            for index, stage in enumerate(("tier2_short", "exact_alias")):
                question = f"测试问题{index}"
                payload = {"to_user": "gh_lib", "from_user": f"reader{index}", "msg_type": "text",
                           "msg_id": f"footer{index}", "content": question}
                event = store.ingest_event(payload, classify_message("text", question))
                outcome = FlushOutcome(batch=event.batch, event_seqs=(event.seq,), route_stage="ready_for_triage")
                asyncio.run(responder.apply_committed_plan(
                    _commit_ready_for_triage(store, outcome),
                    TriagePlan(stage_path=stage, clarified_already=False, combined_question=question,
                               reply_text="答" * 1000 if index == 0 else "固定回复"),
                    deliver_reply_fn=deliver,
                ))
            self.assertTrue(delivered[0].endswith("\n\n" + footer))
            self.assertTrue(delivered[0].startswith("答"))
            self.assertLessEqual(len(delivered[0].encode("utf-8")), 1800)
            self.assertEqual(delivered[1], "固定回复")
        finally:
            store.close()

    def test_rag_preset_scan_runs_after_delivery_and_survives_blocked_cancel_on_shutdown(self):
        events: list[str] = []
        scan_entered = threading.Event()
        scan_release = threading.Event()

        def slow_scan(*_args, **_kwargs) -> None:
            events.append("scan_entered")
            scan_entered.set()
            scan_release.wait(timeout=5.0)

        router, calls = self._build_router(on_call=slow_scan)
        store = SupportStore(self.db_path, merge_enabled=False)
        sent: list[tuple[str, str]] = []

        def fake_send(reader_id: str, content: str) -> dict:
            events.append("delivered")
            sent.append((reader_id, content))
            return {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 5}

        responder = SupportResponder(
            store=store,
            preset_catalog=self.catalog,
            knowledge_responder=FakeTier2Responder(self._fake_tier2),
            model_router=router,
            rag_preset_scan_enabled=True,
        )
        pipeline = SupportPipeline(
            store,
            send_text_fn=fake_send,
            auto_reply_enabled=True,
            triage_fn=responder.triage,
        )
        pipeline.commit_handler = lambda outcome, plan: responder.apply_committed_plan(
            outcome, plan, deliver_reply_fn=pipeline.deliver_reply
        )

        async def scenario() -> float:
            await pipeline.start()
            try:
                await self._drive_one_hit(pipeline, "r_block", "o_block", "东海岸静音舱怎么预约？开放到几点？")
                # Delivery and immediate task finish promptly even while preset scan is still blocked.
                await pipeline.wait_for_idle(timeout=1.0)
                self.assertEqual(len(sent), 1)
                self.assertEqual(sent[0][0], "o_block")
                self.assertTrue(await asyncio.to_thread(scan_entered.wait, 1.0))
                self.assertEqual(events[:2], ["delivered", "scan_entered"])

                t0 = time.monotonic()
                await pipeline.stop(drain_timeout_seconds=0.05)
                return time.monotonic() - t0
            finally:
                scan_release.set()
                await pipeline.stop(drain_timeout_seconds=0.05)
                store.close()

        stop_elapsed = asyncio.run(scenario())
        self.assertLess(stop_elapsed, 0.5)
        self.assertEqual(len(calls), 1)

        verify = SupportStore(self.db_path, merge_enabled=False)
        try:
            replies = verify.list_outbound_replies(limit=20)
            self.assertEqual(len(replies), 1)
            self.assertEqual(replies[0]["status"], "sent")
            self.assertEqual(replies[0]["reader_id"], "o_block")
            # Cancelled background scan must not write a ghost draft after shutdown cancellation.
            self.assertEqual(verify.list_preset_drafts(status="draft", limit=50), [])
        finally:
            verify.close()

    def test_rag_preset_scan_does_not_stall_followup_promotion_or_merge_flush_lock(self):
        scan_entered = threading.Event()
        scan_release = threading.Event()

        def slow_scan(*_args, **_kwargs) -> None:
            scan_entered.set()
            scan_release.wait(timeout=5.0)

        # Part A: immediate mode with max_preempts=0 -> queued follow-up batch promotes without waiting on scan.
        router_imm, _ = self._build_router(on_call=slow_scan)
        store_imm = SupportStore(self.db_path, merge_enabled=False, max_preempts=0)
        triage1_entered = threading.Event()
        triage1_release = threading.Event()
        sent_imm: list[tuple[str, str]] = []

        def controlled_tier2(question: str, ctx: str, allow_clarify: bool) -> Tier2Result:
            if "第一条" in question:
                triage1_entered.set()
                triage1_release.wait(timeout=5.0)
            return self._fake_tier2(question, ctx, allow_clarify)

        responder_imm = SupportResponder(
            store=store_imm,
            preset_catalog=self.catalog,
            knowledge_responder=FakeTier2Responder(controlled_tier2),
            model_router=router_imm,
            rag_preset_scan_enabled=True,
        )
        pipeline_imm = SupportPipeline(
            store_imm,
            send_text_fn=lambda rid, txt: (sent_imm.append((rid, txt)) or {"ok": True, "errcode": 0, "errmsg": "ok"}),
            auto_reply_enabled=True,
            triage_fn=responder_imm.triage,
        )
        pipeline_imm.commit_handler = lambda outcome, plan: responder_imm.apply_committed_plan(
            outcome, plan, deliver_reply_fn=pipeline_imm.deliver_reply
        )

        async def run_immediate() -> None:
            await pipeline_imm.start()
            try:
                await self._drive_one_hit(pipeline_imm, "q1", "o_same", "东海岸静音舱怎么预约？第一条")
                self.assertTrue(await asyncio.to_thread(triage1_entered.wait, 1.0))
                # Second message for same reader is queued behind batch 1 (max_preempts=0).
                await self._drive_one_hit(pipeline_imm, "q2", "o_same", "东海岸静音舱开放到几点？第二条")
                triage1_release.set()
                # Both batch 1 and promoted batch 2 must finish while batch 1's preset scan stays blocked.
                await pipeline_imm.wait_for_idle(timeout=1.0)
                self.assertTrue(await asyncio.to_thread(scan_entered.wait, 1.0))
                self.assertEqual(len(sent_imm), 2)
                self.assertFalse(scan_release.is_set())
            finally:
                await pipeline_imm.stop(drain_timeout_seconds=0.05)
                scan_release.set()
                store_imm.close()

        asyncio.run(run_immediate())

        # Part B: debounce/merge mode -> flush_due_now releases _flush_lock while preset scan is blocked.
        merge_entered = threading.Event()
        merge_release = threading.Event()

        def slow_merge_scan(*_args, **_kwargs) -> None:
            merge_entered.set()
            merge_release.wait(timeout=5.0)

        router_m, _ = self._build_router(on_call=slow_merge_scan)
        clock = [1000.0]
        store_m = SupportStore(
            self.root / "merge_scan.db",
            merge_enabled=True,
            quiet_seconds=1.0,
            max_wait_seconds=2.0,
            clock=lambda: clock[0],
        )
        sent_m: list[str] = []
        responder_m = SupportResponder(
            store=store_m,
            preset_catalog=self.catalog,
            knowledge_responder=FakeTier2Responder(self._fake_tier2),
            model_router=router_m,
            rag_preset_scan_enabled=True,
        )
        pipeline_m = SupportPipeline(
            store_m,
            send_text_fn=lambda rid, _txt: (sent_m.append(rid) or {"ok": True, "errcode": 0, "errmsg": "ok"}),
            auto_reply_enabled=True,
            triage_fn=responder_m.triage,
            poll_interval_seconds=10.0,
        )
        pipeline_m.commit_handler = lambda outcome, plan: responder_m.apply_committed_plan(
            outcome, plan, deliver_reply_fn=pipeline_m.deliver_reply
        )

        async def run_merge() -> None:
            await pipeline_m.start()
            try:
                await self._drive_one_hit(pipeline_m, "m1", "o_m1", "东海岸静音舱怎么预约？")
                clock[0] += 5.0
                flushed1 = await asyncio.wait_for(pipeline_m.flush_due_now(), timeout=1.0)
                self.assertEqual(len(flushed1), 1)
                self.assertEqual(sent_m, ["o_m1"])
                self.assertTrue(await asyncio.to_thread(merge_entered.wait, 1.0))
                # _flush_lock is free even while reader 1's preset scan is still blocked.
                await self._drive_one_hit(pipeline_m, "m2", "o_m2", "东海岸静音舱开放到几点？")
                clock[0] += 5.0
                flushed2 = await asyncio.wait_for(pipeline_m.flush_due_now(), timeout=1.0)
                self.assertEqual(len(flushed2), 1)
                self.assertEqual(sent_m, ["o_m1", "o_m2"])
                self.assertFalse(merge_release.is_set())
            finally:
                await pipeline_m.stop(drain_timeout_seconds=0.05)
                merge_release.set()
                store_m.close()

        asyncio.run(run_merge())

    def test_rag_hit_does_not_recreate_rejected_published_or_beyond_100_drafts(self):
        question_rejected = "东海岸静音舱怎么预约？开放到几点？"
        question_published = "图书馆寒假借书期限怎么计算？"
        router, calls = self._build_router()
        store = SupportStore(self.db_path, merge_enabled=False)
        responder = SupportResponder(
            store=store,
            preset_catalog=self.catalog,
            knowledge_responder=FakeTier2Responder(self._fake_tier2),
            model_router=router,
            rag_preset_scan_enabled=True,
        )
        pipeline = SupportPipeline(store, auto_reply_enabled=False, triage_fn=responder.triage)
        pipeline.commit_handler = lambda outcome, plan: responder.apply_committed_plan(
            outcome, plan, deliver_reply_fn=pipeline.deliver_reply
        )

        async def run_hits(items: list[tuple[str, str]]) -> None:
            await pipeline.start()
            try:
                for msg_id, text in items:
                    await self._drive_one_hit(pipeline, msg_id, f"o_{msg_id}", text)
                await pipeline.wait_for_idle(timeout=2.0)
            finally:
                await pipeline.stop()

        try:
            # 1) First RAG hit creates a draft; librarian rejects it.
            asyncio.run(run_hits([("rej_1", question_rejected)]))
            self.assertEqual(len(calls), 1)
            drafts = store.list_preset_drafts(status="draft", limit=50)
            self.assertEqual(len(drafts), 1)
            rejected = store.reject_preset_draft(
                drafts[0]["draft_id"], reviewed_by="librarian", reason="时效通知不入预设"
            )
            self.assertIsNotNone(rejected)

            # 2) Insert >100 newer unrelated drafts so the rejected row falls beyond LIMIT 100.
            for idx in range(105):
                store.create_preset_draft(
                    source_question=f"无关占位问题编号 {idx}",
                    staff_reply="占位回复内容用于测试超过一百条草稿的去重能力。",
                    preset_id=f"preset_filler_{idx}",
                    title=f"占位模板 {idx}",
                    aliases=[f"占位问题{idx}"],
                    body="占位模板正文内容。",
                    created_by="seed",
                )

            # 3) Subsequent RAG hit (with trailing punctuation variance) must NOT call LLM or resurrect draft.
            asyncio.run(run_hits([("rej_2", "东海岸静音舱怎么预约？开放到几点")]))
            self.assertEqual(len(calls), 1)
            self.assertEqual(store.count_preset_drafts_by_status()["rejected"], 1)
            self.assertEqual(store.count_preset_drafts_by_status()["draft"], 105)

            # 4) Published draft must likewise not be re-created on subsequent identical RAG hits.
            asyncio.run(run_hits([("pub_1", question_published)]))
            self.assertEqual(len(calls), 2)
            newest_draft = store.list_preset_drafts(status="draft", limit=1)[0]
            self.assertEqual(newest_draft["source_question"], question_published)
            self.assertIsNotNone(store.mark_preset_draft_published(newest_draft["draft_id"], reviewed_by="admin"))

            asyncio.run(run_hits([("pub_2", "图书馆寒假借书期限怎么计算")]))
            self.assertEqual(len(calls), 2)
            self.assertEqual(store.count_preset_drafts_by_status()["published"], 1)
            self.assertEqual(store.count_preset_drafts_by_status()["draft"], 105)
        finally:
            store.close()

    def test_concurrent_slow_rag_hits_coalesce_to_single_llm_call_and_draft(self):
        from support_backend.preset_workflow import maybe_scan_preset_draft

        first_entered = threading.Event()
        release_llm = threading.Event()

        def slow_llm(*_args, **_kwargs) -> None:
            first_entered.set()
            release_llm.wait(timeout=5.0)

        router, calls = self._build_router(on_call=slow_llm)
        store = SupportStore(self.db_path, merge_enabled=False)
        responder = SupportResponder(
            store=store,
            preset_catalog=self.catalog,
            knowledge_responder=FakeTier2Responder(self._fake_tier2),
            model_router=router,
            rag_preset_scan_enabled=True,
        )
        pipeline = SupportPipeline(
            store,
            auto_reply_enabled=False,
            triage_fn=responder.triage,
            max_concurrent_triage=4,
        )
        pipeline.commit_handler = lambda outcome, plan: responder.apply_committed_plan(
            outcome, plan, deliver_reply_fn=pipeline.deliver_reply
        )

        variants = [
            ("c1", "东海岸静音舱怎么预约？开放到几点？"),
            ("c2", "东海岸静音舱怎么预约？开放到几点！"),
            ("c3", "  东海岸静音舱怎么预约？开放到几点  "),
            ("c4", "东海岸静音舱怎么预约？开放到几点？"),
        ]

        async def scenario() -> None:
            await pipeline.start()
            try:
                await asyncio.gather(
                    *(
                        self._drive_one_hit(pipeline, msg_id, f"o_{msg_id}", text)
                        for msg_id, text in variants
                    )
                )
                await pipeline.wait_for_idle(timeout=2.0)
                self.assertTrue(await asyncio.to_thread(first_entered.wait, 2.0))
                # Wait until the 3 duplicate tasks coalesce and exit while the 1st call is still in flight.
                deadline = time.monotonic() + 2.0
                while len(responder._preset_scan_tasks) > 1 and time.monotonic() < deadline:
                    await asyncio.sleep(0.01)
                self.assertEqual(len(responder._preset_scan_tasks), 1)
                release_llm.set()
            finally:
                release_llm.set()
                await pipeline.stop()

        try:
            asyncio.run(scenario())
            self.assertEqual(len(calls), 1)
            self.assertEqual(len(store.list_outbound_replies(limit=20)), 4)
            drafts = store.list_preset_drafts(status="draft", limit=50)
            self.assertEqual(len(drafts), 1)

            # Store-level TOCTOU re-check: if a matching row is inserted during LLM execution, skip insert.
            raced_q = "电子资源校外访问 VPN 怎么登录？"

            def racing_llm(_sys: str, _usr: str) -> dict:
                store.create_preset_draft(
                    source_question=raced_q,
                    staff_reply="通过学校 VPN 或 CARSI 登录后即可访问图书馆电子资源。",
                    preset_id="preset_vpn_existing",
                    title="校外访问电子资源",
                    aliases=["校外访问"],
                    body="通过学校 VPN 或 CARSI 登录后即可访问图书馆电子资源。",
                    created_by="librarian_manual",
                )
                return {
                    "should_create_draft": True,
                    "mode": "create",
                    "target_preset_id": "",
                    "preset_id": "preset_vpn_dup",
                    "title": "校外访问电子资源重复",
                    "aliases": ["VPN登录"],
                    "applicability": "适用于校外访问电子资源咨询。",
                    "body": "通过学校 VPN 或 CARSI 登录后即可访问图书馆电子资源。",
                    "note": "并发竞态测试",
                }

            created = maybe_scan_preset_draft(
                store=store,
                catalog=self.catalog,
                question=raced_q,
                staff_reply="通过学校 VPN 或 CARSI 登录后即可访问图书馆电子资源。",
                created_by="rag_auto",
                source_question_key=normalize_alias_text(raced_q),
                llm_fn=racing_llm,
            )
            self.assertFalse(created)
            vpn_drafts = [
                d for d in store.list_preset_drafts(status="draft", limit=50)
                if d["source_question"] == raced_q
            ]
            self.assertEqual(len(vpn_drafts), 1)
            self.assertEqual(vpn_drafts[0]["preset_id"], "preset_vpn_existing")
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
