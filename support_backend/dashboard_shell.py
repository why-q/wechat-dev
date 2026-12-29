"""Dashboard shell helpers."""

from __future__ import annotations

from .dashboard_announcements import (
    ANNOUNCEMENT_MODAL_SCRIPT,
    render_librarian_announcement_trigger,
)
from .dashboard_chat import (
    CHAT_CSS,
    CHAT_DIALOG,
    CHAT_SCRIPT,
)
from .dashboard_flow import FLOW_PAGE_PATH
from fastapi.responses import HTMLResponse
from collections.abc import Mapping
from .notifications import (
    NOTICE_TOAST_SCRIPT,
    NOTIFICATION_SCRIPT,
    render_notification_sidebar_control,
    render_notification_toast_region,
)
from .auth import (
    PERM_DRAFT_PRESET,
    PERM_REVIEW_PRESET,
    PERM_VIEW_WORKBENCH,
)
from .policies import PolicyCatalog
from .dashboard_page_support import (
    _FAVICON_DATA_URI,
    _LOGIN_ANNOUNCE_COOKIE_NAME,
    _font_preload_tag,
    _inline_css_tag,
    _normalize_theme,
    _render_brand_logo,
    _safe_next_path,
    _theme_meta_tags,
)
from .dashboard_csp import _SECURITY_HEADERS
from .dashboard_scripts import (
    _SOFT_NAV_SCRIPT,
    _THEME_SWITCH_SCRIPT,
)
from .dashboard_security import _default_home_for_principal
from .shared import escape_html
import hashlib
import json

from .auth import DashboardPrincipal
from fastapi import Request
from fastapi.responses import Response
from collections.abc import Sequence
from .policies import SiteBrandingConfig
from .db import SupportStore

def _response(body: str, *, status_code: int = 200, headers: dict[str, str] | None = None) -> HTMLResponse:
    return HTMLResponse(body, status_code=status_code, headers=headers or _SECURITY_HEADERS)

def _count(value: object) -> str:
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError, OverflowError):
        return "0"

def _shadow_level_note(pipeline: object) -> str:
    level = getattr(pipeline, "auto_reply_shadow_level", "")
    if level == "full":
        return "全影子：自动回复只保存草稿，不发给读者。馆员仍可手动回复。"
    if level == "templates":
        return "灰度名单内的读者可收到全部自动回复。名单外只自动发送无需追问的固定答案，其他回复保留为草稿。"
    return ""

def _reply_mode(pipeline: object) -> str:
    if not bool(getattr(pipeline, "auto_reply_enabled", False)):
        return "自动回复已关闭；自动回复只记录为影子状态，不调用发送接口（馆员工作台手工回复不受此限制）。"
    if getattr(pipeline, "send_text_fn", None) is None:
        return "自动回复开关已开启，但发送客户端不可用；回复只记录为影子状态。"
    if note := _shadow_level_note(pipeline):
        return note
    if getattr(pipeline, "auto_reply_allowlist", ()) or getattr(pipeline, "gray_enroll_keyword", ""):
        return "灰度发送已开启：允许名单中的读者会收到自动回复，其余为影子记录；馆员在工作台可主动直连回复。"
    return "自动回复已开启且没有白名单门控；符合处理流程的读者可能收到真实回复。"

def _librarian_reply_mode(pipeline: object) -> str:
    if not bool(getattr(pipeline, "auto_reply_enabled", False)):
        return "自动回复暂未开启，系统仅生成参考草稿，不会自动发给读者；您仍可在此直接回复读者。"
    if getattr(pipeline, "send_text_fn", None) is None:
        return "自动回复已开启，但微信发送通道暂不可用，系统暂仅保存参考草稿，请手动回复或前往公众号后台处理。"
    if note := _shadow_level_note(pipeline):
        return note
    if getattr(pipeline, "auto_reply_allowlist", ()) or getattr(pipeline, "gray_enroll_keyword", ""):
        return "当前为试用阶段：仅测试名单内的读者会收到自动回复，其余消息仅生成参考草稿；您可在此直接回复所有读者。"
    return "自动回复已全面开启，常见咨询将由智能客服自动回复，需人工处理的会转入下方待办。"

