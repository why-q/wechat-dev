"""Browser notification helpers, reason classification, sidebar UI, and CSP-hashed client script."""

from __future__ import annotations

import base64
import hashlib
import html
from typing import Final

from .filters import is_wechat_unsupported_placeholder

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

NOTIFICATION_LEVEL_ALL: Final[int] = 1
NOTIFICATION_LEVEL_MANUAL: Final[int] = 2
NOTIFICATION_LEVEL_EMERGENCY: Final[int] = 3
DEFAULT_NOTIFICATION_LEVEL: Final[int] = NOTIFICATION_LEVEL_MANUAL

NOTIFICATION_LEVELS: Final[tuple[tuple[int, str, str, str], ...]] = (
    (
        NOTIFICATION_LEVEL_ALL,
        "L1 全部",
        "全部消息",
        "全部消息：有读者发来新消息时立即提醒（含自动回复、人工工单、紧急求助与服务异常）",
    ),
    (
        NOTIFICATION_LEVEL_MANUAL,
        "L2 人工",
        "需人工",
        "需人工（默认）：仅在智能客服未能解答、需人工跟进、读者追问、紧急事项或服务异常时提醒",
    ),
    (
        NOTIFICATION_LEVEL_EMERGENCY,
        "L3 紧急",
        "仅紧急",
        "仅紧急：仅在紧急求助私信或系统服务异常时提醒",
    ),
)

_NON_TEXT_INBOUND_LABELS: Final[dict[str, str]] = {
    "image": "图片消息",
    "voice": "语音消息",
    "video": "视频消息",
    "shortvideo": "短视频消息",
    "location": "位置消息",
    "link": "链接消息",
    "file": "文件消息",
}

_BELL_ICON_SVG: Final[str] = (
    '<svg class="notif-icon" width="14" height="14" viewBox="0 0 16 16" fill="none" '
    'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M4.2 6.6a3.8 3.8 0 1 1 7.6 0c0 3 1.2 4.1 1.7 4.6H2.5c.5-.5 1.7-1.6 1.7-4.6Z"/>'
    '<path d="M6.6 13.2a1.5 1.5 0 0 0 2.8 0"/>'
    "</svg>"
)


def normalize_notification_level(value: object) -> int:
    """Normalize notification level to 1 (all), 2 (manual, default), or 3 (emergency only)."""
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return DEFAULT_NOTIFICATION_LEVEL
    if parsed in (NOTIFICATION_LEVEL_ALL, NOTIFICATION_LEVEL_MANUAL, NOTIFICATION_LEVEL_EMERGENCY):
        return parsed
    return DEFAULT_NOTIFICATION_LEVEL


def should_notify_for_level(*, level: object, item_kind: str, reason_code: str = "") -> bool:
    """Return whether an alert item should fire at the selected notification level."""
    lv = normalize_notification_level(level)
    kind = (item_kind or "").strip().lower()
    reason = (reason_code or "").strip().lower()
    if kind in ("monitor_alert", "announcement"):
        return True
    if kind == "manual_reply":
        if lv == NOTIFICATION_LEVEL_EMERGENCY:
            return reason == "emergency"
        return True
    if kind == "inbound_message":
        return lv == NOTIFICATION_LEVEL_ALL
    return False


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
        return ("fallback", "需人工解答", "智能客服未能自动解答，请尽快人工回复")
    if stage in STAFF_ACTION_STAGE_PATHS:
        return ("staff_action", "需人工跟进", "读者诉求需人工核实处理")
    return ("staff_todo", "待人工回复", "收到需人工回复的读者私信")


def truncate_notification_text(text: str, *, limit: int = 120) -> str:
    """Collapse whitespace and truncate preview text for safe notification display."""
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return f"{cleaned[: max(1, limit - 1)]}…"


