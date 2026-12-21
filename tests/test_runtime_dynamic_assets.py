"""End-to-end runtime tests for Wave 2 dynamic Markdown templates, filter rules, eval, monitor, CLI, and lifespan."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import relay_receiver
import support_backend
from support_backend import __main__ as sb_main
from support_backend.assets_migration import (
    SEED_STATE_FILENAME,
    is_category_seeded,
    migrate_runtime_assets,
)
from support_backend.db import BatchSnapshot, FlushOutcome, SupportStore
from support_backend.decision_client import DecisionAnswer
from support_backend.eval_runner import run_e2e_eval
from support_backend.eval_schema import (
    DEFAULT_EVAL_CASES_PATH,
    EvalCase,
    run_deterministic_eval,
    run_filter_regression_check,
)
from support_backend.eval_workspace import EvalWorkspace
from support_backend.filter_rules import (
    FilterRuleCatalog,
    FilterRuleDocument,
    render_filter_rule_markdown,
    save_filter_rule_markdown,
)
from support_backend.learned_rules import (
    build_target_template_registry,
    validate_exact_candidate,
)
from support_backend.monitor import BUILTIN_SERVICE_KEYS, ServiceMonitor
from support_backend.pipeline import SupportPipeline
from support_backend.presets import PresetCatalog, write_dynamic_preset
from support_backend.responder import SupportResponder
from support_backend.templates import (
    SYSTEM_TEMPLATE_SPECS,
    TemplateCatalog,
    write_template_file,
)


_REPO_ROOT = Path(__file__).resolve().parents[1]
_SEED_ASSETS_DIR = _REPO_ROOT / "data" / "seed-assets"
_STATIC_CORPUS_DIR = _REPO_ROOT / "rag-poc" / "corpus"


class _StubDecisionClient:
    """Deterministic stub replacing `/v1/systemone` for runtime tests."""

    def __init__(self) -> None:
        self.next_route = "unknown"
        self.next_preset_id = "none"
        self.next_case_relation: str | None = None
        self.raise_exc: Exception | None = None

    def evaluate(self, *, state, questions):
        if self.raise_exc is not None:
            raise self.raise_exc
        answers = {
            "route": DecisionAnswer(choice=self.next_route, confidence=0.95),
            "preset_id": DecisionAnswer(choice=self.next_preset_id, confidence=0.95),
        }
        if "case_relation" in questions and self.next_case_relation:
            answers["case_relation"] = DecisionAnswer(
                choice=self.next_case_relation, confidence=0.95
            )
        return answers, 15


def _write_minimal_index(index_dir: Path) -> None:
    index_dir.mkdir(parents=True, exist_ok=True)
    docstore = {
        "docstore/data": {
            "n1": {
                "__data__": {
                    "id_": "n1",
                    "text": "桑浦山校区图书馆开放时间 8:00-22:30",
                    "metadata": {"file_name": "0.开馆时间.md", "doc_title": "开馆时间"},
                }
            }
        }
    }
    (index_dir / "docstore.json").write_text(
        json.dumps(docstore, ensure_ascii=False), encoding="utf-8"
    )
    (index_dir / "default__vector_store.json").write_text("{}", encoding="utf-8")


def _make_payload(
    *,
    reader_id: str,
    content: str,
    msg_id: str,
    account_id: str = "gh_lib",
) -> dict[str, object]:
    return {
        "transport": "cloud",
        "to_user": account_id,
        "from_user": reader_id,
        "msg_type": "text",
        "event": "",
        "msg_id": msg_id,
        "create_time": "1792000000",
        "content": content,
        "wx_headers": {},
        "raw_body": "",
    }


class DynamicTemplatesRuntimeTests(unittest.IsolatedAsyncioTestCase):
    """End-to-end hot-reload tests covering all 10 required fixed-reply template slots."""

    async def test_all_ten_system_templates_hot_reload_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            templates_dir = root / "templates"
            filters_dir = root / "filters"
            migrate_runtime_assets(
                runtime_root=root,
                seed_assets_dir=_SEED_ASSETS_DIR,
                categories=("templates", "filters"),
            )

            sent_replies: list[tuple[str, str]] = []

            def fake_send_text(to_user: str, content: str) -> dict[str, object]:
                sent_replies.append((to_user, content))
                return {"ok": True, "errcode": 0, "errmsg": "ok", "duration_ms": 5}

            store = SupportStore(
                root / "support.db",
                merge_enabled=False,
                defer_case_routing_to_triage=True,
            )
            decision_client = _StubDecisionClient()
            try:
                responder = SupportResponder(
                    store=store,
                    preset_catalog=PresetCatalog(()),
                    decision_client=decision_client,
                    templates_dir=templates_dir,
                    filters_dir=filters_dir,
                )
                store.set_filter_rules_getter(responder.get_filter_rule_catalog)
                pipeline = SupportPipeline(
                    store,
                    send_text_fn=fake_send_text,
                    auto_reply_enabled=True,
                    auto_reply_allowlist=("r_auto",),
                    gray_enroll_keyword="灰度暗号",
                    triage_fn=responder.triage,
                    responder=responder,
                )
                pipeline.commit_handler = (
                    lambda outcome, plan: responder.apply_committed_plan(
                        outcome, plan, deliver_reply_fn=pipeline.deliver_reply
                    )
                )

                custom_bodies = {
                    spec.template_id: f"[CUSTOM-{spec.template_id}] 热更新定制话术"
                    for spec in SYSTEM_TEMPLATE_SPECS
                }
                for spec in SYSTEM_TEMPLATE_SPECS:
                    write_template_file(
                        templates_dir,
                        template_id=spec.template_id,
                        title=spec.title,
                        body=custom_bodies[spec.template_id],
                        slot=spec.slot,
                        required=True,
                        enabled=True,
                        description=spec.description,
                    )

                reloaded_count = responder.reload_templates()
                self.assertEqual(reloaded_count, len(SYSTEM_TEMPLATE_SPECS))
                self.assertEqual(responder.get_asset_load_errors(), [])

                # 1-5: Filter-stage templates via SupportPipeline:
                # emergency, feedback, greeting, gray_enroll_added, gray_enroll_removed
                async def ingest_and_process(reader: str, text: str, mid: str) -> str:
                    sent_replies.clear()
                    payload = _make_payload(reader_id=reader, content=text, msg_id=mid)
                    res = pipeline.ingest_sync(payload)
                    await pipeline.process_ingest_side_effects(res, payload)
                    return sent_replies[-1][1] if sent_replies else ""

                # Note: gray_enroll runs before allowlist gating; add reader first
                reply_enroll_added = await ingest_and_process("r_gray", "灰度暗号", "m-gray-1")
                self.assertEqual(reply_enroll_added, custom_bodies["gray_enroll_added"])

                removed = await ingest_and_process("r_gray", "灰度暗号", "m-gray-2")
                self.assertEqual(removed, custom_bodies["gray_enroll_removed"])
                self.assertEqual(await ingest_and_process("r_gray", "你好", "m-gray-off"), "")
                rejoined = await ingest_and_process("r_gray", "灰度暗号", "m-gray-3")
                self.assertEqual(rejoined, custom_bodies["gray_enroll_added"])

                reply_emergency = await ingest_and_process("r_gray", "救命！二楼着火了", "m-emg-1")
                self.assertEqual(reply_emergency, custom_bodies["emergency"])

                reply_feedback = await ingest_and_process(
                    "r_gray", "建议图书馆在二楼增加更多充电插座", "m-fb-1"
                )
                self.assertEqual(reply_feedback, custom_bodies["feedback"])

                reply_greeting = await ingest_and_process("r_auto", "你好", "m-gr-1")
                self.assertEqual(reply_greeting, custom_bodies["greeting"])

                # 6-10: Triage-stage templates via SupportResponder:
                # fallback, unknown, vague_complaint, default_clarify
                def make_outcome(reader: str, text: str, bid: int) -> FlushOutcome:
                    now = store.now()
                    return FlushOutcome(
                        batch=BatchSnapshot(
                            batch_id=bid,
                            account_id="gh_lib",
                            reader_id=reader,
                            status="flushed",
                            first_received_at_epoch=now,
                            last_received_at_epoch=now,
                            quiet_deadline_epoch=now,
                            max_deadline_epoch=now,
                            flush_at_epoch=now,
                            message_count=1,
                            merged_text=text,
                            flushed_at_epoch=now,
                            route_stage="ready_for_triage",
                            staff_case_id=None,
                        ),
                        event_seqs=(bid,),
                        route_stage="ready_for_triage",
                    )

                # fallback (staff_action)
                decision_client.next_route = "staff_action"
                plan_staff = await responder.triage(make_outcome("r_triage_1", "帮我查一下扣费记录", 101))
                self.assertEqual(plan_staff.reply_text, custom_bodies["fallback"])

                # unknown
                decision_client.next_route = "unknown"
                plan_unknown = await responder.triage(make_outcome("r_triage_2", "明天天气怎么样", 102))
                self.assertEqual(plan_unknown.reply_text, custom_bodies["unknown"])

                # vague_complaint
                decision_client.next_route = "vague_complaint"
                plan_vague = await responder.triage(make_outcome("r_triage_3", "破系统太难用了", 103))
                self.assertEqual(plan_vague.reply_text, custom_bodies["vague_complaint"])

                # default_clarify (no clarify_generator configured -> falls back to default_clarify template)
                decision_client.next_route = "clarify"
                plan_clarify = await responder.triage(make_outcome("r_triage_4", "预约", 104))
                self.assertEqual(plan_clarify.reply_text, custom_bodies["default_clarify"])

                # decision_emergency also uses custom emergency template
                decision_client.next_route = "emergency"
                plan_emg = await responder.triage(make_outcome("r_triage_5", "有人在阅览室晕倒了", 105))
                self.assertEqual(plan_emg.reply_text, custom_bodies["emergency"])

                # Reopen via apply_committed_plan when plan.reply_text == customized fallback
                created_case = store.create_staff_case(
                    account_id="gh_lib",
                    reader_id="r_reopen",
                    summary="静音舱预约异常",
                    latest_message="静音舱预约页面打不开",
                )
                store.close_staff_case(created_case.case_id, closed_by="admin")

                decision_client.next_route = "staff_action"
                decision_client.next_case_relation = None
                reopen_ingest = pipeline.ingest_sync(
                    _make_payload(
                        reader_id="r_reopen",
                        content="静音舱预约页面还是打不开",
                        msg_id="m-reopen-1",
                    )
                )
                assert reopen_ingest.batch is not None
                prepared_reopen = store.prepare_immediate_generation(
                    reopen_ingest.batch.batch_id, reopen_ingest.batch.generation
                )
                assert prepared_reopen is not None
                plan_reopen = await responder.triage(prepared_reopen)
                self.assertEqual(plan_reopen.reply_text, custom_bodies["fallback"])

                committed_reopen, _ = store.commit_batch_generation(
                    reopen_ingest.batch.batch_id,
                    reopen_ingest.batch.generation,
                    route_stage=prepared_reopen.route_stage,
                    staff_case_id=prepared_reopen.staff_case_id,
                    same_case_reason=prepared_reopen.same_case_reason,
                )
                assert committed_reopen is not None
                delivered: list[str] = []

                async def capture_deliver(**kwargs):
                    delivered.append(str(kwargs["content"]))
                    return 1

                await responder.apply_committed_plan(
                    committed_reopen,
                    plan_reopen,
                    deliver_reply_fn=capture_deliver,
                )
                self.assertEqual(delivered, [])

                # Pipeline last-resort escalation also uses customized fallback template
                sent_replies.clear()
                esc_ingest = pipeline.ingest_sync(
                    _make_payload(
                        reader_id="r_auto",
                        content="触发异常兜底",
                        msg_id="m-esc-1",
                    )
                )
                assert esc_ingest.batch is not None
                esc_outcome = store.prepare_immediate_generation(
                    esc_ingest.batch.batch_id, esc_ingest.batch.generation
                )
                assert esc_outcome is not None
                await pipeline._escalate_failed_batch(esc_outcome)
                self.assertEqual(sent_replies, [("r_auto", custom_bodies["fallback"])])
            finally:
                store.close()

    async def test_legacy_sqlite_builtin_template_override_backward_compat(self) -> None:
        """When templates_dir is None, reload_builtin_templates() preserves SQLite override behavior."""
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SupportStore(Path(tmpdir) / "legacy.db")
            try:
                responder = SupportResponder(
                    store=store,
                    preset_catalog=PresetCatalog(()),
                )
                store.set_builtin_template_override(
                    "greeting", "SQLite 覆盖问候语", operator_username="admin"
                )
                count = responder.reload_builtin_templates()
                self.assertEqual(count, 1)
                self.assertEqual(responder.get_builtin_reply("greeting"), "SQLite 覆盖问候语")
                self.assertTrue(responder.get_template_catalog().is_overridden("greeting"))
            finally:
                store.close()


class DynamicFilterRulesRuntimeTests(unittest.IsolatedAsyncioTestCase):
    """End-to-end hot-reload tests for dynamic filter rules across pipeline, store, and responder."""

    async def test_custom_filter_rules_hot_reload_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            templates_dir = root / "templates"
            filters_dir = root / "filters"
            migrate_runtime_assets(
                runtime_root=root,
                seed_assets_dir=_SEED_ASSETS_DIR,
                categories=("templates", "filters"),
            )

            store = SupportStore(
                root / "support.db",
                merge_enabled=False,
                defer_case_routing_to_triage=True,
            )
            decision_client = _StubDecisionClient()
            decision_client.raise_exc = RuntimeError("decision unavailable")
            try:
                responder = SupportResponder(
                    store=store,
                    preset_catalog=PresetCatalog(()),
                    decision_client=decision_client,
                    templates_dir=templates_dir,
                    filters_dir=filters_dir,
                )
                store.set_filter_rules_getter(responder.get_filter_rule_catalog)
                pipeline = SupportPipeline(
                    store,
                    triage_fn=responder.triage,
                    responder=responder,
                )

                # Before adding custom rules, custom phrases are normal questions
                res_before = pipeline.ingest_sync(
                    _make_payload(reader_id="r1", content="馆长早安", msg_id="m-before-1")
                )
                self.assertEqual(res_before.filter_decision.category, "question")

                # Triage the same uncommitted follow-up on both sides of the reload.
                original = pipeline.ingest_sync(
                    _make_payload(reader_id="r_follow", content="借的书丢了怎么赔", msg_id="m-follow-1")
                )
                assert original.batch is not None
                store.commit_batch_generation(
                    original.batch.batch_id, original.batch.generation, route_stage="ready_for_triage",
                )
                open_case = store.create_staff_case(
                    account_id="gh_lib", reader_id="r_follow", summary="图书遗失赔偿",
                    latest_message="借的书丢了怎么赔", source_batch_id=original.batch.batch_id,
                    source_event_seq=original.seq,
                )
                store.mark_staff_case_replied(open_case.case_id, "请携带校园卡到总服务台办理")
                marker = "接着上回说的"
                followup = pipeline.ingest_sync(
                    _make_payload(reader_id="r_follow", content=marker, msg_id="m-follow-2")
                )
                assert followup.batch is not None
                outcome = store.prepare_immediate_generation(followup.batch.batch_id, followup.batch.generation)
                assert outcome is not None
                before = await responder.triage(outcome)
                self.assertTrue(before.create_staff_todo)
                self.assertFalse(before.append_to_staff_case)

                # Add 5 custom filter rules on disk:
                # 1) custom greeting word
                ok, _, _ = save_filter_rule_markdown(
                    filters_dir,
                    render_filter_rule_markdown(
                        rule_id="custom_greeting",
                        title="自定义问候词",
                        category="greeting",
                        reason="custom_morning_greeting",
                        priority=12,
                        exact_tokens=("馆长早安",),
                    ),
                )
                self.assertTrue(ok)

                # 2) custom spam invalid rule
                ok, _, _ = save_filter_rule_markdown(
                    filters_dir,
                    render_filter_rule_markdown(
                        rule_id="custom_spam_invalid",
                        title="自定义广告噪音",
                        category="invalid",
                        reason="custom_spam",
                        priority=22,
                        patterns=(r"代写论文|兼职刷单",),
                    ),
                )
                self.assertTrue(ok)

                # 3) custom emergency rule
                ok, _, _ = save_filter_rule_markdown(
                    filters_dir,
                    render_filter_rule_markdown(
                        rule_id="custom_emergency_gas",
                        title="自定义燃气泄漏紧急",
                        category="emergency",
                        reason="gas_leak_emergency",
                        priority=32,
                        patterns=(r"煤气泄漏|天然气泄漏",),
                    ),
                )
                self.assertTrue(ok)

                # 4) custom closing_ack rule
                ok, _, _ = save_filter_rule_markdown(
                    filters_dir,
                    render_filter_rule_markdown(
                        rule_id="custom_closing_ack",
                        title="自定义致谢结案词",
                        category="closing_ack",
                        reason="custom_ack",
                        priority=26,
                        case_insensitive=True,
                        max_length=24,
                        reject_question_mark=True,
                        patterns=(r"^妥妥的[！!。.]*$",),
                    ),
                )
                self.assertTrue(ok)

                # 5) custom same_case_fallback marker
                ok, _, _ = save_filter_rule_markdown(
                    filters_dir,
                    render_filter_rule_markdown(
                        rule_id="custom_same_case",
                        title="自定义续接标记",
                        category="same_case_fallback",
                        reason="custom_followup_marker",
                        priority=95,
                        strong_markers=(marker,),
                    ),
                )
                self.assertTrue(ok)

                # Hot-reload filter rules without restart
                rule_count = responder.reload_filter_rules()
                self.assertGreaterEqual(rule_count, 13)
                self.assertEqual(responder.get_asset_load_errors(), [])

                # Verify custom greeting
                res_g = pipeline.ingest_sync(
                    _make_payload(reader_id="r2", content="馆长早安！", msg_id="m-g-1")
                )
                self.assertEqual(res_g.filter_decision.category, "greeting")
                self.assertEqual(res_g.filter_decision.reason, "custom_morning_greeting")

                # Verify custom spam invalid
                res_s = pipeline.ingest_sync(
                    _make_payload(reader_id="r3", content="低价代写论文加微信", msg_id="m-s-1")
                )
                self.assertEqual(res_s.filter_decision.category, "invalid")
                self.assertEqual(res_s.filter_decision.reason, "custom_spam")

                # Verify custom emergency
                res_e = pipeline.ingest_sync(
                    _make_payload(reader_id="r4", content="三楼走廊疑似煤气泄漏", msg_id="m-e-1")
                )
                self.assertEqual(res_e.filter_decision.category, "emergency")
                self.assertEqual(res_e.filter_decision.reason, "gas_leak_emergency")
                self.assertIsNotNone(res_e.staff_case_id)

                # Verify custom closing_ack closes a replied case in SupportStore!
                replied_case = store.create_staff_case(
                    account_id="gh_lib",
                    reader_id="r_ack",
                    summary="咨询电子资源权限",
                    latest_message="为什么打不开知网",
                )
                store.mark_staff_case_replied(replied_case.case_id, "已为您恢复校外访问权限")
                res_ack = pipeline.ingest_sync(
                    _make_payload(reader_id="r_ack", content="妥妥的！", msg_id="m-ack-1")
                )
                self.assertEqual(res_ack.filter_decision.category, "invalid")
                self.assertEqual(res_ack.staff_case_id, replied_case.case_id)
                updated_case = store.get_staff_case_with_messages(replied_case.case_id)
                assert updated_case is not None
                self.assertEqual(updated_case["status"], "closed")

                # Verify custom same_case_fallback marker in SupportResponder fallback path
                plan = await responder.triage(outcome)
                self.assertEqual(plan.stage_path, "fallback_case_followup")
                self.assertEqual(plan.target_staff_case_id, open_case.case_id)
                self.assertTrue(plan.append_to_staff_case)

                # Also verify SupportStore.find_recent_closed_matching_case uses custom same_case_fallback marker
                closed_case = store.create_staff_case(
                    account_id="gh_lib",
                    reader_id="r_closed_same",
                    summary="测试工单",
                    latest_message="测试咨询内容",
                )
                store.close_staff_case(closed_case.case_id, closed_by="admin")
                matched_closed = store.find_recent_closed_matching_case(
                    account_id="gh_lib",
                    reader_id="r_closed_same",
                    merged_text=marker,
                )
                self.assertIsNotNone(matched_closed)
                assert matched_closed is not None
                self.assertEqual(matched_closed[0], closed_case.case_id)
                self.assertEqual(matched_closed[1], "follow_up_marker")
            finally:
                store.close()

    async def test_pipeline_restore_from_sqlite_reloads_all_dynamic_assets(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            templates_dir = root / "templates"
            filters_dir = root / "filters"
            migrate_runtime_assets(
                runtime_root=root,
                seed_assets_dir=_SEED_ASSETS_DIR,
                categories=("templates", "filters"),
            )
            store = SupportStore(root / "support.db")
            try:
                backup_path = root / "backup.sqlite"
                store.export_sqlite_backup(backup_path)
                responder = SupportResponder(
                    store=store,
                    preset_catalog=PresetCatalog(()),
                    templates_dir=templates_dir,
                    filters_dir=filters_dir,
                )
                pipeline = SupportPipeline(store, responder=responder)

                # Mutate template & filter files on disk after startup
                write_template_file(
                    templates_dir,
                    template_id="feedback",
                    title="意见反馈回执",
                    body="恢复后重新加载的反馈回执",
                    slot="feedback",
                    required=True,
                    enabled=True,
                )
                save_filter_rule_markdown(
                    filters_dir,
                    render_filter_rule_markdown(
                        rule_id="post_restore_greet",
                        title="恢复后问候词",
                        category="greeting",
                        exact_tokens=("恢复后你好",),
                    ),
                )
                self.assertNotIn(
                    "恢复后你好", responder.get_filter_rule_catalog().greeting_exact_tokens
                )

                await pipeline.restore_from_sqlite(backup_path, include_config=True)
                self.assertEqual(responder.get_builtin_reply("feedback"), "恢复后重新加载的反馈回执")
                self.assertIn(
                    "恢复后你好", responder.get_filter_rule_catalog().greeting_exact_tokens
                )
            finally:
                store.close()


class LearnedRulesAndPresetsSeedingTests(unittest.TestCase):
    """Tests for learned_rules catalog integration and seeded preset isolation."""

    def test_learned_rules_validate_and_registry_reflect_live_catalogs(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            templates_dir = root / "templates"
            filters_dir = root / "filters"
            migrate_runtime_assets(
                runtime_root=root,
                seed_assets_dir=_SEED_ASSETS_DIR,
                categories=("templates", "filters"),
            )

            # Customize greeting template and add custom greeting/invalid exact tokens
            write_template_file(
                templates_dir,
                template_id="greeting",
                title="读者问候",
                body="自定义动态欢迎语（来自 templates/greeting.md）",
                slot="greeting",
                required=True,
                enabled=True,
            )
            save_filter_rule_markdown(
                filters_dir,
                render_filter_rule_markdown(
                    rule_id="extra_greet_tok",
                    title="扩展问候词",
                    category="greeting",
                    exact_tokens=("馆员早安",),
                ),
            )
            save_filter_rule_markdown(
                filters_dir,
                render_filter_rule_markdown(
                    rule_id="extra_invalid_tok",
                    title="扩展噪音词",
                    category="invalid",
                    exact_tokens=("收到啦啦",),
                ),
            )

            tpl_catalog = TemplateCatalog.from_dir(templates_dir)
            flt_catalog = FilterRuleCatalog.from_dir(filters_dir)

            ok_g, reason_g, _ = validate_exact_candidate(
                "馆员早安",
                target_kind="preset",
                target_id="opening_hours",
                filter_rule_catalog=flt_catalog,
            )
            self.assertFalse(ok_g)
            self.assertEqual(reason_g, "already_in_static_greetings")

            ok_i, reason_i, _ = validate_exact_candidate(
                "收到啦啦",
                target_kind="preset",
                target_id="opening_hours",
                filter_rule_catalog=flt_catalog,
            )
            self.assertFalse(ok_i)
            self.assertEqual(reason_i, "already_in_static_invalids")

            registry = build_target_template_registry(
                PresetCatalog(()),
                template_catalog=tpl_catalog,
                filter_rule_catalog=flt_catalog,
            )
            by_key = {item.target_key: item for item in registry}
            self.assertEqual(
                by_key["greeting:greeting"].reply_preview,
                "自定义动态欢迎语（来自 templates/greeting.md）",
            )
            self.assertTrue(by_key["greeting:greeting"].is_overridden)
            self.assertIn("馆员早安", by_key["greeting:greeting"].static_tokens)
            self.assertIn("收到啦啦", by_key["invalid:invalid"].static_tokens)

    def test_reload_presets_does_not_resurrect_deleted_static_preset_after_seeding(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            static_dir = root / "static"
            static_dir.mkdir()
            write_dynamic_preset(
                static_dir,
                preset_id="keep_me",
                title="保留预设",
                aliases=["保留问题"],
                applicability="适用",
                body="保留答案",
            )
            write_dynamic_preset(
                static_dir,
                preset_id="delete_me",
                title="待删除预设",
                aliases=["删除问题"],
                applicability="适用",
                body="删除答案",
            )
            runtime_root = root / "runtime"
            migrate_runtime_assets(
                runtime_root=runtime_root,
                static_corpus_dir=static_dir,
                categories=("presets",),
            )
            self.assertTrue(is_category_seeded(runtime_root, "presets"))

            dyn_presets = runtime_root / "presets"
            for md in list(dyn_presets.glob("*.md")):
                if "delete_me" in md.read_text(encoding="utf-8"):
                    md.unlink()

            store = SupportStore(runtime_root / "support.db")
            try:
                responder = SupportResponder(
                    store=store,
                    preset_catalog=PresetCatalog.from_corpus_dirs(static_dir, dyn_presets),
                    corpus_dir=static_dir,
                    dynamic_presets_dir=dyn_presets,
                )
                count = responder.reload_presets()
                self.assertEqual(count, 1)
                self.assertIsNotNone(responder.preset_catalog.get_by_id("keep_me"))
                self.assertIsNone(responder.preset_catalog.get_by_id("delete_me"))
            finally:
                store.close()


class EvalAndFilterRegressionTests(unittest.TestCase):
    """Tests for eval integration with custom FilterRuleCatalog and filter regression gate."""

    def test_deterministic_eval_and_filter_regression_catch_broken_emergency_rule(self) -> None:
        # 1. Baseline default catalog passes all eval_cases.v1.jsonl filter regression checks
        default_catalog = FilterRuleCatalog.from_dir(_SEED_ASSETS_DIR / "filters")
        baseline_failures = run_filter_regression_check(
            DEFAULT_EVAL_CASES_PATH,
            default_catalog,
        )
        self.assertEqual(baseline_failures, [])

        # 2. Break emergency_trapped by disabling it -> caught immediately!
        broken_doc = FilterRuleDocument(
            rule_id="emergency_trapped",
            title="人身被困（已停用）",
            category="emergency",
            reason="physical_trapped",
            priority=35,
            enabled=False,
        )
        broken_catalog = default_catalog.with_draft_override(broken_doc)
        broken_failures = run_filter_regression_check(
            DEFAULT_EVAL_CASES_PATH,
            broken_catalog,
        )
        self.assertGreaterEqual(len(broken_failures), 1)
        failed_ids = {item["case_id"] for item in broken_failures}
        self.assertIn("eval_051", failed_ids)

        # Category-scoped regression check also catches it
        scoped_failures = run_filter_regression_check(
            DEFAULT_EVAL_CASES_PATH,
            broken_catalog,
            categories=("emergency",),
        )
        self.assertTrue(any(item["case_id"] == "eval_051" for item in scoped_failures))

        # 3. run_deterministic_eval with broken_catalog fails filter check cleanly
        emg_case = EvalCase(
            case_id="reg_001",
            split="dev",
            category="filter_guard",
            intent_group="g_emg",
            question="我被锁在图书馆里面出不去了！",
            expected_action="emergency",
            expected_filter_category="emergency",
        )
        summary_ok = run_deterministic_eval(
            [emg_case],
            corpus_dir=_STATIC_CORPUS_DIR,
            filter_rule_catalog=default_catalog,
        )
        self.assertTrue(summary_ok.passed)

        summary_bad = run_deterministic_eval(
            [emg_case],
            corpus_dir=_STATIC_CORPUS_DIR,
            filter_rule_catalog=broken_catalog,
        )
        self.assertFalse(summary_bad.passed)
        self.assertEqual(summary_bad.filter_passed, 0)
        self.assertEqual(summary_bad.failures[0]["case_id"], "reg_001")

    def test_eval_workspace_and_e2e_use_custom_filters_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            filters_dir = root / "filters"
            migrate_runtime_assets(
                runtime_root=root,
                seed_assets_dir=_SEED_ASSETS_DIR,
                categories=("filters",),
            )
            save_filter_rule_markdown(
                filters_dir,
                render_filter_rule_markdown(
                    rule_id="custom_eval_emergency",
                    title="自定义演练应急",
                    category="emergency",
                    reason="custom_drill",
                    priority=31,
                    patterns=(r"红色警报测试",),
                ),
            )

            cases_path = root / "cases.jsonl"
            case_dict = {
                "case_id": "custom_emg_01",
                "split": "dev",
                "category": "filter_guard",
                "intent_group": "custom_drill",
                "question": "大厅拉响红色警报测试",
                "expected_action": "emergency",
                "expected_filter_category": "emergency",
            }
            cases_path.write_text(json.dumps(case_dict, ensure_ascii=False) + "\n", encoding="utf-8")

            ws = EvalWorkspace(
                static_cases_path=cases_path,
                runtime_dir=root / "eval_runtime",
                corpus_dir=_STATIC_CORPUS_DIR,
                index_dir=root / "empty_idx",
                filters_dir=filters_dir,
            )
            report_id, _ = ws.run_sync_or_start_job(layer="deterministic", split="all")
            self.assertIsNotNone(report_id)
            report = ws.load_report(report_id)
            assert report is not None
            self.assertTrue(report["passed"])

            probe = ws.run_sandbox_probe(question="大厅拉响红色警报测试")
            self.assertEqual(probe["filter_category"], "emergency")
            self.assertEqual(probe["filter_reason"], "custom_drill")

            e2e_report = run_e2e_eval(
                [EvalCase.from_dict(case_dict)],
                corpus_dir=_STATIC_CORPUS_DIR,
                index_dir=root / "empty_idx",
                filters_dir=filters_dir,
                require_decision_model=False,
            )
            self.assertTrue(e2e_report["passed"])
            self.assertEqual(e2e_report["emergency_passed"], 1)

    def test_seeded_eval_does_not_resurrect_deleted_static_corpus_doc(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            static_dir = root / "static"
            static_dir.mkdir()
            (static_dir / "0.keep.md").write_text(
                "---\ntitle: 保留文档\nsource: https://lib.example.edu/keep\n---\n\n## 规则说明\n内容A\n",
                encoding="utf-8",
            )
            (static_dir / "0.deleted.md").write_text(
                "---\ntitle: 待删文档\nsource: https://lib.example.edu/deleted\n---\n\n## 废弃节\n内容B\n",
                encoding="utf-8",
            )
            runtime_root = root / "runtime"
            migrate_runtime_assets(
                runtime_root=runtime_root,
                static_corpus_dir=static_dir,
                categories=("corpus",),
            )
            # Delete 0.deleted.md in runtime corpus after seeding
            (runtime_root / "corpus" / "0.deleted.md").unlink()

            case_deleted_ref = EvalCase.from_dict(
                {
                    "case_id": "deleted_ref_01",
                    "split": "dev",
                    "category": "answer",
                    "intent_group": "g_deleted",
                    "question": "废弃节怎么办理",
                    "expected_action": "answer",
                    "evidence_refs": [
                        {
                            "file_name": "0.deleted.md",
                            "section_title": "废弃节",
                            "source_url": "https://lib.example.edu/deleted",
                        }
                    ],
                }
            )
            summary = run_deterministic_eval(
                [case_deleted_ref],
                corpus_dir=static_dir,
                dynamic_corpus_dir=runtime_root / "corpus",
            )
            self.assertFalse(summary.validation.ok)
            self.assertTrue(any("0.deleted.md" in err for err in summary.validation.errors))


class ServiceMonitorAssetErrorsTests(unittest.IsolatedAsyncioTestCase):
    """Tests for ServiceMonitor surfacing corrupt template/filter .md load errors."""

    async def test_monitor_surfaces_corrupt_template_and_filter_errors_without_changing_service_count(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            templates_dir = root / "templates"
            filters_dir = root / "filters"
            index_dir = root / "index_v2"
            _write_minimal_index(index_dir)

            migrate_runtime_assets(
                runtime_root=root,
                seed_assets_dir=_SEED_ASSETS_DIR,
                categories=("templates", "filters"),
            )

            # Inject one corrupt template file and one corrupt filter file
            (templates_dir / "broken_tpl.md").write_text("not valid frontmatter at all", encoding="utf-8")
            (filters_dir / "broken_flt.md").write_text(
                "---\nid: bad_rule\ncategory: invalid\npatterns:\n  - \"(.*)+\"\n---\n",
                encoding="utf-8",
            )

            store = SupportStore(root / "support.db")
            try:
                responder = SupportResponder(
                    store=store,
                    preset_catalog=PresetCatalog(()),
                    knowledge_responder=object(),  # type: ignore[arg-type]
                    templates_dir=templates_dir,
                    filters_dir=filters_dir,
                )
                errors = responder.get_asset_load_errors()
                self.assertEqual(len(errors), 2)
                self.assertEqual({e["category"] for e in errors}, {"templates", "filters"})
                self.assertEqual({e["filename"] for e in errors}, {"broken_tpl.md", "broken_flt.md"})

                monitor = ServiceMonitor(
                    store,
                    env={},
                    responder=responder,
                    index_dir=index_dir,
                )
                self.assertEqual(len(BUILTIN_SERVICE_KEYS), 8)
                res = await monitor.probe_one("rag_index")
                self.assertEqual(res["status"], "degraded")
                self.assertEqual(res["error_code"], "asset_load_errors")
                self.assertIn("broken_tpl.md", res["summary"])
                self.assertIn("broken_flt.md", res["summary"])
                self.assertEqual(res["detail"]["asset_load_error_count"], 2)

                # Removing corrupt files and reloading restores status to "ok"
                (templates_dir / "broken_tpl.md").unlink()
                (filters_dir / "broken_flt.md").unlink()
                responder.reload_templates()
                responder.reload_filter_rules()
                res_ok = await monitor.probe_one("rag_index")
                self.assertEqual(res_ok["status"], "ok")
                self.assertEqual(res_ok["detail"]["asset_load_error_count"], 0)
            finally:
                store.close()


class CLIMigrationAndLifespanTests(unittest.TestCase):
    """Tests for CLI `migrate-assets` / `export-assets`, lazy exports, systemd unit, and lifespan."""

    def test_cli_migrate_assets_dry_run_real_and_export_assets(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            runtime_root = root / "runtime"
            export_dir = root / "exported"

            # Seed SQLite DB with a legacy builtin override to verify inheritance via CLI
            db_path = runtime_root / "library-support.db"
            store = SupportStore(db_path)
            try:
                store.set_builtin_template_override(
                    "greeting", "CLI 迁移继承的问候文案", operator_username="admin"
                )
            finally:
                store.close()

            # 1) --dry-run --json writes nothing and leaves .seed-state.json absent
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = sb_main.main(
                    [
                        "migrate-assets",
                        "--runtime-root",
                        str(runtime_root),
                        "--static-corpus",
                        str(_STATIC_CORPUS_DIR),
                        "--seed-assets",
                        str(_SEED_ASSETS_DIR),
                        "--db",
                        str(db_path),
                        "--dry-run",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            dry_report = json.loads(buf.getvalue())
            self.assertTrue(dry_report["dry_run"])
            self.assertFalse((runtime_root / SEED_STATE_FILENAME).exists())
            self.assertIn("greeting", dry_report["categories"]["templates"]["inherited_overrides"])
            self.assertEqual(len(dry_report["categories"]["templates"]["copied"]), len(SYSTEM_TEMPLATE_SPECS))
            self.assertEqual(len(dry_report["categories"]["filters"]["copied"]), 8)

            # 2) Real migrate-assets
            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = sb_main.main(
                    [
                        "migrate-assets",
                        "--runtime-root",
                        str(runtime_root),
                        "--static-corpus",
                        str(_STATIC_CORPUS_DIR),
                        "--seed-assets",
                        str(_SEED_ASSETS_DIR),
                        "--db",
                        str(db_path),
                        "--json",
                    ]
                )
            self.assertEqual(rc2, 0)
            real_report = json.loads(buf2.getvalue())
            self.assertFalse(real_report["dry_run"])
            self.assertTrue((runtime_root / SEED_STATE_FILENAME).is_file())
            self.assertTrue(real_report["categories"]["templates"]["seeded_now"])
            self.assertTrue(real_report["categories"]["filters"]["seeded_now"])
            self.assertIn(
                "CLI 迁移继承的问候文案",
                (runtime_root / "templates" / "greeting.md").read_text(encoding="utf-8"),
            )

            # 3) export-assets --categories templates,filters --json
            buf3 = io.StringIO()
            with contextlib.redirect_stdout(buf3):
                rc3 = sb_main.main(
                    [
                        "export-assets",
                        "--runtime-root",
                        str(runtime_root),
                        "--to",
                        str(export_dir),
                        "--categories",
                        "templates,filters",
                        "--json",
                    ]
                )
            self.assertEqual(rc3, 0)
            exp_report = json.loads(buf3.getvalue())
            self.assertEqual(len(exp_report["categories"]["templates"]), len(SYSTEM_TEMPLATE_SPECS))
            self.assertEqual(len(exp_report["categories"]["filters"]), 8)
            self.assertEqual(exp_report["total_files"], len(SYSTEM_TEMPLATE_SPECS) + 8)
            self.assertTrue((export_dir / "templates" / "greeting.md").is_file())
            self.assertTrue((export_dir / "filters" / "emergency_safety.md").is_file())

    def test_lifespan_wires_dynamic_assets_and_clears_state_on_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_path = root / "runtime" / "support.db"
            log_path = root / "runtime" / "relay.jsonl"
            captured: dict[str, object] = {}

            async def run_lifespan() -> None:
                with (
                    patch.object(relay_receiver, "_AUTH_TOKEN", "test-tok"),
                    patch.object(relay_receiver, "_INGEST_TOKEN", ""),
                    patch.object(relay_receiver, "_ADMIN_TOKEN", ""),
                    patch.object(relay_receiver, "_LOG_PATH", log_path),
                    patch.object(relay_receiver, "_SUPPORT_DB_PATH_RAW", str(db_path)),
                    patch.object(relay_receiver, "_SUPPORT_CORPUS_DIR_RAW", str(_STATIC_CORPUS_DIR)),
                    patch.object(relay_receiver, "_SUPPORT_TIER2_ENABLED", False),
                    patch.object(relay_receiver, "_SUPPORT_MONITOR_ENABLED", False),
                    patch.dict(
                        os.environ,
                        {"SUPPORT_SEED_ASSETS_DIR": str(_SEED_ASSETS_DIR)},
                        clear=False,
                    ),
                ):
                    async with relay_receiver._lifespan(relay_receiver.app):
                        resp = relay_receiver.app.state.support_responder
                        pipe = relay_receiver.app.state.support_pipeline
                        captured["templates_dir"] = relay_receiver.app.state.templates_dir
                        captured["filters_dir"] = relay_receiver.app.state.filters_dir
                        captured["seed_assets_dir"] = relay_receiver.app.state.seed_assets_dir
                        captured["template_count"] = len(resp.get_template_catalog().templates)
                        captured["filter_count"] = len(resp.get_filter_rule_catalog().rules)
                        captured["store_has_getter"] = pipe.store._get_filter_rule_catalog() is not None
                        captured["seeded_templates"] = is_category_seeded(db_path.parent, "templates")
                        captured["seeded_filters"] = is_category_seeded(db_path.parent, "filters")

            asyncio.run(run_lifespan())
            self.assertEqual(captured["templates_dir"], db_path.parent / "templates")
            self.assertEqual(captured["filters_dir"], db_path.parent / "filters")
            self.assertEqual(captured["seed_assets_dir"], _SEED_ASSETS_DIR)
            self.assertEqual(captured["template_count"], len(SYSTEM_TEMPLATE_SPECS))
            self.assertEqual(captured["filter_count"], 8)
            self.assertTrue(captured["store_has_getter"])
            self.assertTrue(captured["seeded_templates"])
            self.assertTrue(captured["seeded_filters"])
            self.assertIsNone(getattr(relay_receiver.app.state, "templates_dir", None))
            self.assertIsNone(getattr(relay_receiver.app.state, "filters_dir", None))
            self.assertIsNone(getattr(relay_receiver.app.state, "seed_assets_dir", None))

    def test_lazy_exports_and_systemd_unit_wiring(self) -> None:
        for sym in (
            "TemplateCatalog",
            "FilterRuleCatalog",
            "migrate_runtime_assets",
            "export_runtime_assets",
            "resolve_active_corpus_dirs",
            "resolve_active_presets_dirs",
            "run_filter_regression_check",
        ):
            self.assertIsNotNone(getattr(support_backend, sym))

        service_text = (_REPO_ROOT / "wechat-relay.service").read_text(encoding="utf-8")
        self.assertIn(
            "BindReadOnlyPaths=/root/Work/wechat_dev_test/data/seed-assets:/srv/wechat-relay/data/seed-assets",
            service_text,
        )
        self.assertIn(
            "Environment=SUPPORT_SEED_ASSETS_DIR=/srv/wechat-relay/data/seed-assets",
            service_text,
        )
        self.assertIn(
            "Environment=SUPPORT_TEMPLATES_DIR=/var/lib/private/wechat-relay/templates",
            service_text,
        )
        self.assertIn(
            "Environment=SUPPORT_FILTERS_DIR=/var/lib/private/wechat-relay/filters",
            service_text,
        )


if __name__ == "__main__":
    unittest.main()
