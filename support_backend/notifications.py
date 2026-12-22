"""Browser notification helpers, reason classification, sidebar UI, and CSP-hashed client script."""

from __future__ import annotations

import base64
import hashlib
import html
import json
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
        "需人工（默认）会提醒待人工处理的消息、读者追问、紧急求助和服务异常。公告和馆员反馈动态也会提醒。",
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
    if kind == "monitor_alert":
        return True
    if kind in ("announcement", "staff_feedback"):
        return lv != NOTIFICATION_LEVEL_EMERGENCY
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
        return ("gray_enroll", "测试名单", "测试名单口令消息，内容不展示")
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


def build_staff_feedback_target_url(feedback_id: int) -> str:
    """Open the page containing the notification's feedback item."""
    fid = int(feedback_id)
    return f"/dashboard/staff-feedback?focus={fid}#staff-feedback-{fid}"


def render_notification_sidebar_control(
    *, notification_scope: str, open_count: int = 0, emergency_count: int = 0,
    feedback_only: bool = False, feedback_scope: str = "",
) -> str:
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
        f'data-poll-url="{"/dashboard/staff-feedback/updates" if feedback_only else NOTIFICATION_POLL_PATH}" '
        f'data-notification-scope="{html.escape(notification_scope, quote=True)}" '
        f'data-feedback-scope="{html.escape(feedback_scope, quote=True)}" '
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
    "var SVG_NS='http://www.w3.org/2000/svg';"
    "var SKIP_SEL='section,article,form,.panel,.eval-progress-card,details';"
    "var dlg=null,iconEl=null,titleEl=null,elapsedEl=null,closeBtn=null,msgEl=null,detailsWrap=null,detailsList=null,progWrap=null,progHint=null,footEl=null,queueNote=null,okBtn=null;"
    "var isLoading=false,queue=[],tickTimer=0,pendingTimer=0,startedAt=0,prevFocus=null,lastSubmitter=null,lastSubmitterAt=0;"
    "function mk(tag,cls,txt){"
    "var el=document.createElement(tag);"
    "if(cls)el.className=cls;"
    "if(txt!==undefined)el.textContent=String(txt);"
    "return el;"
    "}"
    "function clearNode(node){if(!node)return;while(node.firstChild)node.removeChild(node.firstChild);}"
    "function buildIcon(kind){"
    "if(!iconEl)return;"
    "clearNode(iconEl);"
    "if(typeof document.createElementNS!=='function'){"
    "iconEl.textContent=kind==='loading'?'…':(kind==='error'?'!':(kind==='warn'?'!':'✓'));"
    "return;"
    "}"
    "var svg=document.createElementNS(SVG_NS,'svg');"
    "svg.setAttribute('viewBox','0 0 24 24');svg.setAttribute('fill','none');"
    "svg.setAttribute('stroke','currentColor');svg.setAttribute('stroke-width','2');"
    "svg.setAttribute('stroke-linecap','round');svg.setAttribute('stroke-linejoin','round');"
    "svg.setAttribute('aria-hidden','true');"
    "if(kind==='loading'){"
    "svg.setAttribute('class','feedback-spinner-svg');"
    "var tr=document.createElementNS(SVG_NS,'circle');"
    "tr.setAttribute('cx','12');tr.setAttribute('cy','12');tr.setAttribute('r','9');tr.setAttribute('opacity','0.22');"
    "var arc=document.createElementNS(SVG_NS,'path');"
    "arc.setAttribute('d','M21 12a9 9 0 0 0-9-9');"
    "svg.appendChild(tr);svg.appendChild(arc);"
    "}else{"
    "svg.setAttribute('class','feedback-status-svg');"
    "if(kind==='error'){"
    "var ec=document.createElementNS(SVG_NS,'circle');"
    "ec.setAttribute('cx','12');ec.setAttribute('cy','12');ec.setAttribute('r','9');"
    "var ep=document.createElementNS(SVG_NS,'path');"
    "ep.setAttribute('d','M15 9l-6 6M9 9l6 6');"
    "svg.appendChild(ec);svg.appendChild(ep);"
    "}else if(kind==='warn'){"
    "var wp=document.createElementNS(SVG_NS,'path');"
    "wp.setAttribute('d','M12 3.5L2.8 19.5h18.4L12 3.5z');"
    "var wl=document.createElementNS(SVG_NS,'path');"
    "wl.setAttribute('d','M12 9.5v4.5M12 17h.01');"
    "svg.appendChild(wp);svg.appendChild(wl);"
    "}else{"
    "var sc=document.createElementNS(SVG_NS,'circle');"
    "sc.setAttribute('cx','12');sc.setAttribute('cy','12');sc.setAttribute('r','9');"
    "var sp=document.createElementNS(SVG_NS,'path');"
    "sp.setAttribute('d','M8.5 12.3l2.4 2.4 4.8-5.1');"
    "svg.appendChild(sc);svg.appendChild(sp);"
    "}"
    "}"
    "iconEl.appendChild(svg);"
    "}"
    "function stopTick(){if(tickTimer){clearInterval(tickTimer);tickTimer=0;}}"
    "function clearPendingTimer(){if(pendingTimer){clearTimeout(pendingTimer);pendingTimer=0;}}"
    "function isOpen(d){return Boolean(d&&(d.open||(typeof d.hasAttribute==='function'&&d.hasAttribute('open'))));}"
    "function openDlg(d){"
    "if(!d)return;"
    "if(typeof d.showModal==='function'){if(!d.open){try{d.showModal();}catch(e){d.setAttribute('open','');}}}"
    "else{d.setAttribute('open','');}"
    "}"
    "function closeDlgRaw(d){"
    "if(!d)return;"
    "if(typeof d.close==='function'){if(d.open){try{d.close();}catch(e){d.removeAttribute('open');}}}"
    "else{d.removeAttribute('open');}"
    "}"
    "function ensureDialog(){"
    "if(dlg&&dlg.parentNode)return dlg;"
    "var existing=document.getElementById('dashboard-feedback-dialog');"
    "if(existing){dlg=existing;return dlg;}"
    "var host=document.body||document.documentElement;"
    "if(!host)return null;"
    "dlg=mk('dialog','feedback-dialog');"
    "dlg.id='dashboard-feedback-dialog';"
    "dlg.setAttribute('id','dashboard-feedback-dialog');"
    "dlg.setAttribute('aria-modal','true');"
    "dlg.setAttribute('aria-labelledby','dashboard-feedback-title');"
    "dlg.setAttribute('aria-describedby','dashboard-feedback-body');"
    "var shell=mk('div','feedback-dialog-shell');"
    "var head=mk('div','feedback-dialog-head');"
    "iconEl=mk('div','feedback-dialog-icon');"
    "iconEl.setAttribute('aria-hidden','true');"
    "var tw=mk('div','feedback-dialog-title-wrap');"
    "titleEl=mk('h2','feedback-dialog-title','');"
    "titleEl.id='dashboard-feedback-title';"
    "titleEl.setAttribute('id','dashboard-feedback-title');"
    "elapsedEl=mk('span','feedback-dialog-elapsed','');"
    "elapsedEl.hidden=true;"
    "tw.appendChild(titleEl);tw.appendChild(elapsedEl);"
    "closeBtn=mk('button','feedback-dialog-close','×');"
    "closeBtn.type='button';closeBtn.setAttribute('type','button');closeBtn.setAttribute('aria-label','关闭提醒');"
    "head.appendChild(iconEl);head.appendChild(tw);head.appendChild(closeBtn);"
    "var body=mk('div','feedback-dialog-body');"
    "msgEl=mk('p','feedback-dialog-msg','');"
    "msgEl.id='dashboard-feedback-body';"
    "msgEl.setAttribute('id','dashboard-feedback-body');"
    "detailsWrap=mk('div','feedback-dialog-details');"
    "detailsWrap.hidden=true;"
    "detailsList=mk('ul','feedback-dialog-detail-list');"
    "detailsWrap.appendChild(detailsList);"
    "progWrap=mk('div','feedback-dialog-progress');"
    "progWrap.hidden=true;"
    "var pTrack=mk('div','feedback-progress-track');"
    "pTrack.setAttribute('aria-hidden','true');"
    "pTrack.appendChild(mk('span','feedback-progress-bar'));"
    "progHint=mk('p','feedback-progress-hint','完成后将自动弹出处理结果，请稍候…');"
    "progWrap.appendChild(pTrack);progWrap.appendChild(progHint);"
    "body.appendChild(msgEl);body.appendChild(detailsWrap);body.appendChild(progWrap);"
    "footEl=mk('div','feedback-dialog-foot');"
    "queueNote=mk('span','feedback-dialog-queue-note','');"
    "queueNote.hidden=true;"
    "okBtn=mk('button','button feedback-dialog-ok','知道了');"
    "okBtn.type='button';okBtn.setAttribute('type','button');"
    "footEl.appendChild(queueNote);footEl.appendChild(okBtn);"
    "shell.appendChild(head);shell.appendChild(body);shell.appendChild(footEl);"
    "dlg.appendChild(shell);"
    "closeBtn.addEventListener('click',function(){dismissCurrent();});"
    "okBtn.addEventListener('click',function(){dismissCurrent();});"
    "dlg.addEventListener('click',function(e){if(!isLoading&&e&&e.target===dlg)dismissCurrent();});"
    "dlg.addEventListener('cancel',function(e){"
    "if(isLoading){if(e&&typeof e.preventDefault==='function')e.preventDefault();return;}"
    "if(e&&typeof e.preventDefault==='function')e.preventDefault();"
    "dismissCurrent();"
    "});"
    "host.appendChild(dlg);"
    "return dlg;"
    "}"
    "function restoreFocus(){"
    "var target=prevFocus;prevFocus=null;"
    "if(target&&typeof target.focus==='function'){try{target.focus();}catch(e){}}"
    "}"
    "function renderItem(item){"
    "var d=ensureDialog();"
    "if(!d)return;"
    "stopTick();"
    "isLoading=(item.kind==='loading');"
    "var details=Array.isArray(item.details)?item.details.filter(function(x){return String(x||'').trim();}):[];"
    "d.className='feedback-dialog feedback-dialog--'+item.kind+(details.length?' feedback-dialog--rich':'');"
    "d.setAttribute('role',item.kind==='error'?'alertdialog':'dialog');"
    "if(isLoading){d.setAttribute('aria-busy','true');}else{d.removeAttribute('aria-busy');}"
    "buildIcon(item.kind);"
    "if(titleEl)titleEl.textContent=item.title||'';"
    "if(msgEl)msgEl.textContent=item.message||'';"
    "if(detailsWrap&&detailsList){"
    "clearNode(detailsList);"
    "if(details.length){"
    "for(var i=0;i<details.length;i++){detailsList.appendChild(mk('li','',details[i]));}"
    "detailsWrap.hidden=false;"
    "}else{detailsWrap.hidden=true;}"
    "}"
    "if(progWrap)progWrap.hidden=!isLoading;"
    "if(closeBtn)closeBtn.hidden=isLoading;"
    "if(footEl)footEl.hidden=isLoading;"
    "if(elapsedEl){"
    "if(isLoading){"
    "startedAt=Date.now();"
    "elapsedEl.textContent='已等待 0.0 秒';"
    "elapsedEl.hidden=false;"
    "if(progHint)progHint.textContent='完成后将自动弹出处理结果，请稍候…';"
    "tickTimer=setInterval(function(){"
    "var sec=(Date.now()-startedAt)/1000;"
    "if(elapsedEl)elapsedEl.textContent=sec<10?('已等待 '+sec.toFixed(1)+' 秒'):('已等待 '+Math.floor(sec)+' 秒');"
    "if(progHint&&sec>=10){progHint.textContent='请求仍在处理中（模型调用或索引构建可能需要较长时间），请继续耐心等待…';}"
    "},200);"
    "}else{"
    "elapsedEl.hidden=true;elapsedEl.textContent='';"
    "}"
    "}"
    "if(!isLoading){"
    "var rem=queue.length;"
    "if(queueNote){"
    "if(rem>0){queueNote.textContent='还有 '+rem+' 条提醒';queueNote.hidden=false;}"
    "else{queueNote.textContent='';queueNote.hidden=true;}"
    "}"
    "if(okBtn)okBtn.textContent=rem>0?'下一条':'知道了';"
    "}"
    "if(!isOpen(d)&&document.activeElement&&document.activeElement!==document.body){prevFocus=document.activeElement;}"
    "openDlg(d);"
    "if(!isLoading&&okBtn&&typeof okBtn.focus==='function'){try{okBtn.focus();}catch(e){}}"
    "}"
    "function dismissCurrent(){"
    "if(isLoading)return;"
    "if(queue.length){renderItem(queue.shift());return;}"
    "stopTick();"
    "closeDlgRaw(dlg);"
    "restoreFocus();"
    "}"
    "function closeModal(force){"
    "clearPendingTimer();"
    "if(isLoading&&!force)return;"
    "stopTick();"
    "isLoading=false;"
    "queue=[];"
    "closeDlgRaw(dlg);"
    "restoreFocus();"
    "}"
    "function enqueueResult(kind,title,message,details){"
    "clearPendingTimer();"
    "var cleanMsg=String(message||'').trim();"
    "var cleanTitle=String(title||'').trim()||(kind==='error'?'操作失败':(kind==='warn'?'操作提示':'操作成功'));"
    "if(!cleanMsg&&!(Array.isArray(details)&&details.length))return;"
    "var item={kind:kind,title:cleanTitle,message:cleanMsg,details:Array.isArray(details)?details:[]};"
    "if(isLoading||!isOpen(dlg)){renderItem(item);}else{queue.push(item);if(queueNote){queueNote.textContent='还有 '+queue.length+' 条提醒';queueNote.hidden=false;}if(okBtn)okBtn.textContent='下一条';}"
    "}"
    "function showLoading(title,desc){"
    "clearPendingTimer();"
    "queue=[];"
    "renderItem({kind:'loading',title:String(title||'').trim()||'正在处理请求',message:String(desc||'').trim()||'正在等待服务器响应，请稍候…',details:[]});"
    "}"
    "function parseDetails(raw){"
    "if(!raw)return [];"
    "try{var arr=JSON.parse(raw);return Array.isArray(arr)?arr:[];}catch(e){return [];}"
    "}"
    "function cleanResultUrl(){"
    "if(typeof location==='undefined'||typeof history==='undefined'||typeof history.replaceState!=='function'||typeof URL!=='function')return;"
    "try{"
    "var u=new URL(location.href);"
    "if(!u.searchParams.has('result'))return;"
    "u.searchParams.delete('result');u.searchParams.delete('msg');u.searchParams.delete('draft_id');"
    "var clean=u.pathname+(u.searchParams.toString()?('?'+u.searchParams.toString()):'')+(u.hash||'');"
    "history.replaceState(history.state,'',clean);"
    "var tn=document.querySelector&&document.querySelector('.theme-switcher input[name=\"next\"]');"
    "if(tn)tn.value=clean;"
    "}catch(e){}"
    "}"
    "function promote(){"
    "var mainEl=document.getElementById('main-content');"
    "if(!mainEl||typeof mainEl.querySelectorAll!=='function')return;"
    "var nodes=mainEl.querySelectorAll('.form-notice,[data-feedback-modal=\"1\"]');"
    "if(!nodes||!nodes.length)return;"
    "var promotedCount=0;"
    "for(var i=0;i<nodes.length;i++){"
    "var el=nodes[i];"
    "if(!el||el.hidden||el.getAttribute('data-promoted-toast')==='1')continue;"
    "var explicit=el.getAttribute('data-feedback-modal')==='1';"
    "if(!explicit&&typeof el.closest==='function'&&el.closest(SKIP_SEL))continue;"
    "var msg=String(el.getAttribute('data-feedback-message')||el.textContent||'').trim();"
    "var details=parseDetails(el.getAttribute('data-feedback-details')||'');"
    "if(!msg&&!details.length)continue;"
    "var rawKind=String(el.getAttribute('data-feedback-kind')||'').toLowerCase();"
    "var kind=rawKind==='error'||rawKind==='warn'||rawKind==='success'?rawKind:((el.classList&&el.classList.contains('form-notice--error'))||el.getAttribute('role')==='alert'?'error':((el.classList&&el.classList.contains('form-notice--warn'))?'warn':'success'));"
    "var ttl=String(el.getAttribute('data-feedback-title')||'').trim();"
    "el.setAttribute('data-promoted-toast','1');"
    "if(el.getAttribute('data-feedback-keep')!=='1'){el.hidden=true;}"
    "enqueueResult(kind,ttl,msg,details);"
    "promotedCount+=1;"
    "}"
    "if(promotedCount>0)cleanResultUrl();"
    "}"
    "function resetSubmittingForms(){"
    "clearPendingTimer();"
    "if(typeof document.querySelectorAll==='function'){"
    "var fs=document.querySelectorAll('form[data-feedback-submitting=\"1\"]');"
    "for(var i=0;i<fs.length;i++)fs[i].removeAttribute('data-feedback-submitting');"
    "}"
    "if(isLoading)closeModal(true);"
    "}"
    "function btnText(el){return String((el&&(el.textContent||el.value))||'').replace(/\\s+/g,' ').trim();}"
    "function parseDispositionName(hdr){"
    "var s=String(hdr||'');"
    "var mStar=/filename\\*=UTF-8''([^;\\s]+)/i.exec(s);"
    "if(mStar&&mStar[1]){try{return decodeURIComponent(mStar[1]);}catch(e){}}"
    "var mQ=/filename=\"([^\"]+)\"/i.exec(s)||/filename=([^;\\s]+)/i.exec(s);"
    "return (mQ&&mQ[1])?mQ[1]:'wechat-support-backup.zip';"
    "}"
    "function handleDownloadForm(form,title,desc){"
    "var action=(form.getAttribute('action')||location.pathname);"
    "var fd=typeof window.FormData==='function'?new window.FormData(form):null;"
    "var body=null,headers={'X-Requested-With':'fetch'};"
    "if(fd&&typeof window.URLSearchParams==='function'){"
    "var usp=new window.URLSearchParams();"
    "fd.forEach(function(v,k){if(typeof v==='string')usp.append(k,v);});"
    "body=usp.toString();"
    "headers['Content-Type']='application/x-www-form-urlencoded;charset=UTF-8';"
    "}"
    "showLoading(title,desc);"
    "window.fetch(action,{method:'POST',credentials:'same-origin',cache:'no-store',headers:headers,body:body})"
    ".then(function(res){"
    "if(!res.ok){return res.text().then(function(t){"
    "if(res.status===409&&t){form.removeAttribute('data-feedback-submitting');enqueueResult('error','备份导出失败',String(t).trim().slice(0,384),[]);return null;}"
    "throw new Error('HTTP '+res.status+(t?('：'+String(t).trim().slice(0,120)):''));},function(){throw new Error('HTTP '+res.status);});}"
    "var fname=parseDispositionName(res.headers&&res.headers.get?res.headers.get('content-disposition'):'');"
    "var rawOmitted=String((res.headers&&res.headers.get?res.headers.get('x-backup-media-truncated'):'')||'').trim();"
    "var omitted=/^\\d+$/.test(rawOmitted)?Number(rawOmitted):NaN;"
    "return res.blob().then(function(blob){return {blob:blob,fname:fname,omitted:omitted};});"
    "}).then(function(pack){"
    "if(!pack)return;"
    "form.removeAttribute('data-feedback-submitting');"
    "var url=window.URL.createObjectURL(pack.blob);"
    "var a=mk('a','');"
    "a.href=url;a.setAttribute('href',url);a.setAttribute('download',pack.fname);"
    "a.style.display='none';"
    "if(document.body)document.body.appendChild(a);"
    "if(typeof a.click==='function')a.click();"
    "if(a.parentNode)a.parentNode.removeChild(a);"
    "setTimeout(function(){try{window.URL.revokeObjectURL(url);}catch(e){}},5000);"
    "if(!Number.isSafeInteger(pack.omitted)){"
    "enqueueResult('warn','备份已下载，图片完整性待核对','无法确认备份文件（'+pack.fname+'）中是否缺少图片。清空历史前，请核对压缩包内的 backup-manifest.json 和图片文件。',[]);"
    "}else if(pack.omitted>0){"
    "enqueueResult('warn','备份已下载（部分图片已略过）','备份文件（'+pack.fname+'）中有 '+pack.omitted+' 张图片未打包，可能因超过 64 MB 上限、文件不可读或备份期间历史发生变更。清空历史前请核对并另行留存。',[]);"
    "}else{"
    "enqueueResult('success','备份已打包并开始下载','备份文件（'+pack.fname+'）已生成，浏览器已自动开始下载。',[]);"
    "}"
    "}).catch(function(err){"
    "form.removeAttribute('data-feedback-submitting');"
    "var em=(err&&err.message)?String(err.message):'请检查网络连接后重试。';"
    "enqueueResult('error','备份导出失败','生成或下载备份压缩包失败（'+em+'）。',[]);"
    "});"
    "}"
    "function onFormSubmit(e){"
    "if(!e||e.defaultPrevented)return;"
    "var form=e.target;"
    "if(!form||!form.tagName||String(form.tagName).toUpperCase()!=='FORM')return;"
    "var method=String(form.getAttribute('method')||'get').toLowerCase();"
    "if(method!=='post')return;"
    "if((form.classList&&form.classList.contains('theme-switcher'))||form.getAttribute('data-no-pending')==='1')return;"
    "var tgt=String(form.getAttribute('target')||'').trim();"
    "if(tgt&&tgt!=='_self')return;"
    "if(form.getAttribute('data-feedback-submitting')==='1'){if(typeof e.preventDefault==='function')e.preventDefault();return;}"
    "form.setAttribute('data-feedback-submitting','1');"
    "var sub=e.submitter||((lastSubmitter&&(Date.now()-lastSubmitterAt)<1000&&(lastSubmitter.form===form||(typeof lastSubmitter.closest==='function'&&lastSubmitter.closest('form')===form)))?lastSubmitter:null);"
    "lastSubmitter=null;lastSubmitterAt=0;"
    "var imm=(sub&&sub.getAttribute('data-pending-immediate')==='1')||form.getAttribute('data-pending-immediate')==='1';"
    "var lbl=btnText(sub);"
    "var title=(sub&&sub.getAttribute('data-pending-title'))||form.getAttribute('data-pending-title')||(lbl?('正在执行：'+lbl):'正在处理请求');"
    "var desc=(sub&&sub.getAttribute('data-pending-desc'))||form.getAttribute('data-pending-desc')||'正在等待服务器处理完成，请稍候，期间请勿重复提交或关闭页面。';"
    "if(form.getAttribute('data-download-submit')==='1'&&typeof window.fetch==='function'&&typeof window.Blob==='function'&&window.URL&&typeof window.URL.createObjectURL==='function'){"
    "if(typeof e.preventDefault==='function')e.preventDefault();"
    "handleDownloadForm(form,title,desc);"
    "return;"
    "}"
    "if(imm){showLoading(title,desc);}"
    "else{clearPendingTimer();pendingTimer=setTimeout(function(){showLoading(title,desc);},220);}"
    "}"
    "if(typeof document.addEventListener==='function'){"
    "document.addEventListener('click',function(e){"
    "var b=e&&e.target&&e.target.closest?e.target.closest('button,input[type=\"submit\"]'):null;"
    "if(!b)return;"
    "var tp=String(b.getAttribute('type')||'submit').toLowerCase();"
    "if(tp==='submit'){lastSubmitter=b;lastSubmitterAt=Date.now();}"
    "},true);"
    "}"
    "if(typeof window!=='undefined'){"
    "window.__dashboardFeedback={"
    "showLoading:showLoading,"
    "showSuccess:function(t,m,d){enqueueResult('success',t,m,d);},"
    "showWarn:function(t,m,d){enqueueResult('warn',t,m,d);},"
    "showError:function(t,m,d){enqueueResult('error',t,m,d);},"
    "close:closeModal,"
    "promote:promote"
    "};"
    "if(typeof window.addEventListener==='function'){"
    "window.addEventListener('dashboard:content-swapped',promote);"
    "window.addEventListener('submit',onFormSubmit,false);"
    "window.addEventListener('pageshow',function(e){if(e&&e.persisted)resetSubmittingForms();});"
    "}"
    "}"
    "promote();"
    "})();"
)