def classify_inbound_notification(
    *,
    msg_type: str = "text",
    filter_category: str = "",
    content: str = "",
    filter_reason: str = "",
) -> tuple[str, str, str]:
    """Return (reason_code, reason_label, preview_text) for a Level-1 inbound message alert."""
    mtype = (msg_type or "").strip().lower()
    cat = (filter_category or "").strip().lower()
    reason = (filter_reason or "").strip().lower()
    raw_content = str(content or "").strip()
    if cat == "gray_enroll":
        return ("gray_enroll", "测试入组", "测试名单入组消息，内容不展示")
    if reason == "wechat_unsupported_placeholder" or is_wechat_unsupported_placeholder(raw_content):
        return ("unsupported_placeholder", "表情包/暂不支持", "表情包或微信暂不支持的消息")
    if cat == "emergency":
        return ("emergency", "紧急私信", truncate_notification_text(raw_content or "[紧急消息]", limit=120))
    if cat == "feedback":
        return ("feedback", "意见反馈", truncate_notification_text(raw_content or "[意见反馈]", limit=120))
    if mtype == "link":
        if raw_content:
            prefixed = (
                raw_content
                if raw_content.startswith(("[链接]", "[链接消息]"))
                else f"[链接] {raw_content}"
            )
            return ("media", "链接消息", truncate_notification_text(prefixed, limit=120))
        return ("media", "链接消息", "[链接消息]")
    if mtype and mtype != "text":
        type_label = _NON_TEXT_INBOUND_LABELS.get(mtype, "其他消息")
        return ("media", type_label, truncate_notification_text(raw_content or f"[{type_label}]", limit=120))
    if cat == "greeting":
        return ("greeting", "读者问候", truncate_notification_text(raw_content or "[空消息]", limit=120))
    return ("inbound", "新私信", truncate_notification_text(raw_content or "[空消息]", limit=120))


def build_case_target_url(case_id: int) -> str:
    """Build a librarian workbench URL that auto-pages to the target case anchor."""
    cid = int(case_id)
    return f"/dashboard/librarian?view=cases&focus_case={cid}#case-{cid}"


def build_inbox_target_url(event_seq: int) -> str:
    """Build a librarian inbox URL anchored to a specific inbound message."""
    seq = int(event_seq)
    return f"/dashboard/librarian?view=inbox#inbox-{seq}"


def build_announcement_target_url(announcement_id: int) -> str:
    """Build a bulletin board URL anchored to a specific announcement."""
    aid = int(announcement_id)
    return f"/dashboard/announcements#announcement-{aid}"


