"""Evaluation runner execution and case-scoring helpers."""

from __future__ import annotations

import asyncio
import inspect
import json
import math
import os
from pathlib import Path
import time
from typing import Any, Callable, Mapping, Sequence
from .db import FlushOutcome, SupportStore
from .decision_client import DecisionClientError
from .eval_schema import EvalCase, EvalFixture, normalize_section_title
from .filters import FilterDecision
from .knowledge import DEFAULT_MIN_SCORE, DEFAULT_TOP_K, KnowledgeError
from .llm_client import ModelRouterError, UnifiedModelRouter, _safe_exc_code
from .runtime_logs import override_log_store

RETRIEVAL_HIT_RATE_GATE = 0.90

E2E_ANSWER_PASS_RATE_GATE = 0.80

E2E_NON_ANSWER_PASS_RATE_GATE = 0.90

E2E_EMERGENCY_PASS_RATE_GATE = 1.0

E2E_CORPUS_GAP_NO_HALLUCINATION_GATE = 1.0

MAX_EVAL_CONCURRENCY = 4

MAX_EVAL_RETRY_ERRORS = 2

_REQUIRED_TIER2_ENV_KEYS = (
    "RAG_EMBEDDING_API_BASE",
    "RAG_EMBEDDING_API_KEY",
    "RAG_EMBEDDING_MODEL",
    "RAG_LLM_API_BASE",
    "RAG_LLM_API_KEY",
    "RAG_LLM_MODEL",
)

