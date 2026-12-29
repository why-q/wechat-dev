from __future__ import annotations

from .dashboard_controls import compact_item

def _icon(path: str) -> str:
    return (
        '<svg aria-hidden="true" width="17" height="17" viewBox="0 0 24 24" fill="none" '
        'stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">'
        f'<path d="{path}"/></svg>'
    )
_EDIT_ICON = _icon("M4 16L17 3l4 4L8 20l-5 1z M14 6l4 4 M13 21h8")
def _action_row(summary: str, body: str, actions: str) -> str:
    return (
        f'<div class="learned-row">{compact_item(summary, body)}'
        f'<div class="learned-actions">{actions}</div></div>'
    )
_STATUS_META: dict[str, tuple[str, str]] = {
    "candidate": ("待审核", "ochre"),
    "active": ("已生效", "good"),
    "revoked": ("已停用", "muted"),
    "denylisted": ("已拉黑", "urgent"),
}
_SOURCE_LABELS: dict[str, str] = {
    "captured": "模型捕获",
    "auto_promoted": "自动晋升 (≥2人)",
    "human_approved": "馆员批准",
}
LEARNED_RESULT_NOTICES: dict[str, tuple[str, str]] = {
    "created": ("词条已绑定到目标模板并立即生效。", "info"),
    "approved": ("规则已批准并立即生效。", "info"),
    "rejected": ("规则已加入黑名单，后续不再自动提议。", "info"),
    "revoked": ("规则已停用并立即生效。", "info"),
    "tpl-saved": ("模板内容已保存并立即生效。", "info"),
    "tpl-reset": ("内置模板已恢复为系统默认话术并立即生效。", "info"),
    "tpl-too-long": ("保存失败：模板正文超过微信单条消息字数上限（约 600 字），请精简后重试。", "error"),
    "tpl-guardrail": ("保存失败：内容包含个人隐私信息（手机号/邮箱/学号证件号）或一次性个案措辞，请脱敏改写后重试。", "error"),
    "tpl-no-dir": ("保存失败：系统尚未启用在线模板编辑功能，请联系管理员检查配置。", "error"),
    "conflict": ("保存失败：该表达或正则已绑定到其他模板，请先停用冲突规则或修改表达。", "error"),
    "missing-preset": ("操作失败：目标固定模板不存在或已下线，请重新选择有效模板。", "error"),
    "not-found": ("未找到对应的学习规则。", "error"),
    "private-pattern": ("保存失败：检测到疑似私人身份信息，不能写入学习规则。", "error"),
    "invalid": ("操作失败：请检查词条长度、模板内容或正则格式（正则须以 ^ 开头、$ 结尾且禁止 .*）。", "error"),
}
