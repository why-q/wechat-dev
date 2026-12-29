from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from support_backend.assets_migration import migrate_runtime_assets
from support_backend.db import SupportStore
from support_backend.filter_rules import render_filter_rule_markdown, save_filter_rule_markdown
from support_backend.pipeline import SupportPipeline
from support_backend.presets import PresetCatalog
from support_backend.responder import SupportResponder
from support_backend.templates import write_template_file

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

if __name__ == "__main__":
    unittest.main()
