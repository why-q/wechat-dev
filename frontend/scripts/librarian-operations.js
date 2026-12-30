    function openInboxHistory(seq,triggerEl,opts){
        opts=opts||{};
        var seqNum=parseInt(String(seq||''),10);
        if(!isFinite(seqNum)||seqNum<1)return;
        var dlg=ensureHistoryDialog();
        if(!dlg)return;
        if(dlg.stopReaderWatch)dlg.stopReaderWatch();
        histSeq=seqNum;
        histCaseId=opts.caseId||'';
        if(!opts.keepOpen){
            var groupRow=!histCaseId&&triggerEl&&triggerEl.closest?triggerEl.closest('li.case-row--compact[data-inbox-seq]'):null;
            histBatchSeqs=groupRow?groupRow.getAttribute('data-batch-seqs')||'':'';
            histBatchSeq=groupRow?(groupRow.getAttribute('data-session-batch-seq')||groupRow.getAttribute('data-inbox-seq')||''):'';
            histReplying=false;
            histTrigger=triggerEl||null;
            clearNode(histMeta);
            clearNode(histBody);
            clearNode(histReply);
            if(histReply)histReply.hidden=true;
            if(histFootNote)histFootNote.textContent='';
            histBody.appendChild(mkEl('p','inbox-history-state','正在加载历史记录…'));
            if(typeof dlg.showModal==='function'){if(!dlg.open)dlg.showModal();}else{dlg.setAttribute('open','');}
        }
        histReqId+=1;
        var myHId=histReqId;
        if(histCtrl){try{histCtrl.abort();}catch(err){}}
        histCtrl=window.AbortController?new AbortController():null;
        var fetchOpts={credentials:'same-origin',cache:'no-store',headers:{'X-Requested-With':'fetch'}};
        if(histCtrl)fetchOpts.signal=histCtrl.signal;
        fetch('/dashboard/librarian/inbox/'+encodeURIComponent(String(seqNum))+'/history?scope=session',fetchOpts)
        .then(function(res){
            if(res.status===404){return {__err:'未找到该消息的历史记录，请刷新列表后重试。'};}
            if(res.status===401||res.status===403){return {__err:'登录状态已过期，请刷新页面后重试。'};}
            if(!res.ok)throw new Error('http '+res.status);
            return res.json();
        })
        .then(function(data){
            if(myHId!==histReqId)return;
            if(data&&data.__err){
                clearNode(histBody);
                clearNode(histReply);
                if(histReply)histReply.hidden=true;
                histBody.appendChild(mkEl('p','inbox-history-state',data.__err));
                return;
            }
            renderHistoryData(data,opts);
        })
        .catch(function(err){
            if(err&&err.name==='AbortError')return;
            if(myHId!==histReqId)return;
            if(opts.keepOpen)return;
            clearNode(histBody);
            clearNode(histReply);
            if(histReply)histReply.hidden=true;
            var box=mkEl('div','inbox-history-error');
            box.appendChild(mkEl('p','inbox-history-state','历史记录加载失败，请稍后重试。'));
            var retry=mkEl('button','button button--quiet button--xs','重新加载');
            retry.type='button';
            retry.addEventListener('click',function(){openInboxHistory(seqNum,histTrigger,opts);});
            box.appendChild(retry);
            histBody.appendChild(box);
        });
    }
    function openInboxOperation(dlg,trigger){
        if(!dlg||dlg.open)return;
        trigger.focus();
        dlg.showModal();
        var fm=dlg.querySelector('form');
        if(fm){
            dlg.addEventListener('close',function(){
                if(dlg.open)return;
                fm.reset();
                if(fm.classList.contains('reply-form')){
                    fm._replyImages=[];
                    syncInlineReplyForm(fm);
                    var fill=fm.querySelector('[data-fill-template]');
                    if(fill)fill.disabled=true;
                }
            },{once:true});
        }
        var ta=dlg.querySelector('textarea[name="reply_text"]');
        if(ta){
            addTemplatePicker(fm,ta,function(){syncInlineReplyForm(fm);});
            ta.focus();
            var list=mkEl('ol','inbox-history-list');
            fm.parentNode.insertBefore(list,fm);
            watchReaderMessages(dlg,fm,list,list,0,fm.action.split('/').slice(-2)[0],null);
        }
    }
    function handleOperation(target){
        var operation=target.closest('button.inbox-operation-trigger');
        if(operation){
            var menu=operation.closest('.inbox-operations-list');
            if(menu)menu.hidePopover();
            openInboxOperation(document.getElementById(operation.getAttribute('aria-controls')),menu?menu.previousElementSibling:operation);
            return true;
        }
        var closeOperation=target.closest('button[data-close-inbox-operation]');
        if(closeOperation)closeOperation.closest('dialog.inbox-operation-dialog').close();
        return !!closeOperation;
    }
    function onInboxClick(e){
        if(!ib||!e.target||!e.target.closest||handleOperation(e.target))return;
        var fillBtn=e.target.closest('button[data-fill-shadow]');
        if(fillBtn&&ib.contains(fillBtn)){
            var row=fillBtn.closest('[data-session-batch-seq]')||fillBtn.closest('li.case-row');
            var card=fillBtn.closest('.inbox-auto-reply');
            var body=card&&card.querySelector('.inbox-auto-reply-body');
            if(row&&body)openInboxHistory(row.getAttribute('data-session-batch-seq')||row.getAttribute('data-inbox-seq'),fillBtn,{focusReply:true,draft:body.textContent});
            return;
        }
        var a=e.target&&e.target.closest?e.target.closest('a[data-inbox-filter],.inbox-paging a[href]'):null;
        if(!a||!ib.contains(a)){
            var hBtn=e.target&&e.target.closest?e.target.closest('button[data-inbox-history-seq]'):null;
            if(hBtn&&ib.contains(hBtn)){
                if(e.metaKey||e.ctrlKey||e.shiftKey||e.altKey||e.button!==0)return;
                e.preventDefault();
                openInboxHistory(hBtn.getAttribute('data-inbox-history-seq'),hBtn,{focusReply:hBtn.hasAttribute('data-history-reply')});
                return;
            }
            var hRow=e.target&&e.target.closest?e.target.closest('li.case-row--compact[data-inbox-seq]'):null;
            if(hRow&&ib.contains(hRow)){
                if(e.metaKey||e.ctrlKey||e.shiftKey||e.altKey||e.button!==0)return;
                if(e.target.closest('a,button,summary,details,dialog,form,input,textarea,select,label,[popover],[data-media-full],.inbox-auto-reply-actions,.inbox-remediation-actions'))return;
                var selText=window.getSelection?String(window.getSelection()):'';
                if(selText&&selText.trim())return;
                openInboxHistory(hRow.getAttribute('data-inbox-seq'),hRow.querySelector('button[data-inbox-history-seq]')||hRow);
            }
            return;
        }
        if(e.metaKey||e.ctrlKey||e.shiftKey||e.altKey||e.button!==0)return;
        e.preventDefault();
        var isFilter=a.hasAttribute('data-inbox-filter');
        var prevFilter=curFilter(),prevBefore=curBefore(),prevPage=curPage();
        var targetFilter,targetBefore='',targetPage='',targetSize=curSize();
        if(isFilter){
            targetFilter=normFilter(a.getAttribute('data-inbox-filter'));
            if(targetFilter===prevFilter&&!prevBefore&&!prevPage&&!ib.classList.contains('is-loading'))return;
        }else{
            try{
                var u=new URL(a.href,location.href);
                targetFilter=normFilter(u.searchParams.get('inbox_filter'));
                targetBefore=u.searchParams.get('before')||'';
                targetPage=u.searchParams.get('inbox_page')||'';
                targetSize=u.searchParams.get('page_size')||targetSize;
            }catch(err){location.assign(a.href);return;}
        }
        var urls=buildUrls(targetFilter,targetBefore,targetPage,targetSize);
        if(isFilter){
            ib.querySelectorAll('a[data-inbox-filter]').forEach(function(btn){
                if(btn.getAttribute('data-inbox-filter')===targetFilter)btn.setAttribute('aria-current','true');
                else btn.removeAttribute('aria-current');
            });
        }
        if(history.replaceState)history.replaceState(null,'',urls.pageUrl);
        syncLinks(targetFilter);
        reqId+=1;
        var myId=reqId;
        if(ctrl){try{ctrl.abort();}catch(err){}ctrl=null;}
        var returningToLatest=(prevBefore||prevPage)&&!targetBefore&&!targetPage;
        var hit=returningToLatest?null:cache[urls.key];
        if(hit){
            swapFragment(hit.html,targetFilter);
            if(Date.now()-hit.ts<15000)return;
        }else{
            if(isFilter&&!prevBefore&&!prevPage){
                if(targetFilter==='unreplied'){
                    ib.querySelectorAll('li[data-auto-replied="1"],li[data-ignored="1"],li[data-auto-handled="1"]').forEach(function(li){li.hidden=true;});
                }else if(targetFilter==='hide_replied'){
                    ib.querySelectorAll('li[data-auto-replied="1"],li[data-staff-replied="1"],li[data-ignored="1"],li[data-handled="1"]').forEach(function(li){li.hidden=true;});
                }
            }
            ib.classList.add('is-loading');
            ib.setAttribute('aria-busy','true');
        }
        ctrl=window.AbortController?new AbortController():null;
        var opts={credentials:'same-origin',cache:'no-store',headers:{'X-Requested-With':'fetch'}};
        if(ctrl)opts.signal=ctrl.signal;
        fetch(urls.fragUrl,opts).then(function(res){
            if(!res.ok)throw new Error('http '+res.status);
            return res.text();
        }).then(function(html){
            if(myId!==reqId)return;
            cache[urls.key]={html:html,ts:Date.now()};
            if(!swapFragment(html,targetFilter))location.assign(urls.pageUrl);
        }).catch(function(err){
            if(err&&err.name==='AbortError')return;
            if(myId!==reqId)return;
            if(ib){
                ib.classList.remove('is-loading');
                ib.removeAttribute('aria-busy');
            }
            if(!hit)location.assign(urls.pageUrl);
        });
    }
    var autoTimer=null,autoInFlight=false,autoStopped=false,lastAutoAt=0,autoGen=0,autoCtrl=null;
    function scheduleAuto(){
        if(autoStopped)return;
        if(autoTimer){clearTimeout(autoTimer);autoTimer=null;}
        if(document.hidden)return;
        autoTimer=setTimeout(autoRefresh,10000);
    }
    function autoRefresh(){
        if(autoStopped||autoInFlight||document.hidden)return;
        var sp=curSp(),v=sp.get('view')||'all';
        if(v==='feedback'){scheduleAuto();return;}
        var sh=sp.get('show')||'',f=curFilter(),sz=clampSize(curSize());
        var ip=curPage(),bf=curBefore();
        var onlyQ=v==='cases',onlyI=v==='inbox';
        var qBusy=onlyI||!q||isPanelBusy(q);
        var iBusy=onlyQ||!ib||isPanelBusy(ib);
        var uBusy=onlyI||!ubWrap||isPanelBusy(ubWrap);
        if(qBusy&&iBusy&&uBusy){scheduleAuto();return;}
        var fp=new URLSearchParams();
        if(v&&v!=='all')fp.set('view',v);
        if(sh==='all')fp.set('show','all');
        if(f!=='all')fp.set('inbox_filter',f);
        if(sz!==50)fp.set('page_size',String(sz));
        copyQueuePages(sp,fp);
        if(bf)fp.set('before',bf);else if(ip&&ip!=='1')fp.set('inbox_page',ip);
        if(onlyQ)fp.set('only','queue');else if(onlyI)fp.set('only','inbox');
        var url='/dashboard/librarian/lists-fragment'+(fp.toString()?'?'+fp.toString():'');
        var myAutoGen=autoGen,myListReqId=listReqId,search=location.search;
        if(autoCtrl){try{autoCtrl.abort();}catch(err){}}
        autoCtrl=window.AbortController?new AbortController():null;
        var aOpts={credentials:'same-origin',cache:'no-store',headers:{'X-Requested-With':'fetch'}};
        if(autoCtrl)aOpts.signal=autoCtrl.signal;
        autoInFlight=true;
        lastAutoAt=Date.now();
        fetch(url,aOpts)
        .then(function(res){
            if(myAutoGen!==autoGen)return null;
            if(res.status===401||res.status===403){autoStopped=true;return null;}
            return res.ok?res.json():null;
        })
        .then(function(data){
            if(myAutoGen!==autoGen||myListReqId!==listReqId||search!==location.search||!data||typeof data!=='object')return;
            if(!onlyI){
                syncQueuePages(data);
                if(typeof data.open_total==='number')syncCasesCount(data.open_total);
                if(typeof data.urgent_html==='string')swapUrgentBanners(data.urgent_html,true);
                if(data.queue_html&&q&&!isPanelBusy(q)&&data.queue_html!==lastQueueHtml){
                    swapQueuePanel(data.queue_html,true);
                }
            }
            if(!onlyQ&&data.inbox_html&&ib&&!isPanelBusy(ib)){
                cache[cacheKey(f,bf,ip,String(sz))]={html:data.inbox_html,ts:Date.now()};
                if(data.inbox_html!==lastInboxHtml){
                    swapFragment(data.inbox_html,f,true);
                }
            }
        })
        .catch(function(){})
        .then(function(){
            if(myAutoGen!==autoGen)return;
            autoInFlight=false;
            autoCtrl=null;
            scheduleAuto();
        });
    }
    function bindDom(){
        queryDom();
        queueDirty=false;
        reqId+=1;
        if(ctrl){try{ctrl.abort();}catch(err){}ctrl=null;}
        if(enterTimer){clearTimeout(enterTimer);enterTimer=0;}
        listReqId+=1;
        if(listCtrl){try{listCtrl.abort();}catch(err){}listCtrl=null;}
        if(qEnterTimer){clearTimeout(qEnterTimer);qEnterTimer=0;}
        autoGen+=1;
        if(autoCtrl){try{autoCtrl.abort();}catch(err){}autoCtrl=null;}
        if(autoTimer){clearTimeout(autoTimer);autoTimer=null;}
        autoInFlight=false;
        histTrigger=null;
        closeHistory();
        lbTrigger=null;
        closeLightbox();
        cache=Object.create(null);
        listsCache=Object.create(null);
        lastQueueHtml=null;
        lastInboxHtml=null;
        lastUrgentHtml=null;
        if(q){
            var pages={};
            queuePageKeys.forEach(function(k){
                var attr='data-'+k.replace('_','-'),el=document.querySelector('['+attr+']');
                pages[k]=el?Number(el.getAttribute(attr)):1;
                if(k==='closed_page'&&el)pages.show_closed=true;
            });
            syncQueuePages(pages);
        }
        bindViewTabs();
        if(ib)cache[cacheKey(curFilter(),curBefore(),curPage(),curSize())]={html:ib.innerHTML,ts:Date.now()};
        if(psCtrl&&!psCtrl._libBound){
            psCtrl._libBound=true;
            psCtrl.addEventListener('click',onPsClick);
            var psForm=psCtrl.querySelector('.page-size-form');
            if(psForm&&!psForm._libBound){
                psForm._libBound=true;
                psForm.addEventListener('submit',function(e){
                    e.preventDefault();
                    var inp=psForm.querySelector('input[name="page_size"]');
                    loadLists({pageSize:inp?inp.value:'50',explicitSize:true});
                });
            }
        }
        if(grid&&!grid._libBound){
            grid._libBound=true;
            grid.addEventListener('click',onGridClick);
        }
        if(ubWrap&&!ubWrap._libBound){
            ubWrap._libBound=true;
            ubWrap.addEventListener('click',onGridClick);
        }
        if(ib&&!ib._libBound){
            ib._libBound=true;
            ib.addEventListener('click',onInboxClick);
            ib.addEventListener('submit',function(e){
                var fm=e.target;
                if(!fm.querySelector('input[name="view"]'))return;
                var p=curSp();
                queuePageKeys.forEach(function(k){
                    var page=p.get(k)||'1',inp=fm.querySelector('input[name="'+k+'"]');
                    if(inp)inp.value=page;else if(page!=='1')appendHiddenField(fm,k,page);
                });
            });
        }
        openTargetCase();
        scheduleAuto();
    }
    if(document.addEventListener)document.addEventListener('visibilitychange',function(){
        if(document.hidden){if(autoTimer){clearTimeout(autoTimer);autoTimer=null;}return;}
        if(!autoStopped&&(Date.now()-lastAutoAt)>5000)autoRefresh();else scheduleAuto();
    });
    if(window.addEventListener){
        window.addEventListener('dashboard:new-messages',function(){
            if(!autoStopped&&!document.hidden)autoRefresh();
        });
        window.addEventListener('dashboard:content-swapped',bindDom);
        window.addEventListener('hashchange',openTargetCase);
    }
    bindDom();
})();
