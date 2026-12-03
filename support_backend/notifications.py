"""Browser notification helpers, reason classification, sidebar UI, and CSP-hashed client script."""

from __future__ import annotations

import base64
import hashlib
import html
from typing import Final

FALLBACK_STAGE_PATHS: Final[frozenset[str]] = frozenset(
    {
        "tier2_fallback",
        "tier2_unavailable_fallback",
        "tier2_error_fallback",
        "decision_unknown_fallback",
        "clarify_limit_fallback",
    }
)

STAFF_ACTION_STAGE_PATHS: Final[frozenset[str]] = frozenset(
    {
        "decision_staff",
        "tier2_staff",
    }
)

FOLLOWUP_STAGE_PATHS: Final[frozenset[str]] = frozenset(
    {
        "decision_case_followup",
        "fallback_case_followup",
        "staff_case_appended",
        "reopened_closed_case_followup",
    }
)

NOTIFICATION_POLL_PATH: Final[str] = "/dashboard/notifications/poll"
NOTIFICATION_ICON_PATH: Final[str] = "/dashboard/static/assets/stu-logo-color.png"

_BELL_ICON_SVG: Final[str] = (
    '<svg class="notif-icon" width="14" height="14" viewBox="0 0 16 16" fill="none" '
    'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M4.2 6.6a3.8 3.8 0 1 1 7.6 0c0 3 1.2 4.1 1.7 4.6H2.5c.5-.5 1.7-1.6 1.7-4.6Z"/>'
    '<path d="M6.6 13.2a1.5 1.5 0 0 0 2.8 0"/>'
    "</svg>"
)


def classify_notification_reason(
    *,
    case_kind: str,
    stage_path: str = "",
    reader_msg_index: int = 1,
) -> tuple[str, str, str]:
    """Return (reason_code, reason_label, reason_hint) for a manual-reply notification item."""
    kind = (case_kind or "").strip().lower()
    stage = (stage_path or "").strip().lower()
    if kind == "emergency":
        return ("emergency", "紧急事项", "紧急私信需立即人工处理")
    if stage in FOLLOWUP_STAGE_PATHS or reader_msg_index > 1:
        return ("followup", "读者追问", "已有工单收到读者新追问，请人工回复")
    if stage in FALLBACK_STAGE_PATHS:
        return ("fallback", "智能客服兜底", "智能客服已回退兜底，请尽快人工回复")
    if stage in STAFF_ACTION_STAGE_PATHS:
        return ("staff_action", "需人工跟进", "读者诉求需人工核实处理")
    return ("staff_todo", "待人工回复", "收到需人工回复的读者私信")


def truncate_notification_text(text: str, *, limit: int = 120) -> str:
    """Collapse whitespace and truncate preview text for safe notification display."""
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return f"{cleaned[: max(1, limit - 1)]}…"


def build_case_target_url(case_id: int) -> str:
    """Build a librarian workbench URL that auto-pages to the target case anchor."""
    cid = int(case_id)
    return f"/dashboard/librarian?view=cases&focus_case={cid}#case-{cid}"


def render_notification_sidebar_control(*, open_count: int = 0, emergency_count: int = 0) -> str:
    """Render the Reading Room sidebar notification toggle & test control."""
    safe_open = max(0, int(open_count))
    safe_emg = max(0, int(emergency_count))
    return (
        '<div class="notif-bar" id="dashboard-notif-bar" '
        f'data-poll-url="{html.escape(NOTIFICATION_POLL_PATH, quote=True)}" '
        f'data-icon-url="{html.escape(NOTIFICATION_ICON_PATH, quote=True)}" '
        f'data-initial-open="{safe_open}" data-initial-emergency="{safe_emg}" '
        'data-state="checking">'
        '<button type="button" class="notif-toggle-btn" id="dashboard-notif-toggle" '
        'aria-pressed="false" title="开启浏览器桌面通知，在私信兜底或需人工回复时提醒">'
        '<span class="notif-dot" aria-hidden="true"></span>'
        f"{_BELL_ICON_SVG}"
        '<span class="notif-label" id="dashboard-notif-label">浏览器通知</span>'
        "</button>"
        '<button type="button" class="notif-test-btn" id="dashboard-notif-test" '
        'title="发送一条测试浏览器通知" hidden>测试</button>'
        "</div>"
    )


