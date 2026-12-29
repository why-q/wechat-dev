"""Static data and helpers for preset workflow."""

from __future__ import annotations

import difflib
import re
import unicodedata

_DIFF_INVISIBLE_CHARS_RE = re.compile(r"[\u00ad\u200b\u200c\u200e\u200f\u2060\ufeff\ufe0e\ufe0f]")

_DIFF_UNICODE_HSPACE_RE = re.compile(r"[\t\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]+")

_DIFF_MULTI_SPACE_RE = re.compile(r" {2,}")

_DIFF_DP_CELL_LIMIT = 250_000

def _diff_line_key(line: str) -> str:
    """Normalize invisible whitespace and Unicode format noise for diff matching."""
    text = unicodedata.normalize("NFC", line)
    text = _DIFF_INVISIBLE_CHARS_RE.sub("", text)
    text = _DIFF_UNICODE_HSPACE_RE.sub(" ", text)
    text = _DIFF_MULTI_SPACE_RE.sub(" ", text)
    return text.strip()

def _match_diff_lines(old_keys: list[str], new_keys: list[str]) -> list[tuple[int, int]]:
    """Find optimal monotonic line matches, prioritizing non-empty content lines over blank lines."""
    n, m = len(old_keys), len(new_keys)
    if n == 0 or m == 0:
        return []

    prefix = 0
    limit = min(n, m)
    while prefix < limit and old_keys[prefix] == new_keys[prefix]:
        prefix += 1

    suffix = 0
    rem = min(n - prefix, m - prefix)
    while suffix < rem and old_keys[n - 1 - suffix] == new_keys[m - 1 - suffix]:
        suffix += 1

    pairs: list[tuple[int, int]] = [(i, i) for i in range(prefix)]
    o_lo, o_hi = prefix, n - suffix
    n_lo, n_hi = prefix, m - suffix
    mid_n, mid_m = o_hi - o_lo, n_hi - n_lo

    if mid_n > 0 and mid_m > 0:
        if mid_n * mid_m <= _DIFF_DP_CELL_LIMIT:
            ok = old_keys[o_lo:o_hi]
            nk = new_keys[n_lo:n_hi]
            # Encode lexicographic weight (non_empty_lines, non_empty_chars, empty_lines) into one int
            # so blank lines can never anchor over an unchanged content paragraph.
            char_scale = max(mid_n, mid_m) + 1
            max_chars = sum(len(k) for k in ok) + 1
            line_scale = max_chars * char_scale
            weights = [line_scale + len(k) * char_scale if k else 1 for k in ok]

            dp = [[0] * (mid_m + 1) for _ in range(mid_n + 1)]
            for i in range(mid_n - 1, -1, -1):
                key_i = ok[i]
                w_i = weights[i]
                row_i = dp[i]
                row_next = dp[i + 1]
                for j in range(mid_m - 1, -1, -1):
                    best = row_next[j] if row_next[j] >= row_i[j + 1] else row_i[j + 1]
                    if key_i == nk[j]:
                        cand = row_next[j + 1] + w_i
                        if cand >= best:
                            best = cand
                    row_i[j] = best

            i = 0
            j = 0
            while i < mid_n and j < mid_m:
                if ok[i] == nk[j] and dp[i][j] == dp[i + 1][j + 1] + weights[i]:
                    pairs.append((o_lo + i, n_lo + j))
                    i += 1
                    j += 1
                elif dp[i + 1][j] >= dp[i][j + 1]:
                    i += 1
                else:
                    j += 1
        else:
            # Large-input fallback: match non-empty lines first with autojunk disabled, then align blanks in gaps.
            old_ne = [(idx, old_keys[idx]) for idx in range(o_lo, o_hi) if old_keys[idx]]
            new_ne = [(idx, new_keys[idx]) for idx in range(n_lo, n_hi) if new_keys[idx]]
            matcher = difflib.SequenceMatcher(
                None,
                [k for _, k in old_ne],
                [k for _, k in new_ne],
                autojunk=False,
            )
            ne_pairs: list[tuple[int, int]] = []
            for block in matcher.get_matching_blocks():
                for off in range(block.size):
                    ne_pairs.append((old_ne[block.a + off][0], new_ne[block.b + off][0]))
            prev_o, prev_n = o_lo, n_lo
            for oi, nj in [*ne_pairs, (o_hi, n_hi)]:
                bo = [idx for idx in range(prev_o, oi) if not old_keys[idx]]
                bn = [idx for idx in range(prev_n, nj) if not new_keys[idx]]
                for idx_o, idx_n in zip(bo, bn):
                    pairs.append((idx_o, idx_n))
                if oi < o_hi:
                    pairs.append((oi, nj))
                prev_o, prev_n = oi + 1, nj + 1

    for k in range(suffix):
        pairs.append((n - suffix + k, m - suffix + k))
    return pairs

def compute_preset_diff(old_body: str, new_body: str) -> list[dict[str, str]]:
    """Compute a line-level diff list (`same` / `add` / `del`) for HTML merge previews."""
    old_lines = old_body.splitlines()
    new_lines = new_body.splitlines()
    old_keys = [_diff_line_key(line) for line in old_lines]
    new_keys = [_diff_line_key(line) for line in new_lines]
    entries: list[dict[str, str]] = []
    oi = 0
    nj = 0
    for match_o, match_n in _match_diff_lines(old_keys, new_keys):
        for line in old_lines[oi:match_o]:
            entries.append({"kind": "del", "text": line})
        for line in new_lines[nj:match_n]:
            entries.append({"kind": "add", "text": line})
        entries.append({"kind": "same", "text": new_lines[match_n]})
        oi = match_o + 1
        nj = match_n + 1
    for line in old_lines[oi:]:
        entries.append({"kind": "del", "text": line})
    for line in new_lines[nj:]:
        entries.append({"kind": "add", "text": line})
    return entries
