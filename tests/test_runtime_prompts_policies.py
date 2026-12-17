"""End-to-end runtime tests for Wave 2 PromptCatalog and PolicyCatalog wiring."""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("WECHAT_TOKEN", "test-only-token")
import app as wechat_app
import relay_receiver
import support_backend
from support_backend import __main__ as sb_main
from support_backend.articles import (
    ArticleArchiveStore,
    clean_wechat_html_to_markdown,
    normalize_wechat_article_items,
)
from support_backend.assets_migration import (
    ASSET_CATEGORIES,
    SEED_STATE_FILENAME,
    export_runtime_assets,
    is_category_seeded,
    migrate_runtime_assets,
    resolve_runtime_root,
)
from support_backend.db import BatchSnapshot, FlushOutcome, SupportStore
from support_backend.eval_export import export_eval_candidates, redact_eval_text
from support_backend.eval_runner import run_e2e_eval
from support_backend.eval_schema import EvalCase
from support_backend.eval_workspace import EvalWorkspace
from support_backend.knowledge import Tier2KnowledgeResponder, format_grounded_answer
from support_backend.learned_rules import validate_exact_candidate
from support_backend.llm_client import UnifiedModelRouter
from support_backend.model_config import ModelRegistry
from support_backend.monitor import BUILTIN_SERVICE_KEYS, ServiceMonitor
from support_backend.obsidian_cleaner import clean_obsidian_clipper_markdown
from support_backend.pipeline import SupportPipeline
from support_backend.policies import PolicyCatalog, write_policy_file
from support_backend.preset_workflow import (
    audit_preset_for_publish,
    deterministic_preset_guardrails,
    evaluate_and_generate_preset_proposal,
    generate_preset_proposal,
    maybe_scan_preset_draft,
)
from support_backend.presets import PresetCatalog, PresetDocument
from support_backend.prompts import PromptCatalog, write_prompt_file
from support_backend.responder import SupportResponder


_REPO_ROOT = Path(__file__).resolve().parents[1]
_SEED_ASSETS_DIR = _REPO_ROOT / "data" / "seed-assets"
_STATIC_CORPUS_DIR = _REPO_ROOT / "rag-poc" / "corpus"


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