def render_notification_toast_region() -> str:
    """Render the accessible live region for in-page feedback and manual-reply alert toasts."""
    return (
        '<div class="notif-toast-stack" id="dashboard-notif-toasts" '
        'role="region" aria-label="页面反馈与人工回复提醒" aria-live="polite"></div>'
    )


NOTICE_TOAST_SCRIPT: Final[str] = (
    "(function(){"
    "function promote(){"
    "var toastBox=document.getElementById('dashboard-notif-toasts');"
    "var mainEl=document.getElementById('main-content');"
    "if(!toastBox||!mainEl)return;"
    "var nodes=mainEl.querySelectorAll('p.form-notice');"
    "if(!nodes||!nodes.length)return;"
    "var skipSel='section,article,form,.panel,.eval-progress-card,details';"
    "for(var i=0;i<nodes.length;i++){"
    "var el=nodes[i];"
    "if(!el||el.hidden||el.getAttribute('data-promoted-toast')==='1')continue;"
    "if(typeof el.closest==='function'&&el.closest(skipSel))continue;"
    "var text=String(el.textContent||'').trim();"
    "if(!text)continue;"
    "var isErr=el.classList.contains('form-notice--error')||el.getAttribute('role')==='alert';"
    "var isWarn=!isErr&&el.classList.contains('form-notice--warn');"
    "while(toastBox.children.length>=4){toastBox.removeChild(toastBox.firstChild);}"
    "var card=document.createElement('div');"
    "card.className='notif-toast notif-toast--notice'+(isErr?' notif-toast--urgent':(isWarn?' notif-toast--fallback':' notif-toast--success'));"
    "if(isErr){card.setAttribute('role','alert');}"
    "var head=document.createElement('div');"
    "head.className='notif-toast-head';"
    "var badge=document.createElement('span');"
    "badge.className=isErr?'badge urgent':(isWarn?'badge ochre':'badge good');"
    "badge.textContent=isErr?'操作失败':(isWarn?'操作提示':'操作反馈');"
    "head.appendChild(badge);"
    "var closeBtn=document.createElement('button');"
    "closeBtn.type='button';"
    "closeBtn.className='notif-toast-close';"
    "closeBtn.setAttribute('aria-label','关闭提示');"
    "closeBtn.textContent='×';"
    "closeBtn.addEventListener('click',(function(c){return function(){if(c.parentNode)c.parentNode.removeChild(c);};})(card));"
    "head.appendChild(closeBtn);"
    "card.appendChild(head);"
    "var ttl=document.createElement('p');"
    "ttl.className='notif-toast-title';"
    "ttl.textContent=text;"
    "card.appendChild(ttl);"
    "toastBox.appendChild(card);"
    "el.hidden=true;"
    "el.setAttribute('data-promoted-toast','1');"
    "if(!isErr){"
    "(function(c,ms){setTimeout(function(){if(c.parentNode)c.parentNode.removeChild(c);},ms);})(card,isWarn?12000:8000);"
    "}"
    "}"
    "}"
    "if(typeof window!=='undefined'&&window.addEventListener)window.addEventListener('dashboard:content-swapped',promote);"
    "promote();"
    "})();"
)

NOTICE_TOAST_SCRIPT_SHA256: Final[str] = base64.b64encode(
    hashlib.sha256(NOTICE_TOAST_SCRIPT.encode("utf-8")).digest()
).decode("ascii")


