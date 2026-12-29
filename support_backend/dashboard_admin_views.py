"""Dashboard admin views helpers."""

from __future__ import annotations

from .dashboard_page_support import (
    CLEAR_HISTORY_CONFIRM_PHRASE,
    _FEEDBACK_EXPORT_STATUS_LABELS,
    _LIBRARIAN_QUEUE_PAGE_KEYS,
    _TRASH_ICON_SVG,
    _UTC8,
    _VALID_LIBRARIAN_VIEWS,
)
from .db import (
    DEFAULT_FEEDBACK_EXPORT_LIMIT,
    normalize_inbox_filter,
)
from .dashboard_inbox import (
    PAGE_SIZE,
    format_utc8_short,
    normalize_page_size,
    render_inbox,
)
from .auth import (
    PERM_CLOSE_CASE,
    PERM_DRAFT_PRESET,
    PERM_REPLY_READER,
)
from .dashboard_scripts import _ADMIN_ALLOWLIST_SCRIPT
from .dashboard_librarian_script import _LIBRARIAN_TABS_SCRIPT
from .dashboard_shell import (
    _count,
    _librarian_reply_mode,
    _open_case_counts_from_analytics,
    _page_frame,
    _reply_mode,
    _staff_feedback_badge_count,
)
from .dashboard_request_utils import _parse_non_negative_notice_int
from .dashboard_controls import action_dialog
import csv
import io
from datetime import datetime
from .shared import (
    escape_html,
    render_notice_html,
)
from .dashboard_charts import render_admin_overview
from .dashboard_librarian import render_librarian_workbench

from typing import Any
from .auth import DashboardPrincipal
from collections.abc import (
    Mapping,
    Sequence,
)
from .policies import SiteBrandingConfig
from .db import SupportStore

def _compact_page_head(
    *,
    title: str,
    subtitle: str = "",
    tag: str = "",
    snapshot: str = "",
    extra_meta_html: str = "",
) -> str:
    sub_html = f'<span class="updated-at">{escape_html(subtitle)}</span>' if subtitle else ""
    tag_html = f'<span class="demo-tag">{escape_html(tag)}</span>' if tag else ""
    snap_html = f'<span class="updated-at">更新于 {escape_html(snapshot)}</span>' if snapshot else ""
    meta_inner = f"{tag_html}{snap_html}{extra_meta_html}"
    meta_html = f'<div class="page-meta">{meta_inner}</div>' if meta_inner else ""
    return (
        '<section class="page-head page-head--compact" aria-labelledby="page-title">'
        '<div class="page-title-group">'
        f'<h1 id="page-title" tabindex="-1">{escape_html(title)}</h1>'
        f"{sub_html}"
        "</div>"
        f"{meta_html}"
        "</section>"
    )

_ALLOWLIST_SOURCE_LABELS = {
    "keyword": "关键词入组",
    "admin": "管理员添加",
}

def _dynamic_allowlist_rows(entries: list[dict[str, object]]) -> str:
    rows: list[str] = []
    for entry in entries:
        account_id = str(entry.get("account_id", ""))
        reader_id = str(entry.get("reader_id", ""))
        raw_source = str(entry.get("source", ""))
        source = _ALLOWLIST_SOURCE_LABELS.get(raw_source, raw_source)
        updated_raw = str(entry.get("updated_at_utc", ""))
        updated_short = format_utc8_short(updated_raw)
        updated_html = (
            f'<time datetime="{escape_html(updated_raw)}" title="{escape_html(updated_raw)}">{escape_html(updated_short)}</time>'
            if updated_raw
            else ""
        )
        item_value = f"{account_id}\t{reader_id}"
        rows.append(
            "<tr>"
            '<td class="allowlist-cell-check"><input class="allowlist-check" type="checkbox" form="allowlist-batch-form" '
            f'name="item" value="{escape_html(item_value)}" aria-label="选择 {escape_html(reader_id)}"></td>'
            f'<td data-label="账户 ID"><code>{escape_html(account_id)}</code></td>'
            f'<td class="allowlist-reader" data-label="读者 OpenID"><code>{escape_html(reader_id)}</code></td>'
            f'<td data-label="来源">{escape_html(source)}</td>'
            f'<td data-label="最近更新">{updated_html}</td>'
            '<td class="allowlist-cell-action"><details class="trash-confirm">'
            f'<summary class="icon-btn icon-btn--danger" aria-label="移出 {escape_html(reader_id)}" title="移出">'
            f"{_TRASH_ICON_SVG}</summary>"
            '<form class="trash-confirm-popover" method="post" action="/dashboard/admin/allowlist/remove">'
            f'<input type="hidden" name="account_id" value="{escape_html(account_id)}">'
            f'<input type="hidden" name="reader_id" value="{escape_html(reader_id)}">'
            '<input type="hidden" name="confirm" value="yes">'
            '<span class="trash-confirm-label">确认移出？</span>'
            '<button class="button button--danger button--xs" type="submit">确认</button>'
            "</form></details></td></tr>"
        )
    return "".join(rows) or '<tr><td colspan="6">动态名单暂无条目。</td></tr>'

