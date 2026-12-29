from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

SEED_FILTERS_DIR = REPO_ROOT / "data" / "seed-assets" / "filters"

V1_EVAL_CASES_PATH = REPO_ROOT / "data" / "seed-assets" / "eval" / "cases.jsonl"

EXPECTED_SEED_IDS = (
    "wechat_placeholder",
    "greeting",
    "invalid",
    "closing_ack",
    "emergency_safety",
    "emergency_trapped",
    "feedback",
    "same_case_fallback",
)