NOTIFICATION_SCRIPT: Final[str] = (
    "(function(){"
    "var bar=document.getElementById('dashboard-notif-bar');"
    "if(!bar)return;"
    "var toggleBtn=document.getElementById('dashboard-notif-toggle');"
    "var labelEl=document.getElementById('dashboard-notif-label');"
    "var testBtn=document.getElementById('dashboard-notif-test');"
    "var toastBox=document.getElementById('dashboard-notif-toasts');"
    "var navBadge=document.querySelector('[data-notif-open-badge]');"
    "var pollUrl=bar.getAttribute('data-poll-url')||'/dashboard/notifications/poll';"
    "var iconUrl=bar.getAttribute('data-icon-url')||'/dashboard/static/assets/stu-logo-color.png';"
    "var ENABLED_KEY='library_dashboard_notif_enabled_v1';"
    "var CURSOR_KEY='library_dashboard_notif_cursor_v1';"
    "var MON_CURSOR_KEY='library_dashboard_monitor_cursor_v1';"
    "var baseTitle=document.title;"
    "var pollTimer=null;"
    "var lastPollAt=0;"
    "var stopped=false;"
    "var inFlight=false;"
    "function readStore(k){try{return window.localStorage?window.localStorage.getItem(k):null;}catch(e){return null;}}"
    "function writeStore(k,v){try{if(window.localStorage)window.localStorage.setItem(k,String(v));}catch(e){}}"
    "function readCursor(){var raw=readStore(CURSOR_KEY);if(raw===null||raw==='')return null;var n=parseInt(raw,10);return (isFinite(n)&&n>=0)?n:null;}"
    "function readMonCursor(){var raw=readStore(MON_CURSOR_KEY);if(raw===null||raw==='')return null;var n=parseInt(raw,10);return (isFinite(n)&&n>=0)?n:null;}"
    "var cursor=readCursor();"
    "var monCursor=readMonCursor();"
    "function isBrowserSupported(){"
    "return (typeof window!=='undefined'&&'Notification' in window&&typeof window.Notification==='function'&&window.isSecureContext!==false);"
    "}"
    "function isUserEnabled(){"
    "var raw=readStore(ENABLED_KEY);"
    "return raw===null?true:(raw==='1');"
    "}"
    "function updateCounts(openCount,emgCount){"
    "var oc=Math.max(0,parseInt(openCount,10)||0);"
    "var ec=Math.max(0,parseInt(emgCount,10)||0);"
    "if(navBadge){"
    "if(oc>0){navBadge.textContent=oc>99?'99+':String(oc);navBadge.hidden=false;navBadge.classList.toggle('nav-count--urgent',ec>0);}"
    "else{navBadge.textContent='';navBadge.hidden=true;navBadge.classList.remove('nav-count--urgent');}"
    "}"
    "document.title=oc>0?('('+oc+' 待回复) '+baseTitle):baseTitle;"
    "}"
    "function renderBarState(){"
    "if(!toggleBtn||!labelEl)return;"
    "if(!isBrowserSupported()){"
    "bar.setAttribute('data-state','unsupported');"
    "labelEl.textContent='不支持通知';"
    "toggleBtn.disabled=true;"
    "toggleBtn.setAttribute('aria-pressed','false');"
    "toggleBtn.title='当前浏览器或上下文不支持桌面通知，仍将显示页内提醒';"
    "if(testBtn)testBtn.hidden=true;"
    "return;"
    "}"
    "var perm=window.Notification.permission;"
    "toggleBtn.disabled=false;"
    "if(perm==='denied'){"
    "bar.setAttribute('data-state','denied');"
    "labelEl.textContent='通知已拦截';"
    "toggleBtn.setAttribute('aria-pressed','false');"
    "toggleBtn.title='浏览器已阻止本站通知，请在地址栏站点权限中允许通知；页内提醒仍正常生效';"
    "if(testBtn)testBtn.hidden=true;"
    "}else if(perm==='granted'&&isUserEnabled()){"
    "bar.setAttribute('data-state','enabled');"
    "labelEl.textContent='通知已开启';"
    "toggleBtn.setAttribute('aria-pressed','true');"
    "toggleBtn.title='已开启浏览器通知，点击可暂时静音';"
    "if(testBtn)testBtn.hidden=false;"
    "}else if(perm==='granted'){"
    "bar.setAttribute('data-state','muted');"
    "labelEl.textContent='通知已暂停';"
    "toggleBtn.setAttribute('aria-pressed','false');"
    "toggleBtn.title='点击恢复浏览器通知提醒';"
    "if(testBtn)testBtn.hidden=false;"
    "}else{"
    "bar.setAttribute('data-state','default');"
    "labelEl.textContent='开启通知';"
    "toggleBtn.setAttribute('aria-pressed','false');"
    "toggleBtn.title='点击授权浏览器通知，兜底或需人工回复私信将即时提醒';"
    "if(testBtn)testBtn.hidden=true;"
    "}"
    "}"
    "function normalizeCaseUrl(targetUrl,caseId){"
    "var raw=targetUrl||'';"
    "var cidNum=parseInt(caseId,10);"
    "var fallbackCid=(isFinite(cidNum)&&cidNum>0)?String(cidNum):'';"
    "if(!raw){return fallbackCid?('/dashboard/librarian?view=cases&focus_case='+fallbackCid+'#case-'+fallbackCid):'/dashboard/librarian?view=cases';}"
    "try{"
    "var u=new URL(raw,window.location.href);"
    "var m=/^#case-(\\d+)$/.exec(u.hash||'');"
    "var cid=(m&&m[1])||fallbackCid;"
    "if(u.pathname==='/dashboard/librarian'&&cid){"
    "if(!u.searchParams.has('focus_case'))u.searchParams.set('focus_case',cid);"
    "if(!u.hash)u.hash='#case-'+cid;"
    "return u.pathname+(u.search||'')+(u.hash||'');"
    "}"
    "}catch(e){}"
    "return raw;"
    "}"
    "function navigateToCase(targetUrl){"
    "if(!targetUrl)return;"
    "var norm=normalizeCaseUrl(targetUrl,null);"
    "try{"
    "var u=new URL(norm,window.location.href);"
    "if(u.pathname===window.location.pathname&&u.hash&&/^#case-\\d+$/.test(u.hash)&&!document.getElementById(u.hash.slice(1))){"
    "u.searchParams.set('r',String(Date.now()));"
    "window.location.href=u.toString();"
    "return;"
    "}"
    "window.location.href=u.toString();"
    "return;"
    "}catch(e){}"
    "window.location.href=norm;"
    "}"
    "function fireNativeNotification(title,body,opts){"
    "if(!isBrowserSupported()||window.Notification.permission!=='granted')return false;"
    "if(!(opts&&opts.force)&&!isUserEnabled())return false;"
    "try{"
    "var n=new window.Notification(title,{"
    "body:body||'',"
    "icon:iconUrl,"
    "tag:(opts&&opts.tag)||undefined,"
    "requireInteraction:Boolean(opts&&opts.requireInteraction)"
    "});"
    "n.onclick=function(){"
    "try{window.focus();}catch(e){}"
    "try{n.close();}catch(e){}"
    "if(opts&&opts.targetUrl){navigateToCase(opts.targetUrl);}"
    "};"
    "return true;"
    "}catch(e){return false;}"
    "}"
    "function showToast(opts){"
    "if(!toastBox)return;"
    "while(toastBox.children.length>=4){toastBox.removeChild(toastBox.firstChild);}"
    "var card=document.createElement('div');"
    "card.className='notif-toast'+(opts.urgent?' notif-toast--urgent':(opts.kind==='fallback'?' notif-toast--fallback':''));"
    "var head=document.createElement('div');"
    "head.className='notif-toast-head';"
    "var badge=document.createElement('span');"
    "badge.className=opts.urgent?'badge urgent':(opts.kind==='fallback'?'badge ochre':'badge good');"
    "badge.textContent=opts.badgeText||'人工回复提醒';"
    "head.appendChild(badge);"
    "if(opts.timeText){"
    "var tm=document.createElement('span');"
    "tm.className='notif-toast-time';"
    "tm.textContent=opts.timeText;"
    "head.appendChild(tm);"
    "}"
    "var closeBtn=document.createElement('button');"
    "closeBtn.type='button';"
    "closeBtn.className='notif-toast-close';"
    "closeBtn.setAttribute('aria-label','关闭提醒');"
    "closeBtn.textContent='×';"
    "closeBtn.addEventListener('click',function(){if(card.parentNode)card.parentNode.removeChild(card);});"
    "head.appendChild(closeBtn);"
    "card.appendChild(head);"
    "var ttl=document.createElement('p');"
    "ttl.className='notif-toast-title';"
    "ttl.textContent=opts.title||'收到需人工回复的私信';"
    "card.appendChild(ttl);"
    "if(opts.body){"
    "var bd=document.createElement('p');"
    "bd.className='notif-toast-body';"
    "bd.textContent=opts.body;"
    "card.appendChild(bd);"
    "}"
    "if(opts.targetUrl){"
    "var foot=document.createElement('div');"
    "foot.className='notif-toast-foot';"
    "var a=document.createElement('a');"
    "a.className='notif-toast-link';"
    "a.href=opts.targetUrl;"
    "a.textContent=opts.linkText||'前往人工回复 →';"
    "a.addEventListener('click',function(ev){ev.preventDefault();navigateToCase(opts.targetUrl);});"
    "foot.appendChild(a);"
    "card.appendChild(foot);"
    "}"
    "toastBox.appendChild(card);"
    "if(!opts.urgent){"
    "setTimeout(function(){if(card.parentNode)card.parentNode.removeChild(card);},16000);"
    "}"
    "}"
    "function notifyItems(items){"
    "if(!Array.isArray(items)||!items.length)return;"
    "var latest=items[items.length-1];"
    "var hasUrgent=items.some(function(x){return x&&x.reason_code==='emergency';});"
    "if(items.length===1){"
    "var it=items[0];"
    "var rLabel=it.reason_label||'待人工回复';"
    "var title='【'+rLabel+'】需人工回复';"
    "var body=(it.created_hm?(it.created_hm+' · '):'')+(it.message_preview||it.summary||'请查看馆员工作台处理读者私信');"
    "var target=normalizeCaseUrl(it.target_url,it.case_id);"
    "fireNativeNotification(title,body,{tag:'library-case-msg-'+it.notification_id,targetUrl:target,requireInteraction:it.reason_code==='emergency'});"
    "showToast({urgent:it.reason_code==='emergency',kind:it.reason_code,badgeText:rLabel,timeText:it.created_hm||'',title:it.reason_hint||'读者私信需人工回复',body:it.message_preview||it.summary||'',targetUrl:target});"
    "}else{"
    "var lead=hasUrgent?(items.filter(function(x){return x&&x.reason_code==='emergency';})[0]||latest):latest;"
    "var title=(hasUrgent?'【含紧急】':'')+'收到 '+items.length+' 条需人工回复私信';"
    "var body='最新（'+(lead.reason_label||'待人工回复')+'）：'+(lead.message_preview||lead.summary||'请前往馆员工作台处理');"
    "var target=normalizeCaseUrl(lead.target_url,lead.case_id);"
    "fireNativeNotification(title,body,{tag:'library-case-batch-'+latest.notification_id,targetUrl:target,requireInteraction:hasUrgent});"
    "showToast({urgent:hasUrgent,kind:lead.reason_code,badgeText:(hasUrgent?'含紧急事项':'待人工回复'),timeText:lead.created_hm||'',title:title,body:body,targetUrl:target});"
    "}"
    "}"
    "function notifyMonitorAlerts(alerts){"
    "if(!Array.isArray(alerts)||!alerts.length)return;"
    "var target='/dashboard/admin/monitor';"
    "if(alerts.length===1){"
    "var it=alerts[0];"
    "var name=it.service_name||it.service_key||'依赖服务';"
    "var title='【服务不可用】'+name;"
    "var body=(it.checked_hm?(it.checked_hm+' · '):'')+(it.summary||'服务探活失败，请检查服务监控');"
    "fireNativeNotification(title,body,{tag:'library-monitor-down-'+it.check_id,targetUrl:target,requireInteraction:true});"
    "showToast({urgent:true,kind:'monitor_down',badgeText:'服务不可用',timeText:it.checked_hm||'',title:name+' 不可用',body:it.summary||'',targetUrl:target,linkText:'查看服务监控 →'});"
    "}else{"
    "var latest=alerts[alerts.length-1];"
    "var names=[];"
    "alerts.forEach(function(a){var nm=a&&(a.service_name||a.service_key);if(nm&&names.indexOf(nm)<0)names.push(nm);});"
    "var title='【服务不可用】'+alerts.length+' 项服务异常';"
    "var body=names.join('、')||'请前往服务监控查看详情';"
    "fireNativeNotification(title,body,{tag:'library-monitor-batch-'+latest.check_id,targetUrl:target,requireInteraction:true});"
    "showToast({urgent:true,kind:'monitor_down',badgeText:'服务不可用',timeText:latest.checked_hm||'',title:title,body:body,targetUrl:target,linkText:'查看服务监控 →'});"
    "}"
    "}"
    "function requestPermissionAndEnable(){"
    "if(!isBrowserSupported()){renderBarState();return;}"
    "if(window.Notification.permission==='granted'){"
    "var next=!isUserEnabled();"
    "writeStore(ENABLED_KEY,next?'1':'0');"
    "renderBarState();"
    "if(next){"
    "showToast({kind:'info',badgeText:'通知已开启',title:'已恢复浏览器通知',body:'当智能客服兜底或出现需人工回复私信时将即时提醒'});"
    "}"
    "return;"
    "}"
    "if(window.Notification.permission==='denied'){"
    "renderBarState();"
    "showToast({kind:'fallback',badgeText:'浏览器已拦截',title:'请在浏览器设置中允许通知',body:'当前站点通知权限被拦截，开启后即可接收桌面人工回复提醒'});"
    "return;"
    "}"
    "var handled=false;"
    "var handlePerm=function(perm){"
    "if(handled)return;"
    "handled=true;"
    "if(perm==='granted'){"
    "writeStore(ENABLED_KEY,'1');"
    "renderBarState();"
    "fireNativeNotification('图书馆智能客服通知已开启','当私信触发兜底或需要人工回复时，将在此提醒管理员处理',{tag:'library-notif-enabled',force:true});"
    "showToast({kind:'info',badgeText:'通知已开启',title:'浏览器通知已开启',body:'已发送确认通知；收到兜底或人工待办私信时将即时提醒'});"
    "}else{"
    "renderBarState();"
    "}"
    "};"
    "try{"
    "var res=window.Notification.requestPermission(handlePerm);"
    "if(res&&typeof res.then==='function'){res.then(handlePerm).catch(function(){renderBarState();});}"
    "}catch(e){renderBarState();}"
    "}"
    "if(toggleBtn){toggleBtn.addEventListener('click',requestPermissionAndEnable);}"
    "if(testBtn){"
    "testBtn.addEventListener('click',function(){"
    "var ok=fireNativeNotification('测试通知 · 图书馆智能客服','这是一条人工回复提醒测试，点击可前往馆员工作台',{tag:'library-notif-test-'+Date.now(),targetUrl:'/dashboard/librarian?view=cases',force:true});"
    "if(ok){showToast({kind:'info',badgeText:'测试已发送',title:'已触发浏览器通知',body:'若未看到系统弹窗，请检查操作系统免打扰或浏览器通知权限'});}"
    "else{showToast({kind:'fallback',badgeText:'未触发',title:'当前无法发送浏览器通知',body:'请确认浏览器已授予通知权限'});}"
    "});"
    "}"
    "function scheduleNext(){"
    "if(stopped)return;"
    "if(pollTimer)clearTimeout(pollTimer);"
    "var delay=document.hidden?20000:10000;"
    "pollTimer=setTimeout(pollOnce,delay);"
    "}"
    "function pollOnce(){"
    "if(stopped||inFlight)return;"
    "inFlight=true;"
    "lastPollAt=Date.now();"
    "var storedCur=readCursor();"
    "if(storedCur!==null&&(cursor===null||storedCur>cursor))cursor=storedCur;"
    "var storedMon=readMonCursor();"
    "if(storedMon!==null&&(monCursor===null||storedMon>monCursor))monCursor=storedMon;"
    "var qParts=[];"
    "if(cursor!==null)qParts.push('after_id='+encodeURIComponent(String(cursor)));"
    "if(monCursor!==null)qParts.push('after_monitor_id='+encodeURIComponent(String(monCursor)));"
    "var url=qParts.length?(pollUrl+'?'+qParts.join('&')):pollUrl;"
    "fetch(url,{credentials:'same-origin',cache:'no-store',headers:{'Accept':'application/json'}})"
    ".then(function(r){"
    "if(r.status===401||r.status===403||r.status===404){stopped=true;return null;}"
    "return r.ok?r.json():null;"
    "})"
    ".then(function(d){"
    "if(!d||typeof d!=='object')return;"
    "updateCounts(d.open_count,d.emergency_count);"
    "if(typeof d.monitor_latest_id==='number'||typeof d.monitor_latest_id==='string'){"
    "var latestMon=parseInt(d.monitor_latest_id,10);"
    "if(isFinite(latestMon)&&latestMon>=0){"
    "if(monCursor===null){"
    "monCursor=latestMon;"
    "writeStore(MON_CURSOR_KEY,monCursor);"
    "}else{"
    "var latestMonStored=readMonCursor();"
    "var effMon=(latestMonStored!==null&&latestMonStored>monCursor)?latestMonStored:monCursor;"
    "var rawAlerts=Array.isArray(d.monitor_alerts)?d.monitor_alerts:[];"
    "var monTruncated=(typeof d.monitor_has_more==='boolean')?d.monitor_has_more:(rawAlerts.length>=10);"
    "if(!monTruncated&&latestMon<effMon){"
    "monCursor=latestMon;"
    "writeStore(MON_CURSOR_KEY,monCursor);"
    "}else{"
    "var freshAlerts=rawAlerts.filter(function(it){return it&&parseInt(it.check_id,10)>effMon;});"
    "var maxMonItem=effMon;"
    "rawAlerts.forEach(function(it){var cid=parseInt(it&&it.check_id,10);if(isFinite(cid)&&cid>maxMonItem)maxMonItem=cid;});"
    "var maxMon=monTruncated?maxMonItem:(latestMon>maxMonItem?latestMon:maxMonItem);"
    "monCursor=maxMon;"
    "writeStore(MON_CURSOR_KEY,monCursor);"
    "if(freshAlerts.length){notifyMonitorAlerts(freshAlerts);}"
    "}"
    "}"
    "}"
    "}"
    "var latestId=parseInt(d.latest_id,10);"
    "if(!isFinite(latestId)||latestId<0)latestId=0;"
    "if(cursor===null){"
    "cursor=latestId;"
    "writeStore(CURSOR_KEY,cursor);"
    "return;"
    "}"
    "var latestStored=readCursor();"
    "var effectiveCur=(latestStored!==null&&latestStored>cursor)?latestStored:cursor;"
    "var rawItems=Array.isArray(d.items)?d.items:[];"
    "var truncated=(d.has_more===true)||(rawItems.length>=20);"
    "if(!truncated&&latestId<effectiveCur){"
    "cursor=latestId;"
    "writeStore(CURSOR_KEY,cursor);"
    "return;"
    "}"
    "var fresh=rawItems.filter(function(it){return it&&parseInt(it.notification_id,10)>effectiveCur;});"
    "var maxItemId=effectiveCur;"
    "rawItems.forEach(function(it){var nid=parseInt(it&&it.notification_id,10);if(isFinite(nid)&&nid>maxItemId)maxItemId=nid;});"
    "var maxSeen=truncated?maxItemId:(latestId>maxItemId?latestId:maxItemId);"
    "cursor=maxSeen;"
    "writeStore(CURSOR_KEY,cursor);"
    "if(fresh.length){notifyItems(fresh);try{window.dispatchEvent(new CustomEvent('dashboard:new-messages'));}catch(e){}}"
    "})"
    ".catch(function(){})"
    ".then(function(){inFlight=false;scheduleNext();});"
    "}"
    "function openTargetCaseDetails(){"
    "var h=window.location.hash||'';"
    "if(!/^#case-\\d+$/.test(h))return;"
    "var el=document.getElementById(h.slice(1));"
    "if(!el)return;"
    "var det=el.querySelector('details.queue-details');"
    "if(det)det.setAttribute('open','');"
    "}"
    "window.addEventListener('storage',function(e){"
    "if(!e)return;"
    "if(e.key===ENABLED_KEY){renderBarState();}"
    "else if(e.key===CURSOR_KEY){var c=readCursor();if(c!==null&&(cursor===null||c>cursor))cursor=c;}"
    "else if(e.key===MON_CURSOR_KEY){var mc=readMonCursor();if(mc!==null&&(monCursor===null||mc>monCursor))monCursor=mc;}"
    "});"
    "document.addEventListener('visibilitychange',function(){"
    "if(!document.hidden&&!stopped&&(Date.now()-lastPollAt)>5000){pollOnce();}"
    "});"
    "window.addEventListener('hashchange',openTargetCaseDetails);"
    "updateCounts(bar.getAttribute('data-initial-open'),bar.getAttribute('data-initial-emergency'));"
    "renderBarState();"
    "openTargetCaseDetails();"
    "pollOnce();"
    "})();"
)

NOTIFICATION_SCRIPT_SHA256: Final[str] = base64.b64encode(
    hashlib.sha256(NOTIFICATION_SCRIPT.encode("utf-8")).digest()
).decode("ascii")
