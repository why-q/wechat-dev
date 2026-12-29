"""Dashboard security helpers."""

from __future__ import annotations

from .auth import (
    ALL_LIBRARIAN_PERMISSIONS,
    DEFAULT_LIBRARIAN_PERMISSIONS,
    DashboardPrincipal,
    PERM_DRAFT_PRESET,
    PERM_REVIEW_PRESET,
    PERM_VIEW_WORKBENCH,
    VerifiedDashboardCredentials,
    normalize_permissions,
)
from .db import (
    DEFAULT_LOG_DEBUG_RETENTION_SECONDS,
    DEFAULT_LOG_MAX_ROWS,
    DEFAULT_LOG_RETENTION_SECONDS,
    SupportStore,
)
from fastapi.responses import (
    PlainTextResponse,
    RedirectResponse,
)
from .dashboard_csp import _SECURITY_HEADERS
from .dashboard_page_support import (
    _SESSION_COOKIE_NAME,
    _STAFF_ACCESS_PATH,
    _STAFF_DEPARTMENT_PATH,
    _safe_next_path,
)
import asyncio
import base64
import binascii
import hashlib
import hmac
import math
import threading
from dataclasses import dataclass
from urllib.parse import (
    quote,
    urlsplit,
)

from typing import Any
from collections.abc import Mapping
from fastapi import Request
from fastapi.responses import Response
from .dashboard_page_support import _DashboardSettings

def _format_origin(host: str, port: int | None) -> str:
    normalized_host = host.lower()
    if ":" in normalized_host and not normalized_host.startswith("["):
        normalized_host = f"[{normalized_host}]"
    port_suffix = f":{port}" if port is not None and port != 443 else ""
    return f"https://{normalized_host}{port_suffix}"

def _normalize_https_origin(value: str) -> str | None:
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        return None
    return _format_origin(parsed.hostname, port)

