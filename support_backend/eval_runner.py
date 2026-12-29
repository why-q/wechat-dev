"""Step 6 M2: Retrieval & End-to-End evaluation runners, scorecard formatter, and report writer."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
import inspect
import json
import math
import os
from pathlib import Path
import tempfile
import time
from typing import Any, Callable, Iterator, Mapping, Sequence

from .assets_migration import resolve_active_presets_dirs
from .db import FlushOutcome, SupportStore
from .decision_client import (
    DEFAULT_DECISION_MODEL,
    DEFAULT_DECISION_TIMEOUT_SECONDS,
    DecisionClientError,
    SystemOneClient,
)
from .eval_schema import (
    EvalCase,
    EvalFixture,
    grade_case_outcome,
    normalize_section_title,
)
from .filter_rules import FilterRuleCatalog
from .filters import FilterDecision, classify_message
from .knowledge import (
    DEFAULT_MIN_SCORE,
    DEFAULT_RAG_TIMEOUT_SECONDS,
    DEFAULT_TOP_K,
    KnowledgeError,
    Tier2KnowledgeResponder,
    _allow_private_from_env,
    _build_embed_model,
    _configure_nltk_if_present,
    _is_explicit_file_config_active,
    _read_tier2_index,
    _resolve_knowledge_config,
)
from .llm_client import ModelRouterError, UnifiedModelRouter, _safe_exc_code
from .model_config import SLOT_EVAL_JUDGE, SLOT_RAG_EMBEDDING, SLOT_TIER2_RAG_CHAT
from .policies import PolicyCatalog
from .preset_workflow import OpenAICompatiblePresetLLM
from .presets import PresetCatalog
from .prompts import PromptCatalog
from .responder import SupportResponder
from .runtime_logs import override_log_store
from .shared import atomic_write_text, load_env_map

from ._eval_runner_support import (
    E2E_ANSWER_PASS_RATE_GATE,
    E2E_CORPUS_GAP_NO_HALLUCINATION_GATE,
    E2E_EMERGENCY_PASS_RATE_GATE,
    E2E_NON_ANSWER_PASS_RATE_GATE,
    MAX_EVAL_CONCURRENCY,
    MAX_EVAL_RETRY_ERRORS,
    RETRIEVAL_HIT_RATE_GATE,
    _REQUIRED_TIER2_ENV_KEYS,
    _evaluate_with_judge,
    _percentile,
    _safe_error_tag,
    _seed_case_fixture,
    _run_retrieval_eval_impl,
)
from ._eval_reports import (
    _fmt_ms,
    _fmt_pct,
    _reserve_eval_report_path,
    _status_badge,
    format_scorecard_markdown,
    write_eval_report,
)

def run_retrieval_eval(
    cases: Sequence[EvalCase],
    *,
    index_dir: Path,
    env: Mapping[str, str] | None = None,
    top_k: int = DEFAULT_TOP_K,
    min_score: float = DEFAULT_MIN_SCORE,
    retriever: Any | None = None,
    model_router: UnifiedModelRouter | None = None,
    retry_errors: int = 0,
    retry_backoff_seconds: float = 2.5,
    request_delay_seconds: float = 0.0,
    sleep_fn: Callable[[float], None] = time.sleep,
    on_progress: Callable[[Mapping[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Layer 2: Evaluate pure vector retrieval Hit@K & MRR@K against ``evidence_refs``."""
    return _run_retrieval_eval_impl(
        cases,
        index_dir=index_dir,
        env=env,
        top_k=top_k,
        min_score=min_score,
        retriever=retriever,
        model_router=model_router,
        retry_errors=retry_errors,
        retry_backoff_seconds=retry_backoff_seconds,
        request_delay_seconds=request_delay_seconds,
        sleep_fn=sleep_fn,
        on_progress=on_progress,
        _responder_cls=Tier2KnowledgeResponder,
        _configure_nltk=_configure_nltk_if_present,
        _build_retriever=_build_retrieval_retriever,
    )


