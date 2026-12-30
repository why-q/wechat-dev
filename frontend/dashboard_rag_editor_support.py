from __future__ import annotations

from urllib.parse import quote
from .dashboard_controls import render_notice_html
from support_backend.dashboard_rag_inventory import (
    _esc,
)

def _render_markdown_edit_conflict(
    asset_id: str, tab: str, editor: str, *, id_field: str = "filename"
) -> tuple[str, str]:
    notice = render_notice_html(
        "保存冲突。文档已更新、移除，或此页面缺少版本。请打开最新版本，合并本页修改后再保存。",
        "error",
    )
    href = f"/dashboard/admin/rag/{editor}/edit?{id_field}={quote(asset_id, safe='')}&tab={tab}"
    reopen = (
        f'<a class="button button--primary" href="{_esc(href)}" target="_blank" rel="noopener">'
        '在新标签页打开最新版本</a>'
    )
    return notice, reopen
def _render_asset_save_error() -> str:
    return render_notice_html("无法确认保存结果。草稿已保留，请先打开最新版本核对保存状态。", "error")
