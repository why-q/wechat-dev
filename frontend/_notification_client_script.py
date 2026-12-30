"""Notification client script and its integrity digest."""

from __future__ import annotations

import base64
import hashlib
from typing import Final

from frontend.assets import load_script
from support_backend._notification_levels import (
    _NOTIFICATION_LEVELS_BY_KIND,
    _NOTIFICATION_LEVEL_META,
)

NOTIFICATION_SCRIPT: Final[str] = (
    load_script("notifications.js", include="notification-feedback.js")
    .replace("__NOTIFICATION_LEVELS_BY_KIND__", _NOTIFICATION_LEVELS_BY_KIND)
    .replace("__NOTIFICATION_LEVEL_META__", _NOTIFICATION_LEVEL_META)
)

NOTIFICATION_SCRIPT_SHA256: Final[str] = base64.b64encode(
    hashlib.sha256(NOTIFICATION_SCRIPT.encode("utf-8")).digest()
).decode("ascii")