def _admin_allowlist_panel(store: SupportStore, pipeline: object, metrics: dict[str, object]) -> str:
    entries = store.list_allowlist(limit=200)
    dynamic_total = int(metrics.get("dynamic_allowlist_count", 0))
    static_total = len(store.active_static_readers(getattr(pipeline, "auto_reply_allowlist", frozenset())))
    batch_form = ""
    batch_controls = ""
    if entries:
        batch_form = (
            '<form id="allowlist-batch-form" method="post" action="/dashboard/admin/allowlist/remove-batch">'
            '<input type="hidden" name="confirm" value="yes">'
            "</form>"
        )
        batch_controls = (
            '<div class="allowlist-batch-actions">'
            '<details class="batch-confirm" id="batch-remove-details">'
            '<summary class="button button--danger-quiet">删除已选<span id="selected-count"></span></summary>'
            '<span class="trash-confirm-popover">'
            '<span class="trash-confirm-label">确认删除选中条目？</span>'
            '<button class="button button--danger button--xs" type="submit" form="allowlist-batch-form">确认删除</button>'
            "</span>"
            "</details>"
            "</div>"
        )
    table = (
        '<div class="table-wrap"><table class="data-table allowlist-table">'
        '<caption class="sr-only">动态自动回复允许名单</caption>'
        "<thead><tr>"
        '<th scope="col"><label class="allowlist-select-wrap">'
        '<input type="checkbox" id="allowlist-select-all" aria-label="全选动态条目">'
        '<span class="allowlist-select-label">全选</span></label></th>'
        '<th scope="col">账户 ID</th><th scope="col">读者 OpenID</th>'
        '<th scope="col">来源</th><th scope="col">最近更新</th><th scope="col">操作</th>'
        "</tr></thead>"
        f"<tbody>{_dynamic_allowlist_rows(entries)}</tbody></table></div>"
    )
    add = action_dialog(
        "allowlist-add", "添加读者",
        '<form class="allowlist-add-form" method="post" action="/dashboard/admin/allowlist/add">'
        '<label>账户 ID<input class="form-control" name="account_id" value="default" maxlength="255" required autocomplete="off"></label>'
        '<label>读者 OpenID<input class="form-control" name="reader_id" maxlength="255" required autocomplete="off"></label>'
        '<button class="button" type="submit">加入名单</button>'
        "</form>",
    )
    return (
        '<div class="dashboard-grid"><section class="panel panel--allowlist" aria-labelledby="allowlist-title">'
        '<div class="panel-head">'
        '<h2 id="allowlist-title">自动回复白名单</h2>'
        f'<span class="period-chip">动态 {_count(dynamic_total)} · 静态 {_count(static_total)}</span>'
        "</div>"
        f'{batch_form}<div class="allowlist-toolbar">'
        '<h3 class="subsection-title">动态名单条目</h3>'
        f"{add}{batch_controls}</div>{table}"
        "</section></div>"
    )

