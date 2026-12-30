"""Feedback CSV and Markdown downloads."""

import csv
import io
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from .dashboard_page_support import _FEEDBACK_EXPORT_STATUS_LABELS, _UTC8
from .db import DEFAULT_FEEDBACK_EXPORT_LIMIT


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