def _origin_from_host(value: str) -> str | None:
    try:
        parsed = urlsplit(f"//{value}")
        port = parsed.port
    except ValueError:
        return None
    if (
        not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        return None
    return _format_origin(parsed.hostname, port)

def _secure_public_request(request: Request, settings: _DashboardSettings) -> bool:
    return bool(
        settings.enabled
        and settings.public_origin
        and request.url.scheme.lower() == "https"
        and _origin_from_host(request.headers.get("host", "")) == settings.public_origin
    )

def _plain_error(
    status_code: int,
    detail: str,
    *,
    challenge: str = "",
    extra_headers: Mapping[str, str] | None = None,
) -> PlainTextResponse:
    headers = dict(_SECURITY_HEADERS)
    if challenge:
        headers["WWW-Authenticate"] = challenge
    if extra_headers:
        headers.update(extra_headers)
    return PlainTextResponse(detail, status_code=status_code, headers=headers)

def _store_from_request(request: Request) -> SupportStore | None:
    pipeline = getattr(request.app.state, "support_pipeline", None)
    store = getattr(pipeline, "store", None)
    return store if isinstance(store, SupportStore) else None

def _log_retention_policy_from_request(request: Request) -> tuple[float, float, int]:
    pipeline = getattr(request.app.state, "support_pipeline", None)
    raw_retention = getattr(pipeline, "log_retention_seconds", None)
    raw_debug_retention = getattr(pipeline, "log_debug_retention_seconds", None)
    raw_max_rows = getattr(pipeline, "log_max_rows", None)
    retention_seconds = (
        max(60.0, float(raw_retention))
        if isinstance(raw_retention, (int, float))
        and not isinstance(raw_retention, bool)
        and math.isfinite(raw_retention)
        else DEFAULT_LOG_RETENTION_SECONDS
    )
    debug_retention_seconds = (
        max(60.0, float(raw_debug_retention))
        if isinstance(raw_debug_retention, (int, float))
        and not isinstance(raw_debug_retention, bool)
        and math.isfinite(raw_debug_retention)
        else DEFAULT_LOG_DEBUG_RETENTION_SECONDS
    )
    max_rows = (
        max(100, int(raw_max_rows))
        if isinstance(raw_max_rows, int) and not isinstance(raw_max_rows, bool)
        else DEFAULT_LOG_MAX_ROWS
    )
    return retention_seconds, debug_retention_seconds, max_rows

def _responder_from_request(request: Request) -> Any:
    return getattr(request.app.state, "support_responder", None)

@dataclass(eq=False, slots=True)
class _LoginAttempt:
    timestamp: float
    pending: bool

class _LoginRateLimiter:
    """Per-router sliding window for failed and pending attempts by IP and IP+username."""

    def __init__(
        self,
        *,
        max_failures: int = 10,
        window_seconds: float = 300.0,
        max_keys: int = 4096,
    ) -> None:
        self.max_failures = max(1, int(max_failures))
        self.window_seconds = float(window_seconds)
        self.max_keys = max(64, int(max_keys))
        self._buckets: dict[str, list[_LoginAttempt]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _monotonic() -> float:
        from . import dashboard as compat_dashboard

        return compat_dashboard.time.monotonic()

    @staticmethod
    def _keys(client_ip: str, username: str) -> tuple[str | None, str | None]:
        clean_user = username.strip().lower()
        return (
            f"ip:{client_ip}" if client_ip else None,
            f"ip_user:{client_ip}:{clean_user}" if clean_user else None,
        )

    def _prune(self, key: str, now: float) -> list[_LoginAttempt]:
        hits = self._buckets.get(key)
        if hits is None:
            return []
        cutoff = now - self.window_seconds
        expired = 0
        while expired < len(hits) and hits[expired].timestamp <= cutoff:
            expired += 1
        if expired:
            del hits[:expired]
            if not hits:
                self._buckets.pop(key)
        return hits

    def _evict_if_full(self, ts: float, *, keys: tuple[str, ...]) -> bool:
        missing = sum(key not in self._buckets for key in keys)
        if len(self._buckets) + missing <= self.max_keys:
            return True
        cutoff = ts - self.window_seconds
        stale = [key for key, hits in self._buckets.items() if hits[-1].timestamp <= cutoff]
        for key in stale:
            self._buckets.pop(key)
        # Evict oldest non-limited buckets before active bans, and keep live reservations charged.
        while len(self._buckets) + missing > self.max_keys:
            victim = min(
                (
                    key for key, hits in self._buckets.items()
                    if key not in keys and not any(hit.pending and hit.timestamp > cutoff for hit in hits)
                ),
                key=lambda key: (
                    len(self._buckets[key]) >= self.max_failures,
                    self._buckets[key][-1].timestamp,
                ),
                default=None,
            )
            if victim is None:
                return False
            self._buckets.pop(victim)
        return True

    def _append_attempt(
        self, client_ip: str, username: str, now: float | None, *, pending: bool
    ) -> _LoginAttempt | None:
        ts = self._monotonic() if now is None else float(now)
        keys = tuple(key for key in self._keys(client_ip, username) if key is not None)
        buckets = tuple(self._prune(key, ts) for key in keys)
        if pending and any(len(hits) >= self.max_failures for hits in buckets):
            return None
        if not self._evict_if_full(ts, keys=keys):
            return None
        attempt = _LoginAttempt(ts, pending)
        for key, hits in zip(keys, buckets):
            hits.append(attempt)
            self._buckets[key] = hits
        return attempt

    def is_limited(self, *, client_ip: str, username: str, now: float | None = None) -> bool:
        with self._lock:
            ts = self._monotonic() if now is None else float(now)
            return any(
                len(self._prune(key, ts)) >= self.max_failures
                for key in self._keys(client_ip, username) if key is not None
            )

    def reserve_attempt(
        self, *, client_ip: str, username: str, now: float | None = None
    ) -> _LoginAttempt | None:
        with self._lock:
            return self._append_attempt(client_ip, username, now, pending=True)

    def record_failure(
        self, *, client_ip: str, username: str, now: float | None = None,
        reservation: _LoginAttempt | None = None,
    ) -> None:
        with self._lock:
            if reservation is None:
                self._append_attempt(client_ip, username, now, pending=False)
            else:
                reservation.pending = False

    def release_attempt(
        self, *, client_ip: str, username: str, reservation: _LoginAttempt | None,
        clear_user_failures: bool = False,
    ) -> None:
        ip_key, user_key = self._keys(client_ip, username)
        with self._lock:
            for key in (ip_key, user_key):
                if key is None or not (hits := self._buckets.get(key)):
                    continue
                clear_failures = clear_user_failures and key == user_key
                remaining = [
                    hit for hit in hits if hit is not reservation and (hit.pending or not clear_failures)
                ]
                if remaining:
                    self._buckets[key] = remaining
                else:
                    self._buckets.pop(key)

    def record_success(
        self, *, client_ip: str, username: str, reservation: _LoginAttempt | None = None
    ) -> None:
        self.release_attempt(
            client_ip=client_ip, username=username, reservation=reservation, clear_user_failures=True
        )

def _client_ip_from_request(request: Request) -> str:
    client = request.client
    return str(client.host or "").strip() if client is not None else ""

def _awaiting_permissions(principal: DashboardPrincipal) -> bool:
    # Legacy local accounts can use staff feedback without business permissions.
    return principal.source == "roster" and not principal.is_admin and not principal.permissions

def _awaiting_department(principal: DashboardPrincipal) -> bool:
    return principal.source == "roster" and not principal.is_admin and not principal.department

def _default_home_for_principal(
    principal: DashboardPrincipal, *, prefer_admin: bool = False
) -> str:
    if _awaiting_department(principal):
        return _STAFF_DEPARTMENT_PATH
    if _awaiting_permissions(principal):
        return _STAFF_ACCESS_PATH
    if prefer_admin and principal.is_admin:
        return "/dashboard/admin"
    if principal.has_permission(PERM_VIEW_WORKBENCH):
        return "/dashboard/librarian"
    if principal.is_admin:
        return "/dashboard/admin"
    if principal.has_permission(PERM_REVIEW_PRESET) or principal.has_permission(PERM_DRAFT_PRESET):
        return "/dashboard/presets"
    return "/dashboard/staff-feedback"

def _is_path_allowed_for_principal(path: str, principal: DashboardPrincipal) -> bool:
    clean_path = urlsplit(path).path
    if _awaiting_department(principal):
        return clean_path in (_STAFF_DEPARTMENT_PATH, _STAFF_ACCESS_PATH)
    if _awaiting_permissions(principal):
        return clean_path == _STAFF_ACCESS_PATH
    if clean_path in (_STAFF_ACCESS_PATH, _STAFF_DEPARTMENT_PATH) or (principal.source == "roster" and clean_path == "/dashboard/account/password"):
        return False
    if clean_path in ("/dashboard/login", "/dashboard/logout") or clean_path.startswith("/dashboard/login/"):
        return False
    if clean_path == "/dashboard/admin/monitor":
        return principal.is_admin or principal.has_permission(PERM_VIEW_WORKBENCH)
    if clean_path == "/dashboard/admin" or clean_path.startswith("/dashboard/admin/"):
        return principal.is_admin
    if clean_path == "/dashboard/announcements":
        return principal.is_admin
    if clean_path == "/dashboard/staff-feedback" or clean_path.startswith("/dashboard/staff-feedback/"):
        return True
    if clean_path == "/dashboard/eval" or clean_path.startswith("/dashboard/eval/"):
        return principal.is_admin
    if clean_path == "/dashboard/librarian" or clean_path.startswith("/dashboard/librarian/"):
        return principal.has_permission(PERM_VIEW_WORKBENCH)
    if clean_path == "/dashboard/flow" or clean_path.startswith("/dashboard/flow/"):
        return principal.is_admin or principal.has_permission(PERM_VIEW_WORKBENCH)
    if clean_path == "/dashboard/presets" or clean_path.startswith("/dashboard/presets/"):
        return principal.has_permission(PERM_REVIEW_PRESET) or principal.has_permission(PERM_DRAFT_PRESET)
    if clean_path == "/dashboard/notifications/poll":
        return principal.has_permission(PERM_VIEW_WORKBENCH)
    return True

def _clamp_destination_for_principal(raw_next: str, principal: DashboardPrincipal) -> str:
    default_dest = _default_home_for_principal(principal, prefer_admin=True)
    dest = _safe_next_path(raw_next, default="")
    if not dest or not _is_path_allowed_for_principal(dest, principal):
        return default_dest
    return dest

def _verify_credentials(
    username: str,
    password: str,
    *,
    settings: _DashboardSettings,
    store: SupportStore | None,
) -> VerifiedDashboardCredentials | None:
    clean_user = username.strip()
    if not clean_user or not password:
        return None
    if store is not None:
        db_credentials = store.verify_dashboard_credentials(clean_user, password)
        if db_credentials is not None:
            return db_credentials
        existing = store.get_dashboard_user(clean_user)
        if existing is not None:
            # DB account exists (disabled or wrong password); only allow env bootstrap
            # recovery for the fixed `admin` super-admin if env admin_password matches.
            if clean_user != "admin":
                return None

    env_passwords = {
        "admin": settings.admin_password,
        "librarian": settings.librarian_password,
    }
    expected = env_passwords.get(clean_user, "")
    candidate_bytes = password.encode("utf-8")
    expected_bytes = expected.encode("utf-8") if expected else b"dashboard-disabled"
    if expected and hmac.compare_digest(candidate_bytes, expected_bytes):
        if clean_user == "admin":
            return VerifiedDashboardCredentials(DashboardPrincipal(
                username="admin",
                display_name="超级管理员",
                role="admin",
                permissions=frozenset(ALL_LIBRARIAN_PERMISSIONS),
                source="env_admin",
            ))
        return VerifiedDashboardCredentials(DashboardPrincipal(
            username="librarian",
            display_name="值班馆员",
            role="librarian",
            permissions=frozenset(DEFAULT_LIBRARIAN_PERMISSIONS),
            source="env_librarian",
        ))
    return None

def _env_session_tag(password: str, raw_token: str) -> str:
    return hmac.new(
        password.encode("utf-8"),
        f"env-session:{raw_token}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:24]

def _split_session_cookie(cookie_value: str) -> tuple[str, str]:
    if "." not in cookie_value:
        return cookie_value, ""
    raw_token, env_tag = cookie_value.split(".", 1)
    return raw_token, env_tag

def _principal_from_session(
    request: Request,
    *,
    settings: _DashboardSettings,
    store: SupportStore | None,
) -> DashboardPrincipal | None:
    if store is None:
        return None
    cookie_token = (request.cookies.get(_SESSION_COOKIE_NAME) or "").strip()
    if not cookie_token or len(cookie_token) > 300:
        return None
    raw_token, env_tag = _split_session_cookie(cookie_token)
    if not raw_token:
        return None
    sess = store.get_dashboard_session(raw_token)
    if sess is None:
        return None
    username = str(sess.get("username") or "").strip()
    sess_role = str(sess.get("role") or "").strip()
    if not username:
        return None
    db_user = store.get_dashboard_user(username)
    if db_user is not None:
        if db_user["sso_email"] and not settings.sso_enabled:
            store.delete_dashboard_session(raw_token)
            return None
        if not db_user.get("is_active"):
            if username == "admin" and sess_role == "admin" and settings.admin_password:
                if env_tag and hmac.compare_digest(
                    env_tag, _env_session_tag(settings.admin_password, raw_token)
                ):
                    return DashboardPrincipal(
                        username="admin",
                        display_name="超级管理员",
                        role="admin",
                        permissions=frozenset(ALL_LIBRARIAN_PERMISSIONS),
                        source="env_admin",
                    )
            store.delete_dashboard_session(raw_token)
            return None
        role = str(db_user.get("role") or "librarian")
        perms = (
            frozenset(ALL_LIBRARIAN_PERMISSIONS)
            if role == "admin"
            else frozenset(normalize_permissions(db_user.get("permissions") or ()))
        )
        return DashboardPrincipal(
            username=username,
            display_name=str(db_user.get("display_name") or username),
            role=role,
            permissions=perms,
            department=str(db_user.get("department") or ""),
            source="roster" if db_user["sso_email"] else "db",
        )
    if username == "admin" and sess_role == "admin" and settings.admin_password:
        if not env_tag or not hmac.compare_digest(
            env_tag, _env_session_tag(settings.admin_password, raw_token)
        ):
            store.delete_dashboard_session(raw_token)
            return None
        return DashboardPrincipal(
            username="admin",
            display_name="超级管理员",
            role="admin",
            permissions=frozenset(ALL_LIBRARIAN_PERMISSIONS),
            source="env_admin",
        )
    if username == "librarian" and sess_role == "librarian" and settings.librarian_password:
        if not env_tag or not hmac.compare_digest(
            env_tag, _env_session_tag(settings.librarian_password, raw_token)
        ):
            store.delete_dashboard_session(raw_token)
            return None
        return DashboardPrincipal(
            username="librarian",
            display_name="值班馆员",
            role="librarian",
            permissions=frozenset(DEFAULT_LIBRARIAN_PERMISSIONS),
            source="env_librarian",
        )
    return None

def _wants_html_login_redirect(request: Request) -> bool:
    if request.method.upper() != "GET":
        return False
    accept = request.headers.get("accept", "").lower()
    return "text/html" in accept

async def _authenticate_principal(
    request: Request,
    settings: _DashboardSettings,
    *,
    rate_limiter: _LoginRateLimiter,
    require_admin: bool = False,
    required_permission: str | None = None,
    any_permissions: tuple[str, ...] = (),
) -> tuple[DashboardPrincipal | None, Response | None]:
    if not settings.enabled:
        return None, _plain_error(404, "not found")
    if require_admin and not settings.admin_password:
        store = _store_from_request(request)
        has_db_admin = bool(
            store is not None
            and any(u.get("role") == "admin" and u.get("is_active") for u in store.list_dashboard_users())
        )
        if not has_db_admin:
            return None, _plain_error(404, "not found")
    if not _secure_public_request(request, settings):
        return None, _plain_error(404, "not found")

    store = _store_from_request(request)
    realm = "Library support administrator" if require_admin else "Library support librarian"
    challenge = f'Basic realm="{realm}", charset="UTF-8"'
    principal: DashboardPrincipal | None = None

    authorization = request.headers.get("authorization", "")
    # Browsers may attach cached Basic credentials only to some paths on the same page.
    if _SESSION_COOKIE_NAME in request.cookies:
        principal = _principal_from_session(request, settings=settings, store=store)
        challenge = ""
    elif authorization:
        scheme, separator, encoded = authorization.partition(" ")
        if scheme.lower() != "basic" or not separator or not encoded or len(encoded) > 4096:
            return None, _plain_error(401, "authentication required", challenge=challenge)
        try:
            decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError, ValueError):
            return None, _plain_error(401, "invalid credentials", challenge=challenge)
        username, separator, supplied_password = decoded.partition(":")
        if not separator:
            return None, _plain_error(401, "invalid credentials", challenge=challenge)
        client_ip = _client_ip_from_request(request)
        reservation = rate_limiter.reserve_attempt(client_ip=client_ip, username=username)
        if reservation is None:
            retry_after = str(max(1, int(rate_limiter.window_seconds)))
            return None, _plain_error(
                429,
                "too many failed login attempts",
                extra_headers={"Retry-After": retry_after},
            )
        verified = await asyncio.to_thread(
            _verify_credentials,
            username,
            supplied_password,
            settings=settings,
            store=store,
        )
        if verified is None:
            rate_limiter.record_failure(client_ip=client_ip, username=username, reservation=reservation)
            return None, _plain_error(401, "invalid credentials", challenge=challenge)
        rate_limiter.record_success(client_ip=client_ip, username=username, reservation=reservation)
        principal = verified.principal

    if principal is None:
        if _wants_html_login_redirect(request):
            target = request.url.path
            if request.url.query:
                target = f"{target}?{request.url.query}"
            login_url = f"/dashboard/login?next={quote(_safe_next_path(target), safe='/')}"
            return None, RedirectResponse(login_url, status_code=303, headers=_SECURITY_HEADERS)
        return None, _plain_error(401, "authentication required", challenge=challenge)

    if _awaiting_department(principal) and request.scope["path"] not in (_STAFF_DEPARTMENT_PATH, _STAFF_ACCESS_PATH):
        return None, _plain_error(403, "department selection required")
    if _awaiting_permissions(principal) and request.scope["path"] not in (_STAFF_ACCESS_PATH, _STAFF_DEPARTMENT_PATH):
        return None, _plain_error(403, "permission denied")
    if principal.source == "roster" and request.scope["path"] == "/dashboard/account/password":
        return None, _plain_error(403, "permission denied")
    if require_admin and not principal.is_admin:
        return None, _plain_error(403, "administrator access required")
    if required_permission and not principal.has_permission(required_permission):
        return None, _plain_error(403, "permission denied")
    if any_permissions and not any(principal.has_permission(p) for p in any_permissions):
        return None, _plain_error(403, "permission denied")
    return principal, None
