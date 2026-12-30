from __future__ import annotations

import base64
import hashlib
from typing import Final

from frontend.assets import join_script_lines

ANNOUNCEMENT_MODAL_SCRIPT: Final[str] = join_script_lines("announcements.js")
ANNOUNCEMENT_MODAL_SCRIPT_SHA256: Final[str] = base64.b64encode(
    hashlib.sha256(ANNOUNCEMENT_MODAL_SCRIPT.encode("utf-8")).digest()
).decode("ascii")
