"""Static data and helpers for notifications."""

from __future__ import annotations

import base64
import hashlib
from typing import Final

from frontend.assets import join_script_lines

NOTICE_TOAST_SCRIPT: Final[str] = join_script_lines("notice-toast.js")

NOTICE_TOAST_SCRIPT_SHA256: Final[str] = base64.b64encode(
    hashlib.sha256(NOTICE_TOAST_SCRIPT.encode("utf-8")).digest()
).decode("ascii")