_NAV_ICONS = {
    "admin": (
        '<svg class="nav-icon" width="16" height="16" viewBox="0 0 16 16" fill="none" '
        'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<rect x="2" y="2" width="5" height="5" rx="1"/>'
        '<rect x="9" y="2" width="5" height="5" rx="1"/>'
        '<rect x="2" y="9" width="5" height="5" rx="1"/>'
        '<rect x="9" y="9" width="5" height="5" rx="1"/>'
        "</svg>"
    ),
    "librarian": (
        '<svg class="nav-icon" width="16" height="16" viewBox="0 0 16 16" fill="none" '
        'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<path d="M2.5 3.5h11a1 1 0 0 1 1 1v7a1 1 0 0 1-1 1h-11a1 1 0 0 1-1-1v-7a1 1 0 0 1 1-1Z"/>'
        '<path d="M1.5 8.5h3.5l1.2 1.8h3.6L11 8.5h3.5"/>'
        "</svg>"
    ),
    "announcements": (
        '<svg class="nav-icon" width="16" height="16" viewBox="0 0 16 16" fill="none" '
        'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<path d="M2.5 6.4v3.2a1 1 0 0 0 1 1h1.7l4.8 2.4a.8.8 0 0 0 1.2-.7V3.7a.8.8 0 0 0-1.2-.7L5.2 5.4H3.5a1 1 0 0 0-1 1Z"/>'
        '<path d="M5.2 10.6 6 13.5"/>'
        '<path d="M13 6.2a2.4 2.4 0 0 1 0 3.6"/>'
        "</svg>"
    ),
    "staff_feedback": (
        '<svg class="nav-icon" width="16" height="16" viewBox="0 0 16 16" fill="none" '
        'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<path d="M2.5 3.2A1.2 1.2 0 0 1 3.7 2h8.6a1.2 1.2 0 0 1 1.2 1.2v6.6a1.2 1.2 0 0 1-1.2 1.2H6.4L3.2 13.8V11H3.7A1.2 1.2 0 0 1 2.5 9.8V3.2Z"/>'
        '<path d="M5.4 5.5h5.2M5.4 8h3.4"/>'
        "</svg>"
    ),
    "presets": (
        '<svg class="nav-icon" width="16" height="16" viewBox="0 0 16 16" fill="none" '
        'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<path d="M3 2.5h7.5L13 5v8.5a1 1 0 0 1-1 1H3a1 1 0 0 1-1-1v-10a1 1 0 0 1 1-1Z"/>'
        '<path d="M5 7.5h6M5 10.5h4"/>'
        "</svg>"
    ),
    "learned_rules": (
        '<svg class="nav-icon" width="16" height="16" viewBox="0 0 16 16" fill="none" '
        'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<path d="M2.5 3.5h5l6 6-4.5 4.5-6-6v-4.5Z"/>'
        '<circle cx="5.5" cy="6.5" r="1"/>'
        "</svg>"
    ),
    "users": (
        '<svg class="nav-icon" width="16" height="16" viewBox="0 0 16 16" fill="none" '
        'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<circle cx="6.2" cy="5.2" r="2.4"/>'
        '<path d="M2 13.2c.4-2.1 2-3.4 4.2-3.4s3.8 1.3 4.2 3.4"/>'
        '<path d="M11.2 6.8a1.9 1.9 0 1 0 0-3.8"/>'
        '<path d="M11.6 9.8c1.4.2 2.4 1.3 2.7 3.1"/>'
        "</svg>"
    ),
    "eval": (
        '<svg class="nav-icon" width="16" height="16" viewBox="0 0 16 16" fill="none" '
        'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<path d="M2.5 13h11"/>'
        '<path d="M4.5 10.5V7"/>'
        '<path d="M8 10.5V4"/>'
        '<path d="M11.5 10.5V6"/>'
        '<circle cx="4.5" cy="5.5" r="1"/>'
        '<circle cx="8" cy="2.8" r="1"/>'
        '<circle cx="11.5" cy="4.5" r="1"/>'
        "</svg>"
    ),
    "rag": (
        '<svg class="nav-icon" width="16" height="16" viewBox="0 0 16 16" fill="none" '
        'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<path d="M2.5 3.2A1.7 1.7 0 0 1 4.2 1.5H13v12H4.2a1.7 1.7 0 0 0-1.7 1.5V3.2Z"/>'
        '<path d="M2.5 13.5A1.5 1.5 0 0 1 4 12h9"/>'
        '<path d="M5.5 5h5M5.5 8h4"/>'
        "</svg>"
    ),
    "monitor": (
        '<svg class="nav-icon" width="16" height="16" viewBox="0 0 16 16" fill="none" '
        'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<polyline points="1.5 8.5 4.2 8.5 6.1 3.2 9.4 12.8 11.4 8.5 14.5 8.5"/>'
        "</svg>"
    ),
    "flow": (
        '<svg class="nav-icon" width="16" height="16" viewBox="0 0 16 16" fill="none" '
        'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<circle cx="3" cy="8" r="1.5"/>'
        '<circle cx="13" cy="3.5" r="1.5"/>'
        '<circle cx="13" cy="8" r="1.5"/>'
        '<circle cx="13" cy="12.5" r="1.5"/>'
        '<path d="M4.5 8h7"/>'
        '<path d="M4.5 8c2.4 0 3.2-4.5 7-4.5"/>'
        '<path d="M4.5 8c2.4 0 3.2 4.5 7 4.5"/>'
        "</svg>"
    ),
    "logs": (
        '<svg class="nav-icon" width="16" height="16" viewBox="0 0 16 16" fill="none" '
        'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<rect x="2" y="2.2" width="12" height="11.6" rx="1.6"/>'
        '<path d="M4.8 5.8 6.8 7.5 4.8 9.2"/>'
        '<path d="M8.4 9.2h2.8"/>'
        '<path d="M4.8 11.4h6.4"/>'
        "</svg>"
    ),
    "models": (
        '<svg class="nav-icon" width="16" height="16" viewBox="0 0 16 16" fill="none" '
        'stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<rect x="4.5" y="4.5" width="7" height="7" rx="1.2"/>'
        '<path d="M6.5 2v2.5M9.5 2v2.5M6.5 11.5V14M9.5 11.5V14M2 6.5h2.5M2 9.5h2.5M11.5 6.5H14M11.5 9.5H14"/>'
        "</svg>"
    ),
}

