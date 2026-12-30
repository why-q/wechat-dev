from __future__ import annotations

import base64
import hashlib
from typing import Final

from frontend.assets import join_script_lines

FLOW_SCRIPT: Final[str] = join_script_lines("flow.js")
FLOW_SCRIPT_SHA256: Final[str] = base64.b64encode(
    hashlib.sha256(FLOW_SCRIPT.encode("utf-8")).digest()
).decode("ascii")
