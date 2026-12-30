"""Private, page-local Q&A for the librarian workbench."""

import base64
import hashlib

from frontend.assets import load_script, load_style

from .dashboard_controls import action_dialog


CHAT_DIALOG = action_dialog(
    "staff-chat", "问智能客服",
    '<p class="chat-note">仅供馆员试问，不会发给读者或生成工单。请勿输入个人信息。</p>'
    '<div class="chat-log" role="log" aria-label="问答记录" tabindex="0">'
    '<div class="chat-examples">'
    '<p>可以这样问</p>'
    '<button class="button button--quiet" type="button">图书馆几点开门？</button>'
    '<button class="button button--quiet" type="button">书快到期了怎么续借？</button>'
    '</div></div>'
    '<form action="/dashboard/librarian/chat" method="post">'
    '<textarea class="form-control" name="question" rows="2" maxlength="1000" required autofocus '
    'aria-label="向智能客服提问" placeholder="输入问题，可继续追问"></textarea>'
    '<div class="chat-actions"><span role="status"></span>'
    '<button class="button" type="submit" disabled>发送</button></div></form>',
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