_SIDEBAR_COLLAPSE_ICON_SVG = (
    '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
    'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<rect x="2" y="2.5" width="12" height="11" rx="1.5"/>'
    '<path d="M6 2.5v11"/>'
    '<path d="M11 6l-2 2 2 2"/>'
    "</svg>"
)

_SIDEBAR_EXPAND_ICON_SVG = (
    '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
    'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<rect x="2" y="2.5" width="12" height="11" rx="1.5"/>'
    '<path d="M6 2.5v11"/>'
    '<path d="M9 6l2 2-2 2"/>'
    "</svg>"
)

_SIDEBAR_MENU_ICON_SVG = (
    '<svg width="18" height="18" viewBox="0 0 18 18" fill="none" stroke="currentColor" '
    'stroke-width="1.7" stroke-linecap="round" aria-hidden="true">'
    '<path d="M2.75 4.75h12.5M2.75 9h12.5M2.75 13.25h12.5"/>'
    "</svg>"
)

_SIDEBAR_CLOSE_ICON_SVG = (
    '<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
    'stroke-width="1.7" stroke-linecap="round" aria-hidden="true">'
    '<path d="M4 4l8 8M12 4l-8 8"/>'
    "</svg>"
)

_THEME_ICONS = {
    "light": (
        '<svg width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
        'stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<circle cx="8" cy="8" r="3"/>'
        '<path d="M8 1.5v1.6M8 12.9v1.6M1.5 8h1.6M12.9 8h1.6M3.4 3.4l1.1 1.1M11.5 11.5l1.1 1.1M12.6 3.4l-1.1 1.1M4.5 11.5l-1.1 1.1"/>'
        "</svg>"
    ),
    "dark": (
        '<svg width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
        'stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<path d="M13.2 10.1A5.5 5.5 0 0 1 5.9 2.8a5.6 5.6 0 1 0 7.3 7.3Z"/>'
        "</svg>"
    ),
    "system": (
        '<svg width="13" height="13" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
        'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<rect x="2" y="2.5" width="12" height="8.5" rx="1.2"/>'
        '<path d="M5.5 13.5h5M8 11v2.5"/>'
        "</svg>"
    ),
}