def render_notification_sidebar_control(*, open_count: int = 0, emergency_count: int = 0) -> str:
    """Render the Reading Room sidebar notification toggle, test button, and 3-level filter."""
    safe_open = max(0, int(open_count))
    safe_emg = max(0, int(emergency_count))
    level_buttons = "".join(
        f'<button type="button" class="notif-level-btn" data-notif-level="{lv}" '
        f'aria-pressed="{"true" if lv == DEFAULT_NOTIFICATION_LEVEL else "false"}" '
        f'title="{html.escape(desc, quote=True)}">{html.escape(short_label)}</button>'
        for lv, short_label, _name, desc in NOTIFICATION_LEVELS
    )
    return (
        '<div class="notif-bar" id="dashboard-notif-bar" '
        f'data-poll-url="{html.escape(NOTIFICATION_POLL_PATH, quote=True)}" '
        f'data-icon-url="{html.escape(NOTIFICATION_ICON_PATH, quote=True)}" '
        f'data-initial-open="{safe_open}" data-initial-emergency="{safe_emg}" '
        f'data-level="{DEFAULT_NOTIFICATION_LEVEL}" '
        'data-state="checking">'
        '<div class="notif-bar-head">'
        '<button type="button" class="notif-toggle-btn" id="dashboard-notif-toggle" '
        'aria-pressed="false" title="开启浏览器桌面通知，可按下方等级控制提醒范围">'
        '<span class="notif-dot" aria-hidden="true"></span>'
        f"{_BELL_ICON_SVG}"
        '<span class="notif-label" id="dashboard-notif-label">浏览器通知</span>'
        "</button>"
        '<button type="button" class="notif-test-btn" id="dashboard-notif-test" '
        'title="发送一条测试浏览器通知" hidden>测试</button>'
        "</div>"
        '<div class="notif-levels" id="dashboard-notif-levels" role="group" aria-label="提醒等级设置">'
        f"{level_buttons}"
        "</div>"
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
    "var levelsBox=document.getElementById('dashboard-notif-levels');"
    "var toastBox=document.getElementById('dashboard-notif-toasts');"
    "var navBadge=document.querySelector('[data-notif-open-badge]');"
    "var pollUrl=bar.getAttribute('data-poll-url')||'/dashboard/notifications/poll';"
    "var iconUrl=bar.getAttribute('data-icon-url')||'/dashboard/static/assets/stu-logo-color.png';"
    "var ENABLED_KEY='library_dashboard_notif_enabled_v1';"
    "var LEVEL_KEY='library_dashboard_notif_level_v1';"
    "var CURSOR_KEY='library_dashboard_notif_cursor_v1';"
    "var MON_CURSOR_KEY='library_dashboard_monitor_cursor_v1';"
    "var INB_CURSOR_KEY='library_dashboard_notif_inbound_cursor_v1';"
    "var ANN_CURSOR_KEY='library_dashboard_notif_announcement_cursor_v1';"
    "var LEVEL_META={"
    "'1':{short:'L1 全部',name:'全部消息',desc:'全部消息：有读者发来新消息时立即提醒（含自动回复、人工工单、紧急求助与服务异常）'},"
    "'2':{short:'L2 人工',name:'需人工',desc:'需人工（默认）：仅在智能客服未能解答、需人工跟进、读者追问、紧急事项或服务异常时提醒'},"
    "'3':{short:'L3 紧急',name:'仅紧急',desc:'仅紧急：仅在紧急求助私信或系统服务异常时提醒'}"
    "};"
    "var baseTitle=document.title;"
    "var pollTimer=null;"
    "var lastPollAt=0;"
    "var stopped=false;"
    "var inFlight=false;"
    "var needInbBootstrap=false;"
    "var needManualBootstrap=false;"
    "function readStore(k){try{return window.localStorage?window.localStorage.getItem(k):null;}catch(e){return null;}}"
    "function writeStore(k,v){try{if(window.localStorage)window.localStorage.setItem(k,String(v));}catch(e){}}"
    "function removeStore(k){try{if(!window.localStorage)return;if(typeof window.localStorage.removeItem==='function'){window.localStorage.removeItem(k);}else{window.localStorage.setItem(k,'');}}catch(e){}}"
    "function readIntCursor(k){var raw=readStore(k);if(raw===null||raw==='')return null;var n=parseInt(raw,10);return (isFinite(n)&&n>=0)?n:null;}"
    "function readCursor(){return readIntCursor(CURSOR_KEY);}"
    "function readMonCursor(){return readIntCursor(MON_CURSOR_KEY);}"
    "function readInbCursor(){return readIntCursor(INB_CURSOR_KEY);}"
    "function readAnnCursor(){return readIntCursor(ANN_CURSOR_KEY);}"
    "function normalizeLevel(raw){var s=String(raw||'').trim();return (s==='1'||s==='2'||s==='3')?s:'2';}"
    "function readLevel(){return normalizeLevel(readStore(LEVEL_KEY));}"
    "var cursor=readCursor();"
    "var monCursor=readMonCursor();"
    "var inbCursor=readInbCursor();"
    "var annCursor=readAnnCursor();"
    "var level=readLevel();"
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
    "function renderLevelState(){"
    "level=readLevel();"
    "bar.setAttribute('data-level',level);"
    "if(!levelsBox||typeof levelsBox.querySelectorAll!=='function')return;"
    "var btns=levelsBox.querySelectorAll('[data-notif-level]');"
    "for(var i=0;i<btns.length;i++){"
    "var lv=btns[i].getAttribute('data-notif-level');"
    "btns[i].setAttribute('aria-pressed',lv===level?'true':'false');"
    "}"
    "}"
    "function renderBarState(){"
    "if(!toggleBtn||!labelEl)return;"
    "var meta=LEVEL_META[level]||LEVEL_META['2'];"
    "if(!isBrowserSupported()){"
    "bar.setAttribute('data-state','unsupported');"
    "labelEl.textContent='不支持通知';"
    "toggleBtn.disabled=true;"
    "toggleBtn.setAttribute('aria-pressed','false');"
    "toggleBtn.title='当前浏览器暂不支持桌面通知，仍将按 '+meta.name+' 显示页内提醒';"
    "if(testBtn)testBtn.hidden=true;"
    "return;"
    "}"
    "var perm=window.Notification.permission;"
    "toggleBtn.disabled=false;"
    "if(perm==='denied'){"
    "bar.setAttribute('data-state','denied');"
    "labelEl.textContent='通知已拦截';"
    "toggleBtn.setAttribute('aria-pressed','false');"
    "toggleBtn.title='浏览器已阻止本站通知，请在地址栏站点权限中允许通知；页内提醒仍按 '+meta.name+' 生效';"
    "if(testBtn)testBtn.hidden=true;"
    "}else if(perm==='granted'&&isUserEnabled()){"
    "bar.setAttribute('data-state','enabled');"
    "labelEl.textContent='通知已开启';"
    "toggleBtn.setAttribute('aria-pressed','true');"
    "toggleBtn.title='已开启浏览器通知（'+meta.name+'），点击可暂时静音';"
    "if(testBtn)testBtn.hidden=false;"
    "}else if(perm==='granted'){"
    "bar.setAttribute('data-state','muted');"
    "labelEl.textContent='通知已暂停';"
    "toggleBtn.setAttribute('aria-pressed','false');"
    "toggleBtn.title='点击恢复浏览器通知提醒（当前 '+meta.name+'）';"
    "if(testBtn)testBtn.hidden=false;"
    "}else{"
    "bar.setAttribute('data-state','default');"
    "labelEl.textContent='开启通知';"
    "toggleBtn.setAttribute('aria-pressed','false');"
    "toggleBtn.title='点击授权浏览器通知（当前 '+meta.name+'）';"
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
    "if(u.pathname===window.location.pathname&&u.hash&&/^#(case|inbox|announcement)-\\d+$/.test(u.hash)&&!document.getElementById(u.hash.slice(1))){"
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
    "if(opts&&opts.announcementId!==undefined&&document.getElementById('dashboard-ann-btn')){"
    "try{window.dispatchEvent(new CustomEvent('dashboard:open-announcements',{detail:{focusId:opts.announcementId}}));}catch(e){}"
    "return;"
    "}"
    "if(opts&&opts.targetUrl){navigateToCase(opts.targetUrl);}"
    "};"
    "return true;"
    "}catch(e){return false;}"
    "}"
    "function showToast(opts){"
    "if(!toastBox)return;"
    "while(toastBox.children.length>=4){toastBox.removeChild(toastBox.firstChild);}"
    "var card=document.createElement('div');"
    "var toneCls=opts.urgent?' notif-toast--urgent':(opts.kind==='fallback'?' notif-toast--fallback':(opts.kind==='inbound'?' notif-toast--inbound':''));"
    "card.className='notif-toast'+toneCls;"
    "var head=document.createElement('div');"
    "head.className='notif-toast-head';"
    "var badge=document.createElement('span');"
    "badge.className=opts.urgent?'badge urgent':(opts.kind==='fallback'?'badge ochre':(opts.kind==='inbound'?'badge teal':'badge good'));"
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
    "a.addEventListener('click',function(ev){"
    "ev.preventDefault();"
    "if(opts.announcementId!==undefined&&document.getElementById('dashboard-ann-btn')){"
    "try{window.dispatchEvent(new CustomEvent('dashboard:open-announcements',{detail:{focusId:opts.announcementId}}));}catch(e){}"
    "if(card.parentNode)card.parentNode.removeChild(card);"
    "return;"
    "}"
    "navigateToCase(opts.targetUrl);"
    "});"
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
    "function notifyInboundItems(items){"
    "if(!Array.isArray(items)||!items.length)return;"
    "var latest=items[items.length-1];"
    "var hasUrgent=items.some(function(x){return x&&x.reason_code==='emergency';});"
    "if(items.length===1){"
    "var it=items[0];"
    "var rLabel=it.reason_label||'新私信';"
    "var isEmg=it.reason_code==='emergency';"
    "var title='【'+rLabel+'】收到读者消息';"
    "var body=(it.received_hm?(it.received_hm+' · '):'')+(it.message_preview||'请前往馆员工作台查看读者私信');"
    "var target=it.target_url||('/dashboard/librarian?view=inbox#inbox-'+it.seq);"
    "fireNativeNotification(title,body,{tag:'library-inbound-msg-'+it.seq,targetUrl:target,requireInteraction:isEmg});"
    "showToast({urgent:isEmg,kind:isEmg?'emergency':'inbound',badgeText:rLabel,timeText:it.received_hm||'',title:'收到读者新消息',body:it.message_preview||'',targetUrl:target,linkText:'查看读者私信 →'});"
    "}else{"
    "var lead=hasUrgent?(items.filter(function(x){return x&&x.reason_code==='emergency';})[0]||latest):latest;"
    "var title=(hasUrgent?'【含紧急】':'')+'收到 '+items.length+' 条读者新消息';"
    "var body='最新（'+(lead.reason_label||'新私信')+'）：'+(lead.message_preview||'请前往馆员工作台查看读者私信');"
    "var target=lead.target_url||('/dashboard/librarian?view=inbox#inbox-'+lead.seq);"
    "fireNativeNotification(title,body,{tag:'library-inbound-batch-'+latest.seq,targetUrl:target,requireInteraction:hasUrgent});"
    "showToast({urgent:hasUrgent,kind:hasUrgent?'emergency':'inbound',badgeText:(hasUrgent?'含紧急消息':'新私信'),timeText:lead.received_hm||'',title:title,body:body,targetUrl:target,linkText:'查看读者私信 →'});"
    "}"
    "}"
    "function notifyMonitorAlerts(alerts){"
    "if(!Array.isArray(alerts)||!alerts.length)return;"
    "var target='/dashboard/admin/monitor';"
    "if(alerts.length===1){"
    "var it=alerts[0];"
    "var name=it.service_name||it.service_key||'依赖服务';"
    "var title='【服务不可用】'+name;"
    "var body=(it.checked_hm?(it.checked_hm+' · '):'')+(it.summary||'服务检测异常，请前往服务监控查看');"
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
    "function notifyAnnouncements(items){"
    "if(!Array.isArray(items)||!items.length)return;"
    "var latest=items[items.length-1];"
    "var hasPinned=items.some(function(x){return x&&Boolean(x.is_pinned);});"
    "var isLib=Boolean(document.getElementById('dashboard-ann-btn'));"
    "var linkTxt=isLib?'查看公告 →':'查看公告板 →';"
    "if(items.length===1){"
    "var it=items[0];"
    "var isPinned=Boolean(it.is_pinned);"
    "var isResent=!isLib&&Boolean(it.is_resent);"
    "var badge=isPinned?'置顶公告':(isResent?'修订重发':'新公告');"
    "var title=(isPinned?'【置顶公告】':(isResent?'【公告更新】':'【管理员公告】'))+(it.title||'公告通知');"
    "var body=(it.published_hm?(it.published_hm+' · '):'')+(it.sender_name?(it.sender_name+'：'):'')+(it.content_preview||'请前往公告板查看详情');"
    "var target=it.target_url||('/dashboard/announcements#announcement-'+it.announcement_id);"
    "fireNativeNotification(title,body,{tag:'library-announcement-'+it.announcement_id+'-'+it.publish_seq,targetUrl:target,announcementId:it.announcement_id,requireInteraction:isPinned});"
    "showToast({urgent:false,kind:(isPinned||isResent)?'fallback':'inbound',badgeText:badge,timeText:it.published_hm||'',title:title,body:it.content_preview||'',targetUrl:target,announcementId:it.announcement_id,linkText:linkTxt});"
    "}else{"
    "var pinnedList=items.filter(function(x){return x&&Boolean(x.is_pinned);});"
    "var lead=hasPinned?(pinnedList[pinnedList.length-1]||latest):latest;"
    "var title=(hasPinned?'【含置顶公告】':'【管理员公告】')+'收到 '+items.length+' 条公告通知';"
    "var body='最新：'+(lead.title||'公告通知')+(lead.content_preview?(' — '+lead.content_preview):'');"
    "var target=lead.target_url||('/dashboard/announcements#announcement-'+lead.announcement_id);"
    "fireNativeNotification(title,body,{tag:'library-announcement-batch-'+latest.publish_seq,targetUrl:target,announcementId:lead.announcement_id,requireInteraction:hasPinned});"
    "showToast({urgent:false,kind:hasPinned?'fallback':'inbound',badgeText:(hasPinned?'置顶公告':'新公告'),timeText:lead.published_hm||'',title:title,body:body,targetUrl:target,announcementId:lead.announcement_id,linkText:linkTxt});"
    "}"
    "}"
    "function setLevel(nextLv){"
    "var norm=normalizeLevel(nextLv);"
    "if(norm===level){renderLevelState();return;}"
    "var prev=level;"
    "level=norm;"
    "writeStore(LEVEL_KEY,level);"
    "var shouldSync=false;"
    "if(level==='1'&&prev!=='1'){"
    "inbCursor=null;"
    "removeStore(INB_CURSOR_KEY);"
    "needInbBootstrap=true;"
    "shouldSync=true;"
    "}"
    "if(prev==='3'&&(level==='1'||level==='2')){"
    "needManualBootstrap=true;"
    "shouldSync=true;"
    "}"
    "renderLevelState();"
    "renderBarState();"
    "var meta=LEVEL_META[level]||LEVEL_META['2'];"
    "showToast({kind:'info',badgeText:meta.short,title:'提醒等级已设为 '+meta.name,body:meta.desc});"
    "if(shouldSync&&!inFlight&&!stopped){pollOnce();}"
    "}"
    "function requestPermissionAndEnable(){"
    "if(!isBrowserSupported()){renderBarState();return;}"
    "var meta=LEVEL_META[level]||LEVEL_META['2'];"
    "if(window.Notification.permission==='granted'){"
    "var next=!isUserEnabled();"
    "writeStore(ENABLED_KEY,next?'1':'0');"
    "renderBarState();"
    "if(next){"
    "showToast({kind:'info',badgeText:'通知已开启',title:'已恢复浏览器通知（'+meta.short+'）',body:meta.desc});"
    "}"
    "return;"
    "}"
    "if(window.Notification.permission==='denied'){"
    "renderBarState();"
    "showToast({kind:'fallback',badgeText:'浏览器已拦截',title:'请在浏览器设置中允许通知',body:'当前站点通知权限被拦截，开启后即可接收桌面提醒'});"
    "return;"
    "}"
    "var handled=false;"
    "var handlePerm=function(perm){"
    "if(handled)return;"
    "handled=true;"
    "if(perm==='granted'){"
    "writeStore(ENABLED_KEY,'1');"
    "renderBarState();"
    "var curMeta=LEVEL_META[level]||LEVEL_META['2'];"
    "fireNativeNotification('图书馆智能客服通知已开启（'+curMeta.short+'）',curMeta.desc,{tag:'library-notif-enabled',force:true});"
    "showToast({kind:'info',badgeText:'通知已开启',title:'浏览器通知已开启（'+curMeta.short+'）',body:'已发送确认通知；'+curMeta.desc});"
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
    "if(levelsBox&&typeof levelsBox.querySelectorAll==='function'){"
    "var lvBtns=levelsBox.querySelectorAll('[data-notif-level]');"
    "for(var li=0;li<lvBtns.length;li++){"
    "(function(btn){"
    "btn.addEventListener('click',function(){setLevel(btn.getAttribute('data-notif-level'));});"
    "})(lvBtns[li]);"
    "}"
    "}"
    "if(testBtn){"
    "testBtn.addEventListener('click',function(){"
    "var meta=LEVEL_META[level]||LEVEL_META['2'];"
    "var ok=fireNativeNotification('测试通知 · '+meta.name,meta.desc,{tag:'library-notif-test-'+Date.now(),targetUrl:'/dashboard/librarian?view=cases',force:true});"
    "if(ok){showToast({kind:'info',badgeText:'测试已发送',title:'已触发浏览器通知（'+meta.short+'）',body:'若未看到系统弹窗，请检查操作系统免打扰或浏览器通知权限'});}"
    "else{showToast({kind:'fallback',badgeText:'未触发',title:'当前无法发送浏览器通知',body:'请确认浏览器已授予通知权限'});}"
    "});"
    "}"
    "function scheduleNext(){"
    "if(stopped)return;"
    "if(pollTimer)clearTimeout(pollTimer);"
    "var delay=document.hidden?15000:5000;"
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
    "var storedInb=readInbCursor();"
    "if(!needInbBootstrap&&storedInb!==null&&(inbCursor===null||storedInb>inbCursor))inbCursor=storedInb;"
    "var storedAnn=readAnnCursor();"
    "if(storedAnn!==null&&(annCursor===null||storedAnn>annCursor))annCursor=storedAnn;"
    "var pollLevel=readLevel();"
    "level=pollLevel;"
    "var sentInbCursor=(pollLevel==='1'&&!needInbBootstrap&&inbCursor!==null)?inbCursor:null;"
    "var qParts=[];"
    "if(cursor!==null)qParts.push('after_id='+encodeURIComponent(String(cursor)));"
    "if(monCursor!==null)qParts.push('after_monitor_id='+encodeURIComponent(String(monCursor)));"
    "if(sentInbCursor!==null)qParts.push('after_inbound_id='+encodeURIComponent(String(sentInbCursor)));"
    "if(annCursor!==null)qParts.push('after_announcement_seq='+encodeURIComponent(String(annCursor)));"
    "var url=qParts.length?(pollUrl+'?'+qParts.join('&')):pollUrl;"
    "fetch(url,{credentials:'same-origin',cache:'no-store',headers:{'Accept':'application/json'}})"
    ".then(function(r){"
    "if(r.status===401||r.status===403||r.status===404){stopped=true;return null;}"
    "return r.ok?r.json():null;"
    "})"
    ".then(function(d){"
    "if(!d||typeof d!=='object')return;"
    "updateCounts(d.open_count,d.emergency_count);"
    "var curLevel=readLevel();"
    "level=curLevel;"
    "var hasNewActivity=false;"
    "var coveredCaseIds={};"
    "var coveredSeqs={};"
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
    "needManualBootstrap=false;"
    "}else{"
    "var latestStored=readCursor();"
    "var effectiveCur=(latestStored!==null&&latestStored>cursor)?latestStored:cursor;"
    "var rawItems=Array.isArray(d.items)?d.items:[];"
    "var truncated=(d.has_more===true)||(rawItems.length>=20);"
    "if(!truncated&&latestId<effectiveCur){"
    "cursor=latestId;"
    "writeStore(CURSOR_KEY,cursor);"
    "needManualBootstrap=false;"
    "}else{"
    "var fresh=rawItems.filter(function(it){return it&&parseInt(it.notification_id,10)>effectiveCur;});"
    "var maxItemId=effectiveCur;"
    "rawItems.forEach(function(it){var nid=parseInt(it&&it.notification_id,10);if(isFinite(nid)&&nid>maxItemId)maxItemId=nid;});"
    "var maxSeen=truncated?maxItemId:(latestId>maxItemId?latestId:maxItemId);"
    "cursor=maxSeen;"
    "writeStore(CURSOR_KEY,cursor);"
    "var manualToAlert=fresh;"
    "if(curLevel==='3'||needManualBootstrap){"
    "manualToAlert=fresh.filter(function(it){return it&&it.reason_code==='emergency';});"
    "}"
    "needManualBootstrap=false;"
    "if(fresh.length){hasNewActivity=true;}"
    "if(manualToAlert.length){"
    "manualToAlert.forEach(function(it){"
    "if(it&&it.case_id)coveredCaseIds[String(it.case_id)]=true;"
    "if(it&&it.event_seq)coveredSeqs[String(it.event_seq)]=true;"
    "});"
    "notifyItems(manualToAlert);"
    "}"
    "}"
    "}"
    "if(typeof d.inbound_latest_id==='number'||typeof d.inbound_latest_id==='string'){"
    "var latestInb=parseInt(d.inbound_latest_id,10);"
    "if(isFinite(latestInb)&&latestInb>=0){"
    "if(curLevel!=='1'||sentInbCursor===null||needInbBootstrap||inbCursor===null){"
    "inbCursor=latestInb;"
    "writeStore(INB_CURSOR_KEY,inbCursor);"
    "needInbBootstrap=false;"
    "}else{"
    "var latestInbStored=readInbCursor();"
    "var effInb=(latestInbStored!==null&&latestInbStored>inbCursor)?latestInbStored:inbCursor;"
    "var rawInb=Array.isArray(d.inbound_items)?d.inbound_items:[];"
    "var inbTruncated=(d.inbound_has_more===true)||(rawInb.length>=20);"
    "if(!inbTruncated&&latestInb<effInb){"
    "inbCursor=latestInb;"
    "writeStore(INB_CURSOR_KEY,inbCursor);"
    "}else{"
    "var freshInb=rawInb.filter(function(it){return it&&parseInt(it.seq,10)>effInb;});"
    "var maxInbItem=effInb;"
    "rawInb.forEach(function(it){var sq=parseInt(it&&it.seq,10);if(isFinite(sq)&&sq>maxInbItem)maxInbItem=sq;});"
    "var maxInb=inbTruncated?maxInbItem:(latestInb>maxInbItem?latestInb:maxInbItem);"
    "inbCursor=maxInb;"
    "writeStore(INB_CURSOR_KEY,inbCursor);"
    "if(freshInb.length){"
    "hasNewActivity=true;"
    "var dedupInb=freshInb.filter(function(it){"
    "if(!it)return false;"
    "if(it.staff_case_id&&coveredCaseIds[String(it.staff_case_id)])return false;"
    "if(it.seq&&coveredSeqs[String(it.seq)])return false;"
    "return true;"
    "});"
    "if(dedupInb.length){notifyInboundItems(dedupInb);}"
    "}"
    "}"
    "}"
    "}"
    "}"
    "var annHadFresh=false,annLatestTitle='',annLatestId=null;"
    "if(typeof d.announcement_latest_seq==='number'||typeof d.announcement_latest_seq==='string'){"
    "var latestAnn=parseInt(d.announcement_latest_seq,10);"
    "if(isFinite(latestAnn)&&latestAnn>=0){"
    "if(annCursor===null){"
    "annCursor=latestAnn;"
    "writeStore(ANN_CURSOR_KEY,annCursor);"
    "}else{"
    "var latestAnnStored=readAnnCursor();"
    "var effAnn=(latestAnnStored!==null&&latestAnnStored>annCursor)?latestAnnStored:annCursor;"
    "var rawAnns=Array.isArray(d.announcement_items)?d.announcement_items:[];"
    "var annTruncated=(d.announcement_has_more===true)||(rawAnns.length>=20);"
    "if(!annTruncated&&latestAnn<effAnn){"
    "annCursor=latestAnn;"
    "writeStore(ANN_CURSOR_KEY,annCursor);"
    "}else{"
    "var freshAnns=rawAnns.filter(function(it){return it&&parseInt(it.publish_seq,10)>effAnn;});"
    "var maxAnnItem=effAnn;"
    "rawAnns.forEach(function(it){var ps=parseInt(it&&it.publish_seq,10);if(isFinite(ps)&&ps>maxAnnItem)maxAnnItem=ps;});"
    "var maxAnn=annTruncated?maxAnnItem:(latestAnn>maxAnnItem?latestAnn:maxAnnItem);"
    "annCursor=maxAnn;"
    "writeStore(ANN_CURSOR_KEY,annCursor);"
    "if(freshAnns.length){"
    "hasNewActivity=true;"
    "annHadFresh=true;"
    "var lastFreshAnn=freshAnns[freshAnns.length-1];"
    "if(lastFreshAnn){annLatestTitle=String(lastFreshAnn.title||'');annLatestId=lastFreshAnn.announcement_id||null;}"
    "notifyAnnouncements(freshAnns);"
    "}"
    "}"
    "}"
    "}"
    "}"
    "if(typeof d.announcement_unread_count==='number'||typeof d.announcement_unread_count==='string'){"
    "var unreadCnt=Math.max(0,parseInt(d.announcement_unread_count,10)||0);"
    "var totCnt=Math.max(0,parseInt(d.announcement_total_count,10)||0);"
    "var latSeq=Math.max(0,parseInt(d.announcement_latest_seq,10)||0);"
    "if(!annLatestTitle&&typeof d.announcement_latest_title==='string'&&d.announcement_latest_title){annLatestTitle=d.announcement_latest_title;}"
    "if(annLatestId===null&&d.announcement_latest_id!==undefined&&d.announcement_latest_id!==null){annLatestId=d.announcement_latest_id;}"
    "try{window.dispatchEvent(new CustomEvent('dashboard:announcement-state',{detail:{unreadCount:unreadCnt,totalCount:totCnt,latestSeq:latSeq,hasNew:annHadFresh,latestTitle:annLatestTitle,latestId:annLatestId}}));}catch(e){}"
    "}"
    "if(hasNewActivity){try{window.dispatchEvent(new CustomEvent('dashboard:new-messages'));}catch(e){}}"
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
    "else if(e.key===LEVEL_KEY){"
    "var prevLv=level;"
    "renderLevelState();"
    "renderBarState();"
    "if(level==='1'&&prevLv!=='1'){"
    "var ic=readInbCursor();"
    "inbCursor=ic;"
    "if(ic===null)needInbBootstrap=true;"
    "}"
    "}"
    "else if(e.key===CURSOR_KEY){var c=readCursor();if(c!==null&&(cursor===null||c>cursor))cursor=c;}"
    "else if(e.key===MON_CURSOR_KEY){var mc=readMonCursor();if(mc!==null&&(monCursor===null||mc>monCursor))monCursor=mc;}"
    "else if(e.key===INB_CURSOR_KEY){var ic2=readInbCursor();if(ic2===null){inbCursor=null;}else if(inbCursor===null||ic2>inbCursor){inbCursor=ic2;needInbBootstrap=false;}}"
    "else if(e.key===ANN_CURSOR_KEY){var ac=readAnnCursor();if(ac!==null&&(annCursor===null||ac>annCursor))annCursor=ac;}"
    "});"
    "function wakePoll(){"
    "if(document.hidden||stopped)return;"
    "if(!inFlight&&(Date.now()-lastPollAt)>1000){pollOnce();}"
    "else if(!inFlight){scheduleNext();}"
    "}"
    "document.addEventListener('visibilitychange',wakePoll);"
    "if(window.addEventListener)window.addEventListener('focus',wakePoll);"
    "window.addEventListener('hashchange',openTargetCaseDetails);"
    "updateCounts(bar.getAttribute('data-initial-open'),bar.getAttribute('data-initial-emergency'));"
    "renderLevelState();"
    "renderBarState();"
    "openTargetCaseDetails();"
    "pollOnce();"
    "})();"
)

NOTIFICATION_SCRIPT_SHA256: Final[str] = base64.b64encode(
    hashlib.sha256(NOTIFICATION_SCRIPT.encode("utf-8")).digest()
).decode("ascii")
