"""Private, page-local Q&A for the librarian workbench."""

import base64
import hashlib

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

CHAT_CSS = """
button[aria-controls="staff-chat"] {
    position: fixed; z-index: 20;
    right: max(18px, env(safe-area-inset-right)); bottom: calc(18px + env(safe-area-inset-bottom));
    width: 52px; height: 52px; padding: 0; border-radius: 50%; border: none;
    background: var(--btn-primary-bg); color: white; box-shadow: var(--shadow-md);
}
@media (hover: hover) {
    button[aria-controls="staff-chat"]:hover:not(:disabled) { background: var(--btn-primary-hover); color: white; }
}
button[aria-controls="staff-chat"]:focus-visible { outline: 3px solid var(--ink); outline-offset: 3px; }
.notif-toast-stack { bottom: calc(82px + env(safe-area-inset-bottom)); }
.workspace { padding-bottom: calc(80px + env(safe-area-inset-bottom)); }
#staff-chat[open] { display: flex; flex-direction: column; max-height: 90dvh; }
#staff-chat .action-dialog-head { margin-bottom: 8px; }
#staff-chat h2 { margin-right: auto; }
.chat-note, .chat-actions, .chat-examples { color: var(--muted); font-size: 13px; }
.chat-note { margin: 0; }
.chat-log { height: min(40dvh, 380px); min-height: 96px; overflow: auto; overscroll-behavior: contain;
    padding: 16px 4px; margin: 0 -4px; overflow-wrap: anywhere; font-size: 15px; line-height: 1.7; }
.chat-examples { text-align: center; margin-top: min(7dvh, 60px); }
.chat-examples p { margin: 0 0 8px; }
.chat-examples button { margin: 4px; }
.chat-log > p { white-space: pre-wrap; margin: 0 0 16px; }
.chat-log > p:last-child { margin-bottom: 0; }
.chat-log strong { display: block; font-size: 13px; color: var(--green); margin-bottom: 4px; }
.chat-log .chat-question { margin-left: auto; width: fit-content; max-width: 90%; background: var(--green-soft);
    color: var(--green-ink); padding: 8px 12px; border-radius: var(--radius-medium); }
#staff-chat textarea { display: block; font-size: 16px; max-height: 25dvh; }
.chat-actions { display: flex; justify-content: space-between; align-items: center; gap: 12px; margin-top: 10px; }
.chat-actions [role=status]:empty::before { content: 'Enter 发送，Shift + Enter 换行'; }
.chat-actions .chat-error { color: var(--rust); }
.chat-actions button { min-width: 80px; min-height: 38px; }
@media (pointer: coarse) {
    .chat-actions [role=status]:empty::before { content: ''; }
    #staff-chat .button { min-height: 42px; }
}
"""

CHAT_SCRIPT = """(function () {
    const dialog = document.getElementById('staff-chat');
    const form = dialog.querySelector('form');
    const input = form.elements.question;
    const send = form.querySelector('button');
    const status = form.querySelector('[role=status]');
    const reset = dialog.querySelector('[data-chat-reset]');
    const log = dialog.querySelector('.chat-log');
    const examples = log.firstElementChild;
    const history = [];

    // Soft navigation replaces the page metadata, including the freshly rendered dialog.
    window.addEventListener('dashboard:content-swapped', () => {
        const next = document.getElementById('staff-chat');
        if (next && next !== dialog) next.replaceWith(dialog);
    });
    function update() {
        send.disabled = input.readOnly || !input.value.trim();
        reset.disabled = input.readOnly || (!history.length && !input.value);
    }
    input.addEventListener('input', update);
    input.addEventListener('keydown', event => {
        if (event.key !== 'Enter' || event.shiftKey || event.isComposing || event.keyCode === 229 ||
            matchMedia('(pointer: coarse)').matches) return;
        event.preventDefault();
        if (!send.disabled) form.requestSubmit();
    });
    examples.addEventListener('click', event => {
        if (!event.target.matches('button')) return;
        input.value = event.target.textContent;
        update();
        input.focus();
    });
    reset.addEventListener('click', () => {
        history.length = 0;
        log.replaceChildren(examples);
        examples.hidden = false;
        input.value = status.textContent = '';
        update();
        input.focus();
    });
    form.addEventListener('submit', async event => {
        event.preventDefault();
        const question = input.value.trim();
        if (!question || input.readOnly) return;
        const body = new URLSearchParams({question});
        for (const text of history) body.append('history', text);
        input.readOnly = true;
        input.value = '';
        update();
        examples.hidden = true;
        const message = document.createElement('p');
        message.className = 'chat-question';
        message.setAttribute('aria-label', '我的问题');
        message.textContent = question;
        log.append(message);
        log.scrollTop = log.scrollHeight;
        status.className = '';
        status.textContent = '智能客服正在回答…';
        let error = '暂时无法回答，请稍后重试。';
        try {
            const response = await fetch(form.action, {method: 'POST', body});
            if (response.status === 401) error = '登录已过期，请重新登录。';
            if (response.status === 403) error = '无法提问，请刷新页面或确认工作台权限。';
            if (response.status === 400) error = '问题无效，请修改后重试。';
            if (!response.ok) throw new Error();
            const {answer} = await response.json();
            const reply = document.createElement('p');
            const label = document.createElement('strong');
            label.textContent = '智能客服';
            reply.append(label, answer);
            log.append(reply);
            reply.scrollIntoView({block: 'nearest'});
            history.push(question, answer.slice(0, 500));
            if (history.length > 6) history.splice(0, 2);
            status.textContent = '';
        } catch {
            message.remove();
            examples.hidden = history.length > 0;
            input.value = question;
            status.className = 'chat-error';
            status.textContent = error;
        } finally {
            input.readOnly = false;
            update();
            if (dialog.open) input.focus();
        }
    });
})();"""
CHAT_SCRIPT_SHA256 = base64.b64encode(hashlib.sha256(CHAT_SCRIPT.encode()).digest()).decode("ascii")
