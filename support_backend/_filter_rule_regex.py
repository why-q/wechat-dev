"""Static data and helpers for filter rules."""

from __future__ import annotations

import re
from re import _parser as _regex_parser
from ._filter_rule_data import (
    MAX_FILTER_PATTERN_LEN,
    _GroupScanFrame,
    _NESTED_OUTER_BOUNDED_LIMIT,
    _QUANTIFIER_BRACE_RE,
)

def _scan_regex_safety(pattern: str) -> tuple[bool, str]:
    """Token-aware scanner rejecting unguarded unbounded wildcards and nested ReDoS quantifiers."""
    length = len(pattern)
    i = 0
    stack: list[_GroupScanFrame] = []
    prev_kind = "none"  # none | dot | group | atom
    prev_group: _GroupScanFrame | None = None

    while i < length:
        ch = pattern[i]

        if ch == "\\":
            i += 2
            prev_kind = "atom"
            prev_group = None
            continue

        if ch == "[":
            i += 1
            if i < length and pattern[i] == "^":
                i += 1
            if i < length and pattern[i] == "]":
                i += 1
            while i < length:
                if pattern[i] == "\\":
                    i += 2
                    continue
                if pattern[i] == "]":
                    i += 1
                    break
                i += 1
            prev_kind = "atom"
            prev_group = None
            continue

        if ch == "(":
            frame = _GroupScanFrame()
            stack.append(frame)
            i += 1
            if i < length and pattern[i] == "?":
                i += 1
                if i < length and pattern[i] == "#":
                    # Inline comment (?#...)
                    while i < length and pattern[i] != ")":
                        if pattern[i] == "\\":
                            i += 2
                        else:
                            i += 1
                elif i < length and pattern[i] == "P":
                    i += 1
                    if i < length and pattern[i] == "<":
                        close_angle = pattern.find(">", i + 1)
                        if close_angle != -1:
                            i = close_angle + 1
                    elif i < length and pattern[i] == "=":
                        close_paren = pattern.find(")", i + 1)
                        if close_paren != -1:
                            i = close_paren
                elif i < length and pattern[i] == "<":
                    i += 1
                    if i < length and pattern[i] in "=!":
                        i += 1
                elif i < length and pattern[i] in ":=!>":
                    i += 1
                else:
                    # Inline flags like (?i) or (?i:...) or (?aiLmsux-imsx:...)
                    while i < length and pattern[i] not in ":)":
                        i += 1
                    if i < length and pattern[i] == ":":
                        i += 1
            prev_kind = "none"
            prev_group = None
            continue

        if ch == ")":
            frame = stack.pop() if stack else _GroupScanFrame()
            if stack:
                if frame.has_unbounded_quant:
                    stack[-1].has_unbounded_quant = True
                if frame.has_repeat_quant:
                    stack[-1].has_repeat_quant = True
            prev_kind = "group"
            prev_group = frame
            i += 1
            continue

        if ch == ".":
            prev_kind = "dot"
            prev_group = None
            i += 1
            continue

        min_rep = 0
        max_rep: int | None = None
        is_quantifier = False
        if ch in "*+?":
            is_quantifier = True
            if ch == "*":
                min_rep, max_rep = 0, None
            elif ch == "+":
                min_rep, max_rep = 1, None
            else:
                min_rep, max_rep = 0, 1
            i += 1
            if i < length and pattern[i] in "?+":
                i += 1
        elif ch == "{":
            brace_match = _QUANTIFIER_BRACE_RE.match(pattern, i)
            if brace_match is not None:
                is_quantifier = True
                min_rep = int(brace_match.group(1))
                max_group = brace_match.group(2)
                if max_group is None:
                    max_rep = min_rep
                elif max_group == "":
                    max_rep = None
                else:
                    max_rep = int(max_group)
                i = brace_match.end()
                if i < length and pattern[i] in "?+":
                    i += 1

        if is_quantifier:
            if prev_kind == "dot" and max_rep is None:
                return False, "unguarded_wildcard_forbidden"

            if prev_kind == "group" and prev_group is not None:
                if max_rep is None and prev_group.has_repeat_quant:
                    return False, "nested_quantifier_forbidden"
                if (
                    max_rep is not None
                    and max_rep > _NESTED_OUTER_BOUNDED_LIMIT
                    and prev_group.has_unbounded_quant
                ):
                    return False, "nested_quantifier_forbidden"

            if stack:
                if max_rep is None or max_rep > _NESTED_OUTER_BOUNDED_LIMIT:
                    stack[-1].has_unbounded_quant = True
                    stack[-1].has_repeat_quant = True
                elif max_rep != min_rep:
                    stack[-1].has_repeat_quant = True

            prev_kind = "none"
            prev_group = None
            continue

        prev_kind = "atom"
        prev_group = None
        i += 1

    return True, "ok"

def _has_excessive_alternation(nodes: _regex_parser.SubPattern, repeats: int = 1) -> bool:
    for op, arg in nodes:
        if op is _regex_parser.BRANCH:
            if repeats > _NESTED_OUTER_BOUNDED_LIMIT:
                return True
            for branch in arg[1]:
                if _has_excessive_alternation(branch, repeats):
                    return True
        elif op in (_regex_parser.MAX_REPEAT, _regex_parser.MIN_REPEAT, _regex_parser.POSSESSIVE_REPEAT):
            _, max_repeats, child = arg
            if max_repeats and _has_excessive_alternation(child, repeats * max_repeats):
                return True
        elif op in (_regex_parser.SUBPATTERN, _regex_parser.ASSERT, _regex_parser.ASSERT_NOT):
            if _has_excessive_alternation(arg[-1], repeats):
                return True
        elif op is _regex_parser.ATOMIC_GROUP:
            if _has_excessive_alternation(arg, repeats):
                return True
        elif op is _regex_parser.GROUPREF_EXISTS:
            for branch in arg[1:]:
                if branch is not None and _has_excessive_alternation(branch, repeats):
                    return True
    return False

def _validate_repeated_alternation(pattern: str) -> tuple[bool, str]:
    # Use the engine's parsed branches so escapes, character classes, and verbose flags are respected.
    if "|" in pattern and _has_excessive_alternation(_regex_parser.parse(pattern, 0)):
        return False, "repeated_alternation_forbidden"
    return True, "ok"

def validate_filter_regex(pattern: str) -> tuple[bool, str]:
    """Validate one filter regex pattern for syntax, length, and ReDoS safety."""
    if not isinstance(pattern, str):
        return False, "invalid_pattern_type"
    if "\n" in pattern or "\r" in pattern:
        return False, "multiline_pattern"
    if not pattern.strip():
        return False, "empty_pattern"
    if len(pattern) > MAX_FILTER_PATTERN_LEN:
        return False, "pattern_too_long"
    try:
        re.compile(pattern)
        ok, reason = _scan_regex_safety(pattern)
        return _validate_repeated_alternation(pattern) if ok else (ok, reason)
    except (re.error, OverflowError, RecursionError) as exc:
        return False, f"invalid_regex:{exc}"
