"""Pure server-rendered HTML pages for dashboard login, RBAC user admin, and `1.` preset dual-review."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import quote

from .auth import (
    ALL_LIBRARIAN_PERMISSIONS,
    DEFAULT_LIBRARIAN_PERMISSIONS,
    DEPARTMENT_LABELS,
    PERMISSION_LABELS,
)
from .dashboard_controls import action_dialog, compact_item
from .preset_workflow import MAX_REVISION_NOTE_CHARS, compute_preset_diff
from .shared import escape_html, render_notice_html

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


def render_admin_users_page(
    users: Sequence[Mapping[str, Any]],
    *,
    current_username: str,
    sso_enabled: bool = False,
    roster_text: str = "",
    roster_error: str = "",
    notice: str = "",
    notice_kind: str = "info",
) -> str:
    """Render pure HTML fragment for administrator user & RBAC permission management."""
    notice_html = render_notice_html(notice, notice_kind)
    default_perms = frozenset(DEFAULT_LIBRARIAN_PERMISSIONS)
    clean_current = str(current_username or "").strip()

    binding_notice = '<p class="panel-note">更改或清空汕大账号后，该用户须重新登录。</p>' if sso_enabled else ""
    roster_notice = '<p class="panel-note">仅限汕大单点登录。普通馆员未勾选权限时只能查看登录状态。</p>'

    def sso_field(value: str = "") -> str:
        if not sso_enabled:
            return ""
        hint = "清空即解绑" if value else "选填"
        return (
            f'<label>汕大账号（{hint}，不含邮箱后缀）'
            f'<input class="form-control" name="sso_username" value="{escape_html(value)}" '
            'maxlength="64" autocomplete="off" autocapitalize="none" spellcheck="false"></label>'
        )

    def dialog_head(key: str, title: str) -> str:
        return (
            f'<dialog class="user-dialog" id="{key}" aria-labelledby="{key}-title">'
            '<div class="panel-head">'
            f'<h2 id="{key}-title">{escape_html(title)}</h2>'
            '<button class="button button--quiet button--xs" type="button" data-user-close>关闭</button>'
            '</div>'
        )

    import_button = import_panel = ""
    if sso_enabled:
        import_button = (
            '<button class="button button--quiet button--xs" type="button" '
            'aria-haspopup="dialog" aria-controls="staff-roster">导入馆员名单</button>'
        )
        import_panel = (
            f'{dialog_head("staff-roster", "导入馆员名单")}'
            '<form class="user-create-form" method="post" action="/dashboard/admin/users/import">'
            f'{render_notice_html(roster_error, "error")}'
            '<label>从 Excel 复制两列：姓名、邮箱'
            '<textarea class="form-control" name="roster" rows="7" required spellcheck="false" '
            'autocomplete="off" aria-describedby="roster-hint" '
            'placeholder="Name,Email&#10;示例馆员,sample@stu.edu.cn">'
            f'{escape_html(roster_text)}</textarea></label>'
            '<p class="panel-note" id="roster-hint">每行一人，可带表头。仅接受学校统一管理的 @stu.edu.cn 邮箱。'
            f'两列名单的部门由员工首次登录时选择；旧三列名单仍可填写部门。可选部门：{"、".join(DEPARTMENT_LABELS.values())}。</p>'
            '<p class="panel-note">新员工通过汕大认证登录，默认可查看工作台、回复读者、结案和生成模板草稿。流通部可转派工单。'
            '已有邮箱会跳过，未列出的账号不会停用。</p>'
            '<div class="user-form-actions"><button class="button" type="submit">导入名单</button></div>'
            '</form></dialog>'
        )

    create_panel = (
        f'{dialog_head("user-create", "新建账号")}'
        '<form class="user-create-form" method="post" action="/dashboard/admin/users/create">'
        '<div class="user-form-fields">'
        "<label>账号（2-32位字母/数字/下划线）"
        '<input class="form-control" name="username" minlength="2" maxlength="32" '
        'pattern="[a-zA-Z0-9][a-zA-Z0-9_.-]{1,31}" required autocomplete="off" placeholder="如 lib_zhang">'
        "</label>"
        "<label>显示姓名"
        '<input class="form-control" name="display_name" maxlength="64" autocomplete="off" placeholder="如 张馆员">'
        "</label>"
        "<label>初始密码（至少 6 位）"
        '<input class="form-control" type="password" name="password" minlength="6" required '
        'autocomplete="new-password" placeholder="至少 6 位字符">'
        "</label>"
        "<label>角色"
        '<select class="form-control" name="role">'
        '<option value="librarian" selected>普通馆员</option>'
        '<option value="admin">管理员</option>'
        "</select>"
        "</label>"
        f"{_render_department_select()}"
        f"{sso_field()}"
        "</div>"
        '<div class="user-perms-block">'
        '<span class="perm-label">权限配置</span>'
        f"{_render_permission_checkboxes(default_perms)}"
        "</div>"
        '<div class="user-form-actions">'
        '<button class="button" type="submit">创建账号</button>'
        "</div>"
        "</form>"
        "</dialog>"
    )

    user_list = [u for u in users if isinstance(u, Mapping)]
    search = ""
    if not user_list:
        list_body = '<p class="panel-note">当前暂无数据库馆员账号（环境变量超级管理员始终可用）。</p>'
        if sso_enabled:
            list_body = '<p class="panel-footnote">尚无馆员账号。导入名单后，点击员工姓名分配权限。</p>'
    else:
        if sso_enabled:
            search = (
                '<input class="form-control" id="user-search" type="search" autocomplete="off" '
                'aria-label="搜索账号、姓名或部门" placeholder="搜索邮箱、姓名、账号或部门">'
            )
        cards: list[str] = []
        for index, user in enumerate(user_list):
            dialog_id = f"user-edit-{index}"
            department = str(user.get("department") or "")
            username = str(user.get("username") or "").strip()
            email = str(user.get("sso_email") or "")
            identity = email or username
            display_name = str(user.get("display_name") or "").strip()
            role = str(user.get("role") or "librarian").strip()
            is_active = bool(user.get("is_active", True))
            last_login_raw = user.get("last_login_utc")
            last_login = str(last_login_raw).strip() if last_login_raw else "从未登录"
            user_perms = set(_normalize_str_list(user.get("permissions")))

            role_badge = (
                '<span class="badge ochre">管理员</span>'
                if role == "admin"
                else '<span class="badge muted">普通馆员</span>'
            )
            status_badge = (
                '<span class="badge good">启用</span>'
                if is_active
                else '<span class="badge muted">已停用</span>'
            )
            if email and is_active and role != "admin" and not user_perms:
                status_badge = '<span class="badge ochre">待授权</span>'
            self_badge = (
                '<span class="badge muted">当前登录</span>'
                if clean_current and username == clean_current
                else ""
            )
            display_html = f'<span class="user-display-name">{escape_html(display_name)}</span>' if display_name else ""

            action_user = escape_html(_safe_path_segment(username))
            sel_lib = " selected" if role != "admin" else ""
            sel_admin = " selected" if role == "admin" else ""
            sel_active = " selected" if is_active else ""
            sel_inactive = " selected" if not is_active else ""

            password_action = "" if email else (
                f'<details name="{dialog_id}-action">'
                '<summary class="button button--reset-quiet button--xs">重置密码</summary>'
                f'<form class="user-pw-form" method="post" action="/dashboard/admin/users/{action_user}/password">'
                '<input class="form-control" type="password" name="new_password" minlength="6" required '
                'autocomplete="new-password" placeholder="输入新密码（至少 6 位）">'
                '<button class="button button--quiet button--xs" type="submit">更新密码并强制重新登录</button>'
                '</form></details>'
            )
            cards.append(
                f'<button class="user-row" type="button" aria-haspopup="dialog" aria-controls="{dialog_id}">'
                f'<code>{escape_html(identity)}</code>'
                f'<span class="user-row-name">{display_html}{self_badge}</span>'
                f'<span>{DEPARTMENT_LABELS.get(department, "未分配")}</span>'
                f'<span class="user-row-role">{role_badge}</span>{status_badge}'
                '<span class="user-row-edit">编辑</span>'
                '</button>'
                f'{dialog_head(dialog_id, "编辑账号 · " + identity)}'
                f'<p class="queue-time">{self_badge} 最近登录：{escape_html(last_login)}</p>'
                f'<form class="user-edit-form" method="post" action="/dashboard/admin/users/{action_user}/update">'
                '<div class="user-edit-fields">'
                "<label>显示姓名"
                f'<input class="form-control" name="display_name" value="{escape_html(display_name)}" maxlength="64" autocomplete="off">'
                "</label>"
                "<label>角色"
                '<select class="form-control" name="role">'
                f'<option value="librarian"{sel_lib}>普通馆员</option>'
                f'<option value="admin"{sel_admin}>管理员</option>'
                "</select>"
                "</label>"
                f'{_render_department_select(department)}'
                "<label>账号状态"
                '<select class="form-control" name="is_active">'
                f'<option value="1"{sel_active}>启用</option>'
                f'<option value="0"{sel_inactive}>已停用</option>'
                "</select>"
                "</label>"
                f'{"" if email else sso_field(str(user.get("sso_username") or ""))}'
                "</div>"
                f'{roster_notice if email else binding_notice}'
                '<div class="user-perms-block">'
                f"{_render_permission_checkboxes(user_perms)}"
                "</div>"
                '<div class="user-form-actions">'
                f'<button class="button button--quiet" type="submit">{"保存账号设置" if sso_enabled else "保存权限与状态"}</button>'
                "</div>"
                "</form>"
                '<div class="user-account-actions">'
                f'{password_action}'
                f'<details name="{dialog_id}-action">'
                '<summary class="button button--danger-quiet button--xs">删除账号</summary>'
                f'<form class="trash-confirm-popover" method="post" action="/dashboard/admin/users/{action_user}/delete">'
                '<input type="hidden" name="confirm" value="yes">'
                '<span class="trash-confirm-label">确认删除账号？会话将失效，历史记录保留，用户名不可重用。</span>'
                '<button class="button button--danger button--xs" type="submit">确认删除</button>'
                "</form>"
                "</details>"
                "</div>"
                "</dialog>"
            )
        list_body = f'<div class="user-list">{"".join(cards)}</div>'

    list_panel = (
        '<section class="panel panel--span-12" aria-labelledby="user-list-title">'
        '<div class="panel-head user-list-head">'
        '<div class="panel-head-title"><h2 id="user-list-title">账号与权限列表</h2>'
        f'<span class="period-chip" id="user-count" aria-live="polite">共 {len(user_list)} 个账号</span></div>'
        f'<div class="panel-head-actions">{import_button}'
        '<button class="button button--xs" type="button" aria-haspopup="dialog" aria-controls="user-create">新建账号</button>'
        "</div></div>"
        f"{search}{list_body}"
        "</section>"
    )

    return f'{notice_html}<div class="dashboard-grid">{list_panel}{import_panel}{create_panel}</div>'


def render_account_password_page(
    *,
    username: str,
    display_name: str,
    role: str,
    can_change_password: bool,
    source: str = "db",
    notice: str = "",
    notice_kind: str = "info",
) -> str:
    """Render pure HTML fragment for self-service password change (librarians and admins)."""
    notice_html = render_notice_html(notice, notice_kind)
    clean_user = str(username or "").strip()
    clean_display = str(display_name or "").strip()
    is_admin = str(role or "").strip().lower() == "admin"

    role_badge = (
        '<span class="badge ochre">管理员</span>'
        if is_admin
        else '<span class="badge muted">普通馆员</span>'
    )
    if can_change_password:
        source_badge = '<span class="badge good">独立账号</span>'
    elif is_admin:
        source_badge = '<span class="badge muted">环境变量内置账号</span>'
    else:
        source_badge = '<span class="badge muted">系统内置账号</span>'
    display_html = (
        f'<span class="user-display-name">{escape_html(clean_display)}</span>'
        if clean_display and clean_display != clean_user
        else ""
    )

    identity_bar = (
        '<div class="user-card-identity">'
        f"<code>{escape_html(clean_user)}</code>"
        f"{display_html}"
        f"{role_badge}"
        f"{source_badge}"
        "</div>"
    )

    if can_change_password:
        retry = bool(notice and notice_kind == "error")
        error_html = f'<div id="account-password-error">{notice_html}</div>' if retry else ""
        retry_attrs = ' autofocus aria-describedby="account-password-error"' if retry else ""
        form_html = (
            f"{error_html}"
            '<p class="panel-note">密码需至少 6 位，不可全为空格且长度适中。修改成功后，当前账号在所有设备都将退出登录，需使用新密码重新登录。</p>'
            '<form class="account-pw-form" method="post" action="/dashboard/account/password">'
            f'<input type="text" name="username" value="{escape_html(clean_user)}" autocomplete="username" hidden aria-hidden="true" tabindex="-1">'
            '<div class="account-pw-fields">'
            "<label>当前密码"
            '<input class="form-control" type="password" name="current_password" required '
            f'autocomplete="current-password" placeholder="请输入当前密码"{retry_attrs}>'
            "</label>"
            "<label>新密码（至少 6 位）"
            '<input class="form-control" type="password" name="new_password" minlength="6" required '
            'autocomplete="new-password" placeholder="请输入新密码（至少 6 位）">'
            "</label>"
            "<label>确认新密码"
            '<input class="form-control" type="password" name="confirm_password" minlength="6" required '
            'autocomplete="new-password" placeholder="请再次输入新密码">'
            "</label>"
            "</div>"
            '<div class="user-form-actions">'
            '<button class="button" type="submit">保存新密码并重新登录</button>'
            "</div>"
            "</form>"
        )
        dialog_html = action_dialog("account-password-edit", "修改密码", form_html, opened=retry)
        body_html = f"<div>{dialog_html}</div>"
        if retry:
            notice_html = ""
    elif source == "env_admin" or is_admin:
        body_html = (
            '<p class="panel-note">'
            "当前登录的是环境变量兜底超级管理员账号（<code>admin</code>），其密码由部署配置中的 "
            "<code>SUPPORT_DASHBOARD_ADMIN_PASSWORD</code> 托管，无法在网页端直接修改。"
            "如需更换该密码，请修改部署环境变量并重启服务；如需在网页端自助改密，可在"
            ' <a href="/dashboard/admin/users">账号权限</a> 创建独立数据库管理员账号后使用。'
            "</p>"
        )
    else:
        body_html = (
            '<p class="panel-note">'
            "当前登录的是系统内置的公共馆员账号（<code>librarian</code>），暂不支持在网页端直接修改密码。"
            "如需修改密码或开通个人专属账号，请联系系统管理员处理。"
            "</p>"
        )

    panel = (
        '<section class="panel panel--span-12" aria-labelledby="account-pw-title">'
        '<div class="panel-head">'
        '<h2 id="account-pw-title">修改登录密码</h2>'
        f'<span class="period-chip">当前账号：{escape_html(clean_user)}</span>'
        "</div>"
        f'<div class="account-pw-body">{identity_bar}{body_html}</div>'
        "</section>"
    )
    return f'{notice_html}<div class="dashboard-grid">{panel}</div>'


def _normalize_active_preset(item: Any) -> dict[str, Any]:
    if isinstance(item, Mapping):
        preset_id = str(item.get("preset_id") or item.get("id") or "").strip()
        title = str(item.get("title") or "").strip()
        aliases = _normalize_str_list(item.get("aliases"))
        applicability = str(item.get("applicability") or "").strip()
        body = str(item.get("body") or "").strip()
        is_dynamic = bool(item.get("is_dynamic", False))
    else:
        preset_id = str(getattr(item, "preset_id", "") or "").strip()
        title = str(getattr(item, "title", "") or "").strip()
        aliases = _normalize_str_list(getattr(item, "aliases", ()))
        applicability = str(getattr(item, "applicability", "") or "").strip()
        body = str(getattr(item, "body", "") or "").strip()
        is_dynamic = bool(getattr(item, "is_dynamic", False))
    return {
        "preset_id": preset_id,
        "title": title,
        "aliases": aliases,
        "applicability": applicability,
        "body": body,
        "is_dynamic": is_dynamic,
    }


def _render_alias_tags(aliases: Sequence[str]) -> str:
    if not aliases:
        return '<span class="panel-note">无触发别名</span>'
    tags = "".join(f'<span class="badge muted">{escape_html(alias)}</span>' for alias in aliases)
    return f'<div class="preset-aliases">{tags}</div>'


def _render_ai_review_badge(status: str) -> str:
    clean = str(status or "").strip().lower()
    if clean == "passed":
        return '<span class="badge good">AI 通过</span>'
    if clean in ("rejected", "failed"):
        return '<span class="badge urgent">AI 驳回</span>'
    return '<span class="badge muted">待 AI 终审</span>'


def _render_audit_box(ai_status: str, reasons: Sequence[str], suggestion: str) -> str:
    clean_reasons = [str(r).strip() for r in reasons if str(r).strip()]
    clean_suggestion = str(suggestion or "").strip()
    if not clean_reasons and not clean_suggestion:
        return ""
    is_passed = str(ai_status or "").strip().lower() == "passed"
    box_class = "audit-box audit-box--passed" if is_passed else "audit-box audit-box--rejected"
    heading = "AI 终审结果：通过" if is_passed else "AI 终审驳回详情"
    reasons_html = ""
    if clean_reasons:
        items = "".join(f"<li>{escape_html(reason)}</li>" for reason in clean_reasons)
        reasons_html = f'<ul class="audit-reasons">{items}</ul>'
    suggestion_html = (
        f'<p class="audit-suggestion"><strong>修改建议：</strong>{escape_html(clean_suggestion)}</p>'
        if clean_suggestion
        else ""
    )
    return (
        f'<div class="{box_class}" role="status">'
        f'<p class="audit-box-title">{escape_html(heading)}</p>'
        f"{reasons_html}"
        f"{suggestion_html}"
        "</div>"
    )


def _render_merge_diff_box(old_preset: Mapping[str, Any], new_body: str) -> str:
    old_body = str(old_preset.get("body") or "")
    entries = compute_preset_diff(old_body, new_body)
    lines: list[str] = []
    for entry in entries:
        kind = entry.get("kind", "same")
        text = entry.get("text", "")
        if kind == "add":
            lines.append(f'<div class="diff-line diff-line--add">+ {escape_html(text)}</div>')
        elif kind == "del":
            lines.append(f'<div class="diff-line diff-line--del">- {escape_html(text)}</div>')
        else:
            lines.append(f'<div class="diff-line diff-line--same">  {escape_html(text)}</div>')
    target_title = str(old_preset.get("title") or "")
    target_id = str(old_preset.get("preset_id") or "")
    header = (
        f'<div class="diff-box-head">合并对比（基准：{escape_html(target_title)} '
        f"<code>{escape_html(target_id)}</code>）</div>"
    )
    return (
        '<div class="diff-box" aria-label="合并前后正文对比">'
        f"{header}"
        f'<div class="diff-lines">{"".join(lines)}</div>'
        "</div>"
    )


def _render_active_presets_panel(active_presets: Sequence[Mapping[str, Any]]) -> str:
    header = (
        '<div class="panel-head">'
        '<h2 id="active-presets-title">当前生效常用模板</h2>'
        f'<span class="period-chip">{len(active_presets)} 条</span>'
        "</div>"
    )
    if not active_presets:
        return (
            '<section class="panel panel--span-12" aria-labelledby="active-presets-title">'
            f"{header}"
            '<p class="panel-note">当前暂无生效的常用模板。</p>'
            "</section>"
        )

    rows: list[str] = []
    for preset in active_presets:
        preset_id = str(preset["preset_id"])
        title = str(preset["title"] or preset_id or "未命名模板")
        source_badge = (
            '<span class="badge good">在线新增</span>'
            if preset["is_dynamic"]
            else '<span class="badge muted">系统预置</span>'
        )
        aliases_html = _render_alias_tags(preset["aliases"])
        applicability = str(preset["applicability"] or "")
        app_html = (
            f'<p class="preset-applicability"><strong>适用条件：</strong>{escape_html(applicability)}</p>'
            if applicability
            else ""
        )
        body = str(preset["body"] or "")
        title_html = escape_html(title)
        id_html = f"<code>{escape_html(preset_id)}</code>" if preset_id else ""
        rows.append(compact_item(
            f"<strong>{title_html}</strong> {id_html} {source_badge}",
            '<div class="draft-card">'
            f'<div class="draft-card-title-group"><h3>{title_html}</h3>{id_html}{source_badge}</div>'
            f"{aliases_html}{app_html}"
            f'<pre class="preset-body-pre">{escape_html(body)}</pre>'
            "</div>",
        ))
    return (
        '<section class="panel panel--span-12" aria-labelledby="active-presets-title">'
        f'{header}{"".join(rows)}'
        "</section>"
    )


def render_presets_review_page(
    drafts: Sequence[Mapping[str, Any]],
    active_presets: Sequence[Any],
    *,
    active_tab: str = "draft",
    can_review: bool = False,
    notice: str = "",
    notice_kind: str = "info",
    notice_title: str = "",
    notice_details: Sequence[str] = (),
    status_counts: Mapping[str, int] | None = None,
    learned_candidate_count: int | None = None,
    templates_total_count: int | None = None,
    active_override_html: str = "",
    learned_html: str = "",
) -> str:
    """Render pure HTML fragment for `1.` preset drafts, AI dual-review, merge diffs, live templates, and learned lexicon."""
    tab = active_tab if active_tab in _VALID_PRESET_TABS else "draft"
    normalized_active = [_normalize_active_preset(item) for item in active_presets]
    active_by_id = {p["preset_id"]: p for p in normalized_active if p["preset_id"]}

    draft_items = [d for d in drafts if isinstance(d, Mapping)]
    if status_counts is not None:
        counts = {
            "draft": max(0, int(status_counts.get("draft", 0))),
            "published": max(0, int(status_counts.get("published", 0))),
            "rejected": max(0, int(status_counts.get("rejected", 0))),
            "active": len(normalized_active),
        }
    else:
        counts = {
            "draft": sum(1 for d in draft_items if str(d.get("status") or "").strip() == "draft"),
            "published": sum(1 for d in draft_items if str(d.get("status") or "").strip() == "published"),
            "rejected": sum(1 for d in draft_items if str(d.get("status") or "").strip() == "rejected"),
            "active": len(normalized_active),
        }

    if learned_candidate_count is not None:
        tabs: tuple[tuple[str, str, str, int], ...] = (
            (
                "active",
                "/dashboard/presets?tab=active",
                "生效模板与词库",
                max(0, int(templates_total_count)) if templates_total_count is not None else counts["active"],
            ),
            ("learned", "/dashboard/presets?tab=learned", "待审词条", max(0, int(learned_candidate_count))),
            ("draft", "/dashboard/presets?tab=draft", "待审核草稿", counts["draft"]),
            ("published", "/dashboard/presets?tab=published", "已发布", counts["published"]),
            ("rejected", "/dashboard/presets?tab=rejected", "已驳回", counts["rejected"]),
        )
    else:
        tabs = (
            ("draft", "/dashboard/presets?tab=draft", "待审核草稿", counts["draft"]),
            ("published", "/dashboard/presets?tab=published", "已发布", counts["published"]),
            ("rejected", "/dashboard/presets?tab=rejected", "已驳回", counts["rejected"]),
            ("active", "/dashboard/presets?tab=active", "当前生效常用模板", counts["active"]),
        )
    tab_links: list[str] = []
    for key, href, label, count in tabs:
        current = ' aria-current="page"' if tab == key else ""
        tab_links.append(
            f'<a href="{href}"{current}>{escape_html(label)} <span class="view-tab-count">{count}</span></a>'
        )
    tabs_html = f'<nav class="view-tabs" aria-label="模板与词库视图">{"".join(tab_links)}</nav>'
    notice_html = render_notice_html(
        notice,
        notice_kind,
        title=notice_title,
        details=notice_details,
    )

    if tab == "active":
        if active_override_html:
            return f"{tabs_html}{active_override_html}"
        content_html = _render_active_presets_panel(normalized_active)
        return f'{tabs_html}{notice_html}<div class="dashboard-grid">{content_html}</div>'

    if tab == "learned":
        return f"{tabs_html}{learned_html}"

    filtered = [d for d in draft_items if str(d.get("status") or "").strip() == tab]
    if not filtered:
        empty_note = _PRESET_EMPTY_NOTES.get(tab, "暂无记录。")
        empty_panel = (
            '<section class="panel panel--span-12">'
            f'<p class="panel-note">{escape_html(empty_note)}</p>'
            "</section>"
        )
        return f'{tabs_html}{notice_html}<div class="dashboard-grid">{empty_panel}</div>'

    rows: list[str] = []
    for index, draft in enumerate(filtered):
        draft_id_raw = draft.get("draft_id", "")
        safe_did = escape_html(_safe_draft_id(draft_id_raw))
        title = str(draft.get("title") or "").strip()
        mode = str(draft.get("mode") or "create").strip().lower()
        target_preset_id = str(draft.get("target_preset_id") or "").strip()
        preset_id = str(draft.get("preset_id") or "").strip()
        aliases = _normalize_str_list(draft.get("aliases"))
        applicability = str(draft.get("applicability") or "").strip()
        body = str(draft.get("body") or "")
        revision_note = str(draft.get("revision_note") or "").strip()
        created_by = str(draft.get("created_by") or "").strip() or "未知"
        created_at = str(draft.get("created_at_utc") or "").strip()
        reviewed_by = str(draft.get("reviewed_by") or "").strip()
        published_at = str(draft.get("published_at_utc") or "").strip()
        source_question = str(draft.get("source_question") or "").strip()
        staff_reply = str(draft.get("staff_reply") or "").strip()
        ai_note = str(draft.get("ai_generation_note") or "").strip()
        ai_status = str(draft.get("ai_review_status") or "pending").strip().lower()
        ai_reasons = _normalize_str_list(draft.get("ai_review_reasons"))
        ai_suggestion = str(draft.get("ai_review_suggestion") or "").strip()

        mode_badge = (
            '<span class="badge ochre">并入已有模板</span>'
            if mode == "merge"
            else '<span class="badge good">新建模板</span>'
        )
        ai_badge = _render_ai_review_badge(ai_status)

        source_parts: list[str] = []
        if source_question:
            source_parts.append(
                f'<div class="queue-thread"><strong>原读者提问：</strong>{escape_html(source_question)}</div>'
            )
        if staff_reply:
            source_parts.append(
                f'<div class="queue-thread"><strong>馆员原答复：</strong>{escape_html(staff_reply)}</div>'
            )
        if ai_note:
            source_parts.append(
                f'<div class="queue-thread"><strong>AI 生成说明：</strong>{escape_html(ai_note)}</div>'
            )
        source_body = "".join(source_parts) or '<p class="panel-note">无来源对话记录。</p>'

        audit_html = _render_audit_box(ai_status, ai_reasons, ai_suggestion)

        diff_html = ""
        if mode == "merge" and target_preset_id and target_preset_id in active_by_id:
            diff_html = _render_merge_diff_box(active_by_id[target_preset_id], body)

        edit_html = ""
        if tab == "draft":
            sel_create = " selected" if mode != "merge" else ""
            sel_merge = " selected" if mode == "merge" else ""
            target_options = ['<option value="">（新建模式无需选择）</option>']
            seen_targets: set[str] = set()
            for ap in normalized_active:
                ap_id = str(ap["preset_id"])
                ap_title = str(ap["title"] or ap_id)
                if not ap_id:
                    continue
                seen_targets.add(ap_id)
                selected_attr = " selected" if ap_id == target_preset_id else ""
                target_options.append(
                    f'<option value="{escape_html(ap_id)}"{selected_attr}>{escape_html(ap_title)} ({escape_html(ap_id)})</option>'
                )
            if target_preset_id and target_preset_id not in seen_targets:
                target_options.append(
                    f'<option value="{escape_html(target_preset_id)}" selected>{escape_html(target_preset_id)}（未在当前生效列表）</option>'
                )

            review_buttons = ""
            if can_review:
                review_buttons = (
                    '<button class="button" type="submit" '
                    'data-pending-immediate="1" '
                    'data-pending-title="正在进行 AI 终审并发布" '
                    'data-pending-desc="正在调用 AI 审核模型校验隐私安全、通用性与分类重合，通常需要数秒至数十秒，请耐心等待，期间请勿重复提交或关闭页面。" '
                    'name="intent" value="publish">AI 终审并发布生效</button>'
                    '<button class="button button--danger-quiet" type="submit" '
                    'data-pending-title="正在驳回模板草稿" '
                    'formnovalidate name="intent" value="reject">驳回草稿</button>'
                )

            aliases_text = "\n".join(aliases)
            draft_version = escape_html(str(draft.get("updated_at_epoch", "")))
            form_html = (
                f'<form class="draft-edit-form" method="post" action="/dashboard/presets/drafts/{safe_did}/save">'
                f'<input type="hidden" name="expected_updated_at_epoch" value="{draft_version}">'
                '<div class="draft-form-grid">'
                "<label>发布模式"
                '<select class="form-control" name="mode">'
                f'<option value="create"{sel_create}>新建模板</option>'
                f'<option value="merge"{sel_merge}>并入已有模板</option>'
                "</select>"
                "</label>"
                "<label>并入目标模板"
                '<select class="form-control" name="target_preset_id">'
                f'{"".join(target_options)}'
                "</select>"
                "</label>"
                "<label>模板编号"
                f'<input class="form-control" name="preset_id" value="{escape_html(preset_id)}" maxlength="64" required>'
                "</label>"
                "<label>模板标题"
                f'<input class="form-control" name="title" value="{escape_html(title)}" maxlength="120" required>'
                "</label>"
                "</div>"
                "<label>触发别名（每行一条）"
                f'<textarea class="form-control" name="aliases" rows="3">{escape_html(aliases_text)}</textarea>'
                "</label>"
                "<label>适用条件"
                f'<textarea class="form-control" name="applicability" rows="2">{escape_html(applicability)}</textarea>'
                "</label>"
                "<label>回复正文"
                f'<textarea class="form-control" name="body" rows="6">{escape_html(body)}</textarea>'
                "</label>"
                "<label>修改补充说明（选填，随 AI 终审一并提交，不对外发布）"
                f'<textarea class="form-control" name="revision_note" rows="2" maxlength="{MAX_REVISION_NOTE_CHARS}" '
                'placeholder="如：新学期开馆时间调整、旧规则已废止或勘误原因，便于 AI 核对前后模板事实变更">'
                f"{escape_html(revision_note)}</textarea>"
                "</label>"
                '<div class="draft-form-actions">'
                '<button class="button button--quiet" type="submit" '
                'data-pending-title="正在保存模板草稿" name="intent" value="save">保存修改</button>'
                f"{review_buttons}"
                "</div>"
                "</form>"
            )
            edit_html = action_dialog(
                f"preset-draft-edit-{index}",
                "编辑草稿",
                form_html,
                title=f"编辑草稿 · {title or '未命名草稿'}",
            )

        meta_bits = [f"模板编号：<code>{escape_html(preset_id)}</code>"]
        if mode == "merge" and target_preset_id:
            meta_bits.append(f"并入目标：<code>{escape_html(target_preset_id)}</code>")
        if reviewed_by:
            meta_bits.append(f"审核人：{escape_html(reviewed_by)}")
        if published_at:
            meta_bits.append(f"发布时间：{escape_html(published_at)}")
        revision_note_html = (
            f'<p class="preset-revision-note"><strong>修改补充说明：</strong>{escape_html(revision_note)}</p>'
            if revision_note
            else ""
        )
        display_title = escape_html(title or "未命名草稿")
        id_html = f'<span class="draft-id">#{escape_html(draft_id_raw)}</span>'
        badges = f"{mode_badge} {ai_badge}"
        rows.append(compact_item(
            f"<strong>{display_title}</strong> {id_html} {badges}",
            '<div class="draft-card">'
            '<div class="draft-card-head"><div class="draft-card-title-group">'
            f"{id_html}<h3>{display_title}</h3>{badges}"
            "</div>"
            f'<span class="queue-time">提交人：{escape_html(created_by)}'
            f'{f" · {escape_html(created_at)}" if created_at else ""}</span>'
            "</div>"
            f"{f'<div>{edit_html}</div>' if edit_html else ''}"
            f"{source_body}{audit_html}{diff_html}"
            '<div class="draft-readonly">'
            f'<p class="panel-note">{" · ".join(meta_bits)}</p>'
            f"{_render_alias_tags(aliases)}"
            f'<p class="preset-applicability"><strong>适用条件：</strong>{escape_html(applicability)}</p>'
            f"{revision_note_html}"
            f'<pre class="preset-body-pre">{escape_html(body)}</pre>'
            "</div></div>",
            key=f"preset-draft-{safe_did}" if safe_did else "",
        ))

    return (
        f'{tabs_html}{notice_html}<div class="dashboard-grid">'
        f'<section class="panel panel--span-12">{"".join(rows)}</section>'
        "</div>"
    )
