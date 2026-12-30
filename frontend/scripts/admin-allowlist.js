(function(){
    var a=document.getElementById('allowlist-select-all');
    var b=[].slice.call(document.querySelectorAll('.allowlist-check'));
    var c=document.getElementById('selected-count');
    var d=document.getElementById('batch-remove-details');
    if(a&&b.length){
        function s(){
            var n=b.filter(function(x){return x.checked;}).length;
            a.checked=n===b.length;
            a.indeterminate=n>0&&n<b.length;
            if(c)c.textContent=n?' ('+n+')':'';
            if(d&&!n)d.removeAttribute('open');
        }
        a.addEventListener('change',function(){b.forEach(function(x){x.checked=a.checked;});s();});
        b.forEach(function(x){x.addEventListener('change',s);});
        s();
    }
    var tf=document.getElementById('triage-filter-bar');
    if(tf){
        var btns=[].slice.call(tf.querySelectorAll('.triage-filter-btn'));
        var rows=[].slice.call(document.querySelectorAll('.triage-item'));
        btns.forEach(function(btn){
            btn.addEventListener('click',function(){
                var mode=btn.getAttribute('data-filter')||'all';
                btns.forEach(function(x){x.setAttribute('aria-pressed',x===btn?'true':'false');});
                rows.forEach(function(r){
                    r.hidden=(mode==='abnormal'&&r.getAttribute('data-abnormal')!=='1');
                });
            });
        });
    }
    var hc=document.getElementById('history-clear-check');
    var hp=document.getElementById('history-clear-phrase');
    var hs=document.getElementById('history-clear-submit');
    var hh=document.getElementById('history-clear-hint');
    if(hc&&hp&&hs){
        var exp=hp.getAttribute('data-expected')||'';
        function sc(){
            var ok=Boolean(hc.checked&&exp&&hp.value.trim()===exp);
            hs.disabled=!ok;
            if(hh){
                hh.textContent=ok?'确认语句已匹配，可以执行清空。':'请先勾选确认项并完整输入确认语句';
                hh.classList.toggle('is-ready',ok);
            }
        }
        hc.addEventListener('change',sc);
        hp.addEventListener('input',sc);
        sc();
    }
})();
