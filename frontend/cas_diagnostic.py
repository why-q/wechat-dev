"""HTML for the privileged, one-time CAS attribute diagnostic."""

from html import escape

from .assets import load_style, load_template

_STYLE = load_style("cas-diagnostic.css")
_PAGE = load_template("cas_diagnostic.html")


def _page(content: str, action: str, label: str) -> str:
    return _PAGE.format(style=_STYLE, content=content, action=action, label=label)


def render_index(reason: str, path: str) -> str:
    errors = {
        "expired": "请求已过期或已使用。请在同一浏览器中重新认证。",
        "invalid": "校方未接受本次票据，请重新认证。",
        "unavailable": "未能取得有效的校方响应，请稍后再试。",
    }
    error = errors.get(reason)
    return _page(
        (f'<p role="alert">{error}</p>' if error else '')
        + '<p>查看学校统一认证为你的账号返回了哪些字段，例如所属单位或人员类别。</p>'
        '<small>只在 sso.stu.edu.cn 输入校内密码。请在 5 分钟内完成认证。'
        '本次诊断不会绑定账号或改变工作台权限。</small>',
        f"{path}/start", "前往汕大认证",
    )

def render_result(fields: list[tuple[str, str]], path: str) -> str:
    rows = "".join(
        f'<tr><th scope="row">{escape(name)}</th><td><details><summary>查看</summary>'
        f'{escape(value) if value else "（空值）"}</details></td></tr>' for name, value in fields
    )
    summary = "校方认证成功。本次只有账号可展示。" if len(fields) == 1 else "校方认证成功。点「查看」核对每个字段的值。"
    return _page(
        f'<p>{summary}</p><table><thead><tr><th>字段名</th><th>本次返回值</th></tr></thead>'
        f'<tbody>{rows}</tbody></table><small>如需反馈，只发字段名，不要发送个人信息。刷新后结果失效。</small>',
        path, "结束查看",
    )
