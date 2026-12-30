"""Private, page-local Q&A for the librarian workbench."""

import base64
import hashlib

from frontend.assets import load_script, load_style, load_template
from .dashboard_controls import action_dialog


CHAT_DIALOG = action_dialog(
    "staff-chat", "问智能客服",
    load_template("chat.html"),
    title="智能客服",
    icon_svg=(
        '<svg width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
        'stroke-width="1.8" stroke-linejoin="round" stroke-linecap="round" aria-hidden="true">'
        '<path d="M21 11.5a9 8.5 0 0 1-9 8.5 10 10 0 0 1-4-.9L3 21l1.4-5A8 8 0 0 1 3 11.5a9 8.5 0 0 1 18 0Z"/>'
        '<path d="M8 11.5h.1m3.9 0h.1m3.9 0h.1" stroke-width="2.5"/></svg>'
    ),
    header_controls=(
        '<button class="button button--quiet" type="button" data-chat-reset disabled>新对话</button>'
        '<button class="button button--quiet" type="button" data-action-close>关闭</button>'
    ),
)

CHAT_CSS = load_style("chat.css")

CHAT_SCRIPT = load_script("chat.js")
CHAT_SCRIPT_SHA256 = base64.b64encode(hashlib.sha256(CHAT_SCRIPT.encode()).digest()).decode("ascii")
