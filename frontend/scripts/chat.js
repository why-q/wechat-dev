(function () {
    const dialog = document.getElementById('staff-chat');
    const form = dialog.querySelector('form');
    const input = form.elements.question;
    const send = form.querySelector('button');
    const status = form.querySelector('[role=status]');
    const reset = dialog.querySelector('[data-chat-reset]');
    const log = dialog.querySelector('.chat-log');
    const examples = log.firstElementChild;
    const history = [];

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
})();