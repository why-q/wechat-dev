"""Unit tests for EvalWorkspace runtime overlay, sandbox probe, reports, and candidate scan."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from support_backend.db import SupportStore
from support_backend.decision_client import DecisionAnswer
from support_backend.eval_schema import EvalCase, EvalFixture, EvidenceRef
from support_backend.eval_workspace import EvalWorkspace

REPO_ROOT = Path(__file__).resolve().parents[1]
CORPUS_DIR = REPO_ROOT / "rag-poc" / "corpus"
V1_CASES = REPO_ROOT / "data" / "eval" / "eval_cases.v1.jsonl"


class TestEvalWorkspace(unittest.TestCase):
    def test_merged_cases_overlay_save_delete_and_deterministic_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = EvalWorkspace(
                static_cases_path=V1_CASES,
                runtime_dir=Path(tmp) / "eval_rt",
                corpus_dir=CORPUS_DIR,
                index_dir=REPO_ROOT / "rag-poc" / "index_v2",
                env_map={},
            )
            cases, custom_ids = ws.load_merged_cases(split="all")
            self.assertEqual(len(cases), 60)
            self.assertEqual(custom_ids, frozenset())

            # Save a new custom case
            new_case = EvalCase(
                case_id="custom_eval_001",
                split="dev",
                category="filter_guard",
                intent_group="custom_emergency_fire",
                question="二楼阅览室起火冒烟了！",
                expected_action="emergency",
                expected_filter_category="emergency",
            )
            ws.save_custom_case(new_case)

            cases2, custom_ids2 = ws.load_merged_cases(split="all")
            self.assertEqual(len(cases2), 61)
            self.assertIn("custom_eval_001", custom_ids2)

            # Validation rejects split leakage before writing
            bad_case = EvalCase(
                case_id="custom_bad_leak",
                split="holdout",
                category="filter_guard",
                intent_group="custom_emergency_fire",
                question="着火了救命",
                expected_action="emergency",
            )
            with self.assertRaises(ValueError):
                ws.save_custom_case(bad_case)

            # Deterministic sync run persists report
            report_id, job = ws.run_sync_or_start_job(layer="deterministic", split="all")
            self.assertIsNotNone(report_id)
            self.assertIsNone(job)
            reports = ws.list_reports()
            self.assertEqual(len(reports), 1)
            loaded = ws.load_report(report_id)
            self.assertIsNotNone(loaded)
            self.assertTrue(loaded["passed"])
            self.assertEqual(loaded["total_cases"], 61)

            # Delete custom case
            self.assertTrue(ws.delete_custom_case("custom_eval_001"))
            cases3, custom_ids3 = ws.load_merged_cases(split="all")
            self.assertEqual(len(cases3), 60)
            self.assertEqual(custom_ids3, frozenset())

    def test_sandbox_probe_runs_exact_alias_and_filter_without_network(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = EvalWorkspace(
                static_cases_path=V1_CASES,
                runtime_dir=Path(tmp) / "eval_rt",
                corpus_dir=CORPUS_DIR,
                index_dir=Path(tmp) / "no_index",
                env_map={},
            )
            alias_res = ws.run_sandbox_probe(question="图书续借")
            self.assertEqual(alias_res["filter_category"], "question")
            self.assertEqual(alias_res["stage_path"], "exact_alias")
            self.assertEqual(alias_res["preset_id"], "preset_book_renewal")
            self.assertIn("15 天", alias_res["reply_text"])
            self.assertFalse(alias_res["create_staff_todo"])

            emg_res = ws.run_sandbox_probe(question="我被锁在图书馆里面出不去了！")
            self.assertEqual(emg_res["filter_category"], "emergency")
            self.assertTrue(emg_res["create_staff_todo"])

            ack_res = ws.run_sandbox_probe(
                question="谢谢老师",
                fixture=EvalFixture(
                    kind="active_staff_case",
                    case_status="replied",
                    case_summary="测试工单",
                    recent_messages=({"role": "reader", "content": "问题"},),
                ),
            )
            self.assertEqual(ack_res["filter_category"], "invalid")

    def test_scan_candidates_reads_db_readonly_and_caches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "prod.db"
            store = SupportStore(db_path, merge_enabled=False)
            try:
                store.create_staff_case(
                    account_id="acc1",
                    reader_id="oSecretOpenId12345678901234",
                    summary="我的学号202312345678预约不了静音舱",
                    latest_message="我的学号202312345678预约不了静音舱，电话13800138000",
                )
            finally:
                store.close()
            ws = EvalWorkspace(
                static_cases_path=V1_CASES,
                runtime_dir=Path(tmp) / "eval_rt",
                corpus_dir=CORPUS_DIR,
                index_dir=Path(tmp) / "no_index",
                db_path=db_path,
                env_map={},
            )
            summary = ws.scan_candidates(days=7, limit=20)
            self.assertEqual(summary["exported_count"], 1)
            cached = ws.load_cached_candidates()
            self.assertEqual(len(cached), 1)
            self.assertNotIn("202312345678", cached[0]["question"])
            self.assertNotIn("13800138000", cached[0]["question"])
            self.assertIn("[REDACTED_ID]", cached[0]["question"])
            self.assertIn("[REDACTED_PHONE]", cached[0]["question"])

    def test_sandbox_probe_active_staff_case_and_clarification_fixtures_close_store(self) -> None:
        class _StubDecisionClient:
            def evaluate(self, *, state, questions, timeout_seconds=None):
                if "case_relation" in questions:
                    return (
                        {
                            "route": DecisionAnswer(choice="staff_action", confidence=0.9),
                            "preset_id": DecisionAnswer(choice="none", confidence=0.9),
                            "case_relation": DecisionAnswer(choice="same_case_followup", confidence=0.92),
                        },
                        15,
                    )
                return (
                    {
                        "route": DecisionAnswer(choice="public_qa", confidence=0.9),
                        "preset_id": DecisionAnswer(choice="preset_book_renewal", confidence=0.95),
                    },
                    12,
                )

        with tempfile.TemporaryDirectory() as tmp:
            ws = EvalWorkspace(
                static_cases_path=V1_CASES,
                runtime_dir=Path(tmp) / "eval_rt",
                corpus_dir=CORPUS_DIR,
                index_dir=Path(tmp) / "no_index",
                env_map={},
            )
            close_calls = 0
            orig_close = SupportStore.close

            def spy_close(self_store: SupportStore) -> None:
                nonlocal close_calls
                close_calls += 1
                orig_close(self_store)

            with patch.object(SupportStore, "close", spy_close):
                # active_staff_case with staff message (used to crash with TypeError: reply_text=)
                res_staff = ws.run_sandbox_probe(
                    question="我换了东海岸馆区还是约不了静音舱",
                    fixture=EvalFixture(
                        kind="active_staff_case",
                        case_status="replied",
                        case_summary="静音舱预约异常",
                        recent_messages=(
                            {"role": "reader", "content": "静音舱预约不了"},
                            {"role": "staff", "content": "请切换东海岸馆区重试"},
                        ),
                    ),
                    decision_client=_StubDecisionClient(),
                )
                self.assertEqual(res_staff["error"], "")
                self.assertEqual(res_staff["stage_path"], "decision_case_followup")

                # active_clarification fixture
                res_clarify = ws.run_sandbox_probe(
                    question="我说的是图书续借",
                    fixture=EvalFixture(
                        kind="active_clarification",
                        original_question="续借",
                        clarify_prompt="请问您咨询图书续借还是研讨室续时？",
                    ),
                    decision_client=_StubDecisionClient(),
                )
                self.assertEqual(res_clarify["error"], "")
                self.assertEqual(res_clarify["stage_path"], "decision_preset")
                self.assertEqual(res_clarify["preset_id"], "preset_book_renewal")

            self.assertEqual(close_calls, 2)

    def test_dynamic_corpus_and_runtime_index_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            dyn_corpus = tmp_path / "dyn_corpus"
            dyn_corpus.mkdir()
            (dyn_corpus / "0. 静音舱使用指南.md").write_text(
                '---\ntitle: "静音舱使用指南"\nsource: "https://lib.example.edu/pod"\n---\n## 静音舱预约流程\n\n通过空间小程序预约。\n',
                encoding="utf-8",
            )
            static_idx = tmp_path / "static_idx"
            static_idx.mkdir()
            runtime_idx = tmp_path / "runtime_idx"
            runtime_idx.mkdir()

            ws = EvalWorkspace(
                static_cases_path=V1_CASES,
                runtime_dir=tmp_path / "eval_rt",
                corpus_dir=CORPUS_DIR,
                index_dir=static_idx,
                dynamic_corpus_dir=dyn_corpus,
                runtime_index_dir=runtime_idx,
                env_map={},
            )
            # Before runtime_idx has docstore.json -> falls back to static_idx
            self.assertEqual(ws.active_index_dir(), static_idx)
            # Once runtime_idx/docstore.json exists -> switches dynamically to runtime_idx
            (runtime_idx / "docstore.json").write_text("{}", encoding="utf-8")
            self.assertEqual(ws.active_index_dir(), runtime_idx)

            # Custom case referencing dynamic 0.*.md passes validation
            dyn_case = EvalCase(
                case_id="custom_dyn_001",
                split="dev",
                category="answer",
                intent_group="custom_dyn_pod_guide",
                question="静音舱怎么预约流程？",
                expected_action="answer",
                evidence_refs=(
                    EvidenceRef(
                        file_name="0. 静音舱使用指南.md",
                        section_title="静音舱预约流程",
                        source_url="https://lib.example.edu/pod",
                    ),
                ),
            )
            ws.save_custom_case(dyn_case)
            report_id, _ = ws.run_sync_or_start_job(layer="deterministic", split="all")
            loaded = ws.load_report(report_id)
            self.assertIsNotNone(loaded)
            self.assertTrue(loaded["passed"])

    def test_corrupt_report_resilience_and_colliding_report_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = EvalWorkspace(
                static_cases_path=V1_CASES,
                runtime_dir=Path(tmp) / "eval_rt",
                corpus_dir=CORPUS_DIR,
                index_dir=Path(tmp) / "no_index",
                env_map={},
            )
            ws._ensure_dirs()
            # Write one valid older report and one corrupt newer report
            (ws.reports_dir / "20261201-100000-dev-e2e.json").write_text(
                json.dumps({"report_id": "20261201-100000-dev-e2e", "layer": "e2e", "passed": True}),
                encoding="utf-8",
            )
            (ws.reports_dir / "20261201-100005-dev-e2e.json").write_text("{corrupt", encoding="utf-8")

            # Explicit corrupt report_id returns None instead of raising JSONDecodeError
            self.assertIsNone(ws.load_report("20261201-100005-dev-e2e"))
            # Omitting report_id skips corrupt newest file and returns latest valid report
            latest = ws.load_report(None)
            self.assertIsNotNone(latest)
            self.assertEqual(latest["report_id"], "20261201-100000-dev-e2e")

            # Colliding timestamps disambiguate with -2, -3
            fixed_now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone(timedelta(hours=8)))
            with patch("support_backend.eval_workspace.datetime") as mock_dt:
                mock_dt.now.return_value = fixed_now
                id1 = ws._save_report_with_meta({"layer": "deterministic", "passed": True}, layer="deterministic", split="dev")
                id2 = ws._save_report_with_meta({"layer": "deterministic", "passed": True}, layer="deterministic", split="dev")
                id3 = ws._save_report_with_meta({"layer": "deterministic", "passed": True}, layer="deterministic", split="dev")
            self.assertEqual(id1, "20261201-120000-dev-deterministic")
            self.assertEqual(id2, "20261201-120000-dev-deterministic-2")
            self.assertEqual(id3, "20261201-120000-dev-deterministic-3")
            self.assertEqual(ws.load_report(id2)["report_id"], id2)

    def test_error_redaction_and_thread_start_failure_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = EvalWorkspace(
                static_cases_path=V1_CASES,
                runtime_dir=Path(tmp) / "eval_rt",
                corpus_dir=CORPUS_DIR,
                index_dir=Path(tmp) / "no_index",
                env_map={},
            )
            # Unexpected exception in sandbox is redacted to safe tag (no secret leaked)
            with patch("support_backend.eval_workspace.PresetCatalog.from_corpus_dirs", side_effect=RuntimeError("db_secret=xyz999")):
                res = ws.run_sandbox_probe(question="借书规则是什么")
            self.assertEqual(res["error"], "RuntimeError")
            self.assertNotIn("xyz999", res["error"])

            # ValueError keeps explicit message
            with patch("support_backend.eval_workspace.PresetCatalog.from_corpus_dirs", side_effect=ValueError("invalid fixture input")):
                res_val = ws.run_sandbox_probe(question="借书规则是什么")
            self.assertEqual(res_val["error"], "invalid fixture input")

            # Background job failure redacts unexpected exception message
            with patch(
                "support_backend.eval_workspace.run_retrieval_eval",
                side_effect=RuntimeError("Bearer sk-top-secret-key"),
            ):
                ws.run_sync_or_start_job(layer="retrieval", split="dev")
                for _ in range(50):
                    job = ws.get_running_job()
                    if job is not None and job.get("status") == "failed":
                        break
                    time.sleep(0.02)
            job = ws.get_running_job()
            self.assertIsNotNone(job)
            self.assertEqual(job["status"], "failed")
            self.assertEqual(job["error"], "RuntimeError")
            self.assertNotIn("sk-top-secret-key", job["error"])

            # Thread.start() raising resets _running_job to None
            with patch.object(threading.Thread, "start", side_effect=RuntimeError("cannot spawn thread")):
                with self.assertRaises(RuntimeError):
                    ws.run_sync_or_start_job(layer="retrieval", split="dev")
            self.assertIsNone(ws.get_running_job())

    def test_save_report_prunes_oldest_files_beyond_max_reports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws_default = EvalWorkspace(
                static_cases_path=V1_CASES,
                runtime_dir=Path(tmp) / "eval_default",
                corpus_dir=CORPUS_DIR,
                index_dir=Path(tmp) / "no_index",
                env_map={},
            )
            self.assertEqual(ws_default.max_reports, 100)

            ws = EvalWorkspace(
                static_cases_path=V1_CASES,
                runtime_dir=Path(tmp) / "eval_prune",
                corpus_dir=CORPUS_DIR,
                index_dir=Path(tmp) / "no_index",
                env_map={},
                max_reports=3,
            )
            tz = timezone(timedelta(hours=8))
            saved_ids: list[str] = []
            for idx in range(5):
                fake_now = datetime(2026, 12, 1, 10, 0, idx, tzinfo=tz)
                with patch("support_backend.eval_workspace.datetime") as mock_dt:
                    mock_dt.now.return_value = fake_now
                    rid = ws._save_report_with_meta(
                        {"layer": "deterministic", "passed": True, "seq": idx},
                        layer="deterministic",
                        split="dev",
                    )
                saved_ids.append(rid)

            remaining_stems = sorted(p.stem for p in ws.reports_dir.glob("*.json"))
            self.assertEqual(remaining_stems, saved_ids[-3:])
            self.assertIsNone(ws.load_report(saved_ids[0]))
            self.assertIsNone(ws.load_report(saved_ids[1]))
            self.assertEqual(ws.load_report(saved_ids[-1])["seq"], 4)

            # Same-second burst exceeding max_reports keeps newest reports without deleting freshly written one.
            burst_now = datetime(2026, 12, 1, 11, 0, 0, tzinfo=tz)
            burst_ids: list[str] = []
            with patch("support_backend.eval_workspace.datetime") as mock_dt:
                mock_dt.now.return_value = burst_now
                for idx in range(5):
                    burst_ids.append(
                        ws._save_report_with_meta(
                            {"layer": "deterministic", "passed": True, "burst": idx},
                            layer="deterministic",
                            split="dev",
                        )
                    )
            remaining_burst = [item["report_id"] for item in ws.list_reports(limit=10)]
            self.assertEqual(remaining_burst, list(reversed(burst_ids[-3:])))
            self.assertEqual(ws.load_report(burst_ids[-1])["burst"], 4)

            # OSError during unlink is silently ignored.
            next_now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=tz)
            with (
                patch("support_backend.eval_workspace.datetime") as mock_dt,
                patch.object(Path, "unlink", side_effect=OSError("permission denied")),
            ):
                mock_dt.now.return_value = next_now
                final_id = ws._save_report_with_meta(
                    {"layer": "deterministic", "passed": True},
                    layer="deterministic",
                    split="dev",
                )
            self.assertIsNotNone(ws.load_report(final_id))

    def test_sandbox_probe_respects_disabled_models_json_embedding_slot(self) -> None:
        from support_backend.llm_client import UnifiedModelRouter
        from support_backend.model_config import (
            SLOT_RAG_EMBEDDING,
            SLOT_TIER2_RAG_CHAT,
            ModelRegistry,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            idx_dir = root / "index_v2"
            idx_dir.mkdir()
            (idx_dir / "docstore.json").write_text("{}", encoding="utf-8")

            reg = ModelRegistry(root / "models.json", env={})
            reg.upsert_provider(
                provider_id="chat_p",
                name="Chat",
                protocol="openai_chat",
                base_url="https://chat.example.com/v1",
                api_key="sk-chat-active",
                enabled=True,
            )
            reg.upsert_model(
                {
                    "id": "chat_m",
                    "provider_id": "chat_p",
                    "model_name": "chat-v1",
                    "capabilities": ["chat"],
                    "enabled": True,
                }
            )
            reg.update_slots(
                {
                    SLOT_TIER2_RAG_CHAT: {"primary": "chat_m", "fallbacks": []},
                    SLOT_RAG_EMBEDDING: {"primary": "", "fallbacks": []},
                }
            )
            router = UnifiedModelRouter(reg)
            ws = EvalWorkspace(
                static_cases_path=V1_CASES,
                runtime_dir=root / "eval",
                corpus_dir=CORPUS_DIR,
                index_dir=idx_dir,
                env_map={
                    "RAG_EMBEDDING_API_BASE": "https://legacy-emb.example.com/v1",
                    "RAG_EMBEDDING_API_KEY": "sk-legacy-emb",
                    "RAG_EMBEDDING_MODEL": "legacy-emb",
                    "RAG_LLM_API_BASE": "https://legacy-llm.example.com/v1",
                    "RAG_LLM_API_KEY": "sk-legacy-llm",
                    "RAG_LLM_MODEL": "legacy-llm",
                },
                model_router=router,
            )

            with patch(
                "support_backend.eval_runner.Tier2KnowledgeResponder",
                side_effect=AssertionError("Sandbox probe must not fall back to .env embedding"),
            ):
                res = ws.run_sandbox_probe(question="怎么借阅外文期刊？")
            self.assertEqual(res["error"], "")
            self.assertEqual(res["stage_path"], "tier2_unavailable_fallback")

    def test_sandbox_probe_respects_env_map_allow_private_for_decision_client(self) -> None:
        import os
        from support_backend.decision_client import SystemOneClient

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_allow = {
                "SUPPORT_ALLOW_PRIVATE_MODEL_URLS": "true",
                "SUPPORT_DECISION_BASE_URL": "http://192.168.1.10:8000",
                "SUPPORT_DECISION_API_KEY": "sk-lan-decision",
            }
            seen_urls: list[str] = []

            def fake_evaluate(self_client, *, state, questions, timeout_seconds=None):
                seen_urls.append(self_client.endpoint_url)
                return (
                    {
                        "route": DecisionAnswer(choice="public_qa", confidence=0.95),
                        "preset_id": DecisionAnswer(choice="preset_opening_hours", confidence=0.92),
                    },
                    25,
                )

            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("SUPPORT_ALLOW_PRIVATE_MODEL_URLS", None)

                ws_allow = EvalWorkspace(
                    static_cases_path=V1_CASES,
                    runtime_dir=root / "eval_allow",
                    corpus_dir=CORPUS_DIR,
                    index_dir=root / "no_index",
                    env_map=env_allow,
                    model_router=None,
                )
                with patch.object(SystemOneClient, "evaluate", fake_evaluate):
                    ok_res = ws_allow.run_sandbox_probe(question="晚上什么时候关门呀？")
                self.assertEqual(ok_res["error"], "")
                self.assertEqual(ok_res["stage_path"], "decision_preset")
                self.assertEqual(ok_res["preset_id"], "preset_opening_hours")
                self.assertEqual(seen_urls, ["http://192.168.1.10:8000/v1/systemone"])

                # Without SUPPORT_ALLOW_PRIVATE_MODEL_URLS in env_map (or os.environ), private LAN URL is rejected.
                ws_deny = EvalWorkspace(
                    static_cases_path=V1_CASES,
                    runtime_dir=root / "eval_deny",
                    corpus_dir=CORPUS_DIR,
                    index_dir=root / "no_index",
                    env_map={
                        "SUPPORT_DECISION_BASE_URL": "http://192.168.1.10:8000",
                        "SUPPORT_DECISION_API_KEY": "sk-lan-decision",
                    },
                    model_router=None,
                )
                deny_res = ws_deny.run_sandbox_probe(question="晚上什么时候关门呀？")
                self.assertIn("private IP", deny_res["error"])


if __name__ == "__main__":
    unittest.main()
