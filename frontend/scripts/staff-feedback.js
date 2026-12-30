(function(){
    var MAX_FILES=6,MAX_VIDEOS=2;
    var MAX_IMG_BYTES=10*1024*1024,MAX_VID_BYTES=50*1024*1024,MAX_DOC_BYTES=10*1024*1024,MAX_TOTAL_BYTES=80*1024*1024;
    var MAX_REC_SECONDS=180,MAX_REC_BYTES=48*1024*1024;
    var IMG_MIMES={'image/png':1,'image/jpeg':1,'image/gif':1,'image/webp':1};
    var VID_MIMES={'video/mp4':1,'video/webm':1,'video/quicktime':1,'video/x-matroska':1};
    var DOC_EXTS=/\.(pdf|txt|log|md|csv|json)$/i;
    var IMG_EXTS=/\.(png|jpe?g|gif|webp)$/i;
    var VID_EXTS=/\.(mp4|webm|mov|mkv)$/i;
    var ROUTE_LABELS={
        '/dashboard/librarian':'馆员工作台',
        '/dashboard/announcements':'公告板',
        '/dashboard/admin':'服务总览',
        '/dashboard/flow':'分流航图',
        '/dashboard/admin/monitor':'服务监控',
        '/dashboard/admin/logs':'运行日志',
        '/dashboard/presets':'模板与词库',
        '/dashboard/admin/rag':'知识与规则',
        '/dashboard/eval':'评测工作台',
        '/dashboard/admin/models':'模型配置',
        '/dashboard/admin/users':'账号权限',
        '/dashboard/account/password':'修改密码'
    };
    var pendingEntries=[];
    var recState={active:false,recorder:null,stream:null,chunks:[],bytes:0,startedAt:0,timer:0,cancelled:false,mime:''};
    var lbDlg=null,lbImg=null,lbTrigger=null;
    var globalBound=false;
    function mk(tag,cls,txt){
        var el=document.createElement(tag);
        if(cls)el.className=cls;
        if(txt!==undefined&&txt!==null)el.textContent=String(txt);
        return el;
    }

    function clearNode(node){
        if(!node)return;
        while(node.firstChild)node.removeChild(node.firstChild);
    }

    function fmtSize(n){
        var b=Math.max(0,Number(n)||0);
        if(b<1024)return b+' B';
        if(b<1024*1024)return Math.max(1,Math.round(b/1024))+' KB';
        return (b/(1024*1024)).toFixed(1)+' MB';
    }

    function fmtClock(sec){
        var s=Math.max(0,Math.floor(sec));
        var m=Math.floor(s/60),r=s%60;
        return (m<10?'0':'')+m+':'+(r<10?'0':'')+r;
    }

    function revokeEntry(en){
        if(en&&en.url&&typeof URL!=='undefined'&&typeof URL.revokeObjectURL==='function'){
            try{URL.revokeObjectURL(en.url);}catch(e){}
        }
    }

    function clearAllEntries(){
        pendingEntries.forEach(revokeEntry);
        pendingEntries=[];
    }

    function classifyFile(file){
        if(!file)return {ok:false,msg:'附件无效。'};
        var mime=String(file.type||'').split(';')[0].trim().toLowerCase();
        var name=String(file.name||'');
        var size=typeof file.size==='number'?file.size:0;
        if(size<=0)return {ok:false,msg:'不能上传空文件：'+(name||'未命名')};
        var kind='';
        if(IMG_MIMES[mime]||(!mime&&IMG_EXTS.test(name))){kind='image';}
        else if(VID_MIMES[mime]||(!mime&&VID_EXTS.test(name))){kind='video';}
        else if(mime==='application/pdf'||DOC_EXTS.test(name)){kind='file';}
        else{return {ok:false,msg:'不支持的格式：'+(name||mime||'未知文件')};}
        var lim=kind==='video'?MAX_VID_BYTES:(kind==='image'?MAX_IMG_BYTES:MAX_DOC_BYTES);
        if(size>lim){
            var mb=Math.round(lim/(1024*1024));
            return {ok:false,msg:(name||'文件')+' 超过 '+mb+'MB 上限。'};
        }
        return {ok:true,kind:kind};
    }

    function addIncomingFiles(filesLike){
        var incoming=Array.prototype.slice.call(filesLike||[]);
        if(!incoming.length)return '';
        var errMsg='';
        var curTotal=pendingEntries.reduce(function(acc,e){return acc+(e.file.size||0);},0);
        var curVideos=pendingEntries.filter(function(e){return e.kind==='video';}).length;
        for(var i=0;i<incoming.length;i++){
            var f=incoming[i];
            var chk=classifyFile(f);
            if(!chk.ok){errMsg=chk.msg;continue;}
            if(pendingEntries.length>=MAX_FILES){errMsg='最多只能添加 '+MAX_FILES+' 个附件。';break;}
            if(chk.kind==='video'&&curVideos>=MAX_VIDEOS){errMsg='最多只能添加 '+MAX_VIDEOS+' 段视频。';continue;}
            if(curTotal+(f.size||0)>MAX_TOTAL_BYTES){errMsg='附件总大小不能超过 80MB。';continue;}
            var objUrl=(typeof URL!=='undefined'&&typeof URL.createObjectURL==='function')?URL.createObjectURL(f):'';
            pendingEntries.push({file:f,kind:chk.kind,url:objUrl});
            curTotal+=(f.size||0);
            if(chk.kind==='video')curVideos+=1;
        }
        return errMsg;
    }

    function isSafeLightboxSrc(src){
        var s=String(src||'').trim();
        if(!s||s.indexOf('..')!==-1)return false;
        return s.indexOf('/dashboard/staff-feedback/attachments/')===0||s.indexOf('blob:')===0;
    }

    function closeLightbox(){
        if(!lbDlg)return;
        if(typeof lbDlg.close==='function'&&lbDlg.open){lbDlg.close();}
        else{lbDlg.removeAttribute('open');}
    }

    function ensureLightbox(){
        if(lbDlg)return lbDlg;
        if(!document.createElement||!document.body)return null;
        var existing=document.getElementById('sfb-lightbox-dialog');
        if(existing){
            lbDlg=existing;
            lbImg=existing.querySelector('.media-lightbox-img')||existing.querySelector('img');
            return lbDlg;
        }
        var d=mk('dialog','media-lightbox-dialog');
        d.id='sfb-lightbox-dialog';
        d.setAttribute('aria-label','附件图片预览');
        var shell=mk('div','media-lightbox-shell');
        var closeB=mk('button','media-lightbox-close','×');
        closeB.type='button';
        closeB.setAttribute('type','button');
        closeB.setAttribute('aria-label','关闭预览');
        closeB.addEventListener('click',closeLightbox);
        var img=mk('img','media-lightbox-img');
        img.alt='反馈截图预览';
        img.setAttribute('alt','反馈截图预览');
        shell.appendChild(closeB);
        shell.appendChild(img);
        d.appendChild(shell);
        d.addEventListener('click',function(ev){if(ev&&ev.target===d)closeLightbox();});
        d.addEventListener('close',function(){
            if(lbImg){lbImg.removeAttribute('src');lbImg.src='';}
            if(lbTrigger&&typeof lbTrigger.focus==='function'&&(!document.contains||document.contains(lbTrigger))){
                try{lbTrigger.focus();}catch(err){}
            }
            lbTrigger=null;
        });
        document.body.appendChild(d);
        lbDlg=d;
        lbImg=img;
        return lbDlg;
    }

    function openLightbox(src,trigger){
        if(!isSafeLightboxSrc(src))return;
        var d=ensureLightbox();
        if(!d||!lbImg)return;
        lbTrigger=trigger||null;
        lbImg.src=src;
        lbImg.setAttribute('src',src);
        if(typeof d.showModal==='function'){if(!d.open)d.showModal();}else{d.setAttribute('open','');}
    }

    function stopStreamTracks(stream){
        if(!stream||typeof stream.getTracks!=='function')return;
        stream.getTracks().forEach(function(t){try{t.stop();}catch(e){}});
    }

    function pickRecorderMime(){
        if(typeof window.MediaRecorder==='undefined')return '';
        if(typeof window.MediaRecorder.isTypeSupported!=='function')return 'video/webm';
        var candidates=['video/webm;codecs=vp9','video/webm;codecs=vp8','video/mp4','video/webm'];
        for(var i=0;i<candidates.length;i++){
            try{
                if(window.MediaRecorder.isTypeSupported(candidates[i]))return candidates[i];
            }catch(e){}
        }
        return '';
    }

    function updateRecUi(timerEl,sizeEl){
        var elapsed=(Date.now()-recState.startedAt)/1000;
        if(timerEl)timerEl.textContent=fmtClock(elapsed);
        if(sizeEl)sizeEl.textContent=fmtSize(recState.bytes);
    }

    function finishRecording(cancel){
        if(!recState.active)return;
        recState.cancelled=Boolean(cancel);
        if(recState.timer){clearInterval(recState.timer);recState.timer=0;}
        var rec=recState.recorder;
        if(rec&&rec.state&&rec.state!=='inactive'){
            try{rec.stop();}catch(e){stopStreamTracks(recState.stream);recState.active=false;}
        }else{
            stopStreamTracks(recState.stream);
            recState.active=false;
        }
    }

    function bindPage(){
        var form=document.getElementById('sfb-submit-form');
        if(!form||form.getAttribute('data-sfb-bound')==='1')return;
        form.setAttribute('data-sfb-bound','1');
        var ta=document.getElementById('sfb-content-textarea');
        var ctxInp=form.querySelector('input[name="page_context"]');
        var fileInp=document.getElementById('sfb-file-input');
        var dropzone=document.getElementById('sfb-dropzone');
        var recBtn=document.getElementById('sfb-record-btn');
        var recAudioChk=document.getElementById('sfb-record-audio');
        var recAudioOpt=document.getElementById('sfb-audio-opt');
        var recBar=document.getElementById('sfb-rec-bar');
        var recTimer=document.getElementById('sfb-rec-timer');
        var recSize=document.getElementById('sfb-rec-size');
        var recStop=document.getElementById('sfb-rec-stop');
        var recCancel=document.getElementById('sfb-rec-cancel');
        var prevWrap=document.getElementById('sfb-preview-wrap');
        var prevSummary=document.getElementById('sfb-preview-summary');
        var prevList=document.getElementById('sfb-preview-list');
        var clearBtn=document.getElementById('sfb-clear-files');
        var progWrap=document.getElementById('sfb-upload-progress');
        var progBar=document.getElementById('sfb-upload-bar');
        var progLbl=document.getElementById('sfb-upload-label');
        var errEl=document.getElementById('sfb-form-error');
        var submitBtn=document.getElementById('sfb-submit-btn');
        var origBtnText=submitBtn?submitBtn.textContent:'发送给管理员';
        var submitting=false;
        function setError(msg){if(errEl)errEl.textContent=msg||'';}
        function renderPreviews(){
            if(!prevWrap||!prevList)return;
            clearNode(prevList);
            if(!pendingEntries.length){
                prevWrap.hidden=true;
                if(prevSummary)prevSummary.textContent='';
                return;
            }
            prevWrap.hidden=false;
            var tot=pendingEntries.reduce(function(acc,e){return acc+(e.file.size||0);},0);
            if(prevSummary)prevSummary.textContent='待提交附件 '+pendingEntries.length+'/'+MAX_FILES+'（共 '+fmtSize(tot)+'）';
            pendingEntries.forEach(function(en,idx){
                var card=mk('div','sfb-preview-card sfb-preview-card--'+en.kind);
                if(en.kind==='image'&&en.url){
                    var thumbBtn=mk('button','sfb-preview-thumb-btn');
                    thumbBtn.type='button';
                    thumbBtn.setAttribute('type','button');
                    thumbBtn.setAttribute('data-full-src',en.url);
                    var img=mk('img','sfb-preview-img');
                    img.src=en.url;
                    img.alt=en.file.name||'待上传截图';
                    thumbBtn.appendChild(img);
                    card.appendChild(thumbBtn);
                }else if(en.kind==='video'&&en.url){
                    var vid=mk('video','sfb-preview-video');
                    vid.controls=true;
                    vid.preload='metadata';
                    vid.playsInline=true;
                    vid.src=en.url;
                    card.appendChild(vid);
                }else{
                    card.appendChild(mk('div','sfb-preview-doc-badge','DOC'));
                }
                var meta=mk('div','sfb-preview-meta');
                var nm=mk('span','sfb-preview-name',en.file.name||'附件');
                nm.title=en.file.name||'附件';
                meta.appendChild(nm);
                meta.appendChild(mk('span','sfb-preview-size',fmtSize(en.file.size)));
                var rm=mk('button','sfb-preview-remove','×');
                rm.type='button';
                rm.setAttribute('type','button');
                rm.setAttribute('data-remove-idx',String(idx));
                rm.setAttribute('aria-label','移除附件');
                card.appendChild(meta);
                card.appendChild(rm);
                prevList.appendChild(card);
            });
        }
        function handleNewFiles(filesLike){
            var err=addIncomingFiles(filesLike);
            if(fileInp){try{fileInp.value='';}catch(e){}}
            setError(err);
            if(err&&window.__dashboardFeedback)window.__dashboardFeedback.showError('附件未能全部添加',err);
            renderPreviews();
        }
        if(ctxInp&&!ctxInp.value.trim()&&document.referrer){
            try{
                var refU=new URL(document.referrer,window.location.href);
                if(refU.origin===window.location.origin&&refU.pathname!==window.location.pathname){
                    var mapped=ROUTE_LABELS[refU.pathname];
                    if(mapped)ctxInp.value=mapped;
                }
            }catch(e){}
        }
        var radios=form.querySelectorAll('input[name="category"]');
        for(var ri=0;ri<radios.length;ri++){
            radios[ri].addEventListener('change',function(ev){
                var r=ev&&ev.target;
                var ph=r&&r.getAttribute?r.getAttribute('data-placeholder'):'';
                if(ta&&ph)ta.setAttribute('placeholder',ph);
            });
        }
        if(fileInp){
            fileInp.addEventListener('change',function(){
                if(fileInp.files&&fileInp.files.length)handleNewFiles(fileInp.files);
            });
        }
        if(prevList){
            prevList.addEventListener('click',function(ev){
                var rm=ev&&ev.target&&ev.target.closest?ev.target.closest('.sfb-preview-remove'):null;
                if(rm){
                    var idx=parseInt(rm.getAttribute('data-remove-idx')||'-1',10);
                    if(isFinite(idx)&&idx>=0&&idx<pendingEntries.length){
                        revokeEntry(pendingEntries[idx]);
                        pendingEntries.splice(idx,1);
                        setError('');
                        renderPreviews();
                    }
                    return;
                }
                var tb=ev&&ev.target&&ev.target.closest?ev.target.closest('.sfb-preview-thumb-btn'):null;
                if(tb)openLightbox(tb.getAttribute('data-full-src')||'',tb);
            });
        }
        if(clearBtn){
            clearBtn.addEventListener('click',function(){
                clearAllEntries();
                setError('');
                renderPreviews();
            });
        }
        if(dropzone){
            dropzone.addEventListener('dragover',function(ev){ev.preventDefault();dropzone.classList.add('is-dragover');});
            dropzone.addEventListener('dragleave',function(){dropzone.classList.remove('is-dragover');});
            dropzone.addEventListener('drop',function(ev){
                ev.preventDefault();
                dropzone.classList.remove('is-dragover');
                var dt=ev&&ev.dataTransfer;
                if(dt&&dt.files&&dt.files.length)handleNewFiles(dt.files);
            });
        }
        if(ta){
            ta.addEventListener('paste',function(ev){
                var cd=ev&&(ev.clipboardData||(ev.originalEvent&&ev.originalEvent.clipboardData));
                if(!cd)return;
                var imgs=[];
                var items=cd.items;
                if(items&&items.length){
                    for(var i=0;i<items.length;i++){
                        var it=items[i];
                        if(it&&it.kind==='file'&&IMG_MIMES[String(it.type||'').toLowerCase()]&&typeof it.getAsFile==='function'){var pf=it.getAsFile();if(pf)imgs.push(pf);}
                    }
                }
                if(!imgs.length&&cd.files&&cd.files.length){
                    for(var j=0;j<cd.files.length;j++){
                        if(cd.files[j]&&IMG_MIMES[String(cd.files[j].type||'').toLowerCase()])imgs.push(cd.files[j]);
                    }
                }
                if(imgs.length){ev.preventDefault();handleNewFiles(imgs);}
            });
        }
        var canRecord=Boolean(navigator&&navigator.mediaDevices&&typeof navigator.mediaDevices.getDisplayMedia==='function'&&
        typeof window.MediaRecorder!=='undefined'&&window.isSecureContext!==false);
        if(!canRecord){
            if(recBtn){
                recBtn.disabled=true;
                recBtn.title='当前浏览器或非 HTTPS 环境不支持网页录屏，请使用系统录屏后选择视频文件上传';
            }
            if(recAudioOpt)recAudioOpt.hidden=true;
        }else if(recBtn){
            var composer=form.closest('dialog');
            if(composer)composer.addEventListener('close',function(){finishRecording(false);});
            recBtn.addEventListener('click',function(){
                if(recState.active)return;
                var vidCnt=pendingEntries.filter(function(e){return e.kind==='video';}).length;
                if(pendingEntries.length>=MAX_FILES){setError('附件数量已达上限（6 个），请先移除部分附件再录屏。');return;}
                if(vidCnt>=MAX_VIDEOS){setError('最多添加 2 段视频，请先移除已有视频再录屏。');return;}
                setError('');
                var withAudio=Boolean(recAudioChk&&recAudioChk.checked);
                navigator.mediaDevices.getDisplayMedia({video:{frameRate:{ideal:15,max:30}},audio:withAudio})
                .then(function(stream){
                    if(composer&&(!composer.open||!composer.isConnected)){stopStreamTracks(stream);return;}
                    var mime=pickRecorderMime();
                    var opts=mime?{mimeType:mime,videoBitsPerSecond:1500000}:{videoBitsPerSecond:1500000};
                    var rec;
                    try{rec=new window.MediaRecorder(stream,opts);}catch(err){rec=new window.MediaRecorder(stream);}
                    recState.active=true;
                    recState.recorder=rec;
                    recState.stream=stream;
                    recState.chunks=[];
                    recState.bytes=0;
                    recState.startedAt=Date.now();
                    recState.cancelled=false;
                    recState.mime=rec.mimeType||mime||'video/webm';
                    if(recBar)recBar.hidden=false;
                    recBtn.disabled=true;
                    updateRecUi(recTimer,recSize);
                    recState.timer=setInterval(function(){
                        updateRecUi(recTimer,recSize);
                        if(((Date.now()-recState.startedAt)/1000)>=MAX_REC_SECONDS){finishRecording(false);}
                    },500);
                    var vTracks=(typeof stream.getVideoTracks==='function')?stream.getVideoTracks():[];
                    if(vTracks.length&&typeof vTracks[0].addEventListener==='function'){
                        vTracks[0].addEventListener('ended',function(){if(recState.active)finishRecording(false);});
                    }
                    rec.ondataavailable=function(ev){
                        if(!ev||!ev.data||!ev.data.size)return;
                        recState.chunks.push(ev.data);
                        recState.bytes+=ev.data.size;
                        updateRecUi(recTimer,recSize);
                        if(recState.bytes>=MAX_REC_BYTES){finishRecording(false);}
                    };
                    rec.onerror=function(){
                        stopStreamTracks(stream);
                        if(recState.timer){clearInterval(recState.timer);recState.timer=0;}
                        recState.active=false;
                        if(recBar)recBar.hidden=true;
                        recBtn.disabled=false;
                        setError('屏幕录制中断，请重试或改用视频文件上传。');
                    };
                    rec.onstop=function(){
                        stopStreamTracks(stream);
                        if(recState.timer){clearInterval(recState.timer);recState.timer=0;}
                        var wasCancelled=recState.cancelled;
                        var chunks=recState.chunks.slice();
                        var finalMime=String(recState.mime||'video/webm').split(';')[0].trim().toLowerCase();
                        recState.active=false;
                        recState.recorder=null;
                        recState.stream=null;
                        recState.chunks=[];
                        recState.bytes=0;
                        if(recBar)recBar.hidden=true;
                        recBtn.disabled=false;
                        if(wasCancelled||!chunks.length)return;
                        var ext=finalMime==='video/mp4'?'mp4':'webm';
                        var now=new Date();
                        var pad=function(n){return n<10?'0'+n:String(n);};
                        var fname='screen-bug-'+now.getFullYear()+pad(now.getMonth()+1)+pad(now.getDate())+'-'+pad(now.getHours())+pad(now.getMinutes())+pad(now.getSeconds())+'.'+ext;
                        var blob=new window.Blob(chunks,{type:finalMime});
                        var fileObj=typeof window.File==='function'?new window.File([blob],fname,{type:finalMime}):blob;
                        if(!fileObj.name)fileObj.name=fname;
                        handleNewFiles([fileObj]);
                    };
                    rec.start(1000);
                }).catch(function(err){
                    if(err&&(err.name==='NotAllowedError'||err.name==='AbortError'))return;
                    setError('无法启动屏幕录制，请检查浏览器权限或改用视频文件上传。');
                });
            });
        }
        if(recStop){
            recStop.addEventListener('click',function(){finishRecording(false);});
        }
        if(recCancel){
            recCancel.addEventListener('click',function(){finishRecording(true);});
        }
        form.addEventListener('submit',function(ev){
            if(ev&&typeof ev.preventDefault==='function')ev.preventDefault();
            if(submitting)return;
            if(recState.active){setError('请先停止屏幕录制后再提交反馈。');return;}
            var titleInp=form.querySelector('input[name="title"]');
            var titleVal=String((titleInp&&titleInp.value)||'').trim();
            var contentVal=String((ta&&ta.value)||'').trim();
            if(!titleVal||!contentVal){
                setError('请填写反馈标题与详细说明。');
                return;
            }
            setError('');
            if(typeof window.XMLHttpRequest!=='function'||typeof window.FormData!=='function'){form.submit();return;}
            submitting=true;
            if(submitBtn){submitBtn.disabled=true;submitBtn.textContent='正在发送…';}
            if(progWrap){progWrap.hidden=false;}
            if(progBar){progBar.style.width='0%';}
            if(progLbl){
                progLbl.textContent=pendingEntries.length?'正在上传附件 (0%)…':'正在提交反馈…';
            }
            if(window.__dashboardFeedback){
                window.__dashboardFeedback.showLoading('正在发送反馈','正在提交反馈内容与附件给管理员，请稍候…');
            }
            var fd=new window.FormData();
            var catChecked=form.querySelector('input[name="category"]:checked');
            fd.append('category',(catChecked&&catChecked.value)||'bug');
            fd.append('title',titleVal);
            fd.append('page_context',String((ctxInp&&ctxInp.value)||'').trim());
            fd.append('content',contentVal);
            pendingEntries.forEach(function(en,idx){
                fd.append('attachments',en.file,en.file.name||('attachment-'+(idx+1)));
            });
            var xhr=new window.XMLHttpRequest();
            xhr.open('POST',form.getAttribute('action')||'/dashboard/staff-feedback/submit',true);
            xhr.setRequestHeader('Accept','application/json');
            xhr.setRequestHeader('X-Requested-With','fetch');
            if(xhr.upload){
                xhr.upload.onprogress=function(pe){
                    if(!pe||!pe.lengthComputable)return;
                    var pct=Math.max(0,Math.min(100,Math.round((pe.loaded/pe.total)*100)));
                    if(progBar)progBar.style.width=pct+'%';
                    if(progLbl)progLbl.textContent='正在上传附件 '+pct+'% ('+fmtSize(pe.loaded)+' / '+fmtSize(pe.total)+')';
                };
            }
            function resetSubmitUi(){
                submitting=false;
                if(submitBtn){submitBtn.disabled=false;submitBtn.textContent=origBtnText;}
                if(progWrap)progWrap.hidden=true;
            }
            xhr.onload=function(){
                var data=null;
                try{data=JSON.parse(xhr.responseText||'{}');}catch(e){data=null;}
                if(xhr.status>=200&&xhr.status<300&&data&&data.ok){
                    clearAllEntries();
                    var dest=String(data.redirect_url||'/dashboard/staff-feedback?result=created');
                    window.location.assign(dest);
                    return;
                }
                resetSubmitUi();
                var msg=(data&&data.message)||(xhr.status===413?'上传内容超过服务器大小限制。':'提交失败，请检查内容后重试。');
                setError(msg);
                if(window.__dashboardFeedback)window.__dashboardFeedback.showError('提交反馈失败',msg);
            };
            xhr.onerror=function(){
                resetSubmitUi();
                var msg='网络异常，提交失败，请稍后重试。';
                setError(msg);
                if(window.__dashboardFeedback)window.__dashboardFeedback.showError('提交反馈失败',msg);
            };
            xhr.send(fd);
        });
        renderPreviews();
    }

    function bindGlobalHandlers(){
        if(globalBound)return;
        globalBound=true;
        if(document.addEventListener){
            document.addEventListener('click',function(ev){
                var btn=ev&&ev.target&&ev.target.closest?ev.target.closest('.sfb-img-thumb[data-full-src]'):null;
                if(!btn)return;
                ev.preventDefault();
                openLightbox(btn.getAttribute('data-full-src')||'',btn);
            });
        }
        if(window.addEventListener){
            window.addEventListener('dashboard:content-swapped',function(){
                finishRecording(true);
                clearAllEntries();
                bindPage();
            });
            window.addEventListener('pagehide',function(){
                finishRecording(true);
                clearAllEntries();
            });
        }
    }
    bindGlobalHandlers();
    bindPage();
})();
