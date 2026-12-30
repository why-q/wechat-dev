"""Dashboard scripts helpers."""

from __future__ import annotations

import base64
import hashlib

from frontend.assets import load_script

from .dashboard_controls import ACTION_DIALOG_SCRIPT

_ADMIN_USERS_SCRIPT = load_script("admin-users.js")

_USERS_SCRIPT_SHA256 = base64.b64encode(
    hashlib.sha256(_ADMIN_USERS_SCRIPT.encode("utf-8")).digest()
).decode("ascii")

_ADMIN_ALLOWLIST_SCRIPT = load_script("admin-allowlist.js")

_ADMIN_SCRIPT_SHA256 = base64.b64encode(
    hashlib.sha256(_ADMIN_ALLOWLIST_SCRIPT.encode("utf-8")).digest()
).decode("ascii")

_EVAL_PROGRESS_SCRIPT = load_script("eval-progress.js")

_EVAL_SCRIPT_SHA256 = base64.b64encode(
    hashlib.sha256(_EVAL_PROGRESS_SCRIPT.encode("utf-8")).digest()
).decode("ascii")

_THEME_SWITCH_SCRIPT = load_script("theme-switch.js")

_THEME_SCRIPT_SHA256 = base64.b64encode(
    hashlib.sha256(_THEME_SWITCH_SCRIPT.encode("utf-8")).digest()
).decode("ascii")

_SOFT_NAV_SCRIPT = ACTION_DIALOG_SCRIPT + load_script("soft-nav.js")

_SOFT_NAV_SCRIPT_SHA256 = base64.b64encode(
    hashlib.sha256(_SOFT_NAV_SCRIPT.encode("utf-8")).digest()
).decode("ascii")