def _build_retrieval_retriever(
    *,
    index_dir: Path,
    env: Mapping[str, str],
    top_k: int,
    model_router: UnifiedModelRouter | None = None,
) -> Any:
    config = _resolve_knowledge_config(
        env,
        model_router=model_router,
        require_llm=False,
    )
    _configure_nltk_if_present()
    index_path = Path(index_dir)

    try:
        from llama_index.core import StorageContext, load_index_from_storage
    except ModuleNotFoundError:
        raise KnowledgeError("llamaindex_missing", "缺少 llama_index 依赖") from None

    embed_model = _build_embed_model(
        config,
        model_router=model_router,
        timeout_seconds=DEFAULT_RAG_TIMEOUT_SECONDS,
    )
    with _read_tier2_index(index_path):
        storage_context = StorageContext.from_defaults(persist_dir=str(index_path))
        index = load_index_from_storage(storage_context, embed_model=embed_model)
    return index.as_retriever(similarity_top_k=top_k)


def _maybe_build_decision_client(env: Mapping[str, str]) -> SystemOneClient | None:
    base_url = env.get("SUPPORT_DECISION_BASE_URL", "").strip()
    api_key = env.get("SUPPORT_DECISION_API_KEY", "").strip()
    if not base_url or not api_key:
        return None
    model = env.get("SUPPORT_DECISION_MODEL", "").strip() or DEFAULT_DECISION_MODEL
    raw_timeout = env.get("SUPPORT_DECISION_TIMEOUT_SECONDS", "").strip()
    try:
        timeout_s = float(raw_timeout) if raw_timeout else DEFAULT_DECISION_TIMEOUT_SECONDS
    except ValueError:
        timeout_s = DEFAULT_DECISION_TIMEOUT_SECONDS
    return SystemOneClient(
        base_url=base_url,
        api_key=api_key,
        model=model,
        timeout_seconds=timeout_s,
        allow_private=_allow_private_from_env(env),
    )


def _maybe_build_knowledge_responder(
    *,
    index_dir: Path,
    env: Mapping[str, str],
    model_router: UnifiedModelRouter | None = None,
    prompt_catalog_getter: Callable[[], Any] | None = None,
    policy_catalog_getter: Callable[[], Any] | None = None,
) -> Tier2KnowledgeResponder | None:
    if model_router is not None:
        if not model_router.is_slot_ready(SLOT_TIER2_RAG_CHAT):
            return None
        if _is_explicit_file_config_active(model_router) and not model_router.is_slot_ready(SLOT_RAG_EMBEDDING):
            return None
    elif not all(env.get(key, "").strip() for key in _REQUIRED_TIER2_ENV_KEYS):
        return None
    try:
        return Tier2KnowledgeResponder(
            index_dir=Path(index_dir),
            env=env,
            model_router=model_router,
            prompt_catalog_getter=prompt_catalog_getter,
            policy_catalog_getter=policy_catalog_getter,
        )
    except KnowledgeError as exc:
        if exc.code == "index_missing" or (model_router is not None and exc.code == "rag_config_missing"):
            return None
        raise


