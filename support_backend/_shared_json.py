"""Static data and helpers for shared."""

from __future__ import annotations

import json
import re
from typing import Any

_INNER_THINK_BLOCK_RE = re.compile(r"<think>(?:(?!</?think>).)*?</think>", re.IGNORECASE | re.DOTALL)

_UNCLOSED_THINK_RE = re.compile(r"<think>.*$", re.IGNORECASE | re.DOTALL)

_FENCED_BLOCK_RE = re.compile(r"```(?:json)?\s*\n?(.*?)```", re.IGNORECASE | re.DOTALL)

_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")

def _scan_json_dicts_with_spans(text: str) -> list[tuple[dict[str, Any], int, int]]:
    decoder = json.JSONDecoder(strict=False)
    found: list[tuple[dict[str, Any], int, int]] = []
    pos = 0
    length = len(text)
    while pos < length:
        brace = text.find("{", pos)
        if brace < 0:
            break
        try:
            obj, end = decoder.raw_decode(text, brace)
        except json.JSONDecodeError:
            pos = brace + 1
            continue
        if isinstance(obj, dict):
            found.append((obj, brace, end))
            pos = end
        else:
            pos = brace + 1
    return found

def _strip_think_blocks(raw_text: str) -> str:
    cleaned = str(raw_text or "")
    while True:
        updated = _INNER_THINK_BLOCK_RE.sub("", cleaned)
        if updated == cleaned:
            break
        cleaned = updated
    return _UNCLOSED_THINK_RE.sub("", cleaned).strip()

def extract_json_object(raw_text: str) -> dict[str, Any]:
    """Robustly extract a JSON object from LLM output (tolerates <think>, fences, prose, control chars, trailing commas)."""
    cleaned = _strip_think_blocks(raw_text)
    if not cleaned:
        raise ValueError("empty LLM output")

    # Fast path: clean JSON object (e.g. native JSON mode).
    try:
        direct = json.loads(cleaned, strict=False)
        if isinstance(direct, dict):
            return direct
    except json.JSONDecodeError:
        pass

    # Candidate sources: fenced blocks first (in reverse order), then full cleaned text.
    candidates: list[str] = []
    fenced = [m.group(1).strip() for m in _FENCED_BLOCK_RE.finditer(cleaned) if m.group(1).strip()]
    candidates.extend(reversed(fenced))
    candidates.append(cleaned)

    for candidate in candidates:
        raw_hits = _scan_json_dicts_with_spans(candidate)
        # Preserve exact character offsets so span comparisons stay in one coordinate space.
        repaired = _TRAILING_COMMA_RE.sub(lambda m: " " + m.group(0)[1:], candidate)
        rep_hits = _scan_json_dicts_with_spans(repaired) if repaired != candidate else []
        if raw_hits and rep_hits:
            raw_obj, raw_start, raw_end = raw_hits[-1]
            rep_obj, rep_start, rep_end = rep_hits[-1]
            # Prefer repaired outer dict when a trailing comma forced raw_decode into a nested dict
            # or prevented parsing a later JSON object.
            if rep_start < raw_start or rep_end > raw_end:
                return rep_obj
            return raw_obj
        if raw_hits:
            return raw_hits[-1][0]
        if rep_hits:
            return rep_hits[-1][0]

    raise ValueError("no valid JSON object found")