def _admin_history_maintenance_panel(store: SupportStore) -> str:
    pending_clear_epoch = store.history_clear_cleanup_epoch()
    cleanup_retry = (
        '<div class="history-clear-retry"><p role="status">历史已清空；旧图片或中继日志仍在隔离区，可安全重试清理。</p>'
        '<form method="post" action="/dashboard/admin/history/clear">'
        '<input type="hidden" name="cleanup_epoch" value="'
        f'{pending_clear_epoch}'
        '"><button class="button" type="submit">仅清理上次残留</button></form></div>'
        if pending_clear_epoch is not None else ""
    )
    counts = store.history_table_counts()
    inbound_n = counts.get("inbound_events", 0)
    cases_n = counts.get("staff_cases", 0)
    feedback_n = counts.get("feedback_records", 0)
    triage_n = counts.get("triage_runs", 0)
    phrase_escaped = escape_html(CLEAR_HISTORY_CONFIRM_PHRASE)
    backup = action_dialog(
        "history-backup", "备份历史数据",
        '<p class="panel-note">备份包含完整 SQLite 数据库、中继事件日志与计数清单（ZIP，仅管理员可下载）。</p>'
        '<form class="history-backup-form" method="post" action="/dashboard/admin/history/backup" '
        'data-download-submit="1" data-pending-immediate="1" '
        'data-pending-title="正在打包历史数据备份" '
        'data-pending-desc="正在在线热备份 SQLite 数据库与所选附件为 ZIP 压缩包，完成后将自动开始下载，请稍候…">'
        '<div class="history-backup-checks">'
        '<label class="confirm-label"><input type="checkbox" name="include_media" value="yes"> 同时打包读者咨询图片（不含馆员反馈附件，超出 64 MB 恢复上限的图片将略过）</label>'
        '<label class="confirm-label"><input type="checkbox" name="include_assets" value="yes"> 同时打包知识、规则与评测题库资产（0./1./9./模板/过滤/提示词/策略/评测题库）</label>'
        "</div>"
        '<button class="button" type="submit">下载历史备份</button>'
        "</form>",
    )
    restore = action_dialog(
        "history-restore-details", "从备份导入恢复",
        '<div class="history-restore-box">'
        '<p class="history-restore-title">导入历史数据备份（支持 ZIP 备份包或 SQLite 文件）</p>'
        '<p class="panel-note">上传历史备份 <code>.zip</code> 或单个 <code>.sqlite</code> 文件（上限 64 MB）。恢复会覆盖对话与分流历史，未包含的咨询图片将不再可用。只有包含中继日志的备份才会替换现有中继日志。账号、当前登录会话、运行日志与探活历史始终保留。未完成批次会自动归档，不会向读者重复发信。</p>'
        '<form class="history-restore-form" id="history-restore-form" method="post" '
        'action="/dashboard/admin/history/restore" enctype="multipart/form-data" '
        'data-pending-immediate="1" data-pending-title="正在导入并恢复历史备份" '
        'data-pending-desc="正在校验备份文件完整性并在单事务内恢复历史数据，期间请勿刷新或关闭页面…">'
        '<label class="history-file-field">选择备份文件（.zip / .sqlite）'
        '<input class="form-control" type="file" id="history-restore-file" name="backup_file" accept=".zip,.sqlite,.db" required>'
        "</label>"
        '<label class="confirm-label">'
        '<input type="checkbox" name="include_config" value="yes">'
        " 同时恢复自动回复白名单及退出记录、模板草稿、内置模板修改、自学习词库、公告和已读状态（不覆盖账号与当前登录会话）"
        "</label>"
        '<label class="confirm-label">'
        '<input type="checkbox" name="restore_assets" value="yes">'
        " 若备份含知识、规则或评测题库资产，同步还原并热重载"
        "</label>"
        '<label class="confirm-label">'
        '<input type="checkbox" id="history-restore-check" name="confirm" value="yes" required>'
        " 我确认使用所选备份文件覆盖当前历史记录"
        "</label>"
        '<div class="history-restore-actions">'
        '<button class="button" type="submit">导入并恢复备份</button>'
        "</div>"
        "</form>"
        "</div>"
    )
    clear = action_dialog(
        "history-clear-details", "清空历史记录",
        '<div class="history-clear-box">'
        '<p class="history-clear-title">不可逆危险操作：一键清空全部历史记录</p>'
        '<ul class="history-clear-scope">'
        "<li><strong>将永久删除</strong>：全部入站私信、合批队列、分诊审计与纠偏标注、馆员工单与回复对话、出站回复记录、读者意见反馈、澄清上下文、按日入站统计及中继事件日志。</li>"
        "<li><strong>将完整保留</strong>：账号与登录会话、自动回复白名单、标准模板与自学习词库、RAG 知识库文档、模型配置、运行日志与服务探活历史。</li>"
        "</ul>"
        '<p class="panel-note">操作不可恢复，建议先备份历史数据或导出意见反馈留档。</p>'
        '<form class="history-clear-form" id="history-clear-form" method="post" action="/dashboard/admin/history/clear" '
        'data-pending-immediate="1" data-pending-title="正在清空历史记录" '
        'data-pending-desc="正在永久清空业务对话与分流历史记录，请稍候…">'
        '<label class="confirm-label">'
        '<input type="checkbox" id="history-clear-check" name="confirm" value="yes" required>'
        " 我已了解并备份必要数据，确认立即清空上述全部历史记录"
        "</label>"
        '<div class="history-phrase-field">'
        '<label for="history-clear-phrase">请输入以下确认语句以解锁删除按钮：'
        f'<code class="history-confirm-phrase">{phrase_escaped}</code>'
        "</label>"
        f'<input class="form-control" id="history-clear-phrase" name="confirm_phrase" '
        f'data-expected="{phrase_escaped}" placeholder="请完整输入上方确认语句" '
        'required autocomplete="off" spellcheck="false">'
        "</div>"
        '<div class="history-clear-submit-row">'
        '<button class="button button--danger" id="history-clear-submit" type="submit" disabled>永久清空全部历史记录</button>'
        '<span class="history-clear-hint" id="history-clear-hint" aria-live="polite">请先勾选确认项并完整输入确认语句</span>'
        "</div>"
        "</form></div>", danger=True,
    )
    return (
        '<div class="dashboard-grid">'
        '<section id="history-maintenance" class="panel panel--span-12 history-maint-panel" '
        'aria-labelledby="history-maintenance-title">'
        '<div class="panel-head">'
        '<h2 id="history-maintenance-title">历史数据维护</h2>'
        f'<span class="period-chip">消息 {_count(inbound_n)} · 工单 {_count(cases_n)} · 反馈 {_count(feedback_n)} · 分诊 {_count(triage_n)}</span>'
        '</div><div class="history-maint-actions">'
        f'{backup}{restore}'
        '<a class="button button--quiet" href="/dashboard/feedback/export?format=md" download>导出意见反馈 (.md)</a>'
        '<a class="button button--quiet" href="/dashboard/feedback/export?format=csv" download>导出反馈表格 (.csv)</a>'
        f"{cleanup_retry}{clear}</div></section></div>"
    )

