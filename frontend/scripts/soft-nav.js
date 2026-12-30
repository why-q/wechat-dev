(function(){
    if(!window.fetch||!window.DOMParser)return;
    var LINK_SEL='.view-tabs a[href],.rag-tabs a[href],.case-filter-toggle a[href],.logs-kpi-strip a[href],.logs-paging a[href],.logs-trace-banner a[href],.log-corr-chip[href],.eval-history-link[href],.eval-filter-bar a[href],.rag-search-form a[href],.inbox-paging a[href],a[data-soft-nav]';
    var FORM_SEL='form.logs-filter-form,form.eval-filter-bar,form.rag-search-form,form[data-soft-nav]';
    var cache=Object.create(null),cacheOrder=[],reqId=0,ctrl=null,enterTimer=0,focusVersion=0;
    document.addEventListener('focusin',function(){focusVersion+=1;});
    function clearCache(){cache=Object.create(null);cacheOrder=[];}
    function putCache(k,html){
        if(!cache[k])cacheOrder.push(k);
        cache[k]={html:html,ts:Date.now()};
        while(cacheOrder.length>24){var old=cacheOrder.shift();if(old!==k)delete cache[old];}
    }

    function sameRoute(url){
        try{
            var u=new URL(url,location.href);
            return u.origin===location.origin&&u.pathname===location.pathname;
        }catch(e){return false;}
    }

    function normUrl(url){
        var u=new URL(url,location.href);
        return u.pathname+(u.search||'')+(u.hash||'');
    }

    function optimisticActive(a){
        var tabs=a.closest('.view-tabs,.rag-tabs');
        if(tabs){
            tabs.querySelectorAll('a[href]').forEach(function(el){
                if(el===a)el.setAttribute('aria-current','page');
                else el.removeAttribute('aria-current');
            });
            return;
        }
        var tog=a.closest('.case-filter-toggle');
        if(tog){
            tog.querySelectorAll('a[href]').forEach(function(el){
                if(el===a)el.setAttribute('aria-current','true');
                else el.removeAttribute('aria-current');
            });
            return;
        }
        if(a.classList.contains('eval-history-link')){
            document.querySelectorAll('.eval-history-link').forEach(function(el){
                if(el===a)el.setAttribute('aria-current','true');
                else el.removeAttribute('aria-current');
            });
            return;
        }
        if(a.classList.contains('logs-kpi')){
            document.querySelectorAll('.logs-kpi').forEach(function(el){
                var on=el===a;
                el.classList.toggle('logs-kpi--active',on);
                if(on)el.setAttribute('aria-current','page');else el.removeAttribute('aria-current');
            });
        }
    }

    function swapMain(html,url,push,focusVersionAtNavigation){
        var cur=document.getElementById('main-content');
        if(!cur)return false;
        var doc=new DOMParser().parseFromString(html,'text/html');
        var next=doc.getElementById('main-content');
        if(!next)return false;
        var curHead=cur.firstElementChild,nextHead=next.firstElementChild;
        var keepHead=curHead&&nextHead&&curHead.classList.contains('page-head')&&nextHead.classList.contains('page-head');
        var inserted=[];
        if(keepHead){
            var curMeta=curHead.querySelector('.page-meta'),nextMeta=nextHead.querySelector('.page-meta');
            if(curMeta&&nextMeta&&curMeta.innerHTML!==nextMeta.innerHTML)curMeta.innerHTML=nextMeta.innerHTML;
            while(curHead.nextSibling)cur.removeChild(curHead.nextSibling);
            var n=nextHead.nextSibling;
            while(n){
                var nxt=n.nextSibling;
                cur.appendChild(n);
                if(n.nodeType===1)inserted.push(n);
                n=nxt;
            }
        }else{
            while(cur.firstChild)cur.removeChild(cur.firstChild);
            while(next.firstChild){
                var ch=next.firstChild;
                cur.appendChild(ch);
                if(ch.nodeType===1)inserted.push(ch);
            }
        }
        if(doc.title)document.title=doc.title;
        var tn=document.querySelector('.theme-switcher input[name="next"]');
        if(tn)tn.value=url;
        cur.classList.remove('view-swap-loading');
        cur.removeAttribute('aria-busy');
        clearTimeout(enterTimer);
        var animTargets=[];
        inserted.forEach(function(el){
            if(el.matches&&el.matches('.dashboard-grid,.eval-grid,.rag-section,.panel,.logs-page')){animTargets.push(el);}
        });
        animTargets.forEach(function(el){el.classList.add('view-swap-enter');});
        if(animTargets.length){
            enterTimer=setTimeout(function(){
                animTargets.forEach(function(el){el.classList.remove('view-swap-enter');});
            },180);
        }
        if(push&&history.pushState)history.pushState({softNav:true},'',url);
        if(focusVersionAtNavigation!==null&&focusVersionAtNavigation===focusVersion){
            var title=document.getElementById('page-title');
            if(title&&title.focus)title.focus({preventScroll:true});
        }
        try{
            window.dispatchEvent(new CustomEvent('dashboard:content-swapped',{detail:{url:url}}));
        }catch(e){}
        return true;
    }

    function navigate(url,push,keyboard){
        var focusVersionAtNavigation=keyboard?focusVersion:null;
        var cur=document.getElementById('main-content');
        if(!cur){location.assign(url);return;}
        var key=normUrl(url);
        // Viewing a feedback page acknowledges the replies in its response.
        var cacheable=location.pathname!=='/dashboard/staff-feedback';
        var hit=cacheable&&cache[key];
        if(hit&&Date.now()-hit.ts<15000){
            if(swapMain(hit.html,key,push,focusVersionAtNavigation))return;
        }
        cur.classList.add('view-swap-loading');
        cur.setAttribute('aria-busy','true');
        reqId+=1;
        var myId=reqId;
        if(ctrl){try{ctrl.abort();}catch(e){}}
        ctrl=window.AbortController?new AbortController():null;
        var opts={credentials:'same-origin',cache:'no-store',headers:{'X-Requested-With':'fetch'}};
        if(ctrl)opts.signal=ctrl.signal;
        fetch(key,opts).then(function(res){
            if(!res.ok)throw new Error('http '+res.status);
            if(res.url&&!sameRoute(res.url)){location.assign(res.url);return null;}
            return res.text();
        }).then(function(html){
            if(html===null||myId!==reqId)return;
            if(cacheable)putCache(key,html);
            if(!swapMain(html,key,push,focusVersionAtNavigation))location.assign(key);
        }).catch(function(err){
            if(err&&err.name==='AbortError')return;
            if(myId!==reqId)return;
            cur.classList.remove('view-swap-loading');
            cur.removeAttribute('aria-busy');
            location.assign(key);
        });
    }
    document.addEventListener('click',function(e){
        if(e.defaultPrevented||e.metaKey||e.ctrlKey||e.shiftKey||e.altKey||e.button!==0)return;
        var a=e.target&&e.target.closest?e.target.closest(LINK_SEL):null;
        if(!a||a.target||a.hasAttribute('download'))return;
        if(!sameRoute(a.href))return;
        e.preventDefault();
        var target=normUrl(a.href);
        var cur=document.getElementById('main-content');
        if(target===normUrl(location.href)&&(!cur||!cur.classList.contains('view-swap-loading')))return;
        optimisticActive(a);
        navigate(target,true,e.detail===0);
    });
    document.addEventListener('submit',function(e){
        if(e.defaultPrevented)return;
        var form=e.target;
        if(!form||!form.tagName||form.tagName!=='FORM')return;
        var method=String(form.getAttribute('method')||'get').toLowerCase();
        if(method!=='get'){clearCache();return;}
        if(!form.matches||!form.matches(FORM_SEL))return;
        var act=form.getAttribute('action')||location.pathname;
        if(!sameRoute(act))return;
        e.preventDefault();
        var u=new URL(act,location.href);
        var sp=new URLSearchParams();
        if(window.FormData){
            new FormData(form).forEach(function(v,k){if(typeof v==='string'&&v!=='')sp.append(k,v);});
        }
        var qs=sp.toString();
        navigate(u.pathname+(qs?'?'+qs:''),true);
    });
    window.addEventListener('popstate',function(){
        navigate(normUrl(location.href),false);
    });
})();
