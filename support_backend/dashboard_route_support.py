from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .dashboard_page_support import _DashboardSettings
from .dashboard_security import _LoginRateLimiter


@dataclass(frozen=True)
class DashboardRouteSupport:
    _auth: Callable[..., Any]
    _auto_scan_authorized: Callable[..., Any]
    _clear_sso: Callable[..., Any]
    _login_success: Callable[..., Any]
    filters_lock: asyncio.Lock
    password_change_rate_limiter: _LoginRateLimiter
    policies_lock: asyncio.Lock
    preset_publish_lock: asyncio.Lock
    prompts_lock: asyncio.Lock
    settings: _DashboardSettings
    staff_feedback_rate_limiter: _LoginRateLimiter
    staff_feedback_read_key: bytes
    templates_lock: asyncio.Lock