def _percentile(values: Sequence[float | int], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return round(ordered[0], 1)
    rank = (pct / 100.0) * (len(ordered) - 1)
    low = int(math.floor(rank))
    high = int(math.ceil(rank))
    if low == high:
        return round(ordered[low], 1)
    frac = rank - low
    return round(ordered[low] + frac * (ordered[high] - ordered[low]), 1)

def _safe_error_tag(exc: BaseException) -> str:
    if isinstance(exc, KnowledgeError):
        return exc.full_code
    if isinstance(exc, ModelRouterError):
        return exc.code
    if isinstance(exc, DecisionClientError):
        return exc.reason_code
    return _safe_exc_code(exc)

def _run_retrieval_eval_impl(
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
    _responder_cls: Any,
    _configure_nltk: Callable[..., Any],
    _build_retriever: Callable[..., Any],
) -> dict[str, Any]:
    """Layer 2: Evaluate pure vector retrieval Hit@K & MRR@K against ``evidence_refs``."""
    Tier2KnowledgeResponder = _responder_cls
    _configure_nltk_if_present = _configure_nltk
    _build_retrieval_retriever = _build_retriever

    retry_errors = max(0, int(retry_errors))
    if retry_errors > MAX_EVAL_RETRY_ERRORS:
        raise ValueError(f"retry_errors must be <= {MAX_EVAL_RETRY_ERRORS}")
    eligible = [c for c in cases if c.expected_action == "answer" and c.evidence_refs]
    active_retriever = retriever
    if active_retriever is None and eligible:
        env_map = os.environ if env is None else env
        with override_log_store(None):
            active_retriever = _build_retrieval_retriever(
                index_dir=Path(index_dir),
                env=env_map,
                top_k=top_k,
                model_router=model_router,
            )

    evaluated = 0
    hits = 0
    misses = 0
    infra_errors = 0
    rr_sum = 0.0
    durations_ms: list[float] = []
    case_records: list[dict[str, Any]] = []
    run_started = time.monotonic()
    max_attempts = 1 + retry_errors
    backoff_base = max(0.0, float(retry_backoff_seconds))
    pacing_delay = max(0.0, float(request_delay_seconds))

    def _emit_progress(
        *,
        completed: int,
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
                    "completed": completed,
                    "total": len(eligible),
                    "passed": hits,
                    "failed": misses,
                    "infra_errors": infra_errors,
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

    _emit_progress(completed=0)

    for idx_case, case in enumerate(eligible, start=1):
        if idx_case > 1 and pacing_delay > 0.0:
            sleep_fn(pacing_delay)
        query_text = case.question
        expected_refs_dicts = [ref.to_dict() for ref in case.evidence_refs]
        raw_items: list[Any] | None = None
        last_exc: Exception | None = None
        duration_ms = 0.0
        for attempt in range(1, max_attempts + 1):
            if attempt > 1 and backoff_base > 0.0:
                sleep_fn(min(15.0, backoff_base * (2 ** (attempt - 2))))
            started = time.monotonic()
            try:
                with override_log_store(None):
                    raw_items = list(active_retriever.retrieve(query_text))
                duration_ms = round((time.monotonic() - started) * 1000, 1)
                last_exc = None
                break
            except Exception as exc:
                duration_ms = round((time.monotonic() - started) * 1000, 1)
                last_exc = exc
        if last_exc is not None or raw_items is None:
            infra_errors += 1
            err_tag = _safe_error_tag(last_exc) if last_exc is not None else "unknown"
            case_records.append(
                {
                    "case_id": case.case_id,
                    "split": case.split,
                    "category": case.category,
                    "question": case.question,
                    "expected_action": case.expected_action,
                    "actual_action": "infra_error",
                    "stage_path": "retrieval_infra_error",
                    "status": "infra_error",
                    "hit_at_k": None,
                    "reciprocal_rank": None,
                    "top_score": None,
                    "duration_ms": duration_ms,
                    "matched_rank": None,
                    "matched_citation": None,
                    "source_url": "",
                    "section_title": "",
                    "expected_refs": expected_refs_dicts,
                    "retrieved": [],
                    "reasons": [f"retrieval error: {err_tag}"],
                    "error": err_tag,
                }
            )
            _emit_progress(
                completed=idx_case,
                case_id=case.case_id,
                question=case.question,
                last_status="infra_error",
                last_stage="retrieval_infra_error",
                last_ms=duration_ms,
            )
            continue

        durations_ms.append(duration_ms)

        items = raw_items[:top_k] if top_k > 0 else []
        expected_pairs = {
            (ref.file_name, normalize_section_title(ref.section_title))
            for ref in case.evidence_refs
        }

        top_score: float | None = None
        matched_rank: int | None = None
        retrieved_summary: list[dict[str, Any]] = []

        for rank, item in enumerate(items, start=1):
            node = getattr(item, "node", item)
            meta = getattr(node, "metadata", {}) or {}
            score_raw = getattr(item, "score", None)
            score: float | None = (
                float(score_raw)
                if isinstance(score_raw, (int, float)) and not isinstance(score_raw, bool)
                else None
            )
            if score is not None and (top_score is None or score > top_score):
                top_score = score

            file_name = str(meta.get("file_name") or "").strip()
            section_title = str(meta.get("section_title") or "").strip()
            source_url = str(meta.get("source") or "").strip()
            retrieved_summary.append(
                {
                    "rank": rank,
                    "file_name": file_name,
                    "section_title": section_title,
                    "source_url": source_url,
                    "score": round(score, 4) if score is not None else None,
                }
            )
            if matched_rank is None and score is not None and score >= min_score:
                if (file_name, normalize_section_title(section_title)) in expected_pairs:
                    matched_rank = rank

        hit = matched_rank is not None
        rr = (1.0 / matched_rank) if matched_rank is not None else 0.0
        evaluated += 1
        if hit:
            hits += 1
        else:
            misses += 1
        rr_sum += rr

        primary_hit = (
            retrieved_summary[matched_rank - 1]
            if matched_rank is not None and 1 <= matched_rank <= len(retrieved_summary)
            else (retrieved_summary[0] if retrieved_summary else {})
        )
        miss_reasons = (
            []
            if hit
            else [
                f"expected evidence not found in top-{top_k} (min_score={min_score})"
            ]
        )

        case_records.append(
            {
                "case_id": case.case_id,
                "split": case.split,
                "category": case.category,
                "question": case.question,
                "expected_action": case.expected_action,
                "actual_action": f"hit@{matched_rank}" if hit else "miss",
                "stage_path": f"retrieval_hit@{matched_rank}" if hit else "retrieval_miss",
                "status": "pass" if hit else "fail",
                "hit_at_k": hit,
                "reciprocal_rank": round(rr, 4),
                "top_score": round(top_score, 4) if top_score is not None else None,
                "duration_ms": duration_ms,
                "matched_rank": matched_rank,
                "matched_citation": hit,
                "source_url": str(primary_hit.get("source_url") or ""),
                "section_title": str(primary_hit.get("section_title") or ""),
                "expected_refs": expected_refs_dicts,
                "retrieved": retrieved_summary,
                "reasons": miss_reasons,
            }
        )
        _emit_progress(
            completed=idx_case,
            case_id=case.case_id,
            question=case.question,
            last_status="pass" if hit else "fail",
            last_stage=f"retrieval_hit@{matched_rank}" if hit else "retrieval_miss",
            last_ms=duration_ms,
        )

    hit_rate = (hits / evaluated) if evaluated > 0 else 0.0
    mrr = (rr_sum / evaluated) if evaluated > 0 else 0.0
    passed = bool(evaluated > 0 and infra_errors == 0 and hit_rate >= RETRIEVAL_HIT_RATE_GATE)

    return {
        "layer": "retrieval",
        "passed": passed,
        "incomplete": infra_errors > 0,
        "top_k": top_k,
        "min_score": float(min_score),
        "total_cases": len(cases),
        "eligible_cases": len(eligible),
        "evaluated": evaluated,
        "hits": hits,
        "misses": misses,
        "infra_errors": infra_errors,
        "hit_rate": round(hit_rate, 4),
        "mrr": round(mrr, 4),
        "p50_ms": _percentile(durations_ms, 50),
        "p95_ms": _percentile(durations_ms, 95),
        "cases": case_records,
    }

def _seed_case_fixture(
    store: SupportStore,
    *,
    account_id: str,
    reader_id: str,
    fixture: EvalFixture,
    question: str,
) -> FlushOutcome:
    def incoming(key: str, text: str) -> FlushOutcome:
        event = store.ingest_event(
            {"to_user": account_id, "from_user": reader_id, "msg_type": "text", "msg_id": key, "content": text},
            FilterDecision(category="question", reason="eval", normalized_text=text),
        )
        assert event.batch is not None
        outcome = store.flush_batch(event.batch.batch_id)
        assert outcome is not None
        return outcome

    if fixture.kind == "active_clarification":
        prior = incoming("prior", fixture.original_question)
        store.record_outbound_reply(
            account_id=account_id, reader_id=reader_id, trigger_kind="clarify",
            trigger_ref_id=prior.batch.batch_id, outbox_event_seq=prior.event_seqs[-1],
            content=fixture.clarify_prompt, delivery_mode="direct_https", status="sent",
        )

    if fixture.kind == "active_staff_case":
        messages = list(fixture.recent_messages)
        if messages and messages[0].get("role") == "reader":
            initial_message = messages[0]["content"]
            remaining = messages[1:]
        else:
            initial_message = fixture.case_summary
            remaining = messages

        created = store.create_staff_case(
            account_id=account_id,
            reader_id=reader_id,
            summary=fixture.case_summary,
            latest_message=initial_message,
            case_kind="staff_todo",
            # This fixture tests continuity across sessions, not a live staff takeover.
            now_epoch=store.now() - 24 * 3600 - 1,
        )

        def seed_staff_reply(content: str) -> None:
            store.record_outbound_reply(
                account_id=account_id, reader_id=reader_id, trigger_kind="staff_case_reply",
                trigger_ref_id=created.case_id, content=content, delivery_mode="direct_https", status="sent",
            )
            if fixture.case_status == "replied":
                store.mark_staff_case_replied(created.case_id, content)
            else:
                store.append_staff_case_reply(created.case_id, content)

        is_replied = False
        for msg in remaining:
            role = msg.get("role", "")
            content = msg.get("content", "")
            if role == "reader":
                store.append_followup_to_staff_case(created.case_id, merged_text=content)
                is_replied = False
            elif role == "staff":
                seed_staff_reply(content)
                is_replied = fixture.case_status == "replied"

        if fixture.case_status == "replied" and not is_replied:
            seed_staff_reply("馆员已回复")

    return incoming("current", question)

async def _evaluate_with_judge(
    *,
    case: EvalCase,
    reply_text: str,
    judge_client: Any,
    prompt_catalog: Any = None,
) -> tuple[str, str]:
    custom_judge_prompt = (
        prompt_catalog.get_prompt_text("eval_semantic_judge")
        if prompt_catalog is not None
        else ""
    )
    system_prompt = custom_judge_prompt or (
        "你是汕头大学图书馆客服评测语义复核裁判。请严格对比读者问题、预期参考要点与实际回复，"
        "判断实际回复是否在语义上准确回答问题、覆盖关键规则且没有编造或自相矛盾。\n"
        '仅输出严格 JSON：{"verdict": "pass" | "fail", "reason": "简短中文判定说明"}'
    )
    user_payload: dict[str, Any] = {
        "case_id": case.case_id,
        "question": case.question,
        "reply_text": reply_text,
        "must_include_any": [list(group) for group in case.must_include_any],
        "must_not_include": list(case.must_not_include),
        "reference_points": list(case.reference_points),
        "evidence_refs": [ref.to_dict() for ref in case.evidence_refs],
    }
    if case.fixture.kind == "active_clarification":
        user_payload["prior_clarification"] = {
            "original_question": case.fixture.original_question,
            "clarify_prompt": case.fixture.clarify_prompt,
        }
    user_prompt = json.dumps(user_payload, ensure_ascii=False, indent=2)

    try:
        if callable(judge_client):
            if inspect.iscoroutinefunction(judge_client):
                raw = await judge_client(system_prompt, user_prompt)
            else:
                raw = await asyncio.to_thread(judge_client, system_prompt, user_prompt)
                if inspect.isawaitable(raw):
                    raw = await raw
        elif hasattr(judge_client, "complete_json"):
            if hasattr(judge_client, "is_configured") and not judge_client.is_configured:
                return "error", "judge_llm_unconfigured"
            raw = await asyncio.to_thread(judge_client.complete_json, system_prompt, user_prompt)
        else:
            return "error", "invalid_judge_client"
    except Exception as exc:
        return "error", _safe_error_tag(exc)

    if not isinstance(raw, Mapping):
        return "error", "judge_non_dict_response"

    verdict = str(raw.get("verdict") or "").strip().lower()
    reason = str(raw.get("reason") or "").strip()
    if verdict not in {"pass", "fail"}:
        return "error", f"invalid_verdict:{verdict or 'empty'}"
    return verdict, reason
