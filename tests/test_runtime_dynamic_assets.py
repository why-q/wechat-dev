"""End-to-end runtime tests for Wave 2 dynamic Markdown templates, filter rules, eval, monitor, CLI, and lifespan."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from support_backend.assets_migration import migrate_runtime_assets
from support_backend.db import BatchSnapshot, FlushOutcome, SupportStore
from support_backend.pipeline import SupportPipeline
from support_backend.presets import PresetCatalog
from support_backend.responder import SupportResponder
from support_backend.templates import SYSTEM_TEMPLATE_SPECS, write_template_file

if __package__:
    from tests._runtime_dynamic_assets_fixtures import (
        _SEED_ASSETS_DIR,
        _StubDecisionClient,
        _make_payload,
    )
else:
    from _runtime_dynamic_assets_fixtures import (
        _SEED_ASSETS_DIR,
        _StubDecisionClient,
        _make_payload,
    )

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

if __name__ == "__main__":
    from test_runtime_dynamic_assets_dynamic_filter_rules_runtime import DynamicFilterRulesRuntimeTests as _DynamicFilterRulesRuntimeTests
    from test_runtime_dynamic_assets_learned_rules_and_presets_seeding import LearnedRulesAndPresetsSeedingTests as _LearnedRulesAndPresetsSeedingTests
    from test_runtime_dynamic_assets_eval_and_filter_regression import EvalAndFilterRegressionTests as _EvalAndFilterRegressionTests
    from test_runtime_dynamic_assets_service_monitor_asset_errors import ServiceMonitorAssetErrorsTests as _ServiceMonitorAssetErrorsTests
    from test_runtime_dynamic_assets_cli_migration_and_lifespan import CLIMigrationAndLifespanTests as _CLIMigrationAndLifespanTests
    unittest.main()
