(function(){
    var liveBtn=null,list=null,emptyBox=null,statusEl=null,expandBtn=null,searchInput=null;
    var liveOn=false,timer=null,inFlight=false,latestId=0,orderMode='desc',pollGen=0;
    function mk(tag,cls,txt){
        var el=document.createElement(tag);
        if(cls)el.className=cls;
        if(txt!==undefined&&txt!==null)el.textContent=String(txt);
        return el;
    }

    function badgeCls(lv){
        if(lv==='error')return 'badge urgent log-level-badge';
        if(lv==='warning')return 'badge ochre log-level-badge';
        if(lv==='info')return 'badge log-badge-info log-level-badge';
        return 'badge muted log-level-badge';
    }

    function buildCorrLink(param,val,label){
        var a=mk('a','log-corr-chip',label);
        a.setAttribute('href','/dashboard/admin/logs?'+encodeURIComponent(param)+'='+encodeURIComponent(String(val))+'&order=asc');
        a.setAttribute('title','追踪 '+label+' 全链路');
        return a;
    }

    function buildEntry(item){
        var lv=String(item.level||'info').toLowerCase();
        if(lv!=='debug'&&lv!=='info'&&lv!=='warning'&&lv!=='error')lv='info';
        var li=mk('li','log-entry log-entry--'+lv+' log-entry--new');
        li.setAttribute('data-log-id',String(item.log_id||''));
        li.setAttribute('data-level',lv);
        var details=mk('details','compact-item');
        details.open=!!expandBtn&&expandBtn.getAttribute('aria-pressed')==='true';
        var summary=mk('summary'),line=mk('span');
        var body=mk('div','compact-body');
        var head=mk('div','log-entry-head');
        var tm=mk('time','log-time',item.time_utc8||item.created_at_utc||'—');
        if(item.created_at_utc){
            tm.setAttribute('datetime',String(item.created_at_utc));
            tm.setAttribute('title',String(item.created_at_utc));
        }
        var badge=mk('span',badgeCls(lv),item.level_badge||lv.toUpperCase());
        var comp=mk('span','log-comp-chip',item.component_label||item.component||'system');
        if(item.component)comp.setAttribute('title',String(item.component));
        var message=item.summary||item.event||'';
        line.appendChild(mk('span',badge.className,badge.textContent));
        line.appendChild(mk('span','',' '+tm.textContent+' · '+comp.textContent+' · '+message));
        summary.appendChild(line);
        details.appendChild(summary);
        head.appendChild(tm);
        head.appendChild(badge);
        head.appendChild(comp);
        if(item.flow_stage){head.appendChild(mk('span','log-flow-pill',item.flow_stage));}
        if(item.duration_ms!==null&&item.duration_ms!==undefined){
            head.appendChild(mk('span','log-duration-chip',Number(item.duration_ms).toLocaleString()+' ms'));
        }
        if(item.event){head.appendChild(mk('code','log-event-code',item.event));}
        body.appendChild(head);
        body.appendChild(mk('p','log-summary',message));
        var meta=mk('div','log-entry-meta');
        var autoTraces={};
        if(item.seq!==null&&item.seq!==undefined){
            meta.appendChild(buildCorrLink('seq',item.seq,'seq #'+item.seq));
            autoTraces['seq:'+item.seq]=1;
        }
        if(item.batch_id!==null&&item.batch_id!==undefined){
            meta.appendChild(buildCorrLink('batch_id',item.batch_id,
            'batch #'+item.batch_id));
            autoTraces['batch:'+item.batch_id]=1;
        }
        if(item.case_id!==null&&item.case_id!==undefined){
            meta.appendChild(buildCorrLink('case_id',item.case_id,
            'case #'+item.case_id));
            autoTraces['case:'+item.case_id]=1;
        }
        if(item.reply_id!==null&&item.reply_id!==undefined){
            meta.appendChild(buildCorrLink('reply_id',item.reply_id,
            'reply #'+item.reply_id));
            autoTraces['reply:'+item.reply_id]=1;
        }
        if(item.trace_id&&!autoTraces[String(item.trace_id)]){
            var tr=buildCorrLink('trace_id',item.trace_id,'trace:'+item.trace_id);
            tr.className='log-corr-chip log-corr-chip--trace';
            meta.appendChild(tr);
        }
        if(meta.childNodes.length){body.appendChild(meta);}
        if(item.detail_json){
            var json=mk('div','log-detail-drawer');
            json.appendChild(mk('span','log-detail-label','详情 JSON'));
            var dc=Number(item.detail_count||0);
            if(dc>0){json.appendChild(mk('span','log-detail-count',dc+' 字段'));}
            json.appendChild(mk('pre','log-json',item.detail_json));
            body.appendChild(json);
        }
        details.appendChild(body);
        li.appendChild(details);
        return li;
    }

    function updateCounts(counts,counts24){
        if(counts){
            ['all','info','debug','warning','error'].forEach(function(k){
                if(counts[k]===undefined)return;
                var n=Number(counts[k]||0);
                var formatted=n.toLocaleString();
                document.querySelectorAll('[data-level-count="'+k+'"]').forEach(function(el){el.textContent=formatted;});
                document.querySelectorAll('[data-tab-count="'+k+'"]').forEach(function(el){el.textContent=formatted;});
            });
        }
        if(counts24){
            ['all','info','debug','warning','error'].forEach(function(k){
                if(counts24[k]===undefined)return;
                var txt='近 24h '+Number(counts24[k]||0).toLocaleString()+' 条';
                document.querySelectorAll('[data-level-24h="'+k+'"]').forEach(function(el){el.textContent=txt;});
            });
        }
    }

    function fmtNow(){
        var d=new Date();
        function p(n){return n<10?'0'+n:String(n);}
        return p(d.getHours())+':'+p(d.getMinutes())+':'+p(d.getSeconds());
    }

    function setLiveUi(on){
        liveOn=on;
        if(!liveBtn)return;
        liveBtn.setAttribute('aria-pressed',on?'true':'false');
        liveBtn.classList.toggle('logs-live-btn--on',on);
        var lbl=liveBtn.querySelector('.logs-live-label');
        if(lbl)lbl.textContent=on?'实时刷新：开（5s）':'实时刷新：关';
        if(!on&&statusEl)statusEl.textContent='';
    }

    function clearTimer(){if(timer){clearTimeout(timer);timer=null;}}
    function scheduleNext(delay){
        clearTimer();
        if(liveOn&&!document.hidden){timer=setTimeout(poll,delay||5000);}
    }

    function poll(){
        if(!liveOn||!liveBtn||document.hidden||inFlight||!window.fetch)return;
        var myGen=pollGen;
        var baseUrl=liveBtn.getAttribute('data-feed-url')||'/dashboard/admin/logs/feed';
        var sep=baseUrl.indexOf('?')>=0?'&':'?';
        var url=baseUrl+sep+'after_id='+encodeURIComponent(String(latestId));
        var nextDelay=5000;
        inFlight=true;
        fetch(url,{credentials:'same-origin',cache:'no-store'})
        .then(function(res){
            if(myGen!==pollGen)return null;
            if(res.status===401||res.status===403){
                setLiveUi(false);
                clearTimer();
                if(statusEl)statusEl.textContent='会话已失效，已暂停实时刷新';
                return null;
            }
            return res.ok?res.json():null;
        })
        .then(function(data){
            if(!data||!liveOn||myGen!==pollGen)return;
            var items=Array.isArray(data.items)?data.items:[];
            var maxItemId=0;
            items.forEach(function(it){
                var lid=parseInt(String((it&&it.log_id)||0),10)||0;
                if(lid>maxItemId)maxItemId=lid;
            });
            var hasMore=data.has_more===true;
            var serverLatestId=parseInt(String(data.latest_log_id||0),10)||0;
            var prevId=latestId;
            var nextId=hasMore?maxItemId:(serverLatestId>maxItemId?serverLatestId:maxItemId);
            if(nextId>latestId){
                latestId=nextId;
                liveBtn.setAttribute('data-latest-id',String(latestId));
            }
            if(hasMore&&latestId>prevId){nextDelay=250;}
            updateCounts(data.counts_by_level,data.counts_24h);
            var added=0;
            if(list&&items.length){
                items.forEach(function(it){
                    if(!it)return;
                    var lidNum=parseInt(String(it.log_id||'0'),10)||0;
                    if(lidNum&&list.querySelector('[data-log-id="'+lidNum+'"]'))return;
                    var node=buildEntry(it);
                    if(orderMode==='asc'){list.appendChild(node);}else{list.insertBefore(node,list.firstChild);}
                    added+=1;
                });
                if(added>0){
                    while(list.children.length>500){
                        list.removeChild(orderMode==='asc'?list.firstChild:list.lastChild);
                    }
                    if(emptyBox)emptyBox.hidden=true;
                    list.hidden=false;
                }
            }
            if(statusEl){
                statusEl.textContent=added>0?('刚刚新增 '+added+' 条 · '+fmtNow()):('实时监听中 · '+fmtNow());
            }
        })
        .catch(function(){
            if(statusEl&&liveOn&&myGen===pollGen)statusEl.textContent='刷新失败，将在 5 秒后重试';
        })
        .finally(function(){
            if(myGen!==pollGen)return;
            inFlight=false;
            scheduleNext(nextDelay);
        });
    }

    function bindDom(){
        pollGen+=1;
        clearTimer();
        inFlight=false;
        liveBtn=document.getElementById('logs-live-toggle');
        list=document.getElementById('logs-list');
        emptyBox=document.getElementById('logs-empty');
        statusEl=document.getElementById('logs-live-status');
        expandBtn=document.getElementById('logs-expand-all');
        searchInput=document.getElementById('logs-search-input');
        latestId=liveBtn?(parseInt(liveBtn.getAttribute('data-latest-id')||'0',10)||0):0;
        orderMode=liveBtn&&liveBtn.getAttribute('data-order')==='asc'?'asc':'desc';
        if(liveBtn){
            liveBtn.addEventListener('click',function(){
                if(liveOn){
                    pollGen+=1;inFlight=false;setLiveUi(false);clearTimer();
                }else{setLiveUi(true);poll();}
            });
            if(liveOn){setLiveUi(true);scheduleNext(500);}
        }
        if(expandBtn){
            expandBtn.addEventListener('click',function(){
                var next=expandBtn.getAttribute('aria-pressed')!=='true';
                expandBtn.setAttribute('aria-pressed',next?'true':'false');
                expandBtn.textContent=next?'收起全部详情':'展开全部详情';
                document.querySelectorAll('#logs-list details.compact-item').forEach(function(d){d.open=next;});
            });
        }
    }
    document.addEventListener('visibilitychange',function(){
        if(!liveOn)return;
        if(document.hidden){clearTimer();}else{poll();}
    });
    document.addEventListener('keydown',function(e){
        if(!searchInput||e.key!=='/'||e.ctrlKey||e.metaKey||e.altKey)return;
        var active=document.activeElement;
        var tag=active&&active.tagName?active.tagName.toUpperCase():'';
        if(tag==='INPUT'||tag==='TEXTAREA'||tag==='SELECT'||(active&&active.isContentEditable))return;
        e.preventDefault();
        searchInput.focus();
        if(typeof searchInput.select==='function')searchInput.select();
    });
    if(typeof window!=='undefined'&&window.addEventListener)window.addEventListener('dashboard:content-swapped',bindDom);
    bindDom();
})();
