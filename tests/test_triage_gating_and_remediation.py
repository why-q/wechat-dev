"""Tests for Tier 1b feedback route, tiered route_confidence gating, and admin/inbox remediation loops."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from pathlib import Path
import re
import tempfile
from types import SimpleNamespace
import unittest
from urllib.parse import urlencode, urlsplit

from fastapi import FastAPI

from support_backend import (
    DEFAULT_ROUTE_CLARIFY_MIN_CONFIDENCE,
    DEFAULT_ROUTE_DIRECT_MIN_CONFIDENCE,
    DEFAULT_ROUTE_EMERGENCY_MIN_CONFIDENCE,
    DEFAULT_ROUTE_FEEDBACK_MIN_CONFIDENCE,
    DEFAULT_ROUTE_PRESET_MIN_CONFIDENCE,
    PresetCatalog,
    SupportPipeline,
    SupportResponder,
    SupportStore,
    Tier2Result,
)
from support_backend.auth import PERM_CLOSE_CASE, PERM_REPLY_READER, PERM_VIEW_WORKBENCH
from support_backend.dashboard import create_dashboard_router
from support_backend.db import FlushOutcome
from support_backend.decision_client import DecisionAnswer
from support_backend.eval_export import export_eval_candidates
from support_backend.eval_schema import (
    EvalCase,
    load_eval_cases,
    map_pipeline_outcome_to_action,
    run_deterministic_eval,
)
from support_backend.filters import FEEDBACK_RECEIVED_REPLY, GREETING_REPLY, classify_message
from support_backend.responder import UNKNOWN_SCOPE_TEMPLATE_REPLY, VAGUE_COMPLAINT_REPLY


class _ASGIClient:
    def __init__(self, app: FastAPI):
        self.app = app

    def request(
        self,
        method: str,
        target: str,
        *,
        body: bytes = b"",
        headers: dict[str, str] | None = None,
        scheme: str = "https",
    ) -> SimpleNamespace:
        parsed = urlsplit(target)
        path = parsed.path or "/"
        provided = {name.lower(): value for name, value in (headers or {}).items()}
        raw_headers = []
        if "host" not in provided:
            raw_headers.append((b"host", b"dashboard.example"))
        raw_headers.extend(
            (name.encode("ascii"), value.encode("utf-8"))
            for name, value in provided.items()
        )
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": method,
            "scheme": scheme,
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": parsed.query.encode("ascii"),
            "root_path": "",
            "headers": raw_headers,
            "client": ("127.0.0.1", 12345),
            "server": ("dashboard.example", 443 if scheme == "https" else 80),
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

        asyncio.run(self.app(scope, receive, send))
        response_headers: dict[str, str] = {}
        for key, value in response_start.get("headers", []):
            response_headers[key.decode("latin-1").lower()] = value.decode("latin-1")
        return SimpleNamespace(
            status_code=response_start["status"],
            headers=response_headers,
            text=response_body.decode("utf-8", errors="replace"),
        )


def _basic_auth(username: str, password: str) -> dict[str, str]:
    token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return {"authorization": f"Basic {token}"}


class _StaticDecisionClient:
    def __init__(
        self,
        route: str,
        *,
        route_conf: float | None = 0.9,
        preset_id: str = "none",
        preset_conf: float | None = 0.99,
        protocol: str = "systemone",
    ) -> None:
        self.route = route
        self.route_conf = route_conf
        self.preset_id = preset_id
        self.preset_conf = preset_conf
        self.protocol = protocol

    def evaluate(self, *, state, questions):
        return (
            {
                "route": DecisionAnswer(
                    choice=self.route,
                    confidence=self.route_conf,
                    protocol=self.protocol,
                ),
                "preset_id": DecisionAnswer(
                    choice=self.preset_id,
                    confidence=self.preset_conf,
                    protocol=self.protocol,
                ),
            },
            12,
        )


class _FakeTier2:
    def __init__(self, outcome: str = "unsupported", reply: str = "") -> None:
        self.outcome = outcome
        self.reply = reply
        self.calls: list[str] = []

    def query(self, question: str, *, clarification_context: str = "", allow_clarify: bool = True) -> Tier2Result:
        self.calls.append(question)
        return Tier2Result(
            outcome=self.outcome,
            reply_text=self.reply,
            source_url="https://www.lib.stu.edu.cn/test.html" if self.outcome == "answered" else "",
            section_title="测试章节" if self.outcome == "answered" else "",
        )


class Tier1FeedbackAndGatingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.catalog = PresetCatalog.from_corpus_dir(Path("rag-poc/corpus"))

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def _ingest_question(self, store: SupportStore, text: str, msg_id: str = "m1"):
        return store.ingest_event(
            {
                "to_user": "gh_lib",
                "from_user": "o_reader_1",
                "msg_type": "text",
                "msg_id": msg_id,
                "content": text,
                "create_time": "1800000000",
            },
            classify_message("text", text),
        )

    def test_tier1_feedback_route_records_feedback_and_delivers_receipt(self):
        store = SupportStore(self.root / "fb.db", clock=lambda: 1_800_000_000.0)
        try:
            colloquial_msg = (
                "hello不知道有没有管理员可以看到，12月大四同学考研考公，"
                "我看其他学校都有把闭馆音乐更换，不知道我们学校有没有机会也换一下闭馆音乐"
            )
            self.assertEqual(classify_message("text", colloquial_msg).category, "question")

            responder = SupportResponder(
                store=store,
                preset_catalog=self.catalog,
                decision_client=_StaticDecisionClient(
                    "feedback",
                    route_conf=0.84,
                    preset_id="none",
                    preset_conf=0.99,
                ),
                knowledge_responder=_FakeTier2("unsupported"),
            )
            res = self._ingest_question(store, colloquial_msg, "fb1")
            outcome = store.flush_batch(res.batch.batch_id)
            self.assertIsNotNone(outcome)
            self.assertEqual(outcome.batch.merged_text, colloquial_msg)
            plan = asyncio.run(responder.triage(outcome))
            self.assertEqual(plan.stage_path, "decision_feedback")
            self.assertEqual(plan.trigger_kind, "feedback")
            self.assertEqual(plan.decision_route, "feedback")
            self.assertAlmostEqual(plan.decision_confidence or 0.0, 0.84, places=3)
            self.assertTrue(plan.record_feedback)
            self.assertFalse(plan.create_staff_todo)
            self.assertEqual(plan.reply_text, FEEDBACK_RECEIVED_REPLY)

            delivered: list[dict[str, object]] = []

            async def _deliver(**kwargs):
                delivered.append(kwargs)
                return store.record_outbound_reply(
                    account_id=str(kwargs["account_id"]),
                    reader_id=str(kwargs["reader_id"]),
                    trigger_kind=str(kwargs["trigger_kind"]),
                    trigger_ref_id=kwargs["trigger_ref_id"],
                    content=str(kwargs["content"]),
                    delivery_mode="shadow",
                    status="shadow",
                )

            asyncio.run(responder.apply_committed_plan(outcome, plan, deliver_reply_fn=_deliver))
            self.assertEqual(len(delivered), 1)
            self.assertEqual(delivered[0]["trigger_kind"], "feedback")
            fb_id = int(delivered[0]["trigger_ref_id"])
            self.assertGreater(fb_id, 0)

            inbox_rows = store.list_librarian_inbox(limit=10)
            self.assertEqual(len(inbox_rows), 1)
            self.assertEqual(inbox_rows[0]["feedback_id"], fb_id)
            self.assertEqual(len(inbox_rows[0]["auto_replies"]), 1)
            self.assertEqual(inbox_rows[0]["auto_replies"][0]["trigger_kind"], "feedback")
        finally:
            store.close()

    def test_tiered_confidence_gates_and_decision_confidence_fix(self):
        store = SupportStore(self.root / "gates.db", clock=lambda: 1_800_000_000.0)
        try:
            # 1. vague_complaint / unknown / greeting below 0.65 degrade to Tier 2 RAG (and fallback staff when unsupported).
            for route in ("vague_complaint", "unknown", "greeting"):
                tier2 = _FakeTier2("unsupported")
                responder = SupportResponder(
                    store=store,
                    preset_catalog=self.catalog,
                    decision_client=_StaticDecisionClient(route, route_conf=0.22, preset_conf=0.99),
                    knowledge_responder=tier2,
                )
                res = self._ingest_question(store, f"测试低置信度 {route}", f"low_{route}")
                plan = asyncio.run(
                    responder.triage(FlushOutcome(batch=res.batch, event_seqs=(res.seq,), route_stage="ready_for_triage"))
                )
                self.assertEqual(len(tier2.calls), 1)
                self.assertEqual(plan.stage_path, "tier2_fallback")
                self.assertAlmostEqual(plan.decision_confidence or 0.0, 0.22, places=3)

            # 2. feedback below 0.60 degrades to Tier 2; >= 0.60 routes to decision_feedback.
            tier2_fb = _FakeTier2("unsupported")
            responder_fb = SupportResponder(
                store=store,
                preset_catalog=self.catalog,
                decision_client=_StaticDecisionClient("feedback", route_conf=0.55, preset_conf=0.99),
                knowledge_responder=tier2_fb,
            )
            res_fb = self._ingest_question(store, "希望更换闭馆音乐", "fb_low")
            low_fb_plan = asyncio.run(
                responder_fb.triage(FlushOutcome(batch=res_fb.batch, event_seqs=(res_fb.seq,), route_stage="ready_for_triage"))
            )
            self.assertEqual(low_fb_plan.stage_path, "tier2_fallback")
            self.assertEqual(len(tier2_fb.calls), 1)

            # 3. public_qa + preset requires BOTH route_confidence >= 0.60 AND preset_confidence >= 0.65.
            tier2_pr = _FakeTier2("answered", "检索回答正文")
            responder_pr = SupportResponder(
                store=store,
                preset_catalog=self.catalog,
                decision_client=_StaticDecisionClient(
                    "public_qa",
                    route_conf=0.50,
                    preset_id="preset_opening_hours",
                    preset_conf=0.98,
                ),
                knowledge_responder=tier2_pr,
            )
            res_pr = self._ingest_question(store, "开馆时间", "pr_low")
            low_pr_plan = asyncio.run(
                responder_pr.triage(FlushOutcome(batch=res_pr.batch, event_seqs=(res_pr.seq,), route_stage="ready_for_triage"))
            )
            self.assertEqual(low_pr_plan.stage_path, "tier2_short")
            self.assertEqual(len(tier2_pr.calls), 1)

            # 4. clarify below 0.40 degrades to decision_staff with route_confidence recorded; >= 0.40 stays decision_clarify.
            responder_cl_low = SupportResponder(
                store=store,
                preset_catalog=self.catalog,
                decision_client=_StaticDecisionClient("clarify", route_conf=0.35, preset_conf=0.99),
                knowledge_responder=_FakeTier2("unsupported"),
            )
            res_cl = self._ingest_question(store, "预约", "cl_low")
            cl_low_plan = asyncio.run(
                responder_cl_low.triage(FlushOutcome(batch=res_cl.batch, event_seqs=(res_cl.seq,), route_stage="ready_for_triage"))
            )
            self.assertEqual(cl_low_plan.stage_path, "decision_staff")
            self.assertTrue(cl_low_plan.create_staff_todo)
            self.assertAlmostEqual(cl_low_plan.decision_confidence or 0.0, 0.35, places=3)

            responder_cl_ok = SupportResponder(
                store=store,
                preset_catalog=self.catalog,
                decision_client=_StaticDecisionClient("clarify", route_conf=0.47, preset_conf=0.99),
                knowledge_responder=_FakeTier2("unsupported"),
            )
            cl_ok_plan = asyncio.run(
                responder_cl_ok.triage(FlushOutcome(batch=res_cl.batch, event_seqs=(res_cl.seq,), route_stage="ready_for_triage"))
            )
            self.assertEqual(cl_ok_plan.stage_path, "decision_clarify")
            self.assertAlmostEqual(cl_ok_plan.decision_confidence or 0.0, 0.47, places=3)

            # 5. emergency below 0.35 degrades to ordinary staff_todo (NEVER dropped!).
            responder_emg_low = SupportResponder(
                store=store,
                preset_catalog=self.catalog,
                decision_client=_StaticDecisionClient("emergency", route_conf=0.28, preset_conf=0.99),
                knowledge_responder=_FakeTier2("unsupported"),
            )
            res_emg = self._ingest_question(store, "好像有点怪声", "emg_low")
            emg_low_plan = asyncio.run(
                responder_emg_low.triage(FlushOutcome(batch=res_emg.batch, event_seqs=(res_emg.seq,), route_stage="ready_for_triage"))
            )
            self.assertEqual(emg_low_plan.stage_path, "decision_staff")
            self.assertEqual(emg_low_plan.staff_case_kind, "staff_todo")
            self.assertTrue(emg_low_plan.create_staff_todo)

            # 6. route_confidence=None (OpenAI chat/responses fallback) passes direct gates without false block.
            responder_none = SupportResponder(
                store=store,
                preset_catalog=self.catalog,
                decision_client=_StaticDecisionClient(
                    "vague_complaint", route_conf=None, preset_conf=None, protocol="openai_chat",
                ),
                knowledge_responder=_FakeTier2("unsupported"),
            )
            res_none = self._ingest_question(store, "空调太热了", "none_conf")
            none_plan = asyncio.run(
                responder_none.triage(FlushOutcome(batch=res_none.batch, event_seqs=(res_none.seq,), route_stage="ready_for_triage"))
            )
            self.assertEqual(none_plan.stage_path, "decision_vague_complaint")
            self.assertEqual(none_plan.reply_text, VAGUE_COMPLAINT_REPLY)

            # Verify default threshold constants match expected values.
            self.assertEqual(DEFAULT_ROUTE_DIRECT_MIN_CONFIDENCE, 0.65)
            self.assertEqual(DEFAULT_ROUTE_FEEDBACK_MIN_CONFIDENCE, 0.60)
            self.assertEqual(DEFAULT_ROUTE_PRESET_MIN_CONFIDENCE, 0.60)
            self.assertEqual(DEFAULT_ROUTE_CLARIFY_MIN_CONFIDENCE, 0.40)
            self.assertEqual(DEFAULT_ROUTE_EMERGENCY_MIN_CONFIDENCE, 0.35)
        finally:
            store.close()

    def test_invalid_and_unscored_confidence_cannot_trigger_systemone_routes(self):
        store = SupportStore(self.root / "invalid-gates.db", clock=lambda: 1_800_000_000.0)
        try:
            for idx, (route, confidence, protocol, expected) in enumerate((
                ("emergency", 2.0, "systemone", "decision_staff"),
                ("emergency", None, "systemone", "decision_staff"),
                ("emergency", True, "systemone", "decision_staff"),
                ("emergency", DEFAULT_ROUTE_EMERGENCY_MIN_CONFIDENCE, "systemone", "decision_emergency"),
                ("feedback", 2.0, "systemone", "tier2_fallback"),
                ("greeting", 2.0, "systemone", "tier2_fallback"),
                ("greeting", None, "systemone", "tier2_fallback"),
                ("greeting", None, "openai_responses", "decision_greeting"),
            )):
                with self.subTest(route=route, confidence=confidence, protocol=protocol):
                    responder = SupportResponder(
                        store=store,
                        preset_catalog=self.catalog,
                        decision_client=_StaticDecisionClient(route, route_conf=confidence, protocol=protocol),
                        knowledge_responder=_FakeTier2("unsupported"),
                    )
                    res = self._ingest_question(store, "测试一般咨询问题", f"invalid_conf_{idx}")
                    plan = asyncio.run(
                        responder.triage(FlushOutcome(batch=res.batch, event_seqs=(res.seq,), route_stage="ready_for_triage"))
                    )
                    self.assertEqual(plan.stage_path, expected)
        finally:
            store.close()


class RemediationAndEvalLoopTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.now = 1_800_000_000.0
        self.store = SupportStore(self.root / "remediate.db", clock=lambda: self.now)
        self.catalog = PresetCatalog.from_corpus_dir(Path("rag-poc/corpus"))
        self.responder = SupportResponder(
            store=self.store,
            preset_catalog=self.catalog,
            knowledge_responder=None,
        )
        self.sent_replies: list[tuple[str, str]] = []

        def _send_reply(reader_id: str, content: str):
            self.sent_replies.append((reader_id, content))
            return {"ok": True, "errcode": 0, "errmsg": "ok", "mode": "direct_https"}

        self.pipeline = SupportPipeline(
            store=self.store,
            responder=self.responder,
            auto_reply_enabled=True,
            send_text_fn=_send_reply,
        )
        self.store.create_dashboard_user(
            username="lib_closer",
            password="close-only-password",
            department="circulation",
            role="librarian",
            permissions=[PERM_VIEW_WORKBENCH, PERM_CLOSE_CASE],
        )
        self.store.create_dashboard_user(
            username="lib_full",
            password="full-lib-password",
            department="circulation",
            role="librarian",
            permissions=[PERM_VIEW_WORKBENCH, PERM_CLOSE_CASE, PERM_REPLY_READER],
        )
        self.app = FastAPI()
        self.app.state.support_pipeline = self.pipeline
        self.app.state.support_store = self.store
        self.app.state.support_responder = self.responder
        self.app.include_router(
            create_dashboard_router(
                admin_password="admin-test-password",
                librarian_password="lib-test-password",
                public_origin="https://dashboard.example",
            )
        )
        self.client = _ASGIClient(self.app)
        self.admin_headers = {
            **_basic_auth("admin", "admin-test-password"),
            "origin": "https://dashboard.example",
        }
        self.closer_headers = {
            **_basic_auth("lib_closer", "close-only-password"),
            "origin": "https://dashboard.example",
        }
        self.full_lib_headers = {
            **_basic_auth("lib_full", "full-lib-password"),
            "origin": "https://dashboard.example",
        }

    def tearDown(self) -> None:
        self.store.close()
        self.tmpdir.cleanup()

    def _seed_triage_run(self, text: str, msg_id: str, *, stage_path: str = "decision_vague_complaint", route: str = "vague_complaint", conf: float = 0.22):
        res = self.store.ingest_event(
            {
                "to_user": "gh_lib",
                "from_user": f"o_reader_{msg_id}",
                "msg_type": "text",
                "msg_id": msg_id,
                "content": text,
                "create_time": "1800000000",
            },
            classify_message("text", text),
        )
        outcome = self.store.flush_batch(res.batch.batch_id)
        self.assertIsNotNone(outcome)
        self.assertEqual(outcome.batch.merged_text, text)
        run_id = self.store.record_triage_run(
            batch_id=res.batch.batch_id,
            account_id="gh_lib",
            reader_id=f"o_reader_{msg_id}",
            generation=1,
            clarified_already=False,
            stage_path=stage_path,
            decision_route=route,
            decision_preset_id="none",
            decision_confidence=conf,
            decision_duration_ms=420,
            reply_preview=VAGUE_COMPLAINT_REPLY,
        )
        return res.seq, res.batch.batch_id, run_id

    def test_admin_triage_remediation_to_feedback_to_staff_and_learn_rule(self):
        long_text = "hello不知道有没有管理员可以看到，12月大四同学考研考公，希望能换一下闭馆音乐"
        seq1, _, run1 = self._seed_triage_run(long_text, "r1")
        short_text = "请问几点关馆门"
        seq2, _, run2 = self._seed_triage_run(short_text, "r2", stage_path="decision_unknown_fallback", route="unknown", conf=0.68)

        # Admin page renders expanded feedback options, remediation buttons, and learn-rule drawer.
        page = self.client.request("GET", "/dashboard/admin", headers=self.admin_headers)
        self.assertEqual(page.status_code, 200)
        self.assertIn(f"/dashboard/admin/triage/{run1}/to-feedback", page.text)
        self.assertIn(f"/dashboard/admin/triage/{run1}/to-staff", page.text)
        self.assertIn(f"/dashboard/admin/triage/{run1}/learn-rule", page.text)
        self.assertIn(f"/dashboard/librarian?view=inbox#inbox-{seq1}", page.text)
        self.assertIn('value="feedback"', page.text)
        self.assertIn('value="vague_complaint"', page.text)

        # Long phrase (>18 chars) is blocked by learn-rule guardrails with human-readable notice.
        blk = self.client.request(
            "POST",
            f"/dashboard/admin/triage/{run1}/learn-rule",
            body=urlencode({"pattern": long_text[:32], "target": "greeting:greeting"}).encode("utf-8"),
            headers={**self.admin_headers, "content-type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(blk.status_code, 303)
        self.assertIn("result=triage-learn-blocked", blk.headers["location"])
        self.assertIn("reason=too_long", blk.headers["location"])
        blk_page = self.client.request("GET", blk.headers["location"], headers=self.admin_headers)
        self.assertIn("超过 18 字长句不适合沉淀为精确触发词", blk_page.text)

        # Convert run1 to feedback_records idempotently + upserts triage_feedback(expected_route="feedback").
        to_fb = self.client.request(
            "POST",
            f"/dashboard/admin/triage/{run1}/to-feedback",
            body=b"",
            headers={**self.admin_headers, "content-type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(to_fb.status_code, 303)
        self.assertIn("result=triage-to-feedback", to_fb.headers["location"])
        run1_detail = self.store.get_triage_run(run1)
        self.assertIsNotNone(run1_detail["feedback_id"])
        self.assertEqual(run1_detail["audit_feedback"]["expected_route"], "feedback")
        self.assertEqual(
            self.store.dashboard_librarian_analytics()["recent_feedbacks"][0]["content"],
            long_text,
        )

        # Short phrase passes guardrails, activates learned rule, reloads matcher, and records triage_feedback.
        lr_ok = self.client.request(
            "POST",
            f"/dashboard/admin/triage/{run2}/learn-rule",
            body=urlencode({"pattern": short_text, "target": "preset:preset_opening_hours"}).encode("utf-8"),
            headers={**self.admin_headers, "content-type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(lr_ok.status_code, 303)
        self.assertIn("result=triage-rule-learned", lr_ok.headers["location"])
        self.assertIsNotNone(self.responder.learned_rule_matcher.match_tier1(short_text))
        run2_detail = self.store.get_triage_run(run2)
        self.assertEqual(run2_detail["audit_feedback"]["expected_route"], "tier1_preset")

        # Escalate run2 to staff case.
        to_staff = self.client.request(
            "POST",
            f"/dashboard/admin/triage/{run2}/to-staff",
            body=b"",
            headers={**self.admin_headers, "content-type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(to_staff.status_code, 303)
        self.assertIn("result=triage-to-staff", to_staff.headers["location"])
        run2_after = self.store.get_triage_run(run2)
        self.assertIsNotNone(run2_after["staff_case_id"])
        self.assertEqual(run2_after["audit_feedback"]["expected_route"], "staff_action")

        # Confirm eval_export picks up triage_feedback and sets preferred suggested_action.
        out_jsonl = self.root / "candidates.jsonl"
        summary = export_eval_candidates(
            db_path=self.root / "remediate.db",
            out_path=out_jsonl,
            days=7,
            limit=50,
            now_epoch=self.now,
        )
        self.assertGreaterEqual(summary["source_breakdown"]["triage_feedback"], 2)
        exported = [json.loads(line) for line in out_jsonl.read_text(encoding="utf-8").splitlines() if line.strip()]
        by_q = {rec["question"]: rec for rec in exported}
        self.assertEqual(by_q[long_text]["suggested_action"], "feedback")
        self.assertIn("triage_feedback:feedback", by_q[long_text]["candidate_reasons"])
        self.assertEqual(by_q[short_text]["suggested_action"], "staff")

    def test_librarian_inbox_remediation_template_fill_and_csp(self):
        msg = "希望能延长周末二楼自习室供电时间"
        seq1, _, _ = self._seed_triage_run(msg, "ib1")
        seq2, _, _ = self._seed_triage_run("静音舱预约不了怎么办", "ib2")

        # Template picker renders cleanly with valid CSP hash for inline script.
        lib_page = self.client.request("GET", "/dashboard/librarian?view=inbox", headers=self.full_lib_headers)
        self.assertEqual(lib_page.status_code, 200)
        self.assertEqual(lib_page.text.count('data-template-select="1"'), 1)
        cases_page = self.client.request("GET", "/dashboard/librarian?view=cases", headers=self.full_lib_headers)
        self.assertIn(FEEDBACK_RECEIVED_REPLY, cases_page.text)
        read_only = self.client.request("GET", "/dashboard/librarian?view=cases", headers=self.closer_headers)
        self.assertNotIn(FEEDBACK_RECEIVED_REPLY, read_only.text)
        self.assertIn('data-fill-template="1"', lib_page.text)
        self.assertIn("填入回复框", lib_page.text)
        self.assertNotIn(f"/dashboard/librarian/inbox/{seq1}/to-feedback", lib_page.text)
        self.assertIn(f"/dashboard/librarian/inbox/{seq1}/to-staff", lib_page.text)
        for headers, can_receipt in ((self.full_lib_headers, True), (self.closer_headers, False)):
            history = self.client.request("GET", f"/dashboard/librarian/inbox/{seq1}/history?scope=session", headers=headers)
            self.assertEqual(history.status_code, 200)
            payload = json.loads(history.text)
            item = next(item for item in payload["items"] if item["role"] == "reader" and item["seq"] == seq1)
            self.assertTrue(item["inbox_action"]["can_feedback"])
            self.assertEqual(payload["reply"]["can_reply"], can_receipt)

        # Verify CSP hashes match every inline <script> tag on librarian page.
        csp = lib_page.headers.get("content-security-policy", "")
        scripts = re.findall(r"<script[^>]*>(.*?)</script>", lib_page.text, flags=re.DOTALL)
        for body in scripts:
            digest = base64.b64encode(hashlib.sha256(body.encode("utf-8")).digest()).decode("ascii")
            self.assertIn(f"'sha256-{digest}'", csp)

        # Closer without reply_reader cannot request send_receipt=yes.
        denied = self.client.request(
            "POST",
            f"/dashboard/librarian/inbox/{seq1}/to-feedback",
            body=urlencode({"view": "inbox", "send_receipt": "yes"}).encode("utf-8"),
            headers={**self.closer_headers, "content-type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(denied.status_code, 403)

        # Full librarian converts seq1 to feedback AND sends receipt using active feedback template.
        ok_fb = self.client.request(
            "POST",
            f"/dashboard/librarian/inbox/{seq1}/to-feedback",
            body=urlencode({"view": "inbox", "send_receipt": "yes"}).encode("utf-8"),
            headers={**self.full_lib_headers, "content-type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(ok_fb.status_code, 303)
        self.assertIn("result=inbox-to-feedback-sent", ok_fb.headers["location"])
        self.assertEqual(len(self.sent_replies), 1)
        self.assertEqual(self.sent_replies[0][1], FEEDBACK_RECEIVED_REPLY)

        # Escalate seq2 to staff case without sending any message.
        ok_staff = self.client.request(
            "POST",
            f"/dashboard/librarian/inbox/{seq2}/to-staff",
            body=urlencode({"view": "inbox"}).encode("utf-8"),
            headers={**self.closer_headers, "content-type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(ok_staff.status_code, 303)
        self.assertIn("result=inbox-to-staff", ok_staff.headers["location"])
        self.assertEqual(len(self.sent_replies), 1)
        self.assertIsNotNone(self.store.get_inbox_event_target(seq2)["staff_case_id"])

    def test_eval_schema_decision_feedback_action_and_semantic_filter_compat(self):
        action, is_infra = map_pipeline_outcome_to_action(
            filter_category="question",
            stage_path="decision_feedback",
            decision_route="feedback",
            text="希望能换一下闭馆音乐",
        )
        self.assertEqual(action, "feedback")
        self.assertFalse(is_infra)

        # Semantic feedback case (no explicit expected_filter_category) passes deterministic filter check.
        eval_file = self.root / "semantic_eval.jsonl"
        case_obj = {
            "case_id": "sem_fb_1",
            "split": "dev",
            "category": "staff",
            "intent_group": "colloquial_feedback",
            "question": "不知道我们学校有没有机会也换一下闭馆音乐",
            "expected_action": "feedback",
        }
        eval_file.write_text(json.dumps(case_obj, ensure_ascii=False) + "\n", encoding="utf-8")
        cases = load_eval_cases(eval_file)
        summary = run_deterministic_eval(cases, corpus_dir=Path("rag-poc/corpus"))
        self.assertEqual(summary.filter_checked, 1)
        self.assertEqual(summary.filter_passed, 1)
        self.assertEqual(summary.failures, ())


if __name__ == "__main__":
    unittest.main()
