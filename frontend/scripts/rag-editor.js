
    function preventCancel(event) { event.preventDefault(); }
    async function loadEditor(dialog, url, form, submitter) {
        const status = dialog.querySelector('[data-editor-status]');
        if (dialog.hasAttribute('aria-busy')) return;
        dialog.setAttribute('aria-busy', 'true');
        status.textContent = form ? '正在提交…' : '正在加载编辑器…';
        const options = {cache: 'no-store'};
        if (form) {
            options.method = 'POST';
            options.body = new URLSearchParams(new FormData(form, submitter));
            form.inert = true;
            dialog.querySelector('[data-action-close]').disabled = true;
            dialog.addEventListener('cancel', preventCancel);
        }
        try {
            let response = await fetch(url, options);
            const result = new URL(response.url);
            if (form && response.redirected && result.pathname === location.pathname) {
                const query = new URLSearchParams(location.search).get('q');
                if (query) {
                    result.searchParams.set('q', query);
                    response = await fetch(result, {cache: 'no-store'});
                }
                const page = new DOMParser().parseFromString(await response.text(), 'text/html');
                const main = page.querySelector('#main-content');
                if (!main?.querySelector('.rag-toolbar')) throw new Error('Missing document list');
                if (!dialog.isConnected) return;
                dialog.close();
                document.getElementById('main-content').replaceWith(main);
                window.dispatchEvent(new CustomEvent('dashboard:content-swapped', {detail: {url: location.href}}));
                return;
            }
            const page = new DOMParser().parseFromString(await response.text(), 'text/html');
            const editor = page.querySelector('#rag-markdown-editor > .dashboard-grid');
            if (!editor) throw new Error('Editor markup missing');
            editor.setAttribute('data-rag-inline-editor', '');
            dialog.querySelector('[data-rag-inline-editor], [data-rag-create-url]').replaceWith(editor);
            status.textContent = '';
            dialog.scrollTop = 0;
        } catch (error) {
            status.textContent = form ? '无法确认提交结果，草稿已保留。请先核对保存状态。' : '编辑器加载失败，请重新打开弹窗。';
        } finally {
            if (form) {
                form.inert = false;
                dialog.querySelector('[data-action-close]').disabled = false;
                dialog.removeEventListener('cancel', preventCancel);
            }
            dialog.removeAttribute('aria-busy');
        }
    }
    document.addEventListener('toggle', function(event) {
        const dialog = event.target;
        if (!dialog.matches('dialog.action-dialog[open]')) return;
        const loader = dialog.querySelector('[data-rag-create-url]');
        if (loader) loadEditor(dialog, loader.dataset.ragCreateUrl);
    }, true);
    document.addEventListener('submit', function(event) {
        const form = event.target;
        if (!form.closest('[data-rag-inline-editor]') || !form.querySelector('.rag-editor-textarea')) return;
        event.preventDefault();
        loadEditor(form.closest('dialog'), form.getAttribute('action'), form, event.submitter);
    });
    document.addEventListener('click', function(event) {
        if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        const edit = event.target.closest('a[data-rag-edit]');
        if (edit) {
            event.preventDefault();
            const dialog = document.getElementById('rag-edit-dialog').content.firstElementChild.cloneNode(true);
            document.getElementById('main-content').append(dialog);
            dialog.addEventListener('close', () => dialog.remove(), {once: true});
            dialog.showModal();
            loadEditor(dialog, edit.href);
            return;
        }
        const back = event.target.closest('[data-rag-inline-editor] .rag-editor-back, [data-rag-inline-editor] .rag-editor-actions a:not([target="_blank"])');
        if (back) {
            event.preventDefault();
            back.closest('dialog').close();
        }
    });
