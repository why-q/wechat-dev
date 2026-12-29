"""Step 6 M1: Evaluation dataset schema, corpus-anchor validator, grading rubric, and deterministic runner."""

from __future__ import annotations
from ._eval_schema_core import (
    DEFAULT_EVAL_CASES_PATH as DEFAULT_EVAL_CASES_PATH,
    EvalCase as EvalCase,
    EvalFixture as EvalFixture,
    EvidenceRef as EvidenceRef,
    INFRA_ERROR_DECISION_ROUTES as INFRA_ERROR_DECISION_ROUTES,
    INFRA_ERROR_STAGE_PATHS as INFRA_ERROR_STAGE_PATHS,
    VALID_ABSTAIN_REASONS as VALID_ABSTAIN_REASONS,
    VALID_ACTIONS as VALID_ACTIONS,
    VALID_CATEGORIES as VALID_CATEGORIES,
    VALID_FIXTURE_KINDS as VALID_FIXTURE_KINDS,
    VALID_SPLITS as VALID_SPLITS,
    ValidationReport as ValidationReport,
    _scan_corpus_headers as _scan_corpus_headers,
    eval_case_to_dict as eval_case_to_dict,
    load_eval_cases as load_eval_cases,
    map_pipeline_outcome_to_action as map_pipeline_outcome_to_action,
    normalize_match_text as normalize_match_text,
    normalize_section_title as normalize_section_title,
    parse_eval_cases_jsonl as parse_eval_cases_jsonl,
    serialize_eval_cases_jsonl as serialize_eval_cases_jsonl,
    validate_eval_cases as validate_eval_cases,
    validated_eval_cases_for_split as validated_eval_cases_for_split,
)
from ._eval_schema_grading import (
    DeterministicEvalSummary as DeterministicEvalSummary,
    GradingResult as GradingResult,
    grade_case_outcome as grade_case_outcome,
    run_deterministic_eval as run_deterministic_eval,
    run_filter_regression_check as run_filter_regression_check,
)



