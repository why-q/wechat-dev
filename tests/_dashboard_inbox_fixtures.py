from __future__ import annotations

import re
import unittest

def _inbox_row_count(html: str) -> int:
    return len(re.findall(r'<li\b(?=[^>]*\bdata-inbox-seq="\d+")', html))

def _row_li(html: str, seq: int) -> str:
    match = re.search(rf'<li\b[^>]*id="inbox-{seq}"[^>]*>.*?</li>', html, re.S)
    assert match is not None, f"Missing inbox row for seq={seq}"
    return match.group(0)

class _InboxProjectionTestsSupport(unittest.TestCase):
    pass