NOTICE_TOAST_SCRIPT_SHA256: Final[str] = base64.b64encode(
    hashlib.sha256(NOTICE_TOAST_SCRIPT.encode("utf-8")).digest()
).decode("ascii")


_NOTIFICATION_LEVEL_META: Final[str] = json.dumps(
    {str(level): {"short": short, "name": name, "desc": desc} for level, short, name, desc in NOTIFICATION_LEVELS},
    ensure_ascii=False,
)
_NOTIFICATION_LEVELS_BY_KIND: Final[str] = json.dumps({
    kind: [str(level) for level, *_ in NOTIFICATION_LEVELS if should_notify_for_level(level=level, item_kind=kind)]
    for kind in ("announcement", "staff_feedback")
})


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
    "var staffFbBadge=document.querySelector('[data-notif-staff-feedback-badge]');"
    "var pollUrl=bar.getAttribute('data-poll-url')||'/dashboard/notifications/poll';"
    "var iconUrl=bar.getAttribute('data-icon-url')||'/dashboard/static/assets/stu-logo-color.png';"
    "var ENABLED_KEY='library_dashboard_notif_enabled_v1';"
    "var LEVEL_KEY='library_dashboard_notif_level_v1';"
    "var notificationScope=bar.getAttribute('data-notification-scope');"
    "var scopeSuffix=notificationScope?':'+notificationScope:'';"
    "var CURSOR_KEY='library_dashboard_notif_cursor_v1'+scopeSuffix;"
    "var MON_CURSOR_KEY='library_dashboard_monitor_cursor_v1'+scopeSuffix;"
    "var INB_CURSOR_KEY='library_dashboard_notif_inbound_cursor_v1'+scopeSuffix;"
    "var ANN_CURSOR_KEY='library_dashboard_notif_announcement_cursor_v1'+scopeSuffix;"
    "var STAFF_FB_CURSOR_KEY='library_dashboard_staff_fb_cursor_v1'+scopeSuffix;"
    f"var notificationLevelsByKind={_NOTIFICATION_LEVELS_BY_KIND};"
    f"var LEVEL_META={_NOTIFICATION_LEVEL_META};"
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
    "function readStaffFbCursor(){return readIntCursor(STAFF_FB_CURSOR_KEY);}"
    "function normalizeLevel(raw){var s=String(raw||'').trim();return (s==='1'||s==='2'||s==='3')?s:'2';}"
    "function readLevel(){return normalizeLevel(readStore(LEVEL_KEY));}"
    "var cursor=readCursor();"
    "var monCursor=readMonCursor();"
    "var inbCursor=readInbCursor();"
    "var annCursor=readAnnCursor();"
    "var staffFbCursor=readStaffFbCursor();"
    "var feedbackKey='library_feedback_update_'+bar.getAttribute('data-feedback-scope');"
    "var feedbackRevision=null,refreshingFeedback=false;"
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
    "function updateStaffFeedbackBadge(cnt){"
    "if(!staffFbBadge)return;"
    "var c=Math.max(0,parseInt(cnt,10)||0);"
    "if(c>0){staffFbBadge.textContent=c>99?'99+':String(c);staffFbBadge.hidden=false;}"
    "else{staffFbBadge.textContent='';staffFbBadge.hidden=true;}"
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
    "if(u.pathname===window.location.pathname&&u.hash&&/^#(case|inbox|announcement|staff-feedback)-\\d+$/.test(u.hash)&&!document.getElementById(u.hash.slice(1))){"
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
    "tag:(opts&&opts.tag)?opts.tag+scopeSuffix:undefined,"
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
    # System notifications can appear on a locked screen; reader content stays in the dashboard.
    "var readerNotificationBody='请前往馆员工作台查看详情';"
    "function batchLead(items){"
    "for(var i=items.length-1;i>=0;i--){"
    "if(items[i].reason_code==='emergency')return items[i];"
    "}"
    "return items[items.length-1];"
    "}"
    "function notifyItems(items){"
    "if(!Array.isArray(items)||!items.length)return;"
    "if(items.length===1){"
    "var it=items[0];"
    "var rLabel=it.reason_label||'待人工回复';"
    "var title='【'+rLabel+'】需人工回复';"
    "var target=normalizeCaseUrl(it.target_url,it.case_id);"
    "fireNativeNotification(title,readerNotificationBody,{tag:'library-case-msg-'+it.notification_id,targetUrl:target,requireInteraction:it.reason_code==='emergency'});"
    "showToast({urgent:it.reason_code==='emergency',kind:it.reason_code,badgeText:rLabel,timeText:it.created_hm||'',title:it.reason_hint||'读者私信需人工回复',body:it.message_preview||it.summary||'',targetUrl:target});"
    "}else{"
    "var latest=items[items.length-1];"
    "var lead=batchLead(items);"
    "var hasUrgent=lead.reason_code==='emergency';"
    "var title=(hasUrgent?'【含紧急】':'')+'收到 '+items.length+' 条需人工回复私信';"
    "var body='最新（'+(lead.reason_label||'待人工回复')+'）：'+(lead.message_preview||lead.summary||'请前往馆员工作台处理');"
    "var target=normalizeCaseUrl(lead.target_url,lead.case_id);"
    "fireNativeNotification(title,readerNotificationBody,{tag:'library-case-batch-'+latest.notification_id,targetUrl:target,requireInteraction:hasUrgent});"
    "showToast({urgent:hasUrgent,kind:lead.reason_code,badgeText:(hasUrgent?'含紧急事项':'待人工回复'),timeText:lead.created_hm||'',title:title,body:body,targetUrl:target});"
    "}"
    "}"
    "function notifyInboundItems(items){"
    "if(!Array.isArray(items)||!items.length)return;"
    "if(items.length===1){"
    "var it=items[0];"
    "var rLabel=it.reason_label||'新私信';"
    "var isEmg=it.reason_code==='emergency';"
    "var title='【'+rLabel+'】收到读者消息';"
    "var target=it.target_url||('/dashboard/librarian?view=inbox#inbox-'+it.seq);"
    "fireNativeNotification(title,readerNotificationBody,{tag:'library-inbound-msg-'+it.seq,targetUrl:target,requireInteraction:isEmg});"
    "showToast({urgent:isEmg,kind:isEmg?'emergency':'inbound',badgeText:rLabel,timeText:it.received_hm||'',title:'收到读者新消息',body:it.message_preview||'',targetUrl:target,linkText:'查看读者私信 →'});"
    "}else{"
    "var latest=items[items.length-1];"
    "var lead=batchLead(items);"
    "var hasUrgent=lead.reason_code==='emergency';"
    "var title=(hasUrgent?'【含紧急】':'')+'收到 '+items.length+' 条读者新消息';"
    "var body='最新（'+(lead.reason_label||'新私信')+'）：'+(lead.message_preview||'请前往馆员工作台查看读者私信');"
    "var target=lead.target_url||('/dashboard/librarian?view=inbox#inbox-'+lead.seq);"
    "fireNativeNotification(title,readerNotificationBody,{tag:'library-inbound-batch-'+latest.seq,targetUrl:target,requireInteraction:hasUrgent});"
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
    """
    function checkMyFeedback(d,canNotify){
      const revision=d.staff_feedback_revision;
      if(!Number.isSafeInteger(revision))return;
      const unread=d.staff_feedback_unread_reply_count>0;
      const last=readIntCursor(feedbackKey);
      if(unread && revision>0 && (last===null || revision>last) && feedbackRevision!==revision){
        writeStore(feedbackKey,revision);
        if(canNotify){
          const title='问题反馈有更新',body='管理员已回复或更新处理状态，请查看我的反馈记录。';
          const target='/dashboard/staff-feedback';
          fireNativeNotification(title,body,{tag:feedbackKey,targetUrl:target});
          showToast({kind:'inbound',badgeText:'问题反馈',title:title,body:body,targetUrl:target,linkText:'查看反馈 →'});
        }
      }
      const panel=document.querySelector('.sfb-list-panel');
      if(!panel || (feedbackRevision===null && !unread)){
        feedbackRevision=revision;
        return;
      }
      if(document.hidden || refreshingFeedback || feedbackRevision===revision)return;
      refreshingFeedback=true;
      const url=location.href;
      fetch(url,{
        credentials:'same-origin',
        cache:'no-store',
        headers:{'X-Requested-With':'staff-feedback-refresh'},
      }).then(r=>r.ok?r.text():null).then(text=>{
        if(!text || url!==location.href || !panel.isConnected)return;
        const next=new DOMParser().parseFromString(text,'text/html');
        if(notificationScope && next.getElementById('dashboard-notif-bar')?.getAttribute('data-notification-scope')!==notificationScope)return;
        const list=next.querySelector('.sfb-list-panel');
        const tabs=next.querySelector('nav[aria-label="反馈状态筛选"]');
        if(!list || !tabs || !next.querySelector('.sfb-composer-panel'))return;
        for(const item of panel.querySelectorAll('details.compact-item[open][id]')){
          const refreshedItem=next.getElementById(item.id);
          if(refreshedItem)refreshedItem.open=true;
        }
        panel.replaceWith(list);
        document.querySelector('nav[aria-label="反馈状态筛选"]').replaceWith(tabs);
        feedbackRevision=revision;
        updateStaffFeedbackBadge(list.getAttribute('data-unread-reply-count'));
      }).catch(()=>{}).finally(()=>{refreshingFeedback=false;});
    }
    window.addEventListener('dashboard:content-swapped',()=>{
      const panel=document.querySelector('.sfb-list-panel[data-unread-reply-count]');
      if(panel)updateStaffFeedbackBadge(panel.getAttribute('data-unread-reply-count'));
    });
    """
    "function notifyStaffFeedbackItems(items){"
    "if(!Array.isArray(items)||!items.length)return;"
    "var catLabels={bug:'BUG 反馈',permission:'权限申请',suggestion:'功能建议',other:'其他事项'};"
    "var latest=items[items.length-1];"
    "if(items.length===1){"
    "var it=items[0];"
    "var catTxt=catLabels[String(it.category||'other')]||'馆员反馈';"
    "var title='【馆员反馈 · '+catTxt+'】'+(it.title||'新反馈');"
    "var who=it.submitter_name||'馆员';"
    "var body=(it.created_hm?(it.created_hm+' · '):'')+who+'：'+(it.content_preview||'请前往馆员反馈查看详情');"
    "var target=it.target_url||('/dashboard/staff-feedback?focus='+it.feedback_id+'#staff-feedback-'+it.feedback_id);"
    "fireNativeNotification(title,body,{tag:'library-staff-fb-'+it.feedback_id,targetUrl:target});"
    "showToast({urgent:false,kind:it.category==='bug'?'fallback':'inbound',badgeText:catTxt,timeText:it.created_hm||'',title:title,body:body,targetUrl:target,linkText:'查看馆员反馈 →'});"
    "}else{"
    "var title='收到 '+items.length+' 条新馆员反馈';"
    "var whoL=latest.submitter_name||'馆员';"
    "var body='最新（'+whoL+'）：'+(latest.title||latest.content_preview||'请前往馆员反馈查看详情');"
    "var target=latest.target_url||('/dashboard/staff-feedback?focus='+latest.feedback_id+'#staff-feedback-'+latest.feedback_id);"
    "fireNativeNotification(title,body,{tag:'library-staff-fb-batch-'+latest.feedback_id,targetUrl:target});"
    "showToast({urgent:false,kind:'inbound',badgeText:'馆员反馈',timeText:latest.created_hm||'',title:title,body:body,targetUrl:target,linkText:'查看馆员反馈 →'});"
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
    "var storedStaffFb=readStaffFbCursor();"
    "if(storedStaffFb!==null&&(staffFbCursor===null||storedStaffFb>staffFbCursor))staffFbCursor=storedStaffFb;"
    "var pollLevel=readLevel();"
    "level=pollLevel;"
    "var sentInbCursor=(pollLevel==='1'&&!needInbBootstrap&&inbCursor!==null)?inbCursor:null;"
    "var qParts=[];"
    "if(cursor!==null)qParts.push('after_id='+encodeURIComponent(String(cursor)));"
    "if(monCursor!==null)qParts.push('after_monitor_id='+encodeURIComponent(String(monCursor)));"
    "if(sentInbCursor!==null)qParts.push('after_inbound_id='+encodeURIComponent(String(sentInbCursor)));"
    "if(annCursor!==null)qParts.push('after_announcement_seq='+encodeURIComponent(String(annCursor)));"
    "if(staffFbCursor!==null)qParts.push('after_staff_feedback_id='+encodeURIComponent(String(staffFbCursor)));"
    "var url=qParts.length?(pollUrl+'?'+qParts.join('&')):pollUrl;"
    "var headers={'Accept':'application/json'};"
    "if(notificationScope)headers['X-Dashboard-Notification-Scope']=notificationScope;"
    "fetch(url,{credentials:'same-origin',cache:'no-store',headers:headers})"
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
    "if(notificationLevelsByKind.announcement.includes(curLevel)){notifyAnnouncements(freshAnns);}"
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
    "var canNotifyStaffFeedback=notificationLevelsByKind.staff_feedback.includes(curLevel);"
    "if(typeof d.staff_feedback_open_count==='number'||typeof d.staff_feedback_open_count==='string'){"
    "updateStaffFeedbackBadge(d.staff_feedback_open_count);"
    "}else if(typeof d.staff_feedback_unread_reply_count==='number'||typeof d.staff_feedback_unread_reply_count==='string'){"
    "updateStaffFeedbackBadge(d.staff_feedback_unread_reply_count);"
    "checkMyFeedback(d,canNotifyStaffFeedback);"
    "}"
    "if(typeof d.staff_feedback_latest_id==='number'||typeof d.staff_feedback_latest_id==='string'){"
    "var latestFb=parseInt(d.staff_feedback_latest_id,10);"
    "if(isFinite(latestFb)&&latestFb>=0){"
    "if(staffFbCursor===null){"
    "staffFbCursor=latestFb;"
    "writeStore(STAFF_FB_CURSOR_KEY,staffFbCursor);"
    "}else{"
    "var latestFbStored=readStaffFbCursor();"
    "var effFb=(latestFbStored!==null&&latestFbStored>staffFbCursor)?latestFbStored:staffFbCursor;"
    "var rawFb=Array.isArray(d.staff_feedback_items)?d.staff_feedback_items:[];"
    "var fbTruncated=(d.staff_feedback_has_more===true)||(rawFb.length>=20);"
    "if(!fbTruncated&&latestFb<effFb){"
    "staffFbCursor=latestFb;"
    "writeStore(STAFF_FB_CURSOR_KEY,staffFbCursor);"
    "}else{"
    "var freshFb=rawFb.filter(function(it){return it&&parseInt(it.feedback_id,10)>effFb;});"
    "var maxFbItem=effFb;"
    "rawFb.forEach(function(it){var fid=parseInt(it&&it.feedback_id,10);if(isFinite(fid)&&fid>maxFbItem)maxFbItem=fid;});"
    "var maxFb=fbTruncated?maxFbItem:(latestFb>maxFbItem?latestFb:maxFbItem);"
    "staffFbCursor=maxFb;"
    "writeStore(STAFF_FB_CURSOR_KEY,staffFbCursor);"
    "if(freshFb.length){"
    "hasNewActivity=true;"
    "if(canNotifyStaffFeedback){notifyStaffFeedbackItems(freshFb);}"
    "}"
    "}"
    "}"
    "}"
    "}"
    "if(hasNewActivity){try{window.dispatchEvent(new CustomEvent('dashboard:new-messages'));}catch(e){}}"
    "})"
    ".catch(function(){})"
    ".then(function(){inFlight=false;scheduleNext();});"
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
    "else if(e.key===STAFF_FB_CURSOR_KEY){var fc=readStaffFbCursor();if(fc!==null&&(staffFbCursor===null||fc>staffFbCursor))staffFbCursor=fc;}"
    "});"
    "function wakePoll(){"
    "if(document.hidden||stopped)return;"
    "if(!inFlight&&(Date.now()-lastPollAt)>1000){pollOnce();}"
    "else if(!inFlight){scheduleNext();}"
    "}"
    "document.addEventListener('visibilitychange',wakePoll);"
    "if(window.addEventListener)window.addEventListener('focus',wakePoll);"
    "updateCounts(bar.getAttribute('data-initial-open'),bar.getAttribute('data-initial-emergency'));"
    "renderLevelState();"
    "renderBarState();"
    "pollOnce();"
    "})();"
)

NOTIFICATION_SCRIPT_SHA256: Final[str] = base64.b64encode(
    hashlib.sha256(NOTIFICATION_SCRIPT.encode("utf-8")).digest()
).decode("ascii")
