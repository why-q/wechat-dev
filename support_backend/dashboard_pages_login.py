from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from urllib.parse import quote
from .auth import (
    ALL_LIBRARIAN_PERMISSIONS,
    DEPARTMENT_LABELS,
    PERMISSION_LABELS,
)
from .shared import (
    escape_html,
    render_notice_html,
)

_VALID_PRESET_TABS = frozenset({"draft", "published", "rejected", "active", "learned"})
def render_staff_department_page(*, display_name: str, error: str = "") -> str:
    """Render the first-login department choice for roster staff."""
    options = ['<option value="" selected disabled>请选择所属部门</option>']
    options.extend(
        f'<option value="{escape_html(key)}">{escape_html(label)}</option>'
        for key, label in DEPARTMENT_LABELS.items()
    )
    notice = render_notice_html(error, "error") if error else ""
    return (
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
    if safe_theme == "dark":
        theme_meta = (
            '  <meta name="color-scheme" content="dark">\n'
            '  <meta name="theme-color" content="#1a1917">\n'
        )
    elif safe_theme == "light":
        theme_meta = (
            '  <meta name="color-scheme" content="light">\n'
            '  <meta name="theme-color" content="#f1ede3">\n'
        )
    else:
        theme_meta = (
            '  <meta name="color-scheme" content="light dark">\n'
            '  <meta name="theme-color" content="#f1ede3" media="(prefers-color-scheme: light)">\n'
            '  <meta name="theme-color" content="#1a1917" media="(prefers-color-scheme: dark)">\n'
        )
    logo_block = brand_logo_html or (
        '<span class="brand-mark" aria-hidden="true">'
        '<img class="brand-logo brand-logo--light" src="/dashboard/static/assets/stu-logo-color.png" alt="" width="40" height="40">'
        '<img class="brand-logo brand-logo--dark" src="/dashboard/static/assets/stu-logo-white.png" alt="" width="40" height="40">'
        "</span>"
    )
    switcher_block = f'      <div class="login-theme-row">{theme_switcher_html}</div>\n' if theme_switcher_html else ""
    script_block = f"  <script>{script}</script>\n" if script else ""
    return (
        "<!doctype html>\n"
        f'<html lang="zh-CN" data-theme="{safe_theme}">\n'
        "<head>\n"
        '  <meta charset="utf-8">\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"{theme_meta}"
        '  <meta name="referrer" content="strict-origin">\n'
        f"{preload_html}"
        f"  <title>{escape_html(safe_login_title)}</title>\n"
        f"  {favicon_html}{style_html}"
        "</head>\n"
        "<body>\n"
        '  <div class="login-shell">\n'
        '    <main class="login-card" aria-labelledby="login-title">\n'
        '      <div class="login-brand">\n'
        '        <span class="brand">\n'
        f"          {logo_block}\n"
        '          <span class="brand-copy">\n'
        f'            <span class="brand-name">{escape_html(safe_site_name)}</span>\n'
        f'            <span class="brand-sub">{escape_html(safe_org_name)}</span>\n'
        "          </span>\n"
        "        </span>\n"
        '        <h1 id="login-title">登录工作台</h1>\n'
        "      </div>\n"
        f"      {error_html}\n"
        '      <form class="login-form" method="post" action="/dashboard/login">\n'
        f'        <input type="hidden" name="next" value="{escape_html(safe_next)}">\n'
        f'        <label>{"工作台账号" if sso_enabled else "账号"}'
        '<input class="form-control" name="username" required autocomplete="username" autofocus placeholder="请输入馆员或管理员账号">'
        "</label>\n"
        f'        <label>{"工作台密码" if sso_enabled else "密码"}'
        '<input class="form-control" type="password" name="password" required autocomplete="current-password" placeholder="请输入密码">'
        "</label>\n"
        '        <div class="login-actions">\n'
        '          <button class="button login-submit" type="submit">登录工作台</button>\n'
        f"{sso_link}"
        '        </div>\n'
        "      </form>\n"
        f"{switcher_block}"
        f'      <p class="login-footer">{footer}</p>\n'
        "    </main>\n"
        "  </div>\n"
        f"{script_block}"
        "</body>\n"
        "</html>"
    )
