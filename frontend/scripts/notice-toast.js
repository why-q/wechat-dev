(function(){
    var SVG_NS='http://www.w3.org/2000/svg';
    var SKIP_SEL='section,article,form,.panel,.eval-progress-card,details';
    var dlg=null,iconEl=null,titleEl=null,elapsedEl=null,closeBtn=null,msgEl=null,detailsWrap=null,detailsList=null,
    progWrap=null,progHint=null,footEl=null,queueNote=null,okBtn=null;
    var isLoading=false,queue=[],tickTimer=0,pendingTimer=0,startedAt=0,prevFocus=null,lastSubmitter=null,lastSubmitterAt=0;
    function mk(tag,cls,txt){
        var el=document.createElement(tag);
        if(cls)el.className=cls;
        if(txt!==undefined)el.textContent=String(txt);
        return el;
    }

    function clearNode(node){
        if(!node)return;
        while(node.firstChild)node.removeChild(node.firstChild);
    }

    function buildIcon(kind){
        if(!iconEl)return;
        clearNode(iconEl);
        if(typeof document.createElementNS!=='function'){
            iconEl.textContent=kind==='loading'?'…':(kind==='error'?'!':(kind==='warn'?'!':'✓'));
            return;
        }
        var svg=document.createElementNS(SVG_NS,'svg');
        svg.setAttribute('viewBox','0 0 24 24');
        svg.setAttribute('fill','none');
        svg.setAttribute('stroke','currentColor');
        svg.setAttribute('stroke-width','2');
        svg.setAttribute('stroke-linecap','round');
        svg.setAttribute('stroke-linejoin','round');
        svg.setAttribute('aria-hidden','true');
        if(kind==='loading'){
            svg.setAttribute('class','feedback-spinner-svg');
            var tr=document.createElementNS(SVG_NS,'circle');
            tr.setAttribute('cx','12');
            tr.setAttribute('cy','12');
            tr.setAttribute('r','9');
            tr.setAttribute('opacity','0.22');
            var arc=document.createElementNS(SVG_NS,'path');
            arc.setAttribute('d','M21 12a9 9 0 0 0-9-9');
            svg.appendChild(tr);
            svg.appendChild(arc);
        }else{
            svg.setAttribute('class','feedback-status-svg');
            if(kind==='error'){
                var ec=document.createElementNS(SVG_NS,'circle');
                ec.setAttribute('cx','12');
                ec.setAttribute('cy','12');
                ec.setAttribute('r','9');
                var ep=document.createElementNS(SVG_NS,'path');
                ep.setAttribute('d','M15 9l-6 6M9 9l6 6');
                svg.appendChild(ec);
                svg.appendChild(ep);
            }else if(kind==='warn'){
                var wp=document.createElementNS(SVG_NS,'path');
                wp.setAttribute('d','M12 3.5L2.8 19.5h18.4L12 3.5z');
                var wl=document.createElementNS(SVG_NS,'path');
                wl.setAttribute('d','M12 9.5v4.5M12 17h.01');
                svg.appendChild(wp);
                svg.appendChild(wl);
            }else{
                var sc=document.createElementNS(SVG_NS,'circle');
                sc.setAttribute('cx','12');
                sc.setAttribute('cy','12');
                sc.setAttribute('r','9');
                var sp=document.createElementNS(SVG_NS,'path');
                sp.setAttribute('d','M8.5 12.3l2.4 2.4 4.8-5.1');
                svg.appendChild(sc);
                svg.appendChild(sp);
            }
        }
        iconEl.appendChild(svg);
    }

    function stopTick(){if(tickTimer){clearInterval(tickTimer);tickTimer=0;}}
    function clearPendingTimer(){if(pendingTimer){clearTimeout(pendingTimer);pendingTimer=0;}}
    function isOpen(d){
        return Boolean(d&&(d.open||(typeof d.hasAttribute==='function'&&d.hasAttribute('open'))));
    }

    function openDlg(d){
        if(!d)return;
        if(typeof d.showModal==='function'){
            if(!d.open){try{d.showModal();}catch(e){d.setAttribute('open','');}}
        }
        else{d.setAttribute('open','');}
    }

    function closeDlgRaw(d){
        if(!d)return;
        if(typeof d.close==='function'){
            if(d.open){try{d.close();}catch(e){d.removeAttribute('open');}}
        }
        else{d.removeAttribute('open');}
    }

    function ensureDialog(){
        if(dlg&&dlg.parentNode)return dlg;
        var existing=document.getElementById('dashboard-feedback-dialog');
        if(existing){dlg=existing;return dlg;}
        var host=document.body||document.documentElement;
        if(!host)return null;
        dlg=mk('dialog','feedback-dialog');
        dlg.id='dashboard-feedback-dialog';
        dlg.setAttribute('id','dashboard-feedback-dialog');
        dlg.setAttribute('aria-modal','true');
        dlg.setAttribute('aria-labelledby','dashboard-feedback-title');
        dlg.setAttribute('aria-describedby','dashboard-feedback-body');
        var shell=mk('div','feedback-dialog-shell');
        var head=mk('div','feedback-dialog-head');
        iconEl=mk('div','feedback-dialog-icon');
        iconEl.setAttribute('aria-hidden','true');
        var tw=mk('div','feedback-dialog-title-wrap');
        titleEl=mk('h2','feedback-dialog-title','');
        titleEl.id='dashboard-feedback-title';
        titleEl.setAttribute('id','dashboard-feedback-title');
        elapsedEl=mk('span','feedback-dialog-elapsed','');
        elapsedEl.hidden=true;
        tw.appendChild(titleEl);
        tw.appendChild(elapsedEl);
        closeBtn=mk('button','feedback-dialog-close','×');
        closeBtn.type='button';
        closeBtn.setAttribute('type','button');
        closeBtn.setAttribute('aria-label','关闭提醒');
        head.appendChild(iconEl);
        head.appendChild(tw);
        head.appendChild(closeBtn);
        var body=mk('div','feedback-dialog-body');
        msgEl=mk('p','feedback-dialog-msg','');
        msgEl.id='dashboard-feedback-body';
        msgEl.setAttribute('id','dashboard-feedback-body');
        detailsWrap=mk('div','feedback-dialog-details');
        detailsWrap.hidden=true;
        detailsList=mk('ul','feedback-dialog-detail-list');
        detailsWrap.appendChild(detailsList);
        progWrap=mk('div','feedback-dialog-progress');
        progWrap.hidden=true;
        var pTrack=mk('div','feedback-progress-track');
        pTrack.setAttribute('aria-hidden','true');
        pTrack.appendChild(mk('span','feedback-progress-bar'));
        progHint=mk('p','feedback-progress-hint','完成后将自动弹出处理结果，请稍候…');
        progWrap.appendChild(pTrack);
        progWrap.appendChild(progHint);
        body.appendChild(msgEl);
        body.appendChild(detailsWrap);
        body.appendChild(progWrap);
        footEl=mk('div','feedback-dialog-foot');
        queueNote=mk('span','feedback-dialog-queue-note','');
        queueNote.hidden=true;
        okBtn=mk('button','button feedback-dialog-ok','知道了');
        okBtn.type='button';
        okBtn.setAttribute('type','button');
        footEl.appendChild(queueNote);
        footEl.appendChild(okBtn);
        shell.appendChild(head);
        shell.appendChild(body);
        shell.appendChild(footEl);
        dlg.appendChild(shell);
        closeBtn.addEventListener('click',function(){dismissCurrent();});
        okBtn.addEventListener('click',function(){dismissCurrent();});
        dlg.addEventListener('click',function(e){if(!isLoading&&e&&e.target===dlg)dismissCurrent();});
        dlg.addEventListener('cancel',function(e){
            if(isLoading){
                if(e&&typeof e.preventDefault==='function')e.preventDefault();
                return;
            }
            if(e&&typeof e.preventDefault==='function')e.preventDefault();
            dismissCurrent();
        });
        host.appendChild(dlg);
        return dlg;
    }

    function restoreFocus(){
        var target=prevFocus;
        prevFocus=null;
        if(target&&typeof target.focus==='function'){try{target.focus();}catch(e){}}
    }

    function renderItem(item){
        var d=ensureDialog();
        if(!d)return;
        stopTick();
        isLoading=(item.kind==='loading');
        var details=Array.isArray(item.details)?item.details.filter(function(x){return String(x||'').trim();}):[];
        d.className='feedback-dialog feedback-dialog--'+item.kind+(details.length?' feedback-dialog--rich':'');
        d.setAttribute('role',item.kind==='error'?'alertdialog':'dialog');
        if(isLoading){d.setAttribute('aria-busy','true');}else{d.removeAttribute('aria-busy');}
        buildIcon(item.kind);
        if(titleEl)titleEl.textContent=item.title||'';
        if(msgEl)msgEl.textContent=item.message||'';
        if(detailsWrap&&detailsList){
            clearNode(detailsList);
            if(details.length){
                for(var i=0;i<details.length;i++){detailsList.appendChild(mk('li','',details[i]));}
                detailsWrap.hidden=false;
            }else{detailsWrap.hidden=true;}
        }
        if(progWrap)progWrap.hidden=!isLoading;
        if(closeBtn)closeBtn.hidden=isLoading;
        if(footEl)footEl.hidden=isLoading;
        if(elapsedEl){
            if(isLoading){
                startedAt=Date.now();
                elapsedEl.textContent='已等待 0.0 秒';
                elapsedEl.hidden=false;
                if(progHint)progHint.textContent='完成后将自动弹出处理结果，请稍候…';
                tickTimer=setInterval(function(){
                    var sec=(Date.now()-startedAt)/1000;
                    if(elapsedEl)elapsedEl.textContent=sec<10?('已等待 '+sec.toFixed(1)+' 秒'):('已等待 '+Math.floor(sec)+' 秒');
                    if(progHint&&sec>=10){progHint.textContent='请求仍在处理中（模型调用或索引构建可能需要较长时间），请继续耐心等待…';}
                },200);
            }else{
                elapsedEl.hidden=true;elapsedEl.textContent='';
            }
        }
        if(!isLoading){
            var rem=queue.length;
            if(queueNote){
                if(rem>0){
                    queueNote.textContent='还有 '+rem+' 条提醒';
                    queueNote.hidden=false;
                }
                else{queueNote.textContent='';queueNote.hidden=true;}
            }
            if(okBtn)okBtn.textContent=rem>0?'下一条':'知道了';
        }
        if(!isOpen(d)&&document.activeElement&&document.activeElement!==document.body){prevFocus=document.activeElement;}
        openDlg(d);
        if(!isLoading&&okBtn&&typeof okBtn.focus==='function'){try{okBtn.focus();}catch(e){}}
    }

    function dismissCurrent(){
        if(isLoading)return;
        if(queue.length){renderItem(queue.shift());return;}
        stopTick();
        closeDlgRaw(dlg);
        restoreFocus();
    }

    function closeModal(force){
        clearPendingTimer();
        if(isLoading&&!force)return;
        stopTick();
        isLoading=false;
        queue=[];
        closeDlgRaw(dlg);
        restoreFocus();
    }

    function enqueueResult(kind,title,message,details){
        clearPendingTimer();
        var cleanMsg=String(message||'').trim();
        var cleanTitle=String(title||'').trim()||(kind==='error'?'操作失败':(kind==='warn'?'操作提示':'操作成功'));
        if(!cleanMsg&&!(Array.isArray(details)&&details.length))return;
        var item={kind:kind,title:cleanTitle,message:cleanMsg,details:Array.isArray(details)?details:[]};
        if(isLoading||!isOpen(dlg)){renderItem(item);}else{
            queue.push(item);
            if(queueNote){
                queueNote.textContent='还有 '+queue.length+' 条提醒';
                queueNote.hidden=false;
            }
            if(okBtn)okBtn.textContent='下一条';
        }
    }

    function showLoading(title,desc){
        clearPendingTimer();
        queue=[];
        renderItem({kind:'loading',title:String(title||'').trim()||'正在处理请求',message:String(desc||'').trim()||'正在等待服务器响应，请稍候…',details:[]});
    }

    function parseDetails(raw){
        if(!raw)return [];
        try{var arr=JSON.parse(raw);return Array.isArray(arr)?arr:[];}catch(e){return [];}
    }

    function cleanResultUrl(){
        if(typeof location==='undefined'||typeof history==='undefined'||typeof history.replaceState!=='function'||typeof URL!=='function')return;
        try{
            var u=new URL(location.href);
            if(!u.searchParams.has('result'))return;
            u.searchParams.delete('result');
            u.searchParams.delete('msg');
            u.searchParams.delete('draft_id');
            var clean=u.pathname+(u.searchParams.toString()?('?'+u.searchParams.toString()):'')+(u.hash||'');
            history.replaceState(history.state,'',clean);
            var tn=document.querySelector&&document.querySelector('.theme-switcher input[name="next"]');
            if(tn)tn.value=clean;
        }catch(e){}
    }

    function promote(){
        var mainEl=document.getElementById('main-content');
        if(!mainEl||typeof mainEl.querySelectorAll!=='function')return;
        var nodes=mainEl.querySelectorAll('.form-notice,[data-feedback-modal="1"]');
        if(!nodes||!nodes.length)return;
        var promotedCount=0;
        for(var i=0;i<nodes.length;i++){
            var el=nodes[i];
            if(!el||el.hidden||el.getAttribute('data-promoted-toast')==='1')continue;
            var explicit=el.getAttribute('data-feedback-modal')==='1';
            if(!explicit&&typeof el.closest==='function'&&el.closest(SKIP_SEL))continue;
            var msg=String(el.getAttribute('data-feedback-message')||el.textContent||'').trim();
            var details=parseDetails(el.getAttribute('data-feedback-details')||'');
            if(!msg&&!details.length)continue;
            var rawKind=String(el.getAttribute('data-feedback-kind')||'').toLowerCase();
            var kind=rawKind==='error'||rawKind==='warn'||rawKind==='success'?rawKind:((el.classList&&
            el.classList.contains('form-notice--error'))||el.getAttribute('role')==='alert'?'error':((el.classList&&
            el.classList.contains('form-notice--warn'))?'warn':'success'));
            var ttl=String(el.getAttribute('data-feedback-title')||'').trim();
            el.setAttribute('data-promoted-toast','1');
            if(el.getAttribute('data-feedback-keep')!=='1'){el.hidden=true;}
            enqueueResult(kind,ttl,msg,details);
            promotedCount+=1;
        }
        if(promotedCount>0)cleanResultUrl();
    }

    function resetSubmittingForms(){
        clearPendingTimer();
        if(typeof document.querySelectorAll==='function'){
            var fs=document.querySelectorAll('form[data-feedback-submitting="1"]');
            for(var i=0;i<fs.length;i++)fs[i].removeAttribute('data-feedback-submitting');
        }
        if(isLoading)closeModal(true);
    }

    function btnText(el){
        return String((el&&(el.textContent||el.value))||'').replace(/\s+/g,' ').trim();
    }

    function parseDispositionName(hdr){
        var s=String(hdr||'');
        var mStar=/filename\*=UTF-8''([^;\s]+)/i.exec(s);
        if(mStar&&mStar[1]){try{return decodeURIComponent(mStar[1]);}catch(e){}}
        var mQ=/filename="([^"]+)"/i.exec(s)||/filename=([^;\s]+)/i.exec(s);
        return (mQ&&mQ[1])?mQ[1]:'wechat-support-backup.zip';
    }

    function handleDownloadForm(form,title,desc){
        var action=(form.getAttribute('action')||location.pathname);
        var fd=typeof window.FormData==='function'?new window.FormData(form):null;
        var body=null,headers={'X-Requested-With':'fetch'};
        if(fd&&typeof window.URLSearchParams==='function'){
            var usp=new window.URLSearchParams();
            fd.forEach(function(v,k){if(typeof v==='string')usp.append(k,v);});
            body=usp.toString();
            headers['Content-Type']='application/x-www-form-urlencoded;charset=UTF-8';
        }
        showLoading(title,desc);
        window.fetch(action,{method:'POST',credentials:'same-origin',cache:'no-store',headers:headers,body:body})
        .then(function(res){
            if(!res.ok){
                return res.text().then(function(t){
                    if(res.status===409&&t){
                        form.removeAttribute('data-feedback-submitting');
                        enqueueResult('error','备份导出失败',String(t).trim().slice(0,384),[]);
                        return null;
                    }
                    throw new Error('HTTP '+res.status+(t?('：'+String(t).trim().slice(0,120)):''));
                },function(){throw new Error('HTTP '+res.status);});
            }
            var fname=parseDispositionName(res.headers&&res.headers.get?res.headers.get('content-disposition'):'');
            var rawOmitted=String((res.headers&&res.headers.get?res.headers.get('x-backup-media-truncated'):'')||'').trim();
            var omitted=/^\d+$/.test(rawOmitted)?Number(rawOmitted):NaN;
            return res.blob().then(function(blob){return {blob:blob,fname:fname,omitted:omitted};});
        }).then(function(pack){
            if(!pack)return;
            form.removeAttribute('data-feedback-submitting');
            var url=window.URL.createObjectURL(pack.blob);
            var a=mk('a','');
            a.href=url;
            a.setAttribute('href',url);
            a.setAttribute('download',pack.fname);
            a.style.display='none';
            if(document.body)document.body.appendChild(a);
            if(typeof a.click==='function')a.click();
            if(a.parentNode)a.parentNode.removeChild(a);
            setTimeout(function(){try{window.URL.revokeObjectURL(url);}catch(e){}},5000);
            if(!Number.isSafeInteger(pack.omitted)){
                enqueueResult('warn','备份已下载，图片完整性待核对','无法确认备份文件（'+pack.fname+'）中是否缺少图片。清空历史前，请核对压缩包内的 backup-manifest.json 和图片文件。',[]);
            }else if(pack.omitted>0){
                enqueueResult('warn','备份已下载（部分图片已略过）','备份文件（'+pack.fname+'）中有 '+pack.omitted+' 张图片未打包，可能因超过 64 MB 上限、文件不可读或备份期间历史发生变更。清空历史前请核对并另行留存。',[]);
            }else{
                enqueueResult('success','备份已打包并开始下载','备份文件（'+pack.fname+'）已生成，浏览器已自动开始下载。',[]);
            }
        }).catch(function(err){
            form.removeAttribute('data-feedback-submitting');
            var em=(err&&err.message)?String(err.message):'请检查网络连接后重试。';
            enqueueResult('error','备份导出失败','生成或下载备份压缩包失败（'+em+'）。',[]);
        });
    }

    function onFormSubmit(e){
        if(!e||e.defaultPrevented)return;
        var form=e.target;
        if(!form||!form.tagName||String(form.tagName).toUpperCase()!=='FORM')return;
        var method=String(form.getAttribute('method')||'get').toLowerCase();
        if(method!=='post')return;
        if((form.classList&&form.classList.contains('theme-switcher'))||form.getAttribute('data-no-pending')==='1')return;
        var tgt=String(form.getAttribute('target')||'').trim();
        if(tgt&&tgt!=='_self')return;
        if(form.getAttribute('data-feedback-submitting')==='1'){
            if(typeof e.preventDefault==='function')e.preventDefault();
            return;
        }
        form.setAttribute('data-feedback-submitting','1');
        var sub=e.submitter||((lastSubmitter&&(Date.now()-lastSubmitterAt)<1000&&(lastSubmitter.form===form||
        (typeof lastSubmitter.closest==='function'&&lastSubmitter.closest('form')===form)))?lastSubmitter:null);
        lastSubmitter=null;
        lastSubmitterAt=0;
        var imm=(sub&&sub.getAttribute('data-pending-immediate')==='1')||form.getAttribute('data-pending-immediate')==='1';
        var lbl=btnText(sub);
        var title=(sub&&sub.getAttribute('data-pending-title'))||form.getAttribute('data-pending-title')||(lbl?('正在执行：'+lbl):'正在处理请求');
        var desc=(sub&&sub.getAttribute('data-pending-desc'))||form.getAttribute('data-pending-desc')||'正在等待服务器处理完成，请稍候，期间请勿重复提交或关闭页面。';
        if(form.getAttribute('data-download-submit')==='1'&&typeof window.fetch==='function'&&typeof window.Blob==='function'&&
        window.URL&&typeof window.URL.createObjectURL==='function'){
            if(typeof e.preventDefault==='function')e.preventDefault();
            handleDownloadForm(form,title,desc);
            return;
        }
        if(imm){showLoading(title,desc);}
        else{
            clearPendingTimer();
            pendingTimer=setTimeout(function(){showLoading(title,desc);},220);
        }
    }
    if(typeof document.addEventListener==='function'){
        document.addEventListener('click',function(e){
            var b=e&&e.target&&e.target.closest?e.target.closest('button,input[type="submit"]'):null;
            if(!b)return;
            var tp=String(b.getAttribute('type')||'submit').toLowerCase();
            if(tp==='submit'){lastSubmitter=b;lastSubmitterAt=Date.now();}
        },true);
    }
    if(typeof window!=='undefined'){
        window.__dashboardFeedback={
            showLoading:showLoading,
            showSuccess:function(t,m,d){enqueueResult('success',t,m,d);},
            showWarn:function(t,m,d){enqueueResult('warn',t,m,d);},
            showError:function(t,m,d){enqueueResult('error',t,m,d);},
            close:closeModal,
            promote:promote
        };
        if(typeof window.addEventListener==='function'){
            window.addEventListener('dashboard:content-swapped',promote);
            window.addEventListener('submit',onFormSubmit,false);
            window.addEventListener('pageshow',function(e){if(e&&e.persisted)resetSubmittingForms();});
        }
    }
    promote();
})();
