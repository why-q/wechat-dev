(function(){
    function bindDom(){
        var fb=document.getElementById('monitor-log-filter-bar');
        if(fb){
            var btns=[].slice.call(fb.querySelectorAll('[data-filter]'));
            var rows=[].slice.call(document.querySelectorAll('.monitor-log-row'));
            var filterInputs=[].slice.call(document.querySelectorAll('form[data-probe-form="1"] input[name="filter"]'));
            var emptyRow=document.getElementById('monitor-log-empty-filter');
            btns.forEach(function(btn){
                btn.addEventListener('click',function(){
                    var mode=btn.getAttribute('data-filter')||'all';
                    var vis=0;
                    btns.forEach(function(x){x.setAttribute('aria-pressed',x===btn?'true':'false');});
                    filterInputs.forEach(function(inp){inp.value=mode;});
                    rows.forEach(function(r){
                        var hide=(mode==='abnormal'&&r.getAttribute('data-abnormal')!=='1');
                        r.hidden=hide;
                        if(!hide)vis++;
                    });
                    if(emptyRow)emptyRow.hidden=vis>0;
                });
            });
        }
        var forms=[].slice.call(document.querySelectorAll('form[data-probe-form]'));
        forms.forEach(function(form){
            form.addEventListener('submit',function(){
                if(form.getAttribute('data-submitting')==='1')return;
                form.setAttribute('data-submitting','1');
                var active=form.querySelector('button[type="submit"]');
                if(active)active.textContent='检测中…';
                var allBtns=[].slice.call(document.querySelectorAll('form[data-probe-form] button[type="submit"]'));
                allBtns.forEach(function(b){b.disabled=true;});
            });
        });
    }
    window.addEventListener('dashboard:content-swapped',bindDom);
    window.addEventListener('pageshow',function(){
        document.querySelectorAll('form[data-probe-form]').forEach(function(form){
            if(!form.hasAttribute('data-submitting'))return;
            form.removeAttribute('data-submitting');
            var active=form.querySelector('button[type="submit"]');
            if(active)active.textContent=active.getAttribute('data-probe-label');
        });
        document.querySelectorAll('form[data-probe-form] button[type="submit"]').forEach(function(b){b.disabled=false;});
    });
    bindDom();
})();