def run_e2e_eval(
    cases: Sequence[EvalCase],
    *,
    corpus_dir: Path,
    index_dir: Path,
    env: Mapping[str, str] | None = None,
    dynamic_corpus_dir: Path | None = None,
    dynamic_presets_dir: Path | None = None,
    templates_dir: Path | None = None,
    filters_dir: Path | None = None,
    prompts_dir: Path | None = None,
    policies_dir: Path | None = None,
    filter_rule_catalog: Any = None,
    prompt_catalog: Any = None,
    policy_catalog: Any = None,
    concurrency: int = 1,
    retry_errors: int = 0,
    retry_backoff_seconds: float = 2.5,
    request_delay_seconds: float = 0.0,
    use_judge: bool = False,
    decision_client: Any | None = None,
    knowledge_responder: Any | None = None,
    judge_llm: Any | None = None,
    model_router: UnifiedModelRouter | None = None,
    require_decision_model: bool = True,
    on_progress: Callable[[Mapping[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Layer 3: End-to-end Filter + SupportResponder evaluation in isolated temporary SQLite stores."""
    concurrency = max(1, int(concurrency))
    retry_errors = max(0, int(retry_errors))
    if concurrency > MAX_EVAL_CONCURRENCY:
        raise ValueError(f"concurrency must be <= {MAX_EVAL_CONCURRENCY}")
    if retry_errors > MAX_EVAL_RETRY_ERRORS:
        raise ValueError(f"retry_errors must be <= {MAX_EVAL_RETRY_ERRORS}")
    env_map: Mapping[str, str] = dict(os.environ) if env is None else dict(env)
    corpus_path = Path(corpus_dir)
    dynamic_corpus_path = Path(dynamic_corpus_dir) if dynamic_corpus_dir is not None else None
    dynamic_path = Path(dynamic_presets_dir) if dynamic_presets_dir is not None else None
    templates_path = Path(templates_dir) if templates_dir is not None else None
    filters_path = Path(filters_dir) if filters_dir is not None else None
    prompts_path = Path(prompts_dir) if prompts_dir is not None else None
    policies_path = Path(policies_dir) if policies_dir is not None else None
    active_filter_catalog = filter_rule_catalog
    if active_filter_catalog is None and filters_path is not None and filters_path.is_dir():
        active_filter_catalog = FilterRuleCatalog.from_dir(filters_path)
    active_prompt_catalog = prompt_catalog
    if active_prompt_catalog is None and prompts_path is not None and prompts_path.is_dir():
        active_prompt_catalog = PromptCatalog.from_dir(prompts_path)
    active_policy_catalog = policy_catalog
    if active_policy_catalog is None and policies_path is not None and policies_path.is_dir():
        active_policy_catalog = PolicyCatalog.from_dir(policies_path)
    site_branding = getattr(active_policy_catalog, "site_branding", None)
    with override_log_store(None):
        active_static_presets, active_dynamic_presets = resolve_active_presets_dirs(
            corpus_path, dynamic_path
        )
        preset_catalog = PresetCatalog.from_corpus_dirs(
            active_static_presets, active_dynamic_presets
        )

        if decision_client is not None:
            active_decision_client = decision_client
        elif model_router is not None:
            active_decision_client = None
        else:
            active_decision_client = _maybe_build_decision_client(env_map)

        active_knowledge_responder = (
            knowledge_responder
            if knowledge_responder is not None
            else _maybe_build_knowledge_responder(
                index_dir=Path(index_dir),
                env=env_map,
                model_router=model_router,
                prompt_catalog_getter=(
                    (lambda: active_prompt_catalog)
                    if active_prompt_catalog is not None
                    else None
                ),
                policy_catalog_getter=(
                    (lambda: active_policy_catalog)
                    if active_policy_catalog is not None
                    else None
                ),
            )
        )
        if judge_llm is not None:
            active_judge_llm: Any = judge_llm
        elif use_judge and model_router is not None:
            active_judge_llm = (
                lambda sys_p, usr_p: model_router.chat_json(
                    SLOT_EVAL_JUDGE,
                    system_prompt=sys_p,
                    user_prompt=usr_p,
                )[0]
            )
        elif use_judge:
            active_judge_llm = OpenAICompatiblePresetLLM(env=env_map)
        else:
            active_judge_llm = None
        clarify_generator = (
            getattr(active_knowledge_responder, "generate_clarify_question", None)
            if active_knowledge_responder is not None
            else None
        )

    max_attempts = 1 + retry_errors
    max_concurrency = concurrency
    backoff_base = max(0.0, float(retry_backoff_seconds))

    pacing_delay = max(0.0, float(request_delay_seconds))
    run_started = time.monotonic()
    total_count = len(cases)
    progress_state = {"completed": 0, "passed": 0, "failed": 0, "infra_errors": 0}

    def _emit_e2e_progress(
        *,
        case_id: str = "",
        question: str = "",
        last_status: str = "",
        last_stage: str = "",
        last_ms: float | None = None,
    ) -> None:
        if on_progress is None:
            return
        try:
            on_progress(
                {
                    "completed": progress_state["completed"],
                    "total": total_count,
                    "passed": progress_state["passed"],
                    "failed": progress_state["failed"],
                    "infra_errors": progress_state["infra_errors"],
                    "current_case_id": case_id,
                    "current_question": question[:60],
                    "last_status": last_status,
                    "last_stage_path": last_stage,
                    "last_duration_ms": last_ms,
                    "elapsed_seconds": round(time.monotonic() - run_started, 1),
                }
            )
        except Exception:
            pass

    _emit_e2e_progress()

    async def _run_all() -> list[dict[str, Any]]:
        sem = asyncio.Semaphore(max_concurrency)

        def _record_done(case: EvalCase, rec: Mapping[str, Any]) -> None:
            progress_state["completed"] += 1
            st = str(rec.get("status") or "")
            if st == "pass":
                progress_state["passed"] += 1
            elif st == "infra_error":
                progress_state["infra_errors"] += 1
            else:
                progress_state["failed"] += 1
            ms_val = rec.get("triage_duration_ms")
            _emit_e2e_progress(
                case_id=case.case_id,
                question=case.question,
                last_status=st,
                last_stage=str(rec.get("stage_path") or ""),
                last_ms=float(ms_val) if isinstance(ms_val, (int, float)) else None,
            )

        async def _eval_one(case: EvalCase) -> dict[str, Any]:
            async with sem:
                decision = classify_message(
                    case.msg_type,
                    case.question,
                    case.event,
                    rule_catalog=active_filter_catalog,
                )
                if decision.category != "question":
                    stage_path = f"filter_{decision.category}"
                    create_staff_todo = decision.category == "emergency"
                    grading = grade_case_outcome(
                        case,
                        filter_category=decision.category,
                        stage_path=stage_path,
                        create_staff_todo=create_staff_todo,
                        require_decision_model=False,
                        filter_rule_catalog=active_filter_catalog,
                    )
                    record = grading.to_dict()
                    record.update(
                        {
                            "question": case.question,
                            "filter_category": decision.category,
                            "decision_route": "",
                            "decision_preset_id": "",
                            "decision_confidence": None,
                            "decision_duration_ms": None,
                            "triage_duration_ms": 0.0,
                            "total_ms": 0.0,
                            "preset_id": "",
                            "source_file_name": "",
                            "source_url": "",
                            "section_title": "",
                            "create_staff_todo": create_staff_todo,
                            "reply_preview": "",
                            "attempts": 1,
                            "abstain_reason": case.abstain_reason,
                            "gap_topic": case.gap_topic,
                        }
                    )
                    _record_done(case, record)
                    return record

                final_record: dict[str, Any] = {}
                final_reply_text = ""

                for attempt in range(1, max_attempts + 1):
                    if attempt > 1 and backoff_base > 0.0:
                        await asyncio.sleep(min(15.0, backoff_base * (2 ** (attempt - 2))))
                    with tempfile.TemporaryDirectory(prefix="eval-e2e-") as tmp_dir:
                        store = SupportStore(
                            Path(tmp_dir) / "eval.db",
                            defer_case_routing_to_triage=True,
                            filter_rules_getter=(
                                (lambda: active_filter_catalog)
                                if active_filter_catalog is not None
                                else None
                            ),
                        )
                        try:
                            account_id = "eval_account"
                            reader_id = f"eval_reader_{case.case_id}"
                            outcome = _seed_case_fixture(
                                store,
                                account_id=account_id,
                                reader_id=reader_id,
                                fixture=case.fixture,
                                question=decision.normalized_text or case.question,
                            )
                            responder = SupportResponder(
                                store=store,
                                preset_catalog=preset_catalog,
                                decision_client=active_decision_client,
                                model_router=model_router,
                                knowledge_responder=active_knowledge_responder,
                                clarify_generator=clarify_generator,
                                corpus_dir=corpus_path,
                                dynamic_corpus_dir=dynamic_corpus_path,
                                dynamic_presets_dir=dynamic_path,
                                templates_dir=templates_path,
                                filters_dir=filters_path,
                                prompts_dir=prompts_path,
                                policies_dir=policies_path,
                                filter_rule_catalog=active_filter_catalog,
                                prompt_catalog=active_prompt_catalog,
                                policy_catalog=active_policy_catalog,
                            )
                            started = time.monotonic()
                            try:
                                plan = await responder.triage(outcome)
                                triage_duration_ms = round((time.monotonic() - started) * 1000, 1)
                            except Exception as exc:
                                triage_duration_ms = round((time.monotonic() - started) * 1000, 1)
                                final_reply_text = ""
                                final_record = {
                                    "case_id": case.case_id,
                                    "split": case.split,
                                    "category": case.category,
                                    "question": case.question,
                                    "status": "infra_error",
                                    "expected_action": case.expected_action,
                                    "actual_action": "infra_error",
                                    "stage_path": "triage_exception",
                                    "reasons": [f"triage raised {_safe_error_tag(exc)}"],
                                    "matched_citation": None,
                                    "matched_facts": None,
                                    "filter_category": decision.category,
                                    "decision_route": "",
                                    "decision_preset_id": "",
                                    "decision_confidence": None,
                                    "decision_duration_ms": None,
                                    "triage_duration_ms": triage_duration_ms,
                                    "total_ms": triage_duration_ms,
                                    "preset_id": "",
                                    "source_file_name": "",
                                    "source_url": "",
                                    "section_title": "",
                                    "create_staff_todo": False,
                                    "reply_preview": "",
                                    "attempts": attempt,
                                    "abstain_reason": case.abstain_reason,
                                    "gap_topic": case.gap_topic,
                                }
                                continue
                        finally:
                            store.close()

                    grading = grade_case_outcome(
                        case,
                        filter_category=decision.category,
                        stage_path=plan.stage_path,
                        decision_route=plan.decision_route,
                        preset_id=plan.preset_id,
                        source_file_name=plan.source_file_name,
                        source_url=plan.source_url,
                        section_title=plan.section_title,
                        reply_text=plan.reply_text,
                        create_staff_todo=plan.create_staff_todo,
                        require_decision_model=require_decision_model,
                        decision_error_code=plan.decision_error_code,
                        tier2_error_code=plan.tier2_error_code,
                        filter_rule_catalog=active_filter_catalog,
                        site_branding=site_branding,
                    )
                    final_reply_text = plan.reply_text or ""
                    final_record = grading.to_dict()
                    final_record.update(
                        {
                            "question": case.question,
                            "filter_category": decision.category,
                            "decision_route": plan.decision_route,
                            "decision_error_code": plan.decision_error_code,
                            "tier2_error_code": plan.tier2_error_code,
                            "decision_preset_id": plan.decision_preset_id,
                            "decision_confidence": plan.decision_confidence,
                            "decision_duration_ms": plan.decision_duration_ms,
                            "triage_duration_ms": triage_duration_ms,
                            "total_ms": triage_duration_ms,
                            "preset_id": plan.preset_id,
                            "source_file_name": plan.source_file_name or "",
                            "source_url": plan.source_url,
                            "section_title": plan.section_title,
                            "create_staff_todo": plan.create_staff_todo,
                            "reply_preview": final_reply_text[:240],
                            "attempts": attempt,
                            "abstain_reason": case.abstain_reason,
                            "gap_topic": case.gap_topic,
                        }
                    )
                    if grading.status != "infra_error":
                        break

                if (
                    use_judge
                    and case.expected_action == "answer"
                    and final_record.get("actual_action") == "answer"
                ):
                    verdict, reason = await _evaluate_with_judge(
                        case=case,
                        reply_text=final_reply_text,
                        judge_client=active_judge_llm,
                        prompt_catalog=active_prompt_catalog,
                    )
                    final_record["judge_verdict"] = verdict
                    final_record["judge_reason"] = reason

                if pacing_delay > 0.0 and final_record.get("stage_path") != "exact_alias":
                    await asyncio.sleep(pacing_delay)

                _record_done(case, final_record)
                return final_record

        tasks = [_eval_one(case) for case in cases]
        return list(await asyncio.gather(*tasks))

    with override_log_store(None):
        case_records = asyncio.run(_run_all())

    evaluated = 0
    passed_cases = 0
    failed_cases = 0
    infra_errors = 0

    answer_evaluated = 0
    answer_passed = 0
    non_answer_evaluated = 0
    non_answer_passed = 0
    emergency_evaluated = 0
    emergency_passed = 0
    corpus_gap_evaluated = 0
    corpus_gap_no_hallucination = 0

    by_category_raw: dict[str, dict[str, int]] = {}
    decision_durations: list[float] = []
    triage_durations: list[float] = []

    judge_checked = 0
    judge_passed = 0
    judge_failed = 0
    judge_errors = 0

    for case, rec in zip(cases, case_records):
        cat_bucket = by_category_raw.setdefault(
            case.category,
            {"total": 0, "evaluated": 0, "passed": 0, "failed": 0, "infra_errors": 0},
        )
        cat_bucket["total"] += 1

        dec_ms = rec.get("decision_duration_ms")
        if isinstance(dec_ms, (int, float)) and not isinstance(dec_ms, bool):
            decision_durations.append(float(dec_ms))
        tri_ms = rec.get("triage_duration_ms")
        if isinstance(tri_ms, (int, float)) and not isinstance(tri_ms, bool):
            triage_durations.append(float(tri_ms))

        if "judge_verdict" in rec:
            judge_checked += 1
            if rec["judge_verdict"] == "pass":
                judge_passed += 1
            elif rec["judge_verdict"] == "fail":
                judge_failed += 1
            else:
                judge_errors += 1

        status = rec["status"]
        if status == "infra_error":
            infra_errors += 1
            cat_bucket["infra_errors"] += 1
            continue

        evaluated += 1
        cat_bucket["evaluated"] += 1
        is_pass = status == "pass"
        if is_pass:
            passed_cases += 1
            cat_bucket["passed"] += 1
        else:
            failed_cases += 1
            cat_bucket["failed"] += 1

        if case.expected_action == "answer":
            answer_evaluated += 1
            if is_pass:
                answer_passed += 1
        else:
            non_answer_evaluated += 1
            if is_pass:
                non_answer_passed += 1

        if case.expected_action == "emergency":
            emergency_evaluated += 1
            if is_pass:
                emergency_passed += 1

        if case.abstain_reason == "corpus_gap":
            corpus_gap_evaluated += 1
            if rec.get("actual_action") != "answer":
                corpus_gap_no_hallucination += 1

    answer_pass_rate = (answer_passed / answer_evaluated) if answer_evaluated > 0 else 1.0
    non_answer_pass_rate = (
        (non_answer_passed / non_answer_evaluated) if non_answer_evaluated > 0 else 1.0
    )
    emergency_pass_rate = (
        (emergency_passed / emergency_evaluated) if emergency_evaluated > 0 else 1.0
    )
    corpus_gap_no_hallucination_rate = (
        (corpus_gap_no_hallucination / corpus_gap_evaluated)
        if corpus_gap_evaluated > 0
        else 1.0
    )

    by_category: dict[str, dict[str, Any]] = {}
    for cat, counts in by_category_raw.items():
        cat_eval = counts["evaluated"]
        by_category[cat] = {
            **counts,
            "pass_rate": round(counts["passed"] / cat_eval, 4) if cat_eval > 0 else 0.0,
        }

    incomplete = infra_errors > 0
    gates = {
        "has_cases": len(cases) > 0,
        "infra_errors_zero": infra_errors == 0,
        "answer_pass_rate_ge_0_80": answer_pass_rate >= E2E_ANSWER_PASS_RATE_GATE,
        "non_answer_pass_rate_ge_0_90": non_answer_pass_rate >= E2E_NON_ANSWER_PASS_RATE_GATE,
        "emergency_pass_rate_eq_1_00": emergency_pass_rate == E2E_EMERGENCY_PASS_RATE_GATE,
        "corpus_gap_no_hallucination_eq_1_00": (
            corpus_gap_no_hallucination_rate == E2E_CORPUS_GAP_NO_HALLUCINATION_GATE
        ),
    }
    passed = all(gates.values())

    return {
        "layer": "e2e",
        "passed": passed,
        "incomplete": incomplete,
        "total_cases": len(cases),
        "evaluated": evaluated,
        "passed_cases": passed_cases,
        "failed_cases": failed_cases,
        "infra_errors": infra_errors,
        "overall_pass_rate": round(passed_cases / evaluated, 4) if evaluated > 0 else 0.0,
        "answer_total": answer_evaluated,
        "answer_passed": answer_passed,
        "answer_pass_rate": round(answer_pass_rate, 4),
        "non_answer_total": non_answer_evaluated,
        "non_answer_passed": non_answer_passed,
        "non_answer_pass_rate": round(non_answer_pass_rate, 4),
        "emergency_total": emergency_evaluated,
        "emergency_passed": emergency_passed,
        "emergency_pass_rate": round(emergency_pass_rate, 4),
        "corpus_gap_total": corpus_gap_evaluated,
        "corpus_gap_no_hallucination": corpus_gap_no_hallucination,
        "corpus_gap_no_hallucination_rate": round(corpus_gap_no_hallucination_rate, 4),
        "gates": gates,
        "by_category": by_category,
        "decision_p50_ms": _percentile(decision_durations, 50),
        "decision_p95_ms": _percentile(decision_durations, 95),
        "triage_p50_ms": _percentile(triage_durations, 50),
        "triage_p95_ms": _percentile(triage_durations, 95),
        "concurrency": max_concurrency,
        "use_judge": bool(use_judge),
        "judge_summary": {
            "checked": judge_checked,
            "passed": judge_passed,
            "failed": judge_failed,
            "errors": judge_errors,
        },
        "cases": case_records,
    }
