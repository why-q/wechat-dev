from __future__ import annotations

RAG_DRAWER_SCRIPT: str = (
    "(function(){"
    """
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
    """
    "function initBatchScopes(){"
    "var scopes=[].slice.call(document.querySelectorAll('[data-rag-batch-scope]'));"
    "scopes.forEach(function(scope){"
    "var allCb=scope.querySelector('.rag-batch-select-all');"
    "var checks=[].slice.call(scope.querySelectorAll('.rag-batch-check'));"
    "var countEls=[].slice.call(scope.querySelectorAll('.rag-batch-selected-count'));"
    "var batchDets=[].slice.call(scope.querySelectorAll('.rag-batch-details'));"
    "var batchBtns=[].slice.call(scope.querySelectorAll('.rag-batch-action-btn'));"
    "if(!allCb||!checks.length||allCb.dataset.ragBound==='1')return;"
    "allCb.dataset.ragBound='1';"
    "function syncSel(){"
    "var n=checks.filter(function(x){return x.checked;}).length;"
    "allCb.checked=n===checks.length;"
    "allCb.indeterminate=n>0&&n<checks.length;"
    "countEls.forEach(function(el){el.textContent=n?' ('+n+')':'';});"
    "batchBtns.forEach(function(b){b.disabled=n===0;});"
    "if(!n)batchDets.forEach(function(d){d.removeAttribute('open');});"
    "}"
    "allCb.addEventListener('change',function(){checks.forEach(function(x){x.checked=allCb.checked;});syncSel();});"
    "checks.forEach(function(x){x.addEventListener('change',syncSel);});"
    "syncSel();"
    "});"
    "}"
    "if(typeof window!=='undefined'&&window.addEventListener)window.addEventListener('dashboard:content-swapped',initBatchScopes);"
    "initBatchScopes();"
    "function renderTestBox(box,data){"
    "while(box.firstChild)box.removeChild(box.firstChild);"
    "box.hidden=false;"
    "if(!data||!data.ok){"
    "var errDiv=document.createElement('div');"
    "errDiv.className='rag-tester-error';"
    "var errs=(data&&data.validation_errors&&data.validation_errors.length)?data.validation_errors:['试测请求失败，请检查草稿语法或刷新重试'];"
    "errDiv.textContent='草稿校验未通过：'+errs.join('；');"
    "box.appendChild(errDiv);"
    "return;"
    "}"
    "var grid=document.createElement('div');"
    "grid.className='rag-tester-grid';"
    "var pairs=["
    "['分流分类',String(data.category||'-')],"
    "['命中原因',String(data.reason||'-')],"
    "['结案致谢 (is_closing_ack)',data.is_closing_ack?'是 (true)':'否 (false)'],"
    "['规范化文本',String(data.normalized_text||'(空)')]"
    "];"
    "for(var i=0;i<pairs.length;i++){"
    "var item=document.createElement('div');"
    "item.className='rag-tester-kv';"
    "var k=document.createElement('span');"
    "k.className='rag-tester-k';"
    "k.textContent=pairs[i][0];"
    "var v=document.createElement('code');"
    "v.className='rag-tester-v';"
    "v.textContent=pairs[i][1];"
    "item.appendChild(k);item.appendChild(v);grid.appendChild(item);"
    "}"
    "if(data.draft_applied){"
    "var note=document.createElement('p');"
    "note.className='rag-inline-meta';"
    "note.textContent='已实时应用当前编辑区未保存草稿（不写入磁盘或数据库）。';"
    "box.appendChild(note);"
    "}"
    "box.appendChild(grid);"
    "}"
    "document.addEventListener('submit',function(e){"
    "var form=e.target&&e.target.closest?e.target.closest('[data-filter-tester-form]'):null;"
    "if(!form||typeof fetch!=='function')return;"
    "e.preventDefault();"
    "var resultBox=form.parentElement?form.parentElement.querySelector('[data-filter-tester-result]'):null;"
    "if(!resultBox)return;"
    "var sampleInput=form.querySelector('[name=sample_text]');"
    "var sampleText=sampleInput?sampleInput.value:'';"
    "var msgTypeEl=form.querySelector('[name=msg_type]');"
    "var msgType=msgTypeEl?msgTypeEl.value:'text';"
    "var draftSrc=form.getAttribute('data-filter-draft-source');"
    "var draftMd='';"
    "if(draftSrc){var ta=document.getElementById(draftSrc);if(ta)draftMd=ta.value;}"
    "var params=new URLSearchParams();"
    "params.set('sample_text',sampleText);"
    "params.set('msg_type',msgType);"
    "if(draftMd)params.set('draft_markdown',draftMd);"
    "fetch(form.getAttribute('action')||'/dashboard/admin/rag/filters/test',{"
    "method:'POST',credentials:'same-origin',"
    "headers:{'Accept':'application/json','X-Requested-With':'fetch','Content-Type':'application/x-www-form-urlencoded'},"
    "body:params.toString()"
    "}).then(function(r){return r.json();}).then(function(data){"
    "renderTestBox(resultBox,data);"
    "}).catch(function(){"
    "renderTestBox(resultBox,{ok:false,validation_errors:['网络请求异常，请重试']});"
    "});"
    "});"
    "})();"
)