def _render_theme_switcher(*, theme: str, next_path: str) -> str:
    active = _normalize_theme(theme)
    safe_next = _safe_next_path(next_path, default="/dashboard/librarian")
    options = (
        ("light", "白天", "切换到白天模式"),
        ("dark", "黑夜", "切换到黑夜模式"),
        ("system", "系统", "跟随系统外观"),
    )
    buttons = []
    for value, label, title in options:
        pressed = "true" if active == value else "false"
        buttons.append(
            f'<button class="theme-opt" type="submit" name="theme" value="{value}" '
            f'aria-pressed="{pressed}" title="{title}">'
            f'{_THEME_ICONS[value]}<span>{label}</span></button>'
        )
    return (
        '<form class="theme-switcher" method="post" action="/dashboard/theme" aria-label="外观模式切换">'
        f'<input type="hidden" name="next" value="{escape_html(safe_next)}">'
        f'{"".join(buttons)}'
        "</form>"
    )

def _open_case_counts(
    store: SupportStore | None, principal: DashboardPrincipal | None = None,
) -> dict[str, int]:
    if store is None:
        return {"open_count": 0, "emergency_count": 0, "todo_count": 0}
    department = (principal.department or "") if principal and not principal.is_admin else None
    try:
        return store.get_open_case_counts(department=department)
    except Exception:
        return {"open_count": 0, "emergency_count": 0, "todo_count": 0}

def _staff_feedback_badge_count(
    principal: DashboardPrincipal,
    store: SupportStore | None,
) -> int:
    if store is None:
        return 0
    try:
        if principal.is_admin:
            counts = store.count_staff_feedback()
            return max(0, int(counts.get("open", 0) or 0))
        counts = store.count_staff_feedback(submitter_username=principal.username)
        return max(0, int(counts.get("unread_reply", 0) or 0))
    except Exception:
        return 0

def _open_case_counts_from_analytics(
    raw_counts: object,
    store: SupportStore | None,
) -> dict[str, int]:
    if isinstance(raw_counts, Mapping):
        total = max(0, int(raw_counts.get("total", 0) or 0))
        emergency = max(0, int(raw_counts.get("emergency", 0) or 0))
        todo = max(0, int(raw_counts.get("staff_todo", max(0, total - emergency)) or 0))
        return {
            "open_count": total,
            "emergency_count": emergency,
            "todo_count": todo,
        }
    return _open_case_counts(store)

def _librarian_announcement_state(
    request: Request,
    principal: DashboardPrincipal,
    store: SupportStore | None,
) -> tuple[dict[str, int] | None, bool, bool]:
    """Return (unread_status, auto_open_modal, should_clear_login_cookie) for librarian pages."""
    has_cookie = (request.cookies.get(_LOGIN_ANNOUNCE_COOKIE_NAME) or "").strip() == "1"
    if principal.is_admin or store is None:
        return None, False, has_cookie
    try:
        status = store.get_announcement_unread_status(principal.username)
    except Exception:
        status = {"total": 0, "pinned": 0, "latest_seq": 0, "last_read_seq": 0, "unread_count": 0}
    query_open = request.query_params.get("announcements", "").strip().lower() == "open"
    auto_open = (has_cookie and int(status.get("total", 0) or 0) > 0) or query_open
    return status, auto_open, has_cookie

