(function(){
    var bar=document.getElementById('dashboard-notif-bar');
    if(!bar)return;
    var toggleBtn=document.getElementById('dashboard-notif-toggle');
    var labelEl=document.getElementById('dashboard-notif-label');
    var testBtn=document.getElementById('dashboard-notif-test');
    var levelsBox=document.getElementById('dashboard-notif-levels');
    var toastBox=document.getElementById('dashboard-notif-toasts');
    var navBadge=document.querySelector('[data-notif-open-badge]');
    var staffFbBadge=document.querySelector('[data-notif-staff-feedback-badge]');
    var pollUrl=bar.getAttribute('data-poll-url')||'/dashboard/notifications/poll';
    var iconUrl=bar.getAttribute('data-icon-url')||'/dashboard/static/assets/stu-logo-color.png';
    var ENABLED_KEY='library_dashboard_notif_enabled_v1';
    var LEVEL_KEY='library_dashboard_notif_level_v1';
    var notificationScope=bar.getAttribute('data-notification-scope');
    var scopeSuffix=notificationScope?':'+notificationScope:'';
    var CURSOR_KEY='library_dashboard_notif_cursor_v1'+scopeSuffix;
    var MON_CURSOR_KEY='library_dashboard_monitor_cursor_v1'+scopeSuffix;
    var INB_CURSOR_KEY='library_dashboard_notif_inbound_cursor_v1'+scopeSuffix;
    var ANN_CURSOR_KEY='library_dashboard_notif_announcement_cursor_v1'+scopeSuffix;
    var STAFF_FB_CURSOR_KEY='library_dashboard_staff_fb_cursor_v1'+scopeSuffix;
    var notificationLevelsByKind=__NOTIFICATION_LEVELS_BY_KIND__;
    var LEVEL_META=__NOTIFICATION_LEVEL_META__;
    var baseTitle=document.title;
    var pollTimer=null;
    var lastPollAt=0;
    var stopped=false;
    var inFlight=false;
    var needInbBootstrap=false;
    var needManualBootstrap=false;
    function readStore(k){
        try{
            return window.localStorage?window.localStorage.getItem(k):null;
        }catch(e){return null;}
    }

    function writeStore(k,v){
        try{
            if(window.localStorage)window.localStorage.setItem(k,String(v));
        }catch(e){}
    }

    function removeStore(k){
        try{
            if(!window.localStorage)return;
            if(typeof window.localStorage.removeItem==='function'){
                window.localStorage.removeItem(k);}else{window.localStorage.setItem(k,'');}
        }catch(e){}
    }

    function readIntCursor(k){
        var raw=readStore(k);
        if(raw===null||raw==='')return null;
        var n=parseInt(raw,10);
        return (isFinite(n)&&n>=0)?n:null;
    }

    function readCursor(){return readIntCursor(CURSOR_KEY);}
    function readMonCursor(){return readIntCursor(MON_CURSOR_KEY);}
    function readInbCursor(){return readIntCursor(INB_CURSOR_KEY);}
    function readAnnCursor(){return readIntCursor(ANN_CURSOR_KEY);}
    function readStaffFbCursor(){return readIntCursor(STAFF_FB_CURSOR_KEY);}
    function normalizeLevel(raw){
        var s=String(raw||'').trim();
        return (s==='1'||s==='2'||s==='3')?s:'2';
    }

    function readLevel(){return normalizeLevel(readStore(LEVEL_KEY));}
    var cursor=readCursor();
    var monCursor=readMonCursor();
    var inbCursor=readInbCursor();
    var annCursor=readAnnCursor();
    var staffFbCursor=readStaffFbCursor();
    var feedbackKey='library_feedback_update_'+bar.getAttribute('data-feedback-scope');
    var feedbackRevision=null,refreshingFeedback=false;
    var level=readLevel();
    function isBrowserSupported(){
        return (typeof window!=='undefined'&&'Notification' in window&&typeof window.Notification==='function'&&window.isSecureContext!==false);
    }

    function isUserEnabled(){
        var raw=readStore(ENABLED_KEY);
        return raw===null?true:(raw==='1');
    }

    function updateCounts(openCount,emgCount){
        var oc=Math.max(0,parseInt(openCount,10)||0);
        var ec=Math.max(0,parseInt(emgCount,10)||0);
        if(navBadge){
            if(oc>0){
                navBadge.textContent=oc>99?'99+':String(oc);
                navBadge.hidden=false;
                navBadge.classList.toggle('nav-count--urgent',ec>0);
            }
            else{
                navBadge.textContent='';
                navBadge.hidden=true;
                navBadge.classList.remove('nav-count--urgent');
            }
        }
        document.title=oc>0?('('+oc+' 待回复) '+baseTitle):baseTitle;
    }

    function updateStaffFeedbackBadge(cnt){
        if(!staffFbBadge)return;
        var c=Math.max(0,parseInt(cnt,10)||0);
        if(c>0){
            staffFbBadge.textContent=c>99?'99+':String(c);
            staffFbBadge.hidden=false;
        }
        else{staffFbBadge.textContent='';staffFbBadge.hidden=true;}
    }

    function renderLevelState(){
        level=readLevel();
        bar.setAttribute('data-level',level);
        if(!levelsBox||typeof levelsBox.querySelectorAll!=='function')return;
        var btns=levelsBox.querySelectorAll('[data-notif-level]');
        for(var i=0;i<btns.length;i++){
            var lv=btns[i].getAttribute('data-notif-level');
            btns[i].setAttribute('aria-pressed',lv===level?'true':'false');
        }
    }

    function renderBarState(){
        if(!toggleBtn||!labelEl)return;
        var meta=LEVEL_META[level]||LEVEL_META['2'];
        if(!isBrowserSupported()){
            bar.setAttribute('data-state','unsupported');
            labelEl.textContent='不支持通知';
            toggleBtn.disabled=true;
            toggleBtn.setAttribute('aria-pressed','false');
            toggleBtn.title='当前浏览器暂不支持桌面通知，仍将按 '+meta.name+' 显示页内提醒';
            if(testBtn)testBtn.hidden=true;
            return;
        }
        var perm=window.Notification.permission;
        toggleBtn.disabled=false;
        if(perm==='denied'){
            bar.setAttribute('data-state','denied');
            labelEl.textContent='通知已拦截';
            toggleBtn.setAttribute('aria-pressed','false');
            toggleBtn.title='浏览器已阻止本站通知，请在地址栏站点权限中允许通知；页内提醒仍按 '+meta.name+' 生效';
            if(testBtn)testBtn.hidden=true;
        }else if(perm==='granted'&&isUserEnabled()){
            bar.setAttribute('data-state','enabled');
            labelEl.textContent='通知已开启';
            toggleBtn.setAttribute('aria-pressed','true');
            toggleBtn.title='已开启浏览器通知（'+meta.name+'），点击可暂时静音';
            if(testBtn)testBtn.hidden=false;
        }else if(perm==='granted'){
            bar.setAttribute('data-state','muted');
            labelEl.textContent='通知已暂停';
            toggleBtn.setAttribute('aria-pressed','false');
            toggleBtn.title='点击恢复浏览器通知提醒（当前 '+meta.name+'）';
            if(testBtn)testBtn.hidden=false;
        }else{
            bar.setAttribute('data-state','default');
            labelEl.textContent='开启通知';
            toggleBtn.setAttribute('aria-pressed','false');
            toggleBtn.title='点击授权浏览器通知（当前 '+meta.name+'）';
            if(testBtn)testBtn.hidden=true;
        }
    }

    function normalizeCaseUrl(targetUrl,caseId){
        var raw=targetUrl||'';
        var cidNum=parseInt(caseId,10);
        var fallbackCid=(isFinite(cidNum)&&cidNum>0)?String(cidNum):'';
        if(!raw){
            return fallbackCid?('/dashboard/librarian?view=cases&focus_case='+fallbackCid+'#case-'+fallbackCid):'/dashboard/librarian?view=cases';
        }
        try{
            var u=new URL(raw,window.location.href);
            var m=/^#case-(\d+)$/.exec(u.hash||'');
            var cid=(m&&m[1])||fallbackCid;
            if(u.pathname==='/dashboard/librarian'&&cid){
                if(!u.searchParams.has('focus_case'))u.searchParams.set('focus_case',cid);
                if(!u.hash)u.hash='#case-'+cid;
                return u.pathname+(u.search||'')+(u.hash||'');
            }
        }catch(e){}
        return raw;
    }

    function navigateToCase(targetUrl){
        if(!targetUrl)return;
        var norm=normalizeCaseUrl(targetUrl,null);
        try{
            var u=new URL(norm,window.location.href);
            if(u.pathname===window.location.pathname&&u.hash&&/^#(case|inbox|announcement|staff-feedback)-\d+$/.test(u.hash)&&!document.getElementById(u.hash.slice(1))){
                u.searchParams.set('r',String(Date.now()));
                window.location.href=u.toString();
                return;
            }
            window.location.href=u.toString();
            return;
        }catch(e){}
        window.location.href=norm;
    }

    function fireNativeNotification(title,body,opts){
        if(!isBrowserSupported()||window.Notification.permission!=='granted')return false;
        if(!(opts&&opts.force)&&!isUserEnabled())return false;
        try{
            var n=new window.Notification(title,{
                body:body||'',
                icon:iconUrl,
                tag:(opts&&opts.tag)?opts.tag+scopeSuffix:undefined,
                requireInteraction:Boolean(opts&&opts.requireInteraction)
            });
            n.onclick=function(){
                try{window.focus();}catch(e){}
                try{n.close();}catch(e){}
                if(opts&&opts.announcementId!==undefined&&document.getElementById('dashboard-ann-btn')){
                    try{
                        window.dispatchEvent(new CustomEvent('dashboard:open-announcements',{detail:{focusId:opts.announcementId}}));
                    }catch(e){}
                    return;
                }
                if(opts&&opts.targetUrl){navigateToCase(opts.targetUrl);}
            };
            return true;
        }catch(e){return false;}
    }

    function showToast(opts){
        if(!toastBox)return;
        while(toastBox.children.length>=4){toastBox.removeChild(toastBox.firstChild);}
        var card=document.createElement('div');
        var toneCls=opts.urgent?' notif-toast--urgent':(opts.kind==='fallback'?' notif-toast--fallback':(opts.kind==='inbound'?' notif-toast--inbound':''));
        card.className='notif-toast'+toneCls;
        var head=document.createElement('div');
        head.className='notif-toast-head';
        var badge=document.createElement('span');
        badge.className=opts.urgent?'badge urgent':(opts.kind==='fallback'?'badge ochre':(opts.kind==='inbound'?'badge teal':'badge good'));
        badge.textContent=opts.badgeText||'人工回复提醒';
        head.appendChild(badge);
        if(opts.timeText){
            var tm=document.createElement('span');
            tm.className='notif-toast-time';
            tm.textContent=opts.timeText;
            head.appendChild(tm);
        }
        var closeBtn=document.createElement('button');
        closeBtn.type='button';
        closeBtn.className='notif-toast-close';
        closeBtn.setAttribute('aria-label','关闭提醒');
        closeBtn.textContent='×';
        closeBtn.addEventListener('click',function(){if(card.parentNode)card.parentNode.removeChild(card);});
        head.appendChild(closeBtn);
        card.appendChild(head);
        var ttl=document.createElement('p');
        ttl.className='notif-toast-title';
        ttl.textContent=opts.title||'收到需人工回复的私信';
        card.appendChild(ttl);
        if(opts.body){
            var bd=document.createElement('p');
            bd.className='notif-toast-body';
            bd.textContent=opts.body;
            card.appendChild(bd);
        }
        if(opts.targetUrl){
            var foot=document.createElement('div');
            foot.className='notif-toast-foot';
            var a=document.createElement('a');
            a.className='notif-toast-link';
            a.href=opts.targetUrl;
            a.textContent=opts.linkText||'前往人工回复 →';
            a.addEventListener('click',function(ev){
                ev.preventDefault();
                if(opts.announcementId!==undefined&&document.getElementById('dashboard-ann-btn')){
                    try{
                        window.dispatchEvent(new CustomEvent('dashboard:open-announcements',{detail:{focusId:opts.announcementId}}));
                    }catch(e){}
                    if(card.parentNode)card.parentNode.removeChild(card);
                    return;
                }
                navigateToCase(opts.targetUrl);
            });
            foot.appendChild(a);
            card.appendChild(foot);
        }
        toastBox.appendChild(card);
        if(!opts.urgent){
            setTimeout(function(){if(card.parentNode)card.parentNode.removeChild(card);},16000);
        }
    }
    // System notifications can appear on a locked screen; reader content stays in the dashboard.
    var readerNotificationBody='请前往馆员工作台查看详情';
    function batchLead(items){
        for(var i=items.length-1;i>=0;i--){
            if(items[i].reason_code==='emergency')return items[i];
        }
        return items[items.length-1];
    }

    function notifyItems(items){
        if(!Array.isArray(items)||!items.length)return;
        if(items.length===1){
            var it=items[0];
            var rLabel=it.reason_label||'待人工回复';
            var title='【'+rLabel+'】需人工回复';
            var target=normalizeCaseUrl(it.target_url,it.case_id);
            fireNativeNotification(title,readerNotificationBody,{tag:'library-case-msg-'+it.notification_id,targetUrl:target,
                requireInteraction:it.reason_code==='emergency'});
            showToast({urgent:it.reason_code==='emergency',kind:it.reason_code,badgeText:rLabel,timeText:it.created_hm||'',
                title:it.reason_hint||'读者私信需人工回复',body:it.message_preview||it.summary||'',targetUrl:target});
        }else{
            var latest=items[items.length-1];
            var lead=batchLead(items);
            var hasUrgent=lead.reason_code==='emergency';
            var title=(hasUrgent?'【含紧急】':'')+'收到 '+items.length+' 条需人工回复私信';
            var body='最新（'+(lead.reason_label||'待人工回复')+'）：'+(lead.message_preview||lead.summary||'请前往馆员工作台处理');
            var target=normalizeCaseUrl(lead.target_url,lead.case_id);
            fireNativeNotification(title,readerNotificationBody,{tag:'library-case-batch-'+latest.notification_id,targetUrl:target,requireInteraction:hasUrgent});
            showToast({urgent:hasUrgent,kind:lead.reason_code,badgeText:(hasUrgent?'含紧急事项':'待人工回复'),timeText:lead.created_hm||'',title:title,body:body,targetUrl:target});
        }
    }

    function notifyInboundItems(items){
        if(!Array.isArray(items)||!items.length)return;
        if(items.length===1){
            var it=items[0];
            var rLabel=it.reason_label||'新私信';
            var isEmg=it.reason_code==='emergency';
            var title='【'+rLabel+'】收到读者消息';
            var target=it.target_url||('/dashboard/librarian?view=inbox#inbox-'+it.seq);
            fireNativeNotification(title,readerNotificationBody,{tag:'library-inbound-msg-'+it.seq,targetUrl:target,requireInteraction:isEmg});
            showToast({urgent:isEmg,kind:isEmg?'emergency':'inbound',badgeText:rLabel,timeText:it.received_hm||'',title:'收到读者新消息',
                body:it.message_preview||'',targetUrl:target,linkText:'查看读者私信 →'});
        }else{
            var latest=items[items.length-1];
            var lead=batchLead(items);
            var hasUrgent=lead.reason_code==='emergency';
            var title=(hasUrgent?'【含紧急】':'')+'收到 '+items.length+' 条读者新消息';
            var body='最新（'+(lead.reason_label||'新私信')+'）：'+(lead.message_preview||'请前往馆员工作台查看读者私信');
            var target=lead.target_url||('/dashboard/librarian?view=inbox#inbox-'+lead.seq);
            fireNativeNotification(title,readerNotificationBody,{tag:'library-inbound-batch-'+latest.seq,targetUrl:target,requireInteraction:hasUrgent});
            showToast({urgent:hasUrgent,kind:hasUrgent?'emergency':'inbound',badgeText:(hasUrgent?'含紧急消息':'新私信'),
                timeText:lead.received_hm||'',title:title,body:body,targetUrl:target,linkText:'查看读者私信 →'});
        }
    }

    function notifyMonitorAlerts(alerts){
        if(!Array.isArray(alerts)||!alerts.length)return;
        var target='/dashboard/admin/monitor';
        if(alerts.length===1){
            var it=alerts[0];
            var name=it.service_name||it.service_key||'依赖服务';
            var title='【服务不可用】'+name;
            var body=(it.checked_hm?(it.checked_hm+' · '):'')+(it.summary||'服务检测异常，请前往服务监控查看');
            fireNativeNotification(title,body,{tag:'library-monitor-down-'+it.check_id,targetUrl:target,requireInteraction:true});
            showToast({urgent:true,kind:'monitor_down',badgeText:'服务不可用',timeText:it.checked_hm||'',title:name+' 不可用',body:it.summary||
                '',targetUrl:target,linkText:'查看服务监控 →'});
        }else{
            var latest=alerts[alerts.length-1];
            var names=[];
            alerts.forEach(function(a){
                var nm=a&&(a.service_name||a.service_key);
                if(nm&&names.indexOf(nm)<0)names.push(nm);
            });
            var title='【服务不可用】'+alerts.length+' 项服务异常';
            var body=names.join('、')||'请前往服务监控查看详情';
            fireNativeNotification(title,body,{tag:'library-monitor-batch-'+latest.check_id,targetUrl:target,requireInteraction:true});
            showToast({urgent:true,kind:'monitor_down',badgeText:'服务不可用',timeText:latest.checked_hm||'',title:title,body:body,targetUrl:target,linkText:'查看服务监控 →'});
        }
    }

    function notifyAnnouncements(items){
        if(!Array.isArray(items)||!items.length)return;
        var latest=items[items.length-1];
        var hasPinned=items.some(function(x){return x&&Boolean(x.is_pinned);});
        var isLib=Boolean(document.getElementById('dashboard-ann-btn'));
        var linkTxt=isLib?'查看公告 →':'查看公告板 →';
        if(items.length===1){
            var it=items[0];
            var isPinned=Boolean(it.is_pinned);
            var isResent=!isLib&&Boolean(it.is_resent);
            var badge=isPinned?'置顶公告':(isResent?'修订重发':'新公告');
            var title=(isPinned?'【置顶公告】':(isResent?'【公告更新】':'【管理员公告】'))+(it.title||'公告通知');
            var body=(it.published_hm?(it.published_hm+' · '):'')+(it.sender_name?(it.sender_name+'：'):'')+(it.content_preview||'请前往公告板查看详情');
            var target=it.target_url||('/dashboard/announcements#announcement-'+it.announcement_id);
            fireNativeNotification(title,body,{tag:'library-announcement-'+it.announcement_id+'-'+it.publish_seq,targetUrl:target,
                announcementId:it.announcement_id,requireInteraction:isPinned});
            showToast({urgent:false,kind:(isPinned||isResent)?'fallback':'inbound',badgeText:badge,timeText:it.published_hm||'',
                title:title,body:it.content_preview||'',targetUrl:target,announcementId:it.announcement_id,linkText:linkTxt});
        }else{
            var pinnedList=items.filter(function(x){return x&&Boolean(x.is_pinned);});
            var lead=hasPinned?(pinnedList[pinnedList.length-1]||latest):latest;
            var title=(hasPinned?'【含置顶公告】':'【管理员公告】')+'收到 '+items.length+' 条公告通知';
            var body='最新：'+(lead.title||'公告通知')+(lead.content_preview?(' — '+lead.content_preview):'');
            var target=lead.target_url||('/dashboard/announcements#announcement-'+lead.announcement_id);
            fireNativeNotification(title,body,{tag:'library-announcement-batch-'+latest.publish_seq,targetUrl:target,
                announcementId:lead.announcement_id,requireInteraction:hasPinned});
            showToast({urgent:false,kind:hasPinned?'fallback':'inbound',badgeText:(hasPinned?'置顶公告':'新公告'),timeText:lead.published_hm||
                '',title:title,body:body,targetUrl:target,announcementId:lead.announcement_id,linkText:linkTxt});
        }
    }
    /* notification-feedback.js */
    function notifyStaffFeedbackItems(items){
        if(!Array.isArray(items)||!items.length)return;
        var catLabels={bug:'BUG 反馈',permission:'权限申请',suggestion:'功能建议',other:'其他事项'};
        var latest=items[items.length-1];
        if(items.length===1){
            var it=items[0];
            var catTxt=catLabels[String(it.category||'other')]||'馆员反馈';
            var title='【馆员反馈 · '+catTxt+'】'+(it.title||'新反馈');
            var who=it.submitter_name||'馆员';
            var body=(it.created_hm?(it.created_hm+' · '):'')+who+'：'+(it.content_preview||'请前往馆员反馈查看详情');
            var target=it.target_url||('/dashboard/staff-feedback?focus='+it.feedback_id+'#staff-feedback-'+it.feedback_id);
            fireNativeNotification(title,body,{tag:'library-staff-fb-'+it.feedback_id,targetUrl:target});
            showToast({urgent:false,kind:it.category==='bug'?'fallback':'inbound',badgeText:catTxt,timeText:it.created_hm||'',
                title:title,body:body,targetUrl:target,linkText:'查看馆员反馈 →'});
        }else{
            var title='收到 '+items.length+' 条新馆员反馈';
            var whoL=latest.submitter_name||'馆员';
            var body='最新（'+whoL+'）：'+(latest.title||latest.content_preview||'请前往馆员反馈查看详情');
            var target=latest.target_url||('/dashboard/staff-feedback?focus='+latest.feedback_id+'#staff-feedback-'+latest.feedback_id);
            fireNativeNotification(title,body,{tag:'library-staff-fb-batch-'+latest.feedback_id,targetUrl:target});
            showToast({urgent:false,kind:'inbound',badgeText:'馆员反馈',timeText:latest.created_hm||'',title:title,body:body,targetUrl:target,linkText:'查看馆员反馈 →'});
        }
    }

    function setLevel(nextLv){
        var norm=normalizeLevel(nextLv);
        if(norm===level){renderLevelState();return;}
        var prev=level;
        level=norm;
        writeStore(LEVEL_KEY,level);
        var shouldSync=false;
        if(level==='1'&&prev!=='1'){
            inbCursor=null;
            removeStore(INB_CURSOR_KEY);
            needInbBootstrap=true;
            shouldSync=true;
        }
        if(prev==='3'&&(level==='1'||level==='2')){
            needManualBootstrap=true;
            shouldSync=true;
        }
        renderLevelState();
        renderBarState();
        var meta=LEVEL_META[level]||LEVEL_META['2'];
        showToast({kind:'info',badgeText:meta.short,title:'提醒等级已设为 '+meta.name,body:meta.desc});
        if(shouldSync&&!inFlight&&!stopped){pollOnce();}
    }

    function requestPermissionAndEnable(){
        if(!isBrowserSupported()){renderBarState();return;}
        var meta=LEVEL_META[level]||LEVEL_META['2'];
        if(window.Notification.permission==='granted'){
            var next=!isUserEnabled();
            writeStore(ENABLED_KEY,next?'1':'0');
            renderBarState();
            if(next){
                showToast({kind:'info',badgeText:'通知已开启',title:'已恢复浏览器通知（'+meta.short+'）',body:meta.desc});
            }
            return;
        }
        if(window.Notification.permission==='denied'){
            renderBarState();
            showToast({kind:'fallback',badgeText:'浏览器已拦截',title:'请在浏览器设置中允许通知',body:'当前站点通知权限被拦截，开启后即可接收桌面提醒'});
            return;
        }
        var handled=false;
        var handlePerm=function(perm){
            if(handled)return;
            handled=true;
            if(perm==='granted'){
                writeStore(ENABLED_KEY,'1');
                renderBarState();
                var curMeta=LEVEL_META[level]||LEVEL_META['2'];
                fireNativeNotification('图书馆智能客服通知已开启（'+curMeta.short+'）',curMeta.desc,{tag:'library-notif-enabled',force:true});
                showToast({kind:'info',badgeText:'通知已开启',title:'浏览器通知已开启（'+curMeta.short+'）',body:'已发送确认通知；'+curMeta.desc});
            }else{
                renderBarState();
            }
        };
        try{
            var res=window.Notification.requestPermission(handlePerm);
            if(res&&typeof res.then==='function'){res.then(handlePerm).catch(function(){renderBarState();});}
        }catch(e){renderBarState();}
    }
    if(toggleBtn){
        toggleBtn.addEventListener('click',requestPermissionAndEnable);
    }
    if(levelsBox&&typeof levelsBox.querySelectorAll==='function'){
        var lvBtns=levelsBox.querySelectorAll('[data-notif-level]');
        for(var li=0;li<lvBtns.length;li++){
            (function(btn){
                btn.addEventListener('click',function(){setLevel(btn.getAttribute('data-notif-level'));});
            })(lvBtns[li]);
        }
    }
    if(testBtn){
        testBtn.addEventListener('click',function(){
            var meta=LEVEL_META[level]||LEVEL_META['2'];
            var ok=fireNativeNotification('测试通知 · '+meta.name,meta.desc,{tag:'library-notif-test-'+Date.now(),targetUrl:'/dashboard/librarian?view=cases',force:true});
            if(ok){
                showToast({kind:'info',badgeText:'测试已发送',title:'已触发浏览器通知（'+meta.short+'）',body:'若未看到系统弹窗，请检查操作系统免打扰或浏览器通知权限'});
            }
            else{
                showToast({kind:'fallback',badgeText:'未触发',title:'当前无法发送浏览器通知',body:'请确认浏览器已授予通知权限'});
            }
        });
    }

    function scheduleNext(){
        if(stopped)return;
        if(pollTimer)clearTimeout(pollTimer);
        var delay=document.hidden?15000:5000;
        pollTimer=setTimeout(pollOnce,delay);
    }

    function pollOnce(){
        if(stopped||inFlight)return;
        inFlight=true;
        lastPollAt=Date.now();
        var storedCur=readCursor();
        if(storedCur!==null&&(cursor===null||storedCur>cursor))cursor=storedCur;
        var storedMon=readMonCursor();
        if(storedMon!==null&&(monCursor===null||storedMon>monCursor))monCursor=storedMon;
        var storedInb=readInbCursor();
        if(!needInbBootstrap&&storedInb!==null&&(inbCursor===null||storedInb>inbCursor))inbCursor=storedInb;
        var storedAnn=readAnnCursor();
        if(storedAnn!==null&&(annCursor===null||storedAnn>annCursor))annCursor=storedAnn;
        var storedStaffFb=readStaffFbCursor();
        if(storedStaffFb!==null&&(staffFbCursor===null||storedStaffFb>staffFbCursor))staffFbCursor=storedStaffFb;
        var pollLevel=readLevel();
        level=pollLevel;
        var sentInbCursor=(pollLevel==='1'&&!needInbBootstrap&&inbCursor!==null)?inbCursor:null;
        var qParts=[];
        if(cursor!==null)qParts.push('after_id='+encodeURIComponent(String(cursor)));
        if(monCursor!==null)qParts.push('after_monitor_id='+encodeURIComponent(String(monCursor)));
        if(sentInbCursor!==null)qParts.push('after_inbound_id='+encodeURIComponent(String(sentInbCursor)));
        if(annCursor!==null)qParts.push('after_announcement_seq='+encodeURIComponent(String(annCursor)));
        if(staffFbCursor!==null)qParts.push('after_staff_feedback_id='+encodeURIComponent(String(staffFbCursor)));
        var url=qParts.length?(pollUrl+'?'+qParts.join('&')):pollUrl;
        var headers={'Accept':'application/json'};
        if(notificationScope)headers['X-Dashboard-Notification-Scope']=notificationScope;
        fetch(url,{credentials:'same-origin',cache:'no-store',headers:headers})
        .then(function(r){
            if(r.status===401||r.status===403||r.status===404){stopped=true;return null;}
            return r.ok?r.json():null;
        })
        .then(function(d){
            if(!d||typeof d!=='object')return;
            updateCounts(d.open_count,d.emergency_count);
            var curLevel=readLevel();
            level=curLevel;
            var hasNewActivity=false;
            var coveredCaseIds={};
            var coveredSeqs={};
            if(typeof d.monitor_latest_id==='number'||typeof d.monitor_latest_id==='string'){
                var latestMon=parseInt(d.monitor_latest_id,10);
                if(isFinite(latestMon)&&latestMon>=0){
                    if(monCursor===null){
                        monCursor=latestMon;
                        writeStore(MON_CURSOR_KEY,monCursor);
                    }else{
                        var latestMonStored=readMonCursor();
                        var effMon=(latestMonStored!==null&&latestMonStored>monCursor)?latestMonStored:monCursor;
                        var rawAlerts=Array.isArray(d.monitor_alerts)?d.monitor_alerts:[];
                        var monTruncated=(typeof d.monitor_has_more==='boolean')?d.monitor_has_more:(rawAlerts.length>=10);
                        if(!monTruncated&&latestMon<effMon){
                            monCursor=latestMon;
                            writeStore(MON_CURSOR_KEY,monCursor);
                        }else{
                            var freshAlerts=rawAlerts.filter(function(it){return it&&parseInt(it.check_id,10)>effMon;});
                            var maxMonItem=effMon;
                            rawAlerts.forEach(function(it){
                                var cid=parseInt(it&&it.check_id,10);
                                if(isFinite(cid)&&cid>maxMonItem)maxMonItem=cid;
                            });
                            var maxMon=monTruncated?maxMonItem:(latestMon>maxMonItem?latestMon:maxMonItem);
                            monCursor=maxMon;
                            writeStore(MON_CURSOR_KEY,monCursor);
                            if(freshAlerts.length){notifyMonitorAlerts(freshAlerts);}
                        }
                    }
                }
            }
            var latestId=parseInt(d.latest_id,10);
            if(!isFinite(latestId)||latestId<0)latestId=0;
            if(cursor===null){
                cursor=latestId;
                writeStore(CURSOR_KEY,cursor);
                needManualBootstrap=false;
            }else{
                var latestStored=readCursor();
                var effectiveCur=(latestStored!==null&&latestStored>cursor)?latestStored:cursor;
                var rawItems=Array.isArray(d.items)?d.items:[];
                var truncated=(d.has_more===true)||(rawItems.length>=20);
                if(!truncated&&latestId<effectiveCur){
                    cursor=latestId;
                    writeStore(CURSOR_KEY,cursor);
                    needManualBootstrap=false;
                }else{
                    var fresh=rawItems.filter(function(it){return it&&parseInt(it.notification_id,10)>effectiveCur;});
                    var maxItemId=effectiveCur;
                    rawItems.forEach(function(it){
                        var nid=parseInt(it&&it.notification_id,10);
                        if(isFinite(nid)&&nid>maxItemId)maxItemId=nid;
                    });
                    var maxSeen=truncated?maxItemId:(latestId>maxItemId?latestId:maxItemId);
                    cursor=maxSeen;
                    writeStore(CURSOR_KEY,cursor);
                    var manualToAlert=fresh;
                    if(curLevel==='3'||needManualBootstrap){
                        manualToAlert=fresh.filter(function(it){return it&&it.reason_code==='emergency';});
                    }
                    needManualBootstrap=false;
                    if(fresh.length){hasNewActivity=true;}
                    if(manualToAlert.length){
                        manualToAlert.forEach(function(it){
                            if(it&&it.case_id)coveredCaseIds[String(it.case_id)]=true;
                            if(it&&it.event_seq)coveredSeqs[String(it.event_seq)]=true;
                        });
                        notifyItems(manualToAlert);
                    }
                }
            }
            if(typeof d.inbound_latest_id==='number'||typeof d.inbound_latest_id==='string'){
                var latestInb=parseInt(d.inbound_latest_id,10);
                if(isFinite(latestInb)&&latestInb>=0){
                    if(curLevel!=='1'||sentInbCursor===null||needInbBootstrap||inbCursor===null){
                        inbCursor=latestInb;
                        writeStore(INB_CURSOR_KEY,inbCursor);
                        needInbBootstrap=false;
                    }else{
                        var latestInbStored=readInbCursor();
                        var effInb=(latestInbStored!==null&&latestInbStored>inbCursor)?latestInbStored:inbCursor;
                        var rawInb=Array.isArray(d.inbound_items)?d.inbound_items:[];
                        var inbTruncated=(d.inbound_has_more===true)||(rawInb.length>=20);
                        if(!inbTruncated&&latestInb<effInb){
                            inbCursor=latestInb;
                            writeStore(INB_CURSOR_KEY,inbCursor);
                        }else{
                            var freshInb=rawInb.filter(function(it){return it&&parseInt(it.seq,10)>effInb;});
                            var maxInbItem=effInb;
                            rawInb.forEach(function(it){
                                var sq=parseInt(it&&it.seq,10);
                                if(isFinite(sq)&&sq>maxInbItem)maxInbItem=sq;
                            });
                            var maxInb=inbTruncated?maxInbItem:(latestInb>maxInbItem?latestInb:maxInbItem);
                            inbCursor=maxInb;
                            writeStore(INB_CURSOR_KEY,inbCursor);
                            if(freshInb.length){
                                hasNewActivity=true;
                                var dedupInb=freshInb.filter(function(it){
                                    if(!it)return false;
                                    if(it.staff_case_id&&coveredCaseIds[String(it.staff_case_id)])return false;
                                    if(it.seq&&coveredSeqs[String(it.seq)])return false;
                                    return true;
                                });
                                if(dedupInb.length){notifyInboundItems(dedupInb);}
                            }
                        }
                    }
                }
            }
            var annHadFresh=false,annLatestTitle='',annLatestId=null;
            if(typeof d.announcement_latest_seq==='number'||typeof d.announcement_latest_seq==='string'){
                var latestAnn=parseInt(d.announcement_latest_seq,10);
                if(isFinite(latestAnn)&&latestAnn>=0){
                    if(annCursor===null){
                        annCursor=latestAnn;
                        writeStore(ANN_CURSOR_KEY,annCursor);
                    }else{
                        var latestAnnStored=readAnnCursor();
                        var effAnn=(latestAnnStored!==null&&latestAnnStored>annCursor)?latestAnnStored:annCursor;
                        var rawAnns=Array.isArray(d.announcement_items)?d.announcement_items:[];
                        var annTruncated=(d.announcement_has_more===true)||(rawAnns.length>=20);
                        if(!annTruncated&&latestAnn<effAnn){
                            annCursor=latestAnn;
                            writeStore(ANN_CURSOR_KEY,annCursor);
                        }else{
                            var freshAnns=rawAnns.filter(function(it){return it&&parseInt(it.publish_seq,10)>effAnn;});
                            var maxAnnItem=effAnn;
                            rawAnns.forEach(function(it){
                                var ps=parseInt(it&&it.publish_seq,10);
                                if(isFinite(ps)&&ps>maxAnnItem)maxAnnItem=ps;
                            });
                            var maxAnn=annTruncated?maxAnnItem:(latestAnn>maxAnnItem?latestAnn:maxAnnItem);
                            annCursor=maxAnn;
                            writeStore(ANN_CURSOR_KEY,annCursor);
                            if(freshAnns.length){
                                hasNewActivity=true;
                                annHadFresh=true;
                                var lastFreshAnn=freshAnns[freshAnns.length-1];
                                if(lastFreshAnn){
                                    annLatestTitle=String(lastFreshAnn.title||'');
                                    annLatestId=lastFreshAnn.announcement_id||null;
                                }
                                if(notificationLevelsByKind.announcement.includes(curLevel)){notifyAnnouncements(freshAnns);}
                            }
                        }
                    }
                }
            }
            if(typeof d.announcement_unread_count==='number'||typeof d.announcement_unread_count==='string'){
                var unreadCnt=Math.max(0,parseInt(d.announcement_unread_count,10)||0);
                var totCnt=Math.max(0,parseInt(d.announcement_total_count,10)||0);
                var latSeq=Math.max(0,parseInt(d.announcement_latest_seq,10)||0);
                if(!annLatestTitle&&typeof d.announcement_latest_title==='string'&&d.announcement_latest_title){annLatestTitle=d.announcement_latest_title;}
                if(annLatestId===null&&d.announcement_latest_id!==undefined&&d.announcement_latest_id!==null){annLatestId=d.announcement_latest_id;}
                try{
                    window.dispatchEvent(new CustomEvent('dashboard:announcement-state',{detail:{unreadCount:unreadCnt,totalCount:totCnt,
                            latestSeq:latSeq,hasNew:annHadFresh,latestTitle:annLatestTitle,latestId:annLatestId}}));
                }catch(e){}
            }
            var canNotifyStaffFeedback=notificationLevelsByKind.staff_feedback.includes(curLevel);
            if(typeof d.staff_feedback_open_count==='number'||typeof d.staff_feedback_open_count==='string'){
                updateStaffFeedbackBadge(d.staff_feedback_open_count);
            }else if(typeof d.staff_feedback_unread_reply_count==='number'||typeof d.staff_feedback_unread_reply_count==='string'){
                updateStaffFeedbackBadge(d.staff_feedback_unread_reply_count);
                checkMyFeedback(d,canNotifyStaffFeedback);
            }
            if(typeof d.staff_feedback_latest_id==='number'||typeof d.staff_feedback_latest_id==='string'){
                var latestFb=parseInt(d.staff_feedback_latest_id,10);
                if(isFinite(latestFb)&&latestFb>=0){
                    if(staffFbCursor===null){
                        staffFbCursor=latestFb;
                        writeStore(STAFF_FB_CURSOR_KEY,staffFbCursor);
                    }else{
                        var latestFbStored=readStaffFbCursor();
                        var effFb=(latestFbStored!==null&&latestFbStored>staffFbCursor)?latestFbStored:staffFbCursor;
                        var rawFb=Array.isArray(d.staff_feedback_items)?d.staff_feedback_items:[];
                        var fbTruncated=(d.staff_feedback_has_more===true)||(rawFb.length>=20);
                        if(!fbTruncated&&latestFb<effFb){
                            staffFbCursor=latestFb;
                            writeStore(STAFF_FB_CURSOR_KEY,staffFbCursor);
                        }else{
                            var freshFb=rawFb.filter(function(it){return it&&parseInt(it.feedback_id,10)>effFb;});
                            var maxFbItem=effFb;
                            rawFb.forEach(function(it){
                                var fid=parseInt(it&&it.feedback_id,10);
                                if(isFinite(fid)&&fid>maxFbItem)maxFbItem=fid;
                            });
                            var maxFb=fbTruncated?maxFbItem:(latestFb>maxFbItem?latestFb:maxFbItem);
                            staffFbCursor=maxFb;
                            writeStore(STAFF_FB_CURSOR_KEY,staffFbCursor);
                            if(freshFb.length){
                                hasNewActivity=true;
                                if(canNotifyStaffFeedback){notifyStaffFeedbackItems(freshFb);}
                            }
                        }
                    }
                }
            }
            if(hasNewActivity){
                try{
                    window.dispatchEvent(new CustomEvent('dashboard:new-messages'));
                }catch(e){}
            }
        })
        .catch(function(){})
        .then(function(){inFlight=false;scheduleNext();});
    }
    window.addEventListener('storage',function(e){
        if(!e)return;
        if(e.key===ENABLED_KEY){renderBarState();}
        else if(e.key===LEVEL_KEY){
            var prevLv=level;
            renderLevelState();
            renderBarState();
            if(level==='1'&&prevLv!=='1'){
                var ic=readInbCursor();
                inbCursor=ic;
                if(ic===null)needInbBootstrap=true;
            }
        }
        else if(e.key===CURSOR_KEY){
            var c=readCursor();
            if(c!==null&&(cursor===null||c>cursor))cursor=c;
        }
        else if(e.key===MON_CURSOR_KEY){
            var mc=readMonCursor();
            if(mc!==null&&(monCursor===null||mc>monCursor))monCursor=mc;
        }
        else if(e.key===INB_CURSOR_KEY){
            var ic2=readInbCursor();
            if(ic2===null){inbCursor=null;}else if(inbCursor===null||
            ic2>inbCursor){inbCursor=ic2;needInbBootstrap=false;}
        }
        else if(e.key===ANN_CURSOR_KEY){
            var ac=readAnnCursor();
            if(ac!==null&&(annCursor===null||ac>annCursor))annCursor=ac;
        }
        else if(e.key===STAFF_FB_CURSOR_KEY){
            var fc=readStaffFbCursor();
            if(fc!==null&&(staffFbCursor===null||fc>staffFbCursor))staffFbCursor=fc;
        }
    });
    function wakePoll(){
        if(document.hidden||stopped)return;
        if(!inFlight&&(Date.now()-lastPollAt)>1000){pollOnce();}
        else if(!inFlight){scheduleNext();}
    }
    document.addEventListener('visibilitychange',wakePoll);
    if(window.addEventListener)window.addEventListener('focus',wakePoll);
    updateCounts(bar.getAttribute('data-initial-open'),bar.getAttribute('data-initial-emergency'));
    renderLevelState();
    renderBarState();
    pollOnce();
})();
