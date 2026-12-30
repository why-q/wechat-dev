"""Build the self-hosted serif subset used by dashboard titles.

The subset contains every CJK character that appears in the dashboard render
sources (Python, HTML and JavaScript) plus printable ASCII and CJK
punctuation. Only static UI strings are set in this face; dynamic reader text
(urgent case summaries, preset titles) stays in the system sans stack, so a
missing glyph can never produce a mixed serif/sans heading.

Rebuild after adding new Chinese UI copy to titles. The build writes a SHA-256
versioned font, updates dashboard.css to reference it, and keeps prior versions
so already-open pages can still fetch their immutable asset:

    curl -fsSL -o .tmp/fontsrc/NotoSerifSC-SemiBold.otf \
      https://github.com/notofonts/noto-cjk/raw/main/Serif/SubsetOTF/SC/NotoSerifSC-SemiBold.otf
    uv run --with fonttools --with brotli python frontend/fonts/build_font_subset.py

Font: Noto Serif SC SemiBold (SIL Open Font License 1.1, see OFL.txt).
"""

from __future__ import annotations

import hashlib
import io
import re
import sys
from pathlib import Path

from fontTools import subset

FRONTEND = Path(__file__).resolve().parents[1]
ROOT = FRONTEND.parent
SRC = ROOT / ".tmp" / "fontsrc" / "NotoSerifSC-SemiBold.otf"
OUT = Path(__file__).with_name("noto-serif-sc-600-subset.woff2")
CSS = FRONTEND / "styles" / "dashboard.css"
CSS_FONT_URL = re.compile(
    r'url\("/dashboard/static/fonts/noto-serif-sc-600-subset(?:-[0-9a-f]{64})?\.woff2"\)'
)
CJK = re.compile(r"[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef\u2010-\u206f]")


def collect_text() -> str:
    chars: set[str] = set(chr(c) for c in range(0x20, 0x7F))
    chars |= set("·—–…“”‘’《》「」『』【】、。，：；？！（）％")
    for directory, pattern in (
        (ROOT / "support_backend", "dashboard*.py"),
        (FRONTEND, "*.py"),
        (FRONTEND / "templates", "*.html"),
        (FRONTEND / "scripts", "*.js"),
    ):
        for path in directory.glob(pattern):
            chars.update(CJK.findall(path.read_text(encoding="utf-8")))
    return "".join(sorted(chars))


def main() -> None:
    if not SRC.is_file():
        sys.exit(f"missing source font: {SRC} (see module docstring)")
    text = collect_text()
    options = subset.Options()
    options.flavor = "woff2"
    options.layout_features = ["kern", "palt", "vert", "locl"]
    options.name_IDs = [0, 1, 2, 3, 4, 5, 6]
    options.hinting = False
    options.desubroutinize = True
    font = subset.load_font(str(SRC), options)
    subsetter = subset.Subsetter(options)
    subsetter.populate(text=text)
    subsetter.subset(font)
    output = io.BytesIO()
    subset.save_font(font, output, options)
    font_bytes = output.getvalue()
    versioned_name = f"{OUT.stem}-{hashlib.sha256(font_bytes).hexdigest()}{OUT.suffix}"
    css = CSS.read_text(encoding="utf-8")
    updated_css, replacements = CSS_FONT_URL.subn(
        f'url("/dashboard/static/fonts/{versioned_name}")', css, count=1
    )
    if replacements != 1:
        sys.exit(f"expected one dashboard font URL in {CSS}")
    versioned_out = OUT.with_name(versioned_name)
    versioned_out.write_bytes(font_bytes)
    OUT.write_bytes(font_bytes)
    CSS.write_text(updated_css, encoding="utf-8")
    print(f"{len(text)} chars -> {versioned_out.name} {len(font_bytes) / 1024:.1f} KiB")


if __name__ == "__main__":
    main()
