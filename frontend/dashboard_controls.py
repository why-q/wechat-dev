"""Shared disclosure rows and native dialogs for dashboard pages."""

from frontend.assets import load_script

import json
from collections.abc import Sequence

from support_backend.shared import escape_html


def compact_item(summary: str, body: str, *, key: str = "", opened: bool = False) -> str:
    """Render trusted summary and body markup. Keep interactive controls in the body."""
    anchor = f' id="{escape_html(key)}"' if key else ""
    return (
        f'<details class="compact-item"{anchor}{" open" if opened else ""}>'
        f'<summary><span>{summary}</span></summary>'
        f'<div class="compact-body">{body}</div></details>'
    )


def action_dialog(
    key: str, label: str, body: str, *, title: str | None = None, opened: bool = False,
    danger: bool = False, icon_svg: str = "", header_controls: str = "",
) -> str:
    """Render a named button and its dialog. Body, icon_svg and header_controls are trusted markup."""
    if not header_controls:
        header_controls = '<button type="button" class="button button--quiet" data-action-close>关闭</button>'
    name = escape_html(label)
    attrs = f'aria-label="{name}" title="{name}" ' if icon_svg else ""
    key = escape_html(key)
    style = "button--danger-quiet" if danger else "button--quiet"
    return (
        f'<button type="button" class="button {style}" data-action-open '
        f'{attrs}aria-haspopup="dialog" aria-controls="{key}">{icon_svg or name}</button>'
        f'<dialog class="action-dialog" id="{key}" aria-labelledby="{key}-title"'
        f'{" data-auto-open" if opened else ""}>'
        '<div class="action-dialog-head">'
        f'<h2 id="{key}-title">{escape_html(title or label)}</h2>'
        f'{header_controls}'
        f'</div>{body}</dialog>'
    )


ACTION_DIALOG_SCRIPT = load_script("action-dialog.js")


_NOTICE_CLASS_BY_KIND: dict[str, tuple[str, str]] = {
    "error": ("form-notice form-notice--error", "alert"),
    "warn": ("form-notice form-notice--warn", "status"),
    "warning": ("form-notice form-notice--warn", "status"),
    "info": ("form-notice", "status"),
    "success": ("form-notice", "status"),
}


def render_notice_html(
    notice: str,
    notice_kind: str = "info",
    *,
    title: str = "",
    details: Sequence[str] = (),
) -> str:
    """Render a server-side dashboard notice banner paragraph with consistent tone and ARIA role."""
    clean = str(notice or "").strip()
    if not clean:
        return ""
    kind = str(notice_kind or "info").strip().lower()
    css_class, role = _NOTICE_CLASS_BY_KIND.get(kind, ("form-notice", "status"))
    attrs = [f'class="{css_class}"', f'role="{role}"']
    clean_title = str(title or "").strip()
    if clean_title:
        attrs.append(f'data-feedback-title="{escape_html(clean_title)}"')
    clean_details = [str(item).strip() for item in details if str(item or "").strip()]
    if clean_details:
        attrs.append(
            f'data-feedback-details="{escape_html(json.dumps(clean_details, ensure_ascii=False))}"'
        )
    return f'<p {" ".join(attrs)}>{escape_html(clean)}</p>'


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
