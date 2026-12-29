from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .db import FlushOutcome
from .presets import PresetCatalog


@dataclass(slots=True)
class _TriageState:
    outcome: FlushOutcome
    allow_wait: bool
    batch_id: int
    source_seq: int | None
    merged_text: str
    account_id: str
    reader_id: str
    session_case_id: int | None
    session_takeover: bool
    new_topic: str | None
    preset_catalog: PresetCatalog
    has_decision_router: bool
    learned_hit: Any | None
    learned_stage: str
    onsite_hit: bool
    active_case: dict[str, Any] | None
    active_status: str
    conversation_history: dict[str, Any]
    has_clarification_history: bool
    combined_question: str
    decision_route: str
    decision_error_code: str
    decision_protocol: str
    decision_preset_id: str
    decision_confidence: float | None
    route_confidence: float | None
    decision_duration_ms: int | None
    case_relation: str
    case_relation_confidence: float | None
    rel_conf_ok: bool
    campus_choice: str
    campus_confidence: float | None
    pending: dict[str, Any] | None
    retrieval_question: str
    clarification_context: str
    context_choice: str
    clarified_already: bool
    wait_for_supplement: bool
    learn_context_ok: bool
