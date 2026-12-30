from __future__ import annotations

import base64
import hashlib
from typing import Final

from frontend.assets import load_script

STAFF_FEEDBACK_SCRIPT: Final[str] = load_script("staff-feedback.js")
STAFF_FEEDBACK_SCRIPT_SHA256: Final[str] = base64.b64encode(
    hashlib.sha256(STAFF_FEEDBACK_SCRIPT.encode("utf-8")).digest()
).decode("ascii")
