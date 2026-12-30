from __future__ import annotations

import base64
import hashlib
from typing import Final

from frontend.assets import load_script

FLOW_SCRIPT: Final[str] = load_script("flow.js")
FLOW_SCRIPT_SHA256: Final[str] = base64.b64encode(
    hashlib.sha256(FLOW_SCRIPT.encode("utf-8")).digest()
).decode("ascii")
