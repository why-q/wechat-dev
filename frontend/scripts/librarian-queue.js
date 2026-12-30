(function(){
    var nav=null,grid=null,ib=null,ubWrap=null,q=null,fb=null,cl=null,psCtrl=null;
    var queueDirty=false;
    var queuePageKeys=['cases_page','emergency_page','closed_page'];
    function queryDom(){
        nav=document.querySelector('.view-tabs');
        grid=document.querySelector('.dashboard-grid');
        ib=document.getElementById('inbox');
        ubWrap=document.getElementById('urgent-banners');
        q=grid?grid.querySelector('.panel--queue-main'):null;
        fb=document.getElementById('feedback');
        cl=grid?grid.querySelector('.panel--recent-closed'):null;
        psCtrl=document.querySelector('.page-size-control');
    }

    function bindViewTabs(){
        if(!(nav&&grid&&q&&ib&&fb)||nav._libTabsBound)return;
        nav._libTabsBound=true;
        var links=[].slice.call(nav.querySelectorAll('a[href]'));
        function getView(href){
            try{
                var u=new URL(href,location.href);
                return u.searchParams.get('view')||'all';
            }catch(e){return 'all';}
        }
        function applyView(v){
            if(!(grid&&ib&&fb))return;
            var sc=v==='all'||v==='cases',si=v==='all'||v==='inbox',sf=v==='all'||v==='feedback';
            var prevSc=q?!q.hidden:false,prevSi=!ib.hidden,prevSf=!fb.hidden;
            if(q)q.hidden=!sc;
            if(cl)cl.hidden=!sc;
            if(ubWrap)ubWrap.hidden=!sc;
            ib.hidden=!si;
            fb.hidden=!sf;
            document.querySelectorAll('.urgent-banner').forEach(function(ub){ub.hidden=!sc;});
            grid.classList.toggle('dashboard-grid--workbench',v==='all');
            [q,ib,fb].forEach(function(el,idx){
                var nowVis=idx===0?sc:(idx===1?si:sf);
                var wasVis=idx===0?prevSc:(idx===1?prevSi:prevSf);
                if(el&&nowVis&&!wasVis){
                    el.classList.remove('view-swap-enter');
                    void el.offsetWidth;
                    el.classList.add('view-swap-enter');
                    setTimeout(function(){el.classList.remove('view-swap-enter');},180);
                }
            });
            links.forEach(function(a){
                if(getView(a.href)===v){a.setAttribute('aria-current','page');}else{a.removeAttribute('aria-current');}
            });
            document.querySelectorAll('input[name="view"]').forEach(function(inp){inp.value=v;});
            if(sc&&queueDirty&&typeof loadLists==='function'){
                queueDirty=false;
                loadLists({pageSize:curSize(),explicitSize:false,onlyQueue:true});
            }
        }
        links.forEach(function(a){
            a.addEventListener('click',function(e){
                if(e.metaKey||e.ctrlKey||e.shiftKey||e.altKey||e.button!==0)return;
                e.preventDefault();
                var u=new URL(a.href,location.href);
                copyQueuePages(curSp(),u.searchParams);
                if(history.replaceState)history.replaceState(null,'',u.href);
                applyView(getView(u.href));
            });
        });
    }
    if(!window.fetch||!window.DOMParser){queryDom();bindViewTabs();return;}
    var cache=Object.create(null),listsCache=Object.create(null);
    var reqId=0,ctrl=null,enterTimer=0,listReqId=0,listCtrl=null,qEnterTimer=0;
    function curSp(){return new URLSearchParams(location.search);}
    function normFilter(raw){
        var s=String(raw||'').trim().toLowerCase();
        return (s==='unreplied'||s==='hide_replied')?s:'all';
    }

    function curFilter(){return normFilter(curSp().get('inbox_filter'));}
    function curBefore(){return curSp().get('before')||'';}
    function curPage(){return curSp().get('inbox_page')||'';}
    function curSize(){
        var qs=curSp().get('page_size');
        if(qs)return qs;
        var inp=document.querySelector('.page-size-input');
        return inp&&inp.value?inp.value:'50';
    }

    function clampSize(raw){
        var n=parseInt(String(raw||''),10);
        if(!isFinite(n))return 50;
        return Math.max(5,Math.min(100,n));
    }

    function copyQueuePages(from,to){
        queuePageKeys.forEach(function(k){var page=from.get(k);if(page&&page!=='1')to.set(k,page);});
    }

    function syncQueuePages(pages){
        if(typeof history==='undefined'||!history.replaceState)return;
        var p=curSp(),prev=p.toString();
        queuePageKeys.forEach(function(k){
            if(typeof pages[k]!=='number')return;
            if(pages[k]>1||(p.has(k)&&p.has('focus_case')))p.set(k,String(pages[k]));else p.delete(k);
        });
        if(pages.show_closed)p.set('show','all');
        var qs=p.toString();
        if(qs!==prev)history.replaceState(null,'',location.pathname+(qs?'?'+qs:'')+(location.hash||''));
    }

    function cacheKey(f,b,pg,sz){
        var p=curSp();
        return [normFilter(f),b||'',pg||'',sz||''].concat(queuePageKeys.map(function(k){return p.get(k)||'';})).join('|');
    }

    function buildUrls(f,b,pg,sz){
        var nf=normFilter(f),sp=curSp(),p=new URLSearchParams();
        var v=sp.get('view')||'all',sh=sp.get('show')||'';
        var effSz=sz||sp.get('page_size')||'';
        if(b)p.set('before',b);
        if(v&&v!=='all')p.set('view',v);
        if(sh==='all')p.set('show','all');
        if(nf!=='all')p.set('inbox_filter',nf);
        if(effSz)p.set('page_size',effSz);
        copyQueuePages(sp,p);
        if(!b&&pg&&pg!=='1')p.set('inbox_page',pg);
        var qs=p.toString();
        return {
            pageUrl:'/dashboard/librarian'+(qs?'?'+qs:''),
            fragUrl:'/dashboard/librarian/inbox-fragment'+(qs?'?'+qs:''),
            key:cacheKey(nf,b,pg,effSz)
        };
    }

    function syncLinks(f){
        var nf=normFilter(f);
        document.querySelectorAll('input[name="inbox_filter"]').forEach(function(inp){inp.value=nf;});
        var psForm=document.querySelector('.page-size-form');
        if(psForm){
            var psInp=psForm.querySelector('input[name="inbox_filter"]');
            if(nf!=='all'){
                if(!psInp){
                    psInp=document.createElement('input');
                    psInp.type='hidden';
                    psInp.name='inbox_filter';
                    psForm.appendChild(psInp);
                }
                psInp.value=nf;
            }else if(psInp&&psInp.parentNode){psInp.parentNode.removeChild(psInp);}
        }
        document.querySelectorAll('.view-tabs a[href],.page-size-presets a[href],.panel--queue-main .case-filter-toggle a[href]').forEach(function(a){
            try{
                var u=new URL(a.href,location.href);
                if(nf!=='all')u.searchParams.set('inbox_filter',nf);else u.searchParams.delete('inbox_filter');
                a.setAttribute('href',u.pathname+(u.search||'')+(u.hash||''));
            }catch(e){}
        });
    }

    function syncPageSizeUi(sz){
        var s=String(sz);
        document.querySelectorAll('.page-size-presets a[data-page-size]').forEach(function(a){
            if(a.getAttribute('data-page-size')===s)a.setAttribute('aria-current','true');else a.removeAttribute('aria-current');
        });
        var inp=document.querySelector('.page-size-input');
        if(inp)inp.value=s;
        document.querySelectorAll('input[name="page_size"]').forEach(function(el){if(el!==inp)el.value=s;});
        document.querySelectorAll('.view-tabs a[href],.panel--queue-main .case-filter-toggle a[href]').forEach(function(a){
            try{
                var u=new URL(a.href,location.href);
                if(s==='50')u.searchParams.delete('page_size');else u.searchParams.set('page_size',s);
                queuePageKeys.forEach(function(k){u.searchParams.delete(k);});
                u.searchParams.delete('inbox_page');
                u.searchParams.delete('before');
                a.setAttribute('href',u.pathname+(u.search||'')+(u.hash||''));
            }catch(e){}
        });
    }

    function syncCount(){
        if(!ib||!nav)return;
        var sec=ib.querySelector('section[data-inbox-count]');
        if(!sec)return;
        var cnt=sec.getAttribute('data-inbox-total')||sec.getAttribute('data-inbox-count');
        var tab=nav.querySelector('a[href*="view=inbox"] .view-tab-count, a[href*="view=inbox"] .count');
        if(tab&&cnt!==null)tab.textContent=cnt;
    }

    function syncCasesCount(openTotal){
        if(!nav||typeof openTotal!=='number'||!isFinite(openTotal))return;
        var tab=nav.querySelector('a[href*="view=cases"] .view-tab-count, a[href*="view=cases"] .count');
        if(tab)tab.textContent=String(Math.max(0,openTotal));
    }

    function isPanelBusy(el){
        if(!el)return false;
        var ae=document.activeElement;
        if(el.querySelector('dialog.inbox-operation-dialog[open]')||el.querySelector('.inbox-operations-list:popover-open')||
        el.querySelector('details.inbox-action-details[open] form[action$="/transfer"]'))return true;
        if(ae&&el.contains(ae)&&/^(TEXTAREA|INPUT|SELECT)$/.test(ae.tagName))return true;
        var fields=el.querySelectorAll('textarea,input[type="text"],input[type="search"]');
        for(var i=0;i<fields.length;i++){if(String(fields[i].value||'').trim())return true;}
        var fileInputs=el.querySelectorAll('input[type="file"]');
        for(var j=0;j<fileInputs.length;j++){
            if((fileInputs[j].files&&fileInputs[j].files.length)||String(fileInputs[j].value||'').trim())return true;
        }
        var replyForms=el.querySelectorAll('form.reply-form');
        for(var k=0;k<replyForms.length;k++){
            if(Array.isArray(replyForms[k]._replyImages)&&replyForms[k]._replyImages.length)return true;
        }
        if(el.querySelector('input[type="checkbox"]:checked'))return true;
        return false;
    }

    function captureOpenInbox(root){
        var map=Object.create(null);
        if(!root)return map;
        root.querySelectorAll('details.shadow-send-details[open]').forEach(function(d){
            var fm=d.querySelector('form[action]');
            if(fm)map[fm.getAttribute('action')||'']=1;
        });
        root.querySelectorAll('details[data-inbox-toggle-key][open]').forEach(function(d){
            var key=d.getAttribute('data-inbox-toggle-key')||'';
            if(key)map[key]=1;
        });
        return map;
    }

    function restoreOpenInbox(root,map){
        if(!root||!map)return;
        root.querySelectorAll('details.shadow-send-details').forEach(function(d){
            var fm=d.querySelector('form[action]');
            if(fm&&map[fm.getAttribute('action')||''])d.open=true;
        });
        root.querySelectorAll('details[data-inbox-toggle-key]').forEach(function(d){
            var key=d.getAttribute('data-inbox-toggle-key')||'';
            if(key&&map[key])d.open=true;
        });
    }
    var lastQueueHtml=null,lastInboxHtml=null,lastUrgentHtml=null;
    function swapFragment(html,f,silent){
        if(!ib)return false;
        var openMap=silent?captureOpenInbox(ib):null;
        var doc=new DOMParser().parseFromString(html,'text/html');
        var node=doc.body&&doc.body.firstElementChild;
        if(!node)return false;
        while(ib.firstChild)ib.removeChild(ib.firstChild);
        ib.appendChild(node);
        if(openMap)restoreOpenInbox(ib,openMap);
        lastInboxHtml=html;
        ib.classList.remove('is-loading');
        ib.removeAttribute('aria-busy');
        syncLinks(f);
        syncCount();
        if(!silent){
            clearTimeout(enterTimer);
            ib.classList.add('inbox-enter');
            var curIb=ib;
            enterTimer=setTimeout(function(){curIb.classList.remove('inbox-enter');},180);
        }
        return true;
    }

    function swapQueuePanel(html,silent){
        if(!q||!html)return false;
        var doc=new DOMParser().parseFromString(html,'text/html');
        var node=doc.body&&doc.body.firstElementChild;
        if(!node)return false;
        var wasHidden=q.hidden;
        q.className=node.className;
        while(q.firstChild)q.removeChild(q.firstChild);
        while(node.firstChild)q.appendChild(node.firstChild);
        lastQueueHtml=html;
        q.hidden=wasHidden;
        q.classList.remove('is-loading');
        q.removeAttribute('aria-busy');
        if(!silent){
            clearTimeout(qEnterTimer);
            q.classList.add('inbox-enter');
            var curQ=q;
            qEnterTimer=setTimeout(function(){curQ.classList.remove('inbox-enter');},180);
        }
        return true;
    }

    function swapUrgentBanners(html,silent){
        if(!ubWrap||typeof html!=='string')return false;
        if(silent&&isPanelBusy(ubWrap))return false;
        if(silent&&lastUrgentHtml===html)return false;
        var doc=new DOMParser().parseFromString(html,'text/html');
        while(ubWrap.firstChild)ubWrap.removeChild(ubWrap.firstChild);
        while(doc.body&&doc.body.firstChild)ubWrap.appendChild(doc.body.firstChild);
        lastUrgentHtml=html;
        var v=curSp().get('view')||'all';
        var sc=v==='all'||v==='cases';
        ubWrap.hidden=!sc;
        ubWrap.querySelectorAll('.urgent-banner').forEach(function(ub){ub.hidden=!sc;});
        return true;
    }

    function syncShowUi(showAll){
        document.querySelectorAll('.panel--queue-main .case-filter-toggle a[href]').forEach(function(a){
            try{
                var u=new URL(a.href,location.href);
                var isAll=u.searchParams.get('show')==='all';
                if(isAll===showAll)a.setAttribute('aria-current','true');else a.removeAttribute('aria-current');
            }catch(e){}
        });
        document.querySelectorAll('.view-tabs a[href],.page-size-presets a[href]').forEach(function(a){
            try{
                var u=new URL(a.href,location.href);
                if(showAll)u.searchParams.set('show','all');else u.searchParams.delete('show');
                queuePageKeys.forEach(function(k){u.searchParams.delete(k);});
                a.setAttribute('href',u.pathname+(u.search||'')+(u.hash||''));
            }catch(e){}
        });
        var psForm=document.querySelector('.page-size-form');
        if(psForm){
            var shInp=psForm.querySelector('input[name="show"]');
            if(showAll){
                if(!shInp){
                    shInp=document.createElement('input');
                    shInp.type='hidden';
                    shInp.name='show';
                    psForm.appendChild(shInp);
                }
                shInp.value='all';
            }else if(shInp&&shInp.parentNode){shInp.parentNode.removeChild(shInp);}
        }
    }

    function loadLists(opts){
        var sz=clampSize(opts.pageSize);
        var onlyQueue=!!opts.onlyQueue;
        var sp=curSp(),p=new URLSearchParams();
        var v=sp.get('view')||'all',sh=(opts.showClosed!==undefined?(opts.showClosed?'all':''):(sp.get('show')||'')),f=curFilter();
        var onlyInbox=!onlyQueue&&v==='inbox';
        if(v&&v!=='all')p.set('view',v);
        if(sh==='all')p.set('show','all');
        if(f!=='all')p.set('inbox_filter',f);
        if(opts.explicitSize||sz!==50)p.set('page_size',String(sz));
        if(opts.queuePages)copyQueuePages(opts.queuePages,p);
        if(onlyQueue){
            var ip=curPage(),bf=curBefore();
            if(bf)p.set('before',bf);else if(ip&&ip!=='1')p.set('inbox_page',ip);
        }
        var pageQs=p.toString();
        var pageUrl='/dashboard/librarian'+(pageQs?'?'+pageQs:'');
        var fp=new URLSearchParams(p);
        if(opts.explicitSize)fp.set('page_size',String(sz));
        if(onlyQueue)fp.set('only','queue');
        else if(onlyInbox)fp.set('only','inbox');
        var fragUrl='/dashboard/librarian/lists-fragment'+(fp.toString()?'?'+fp.toString():'');
        var key=(onlyQueue?'q|':(onlyInbox?'i|':'all|'))+fp.toString();
        if(opts.explicitSize)syncPageSizeUi(sz);
        if(opts.showClosed!==undefined)syncShowUi(sh==='all');
        if(history.replaceState)history.replaceState(null,'',pageUrl);
        listReqId+=1;
        var myId=listReqId;
        if(listCtrl){try{listCtrl.abort();}catch(err){}}
        function applyLists(data){
            if(!onlyInbox){
                syncQueuePages(data);
                if(data.queue_html){swapQueuePanel(data.queue_html);queueDirty=false;}
                if(typeof data.urgent_html==='string')swapUrgentBanners(data.urgent_html,false);
                if(typeof data.open_total==='number')syncCasesCount(data.open_total);
            }
            if(!onlyQueue&&data.inbox_html){
                cache[cacheKey(f,'','',String(sz))]={html:data.inbox_html,ts:Date.now()};
                swapFragment(data.inbox_html,f);
            }
            if(onlyInbox&&opts.explicitSize)queueDirty=true;
            syncLinks(f);
        }
        var hit=listsCache[key];
        if(hit&&Date.now()-hit.ts<15000&&!opts.explicitSize){applyLists(hit.data);return;}
        if(!onlyInbox&&q){
            q.classList.add('is-loading');
            q.setAttribute('aria-busy','true');
        }
        if(!onlyQueue&&ib){
            ib.classList.add('is-loading');
            ib.setAttribute('aria-busy','true');
        }
        listCtrl=window.AbortController?new AbortController():null;
        var reqOpts={credentials:'same-origin',cache:'no-store',headers:{'X-Requested-With':'fetch'}};
        if(listCtrl)reqOpts.signal=listCtrl.signal;
        fetch(fragUrl,reqOpts).then(function(res){
            if(!res.ok)throw new Error('http '+res.status);
            return res.json();
        }).then(function(data){
            if(myId!==listReqId)return;
            listsCache[key]={data:data,ts:Date.now()};
            applyLists(data);
        }).catch(function(err){
            if(err&&err.name==='AbortError')return;
            if(myId!==listReqId)return;
            if(!onlyInbox&&q){
                q.classList.remove('is-loading');
                q.removeAttribute('aria-busy');
            }
            if(!onlyQueue&&ib){
                ib.classList.remove('is-loading');
                ib.removeAttribute('aria-busy');
            }
            location.assign(pageUrl);
        });
    }

    function onPsClick(e){
        var a=e.target&&e.target.closest?e.target.closest('a[data-page-size]'):null;
        if(!a)return;
        if(e.metaKey||e.ctrlKey||e.shiftKey||e.altKey||e.button!==0)return;
        e.preventDefault();
        loadLists({pageSize:a.getAttribute('data-page-size'),explicitSize:true});
    }

    function onCaseClick(e){
        var row=e.target.closest('.queue-row,.urgent-banner');
        if(!row||handleOperation(e.target)||e.target.closest('dialog,form,a,[popover],button[popovertarget]'))return;
        var btn=e.target.closest('button[data-inbox-history-seq]');
        if(!btn&&window.getSelection&&String(window.getSelection()).trim())return;
        var trigger=btn||row.querySelector('.case-history-trigger');
        if(!trigger)return;
        var seq=trigger.getAttribute('data-inbox-history-seq')||trigger.getAttribute('data-case-history');
        if(seq)openInboxHistory(seq,trigger,{focusReply:!!btn,caseId:row.id.slice(5)});
        else openInboxOperation(document.getElementById(trigger.getAttribute('aria-controls')),trigger);
    }

    function openTargetCase(){
        var hash=location.hash||'';
        var inboxMatch=/^#inbox-([1-9]\d*)$/.exec(hash);
        if(inboxMatch&&ib&&!(histDlg&&histDlg.open)){
            var seq=inboxMatch[1],trigger=ib.querySelector('button[data-inbox-history-seq="'+seq+'"]');
            openInboxHistory(seq,trigger,{readOnly:!trigger});
            return;
        }
        if(!/^#case-\d+$/.test(hash))return;
        var row=document.getElementById(hash.slice(1));
        if(!row||row.closest('.view-swap-loading')||(histDlg&&histDlg.open))return;
        var trigger=row.querySelector('.case-history-trigger');
        if(trigger)trigger.click();
    }
    if(document.addEventListener)document.addEventListener('click',onCaseClick);
    function onGridClick(e){
        var tog=e.target&&e.target.closest?e.target.closest('.panel--queue-main .case-filter-toggle a[href]'):null;
        if(tog){
            if(e.metaKey||e.ctrlKey||e.shiftKey||e.altKey||e.button!==0)return;
            e.preventDefault();
            try{
                var tu=new URL(tog.href,location.href);
                var showAll=tu.searchParams.get('show')==='all';
                var curShow=curSp().get('show')==='all';
                if(showAll===curShow&&(!q||!q.classList.contains('is-loading')))return;
                loadLists({pageSize:curSize(),explicitSize:false,onlyQueue:true,showClosed:showAll});
            }catch(err){location.assign(tog.href);}
            return;
        }
        var a=e.target&&e.target.closest?e.target.closest('.panel--queue-main .inbox-paging a[href],#urgent-banners .inbox-paging a[href]'):null;
        if(!a)return;
        if(e.metaKey||e.ctrlKey||e.shiftKey||e.altKey||e.button!==0)return;
        e.preventDefault();
        try{
            var u=new URL(a.href,location.href);
            var sz=u.searchParams.get('page_size')||curSize();
            loadLists({pageSize:sz,explicitSize:false,onlyQueue:true,queuePages:u.searchParams});
        }catch(err){location.assign(a.href);}
    }
    var histDlg=null,histMeta=null,histBody=null,histReply=null,histFootNote=null,histTrigger=null,histReqId=0,histCtrl=null,
    histSeq=0,histReplying=false,histBatchSeqs='',histBatchSeq='';
    function mkEl(tag,cls,txt){
        var el=document.createElement(tag);
        if(cls)el.className=cls;
        if(txt!==undefined&&txt!==null)el.textContent=String(txt);
        return el;
    }

    function closeHistory(){
        histReqId+=1;
        if(histCtrl){try{histCtrl.abort();}catch(err){}histCtrl=null;}
        if(!histDlg)return;
        if(typeof histDlg.close==='function'&&histDlg.open){histDlg.close();}else{histDlg.removeAttribute('open');}
    }

    function ensureHistoryDialog(){
        if(histDlg)return histDlg;
        if(!document.createElement||!document.body)return null;
        var existing=document.getElementById('inbox-history-dialog');
        if(existing){
            histDlg=existing;
            histMeta=existing.querySelector('.inbox-history-meta');
            histBody=existing.querySelector('.inbox-history-body');
            histReply=existing.querySelector('.inbox-history-reply');
            histFootNote=existing.querySelector('.inbox-history-foot-note');
            return histDlg;
        }
        var dlg=mkEl('dialog','inbox-history-dialog');
        dlg.id='inbox-history-dialog';
        dlg.setAttribute('aria-labelledby','inbox-history-title');
        var shell=mkEl('div','inbox-history-shell');
        var head=mkEl('div','inbox-history-head');
        var hMain=mkEl('div','inbox-history-head-main');
        var title=mkEl('h3','inbox-history-title','对话历史记录');
        title.id='inbox-history-title';
        var meta=mkEl('div','inbox-history-meta');
        hMain.appendChild(title);
        hMain.appendChild(meta);
        var closeX=mkEl('button','inbox-history-close','×');
        closeX.type='button';
        closeX.setAttribute('aria-label','关闭历史记录');
        closeX.addEventListener('click',closeHistory);
        head.appendChild(hMain);
        head.appendChild(closeX);
        var body=mkEl('div','inbox-history-body');
        var replyBox=mkEl('div','inbox-history-reply');
        replyBox.hidden=true;
        var foot=mkEl('div','inbox-history-foot');
        var fNote=mkEl('span','inbox-history-foot-note');
        var fBtn=mkEl('button','button button--quiet button--xs','关闭');
        fBtn.type='button';
        fBtn.addEventListener('click',closeHistory);
        foot.appendChild(fNote);
        foot.appendChild(fBtn);
        shell.appendChild(head);
        shell.appendChild(body);
        shell.appendChild(replyBox);
        shell.appendChild(foot);
        dlg.appendChild(shell);
        dlg.addEventListener('click',function(ev){if(ev.target===dlg)closeHistory();});
        dlg.addEventListener('close',function(){
            histReqId+=1;
            if(histCtrl){try{histCtrl.abort();}catch(err){}histCtrl=null;}
            if(histTrigger&&typeof histTrigger.focus==='function'&&(!document.contains||document.contains(histTrigger))){
                try{histTrigger.focus();}catch(err){}
            }
        });
        document.body.appendChild(dlg);
        histDlg=dlg;
        histMeta=meta;
        histBody=body;
        histReply=replyBox;
        histFootNote=fNote;
        return histDlg;
    }

    function clearNode(node){
        if(!node)return;
        while(node.firstChild)node.removeChild(node.firstChild);
    }

    function safeTone(t){
        return t==='good'||t==='ochre'||t==='urgent'||t==='muted'||t==='special'?t:'muted';
    }

    function appendHiddenField(fm,name,val){
        var inp=document.createElement('input');
        inp.type='hidden';
        inp.name=name;
        inp.value=String(val);
        inp.setAttribute('type','hidden');
        inp.setAttribute('name',name);
        inp.setAttribute('value',String(val));
        fm.appendChild(inp);
    }

    function collectReplyStateParams(){
        var sp=curSp();
        var res=[['view',sp.get('view')||'all'],['show',sp.get('show')==='all'?'all':'open'],['inbox_filter',curFilter()]];
        var sz=curSize();
        if(sz&&sz!=='50')res.push(['page_size',sz]);
        queuePageKeys.forEach(function(k){var page=sp.get(k);if(page&&page!=='1')res.push([k,page]);});
        var ip=curPage();
        if(ip&&ip!=='1')res.push(['inbox_page',ip]);
        return res;
    }

    function setReplyStatus(el,kind,text){
        if(!el)return;
        el.textContent=text||'';
        el.className='inbox-history-reply-status'+(kind==='error'?' is-error':(kind==='ok'?' is-ok':''));
        el.setAttribute('role',kind==='error'?'alert':'status');
    }
    var lbDlg=null,lbImg=null,lbTrigger=null;
    var ALLOWED_REPLY_IMG_TYPES={'image/png':1,'image/jpeg':1,'image/gif':1};
    var MAX_REPLY_IMG_BYTES=10*1024*1024;
    function isSafeMediaUrl(u){
        var s=String(u||'').trim();
        return s.indexOf('/dashboard/media/')===0&&s.indexOf('..')===-1;
    }

    function isSafeHttpUrl(u){
        var s=String(u||'').trim();
        return /^https?:\/\/[^\s<>"']+$/i.test(s);
    }

    function closeLightbox(){
        if(!lbDlg)return;
        if(typeof lbDlg.close==='function'&&lbDlg.open){lbDlg.close();}else{lbDlg.removeAttribute('open');}
    }

    function ensureLightboxDialog(){
        if(lbDlg)return lbDlg;
        if(!document.createElement||!document.body)return null;
        var existing=document.getElementById('media-lightbox-dialog');
        if(existing){
            lbDlg=existing;
            lbImg=existing.querySelector('.media-lightbox-img')||existing.querySelector('img');
            return lbDlg;
        }
        var dlg=mkEl('dialog','media-lightbox-dialog');
        dlg.id='media-lightbox-dialog';
        dlg.setAttribute('aria-label','图片预览');
        var shell=mkEl('div','media-lightbox-shell');
        var closeBtn=mkEl('button','media-lightbox-close','×');
        closeBtn.type='button';
        closeBtn.setAttribute('type','button');
        closeBtn.setAttribute('aria-label','关闭图片预览');
        closeBtn.addEventListener('click',closeLightbox);
        var img=mkEl('img','media-lightbox-img');
        img.alt='图片预览';
        img.setAttribute('alt','图片预览');
        shell.appendChild(closeBtn);
        shell.appendChild(img);
        dlg.appendChild(shell);
        dlg.addEventListener('click',function(ev){if(ev&&ev.target===dlg)closeLightbox();});
        dlg.addEventListener('close',function(){
            if(lbImg){lbImg.removeAttribute('src');lbImg.src='';}
            if(lbTrigger&&typeof lbTrigger.focus==='function'&&(!document.contains||document.contains(lbTrigger))){
                try{lbTrigger.focus();}catch(err){}
            }
            lbTrigger=null;
        });
        document.body.appendChild(dlg);
        lbDlg=dlg;
        lbImg=img;
        return lbDlg;
    }

    function openLightbox(src,triggerEl){
        if(!isSafeMediaUrl(src))return;
        var dlg=ensureLightboxDialog();
        if(!dlg||!lbImg)return;
        lbTrigger=triggerEl||null;
        lbImg.src=src;
        lbImg.setAttribute('src',src);
        if(typeof dlg.showModal==='function'){if(!dlg.open)dlg.showModal();}else{dlg.setAttribute('open','');}
    }

    function isValidReplyImageFile(f){
        if(!f)return {ok:false,msg:'图片格式不支持，请上传 PNG、JPG 或 GIF 图片。'};
        var t=String(f.type||'').toLowerCase();
        var nm=String(f.name||'').toLowerCase();
        var typeOk=Boolean(ALLOWED_REPLY_IMG_TYPES[t])||(!t&&/\.(png|jpe?g|gif)$/.test(nm));
        if(!typeOk)return {ok:false,msg:'图片格式不支持，请上传 PNG、JPG 或 GIF 图片。'};
        if(typeof f.size==='number'&&f.size>MAX_REPLY_IMG_BYTES){
            return {ok:false,msg:'图片文件超过 10MB 上限，请压缩后再试。'};
        }
        return {ok:true,msg:''};
    }

    function parseRemainingQuota(rep){
        if(rep&&typeof rep.remaining_quota==='number'&&isFinite(rep.remaining_quota)){
            return Math.max(0,Math.floor(rep.remaining_quota));
        }
        var b=String((rep&&rep.quota_badge)||'');
        var m=b.match(/(\d+)\s*\/\s*(\d+)/);
        if(m){
            var used=parseInt(m[1],10),lim=parseInt(m[2],10);
            if(isFinite(used)&&isFinite(lim))return Math.max(0,lim-used);
        }
        return 5;
    }

    function formRemainingQuota(fm){
        if(!fm||typeof fm.getAttribute!=='function')return 5;
        var raw=fm.getAttribute('data-remaining-quota');
        if(raw!==null&&raw!==''){
            var n=parseInt(raw,10);
            if(isFinite(n))return Math.max(0,n);
        }
        return 5;
    }
    var MAX_REPLY_IMAGES=5;
    function loadFileThumb(fileObj,imgEl){
        if(!fileObj||!imgEl||typeof window.FileReader!=='function')return;
        try{
            var reader=new window.FileReader();
            reader.onload=function(){
                var res=String(reader.result||'');
                if(res.indexOf('data:image/')===0){imgEl.src=res;imgEl.setAttribute('src',res);}
            };
            reader.readAsDataURL(fileObj);
        }catch(err){}
    }

    function formatReplyFileSize(fileObj){
        return typeof fileObj.size==='number'?Math.max(1,Math.round(fileObj.size/1024))+' KB':'';
    }

    function formatReplyFileLabel(fileObj){
        var szKb=formatReplyFileSize(fileObj);
        return (fileObj.name||'粘贴的图片')+(szKb?' ('+szKb+')':'');
    }
