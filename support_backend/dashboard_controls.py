"""Shared disclosure rows and native dialogs for dashboard pages."""

from .shared import escape_html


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


ACTION_DIALOG_SCRIPT = """(function(){
    function openDialog(dialog) {
        if (!dialog || dialog.open) return;
        for (let parent = dialog.closest('details'); parent; parent = parent.parentElement.closest('details')) {
            parent.open = true;
        }
        dialog.showModal();
        dialog.scrollTop = 0;
    }
    document.addEventListener('click', function(event) {
        if (event.defaultPrevented || !event.target.closest) return;
        const trigger = event.target.closest('button[data-action-open]');
        if (trigger) openDialog(document.getElementById(trigger.getAttribute('aria-controls')));
        const close = event.target.closest('button[data-action-close]');
        if (close) close.closest('dialog').close();
    });
    function openRequested() {
        const dialog = document.querySelector('dialog.action-dialog[data-auto-open]');
        if (!dialog) return;
        dialog.removeAttribute('data-auto-open');
        openDialog(dialog);
    }
    function revealTarget() {
        const hash = window.location && window.location.hash;
        if (!hash) return;
        const item = document.getElementById(hash.slice(1));
        if (item && item.matches('details.compact-item')) item.open = true;
    }
    window.addEventListener('hashchange', revealTarget);
    window.addEventListener('dashboard:content-swapped', revealTarget);
    window.addEventListener('dashboard:content-swapped', openRequested);
    revealTarget();
    openRequested();
})();"""