def _sanitize_csv_cell(value: str) -> str:
    if value and value[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value

def _format_feedback_export(
    items: Sequence[Mapping[str, Any]],
    *,
    fmt: str,
    now_epoch: float,
    operator: str,
    truncated: bool,
) -> tuple[bytes, str]:
    exported_utc8 = datetime.fromtimestamp(float(now_epoch), tz=_UTC8).strftime("%Y-%m-%d %H:%M:%S")
    if fmt == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\r\n")
        writer.writerow(["反馈编号", "提交时间(UTC+8)", "状态", "反馈内容", "馆员备注"])
        for item in items:
            raw_status = str(item.get("status") or "recorded").strip().lower()
            status_label = _FEEDBACK_EXPORT_STATUS_LABELS.get(raw_status, raw_status or "已记录")
            writer.writerow(
                [
                    str(item.get("feedback_id", "")),
                    str(item.get("created_at_utc8", "")),
                    status_label,
                    _sanitize_csv_cell(str(item.get("content", ""))),
                    _sanitize_csv_cell(str(item.get("staff_note", ""))),
                ]
            )
        return ("\ufeff" + buf.getvalue()).encode("utf-8"), "text/csv; charset=utf-8"

    lines = [
        "# 图书馆智能客服 · 读者意见反馈文档",
        "",
        f"- **导出时间**：{exported_utc8} (UTC+8)",
        f"- **导出人**：{operator or 'staff'}",
        f"- **反馈条数**：{len(items)} 条",
        "- **隐私说明**：只省略单独存储的读者标识和账号标识。"
        "反馈正文和馆员备注可能含个人信息，分享前请人工核对。",
    ]
    if truncated:
        lines.append(
            f"- **导出已截断**：超出每次 {DEFAULT_FEEDBACK_EXPORT_LIMIT} 条上限，"
            f"仅导出最新 {len(items)} 条，更早的记录未导出。"
        )
    lines.append("")
    if not items:
        lines.append("当前暂无读者意见反馈记录。")
        lines.append("")
    else:
        for idx, item in enumerate(items, start=1):
            fid = item.get("feedback_id", "")
            ts = str(item.get("created_at_utc8") or "").strip() or "未知时间"
            raw_status = str(item.get("status") or "recorded").strip().lower()
            status_label = _FEEDBACK_EXPORT_STATUS_LABELS.get(raw_status, raw_status or "已记录")
            content = str(item.get("content") or "").strip() or "（空内容）"
            staff_note = str(item.get("staff_note") or "").strip()
            lines.append(f"## {idx}. 反馈 #{fid}（{ts} · {status_label}）")
            lines.append("")
            for content_line in content.splitlines() or ["（空内容）"]:
                lines.append(f"> {content_line}")
            lines.append("")
            if staff_note:
                lines.append(f"- **馆员备注**：{staff_note}")
                lines.append("")
    return "\n".join(lines).encode("utf-8"), "text/markdown; charset=utf-8"

_ADMIN_RESULT_NOTICES = {
    "added": "已加入动态名单。",
    "existing": "条目已存在，已更新来源。",
    "removed": "已移出动态名单。",
    "batch-removed": "已批量移出选中的动态名单条目。",
    "triage-saved": "分诊纠偏标注已保存（可用于后续离线评测与路由调优）。",
    "triage-to-feedback": "已转入「意见反馈看板」并同步保存纠偏标注。",
    "triage-already-feedback": "该记录已关联反馈看板，已同步更新纠偏标注。",
    "triage-to-staff": "已补建人工待办工单并同步保存纠偏标注。",
    "triage-already-staff": "该记录已关联人工工单，已同步更新纠偏标注。",
    "triage-rule-learned": "已通过安全护栏并激活为快捷触发词（立即热生效），同时已保存纠偏标注。",
    "triage-rule-conflict": "沉淀失败：该触发词已指向其他模板或路由。",
    "triage-learn-blocked": "未通过安全护栏，无法沉淀为快捷触发词。",
    "not-found": "没有找到该记录。",
    "invalid": "操作未执行，请先勾选条目或检查输入。",
    "history-clear-invalid": "清空未执行：请勾选二次确认并完整输入指定的确认语句。",
    "history-clear-failed": "清空历史记录前置操作失败，请检查运行日志后重试。",
    "history-clear-stale": "清理重试已过期，没有删除任何新历史或媒体。",
    "history-restore-invalid": "导入未执行：请选择备份文件并勾选确认覆盖项。",
    "history-restore-too-large": "导入失败：备份文件或回滚所需的在线数据超出上限（上传上限 64 MB，数据库上限 256 MB）。",
    "history-restore-corrupt": "导入失败：备份文件格式无效、损坏或数据结构不兼容，现有数据未受影响。",
    "history-restore-failed": "导入备份时发生异常，现有数据已回滚保留，请检查运行日志。",
    "history-restore-media-pending": "数据库恢复已完成，但部分图片仍在内部暂存。已发布图片可用，暂存图片仍可读取，并会在下次启动重试。",
}

_ADMIN_ERROR_RESULTS = frozenset(
    {
        "invalid",
        "not-found",
        "triage-rule-conflict",
        "triage-learn-blocked",
        "history-clear-invalid",
        "history-clear-failed",
        "history-clear-stale",
        "history-restore-invalid",
        "history-restore-too-large",
        "history-restore-corrupt",
        "history-restore-failed",
    }
)

_LEARN_BLOCK_REASON_MESSAGES = {
    "too_long": "超过 18 字长句不适合沉淀为精确触发词，请先保存纠偏标注并在「评测工作台」转为评测用例。",
    "too_short": "触发词过短（至少 2 个字符），容易误杀正常消息。",
    "multiline_text": "触发词不支持多行文本。",
    "contains_url": "含链接文本不允许沉淀为快捷触发词。",
    "contains_book_title": "含书名号《》的个案提问不允许沉淀为快捷触发词。",
    "contains_email": "含邮箱的隐私文本不允许沉淀为快捷触发词。",
    "contains_long_digits": "含连续数字（疑似学号/手机号）的文本不允许沉淀为快捷触发词。",
    "personal_or_case_specific": "含个人/个案措辞的文本不允许沉淀为快捷触发词。",
    "safety_keyword_blocked": "含安全/急救关键词，受安全护栏拦截。",
    "incident_or_error_blocked": "含报错或投诉词，不允许沉淀为非抱怨类的快捷触发词。",
    "conflicts_gray_enroll": "与灰度入组口令冲突。",
    "already_in_static_greetings": "该短语已在内置问候词表中，无需重复沉淀。",
    "already_in_static_invalids": "该短语已在内置噪音/致谢词表中，无需重复沉淀。",
    "already_in_preset_aliases": "该短语已在目标 1.* 模板别名中，无需重复沉淀。",
    "conflicts_existing_preset_alias": "该短语已被其他 1.* 模板别名占用。",
}

def _admin_notice_from_params(result: str, query_params: Mapping[str, str] | None = None) -> tuple[str, str]:
    clean = str(result or "").strip()
    if clean == "history-clear-cleanup-pending":
        return (
            "历史已清空，但旧媒体或中继日志仍在隔离区；请使用管理员面板的专用按钮，仅重试旧文件清理。",
            "warn",
        )
    if clean == "history-clear-cleanup-done":
        return "已安全清理上次清空残留；期间新增消息和媒体保持不变。", "success"
    if clean == "history-cleared":
        deleted = _parse_non_negative_notice_int(query_params.get("deleted") if query_params else None, default=0)
        relay_n = _parse_non_negative_notice_int(query_params.get("relay") if query_params else None, default=0)
        relay_part = f"、中继日志 {relay_n:,} 条" if relay_n > 0 else ""
        return (
            f"已永久清空全部对话与分流历史记录（删除数据库记录 {deleted:,} 条{relay_part}）；账号、白名单、模板与词库、RAG 及模型配置均已保留。",
            "info",
        )
    if clean == "history-restore-media-pending":
        restored = _parse_non_negative_notice_int(query_params.get("restored") if query_params else None, default=0)
        media_n = _parse_non_negative_notice_int(query_params.get("media") if query_params else None, default=0)
        pending_n = _parse_non_negative_notice_int(query_params.get("media_pending") if query_params else None, default=0)
        return (
            f"数据库恢复已完成（恢复 {restored:,} 行）；本地图片已发布 {media_n:,} 张，仍有 {pending_n:,} 张在内部暂存且可读取，下次启动会重试。",
            "warn",
        )
    if clean == "history-restored":
        restored = _parse_non_negative_notice_int(query_params.get("restored") if query_params else None, default=0)
        relay_n = _parse_non_negative_notice_int(query_params.get("relay") if query_params else None, default=0)
        media_n = _parse_non_negative_notice_int(query_params.get("media") if query_params else None, default=0)
        assets_n = _parse_non_negative_notice_int(query_params.get("assets") if query_params else None, default=0)
        relay_part = f"、中继日志 {relay_n:,} 条" if relay_n > 0 else ""
        media_part = f"、本地图片 {media_n:,} 张" if media_n > 0 else ""
        assets_part = f"、Markdown 资产 {assets_n:,} 个" if assets_n > 0 else ""
        return (
            f"已从备份成功导入历史数据（恢复数据库记录 {restored:,} 条{relay_part}{media_part}{assets_part}），账号与当前登录会话保持不变。",
            "info",
        )
    if clean == "triage-learn-blocked":
        reason_code = str(query_params.get("reason") if query_params else "").strip()
        detail = _LEARN_BLOCK_REASON_MESSAGES.get(reason_code, "")
        if detail:
            return f"未通过安全护栏：{detail}", "error"
    text = _ADMIN_RESULT_NOTICES.get(clean, "")
    if not text:
        return "", "info"
    return text, ("error" if clean in _ADMIN_ERROR_RESULTS else "info")

_VALID_TRIAGE_FEEDBACK_ROUTES = frozenset(
    {
        "tier1_preset",
        "tier2_rag",
        "staff_action",
        "feedback",
        "vague_complaint",
        "greeting",
        "unknown",
        "corpus_gap",
        "false_alarm",
        "ok",
    }
)

_USER_RESULT_NOTICES: dict[str, tuple[str, str]] = {
    "created": ("馆员账号已创建。", "info"),
    "updated": ("账号权限与状态已保存。", "info"),
    "deleted": ("账号已删除，历史记录保留，用户名不可重用。", "info"),
    "pw-updated": ("密码已重置，旧会话已全部失效。", "info"),
    "not-found": ("未找到该账号。", "error"),
    "invalid": ("操作未执行，请检查用户名（2–32位字母数字下划线）和密码（至少 6 位）。", "error"),
    "duplicate": ("该用户名已存在。", "error"),
    "invalid-name": ("请填写馆员姓名，最多 64 个字符。", "error"),
    "sso-invalid": ("汕大账号格式有误或已绑定其他账号。请核对账号，不要填写邮箱后缀。", "error"),
    "reserved": ("admin 与 librarian 为系统保留内置账号名，请使用其他用户名。", "error"),
    "self-protected": ("不能删除、停用当前登录的管理员账号或取消自身的管理员角色。", "error"),
    "last-admin": ("未配置环境变量管理员密码时，不能删除、停用或降级最后一个启用的管理员账号。", "error"),
}

_ACCOUNT_PASSWORD_NOTICES: dict[str, tuple[str, str]] = {
    "wrong-current": ("当前密码不正确，请重新输入。", "error"),
    "mismatch": ("两次输入的新密码不一致，请核对后重试。", "error"),
    "same": ("新密码不能与当前密码相同。", "error"),
    "invalid": ("新密码格式无效，请填写至少 6 位、不能全为空格且长度适中的密码。", "error"),
    "env-managed": ("当前为系统内置账号，无法在网页端直接修改密码，请联系管理员处理。", "error"),
    "rate-limited": ("当前密码校验失败次数过多，请 5 分钟后再试。", "error"),
    "not-found": ("未找到当前账号或该账号已被停用。", "error"),
}

_LIBRARIAN_RESULT_NOTICES: dict[str, tuple[str, str]] = {
    "closed": ("工单已标记结案。", "info"),
    "ignored": ("工单已忽略，已移出待办队列（可在「全部工单」中查看或恢复）。", "info"),
    "restored": ("工单已恢复为待跟进状态。", "info"),
    "transferred": ("工单已转派，原处理状态保持不变。", "info"),
    "inbox-ignored": ("私信已标记忽略（无需回复）。", "info"),
    "ignore-stale": ("未忽略。工单或留言已更新，请查看最新消息后重新确认。", "error"),
    "restore-stale": ("未撤销忽略。请核对最新工单状态后再操作。", "error"),
    "inbox-restored": ("已撤销忽略。", "info"),
    "inbox-to-feedback": ("已转入「意见反馈看板」。", "info"),
    "inbox-to-feedback-sent": ("已转入「意见反馈看板」并向读者补发反馈回执。", "info"),
    "inbox-already-feedback": ("该条私信已登记在「意见反馈看板」中。", "info"),
    "inbox-feedback-receipt-failed": ("已转入「意见反馈看板」，但补发回执失败（可能已超 48 小时或 5 条回复上限）。", "error"),
    "inbox-to-staff": ("已为该条私信创建人工待办工单。", "info"),
    "inbox-already-staff": ("该条私信已关联人工工单（若原工单已忽略则已恢复）。", "info"),
    "replied": ("微信回复已发送。", "info"),
    "replied-campus-pending": ("微信回复已发送，工单仍待校区确认。", "info"),
    "reply-stale": ("回复未发送。请刷新页面，核对读者的最新留言后再发送。", "error"),
    "reply-sent-followup": ("微信回复已发送；读者有新消息，工单仍待跟进。", "info"),
    "reply-sent-closed": ("微信回复已发送，工单仍为「已结案」。", "info"),
    "shadow-sent": ("已将智能客服的参考回复通过微信发送给读者。", "info"),
    "shadow-already-sent": ("该条参考回复已发送给读者，无需重复发送。", "info"),
    "shadow-stale": ("这条参考回复已过时，请查看会话后再回复。", "error"),
    "draft-created": ("已生成常用模板草稿，请前往「模板与词库」查看审核。", "info"),
    "quota-blocked": ("已超过微信 48 小时回复时限或已达 5 条回复上限，无法在此直接发送，请前往微信公众号后台回复。", "error"),
    "quota-insufficient": ("本次回复所需条数超过当前剩余回复额度，请减少图片数量或分开发送。", "error"),
    "too-many-images": ("单次最多同时发送 5 张图片，请减少图片数量后重试。", "error"),
    "image-invalid": ("图片格式不支持，请上传 PNG、JPG 或 GIF 图片。", "error"),
    "image-too-large": ("图片文件超过 10MB 上限，请压缩后再试。", "error"),
    "partial-sent": ("部分回复已发送给读者，其余图片发送失败，请稍后单独补发。", "error"),
    "send-failed": ("微信消息发送失败（工单状态未变更），请稍后重试或前往微信公众号后台回复。", "error"),
    "send-unknown": ("发送结果未确认，请核对微信记录和工单，避免重复发送。", "error"),
    "not-found": ("未找到对应工单或私信，或状态已变更。", "error"),
    "invalid": ("操作未执行，请检查回复内容（单条最多约 600 字且不能为空）或确认已勾选。", "error"),
}

_LIBRARIAN_REPLY_JSON_STATUS_MAP: dict[str, int] = {
    "replied": 200,
    "replied-campus-pending": 200,
    "reply-stale": 409,
    "reply-sent-followup": 200,
    "reply-sent-closed": 200,
    "invalid": 400,
    "image-invalid": 400,
    "too-many-images": 400,
    "not-found": 404,
    "quota-blocked": 409,
    "quota-insufficient": 409,
    "image-too-large": 413,
    "send-failed": 502,
    "send-unknown": 502,
    "partial-sent": 502,
}

_PRESET_RESULT_NOTICES: dict[str, tuple[str, str]] = {
    "saved": ("模板草稿已保存（修改后需重新通过 AI 终审方可发布）。", "info"),
    "published": ("已通过校验与智能复核！常用模板已保存并立即生效。", "info"),
    "ai-rejected": ("发布被驳回：未通过双审校验，请根据审核意见修改正文或补充「修改补充说明」后重试。", "error"),
    "rejected": ("已将该模板草稿标记为驳回。", "info"),
    "conflict": ("草稿已被修改或处理，本次操作已中止。请刷新页面核对最新内容后重试。", "error"),
    "not-found": ("未找到该模板草稿。", "error"),
    "invalid": ("草稿字段格式无效，请检查后重试。", "error"),
    "no-dir": ("系统未启用在线模板保存功能，请联系管理员检查配置。", "error"),
    "write-error": ("保存模板失败，请联系管理员检查服务器存储状态后重试。", "error"),
}

def _admin_dashboard(
    pipeline: object,
    store: SupportStore,
    *,
    principal: DashboardPrincipal,
    result: str = "",
    query_params: Mapping[str, str] | None = None,
    theme: str = "system",
    current_path: str = "/dashboard/admin",
    site_branding: SiteBrandingConfig | None = None,
    learned_targets: Sequence[tuple[str, str]] = (),
) -> str:
    metrics = store.overview_metrics()
    analytics = store.dashboard_admin_analytics(include_triage_content=True)
    notice, notice_kind = _admin_notice_from_params(result, query_params)
    date_range = str(analytics.get("date_range_label") or "近 7 日")
    snapshot = str(analytics.get("snapshot_at_utc8") or "")
    head_actions = '<a class="button button--xs button--danger-quiet" href="#history-maintenance">备份与清空历史</a>'
    main = (
        _compact_page_head(
            title="服务总览",
            subtitle=f"近 7 日 {date_range}",
            snapshot=snapshot,
            extra_meta_html=head_actions,
        )
        + render_notice_html(notice, notice_kind)
        + render_admin_overview(
            analytics,
            reply_mode_text=_reply_mode(pipeline),
            learned_targets=learned_targets,
        )
        + _admin_allowlist_panel(store, pipeline, metrics)
        + _admin_history_maintenance_panel(store)
    )
    return _page_frame(
        principal=principal,
        active="admin",
        main=f'<div class="service-overview">{main}</div>',
        footer="管理员工作视图",
        script=_ADMIN_ALLOWLIST_SCRIPT,
        theme=theme,
        current_path=current_path,
        open_case_counts=_open_case_counts_from_analytics(analytics.get("open_cases"), store),
        staff_feedback_badge_count=_staff_feedback_badge_count(principal, store),
        site_branding=site_branding,
    )

def _librarian_dashboard(
    pipeline: object,
    store: SupportStore,
    *,
    principal: DashboardPrincipal,
    before: int | None = None,
    page_size: int = PAGE_SIZE,
    cases_page: int = 1,
    emergency_page: int = 1,
    closed_page: int = 1,
    explicit_queue_pages: frozenset[str] = frozenset(),
    focus_case: int | None = None,
    inbox_page: int = 1,
    inbox_through_seq: int | None = None,
    active_view: str = "all",
    show_closed: bool = False,
    hide_auto_replied: bool = False,
    inbox_filter: str | None = None,
    result: str = "",
    theme: str = "system",
    current_path: str = "/dashboard/librarian",
    announcement_status: Mapping[str, int] | None = None,
    auto_open_announcements: bool = False,
    site_branding: SiteBrandingConfig | None = None,
    quick_templates: Sequence[tuple[str, str]] = (),
) -> str:
    view = active_view if active_view in _VALID_LIBRARIAN_VIEWS else "all"
    resolved_filter = normalize_inbox_filter(inbox_filter, hide_auto_replied=hide_auto_replied)
    safe_page_size = normalize_page_size(page_size)
    can_reply = principal.has_permission(PERM_REPLY_READER)
    can_close = principal.has_permission(PERM_CLOSE_CASE)
    can_draft = principal.has_permission(PERM_DRAFT_PRESET)
    department = None if principal.is_admin else (principal.department or "")
    queue_pages = {
        "cases_page": cases_page, "emergency_page": emergency_page, "closed_page": closed_page,
    }
    if focus_case is not None and view in ("all", "cases"):
        position = store.get_librarian_case_queue_position(
            focus_case, department=department, page_size=safe_page_size,
        )
        if position is not None:
            key = f'{position["queue"]}_page'
            if key not in explicit_queue_pages:
                queue_pages[key] = int(position["page"])
            if key == "closed_page":
                show_closed = True
    analytics = store.dashboard_librarian_analytics(
        include_closed=show_closed, department=department, page_size=safe_page_size, **queue_pages,
    )
    queue_pages = {key: analytics[key] for key in _LIBRARIAN_QUEUE_PAGE_KEYS}
    if before is None and inbox_through_seq is None and view in ("all", "inbox"):
        inbox_through_seq = store.max_librarian_inbox_seq()
    inbox_total = store.count_librarian_inbox(
        group_sessions=True,
        inbox_filter=resolved_filter, through_seq=inbox_through_seq if before is None else None,
    )
    analytics["inbox_count"] = inbox_total
    inbox_html = (
        render_inbox(
            store,
            before=before,
            page=inbox_page,
            through_seq=inbox_through_seq,
            page_size=safe_page_size,
            **queue_pages,
            can_reply=can_reply,
            can_ignore=can_close,
            active_view=view,
            show_closed=show_closed,
            inbox_filter=resolved_filter,
            total_count=inbox_total,
            department=department,
        )
        if view in ("all", "inbox")
        else ""
    )
    notice, notice_kind = _LIBRARIAN_RESULT_NOTICES.get(result, ("", "info"))
    if result == "draft-created" and department not in (None, "circulation"):
        notice = "已生成常用模板草稿，供流通部或管理员审核。"
    snapshot = str(analytics.get("snapshot_at_utc8") or "")

    workbench = render_librarian_workbench(
        analytics,
        inbox_html=inbox_html,
        active_view=view,
        show_closed=show_closed,
        inbox_filter=resolved_filter,
        page_size=safe_page_size,
        **queue_pages,
        inbox_page=inbox_page,
        can_reply=can_reply,
        can_close=can_close,
        can_draft_preset=can_draft,
        department=department,
        notice=notice,
        notice_kind=notice_kind,
    )
    main = (
        _compact_page_head(
            title="待办咨询",
            subtitle=_librarian_reply_mode(pipeline),
            snapshot=snapshot,
        )
        + workbench
    )
    if can_reply and quick_templates:
        options = "".join(
            f'<option value="{escape_html(body)}">{escape_html(label)}</option>'
            for label, body in quick_templates
        )
        main += (
            '<template id="reply-templates"><div class="inbox-template-bar">'
            '<select class="form-control" data-template-select="1" aria-label="常用模板">'
            f'<option value="">选择常用模板填入…</option>{options}</select>'
            '<button class="button button--quiet button--xs" type="button" data-fill-template="1" disabled>填入回复框</button>'
            '</div></template>'
        )
    return _page_frame(
        principal=principal,
        active="librarian",
        main=main,
        footer="馆员工作视图",
        script=_LIBRARIAN_TABS_SCRIPT,
        theme=theme,
        current_path=current_path,
        open_case_counts=_open_case_counts_from_analytics(analytics.get("open_counts"), store),
        staff_feedback_badge_count=_staff_feedback_badge_count(principal, store),
        announcement_status=announcement_status,
        auto_open_announcements=auto_open_announcements,
        site_branding=site_branding,
    )
