"""End-to-end runtime tests for Wave 2 PromptCatalog and PolicyCatalog wiring."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from support_backend.assets_migration import migrate_runtime_assets
from support_backend.db import SupportStore
from support_backend.eval_runner import run_e2e_eval
from support_backend.eval_schema import EvalCase
from support_backend.llm_client import UnifiedModelRouter
from support_backend.preset_workflow import (
    audit_preset_for_publish,
    evaluate_and_generate_preset_proposal,
    generate_preset_proposal,
    maybe_scan_preset_draft,
)
from support_backend.presets import PresetCatalog, PresetDocument
from support_backend.prompts import PromptCatalog, write_prompt_file
from support_backend.responder import SupportResponder

if __package__:
    from tests._runtime_prompts_policies_fixtures import (
        _FakeRetrievedItem,
        _SEED_ASSETS_DIR,
        _make_flush_outcome,
        _make_models_config,
        _make_stub_knowledge_responder,
    )
else:
    from _runtime_prompts_policies_fixtures import (
        _FakeRetrievedItem,
        _SEED_ASSETS_DIR,
        _make_flush_outcome,
        _make_models_config,
        _make_stub_knowledge_responder,
    )

class PromptsRuntimeWiringTests(unittest.IsolatedAsyncioTestCase):
    """Verify all 8 required system prompt slots hot-reload and take effect at runtime."""

    async def test_all_eight_prompts_hot_reload_and_runtime_effect(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            prompts_dir = root / "prompts"
            policies_dir = root / "policies"
            migrate_runtime_assets(
                runtime_root=root,
                seed_assets_dir=_SEED_ASSETS_DIR,
                categories=("prompts", "policies"),
            )

            captured_calls: list[dict[str, object]] = []

            def fake_chat_caller(
                resolved,
                messages,
                *,
                json_mode: bool,
                temperature,
                timeout_seconds: float,
            ) -> str:
                sys_msg = ""
                usr_msg = ""
                for msg in messages:
                    if msg["role"] == "system":
                        sys_msg = msg["content"]
                    elif msg["role"] == "user":
                        usr_msg = msg["content"]
                captured_calls.append(
                    {"system": sys_msg, "user": usr_msg, "json_mode": json_mode}
                )
                if "questions" in usr_msg and "state" in usr_msg:
                    payload = json.loads(usr_msg)
                    route_choice = "public_qa"
                    if "模糊" in payload["state"]["question"]:
                        route_choice = "clarify"
                    ans = {
                        "route": {"choice": route_choice, "confidence": 0.96},
                        "preset_id": {"choice": "none", "confidence": 0.96},
                        "campus": {"choice": "none", "confidence": 0.96},
                    }
                    if "case_relation" in payload["questions"]:
                        ans["case_relation"] = {
                            "choice": "same_case_followup",
                            "confidence": 0.95,
                        }
                    return json.dumps(ans, ensure_ascii=False)
                if "Sources (valid indices" in usr_msg or "CUSTOM_TIER2_SYNTH" in usr_msg:
                    return json.dumps(
                        {
                            "outcome": "answered",
                            "source_index": 1,
                            "short_conclusion": "开放时间为每天8:00至22:30。",
                            "answer": "桑浦山校区图书馆每日开放时间为8:00至22:30，节假日另行通知，详情可查官网。",
                        },
                        ensure_ascii=False,
                    )
                if not json_mode:
                    return "请问您想查询哪个校区的服务？"
                if "verdict" in sys_msg or "CUSTOM_JUDGE" in sys_msg:
                    return json.dumps({"verdict": "pass", "reason": "语义一致"}, ensure_ascii=False)
                return json.dumps(
                    {
                        "should_create_draft": True,
                        "mode": "create",
                        "target_preset_id": "",
                        "preset_id": "preset_custom_hours",
                        "title": "自定义开馆时间",
                        "aliases": ["自定义开馆咨询"],
                        "applicability": "适用于读者询问自定义开馆时间安排的场景",
                        "body": "每日 8:00 至 22:30 开放。",
                        "note": "ok",
                        "passed": True,
                        "reasons": [],
                        "suggestion": "",
                    },
                    ensure_ascii=False,
                )

            registry = _make_models_config(root / "models.json")
            router = UnifiedModelRouter(registry, chat_caller=fake_chat_caller)
            kr = _make_stub_knowledge_responder(
                model_router=router,
                items=[
                    _FakeRetrievedItem(
                        "桑浦山校区图书馆 8:00-22:30 开放",
                        {
                            "doc_title": "开馆时间",
                            "section_title": "桑浦山校区",
                            "source": "https://www.lib.stu.edu.cn/hours",
                        },
                    )
                ],
                long_threshold=15,
            )

            store = SupportStore(root / "support.db")
            try:
                preset_cat = PresetCatalog(
                    (
                        PresetDocument(
                            preset_id="preset_hours",
                            title="开馆时间",
                            aliases=("几点开门",),
                            applicability="正常工作日开馆",
                            body="8:00-22:30",
                            source_path=Path("1.hours.md"),
                            is_dynamic=False,
                        ),
                    )
                )
                responder = SupportResponder(
                    store=store,
                    preset_catalog=preset_cat,
                    model_router=router,
                    knowledge_responder=kr,
                    clarify_generator=kr.generate_clarify_question,
                    prompts_dir=prompts_dir,
                    policies_dir=policies_dir,
                )

                # Customize all 8 system prompts on disk and hot-reload!
                base_catalog = PromptCatalog.from_dir(prompts_dir)
                t1_doc = base_catalog.get("tier1_decision")
                assert t1_doc is not None
                t1_meta = json.loads(json.dumps(t1_doc.extra_meta))
                t1_meta["route_instructions"] = "CUSTOM_ROUTE_INSTR"
                t1_meta["route_criteria"]["public_qa"] = "CUSTOM_PUBLIC_QA_CRITERIA"
                t1_meta["preset_instructions"] = "CUSTOM_PRESET_INSTR"
                t1_meta["preset_item_template"] = "CUSTOM_PRESET[{title}|{applicability}]"
                t1_meta["preset_none_criteria"] = "CUSTOM_PRESET_NONE"
                t1_meta["case_relation_instructions"] = "CUSTOM_CASE_INSTR"
                t1_meta["case_relation_criteria"]["same_case_followup"] = "CUSTOM_FOLLOWUP"
                write_prompt_file(
                    prompts_dir,
                    prompt_id="tier1_decision",
                    title=t1_doc.title,
                    body=t1_doc.body,
                    extra_meta=t1_meta,
                )

                write_prompt_file(
                    prompts_dir,
                    prompt_id="tier1_decision_chat_wrapper",
                    title="自定义对话包装",
                    body="CUSTOM_CHAT_WRAPPER\n{\n{schema_lines}\n}",
                )

                t2_doc = base_catalog.get("tier2_rag_synthesis")
                assert t2_doc is not None
                write_prompt_file(
                    prompts_dir,
                    prompt_id="tier2_rag_synthesis",
                    title=t2_doc.title,
                    body=(
                        "CUSTOM_TIER2_SYNTH\n"
                        "{source_count}\n{context_text}\n{question}\n{extra_ctx}\n{clarify_rule}"
                    ),
                    extra_meta={
                        "clarify_allowed_rule": "CUSTOM_CLARIFY_ALLOWED",
                        "clarify_exhausted_rule": "CUSTOM_CLARIFY_EXHAUSTED",
                        "extra_ctx_template": "CUSTOM_CTX:{clarification_context}",
                    },
                )

                write_prompt_file(
                    prompts_dir,
                    prompt_id="clarify_question",
                    title="自定义澄清提示",
                    body="CUSTOM_CLARIFY_PROMPT",
                )
                write_prompt_file(
                    prompts_dir,
                    prompt_id="preset_draft_generate",
                    title="自定义草稿生成",
                    body="CUSTOM_DRAFT_GEN_PROMPT",
                )
                write_prompt_file(
                    prompts_dir,
                    prompt_id="preset_auto_scan",
                    title="自定义自动扫描",
                    body="CUSTOM_AUTO_SCAN_PROMPT",
                )
                write_prompt_file(
                    prompts_dir,
                    prompt_id="preset_dual_audit",
                    title="自定义独立终审",
                    body="CUSTOM_DUAL_AUDIT_PROMPT",
                )
                write_prompt_file(
                    prompts_dir,
                    prompt_id="eval_semantic_judge",
                    title="自定义评测裁判",
                    body='CUSTOM_JUDGE_PROMPT {"verdict": "pass"|"fail"}',
                )

                self.assertEqual(responder.reload_prompts(), 8)
                self.assertEqual(responder.get_asset_load_errors(), [])

                # 1-3: Tier 1 decision + wrapper + Tier 2 synthesis (with active_case for case_relation)
                store.create_staff_case(
                    account_id="gh_lib",
                    reader_id="r_prompt_1",
                    summary="开馆咨询",
                    latest_message="之前问过借书",
                )
                captured_calls.clear()
                plan = await responder.triage(
                    _make_flush_outcome(1, "r_prompt_1", "图书馆几点开门", store.now())
                )
                self.assertEqual(plan.stage_path, "decision_case_followup")
                self.assertIn("CUSTOM_CHAT_WRAPPER", str(captured_calls[0]["system"]))
                tier1_user = json.loads(str(captured_calls[0]["user"]))
                q_spec = tier1_user["questions"]
                self.assertIn("CUSTOM_ROUTE_INSTR", q_spec["route"]["instructions"])
                self.assertEqual(q_spec["route"]["criteria"]["public_qa"], "CUSTOM_PUBLIC_QA_CRITERIA")
                self.assertEqual(
                    q_spec["preset_id"]["criteria"]["preset_hours"],
                    "CUSTOM_PRESET[开馆时间|正常工作日开馆]",
                )
                self.assertEqual(q_spec["preset_id"]["criteria"]["none"], "CUSTOM_PRESET_NONE")
                self.assertEqual(q_spec["case_relation"]["instructions"], "CUSTOM_CASE_INSTR")
                self.assertEqual(
                    q_spec["case_relation"]["criteria"]["same_case_followup"],
                    "CUSTOM_FOLLOWUP",
                )

                # Trigger Tier 2 RAG synthesis with fresh reader
                captured_calls.clear()
                plan_t2 = await responder.triage(
                    _make_flush_outcome(2, "r_prompt_t2", "图书馆几点开门", store.now())
                )
                self.assertEqual(plan_t2.stage_path, "tier2_long")
                self.assertIn("CUSTOM_TIER2_SYNTH", str(captured_calls[1]["user"]))
                self.assertIn("CUSTOM_CLARIFY_ALLOWED", str(captured_calls[1]["user"]))

                # 4: clarify_question prompt
                captured_calls.clear()
                plan_clarify = await responder.triage(
                    _make_flush_outcome(3, "r_prompt_clarify", "模糊咨询一下", store.now())
                )
                self.assertEqual(plan_clarify.stage_path, "decision_clarify")
                self.assertEqual(captured_calls[1]["system"], "CUSTOM_CLARIFY_PROMPT")

                # 5-7: preset_draft_generate, preset_auto_scan, preset_dual_audit
                prompt_cat = responder.get_prompt_catalog()
                policy_cat = responder.get_policy_catalog()
                seen_sys: list[str] = []

                def spy_llm(sys_p: str, usr_p: str) -> dict[str, object]:
                    seen_sys.append(sys_p)
                    return json.loads(
                        fake_chat_caller(
                            None,
                            [
                                {"role": "system", "content": sys_p},
                                {"role": "user", "content": usr_p},
                            ],
                            json_mode=True,
                            temperature=0.0,
                            timeout_seconds=5.0,
                        )
                    )

                generate_preset_proposal(
                    question="几点开门",
                    staff_reply="每日8:00-22:30开放使用。",
                    catalog=preset_cat,
                    llm_fn=spy_llm,
                    prompt_catalog=prompt_cat,
                    policy_catalog=policy_cat,
                )
                evaluate_and_generate_preset_proposal(
                    question="几点开门",
                    staff_reply="每日8:00-22:30开放使用，欢迎来馆。",
                    catalog=preset_cat,
                    llm_fn=spy_llm,
                    prompt_catalog=prompt_cat,
                    policy_catalog=policy_cat,
                )
                maybe_scan_preset_draft(
                    store=store,
                    catalog=preset_cat,
                    question="几点开门",
                    staff_reply="每日8:00-22:30开放使用，欢迎来馆。",
                    created_by="staff",
                    source_question_key="几点开门",
                    llm_fn=spy_llm,
                    prompt_catalog=prompt_cat,
                    policy_catalog=policy_cat,
                )
                audit_res = audit_preset_for_publish(
                    mode="create",
                    target_preset_id="",
                    preset_id="preset_new_study",
                    title="研习室预约",
                    aliases=("怎么预约研习室",),
                    applicability="适用于全日制在校师生预约研习室",
                    body="请通过图书馆微信公众号菜单预约研习室。",
                    catalog=preset_cat,
                    llm_fn=spy_llm,
                    prompt_catalog=prompt_cat,
                    policy_catalog=policy_cat,
                )
                self.assertTrue(audit_res.passed)
                self.assertEqual(
                    seen_sys,
                    [
                        "CUSTOM_DRAFT_GEN_PROMPT",
                        "CUSTOM_AUTO_SCAN_PROMPT",
                        "CUSTOM_AUTO_SCAN_PROMPT",
                        "CUSTOM_DUAL_AUDIT_PROMPT",
                    ],
                )

                # 8: eval_semantic_judge via run_e2e_eval (in thread since run_e2e_eval calls asyncio.run)
                judge_prompts: list[str] = []

                def spy_judge(sys_p: str, _usr_p: str) -> dict[str, str]:
                    judge_prompts.append(sys_p)
                    return {"verdict": "pass", "reason": "ok"}

                eval_case = EvalCase(
                    case_id="e2e_p1",
                    split="dev",
                    category="answer",
                    intent_group="g1",
                    question="几点开门",
                    expected_action="answer",
                    expected_preset_ids=("preset_hours",),
                )
                static_c = root / "static_c"
                static_c.mkdir()
                (static_c / "1.hours.md").write_text(
                    '---\nid: "preset_hours"\ntitle: "开馆时间"\naliases:\n  - "几点开门"\n'
                    'applicability: "常规"\n---\n8:00-22:30\n',
                    encoding="utf-8",
                )
                report = await asyncio.to_thread(
                    run_e2e_eval,
                    [eval_case],
                    corpus_dir=static_c,
                    index_dir=root / "empty_idx",
                    prompts_dir=prompts_dir,
                    policies_dir=policies_dir,
                    use_judge=True,
                    judge_llm=spy_judge,
                    require_decision_model=False,
                )
                self.assertTrue(report["passed"])
                self.assertEqual(judge_prompts, ['CUSTOM_JUDGE_PROMPT {"verdict": "pass"|"fail"}'])
            finally:
                store.close()

if __name__ == "__main__":
    from test_runtime_prompts_policies_policies_runtime_wiring import PoliciesRuntimeWiringTests as _PoliciesRuntimeWiringTests
    from test_runtime_prompts_policies_assets_migration_monitor_restore_cli_lifespan import AssetsMigrationMonitorRestoreCLILifespanTests as _AssetsMigrationMonitorRestoreCLILifespanTests
    unittest.main()