def _clear_login_announce_cookie(resp: Response) -> Response:
    resp.delete_cookie(
        key=_LOGIN_ANNOUNCE_COOKIE_NAME,
        path="/dashboard/",
        secure=True,
        httponly=True,
        samesite="lax",
    )
    return resp

def _dashboard_notification_scope(principal: DashboardPrincipal, *, feedback_only: bool = False) -> str:
    department = None if principal.is_admin else (principal.department or "")
    scope = (principal.username, department, feedback_only)
    return hashlib.sha256(json.dumps(scope).encode()).hexdigest()

def _page_frame(
    *,
    principal: DashboardPrincipal,
    active: str,
    main: str,
    footer: str,
    script: str = "",
    extra_scripts: Sequence[str] = (),
    extra_css: str = "",
    theme: str = "system",
    current_path: str = "/dashboard/librarian",
    open_case_counts: Mapping[str, int] | None = None,
    staff_feedback_badge_count: int = 0,
    announcement_status: Mapping[str, int] | None = None,
    auto_open_announcements: bool = False,
    site_branding: SiteBrandingConfig | None = None,
) -> str:
    nav_items: list[tuple[str, str, str]] = []
    if principal.has_permission(PERM_VIEW_WORKBENCH):
        nav_items.append(("librarian", "/dashboard/librarian", "馆员工作台"))
    if principal.is_admin:
        nav_items.append(("announcements", "/dashboard/announcements", "公告板"))
        nav_items.append(("staff_feedback", "/dashboard/staff-feedback", "馆员反馈"))
    if principal.is_admin:
        nav_items.append(("admin", "/dashboard/admin", "服务总览"))
    if principal.has_permission(PERM_VIEW_WORKBENCH):
        nav_items.append(("flow", FLOW_PAGE_PATH, "分流航图"))
    if principal.is_admin or principal.has_permission(PERM_VIEW_WORKBENCH):
        nav_items.append(("monitor", "/dashboard/admin/monitor", "服务监控"))
    if principal.is_admin:
        nav_items.append(("logs", "/dashboard/admin/logs", "运行日志"))
    if principal.has_permission(PERM_REVIEW_PRESET) or principal.has_permission(PERM_DRAFT_PRESET):
        nav_items.append(("presets", "/dashboard/presets", "模板与词库"))
    if principal.is_admin:
        nav_items.append(("rag", "/dashboard/admin/rag", "知识与规则"))
    if principal.is_admin:
        nav_items.append(("eval", "/dashboard/eval", "评测工作台"))
    if principal.is_admin:
        nav_items.append(("models", "/dashboard/admin/models", "模型配置"))
    if principal.is_admin:
        nav_items.append(("users", "/dashboard/admin/users", "账号权限"))
    if not principal.is_admin:
        nav_items.append(("staff_feedback", "/dashboard/staff-feedback", "问题反馈"))

    can_notify = principal.is_admin or principal.has_permission(PERM_VIEW_WORKBENCH)
    counts = open_case_counts or {}
    if not principal.is_admin and active != "librarian":
        counts = {}
    open_count = max(0, int(counts.get("open_count", 0) or 0))
    emergency_count = max(0, int(counts.get("emergency_count", 0) or 0))
    sfb_badge = max(0, int(staff_feedback_badge_count or 0))

    links = []
    active_label = footer
    for name, href, label in nav_items:
        current = ' aria-current="page"' if active == name else ""
        if active == name:
            active_label = label
        icon = _NAV_ICONS.get(name, "")
        badge_html = ""
        if name == "librarian" and can_notify:
            badge_cls = "nav-count nav-count--urgent" if emergency_count > 0 else "nav-count"
            hidden_attr = "" if open_count > 0 else " hidden"
            badge_text = "99+" if open_count > 99 else (str(open_count) if open_count > 0 else "")
            badge_html = f'<span class="{badge_cls}" data-notif-open-badge{hidden_attr}>{badge_text}</span>'
        elif name == "staff_feedback":
            hidden_attr = "" if sfb_badge > 0 else " hidden"
            badge_text = "99+" if sfb_badge > 99 else (str(sfb_badge) if sfb_badge > 0 else "")
            badge_html = f'<span class="nav-count" data-notif-staff-feedback-badge{hidden_attr}>{badge_text}</span>'
        links.append(f'<a href="{href}"{current}>{icon}<span>{label}</span>{badge_html}</a>')
    navigation = "".join(links)
    home_href = _default_home_for_principal(principal)
    can_chat = principal.has_permission(PERM_VIEW_WORKBENCH)
    style_tag = _inline_css_tag(extra_css=extra_css + CHAT_CSS if can_chat else extra_css)
    font_preload = _font_preload_tag()
    font_preload_line = f"\n  {font_preload}" if font_preload else ""
    script_parts = [
        f"<script>{_THEME_SWITCH_SCRIPT}</script>",
        f"<script>{_SOFT_NAV_SCRIPT}</script>",
        f"<script>{NOTICE_TOAST_SCRIPT}</script>",
    ]
    if can_chat:
        script_parts.append(f"<script>{CHAT_SCRIPT}</script>")
    show_notifications = can_notify or active == "staff_feedback"
    if show_notifications:
        script_parts.append(f"<script>{NOTIFICATION_SCRIPT}</script>")
    has_librarian_ann = not principal.is_admin
    if has_librarian_ann:
        ann_map = announcement_status or {}
        ann_trigger_html = render_librarian_announcement_trigger(
            unread_count=max(0, int(ann_map.get("unread_count", 0) or 0)),
            total_count=max(0, int(ann_map.get("total", 0) or 0)),
            latest_seq=max(0, int(ann_map.get("latest_seq", 0) or 0)),
            auto_open=auto_open_announcements,
            username=principal.username,
        )
        script_parts.append(f"<script>{ANNOUNCEMENT_MODAL_SCRIPT}</script>")
    else:
        ann_trigger_html = ""
    workspace_cls = "workspace workspace--has-ann" if has_librarian_ann else "workspace"
    if script:
        script_parts.append(f"<script>{script}</script>")
    for extra_script in extra_scripts:
        if extra_script:
            script_parts.append(f"<script>{extra_script}</script>")
    script_tag = "".join(script_parts)
    notif_control_html = (
        render_notification_sidebar_control(
            open_count=open_count, emergency_count=emergency_count, feedback_only=not can_notify,
            notification_scope=_dashboard_notification_scope(principal, feedback_only=not can_notify),
            feedback_scope=hashlib.sha256(principal.username.encode()).hexdigest()[:16],
        )
        if show_notifications
        else ""
    )
    notif_toasts_html = render_notification_toast_region()
    user_label = principal.display_name or principal.username
    avatar_char = (user_label or "馆")[:1].upper()
    role_text = "管理员" if principal.is_admin else "馆员"
    safe_theme = _normalize_theme(theme)
    theme_meta = _theme_meta_tags(safe_theme)
    brand_logo_sidebar = _render_brand_logo(32)
    brand_logo_mobile = _render_brand_logo(26)
    theme_switcher = _render_theme_switcher(theme=safe_theme, next_path=current_path)
    account_current = ' aria-current="page"' if active == "account" else ""
    password_link = "" if principal.source == "roster" else (
        f'<a class="nav-account-link" href="/dashboard/account/password"{account_current} title="修改登录密码">修改密码</a>'
    )
    branding = site_branding if site_branding is not None else PolicyCatalog.default().site_branding
    site_name = str(getattr(branding, "site_name", "") or "").strip() or "图书馆智能客服"
    org_name = str(getattr(branding, "organization_name", "") or "").strip() or "汕头大学图书馆"
    footer_brand = str(getattr(branding, "footer_brand", "") or "").strip() or "汕头大学图书馆智能客服"
    return f"""<!doctype html>
<html lang="zh-CN" data-theme="{safe_theme}">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
{theme_meta}
  <meta name="referrer" content="strict-origin">{font_preload_line}
  <title>{escape_html(site_name)} · {escape_html(footer)}</title>
  <link rel="icon" type="image/png" href="{_FAVICON_DATA_URI}">
  {style_tag}
</head>
<body>
  <a class="skip-link" href="#main-content">跳到主要内容</a>
  <div class="shell">
    <input type="checkbox" id="sidebar-toggle" class="sidebar-toggle-input" aria-label="切换侧边栏">
    <label for="sidebar-toggle" class="sidebar-backdrop" aria-hidden="true"></label>
    <aside class="sidebar masthead" aria-label="主导航">
      <div class="sidebar-top">
        <div class="sidebar-brand-row">
          <a class="brand" href="{home_href}" aria-label="{escape_html(site_name)}，工作台">
            {brand_logo_sidebar}
            <span class="brand-copy">
              <span class="brand-name">{escape_html(site_name)}</span>
              <span class="brand-sub">{escape_html(org_name)}</span>
            </span>
          </a>
          <label for="sidebar-toggle" class="sidebar-collapse-btn" title="收起侧边栏" aria-label="收起侧边栏">
            <span class="sidebar-icon-desktop" aria-hidden="true">{_SIDEBAR_COLLAPSE_ICON_SVG}</span>
            <span class="sidebar-icon-mobile" aria-hidden="true">{_SIDEBAR_CLOSE_ICON_SVG}</span>
          </label>
        </div>
        <nav class="role-switch" aria-label="工作视图">{navigation}</nav>
      </div>
      <div class="masthead-right sidebar-footer">
        {notif_control_html}
        {theme_switcher}
        <div class="nav-user">
          <div class="nav-user-top">
            <span class="nav-avatar" aria-hidden="true">{escape_html(avatar_char)}</span>
            <div class="nav-user-meta">
              <span class="nav-user-name" title="{escape_html(principal.username)}">{escape_html(user_label)}</span>
              <span class="nav-user-role">{role_text}</span>
            </div>
          </div>
          <div class="nav-user-actions">
            {password_link}
            <form method="post" action="/dashboard/logout">
              <button class="nav-logout" type="submit" title="退出登录">退出登录</button>
            </form>
          </div>
        </div>
      </div>
    </aside>
    <div class="{workspace_cls}">
      <header class="workspace-topbar">
        <div class="workspace-topbar-inner">
          <label for="sidebar-toggle" class="sidebar-open-btn" title="展开侧边栏" aria-label="展开侧边栏">
            <span class="sidebar-icon-desktop" aria-hidden="true">{_SIDEBAR_EXPAND_ICON_SVG}</span>
            <span class="sidebar-icon-mobile" aria-hidden="true">{_SIDEBAR_MENU_ICON_SVG}</span>
            <span class="sidebar-open-label">展开侧边栏</span>
          </label>
          <a class="mobile-brand" href="{home_href}" aria-label="{escape_html(site_name)}，工作台">
            {brand_logo_mobile}
            <span class="brand-name">{escape_html(site_name)}</span>
          </a>
          <span class="mobile-page-label">{escape_html(active_label)}</span>
          {ann_trigger_html}
        </div>
      </header>
      <main id="main-content">{main}</main>
      <footer class="footer"><span>{escape_html(footer)}</span><span>{escape_html(footer_brand)}</span></footer>
    </div>
  </div>
  {CHAT_DIALOG if can_chat else ""}
  {notif_toasts_html}
  {script_tag}
</body>
</html>"""
