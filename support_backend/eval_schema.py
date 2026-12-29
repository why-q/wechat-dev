"""Step 6 M1: Evaluation dataset schema, corpus-anchor validator, grading rubric, and deterministic runner."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from typing import Any, Mapping, Sequence
import unicodedata

from .assets_migration import resolve_active_corpus_dirs, resolve_active_presets_dirs
from .filter_rules import FilterRuleCatalog
from .filters import classify_message, is_reader_closing_ack
from .knowledge import KnowledgeError, list_tier2_source_files
from .policies import SiteBrandingConfig
from .presets import PresetCatalog, split_frontmatter

from ._eval_schema_core import (
    DEFAULT_EVAL_CASES_PATH,
    EvalCase,
    EvalFixture,
    EvidenceRef,
    INFRA_ERROR_DECISION_ROUTES,
    INFRA_ERROR_STAGE_PATHS,
    VALID_ABSTAIN_REASONS,
    VALID_ACTIONS,
    VALID_CATEGORIES,
    VALID_FIXTURE_KINDS,
    VALID_SPLITS,
    ValidationReport,
    _DEFAULT_EVAL_DIR,
    _HEADING_LINE_RE,
    _LONG_CITATION_FOOTER_RE,
    _LONG_CITATION_URL_ONLY_RE,
    _NEGATION_PREFIXES,
    _NEGATION_STARTS,
    _RAW_URL_RE,
    _TRAILING_COUNT_RE,
    _has_unnegated_forbidden_phrase,
    _scan_corpus_headers,
    eval_case_to_dict,
    load_eval_cases,
    map_pipeline_outcome_to_action,
    normalize_match_text,
    normalize_section_title,
    parse_eval_cases_jsonl,
    serialize_eval_cases_jsonl,
    validate_eval_cases,
    validated_eval_cases_for_split,
)
from ._eval_schema_grading import (
    DeterministicEvalSummary,
    GradingResult,
    _strip_expected_citation_footer,
    grade_case_outcome,
    run_deterministic_eval,
    run_filter_regression_check,
)
