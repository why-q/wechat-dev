from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from urllib.parse import quote
from support_backend.auth import (
    ALL_LIBRARIAN_PERMISSIONS,
    DEPARTMENT_LABELS,
    PERMISSION_LABELS,
)
from support_backend.shared import escape_html
from .dashboard_controls import render_notice_html

from frontend.assets import load_template
from support_backend.dashboard_page_support import _STAFF_ACCESS_PATH
from .dashboard_assets import _inline_css_tag, _render_brand_logo, _theme_meta_tags

_LOGIN = load_template("login.html")
_STAFF_ACCOUNT = load_template("staff_account.html")
_VALID_PRESET_TABS = frozenset({"draft", "published", "rejected", "active", "learned"})


def _staff_account_page(theme: str, title: str, content: str) -> str:
    return _STAFF_ACCOUNT.format(
        theme=theme, title=title, theme_meta=_theme_meta_tags(theme), style_tag=_inline_css_tag(), content=content,
    )


def render_staff_access_page(*, theme: str, display_name: str) -> str:
    return _staff_account_page(
        theme, "等待分配权限",
        f'<div class="login-brand">{_render_brand_logo(40)}<h1>等待分配权限</h1></div>'
        f'<p class="staff-access-note">{escape_html(display_name)}，你已通过汕大认证且已选择部门。请联系管理员分配工作台权限。</p>'
        f'<a class="button login-submit" href="{_STAFF_ACCESS_PATH}">刷新权限</a>',
    )


def render_staff_department_page(*, theme: str, display_name: str, error: str = "") -> str:
    """Render the first-login department choice for roster staff."""
    options = ['<option value="" selected disabled>请选择所属部门</option>']
    options.extend(
        f'<option value="{escape_html(key)}">{escape_html(label)}</option>'
        for key, label in DEPARTMENT_LABELS.items()
    )
    notice = render_notice_html(error, "error") if error else ""
    return _staff_account_page(
        theme, "选择所属部门",
        '<div class="login-brand"><h1>选择所属部门</h1></div>'
        f'<p class="staff-access-note">{escape_html(display_name)}，请选择你实际所属的部门。部门决定你能处理哪些工单。</p>'
        f'{notice}'
        '<form class="login-form" method="post" action="/dashboard/account/department">'
        '<label>所属部门<select class="form-control" name="department" required autofocus>'
        f'{"".join(options)}</select></label>'
        '<p class="login-footer">“其他”与普通部门使用相同的权限规则，不会自动获得额外权限。</p>'
        '<button class="button login-submit" type="submit">保存并继续</button>'
        '</form>'
    )
_PRESET_EMPTY_NOTES = {
    "draft": "当前没有待审核的模板草稿。",
    "published": "暂无已发布的模板草稿记录。",
    "rejected": "暂无已驳回的模板草稿记录。",
}
def _safe_path_segment(value: object) -> str:
    return quote(str(value or "").strip(), safe="._-")
def _safe_draft_id(raw: object) -> str:
    try:
        return str(int(raw))  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return _safe_path_segment(raw)
def _normalize_str_list(raw: Any) -> list[str]:
    if raw is None or isinstance(raw, (str, bytes)):
        return []
    if not isinstance(raw, Sequence) and not isinstance(raw, (set, frozenset)):
        return []
    items: list[str] = []
    for entry in raw:
        text = str(entry).strip()
        if text:
            items.append(text)
    return items
def _render_permission_checkboxes(selected: set[str] | frozenset[str]) -> str:
    chips: list[str] = []
    for perm in ALL_LIBRARIAN_PERMISSIONS:
        label = PERMISSION_LABELS.get(perm, perm)
        checked = " checked" if perm in selected else ""
        chips.append(
            '<label class="perm-chip">'
            f'<input type="checkbox" name="perm" value="{escape_html(perm)}"{checked}>'
            f"<span>{escape_html(label)}</span>"
            "</label>"
        )
    return f'<div class="perm-grid">{"".join(chips)}</div>'
def _render_department_select(selected: str = "") -> str:
    options = ['<option value="">未分配</option>']
    for key, label in DEPARTMENT_LABELS.items():
        current = " selected" if key == selected else ""
        options.append(f'<option value="{escape_html(key)}"{current}>{escape_html(label)}</option>')
    return '<label>所属部门<select class="form-control" name="department">' + "".join(options) + "</select></label>"
def render_login_page(
    *,
    next_path: str = "/dashboard/librarian",
    sso_enabled: bool = False,
    error: str = "",
    notice: str = "",
    style_tag: str = "",
    favicon_uri: str = "",
    font_preload_tag: str = "",
    theme: str = "system",
    brand_logo_html: str = "",
    theme_switcher_html: str = "",
    script: str = "",
    site_name: str = "图书馆智能客服",
    organization_name: str = "汕头大学图书馆",
    login_title: str = "图书馆智能客服 · 登录工作台",
) -> str:
    """Render a standalone, zero-JS responsive HTML login page for dashboard operators."""
    safe_next = str(next_path or "/dashboard/librarian")
    safe_site_name = str(site_name or "").strip() or "图书馆智能客服"
    safe_org_name = str(organization_name or "").strip() or "汕头大学图书馆"
    safe_login_title = str(login_title or "").strip() or "图书馆智能客服 · 登录工作台"
    error_html = render_notice_html(error, "error") if error else render_notice_html(notice, "info")
    sso_link = ""
    footer = "请使用馆员或管理员账号登录"
    if sso_enabled:
        sso_link = (
            '          <a class="button login-submit login-mystu" '
            f'href="/dashboard/login/sso?next={quote(safe_next, safe="/")}">MySTU 登录</a>\n'
        )
        footer = "已列入馆员名单的员工请使用单点登录。"
    favicon_html = f'<link rel="icon" href="{escape_html(favicon_uri)}">\n  ' if favicon_uri else ""
    style_html = f"{style_tag}\n" if style_tag else ""
    preload_html = f"  {font_preload_tag}\n" if font_preload_tag else ""
    safe_theme = theme if theme in ("system", "light", "dark") else "system"
    theme_meta = _theme_meta_tags(safe_theme) + "\n"
    logo_block = brand_logo_html or _render_brand_logo(40)
    switcher_block = f'      <div class="login-theme-row">{theme_switcher_html}</div>\n' if theme_switcher_html else ""
    script_block = f"  <script>{script}</script>\n" if script else ""
    return _LOGIN.format(
        safe_theme=safe_theme,
        theme_meta=theme_meta,
        preload_html=preload_html,
        safe_login_title=escape_html(safe_login_title),
        favicon_html=favicon_html,
        style_html=style_html,
        logo_block=logo_block,
        safe_site_name=escape_html(safe_site_name),
        safe_org_name=escape_html(safe_org_name),
        error_html=error_html,
        safe_next=escape_html(safe_next),
        username_label="工作台账号" if sso_enabled else "账号",
        password_label="工作台密码" if sso_enabled else "密码",
        sso_link=sso_link,
        switcher_block=switcher_block,
        footer=footer,
        script_block=script_block,
    )
