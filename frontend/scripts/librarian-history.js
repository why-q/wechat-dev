    function renderImagePreview(filesArg,previewWrap,previewImg,previewName){
        if(!previewWrap)return;
        var list=Array.isArray(filesArg)?filesArg:(filesArg?[filesArg]:[]);
        var listBox=typeof previewWrap.querySelector==='function'?previewWrap.querySelector('.reply-media-list'):null;
        var clearAllBtn=typeof previewWrap.querySelector==='function'?previewWrap.querySelector('.reply-media-clear'):null;
        if(!list.length){
            previewWrap.hidden=true;
            if(listBox)clearNode(listBox);
            if(previewImg){previewImg.removeAttribute('src');previewImg.src='';}
            if(previewName)previewName.textContent='';
            return;
        }
        previewWrap.hidden=false;
        if(listBox){
            clearNode(listBox);
            list.forEach(function(fileObj,idx){
                var chip=mkEl('span','reply-media-chip');
                var img=mkEl('img','reply-media-preview-img');
                img.alt='待发送图片预览';
                img.setAttribute('alt','待发送图片预览');
                var meta=mkEl('span','reply-media-chip-meta');
                var rawName=fileObj.name||'粘贴的图片';
                var nm=mkEl('span','reply-media-preview-name',rawName);
                nm.setAttribute('title',rawName);
                meta.appendChild(nm);
                var sz=formatReplyFileSize(fileObj);
                if(sz){meta.appendChild(mkEl('span','reply-media-preview-size',sz));}
                var rm=mkEl('button','reply-media-chip-remove','×');
                rm.type='button';
                rm.setAttribute('type','button');
                rm.setAttribute('data-remove-idx',String(idx));
                rm.setAttribute('aria-label','移除图片');
                chip.appendChild(img);
                chip.appendChild(meta);
                chip.appendChild(rm);
                listBox.appendChild(chip);
                loadFileThumb(fileObj,img);
            });
            if(clearAllBtn){clearAllBtn.hidden=(list.length<2);}
            return;
        }
        var first=list[0];
        if(previewName){
            previewName.textContent=formatReplyFileLabel(first)+(list.length>1?' 等 '+list.length+' 张':'');
        }
        if(previewImg)loadFileThumb(first,previewImg);
    }
    function extractPastedImages(ev){
        var cd=ev&&(ev.clipboardData||(ev.originalEvent&&ev.originalEvent.clipboardData));
        if(!cd)return [];
        var out=[];
        var items=cd.items;
        if(items&&items.length){
            for(var i=0;i<items.length;i++){
                var it=items[i];
                if(it&&it.kind==='file'&&ALLOWED_REPLY_IMG_TYPES[String(it.type||'').toLowerCase()]&&typeof it.getAsFile==='function'){
                    var pf=it.getAsFile();if(pf)out.push(pf);}
            }
        }
        if(out.length)return out;
        var files=cd.files;
        if(files&&files.length){
            for(var j=0;j<files.length;j++){
                if(files[j]&&ALLOWED_REPLY_IMG_TYPES[String(files[j].type||'').toLowerCase()])out.push(files[j]);
            }
        }
        return out;
    }
    function syncFilesToInput(fi,fileList){
        if(!fi)return;
        if(!fileList.length){try{fi.value='';}catch(err){}return;}
        if(typeof window.DataTransfer==='function'){
            try{
                var dt=new window.DataTransfer();
                fileList.forEach(function(f){dt.items.add(f);});
                fi.files=dt.files;
            }catch(err){}
        }
    }
    function appendValidatedImages(existing,incoming){
        var next=Array.isArray(existing)?existing.slice():[];
        var errMsg='';
        for(var i=0;i<incoming.length;i++){
            var f=incoming[i];
            if(!f)continue;
            var chk=isValidReplyImageFile(f);
            if(!chk.ok){errMsg=chk.msg;continue;}
            if(next.length>=MAX_REPLY_IMAGES){errMsg='单次最多同时发送 '+MAX_REPLY_IMAGES+' 张图片。';break;}
            next.push(f);
        }
        return {files:next,errMsg:errMsg};
    }
    function updateReplyQuotaState(fm,ta,filesArg,costEl,sendBtn,remainingQuota){
        var hasText=Boolean(String((ta&&ta.value)||'').trim());
        var imgCount=Array.isArray(filesArg)?filesArg.length:(filesArg?1:0);
        var totalCost=(hasText?1:0)+imgCount;
        var rem=(typeof remainingQuota==='number'&&isFinite(remainingQuota))?Math.max(0,Math.floor(remainingQuota)):5;
        if(totalCost>=2){
            if(costEl){
                costEl.hidden=false;
                if(rem>=totalCost){
                    costEl.className='reply-quota-cost is-dual';
                    costEl.textContent='本次将消耗 '+totalCost+' 条额度';
                }else{
                    costEl.className='reply-quota-cost is-blocked';
                    costEl.textContent='本次将消耗 '+totalCost+' 条额度（当前仅剩 '+rem+' 条，请减少图片或分开发送）';
                }
            }
            if(sendBtn)sendBtn.disabled=(rem<totalCost);
            return rem>=totalCost;
        }
        if(costEl){
            costEl.hidden=true;
            costEl.className='reply-quota-cost';
            costEl.textContent='';
        }
        if(sendBtn)sendBtn.disabled=false;
        return true;
    }
    function getInlineFiles(fm,fi){
        if(fm&&Array.isArray(fm._replyImages))return fm._replyImages;
        var raw=(fi&&fi.files)?Array.prototype.slice.call(fi.files):[];
        return raw;
    }
    function syncInlineReplyForm(fm,warnMsg){
        if(!fm||typeof fm.querySelector!=='function')return true;
        var ta=fm.querySelector('textarea[name="reply_text"]');
        var fi=fm.querySelector('input[type="file"][name="reply_image"]')||fm.querySelector('input[type="file"]');
        var costEl=fm.querySelector('.reply-quota-cost');
        var sendBtn=fm.querySelector('button[type="submit"]');
        var prevWrap=fm.querySelector('.reply-media-preview');
        var prevImg=prevWrap&&(prevWrap.querySelector('.reply-media-preview-img')||prevWrap.querySelector('img'));
        var prevName=prevWrap&&(prevWrap.querySelector('.reply-media-preview-name')||prevWrap.querySelector('.reply-media-name'));
        var files=getInlineFiles(fm,fi);
        renderImagePreview(files,prevWrap,prevImg,prevName);
        var okQuota=updateReplyQuotaState(fm,ta,files,costEl,sendBtn,formRemainingQuota(fm));
        if(warnMsg&&costEl&&okQuota){
            costEl.hidden=false;
            costEl.className='reply-quota-cost is-blocked';
            costEl.textContent=warnMsg;
        }
        return okQuota;
    }
    function submitHistoryReply(fm,ta,getFiles,sendBtn,statusEl,seqNum,remainingQuota,resetFiles,onStateChange){
        if(histReplying)return;
        var text=String((ta&&ta.value)||'').trim();
        var rawFiles=typeof getFiles==='function'?getFiles():[];
        var files=Array.isArray(rawFiles)?rawFiles:(rawFiles?[rawFiles]:[]);
        if(!text&&!files.length){
            var emptyMsg='请输入回复文字或选择要发送的图片。';
            setReplyStatus(statusEl,'error',emptyMsg);
            if(window.__dashboardFeedback)window.__dashboardFeedback.showError('无法发送回复',emptyMsg);
            if(ta&&typeof ta.focus==='function'){try{ta.focus();}catch(err){}}
            return;
        }
        var totalCost=(text?1:0)+files.length;
        if(totalCost>remainingQuota){
            var qMsg='本次回复需要消耗 '+totalCost+' 条回复额度，当前仅剩 '+remainingQuota+' 条。';
            setReplyStatus(statusEl,'error',qMsg);
            if(window.__dashboardFeedback)window.__dashboardFeedback.showError('回复额度不足',qMsg);
            return;
        }
        histReplying=true;
        if(sendBtn){sendBtn.disabled=true;sendBtn.textContent='发送中…';}
        setReplyStatus(statusEl,'','');
        if(window.__dashboardFeedback)window.__dashboardFeedback.showLoading('正在发送微信回复','正在通过微信客服接口向读者发送回复内容（含图片上传），请稍候…');
        var pairs=collectReplyStateParams();
        ['batch_seqs','reader_event_snapshot'].forEach(function(name){
            var field=fm.querySelector('input[name="'+name+'"]');
            if(field&&field.value)pairs.push([name,field.value]);
        });
        var actionUrl=(fm&&fm.getAttribute('action'))||('/dashboard/librarian/inbox/'+encodeURIComponent(String(seqNum))+'/reply');
        var fetchHeaders={'Accept':'application/json','X-Requested-With':'fetch'};
        var reqBody;
        if(files.length&&typeof window.FormData==='function'){
            var fd=new window.FormData();
            pairs.forEach(function(kv){fd.append(kv[0],kv[1]);});
            if(text)fd.append('reply_text',text);
            files.forEach(function(f,idx){fd.append('reply_image',f,f.name||('reply-'+(idx+1)+'.png'));});
            reqBody=fd;
        }else{
            pairs.push(['reply_text',text]);
            fetchHeaders['Content-Type']='application/x-www-form-urlencoded;charset=UTF-8';
            reqBody=pairs.map(function(kv){
                return encodeURIComponent(kv[0])+'='+encodeURIComponent(kv[1]);
            }).join('&');
        }
        fetch(actionUrl,{
            method:'POST',
            credentials:'same-origin',
            cache:'no-store',
            headers:fetchHeaders,
            body:reqBody
        }).then(function(res){
            if(res.status===401||res.status===403){return {ok:false,message:'登录状态已过期或无回复权限，请刷新页面后重试。'};}
            return res.json().then(function(d){
                if(!d||typeof d.ok!=='boolean'||(d.ok&&!res.ok))throw new Error('invalid reply receipt');
                return d;
            });
        }).then(function(out){
            histReplying=false;
            if(seqNum!==histSeq){
                if(window.__dashboardFeedback)window.__dashboardFeedback.close(true);
                return;
            }
            if(out&&out.ok){
                cache=Object.create(null);
                if(ta)ta.value='';
                if(typeof resetFiles==='function')resetFiles();
                var okMsg=out.message||'微信回复已发送。';
                var stillOpen=!!(histDlg&&(histDlg.open||(typeof histDlg.hasAttribute==='function'&&histDlg.hasAttribute('open'))));
                if(stillOpen){
                    openInboxHistory(seqNum,histTrigger,{keepOpen:true,scrollToBottom:true,caseId:histCaseId,feedback:{kind:'ok',text:okMsg}});
                }
                if(window.__dashboardFeedback)window.__dashboardFeedback.showSuccess('微信回复已发送',okMsg);
                if(typeof autoRefresh==='function')autoRefresh();
                return;
            }
            if(out&&out.result==='partial-sent'){
                cache=Object.create(null);
                if(ta)ta.value='';
                if(typeof resetFiles==='function')resetFiles();
                var partMsg=out.message||'部分回复已发出，其余图片发送失败。';
                var openPartial=!!(histDlg&&(histDlg.open||(typeof histDlg.hasAttribute==='function'&&histDlg.hasAttribute('open'))));
                if(openPartial){
                    openInboxHistory(seqNum,histTrigger,{keepOpen:true,scrollToBottom:true,caseId:histCaseId,feedback:{kind:'error',text:partMsg}});
                }
                if(window.__dashboardFeedback)window.__dashboardFeedback.showError('部分图片发送失败',partMsg);
                if(typeof autoRefresh==='function')autoRefresh();
                return;
            }
            if(sendBtn){sendBtn.disabled=false;sendBtn.textContent='发送微信回复';}
            if(typeof onStateChange==='function')onStateChange();
            var failMsg=(out&&out.message)||'发送失败，请稍后重试。';
            setReplyStatus(statusEl,'error',failMsg);
            if(window.__dashboardFeedback)window.__dashboardFeedback.showError(out.result==='send-unknown'?'微信回复结果未确认':'微信回复发送失败',failMsg);
        }).catch(function(){
            histReplying=false;
            if(seqNum!==histSeq){
                if(window.__dashboardFeedback)window.__dashboardFeedback.close(true);
                return;
            }
            if(sendBtn){sendBtn.disabled=false;sendBtn.textContent='发送微信回复';}
            if(typeof onStateChange==='function')onStateChange();
            var netMsg='未收到发送回执，请先核对微信记录，避免重复发送。';
            setReplyStatus(statusEl,'error',netMsg);
            if(window.__dashboardFeedback)window.__dashboardFeedback.showError('微信回复结果未确认',netMsg);
        });
    }
    function addTemplatePicker(fm,ta,onInput){
        var tpl=document.getElementById('reply-templates');
        if(!tpl||fm.querySelector('.inbox-template-bar'))return;
        var bar=tpl.content.firstElementChild.cloneNode(true);
        var select=bar.querySelector('select');
        var fill=bar.querySelector('button');
        select.addEventListener('change',function(){fill.disabled=!select.value;});
        fill.addEventListener('click',function(){
            ta.value=select.value;onInput();ta.focus();
        });
        fm.insertBefore(bar,fm.firstChild);
    }
    function renderHistoryReply(data,opts){
        var feedback=opts&&opts.feedback;
        if(!histReply)return;
        clearNode(histReply);
        var rep=(data&&data.reply&&typeof data.reply==='object')?data.reply:null;
        if(!rep||!rep.permitted){histReply.hidden=true;return;}
        histReply.hidden=false;
        var rHead=mkEl('div','inbox-history-reply-head');
        var rMeta=mkEl('div','inbox-history-reply-meta');
        rMeta.appendChild(mkEl('span','inbox-history-reply-label','直接回复读者'));
        if(rep.quota_badge){
            rMeta.appendChild(mkEl('span','badge '+safeTone(rep.quota_tone),rep.quota_badge));
        }
        rHead.appendChild(rMeta);
        if(rep.can_reply&&rep.can_draft_preset){
            rHead.appendChild(mkEl('span','inbox-history-reply-hint','自动检测可整理为常用模板'));
        }
        histReply.appendChild(rHead);
        if(rep.can_reply&&rep.action){
            var seqNum=parseInt(String((data&&data.seq)||histSeq||'0'),10)||histSeq;
            var remainingQuota=parseRemainingQuota(rep);
            var selectedFiles=[];
            var fm=mkEl('form','inbox-history-reply-form');
            var action=opts.caseId?'/dashboard/librarian/cases/'+opts.caseId+'/reply':(histBatchSeq?'/dashboard/librarian/inbox/'+encodeURIComponent(histBatchSeq)+'/reply':rep.action);
            fm.method='post';
            fm.setAttribute('method','post');
            fm.setAttribute('action',action);
            fm.setAttribute('enctype','multipart/form-data');
            fm.setAttribute('data-remaining-quota',String(remainingQuota));
            collectReplyStateParams().forEach(function(kv){appendHiddenField(fm,kv[0],kv[1]);});
            if(histBatchSeqs&&!opts.caseId)appendHiddenField(fm,'batch_seqs',histBatchSeqs);
            if(rep.reader_event_snapshot)appendHiddenField(fm,'reader_event_snapshot',rep.reader_event_snapshot);
            var composer=mkEl('div','reply-composer');
            var ta=mkEl('textarea','form-control reply-textarea inbox-history-reply-textarea');
            ta.name='reply_text';
            ta.maxLength=600;
            ta.required=false;
            ta.placeholder='输入要直接发送给读者的微信回复（最多 600 字），也可直接粘贴截图';
            ta.setAttribute('name','reply_text');
            ta.setAttribute('rows','4');
            ta.setAttribute('maxlength','600');
            ta.setAttribute('aria-label','回复读者消息');
            ta.setAttribute('placeholder','输入要直接发送给读者的微信回复（最多 600 字），也可直接粘贴截图');
            var prevWrap=mkEl('div','reply-media-preview');
            prevWrap.hidden=true;
            var prevList=mkEl('span','reply-media-list');
            var clearBtn=mkEl('button','reply-media-clear','清空');
            clearBtn.type='button';
            clearBtn.setAttribute('type','button');
            clearBtn.setAttribute('aria-label','清空全部图片');
            clearBtn.hidden=true;
            prevWrap.appendChild(prevList);
            prevWrap.appendChild(clearBtn);
            var mediaBar=mkEl('div','reply-media-bar reply-composer-toolbar');
            var toolsBox=mkEl('div','reply-composer-tools');
            var pickerLbl=mkEl('label','reply-media-pick');
            pickerLbl.setAttribute('title','支持多选 PNG / JPG / GIF（单张 10MB 以内，最多 5 张），也可直接粘贴截图');
            if(typeof document.createElementNS==='function'){
                var svgNs='http://www.w3.org/2000/svg';
                var ic=document.createElementNS(svgNs,'svg');
                ic.setAttribute('class','reply-media-pick-icon');
                ic.setAttribute('viewBox','0 0 16 16');
                ic.setAttribute('width','15');
                ic.setAttribute('height','15');
                ic.setAttribute('fill','none');
                ic.setAttribute('stroke','currentColor');
                ic.setAttribute('stroke-width','1.4');
                ic.setAttribute('stroke-linecap','round');
                ic.setAttribute('stroke-linejoin','round');
                ic.setAttribute('aria-hidden','true');
                var r1=document.createElementNS(svgNs,'rect');
                r1.setAttribute('x','2');
                r1.setAttribute('y','2.5');
                r1.setAttribute('width',
                '12');
                r1.setAttribute('height','11');
                r1.setAttribute('rx','1.8');
                var c1=document.createElementNS(svgNs,'circle');
                c1.setAttribute('cx','5.8');
                c1.setAttribute('cy','6.2');
                c1.setAttribute('r','1.1');
                var p1=document.createElementNS(svgNs,'path');
                p1.setAttribute('d','M2.5 11.5l3.2-3.2a.8.8 0 0 1 1.1 0l1.9 1.9 1.6-1.6a.8.8 0 0 1 1.1 0l2.1 2.1');
                ic.appendChild(r1);
                ic.appendChild(c1);
                ic.appendChild(p1);
                pickerLbl.appendChild(ic);
            }
            pickerLbl.appendChild(mkEl('span','','附图片'));
            var fileInput=mkEl('input','reply-image-input');
            fileInput.type='file';
            fileInput.name='reply_image';
            fileInput.accept='image/png,image/jpeg,image/gif';
            fileInput.multiple=true;
            fileInput.hidden=true;
            fileInput.setAttribute('type','file');
            fileInput.setAttribute('name','reply_image');
            fileInput.setAttribute('accept',
            'image/png,image/jpeg,image/gif');
            fileInput.setAttribute('multiple','');
            fileInput.setAttribute('hidden','');
            pickerLbl.appendChild(fileInput);
            var hintEl=mkEl('span','reply-media-hint','粘贴截图 · 最多 5 张');
            var costEl=mkEl('span','reply-quota-cost');
            costEl.hidden=true;
            costEl.setAttribute('aria-live','polite');
            toolsBox.appendChild(pickerLbl);
            toolsBox.appendChild(hintEl);
            toolsBox.appendChild(costEl);
            var submitBox=mkEl('div','reply-composer-submit');
            var sendBtn=mkEl('button','button button--xs','发送微信回复');
            sendBtn.type='submit';
            sendBtn.setAttribute('type','submit');
            submitBox.appendChild(sendBtn);
            mediaBar.appendChild(toolsBox);
            mediaBar.appendChild(submitBox);
            composer.appendChild(ta);
            composer.appendChild(prevWrap);
            composer.appendChild(mediaBar);
            var statusEl=mkEl('span','inbox-history-reply-status');
            statusEl.setAttribute('role','status');
            if(feedback&&feedback.text){setReplyStatus(statusEl,feedback.kind||'ok',feedback.text);}
            fm.appendChild(composer);
            fm.appendChild(statusEl);
            function syncQuota(){
                updateReplyQuotaState(fm,ta,selectedFiles,costEl,sendBtn,remainingQuota);
            }
            function addSelectedFiles(incoming){
                var res=appendValidatedImages(selectedFiles,incoming);
                selectedFiles=res.files;
                try{fileInput.value='';}catch(err){}
                if(res.errMsg){
                    setReplyStatus(statusEl,'error',res.errMsg);
                    if(window.__dashboardFeedback)window.__dashboardFeedback.showError('图片校验未通过',res.errMsg);
                }else{setReplyStatus(statusEl,'',
                    '');}
                renderImagePreview(selectedFiles,prevWrap,null,null);
                syncQuota();
            }
            function clearSelectedFiles(){
                selectedFiles=[];
                try{fileInput.value='';}catch(err){}
                renderImagePreview(selectedFiles,prevWrap,null,null);
                syncQuota();
            }
            fileInput.addEventListener('change',function(){
                var picked=fileInput.files?Array.prototype.slice.call(fileInput.files):[];
                if(picked.length)addSelectedFiles(picked);
            });
            prevWrap.addEventListener('click',function(ev){
                var rm=ev&&ev.target&&ev.target.closest?ev.target.closest('.reply-media-chip-remove'):null;
                if(!rm)return;
                var idx=parseInt(rm.getAttribute('data-remove-idx')||'-1',10);
                if(isFinite(idx)&&idx>=0&&idx<selectedFiles.length){
                    selectedFiles.splice(idx,1);
                    renderImagePreview(selectedFiles,prevWrap,null,null);
                    syncQuota();
                }
            });
            clearBtn.addEventListener('click',clearSelectedFiles);
            ta.addEventListener('input',syncQuota);
            ta.addEventListener('paste',function(ev){
                var pasted=extractPastedImages(ev);
                if(pasted.length){
                    if(ev&&typeof ev.preventDefault==='function')ev.preventDefault();
                    addSelectedFiles(pasted);
                }
            });
            ta.addEventListener('keydown',function(ev){
                if(ev&&(ev.ctrlKey||ev.metaKey)&&ev.key==='Enter'){
                    ev.preventDefault();
                    submitHistoryReply(fm,ta,function(){
                        return selectedFiles;},sendBtn,statusEl,seqNum,remainingQuota,clearSelectedFiles,syncQuota);
                }
            });
            fm.addEventListener('submit',function(ev){
                if(ev&&typeof ev.preventDefault==='function')ev.preventDefault();
                submitHistoryReply(fm,ta,function(){return selectedFiles;},sendBtn,statusEl,seqNum,remainingQuota,clearSelectedFiles,syncQuota);
            });
            addTemplatePicker(fm,ta,syncQuota);
            histReply.appendChild(fm);
            if(opts.draft){ta.value=opts.draft;syncQuota();}
            if(opts.focusReply)ta.focus();
        }else{
            if(feedback&&feedback.text){
                var fbEl=mkEl('p','inbox-history-reply-status');
                setReplyStatus(fbEl,feedback.kind||'ok',feedback.text);
                histReply.appendChild(fbEl);
            }
            histReply.appendChild(mkEl('p','panel-note inbox-history-reply-blocked',rep.blocked_note||'已超过微信 48 小时回复时限或已达 5 条回复上限，请前往微信公众号后台回复。'));
        }
    }
    function renderHistoryActions(it,reply){
        var meta=it.inbox_action;
        if(it.role!=='reader'||!it.seq||!meta||!meta.can_feedback)return null;
        var wrap=mkEl('div','inbox-remediation-actions inbox-history-actions');
        var details=mkEl('details','inbox-action-details');
        details.appendChild(mkEl('summary','button button--quiet button--xs','转入反馈'));
        var fm=mkEl('form','inbox-operation-form');
        fm.method='post';
        fm.setAttribute('method','post');
        fm.setAttribute('action','/dashboard/librarian/inbox/'+encodeURIComponent(String(it.seq))+'/to-feedback');
        fm.addEventListener('submit',function(ev){
            var text=histReply.querySelector('textarea'),preview=histReply.querySelector('.reply-media-preview');
            if(((text&&text.value.trim())||(preview&&!preview.hidden))&&!window.confirm('转入反馈会丢弃未发送的回复文字和图片。继续吗？'))ev.preventDefault();
        });
        collectReplyStateParams().forEach(function(kv){appendHiddenField(fm,kv[0],kv[1]);});
        fm.appendChild(mkEl('p','panel-note','仅将此条私信收录到「意见反馈」。'));
        if(reply&&reply.can_reply){
            var receipt=mkEl('label','inbox-receipt-check');
            var cb=mkEl('input');
            cb.type='checkbox';
            cb.name='send_receipt';
            cb.value='yes';
            cb.setAttribute('type','checkbox');
            cb.setAttribute('name','send_receipt');
            cb.setAttribute('value','yes');
            receipt.appendChild(cb);
            receipt.appendChild(document.createTextNode(' 同时补发反馈回执'));
            fm.appendChild(receipt);
        }
        var submit=mkEl('button','button button--xs','确认转入反馈');
        submit.type='submit';
        submit.setAttribute('type','submit');
        fm.appendChild(submit);
        details.appendChild(fm);
        wrap.appendChild(details);
        return wrap;
    }
    function historyItem(it,reply){
        var role=it.role==='auto'?'auto':(it.role==='staff'?'staff':'reader');
        var st=it.status==='failed'||it.status==='note'||it.status==='sent'?it.status:'';
        var cls='inbox-history-item inbox-history-item--'+role;
        if(st)cls+=' inbox-history-item--'+st;
        if(it.is_current)cls+=' is-current';
        var li=mkEl('li',cls);
        var iHead=mkEl('div','inbox-history-item-head');
        var who=mkEl('div','inbox-history-item-who');
        who.appendChild(mkEl('strong','inbox-history-role',it.role_label||'读者'));
        if(it.sub_label){
            who.appendChild(mkEl('span','badge '+safeTone(it.badge_tone),it.sub_label));
        }
        if(it.is_current)who.appendChild(mkEl('span','badge inbox-history-current-badge','当前消息'));
        var tm=mkEl('time','inbox-history-time',it.time_short||'');
        if(it.time_full)tm.setAttribute('title',it.time_full);
        iHead.appendChild(who);
        iHead.appendChild(tm);
        li.appendChild(iHead);
        var lm=(it.link_meta&&typeof it.link_meta==='object')?it.link_meta:null;
        var att=(it.attachment&&typeof it.attachment==='object')?it.attachment:null;
        if(it.content||(!lm&&!att)){
            li.appendChild(mkEl('p','inbox-history-item-body',it.content||''));
        }
        if(lm&&(lm.url||lm.title||lm.description)){
            var safeHref=isSafeHttpUrl(lm.url)?String(lm.url).trim():'';
            var card=mkEl(safeHref?'a':'div','msg-link-card');
            if(safeHref){
                card.href=safeHref;
                card.setAttribute('href',safeHref);
                card.setAttribute('target','_blank');
                card.setAttribute('rel','noopener noreferrer');
            }
            var cardTop=mkEl('div','msg-link-head');
            cardTop.appendChild(mkEl('span','msg-link-badge','链接'));
            cardTop.appendChild(mkEl('span','msg-link-title',lm.title||safeHref||'链接消息'));
            card.appendChild(cardTop);
            if(lm.description&&lm.description!==lm.title){card.appendChild(mkEl('p','msg-link-desc',lm.description));}
            if(safeHref){card.appendChild(mkEl('span','msg-link-url',safeHref));}
            li.appendChild(card);
        }
        if(att){
            var mWrap=mkEl('div','msg-media-wrap');
            var attUrl=String(att.url||'');
            if(att.fetch_status==='ready'&&isSafeMediaUrl(attUrl)){
                var tBtn=mkEl('button','media-thumb-btn');
                tBtn.type='button';
                tBtn.setAttribute('type','button');
                tBtn.setAttribute('data-media-full',attUrl);
                tBtn.setAttribute('aria-label','查看大图');
                var tImg=mkEl('img','media-thumb-img');
                tImg.src=attUrl;
                tImg.setAttribute('src',attUrl);
                tImg.setAttribute('loading','lazy');
                tImg.setAttribute('alt','图片消息');
                tBtn.appendChild(tImg);
                if(att.is_gif){tBtn.appendChild(mkEl('span','media-gif-tag','GIF'));}
                mWrap.appendChild(tBtn);
            }else{
                var stTxt=att.fetch_status==='pending'?'图片加载中…':'图片暂不可查看';
                mWrap.appendChild(mkEl('span','media-status-pill',stTxt));
            }
            li.appendChild(mWrap);
        }
        var operations=reply?renderHistoryActions(it,reply):null;
        if(operations)li.appendChild(operations);
        return li;
    }
    function renderHistoryData(data,opts){
        opts=opts||{};
        clearNode(histMeta);
        clearNode(histBody);
        if(!data||typeof data!=='object'){
            histBody.appendChild(mkEl('p','inbox-history-state','暂无历史记录。'));
            renderHistoryReply(null,null);
            return;
        }
        if(data.topic_label){
            var topicTone=data.is_new_topic?'muted':(data.topic_kind==='staff_case'?'ochre':'good');
            histMeta.appendChild(mkEl('span','badge '+topicTone,data.topic_label));
        }
        if(data.case_badge){
            histMeta.appendChild(mkEl('span','badge '+safeTone(data.case_badge.status_tone),data.case_badge.status_label));
        }
        if(data.summary_text){
            histMeta.appendChild(mkEl('span','inbox-history-summary',data.summary_text));
        }
        var items=Array.isArray(data.items)?data.items:[];
        if(!items.length){
            histBody.appendChild(mkEl('p','inbox-history-state','暂无历史记录。'));
        }else{
            var ol=mkEl('ol','inbox-history-list');
            var curNode=null;
            items.forEach(function(it){
                var li=historyItem(it,opts.readOnly?null:data.reply);
                if(it.is_current)curNode=li;
                ol.appendChild(li);
            });
            histBody.appendChild(ol);
            if(data.is_new_topic){
                histBody.appendChild(mkEl('p','inbox-history-empty-hint','此消息属于新话题，无更早关联历史记录。'));
            }
            if(opts.scrollToBottom&&typeof histBody.scrollHeight==='number'){
                histBody.scrollTop=histBody.scrollHeight;
            }else if(curNode&&typeof curNode.scrollIntoView==='function'){
                try{curNode.scrollIntoView({block:'nearest'});}catch(err){}
            }
        }
        renderHistoryReply(opts.readOnly?null:data,opts);
        if(!opts.readOnly&&ol&&data.reply&&data.reply.can_reply){
            watchReaderMessages(histDlg,histReply.querySelector('form'),ol,histBody,histSeq,histCaseId,data);
        }
        if(histFootNote){
            if(opts.readOnly){histFootNote.textContent='此会话不在当前列表中。请从私信列表打开会话后回复。';}
            else if(data.case&&data.case.case_id){
                histFootNote.textContent='关联工单 #'+data.case.case_id+' · '+(data.case.case_kind_label||'工单')+' · '+(data.case.status_label||'');
            }else if(data.topic_kind==='session'){
                histFootNote.textContent='按时间顺序展示私信会话';
            }else if(data.is_new_topic){
                histFootNote.textContent='独立新话题';
            }else{
                histFootNote.textContent='按时间顺序展示该话题全部历史记录';
            }
        }
    }
    if(document.addEventListener){
        document.addEventListener('click',function(e){
            var mBtn=e&&e.target&&e.target.closest?e.target.closest('[data-media-full]'):null;
            if(mBtn){
                var mUrl=mBtn.getAttribute('data-media-full')||'';
                if(isSafeMediaUrl(mUrl)){
                    if(typeof e.preventDefault==='function')e.preventDefault();
                    if(typeof e.stopPropagation==='function')e.stopPropagation();
                    openLightbox(mUrl,mBtn);
                }
                return;
            }
            var rmChip=e&&e.target&&e.target.closest?e.target.closest('form.reply-form .reply-media-chip-remove'):null;
            if(rmChip){
                var rfm=rmChip.closest('form.reply-form');
                var rfi=rfm&&(rfm.querySelector('input[type="file"][name="reply_image"]')||rfm.querySelector('input[type="file"]'));
                var rIdx=parseInt(rmChip.getAttribute('data-remove-idx')||'-1',10);
                var rList=getInlineFiles(rfm,rfi).slice();
                if(isFinite(rIdx)&&rIdx>=0&&rIdx<rList.length){rList.splice(rIdx,1);}
                if(rfm)rfm._replyImages=rList;
                syncFilesToInput(rfi,rList);
                if(rfm)syncInlineReplyForm(rfm);
                return;
            }
            var clrBtn=e&&e.target&&e.target.closest?e.target.closest('form.reply-form .reply-media-clear'):null;
            if(clrBtn){
                var cfm=clrBtn.closest('form.reply-form');
                var cfi=cfm&&(cfm.querySelector('input[type="file"][name="reply_image"]')||cfm.querySelector('input[type="file"]'));
                if(cfm)cfm._replyImages=[];
                if(cfi){try{cfi.value='';}catch(err){}}
                if(cfm)syncInlineReplyForm(cfm);
            }
        });
        document.addEventListener('keydown',function(e){
            if(e&&e.key==='Escape'&&lbDlg&&(lbDlg.open||(typeof lbDlg.hasAttribute==='function'&&lbDlg.hasAttribute('open')))){
                closeLightbox();
            }
        });
        document.addEventListener('input',function(e){
            var fm=e&&e.target&&e.target.closest?e.target.closest('form.reply-form'):null;
            if(fm)syncInlineReplyForm(fm);
        });
        document.addEventListener('change',function(e){
            var fm=e&&e.target&&e.target.closest?e.target.closest('form.reply-form'):null;
            if(!fm)return;
            var fi=fm.querySelector('input[type="file"][name="reply_image"]')||fm.querySelector('input[type="file"]');
            if(!fi||e.target!==fi)return;
            var picked=fi.files?Array.prototype.slice.call(fi.files):[];
            var cur=Array.isArray(fm._replyImages)?fm._replyImages:[];
            var merged=appendValidatedImages(cur,picked);
            fm._replyImages=merged.files;
            syncFilesToInput(fi,merged.files);
            syncInlineReplyForm(fm,merged.errMsg);
            if(merged.errMsg&&window.__dashboardFeedback)window.__dashboardFeedback.showError('图片校验未通过',merged.errMsg);
        });
        document.addEventListener('paste',function(e){
            var ta=e&&e.target&&e.target.closest?e.target.closest('form.reply-form textarea[name="reply_text"]'):null;
            if(!ta)return;
            var pasted=extractPastedImages(e);
            if(!pasted.length)return;
            var fm=ta.closest('form.reply-form');
            var fi=fm&&(fm.querySelector('input[type="file"][name="reply_image"]')||fm.querySelector('input[type="file"]'));
            if(!fi)return;
            if(typeof e.preventDefault==='function')e.preventDefault();
            var cur=getInlineFiles(fm,fi);
            var merged=appendValidatedImages(cur,pasted);
            fm._replyImages=merged.files;
            syncFilesToInput(fi,merged.files);
            syncInlineReplyForm(fm,merged.errMsg);
            if(merged.errMsg&&window.__dashboardFeedback)window.__dashboardFeedback.showError('图片校验未通过',merged.errMsg);
        });
        document.addEventListener('submit',function(e){
            var fm=e&&e.target&&e.target.closest?e.target.closest('form.reply-form'):null;
            if(!fm)return;
            var ta=fm.querySelector('textarea[name="reply_text"]');
            var fi=fm.querySelector('input[type="file"][name="reply_image"]')||fm.querySelector('input[type="file"]');
            var costEl=fm.querySelector('.reply-quota-cost');
            var text=String((ta&&ta.value)||'').trim();
            var files=getInlineFiles(fm,fi);
            if(!text&&!files.length){
                if(typeof e.preventDefault==='function')e.preventDefault();
                var emptyMsg='请输入回复文字或选择要发送的图片。';
                if(costEl){
                    costEl.hidden=false;
                    costEl.className='reply-quota-cost is-blocked';
                    costEl.textContent=emptyMsg;
                }
                if(window.__dashboardFeedback)window.__dashboardFeedback.showError('无法发送回复',emptyMsg);
                if(ta&&typeof ta.focus==='function'){try{ta.focus();}catch(err){}}
                return;
            }
            var totalCost=(text?1:0)+files.length;
            var remQ=formRemainingQuota(fm);
            if(totalCost>remQ){
                if(typeof e.preventDefault==='function')e.preventDefault();
                syncInlineReplyForm(fm);
                if(window.__dashboardFeedback)window.__dashboardFeedback.showError('回复额度不足','本次将消耗 '+totalCost+' 条额度，当前仅剩 '+remQ+' 条，请减少图片数量或分开发送。');
            }
        });
    }
    /* librarian-reader-watch.js */
    var histCaseId='';
