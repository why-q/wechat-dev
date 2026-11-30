"""Build the self-hosted serif subset used by dashboard titles.

The subset contains every CJK character that appears in the dashboard render
sources (support_backend/dashboard*.py) plus printable ASCII and CJK
punctuation. Only static UI strings are set in this face; dynamic reader text
(urgent case summaries, preset titles) stays in the system sans stack, so a
missing glyph can never produce a mixed serif/sans heading.

Rebuild after adding new Chinese UI copy to titles:

    curl -fsSL -o .tmp/fontsrc/NotoSerifSC-SemiBold.otf \
      https://github.com/notofonts/noto-cjk/raw/main/Serif/SubsetOTF/SC/NotoSerifSC-SemiBold.otf
    uv run --with fonttools --with brotli python docs/dashboard-demo/fonts/build_font_subset.py

Font: Noto Serif SC SemiBold (SIL Open Font License 1.1, see OFL.txt).
"""

from __future__ import annotations

import glob
import re
import sys
from pathlib import Path

from fontTools import subset

ROOT = Path(__file__).resolve().parents[3]
SRC = ROOT / ".tmp" / "fontsrc" / "NotoSerifSC-SemiBold.otf"
OUT = Path(__file__).with_name("noto-serif-sc-600-subset.woff2")
CJK = re.compile(r"[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef\u2010-\u206f]")


def collect_text() -> str:
    chars: set[str] = set(chr(c) for c in range(0x20, 0x7F))
    chars |= set("·—–…“”‘’《》「」『』【】、。，：；？！（）％")
    for path in sorted(glob.glob(str(ROOT / "support_backend" / "dashboard*.py"))):
        chars |= set(CJK.findall(Path(path).read_text(encoding="utf-8")))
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
    subset.save_font(font, str(OUT), options)
    print(f"{len(text)} chars -> {OUT.name} {OUT.stat().st_size / 1024:.1f} KiB")


if __name__ == "__main__":
    main()