def _make_models_config(path: Path) -> ModelRegistry:
    payload = {
        "version": 1,
        "allow_private_urls": True,
        "providers": [
            {
                "id": "prov_chat",
                "name": "Stub Chat",
                "base_url": "https://stub.invalid/v1",
                "api_key": "sk-stub",
                "protocol": "openai_chat",
                "enabled": True,
            }
        ],
        "models": [
            {
                "id": "m_chat",
                "provider_id": "prov_chat",
                "model_name": "stub-chat-model",
                "capabilities": ["chat"],
                "enabled": True,
            }
        ],
        "slots": {
            "tier1_decision": {"primary": "m_chat", "fallbacks": []},
            "tier2_rag_chat": {"primary": "m_chat", "fallbacks": []},
            "preset_workflow": {"primary": "m_chat", "fallbacks": []},
            "eval_judge": {"primary": "m_chat", "fallbacks": []},
        },
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return ModelRegistry(path)


class _FakeRetrievedItem:
    def __init__(self, text: str, metadata: dict[str, str], score: float = 0.9) -> None:
        self.score = score
        self._text = text
        self.metadata = metadata
        self.node = self

    def get_content(self) -> str:
        return self._text


class _FakeRetriever:
    def __init__(self, items: list[_FakeRetrievedItem]) -> None:
        self._items = items

    def retrieve(self, _query: str) -> list[_FakeRetrievedItem]:
        return list(self._items)


def _make_stub_knowledge_responder(
    *,
    model_router: UnifiedModelRouter,
    items: list[_FakeRetrievedItem],
    long_threshold: int = 20,
) -> Tier2KnowledgeResponder:
    kr = Tier2KnowledgeResponder.__new__(Tier2KnowledgeResponder)
    kr._env = None
    kr._timeout_seconds = 10.0
    kr._model_router = model_router
    kr._prompt_catalog_getter = None
    kr._policy_catalog_getter = None
    kr.index_dir = Path(".")
    kr.top_k = 4
    kr.min_score = 0.2
    kr.long_threshold = long_threshold
    import threading

    kr._lock = threading.Lock()
    kr._legacy_http_clients = []
    kr._embed_model = None
    kr._embed_signature = None
    kr._router_version = model_router.registry.version
    kr._index = None
    kr._retriever = _FakeRetriever(items)
    kr._llm = None
    return kr


def _make_flush_outcome(batch_id: int, reader_id: str, text: str, now_epoch: float) -> FlushOutcome:
    return FlushOutcome(
        batch=BatchSnapshot(
            batch_id=batch_id,
            account_id="gh_lib",
            reader_id=reader_id,
            status="flushed",
            first_received_at_epoch=now_epoch,
            last_received_at_epoch=now_epoch,
            quiet_deadline_epoch=now_epoch,
            max_deadline_epoch=now_epoch,
            flush_at_epoch=now_epoch,
            message_count=1,
            merged_text=text,
            flushed_at_epoch=now_epoch,
            route_stage="ready_for_triage",
            staff_case_id=None,
        ),
        event_seqs=(batch_id,),
        route_stage="ready_for_triage",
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


class PoliciesRuntimeWiringTests(unittest.IsolatedAsyncioTestCase):
    """Verify all 4 required system policy slots affect runtime modules and hot-reload."""

    async def test_learned_guardrails_preset_redaction_and_eval_export(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            policies_dir = root / "policies"
            migrate_runtime_assets(
                runtime_root=root,
                seed_assets_dir=_SEED_ASSETS_DIR,
                categories=("policies",),
            )

            # 1) Customize learned_guardrails: raise min_pattern_len=4 and add custom block token
            write_policy_file(
                policies_dir,
                policy_id="learned_guardrails",
                title="定制自学习护栏",
                config={
                    "min_pattern_len": 4,
                    "max_pattern_len": 12,
                    "max_regex_len": 100,
                    "personal_case_patterns": [r"秘密暗号"],
                    "hard_safety_block_patterns": [r"紧急代号"],
                    "incident_or_error_block_patterns": [r"故障代号"],
                },
            )

            # 2) Customize preset_and_redaction_guardrails: custom phone, email, one_off_phrases, eval phone
            write_policy_file(
                policies_dir,
                policy_id="preset_and_redaction_guardrails",
                title="定制预设与脱敏护栏",
                config={
                    "official_phone_patterns": [r"(?<!\d)9999-\d{4}(?!\d)"],
                    "eval_preserve_phone_patterns": [r"(?<!\d)9999-\d{4}(?!\d)"],
                    "official_emails": ["help@customlib.edu"],
                    "official_email_domains": ["dept.customlib.edu"],
                    "official_email_domain_prefixes": ["svc_@customlib.edu"],
                    "one_off_phrases": ["独家特办"],
                },
            )

            policy_cat = PolicyCatalog.from_dir(policies_dir)

            # Learned guardrails verification
            ok_short, r_short, _ = validate_exact_candidate(
                "开馆",
                target_kind="preset",
                target_id="preset_hours",
                policy_catalog=policy_cat,
            )
            self.assertFalse(ok_short)
            self.assertEqual(r_short, "too_short")

            ok_pers, r_pers, _ = validate_exact_candidate(
                "查看秘密暗号",
                target_kind="preset",
                target_id="preset_hours",
                policy_catalog=policy_cat,
            )
            self.assertFalse(ok_pers)
            self.assertEqual(r_pers, "personal_or_case_specific")

            ok_safe, r_safe, _ = validate_exact_candidate(
                "触发紧急代号",
                target_kind="preset",
                target_id="preset_hours",
                policy_catalog=policy_cat,
            )
            self.assertFalse(ok_safe)
            self.assertEqual(r_safe, "safety_keyword_blocked")

            # Preset redaction guardrails verification
            reasons_ok = deterministic_preset_guardrails(
                mode="create",
                target_preset_id="",
                preset_id="preset_custom_contact",
                title="联系馆方",
                aliases=("联系服务台",),
                applicability="适用于读者咨询公开联系方式的场景",
                body="请拨打 9999-1234 或发邮件至 help@customlib.edu 。",
                catalog=PresetCatalog(()),
                policy_catalog=policy_cat,
            )
            self.assertEqual(reasons_ok, [])

            reasons_bad = deterministic_preset_guardrails(
                mode="create",
                target_preset_id="",
                preset_id="preset_custom_bad",
                title="联系馆方",
                aliases=("联系服务台",),
                applicability="适用于读者咨询公开联系方式的场景",
                body="独家特办：请发邮件至 private@other.com 或拨打 0754-86503247。",
                catalog=PresetCatalog(()),
                policy_catalog=policy_cat,
            )
            joined_reasons = " ".join(reasons_bad)
            self.assertIn("电子邮箱", joined_reasons)
            self.assertIn("独家特办", joined_reasons)
            # 0754-86503247 was NOT in custom official_phone_patterns so 8 digits got flagged too
            self.assertIn("8-18 位连续数字", joined_reasons)

            # Eval export phone preservation override
            redacted, tags = redact_eval_text(
                "服务电话 9999-5678，学号 2026123456，旧电话 0754-86503247",
                policy_catalog=policy_cat,
            )
            self.assertIn("9999-5678", redacted)
            self.assertNotIn("2026123456", redacted)
            self.assertIn("[REDACTED_ID]", redacted)
            self.assertEqual(tags, ("long_id",))

            db_path = root / "eval_export.db"
            store = SupportStore(db_path)
            try:
                store.create_staff_case(
                    account_id="gh_lib",
                    reader_id="r_exp",
                    summary="咨询",
                    latest_message="电话 9999-5678 学号 2026123456",
                )
            finally:
                store.close()
            out_jsonl = root / "candidates.jsonl"
            exp_summary = export_eval_candidates(
                db_path=db_path,
                out_path=out_jsonl,
                policy_catalog=policy_cat,
            )
            self.assertEqual(exp_summary["exported_count"], 1)
            exported_q = json.loads(out_jsonl.read_text(encoding="utf-8").strip())["question"]
            self.assertIn("9999-5678", exported_q)
            self.assertIn("[REDACTED_ID]", exported_q)

    def test_article_cleaning_rules_and_site_branding_citation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            policies_dir = root / "policies"
            migrate_runtime_assets(
                runtime_root=root,
                seed_assets_dir=_SEED_ASSETS_DIR,
                categories=("policies",),
            )

            write_policy_file(
                policies_dir,
                policy_id="article_cleaning_rules",
                title="定制文章清洗规则",
                config={
                    "chrome_patterns": [r"^CUSTOM_CHROME_LINE$"],
                    "unambiguous_credit_roles": ["特邀编辑"],
                    "casual_paren_fillers": ["定制口语后缀"],
                    "plain_list_headings": ["定制列表标题"],
                    "excluded_pseudo_headings": ["排除伪标题"],
                },
            )
            write_policy_file(
                policies_dir,
                policy_id="site_branding",
                title="定制站点品牌",
                config={
                    "site_name": "定制图书馆客服",
                    "organization_name": "定制机构",
                    "footer_brand": "定制页脚",
                    "login_title": "定制登录",
                    "default_source_url": "https://custom.lib.edu/",
                    "long_citation_with_section": "详情见 {source_url} [{section_title}]。",
                    "long_citation_url_only": "详情见 {source_url}。",
                },
            )
            policy_cat = PolicyCatalog.from_dir(policies_dir)

            # Obsidian cleaner with custom PolicyCatalog
            raw_obs = (
                "---\n"
                "title: 测试推文\n"
                "source: https://mp.weixin.qq.com/s/test123\n"
                "---\n"
                "CUSTOM_CHROME_LINE\n\n"
                "**排除伪标题**\n\n"
                "**定制标题** （定制口语后缀！）\n\n"
                "正文段落内容。\n\n"
                "定制列表标题\n"
                "- 第一条清单\n\n"
                "特邀编辑：张三\n"
            )
            cleaned_obs = clean_obsidian_clipper_markdown(raw_obs, policy_catalog=policy_cat)
            self.assertNotIn("CUSTOM_CHROME_LINE", cleaned_obs.body_markdown)
            self.assertNotIn("特邀编辑", cleaned_obs.body_markdown)
            self.assertIn("## 定制标题", cleaned_obs.body_markdown)
            self.assertIn("## 定制列表标题", cleaned_obs.body_markdown)
            self.assertNotIn("## 排除伪标题", cleaned_obs.body_markdown)

            # WeChat HTML cleaner & ArticleArchiveStore with policy_catalog_getter
            raw_html = (
                "<p>CUSTOM_CHROME_LINE</p>"
                "<p><strong>排除伪标题</strong></p>"
                "<p><strong>可提升标题</strong></p>"
                "<p>这里是详细活动说明正文。</p>"
            )
            cleaned_html_md = clean_wechat_html_to_markdown(raw_html, policy_catalog=policy_cat)
            self.assertNotIn("CUSTOM_CHROME_LINE", cleaned_html_md)
            self.assertNotIn("## 排除伪标题", cleaned_html_md)
            self.assertIn("## 可提升标题", cleaned_html_md)

            archive_dir = root / "articles"
            store = ArticleArchiveStore(archive_dir, policy_catalog_getter=lambda: policy_cat)
            records = normalize_wechat_article_items({
                "articles": [
                    {
                        "article_id": "art1",
                        "title": "活动通知",
                        "content": raw_html,
                        "url": "https://mp.weixin.qq.com/s/art1",
                        "update_timestamp": 1700000000,
                    }
                ]
            })
            ingest_res = store.ingest_articles(records)
            self.assertEqual(ingest_res.created, 1)
            stored_md = next(archive_dir.glob("*.md")).read_text(encoding="utf-8")
            self.assertNotIn("CUSTOM_CHROME_LINE", stored_md)
            self.assertIn("## 可提升标题", stored_md)

            # Site branding long citation override in format_grounded_answer
            formatted, is_long = format_grounded_answer(
                answer="A" * 50,
                short_conclusion="简短结论。",
                source_url="https://custom.lib.edu/doc",
                section_title="借阅须知",
                long_threshold=10,
                site_branding=policy_cat.site_branding,
            )
            self.assertTrue(is_long)
            self.assertEqual(
                formatted,
                "简短结论。\n\n详情见 https://custom.lib.edu/doc [借阅须知]。",
            )


class AssetsMigrationMonitorRestoreCLILifespanTests(unittest.IsolatedAsyncioTestCase):
    """Verify 6-category migration, monitor degradation, pipeline restore, CLI, app.py, and lifespan."""

    def test_six_category_migration_preserves_already_seeded_four(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            static_c = root / "static"
            static_c.mkdir()
            (static_c / "0.doc.md").write_text("---\ntitle: Doc\n---\nBody\n", encoding="utf-8")
            (static_c / "1.pre.md").write_text(
                '---\nid: "p1"\ntitle: "Pre"\naliases:\n  - "a"\n---\nBody\n',
                encoding="utf-8",
            )
            runtime_root = root / "runtime"

            # First seed ONLY the original 4 categories
            first = migrate_runtime_assets(
                runtime_root=runtime_root,
                static_corpus_dir=static_c,
                seed_assets_dir=_SEED_ASSETS_DIR,
                categories=("corpus", "presets", "templates", "filters"),
            )
            for cat in ("corpus", "presets", "templates", "filters"):
                self.assertTrue(first["categories"][cat]["seeded_now"])

            # Delete one seeded template to verify it won't be resurrected
            (runtime_root / "templates" / "fallback.md").unlink()

            # Now run full 6-category migration
            second = migrate_runtime_assets(
                runtime_root=runtime_root,
                static_corpus_dir=static_c,
                seed_assets_dir=_SEED_ASSETS_DIR,
            )
            for cat in ("corpus", "presets", "templates", "filters"):
                self.assertTrue(second["categories"][cat]["already_seeded"])
                self.assertEqual(second["categories"][cat]["copied"], [])
            self.assertFalse((runtime_root / "templates" / "fallback.md").exists())

            for cat in ("prompts", "policies"):
                self.assertFalse(second["categories"][cat]["already_seeded"])
                self.assertTrue(second["categories"][cat]["seeded_now"])
                self.assertTrue(is_category_seeded(runtime_root, cat))
            self.assertIn("BASE.md", second["categories"]["prompts"]["copied"])
            self.assertEqual(len(second["categories"]["policies"]["copied"]), 4)

            # resolve_runtime_root supports prompts_dir & policies_dir
            self.assertEqual(
                resolve_runtime_root(prompts_dir=runtime_root / "prompts"),
                runtime_root,
            )
            self.assertEqual(
                resolve_runtime_root(policies_dir=runtime_root / "policies"),
                runtime_root,
            )

            # Deleted prompt/policy is not resurrected on subsequent runs
            (runtime_root / "prompts" / "clarify_question.md").unlink()
            (runtime_root / "policies" / "site_branding.md").unlink()
            third = migrate_runtime_assets(
                runtime_root=runtime_root,
                static_corpus_dir=static_c,
                seed_assets_dir=_SEED_ASSETS_DIR,
            )
            for cat in ASSET_CATEGORIES:
                self.assertTrue(third["categories"][cat]["already_seeded"])
                self.assertEqual(third["categories"][cat]["copied"], [])
            self.assertFalse((runtime_root / "prompts" / "clarify_question.md").exists())
            self.assertFalse((runtime_root / "policies" / "site_branding.md").exists())

            # Export all 6 categories cleanly
            export_dir = root / "export6"
            exported = export_runtime_assets(runtime_root=runtime_root, target_dir=export_dir)
            self.assertEqual(set(exported.keys()), set(ASSET_CATEGORIES))
            self.assertIn(export_dir / "prompts" / "BASE.md", exported["prompts"])
            self.assertNotIn(export_dir / "prompts" / "clarify_question.md", exported["prompts"])
            self.assertEqual(len(exported["policies"]), 3)

    async def test_monitor_surfaces_prompt_policy_errors_and_pipeline_restore_reloads(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            prompts_dir = root / "prompts"
            policies_dir = root / "policies"
            index_dir = root / "index_v2"
            _write_minimal_index(index_dir)

            migrate_runtime_assets(
                runtime_root=root,
                seed_assets_dir=_SEED_ASSETS_DIR,
                categories=("templates", "filters", "prompts", "policies"),
            )

            # Inject 1 corrupt prompt and 1 corrupt policy
            (prompts_dir / "broken_prompt.md").write_text("bad prompt", encoding="utf-8")
            (policies_dir / "broken_policy.md").write_text("bad policy", encoding="utf-8")

            store = SupportStore(root / "support.db")
            try:
                backup_path = root / "backup.sqlite"
                store.export_sqlite_backup(backup_path)
                responder = SupportResponder(
                    store=store,
                    preset_catalog=PresetCatalog(()),
                    knowledge_responder=object(),  # type: ignore[arg-type]
                    templates_dir=root / "templates",
                    filters_dir=root / "filters",
                    prompts_dir=prompts_dir,
                    policies_dir=policies_dir,
                )
                errs = responder.get_asset_load_errors()
                self.assertEqual({e["category"] for e in errs}, {"prompts", "policies"})
                self.assertEqual(
                    {e["filename"] for e in errs},
                    {"broken_prompt.md", "broken_policy.md"},
                )

                monitor = ServiceMonitor(store, env={}, responder=responder, index_dir=index_dir)
                self.assertEqual(len(BUILTIN_SERVICE_KEYS), 8)
                res_deg = await monitor.probe_one("rag_index")
                self.assertEqual(res_deg["status"], "degraded")
                self.assertEqual(res_deg["error_code"], "asset_load_errors")
                self.assertEqual(res_deg["detail"]["prompt_count"], 8)
                self.assertEqual(res_deg["detail"]["policy_count"], 4)
                self.assertEqual(res_deg["detail"]["asset_load_error_count"], 2)
                self.assertIn("broken_prompt.md", res_deg["summary"])
                self.assertIn("broken_policy.md", res_deg["summary"])

                # Remove broken files and modify valid prompt/policy, then test restore_from_sqlite reload!
                (prompts_dir / "broken_prompt.md").unlink()
                (policies_dir / "broken_policy.md").unlink()
                write_prompt_file(
                    prompts_dir,
                    prompt_id="clarify_question",
                    title="恢复后澄清",
                    body="POST_RESTORE_CLARIFY",
                )
                write_policy_file(
                    policies_dir,
                    policy_id="site_branding",
                    title="恢复后品牌",
                    config={
                        "site_name": "恢复后站点名",
                        "organization_name": "机构",
                        "footer_brand": "页脚",
                        "login_title": "登录",
                        "default_source_url": "https://www.lib.stu.edu.cn/",
                        "long_citation_with_section": "详见 {source_url} [{section_title}]",
                        "long_citation_url_only": "详见 {source_url}",
                    },
                )
                pipeline = SupportPipeline(store, responder=responder)
                await pipeline.restore_from_sqlite(backup_path, include_config=True)

                self.assertEqual(
                    responder.get_prompt_catalog().get_prompt_text("clarify_question"),
                    "POST_RESTORE_CLARIFY",
                )
                self.assertEqual(
                    responder.get_policy_catalog().site_branding.site_name,
                    "恢复后站点名",
                )
                res_ok = await monitor.probe_one("rag_index")
                self.assertEqual(res_ok["status"], "ok")
                self.assertEqual(res_ok["detail"]["asset_load_error_count"], 0)
            finally:
                store.close()

    def test_cli_migrate_export_eval_workspace_app_env_and_lifespan(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            runtime_root = root / "runtime"
            export_dir = root / "exported"
            db_path = runtime_root / "library-support.db"
            SupportStore(db_path).close()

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
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            rep = json.loads(buf.getvalue())
            self.assertEqual(len(rep["categories"]), len(ASSET_CATEGORIES))
            self.assertTrue(rep["categories"]["prompts"]["seeded_now"])
            self.assertTrue(rep["categories"]["policies"]["seeded_now"])
            self.assertTrue(rep["categories"]["eval"]["seeded_now"])

            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = sb_main.main(
                    [
                        "export-assets",
                        "--runtime-root",
                        str(runtime_root),
                        "--to",
                        str(export_dir),
                        "--categories",
                        "prompts,policies",
                        "--json",
                    ]
                )
            self.assertEqual(rc2, 0)
            exp = json.loads(buf2.getvalue())
            self.assertTrue((export_dir / "prompts" / "BASE.md").is_file())
            self.assertEqual(len(exp["categories"]["policies"]), 4)

            # EvalWorkspace accepts prompts_dir / policies_dir
            cases_path = root / "cases.jsonl"
            cases_path.write_text(
                json.dumps(
                    {
                        "case_id": "ws_p1",
                        "split": "dev",
                        "category": "answer",
                        "intent_group": "g_ws",
                        "question": "你好",
                        "expected_action": "greeting",
                        "expected_filter_category": "greeting",
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            ws = EvalWorkspace(
                static_cases_path=cases_path,
                runtime_dir=root / "eval_rt",
                corpus_dir=_STATIC_CORPUS_DIR,
                index_dir=root / "empty_idx",
                prompts_dir=runtime_root / "prompts",
                policies_dir=runtime_root / "policies",
            )
            probe = ws.run_sandbox_probe(question="你好")
            self.assertEqual(probe["filter_category"], "greeting")

            # Lazy exports & systemd unit
            for sym in ("PromptCatalog", "PolicyCatalog", "render_prompt_placeholders"):
                self.assertIsNotNone(getattr(support_backend, sym))
            svc = (_REPO_ROOT / "wechat-relay.service").read_text(encoding="utf-8")
            self.assertIn(
                "Environment=SUPPORT_PROMPTS_DIR=/var/lib/private/wechat-relay/prompts",
                svc,
            )
            self.assertIn(
                "Environment=SUPPORT_POLICIES_DIR=/var/lib/private/wechat-relay/policies",
                svc,
            )

            # Lifespan wires prompts_dir and policies_dir and cleans up on exit
            log_path = runtime_root / "relay.jsonl"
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
                        captured["prompts_dir"] = relay_receiver.app.state.prompts_dir
                        captured["policies_dir"] = relay_receiver.app.state.policies_dir
                        captured["prompt_count"] = len(resp.get_prompt_catalog().prompts)
                        captured["policy_count"] = len(resp.get_policy_catalog().policies)
                        captured["has_article_getter"] = (
                            relay_receiver.app.state.article_store._policy_catalog_getter is not None
                        )

            asyncio.run(run_lifespan())
            self.assertEqual(captured["prompts_dir"], db_path.parent / "prompts")
            self.assertEqual(captured["policies_dir"], db_path.parent / "policies")
            self.assertEqual(captured["prompt_count"], 8)
            self.assertEqual(captured["policy_count"], 4)
            self.assertTrue(captured["has_article_getter"])
            self.assertIsNone(getattr(relay_receiver.app.state, "prompts_dir", None))
            self.assertIsNone(getattr(relay_receiver.app.state, "policies_dir", None))

            # app.py WECHAT_MAINTENANCE_FALLBACK_REPLY env override & default
            default_reply = wechat_app._DEFAULT_FORWARD_MAINTENANCE_FALLBACK_REPLY
            self.assertIn("0754-8650 3247", default_reply)
            with patch.dict(
                os.environ,
                {"WECHAT_MAINTENANCE_FALLBACK_REPLY": "系统维护中，请稍候"},
                clear=False,
            ):
                reloaded = importlib.reload(wechat_app)
                self.assertEqual(
                    reloaded._FORWARD_MAINTENANCE_FALLBACK_REPLY,
                    "系统维护中，请稍候",
                )
            reloaded_default = importlib.reload(wechat_app)
            self.assertEqual(reloaded_default._FORWARD_MAINTENANCE_FALLBACK_REPLY, default_reply)


if __name__ == "__main__":
    unittest.main()
