from __future__ import annotations

from collections.abc import (
    Mapping,
    Sequence,
)
from typing import Any
from support_backend.auth import (
    DEFAULT_LIBRARIAN_PERMISSIONS,
    DEPARTMENT_LABELS,
)
from .dashboard_controls import action_dialog
from support_backend.shared import escape_html
from .dashboard_controls import render_notice_html
from .dashboard_pages_login import (
    _normalize_str_list,
    _render_department_select,
    _render_permission_checkboxes,
    _safe_path_segment,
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
