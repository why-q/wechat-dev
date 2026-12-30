(function(){
    /* rag-editor.js */
    function initBatchScopes(){
        var scopes=[].slice.call(document.querySelectorAll('[data-rag-batch-scope]'));
        scopes.forEach(function(scope){
            var allCb=scope.querySelector('.rag-batch-select-all');
            var checks=[].slice.call(scope.querySelectorAll('.rag-batch-check'));
            var countEls=[].slice.call(scope.querySelectorAll('.rag-batch-selected-count'));
            var batchDets=[].slice.call(scope.querySelectorAll('.rag-batch-details'));
            var batchBtns=[].slice.call(scope.querySelectorAll('.rag-batch-action-btn'));
            if(!allCb||!checks.length||allCb.dataset.ragBound==='1')return;
            allCb.dataset.ragBound='1';
            function syncSel(){
                var n=checks.filter(function(x){return x.checked;}).length;
                allCb.checked=n===checks.length;
                allCb.indeterminate=n>0&&n<checks.length;
                countEls.forEach(function(el){el.textContent=n?' ('+n+')':'';});
                batchBtns.forEach(function(b){b.disabled=n===0;});
                if(!n)batchDets.forEach(function(d){d.removeAttribute('open');});
            }
            allCb.addEventListener('change',function(){
                checks.forEach(function(x){x.checked=allCb.checked;});
                syncSel();
            });
            checks.forEach(function(x){x.addEventListener('change',syncSel);});
            syncSel();
        });
    }
    if(typeof window!=='undefined'&&window.addEventListener)window.addEventListener('dashboard:content-swapped',initBatchScopes);
    initBatchScopes();
    function renderTestBox(box,data){
        while(box.firstChild)box.removeChild(box.firstChild);
        box.hidden=false;
        if(!data||!data.ok){
            var errDiv=document.createElement('div');
            errDiv.className='rag-tester-error';
            var errs=(data&&data.validation_errors&&data.validation_errors.length)?data.validation_errors:['试测请求失败，请检查草稿语法或刷新重试'];
            errDiv.textContent='草稿校验未通过：'+errs.join('；');
            box.appendChild(errDiv);
            return;
        }
        var grid=document.createElement('div');
        grid.className='rag-tester-grid';
        var pairs=[
            ['分流分类',String(data.category||'-')],
            ['命中原因',String(data.reason||'-')],
            ['结案致谢 (is_closing_ack)',data.is_closing_ack?'是 (true)':'否 (false)'],
            ['规范化文本',String(data.normalized_text||'(空)')]
        ];
        for(var i=0;i<pairs.length;i++){
            var item=document.createElement('div');
            item.className='rag-tester-kv';
            var k=document.createElement('span');
            k.className='rag-tester-k';
            k.textContent=pairs[i][0];
            var v=document.createElement('code');
            v.className='rag-tester-v';
            v.textContent=pairs[i][1];
            item.appendChild(k);
            item.appendChild(v);
            grid.appendChild(item);
        }
        if(data.draft_applied){
            var note=document.createElement('p');
            note.className='rag-inline-meta';
            note.textContent='已实时应用当前编辑区未保存草稿（不写入磁盘或数据库）。';
            box.appendChild(note);
        }
        box.appendChild(grid);
    }
    document.addEventListener('submit',function(e){
        var form=e.target&&e.target.closest?e.target.closest('[data-filter-tester-form]'):null;
        if(!form||typeof fetch!=='function')return;
        e.preventDefault();
        var resultBox=form.parentElement?form.parentElement.querySelector('[data-filter-tester-result]'):null;
        if(!resultBox)return;
        var sampleInput=form.querySelector('[name=sample_text]');
        var sampleText=sampleInput?sampleInput.value:'';
        var msgTypeEl=form.querySelector('[name=msg_type]');
        var msgType=msgTypeEl?msgTypeEl.value:'text';
        var draftSrc=form.getAttribute('data-filter-draft-source');
        var draftMd='';
        if(draftSrc){
            var ta=document.getElementById(draftSrc);
            if(ta)draftMd=ta.value;
        }
        var params=new URLSearchParams();
        params.set('sample_text',sampleText);
        params.set('msg_type',msgType);
        if(draftMd)params.set('draft_markdown',draftMd);
        fetch(form.getAttribute('action')||'/dashboard/admin/rag/filters/test',{
            method:'POST',credentials:'same-origin',
            headers:{'Accept':'application/json','X-Requested-With':'fetch','Content-Type':'application/x-www-form-urlencoded'},
            body:params.toString()
        }).then(function(r){return r.json();}).then(function(data){
            renderTestBox(resultBox,data);
        }).catch(function(){
            renderTestBox(resultBox,{ok:false,validation_errors:['网络请求异常，请重试']});
        });
    });
})();
