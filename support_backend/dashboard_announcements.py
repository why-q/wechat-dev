"""Server-rendered Bulletin Board (公告板) HTML components, librarian reminder trigger, and modal script."""

from __future__ import annotations

import base64
from collections.abc import Mapping, Sequence
import hashlib
from typing import Any, Final
from urllib.parse import quote

from .dashboard_controls import action_dialog, compact_item
from .shared import escape_html, render_notice_html

ANNOUNCEMENT_TITLE_MAX_LEN = 120
ANNOUNCEMENT_CONTENT_MAX_LEN = 4000
VALID_ANNOUNCEMENT_FILTERS = frozenset({"all", "pinned"})

ANNOUNCEMENT_RESULT_NOTICES: dict[str, tuple[str, str]] = {
    "created": ("公告已发布并推送给在线馆员。", "info"),
    "resent": ("公告已更新并重新发送给在线馆员。", "info"),
    "saved": ("公告内容已保存（未重新发送提醒）。", "info"),
    "pinned": ("已将该公告置顶显示。", "info"),
    "unpinned": ("已取消该公告的置顶状态。", "info"),
    "deleted": ("公告已删除。", "info"),
    "invalid": ("请填写公告标题（最多 120 字）与正文内容（最多 4000 字）。", "error"),
    "not-found": ("未找到对应公告，可能已被删除。", "error"),
}

_PIN_ICON_PATHS = (
    '<path d="M9.5 2.5 13.5 6.5"/>'
    '<path d="M10.2 3.2 6.8 6.6 4.5 6.8 3.5 7.8 8.2 12.5 9.2 11.5 9.4 9.2 12.8 5.8"/>'
    '<path d="M5.85 10.15 2.5 13.5"/>'
)

def _icon(paths: str, cls: str = "") -> str:
    return (
        f'<svg class="{cls}" width="16" height="16" viewBox="0 0 16 16" fill="none" '
        'stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" '
        f'aria-hidden="true">{paths}</svg>'
    )


_PIN_ICON_SVG = _icon(_PIN_ICON_PATHS, "ann-pin-icon")
_UNPIN_ICON = _icon(_PIN_ICON_PATHS + '<path d="M2 2l12 12"/>')
_EDIT_ICON = _icon('<path d="M2 14l.8-3.6L11.5 1.7l2.8 2.8-8.7 8.7zM9.5 3.7l2.8 2.8"/>')
_DELETE_ICON = _icon('<path d="M2 4h12M6 4V2h4v2M3.5 4l.8 10h7.4l.8-10M6.5 7v4M9.5 7v4"/>')

_ANNOUNCEMENT_ICON_SVG = (
    '<svg class="ann-bell-icon" width="18" height="18" viewBox="0 0 16 16" fill="none" '
    'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" '
    'aria-hidden="true">'
    '<path d="M2.5 6.4v3.2a1 1 0 0 0 1 1h1.7l4.8 2.4a.8.8 0 0 0 1.2-.7V3.7a.8.8 0 0 0-1.2-.7L5.2 5.4H3.5a1 1 0 0 0-1 1Z"/>'
    '<path d="M5.2 10.6 6 13.5"/>'
    '<path d="M13 6.2a2.4 2.4 0 0 1 0 3.6"/>'
    "</svg>"
)


def _int(value: object, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return default


def _safe_announcement_id(raw: object) -> str:
    if isinstance(raw, bool):
        return ""
    try:
        return str(int(raw))  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return quote(str(raw or "").strip(), safe="")


def _sender_name(item: Mapping[str, Any]) -> str:
    for key in (
        "last_sent_by_display_name",
        "last_sent_by",
        "author_display_name",
        "author_username",
    ):
        value = str(item.get(key) or "").strip()
        if value:
            return value
    return "管理员"


def _send_count(item: Mapping[str, Any]) -> int:
    count = _int(item.get("send_count"), default=0)
    if count > 0:
        return count
    return 2 if bool(item.get("is_resent")) else 1


def _published_at(item: Mapping[str, Any]) -> str:
    for key in ("published_at_utc8", "created_at_utc8", "published_hm"):
        value = str(item.get(key) or "").strip()
        if value:
            return value
    return ""


def render_librarian_announcement_trigger(
    *,
    unread_count: int = 0,
    total_count: int = 0,
    latest_seq: int = 0,
    auto_open: bool = False,
    username: str = "",
) -> str:
    """Render the top-right announcement reminder icon button and new-notice popover for librarians."""
    unread = max(0, _int(unread_count))
    total = max(0, _int(total_count))
    seq = max(0, _int(latest_seq))
    clean_user = str(username or "").strip()
    label = f"查看公告（{unread} 条未读）" if unread > 0 else "查看公告"
    safe_label = escape_html(label)
    cls = "ann-bell-btn is-unread" if unread > 0 else "ann-bell-btn"
    dot_hidden = "" if unread > 0 else " hidden"
    auto_flag = "1" if auto_open else "0"
    user_attr = f' data-user="{escape_html(clean_user)}"' if clean_user else ""
    return (
        '<div class="ann-bell-wrap" id="dashboard-ann-wrap">'
        f'<button type="button" class="{cls}" id="dashboard-ann-btn" '
        'data-feed-url="/dashboard/announcements/feed" '
        'data-read-url="/dashboard/announcements/read" '
        'data-status-url="/dashboard/announcements/status" '
        f'data-unread="{unread}" data-total="{total}" data-latest-seq="{seq}" '
        f'data-auto-open="{auto_flag}"{user_attr} '
        'aria-haspopup="dialog" aria-controls="dashboard-ann-dialog" '
        f'aria-label="{safe_label}" title="{safe_label}">'
        f"{_ANNOUNCEMENT_ICON_SVG}"
        f'<span class="ann-bell-dot" id="dashboard-ann-dot"{dot_hidden} aria-hidden="true"></span>'
        "</button>"
        '<div class="ann-bell-popover" id="dashboard-ann-popover" role="status" aria-live="polite" hidden>'
        '<button type="button" class="ann-bell-popover-main" id="dashboard-ann-popover-open">'
        '<span class="ann-bell-popover-dot" aria-hidden="true"></span>'
        '<span class="ann-bell-popover-copy">'
        '<span class="ann-bell-popover-title" id="dashboard-ann-popover-title">有新的公告</span>'
        '<span class="ann-bell-popover-sub" id="dashboard-ann-popover-sub">点击查看最新公告</span>'
        "</span>"
        "</button>"
        '<button type="button" class="ann-bell-popover-close" id="dashboard-ann-popover-close" aria-label="关闭提醒">×</button>'
        "</div>"
        "</div>"
    )


ANNOUNCEMENT_MODAL_SCRIPT: Final[str] = (
    "(function(){"
    "var btn=document.getElementById('dashboard-ann-btn');"
    "if(!btn)return;"
    "var dot=document.getElementById('dashboard-ann-dot');"
    "var pop=document.getElementById('dashboard-ann-popover');"
    "var popOpen=document.getElementById('dashboard-ann-popover-open');"
    "var popClose=document.getElementById('dashboard-ann-popover-close');"
    "var popTitle=document.getElementById('dashboard-ann-popover-title');"
    "var popSub=document.getElementById('dashboard-ann-popover-sub');"
    "var feedUrl=btn.getAttribute('data-feed-url')||'/dashboard/announcements/feed';"
    "var readUrl=btn.getAttribute('data-read-url')||'/dashboard/announcements/read';"
    "var statusUrl=btn.getAttribute('data-status-url')||'/dashboard/announcements/status';"
    "var userKey=String(btn.getAttribute('data-user')||'').trim();"
    "var READ_SEQ_KEY='library_dashboard_ann_read_seq_v1'+(userKey?(':'+userKey):'');"
    "var PENDING_READ_KEY='library_dashboard_ann_pending_read_v1:'+userKey;"
    "var DAILY_KEY='library_dashboard_ann_daily_shown_v1'+(userKey?(':'+userKey):'');"
    "var STATE_KEY='library_dashboard_ann_state_v1'+(userKey?(':'+userKey):'');"
    "var hasNotifBar=Boolean(document.getElementById('dashboard-notif-bar'));"
    "function toNonNeg(v,fb){"
    "var n=parseInt(String(v===undefined||v===null?'':v),10);"
    "return (isFinite(n)&&n>=0)?n:(fb||0);"
    "}"
    "function todayStr(){"
    "var now=new Date();"
    "var y=now.getFullYear(),m=now.getMonth()+1,day=now.getDate();"
    "return String(y)+'-'+(m<10?'0':'')+String(m)+'-'+(day<10?'0':'')+String(day);"
    "}"
    "var unreadCount=toNonNeg(btn.getAttribute('data-unread'),0);"
    "var totalCount=toNonNeg(btn.getAttribute('data-total'),0);"
    "var latestSeq=toNonNeg(btn.getAttribute('data-latest-seq'),0);"
    "var autoOpen=btn.getAttribute('data-auto-open')==='1';"
    "var ackedReadSeq=(unreadCount<=0&&latestSeq>0)?latestSeq:0;"
    "var readReqId=0,ackLatestSeq=0,modalSnapshotSeq=0;"
    "var dlg=null,metaEl=null,bodyEl=null,reqId=0,ctrl=null,popoverFocusId='',olderBtn=null,newerBtn=null,refreshBtn=null;"
    "var pendingPop=null,lastStateAt=Date.now(),lastStatusAt=Date.now(),statusTimer=null,statusInFlight=false,statusStopped=false;"
    "function effectiveReadSeq(){return ackedReadSeq;}"
    "function clearPendingUpTo(seq){"
    "if(!pendingPop)return;"
    "var s=toNonNeg(seq,0);"
    "if(!pendingPop.seq||pendingPop.seq<=s)pendingPop=null;"
    "}"
    "function readStoredSeq(){"
    "try{"
    "var raw=window.localStorage?window.localStorage.getItem(READ_SEQ_KEY):null;"
    "if(raw===null||raw==='')return 0;"
    "return toNonNeg(raw,0);"
    "}catch(e){return 0;}"
    "}"
    "function writeStoredSeq(seq){"
    "var s=toNonNeg(seq,0);"
    "if(s<=0)return;"
    "try{"
    "if(!window.localStorage)return;"
    "var cur=readStoredSeq();"
    "if(s>cur||(latestSeq>0&&latestSeq<cur))window.localStorage.setItem(READ_SEQ_KEY,String(s));"
    "}catch(e){}"
    "}"
    "function readDailyShown(){"
    "try{return (window.localStorage&&window.localStorage.getItem(DAILY_KEY))||'';}catch(e){return '';}"
    "}"
    "function writeDailyShown(day){"
    "if(!day)return;"
    "try{if(window.localStorage)window.localStorage.setItem(DAILY_KEY,String(day));}catch(e){}"
    "}"
    "function writeSharedState(u,t,s,title,fid){"
    "try{"
    "if(!window.localStorage)return;"
    "window.localStorage.setItem(STATE_KEY,JSON.stringify({unreadCount:u,totalCount:t,latestSeq:s,latestTitle:title||'',latestId:fid||''}));"
    "}catch(e){}"
    "}"
    "function flushPendingPopover(){"
    "if(!pendingPop||isDialogOpen())return;"
    "var p=pendingPop;pendingPop=null;"
    "if(p.seq&&p.seq<=effectiveReadSeq())return;"
    "if(unreadCount>0){showPopover(unreadCount,p.title||'',p.focusId||'');}"
    "}"
    "function isDialogOpen(){"
    "return Boolean(dlg&&(dlg.open||(typeof dlg.hasAttribute==='function'&&dlg.hasAttribute('open'))));"
    "}"
    "function hidePopover(){"
    "popoverFocusId='';"
    "if(pop)pop.hidden=true;"
    "}"
    "function showPopover(count,titlePreview,focusId){"
    "if(!pop||isDialogOpen())return;"
    "var c=toNonNeg(count,0);"
    "if(c<=0){hidePopover();return;}"
    "popoverFocusId=(focusId!==undefined&&focusId!==null)?String(focusId).trim():'';"
    "if(popTitle)popTitle.textContent=c>1?('有 '+c+' 条新公告'):'有新的公告';"
    "if(popSub)popSub.textContent=(titlePreview&&String(titlePreview).trim())?String(titlePreview).trim():'点击查看最新公告';"
    "pop.hidden=false;"
    "}"
    "function setUnreadUi(count,total,seq){"
    "if(count!==undefined&&count!==null)unreadCount=toNonNeg(count,0);"
    "if(total!==undefined&&total!==null)totalCount=toNonNeg(total,0);"
    "if(seq!==undefined&&seq!==null)latestSeq=toNonNeg(seq,0);"
    "btn.setAttribute('data-unread',String(unreadCount));"
    "btn.setAttribute('data-total',String(totalCount));"
    "btn.setAttribute('data-latest-seq',String(latestSeq));"
    "if(btn.dataset){"
    "btn.dataset.unread=String(unreadCount);"
    "btn.dataset.total=String(totalCount);"
    "btn.dataset.latestSeq=String(latestSeq);"
    "}"
    "if(btn.classList&&typeof btn.classList.toggle==='function'){"
    "btn.classList.toggle('is-unread',unreadCount>0);"
    "}"
    "if(dot)dot.hidden=(unreadCount<=0);"
    "if(refreshBtn)refreshBtn.hidden=latestSeq<=modalSnapshotSeq;"
    "var lbl=unreadCount>0?('查看公告（'+unreadCount+' 条未读）'):'查看公告';"
    "btn.title=lbl;"
    "btn.setAttribute('title',lbl);"
    "btn.setAttribute('aria-label',lbl);"
    "}"
    "function mkEl(tag,cls,txt){"
    "var el=document.createElement(tag);"
    "if(cls)el.className=cls;"
    "if(txt!==undefined&&txt!==null)el.textContent=String(txt);"
    "return el;"
    "}"
    "function clearNode(node){if(!node)return;while(node.firstChild)node.removeChild(node.firstChild);}"
    "function restoreFocus(){"
    "if(btn&&typeof btn.focus==='function'&&(!document.contains||document.contains(btn))){"
    "try{btn.focus();}catch(e){}"
    "}"
    "}"
    "function closeModal(){"
    "reqId+=1;"
    "if(ctrl){try{ctrl.abort();}catch(e){}ctrl=null;}"
    "if(!dlg)return;"
    "if(typeof dlg.close==='function'&&dlg.open){dlg.close();}"
    "else{dlg.open=false;dlg.removeAttribute('open');restoreFocus();flushPendingPopover();}"
    "}"
    "function ensureDialog(){"
    "if(dlg)return dlg;"
    "if(!document.createElement||!document.body)return null;"
    "var existing=document.getElementById('dashboard-ann-dialog');"
    "if(existing){"
    "dlg=existing;"
    "metaEl=existing.querySelector('.ann-modal-meta');"
    "bodyEl=existing.querySelector('.ann-modal-body');"
    "return dlg;"
    "}"
    "var d=mkEl('dialog','ann-modal-dialog');"
    "d.id='dashboard-ann-dialog';"
    "d.setAttribute('aria-labelledby','dashboard-ann-title');"
    "var shell=mkEl('div','ann-modal-shell');"
    "var head=mkEl('div','ann-modal-head');"
    "var hMain=mkEl('div','ann-modal-head-main');"
    "var title=mkEl('h2','ann-modal-title','公告通知');"
    "title.id='dashboard-ann-title';"
    "var meta=mkEl('div','ann-modal-meta');"
    "meta.setAttribute('role','status');"
    "hMain.appendChild(title);hMain.appendChild(meta);"
    "var closeX=mkEl('button','ann-modal-close','×');"
    "closeX.type='button';closeX.setAttribute('type','button');closeX.setAttribute('aria-label','关闭公告');"
    "closeX.addEventListener('click',closeModal);"
    "head.appendChild(hMain);head.appendChild(closeX);"
    "var body=mkEl('div','ann-modal-body');"
    "var foot=mkEl('div','ann-modal-foot');"
    "var fNote=mkEl('span','ann-modal-foot-note','置顶公告固定在顶部，其余按日期从新到旧排序');"
    "var pageNav=mkEl('nav','ann-modal-pagination');"
    "pageNav.setAttribute('aria-label','公告分页');"
    "refreshBtn=mkEl('button','button button--quiet button--xs','查看新公告');"
    "refreshBtn.type='button';refreshBtn.hidden=true;"
    "refreshBtn.addEventListener('click',function(){openModal({});});"
    "olderBtn=mkEl('button','button button--quiet button--xs','较旧公告');"
    "olderBtn.type='button';olderBtn.hidden=true;"
    "olderBtn.addEventListener('click',function(){if(olderBtn.dataset.cursor)loadPage(olderBtn.dataset.cursor,'');});"
    "newerBtn=mkEl('button','button button--quiet button--xs','较新公告');"
    "newerBtn.type='button';newerBtn.hidden=true;"
    "newerBtn.addEventListener('click',function(){if(newerBtn.dataset.cursor)loadPage(newerBtn.dataset.cursor,'');});"
    "pageNav.appendChild(refreshBtn);pageNav.appendChild(olderBtn);pageNav.appendChild(newerBtn);"
    "var fBtn=mkEl('button','button button--quiet button--xs','我知道了');"
    "fBtn.type='button';fBtn.setAttribute('type','button');"
    "fBtn.addEventListener('click',closeModal);"
    "foot.appendChild(fNote);foot.appendChild(pageNav);foot.appendChild(fBtn);"
    "shell.appendChild(head);shell.appendChild(body);shell.appendChild(foot);"
    "d.appendChild(shell);"
    "d.addEventListener('click',function(ev){if(ev&&ev.target===d)closeModal();});"
    "d.addEventListener('close',function(){"
    "reqId+=1;"
    "if(ctrl){try{ctrl.abort();}catch(e){}ctrl=null;}"
    "restoreFocus();"
    "flushPendingPopover();"
    "});"
    "document.body.appendChild(d);"
    "dlg=d;metaEl=meta;bodyEl=body;"
    "return dlg;"
    "}"
    # A reload can interrupt even a keepalive request. Store only displayed versions, never a high-water mark.
    "function savePendingRead(value){"
    "if(!userKey)return;"
    "try{if(value)window.sessionStorage.setItem(PENDING_READ_KEY,value);else window.sessionStorage.removeItem(PENDING_READ_KEY);}catch(e){}"
    "}"
    "function markRead(publishSeqs,visibleUnread,resuming){"
    "var versions=Array.isArray(publishSeqs)?publishSeqs.map(function(v){return toNonNeg(v,0);}).filter(function(v){return v>0;}):[];"
    "if(!versions.length)return;"
    "var previousUnread=unreadCount,previousTotal=totalCount;"
    "var optimisticUnread=Math.max(0,unreadCount-toNonNeg(visibleUnread,0));"
    "readReqId+=1;var myReadId=readReqId;"
    "var pageId=reqId,receipt=versions.join(',');"
    "savePendingRead(receipt);"
    "if(pendingPop&&versions.indexOf(toNonNeg(pendingPop.seq,0))>=0)pendingPop=null;"
    "if(olderBtn)olderBtn.disabled=true;if(newerBtn)newerBtn.disabled=true;if(refreshBtn)refreshBtn.disabled=true;"
    "setUnreadUi(optimisticUnread,totalCount,latestSeq);"
    "if(optimisticUnread===0)hidePopover();"
    "function submit(keepalive){"
    "return fetch(readUrl,{"
    "method:'POST',"
    "credentials:'same-origin',"
    "cache:'no-store',"
    "keepalive:keepalive,"
    "headers:{'Content-Type':'application/x-www-form-urlencoded;charset=UTF-8','Accept':'application/json','X-Requested-With':'fetch'},"
    "body:'publish_seqs='+encodeURIComponent(receipt)"
    "});"
    "}"
    "var request=submit(!resuming);"
    "if(!resuming)request=request.catch(function(err){"
    "if(myReadId!==readReqId)throw err;"
    "return submit(false);"
    "});"
    "request.then(function(res){"
    "if(!res||!res.ok)throw new Error(res&&res.status?String(res.status):'');"
    "return res.json();"
    "}).then(function(j){"
    "if(myReadId!==readReqId)return;"
    "if(!j||typeof j!=='object'||j.last_read_seq===undefined||j.unread_count===undefined)throw new Error('invalid read receipt');"
    "savePendingRead('');"
    "ackedReadSeq=Math.max(ackedReadSeq,toNonNeg(j.last_read_seq,0));"
    "writeStoredSeq(ackedReadSeq);"
    "var srvLatest=toNonNeg(j.latest_seq,latestSeq);"
    "var srvUnread=toNonNeg(j.unread_count,unreadCount);"
    "var srvTotal=toNonNeg(j.total,totalCount);"
    "if(srvLatest<latestSeq)srvUnread=unreadCount;"
    "ackLatestSeq=Math.max(ackLatestSeq,srvLatest);"
    "setUnreadUi(srvUnread,srvTotal,Math.max(latestSeq,srvLatest));"
    "writeSharedState(srvUnread,srvTotal,Math.max(latestSeq,srvLatest),j.latest_title||'',j.latest_id||'');"
    "if(srvUnread===0){pendingPop=null;hidePopover();}"
    "else if(resuming&&pageId===reqId)showPopover(srvUnread,j.latest_title,j.latest_id);"
    "if(olderBtn)olderBtn.disabled=false;if(newerBtn)newerBtn.disabled=false;if(refreshBtn)refreshBtn.disabled=latestSeq<=modalSnapshotSeq;"
    "}).catch(function(err){"
    "if(myReadId!==readReqId)return;"
    "setUnreadUi(Math.max(unreadCount,previousUnread),Math.max(totalCount,previousTotal),latestSeq);"
    "var reason=err&&/^\\d{3}$/.test(err.message)?'（'+err.message+'）':'';"
    "if(pageId===reqId&&isDialogOpen()&&metaEl){"
    "metaEl.textContent='已读状态未保存'+reason+'，请刷新页面重试。';"
    "}else if(resuming&&pageId===reqId){"
    "showPopover(unreadCount,'点击重新查看并确认','');"
    "if(popTitle)popTitle.textContent='已读状态未保存'+reason;"
    "}"
    "if(olderBtn)olderBtn.disabled=false;if(newerBtn)newerBtn.disabled=false;if(refreshBtn)refreshBtn.disabled=latestSeq<=modalSnapshotSeq;"
    "});"
    "}"
    "function renderItems(data,focusId){"
    "clearNode(bodyEl);"
    "var items=(data&&Array.isArray(data.items))?data.items:[];"
    "var dTotal=(data&&typeof data.total==='number'&&isFinite(data.total))?toNonNeg(data.total,items.length):items.length;"
    "var dUnread=(data&&data.unread_count!==undefined)?toNonNeg(data.unread_count,0):0;"
    "var dSeq=(data&&data.latest_seq!==undefined)?toNonNeg(data.latest_seq,latestSeq):latestSeq;"
    "var pageSeq=(data&&data.snapshot_seq!==undefined)?toNonNeg(data.snapshot_seq,dSeq):dSeq;"
    "var previousCursor=data&&data.previous_cursor?String(data.previous_cursor):'';"
    "var nextCursor=data&&data.next_cursor?String(data.next_cursor):'';"
    "if(metaEl)metaEl.textContent=dUnread>0?(dUnread+' 条未读 · 共 '+dTotal+' 条 · 按日期排序'):('共 '+dTotal+' 条 · 按日期排序');"
    "if(olderBtn){olderBtn.dataset.cursor=nextCursor;olderBtn.hidden=!nextCursor;}"
    "if(newerBtn){newerBtn.dataset.cursor=previousCursor;newerBtn.hidden=!previousCursor;}"
    "modalSnapshotSeq=pageSeq;"
    "if(refreshBtn){refreshBtn.hidden=latestSeq<=modalSnapshotSeq;}"
    "if(dSeq>=latestSeq){setUnreadUi(dUnread,dTotal,dSeq);}"
    "if(!items.length){"
    "bodyEl.appendChild(mkEl('p','ann-modal-state','管理员暂未发布公告。'));"
    "}else{"
    "var ol=mkEl('ol','ann-modal-list');"
    "var focusedNode=null;"
    "items.forEach(function(it){"
    "if(!it||typeof it!=='object')return;"
    "var aid=(it.announcement_id!==undefined&&it.announcement_id!==null)?String(it.announcement_id):'';"
    "var isPinned=Boolean(it.is_pinned);"
    "var isUnread=Boolean(it.is_unread);"
    "var cls='ann-modal-item'+(isPinned?' ann-modal-item--pinned':'')+(isUnread?' ann-modal-item--unread':' ann-modal-item--read');"
    "var li=mkEl('li','');"
    "var item=mkEl('details','compact-item '+cls);"
    "if(aid)item.setAttribute('data-ann-id',aid);"
    "var summary=mkEl('summary','');"
    "var tGroup=mkEl('span','ann-modal-item-title-group');"
    "if(isPinned)tGroup.appendChild(mkEl('span','badge ochre','置顶'));"
    "if(isUnread)tGroup.appendChild(mkEl('span','badge teal ann-unread-badge','未读'));"
    "var titleTxt=String(it.title||'').trim()||'（无标题）';"
    "tGroup.appendChild(mkEl('span','ann-modal-item-title',titleTxt));"
    "var sender=String(it.sender_name||it.last_sent_by_display_name||it.last_sent_by||it.author_display_name||it.author_username||'').trim()||'管理员';"
    "var pub=String(it.published_at_utc8||it.created_at_utc8||it.published_hm||'').trim();"
    "var mParts=[sender];"
    "if(pub)mParts.push(pub);"
    "summary.appendChild(tGroup);"
    "item.appendChild(summary);"
    "var content=mkEl('div','compact-body');"
    "content.appendChild(mkEl('div','ann-modal-item-meta',mParts.join(' · ')));"
    "content.appendChild(mkEl('p','ann-modal-item-body',String(it.content||'')));"
    "item.appendChild(content);"
    "var isFocused=Boolean(focusId&&aid&&aid===focusId);"
    "item.open=isUnread||isFocused;"
    "if(isFocused){"
    "if(item.classList&&typeof item.classList.add==='function')item.classList.add('is-focused');"
    "else item.className+=' is-focused';"
    "focusedNode=item;"
    "}"
    "li.appendChild(item);"
    "ol.appendChild(li);"
    "});"
    "bodyEl.appendChild(ol);"
    "if(focusedNode&&typeof focusedNode.scrollIntoView==='function'){"
    "try{focusedNode.scrollIntoView({block:'nearest'});}catch(e){}"
    "}"
    "}"
    "var displayedSeqs=items.map(function(it){return it&&it.publish_seq;}).filter(function(seq){return toNonNeg(seq,0)>0;});"
    "var displayedUnread=items.filter(function(it){return it&&it.is_unread;}).length;"
    "if(dUnread>0&&displayedUnread>0&&displayedSeqs.length){markRead(displayedSeqs,displayedUnread);}"
    "else if(dUnread===0&&dSeq>=latestSeq){hidePopover();}"
    "}"
    "function renderError(msg,retryAction){"
    "clearNode(bodyEl);"
    "var box=mkEl('div','ann-modal-error');"
    "box.appendChild(mkEl('p','ann-modal-state',msg||'公告加载失败，请稍后重试。'));"
    "var retry=mkEl('button','button button--quiet button--xs','重新加载');"
    "retry.type='button';retry.setAttribute('type','button');"
    "retry.addEventListener('click',retryAction||function(){openModal({});});"
    "box.appendChild(retry);"
    "bodyEl.appendChild(box);"
    "}"
    "function loadPage(cursor,focusId){"
    "clearNode(bodyEl);"
    "bodyEl.appendChild(mkEl('p','ann-modal-state','正在加载公告…'));"
    "reqId+=1;var myId=reqId;"
    "if(ctrl){try{ctrl.abort();}catch(e){}}"
    "ctrl=typeof window.AbortController==='function'?new window.AbortController():null;"
    "var url=feedUrl;"
    "if(cursor)url+='?cursor='+encodeURIComponent(String(cursor));"
    "else if(focusId)url+='?focus_id='+encodeURIComponent(String(focusId));"
    "var fetchOpts={credentials:'same-origin',cache:'no-store',headers:{'Accept':'application/json','X-Requested-With':'fetch'}};"
    "if(ctrl)fetchOpts.signal=ctrl.signal;"
    "fetch(url,fetchOpts)"
    ".then(function(res){"
    "if(res.status===401||res.status===403)return {__err:'登录状态已过期，请刷新页面后重试。'};"
    "if(res.status===409)return {__err:'公告顺序已更新，请重新加载。',__reload:true};"
    "if(!res.ok)throw new Error('http '+res.status);"
    "return res.json();"
    "})"
    ".then(function(data){"
    "if(myId!==reqId)return;"
    "if(!data||typeof data!=='object'){renderError('公告加载失败，请稍后重试。',function(){loadPage(cursor,focusId);});return;}"
    "if(data.__err){renderError(data.__err,data.__reload?function(){openModal({});}:function(){loadPage(cursor,focusId);});return;}"
    "renderItems(data,focusId);"
    "})"
    ".catch(function(err){"
    "if(err&&err.name==='AbortError')return;"
    "if(myId!==reqId)return;"
    "renderError('公告加载失败，请稍后重试。',function(){loadPage(cursor,focusId);});"
    "});"
    "}"
    "function openModal(opts){"
    "opts=opts||{};"
    "pendingPop=null;"
    "hidePopover();"
    "writeDailyShown(todayStr());"
    "var focusId=(opts.focusId!==undefined&&opts.focusId!==null)?String(opts.focusId).trim():'';"
    "var d=ensureDialog();"
    "if(!d)return;"
    "if(metaEl)metaEl.textContent='';"
    "clearNode(bodyEl);"
    "bodyEl.appendChild(mkEl('p','ann-modal-state','正在加载公告…'));"
    "if(typeof d.showModal==='function'){if(!d.open)d.showModal();}else{d.open=true;d.setAttribute('open','');}"
    "loadPage('',focusId);"
    "}"
    "btn.addEventListener('click',function(){openModal({});});"
    "if(popOpen){popOpen.addEventListener('click',function(){var fid=popoverFocusId;hidePopover();openModal(fid?{focusId:fid}:{});});}"
    "if(popClose){popClose.addEventListener('click',function(ev){if(ev&&typeof ev.stopPropagation==='function')ev.stopPropagation();hidePopover();});}"
    "function applyState(d,fromStorage){"
    "if(!d||typeof d!=='object')return;"
    "lastStateAt=Date.now();"
    "var prevUnread=unreadCount,prevSeq=latestSeq;"
    "var u=d.unreadCount!==undefined?d.unreadCount:d.unread_count;"
    "var t=d.totalCount!==undefined?d.totalCount:(d.total_count!==undefined?d.total_count:d.total);"
    "var s=d.latestSeq!==undefined?d.latestSeq:d.latest_seq;"
    "var title=d.latestTitle!==undefined?d.latestTitle:(d.latest_title||'');"
    "var fid=(d.latestId!==undefined&&d.latestId!==null)?d.latestId:((d.latest_id!==undefined&&d.latest_id!==null)?d.latest_id:'');"
    "var nextUnread=u!==undefined?toNonNeg(u,unreadCount):unreadCount;"
    "var nextTotal=t!==undefined?toNonNeg(t,totalCount):totalCount;"
    "var nextSeq=s!==undefined?toNonNeg(s,latestSeq):latestSeq;"
    "var effRead=effectiveReadSeq();"
    "if(!fromStorage&&ackLatestSeq>0&&nextSeq<=ackLatestSeq&&nextUnread>unreadCount)return;"
    "if(nextUnread>0&&nextSeq>0&&nextSeq<=effRead)return;"
    "if(fromStorage&&nextSeq>0&&nextSeq<latestSeq)return;"
    "if(nextUnread===0&&nextSeq>0&&nextSeq<latestSeq&&unreadCount>0)return;"
    "if(nextUnread===0&&nextSeq>ackedReadSeq){"
    "ackedReadSeq=nextSeq;"
    "if(!fromStorage)writeStoredSeq(ackedReadSeq);"
    "}"
    "setUnreadUi(nextUnread,nextTotal,nextSeq);"
    "var grew=Boolean(d.hasNew)||unreadCount>prevUnread||(latestSeq>prevSeq&&unreadCount>0);"
    "if(!fromStorage&&(grew||unreadCount!==prevUnread||latestSeq!==prevSeq)){"
    "writeSharedState(unreadCount,totalCount,latestSeq,title,fid);"
    "}"
    "if(unreadCount<=0){pendingPop=null;hidePopover();}"
    "else if(grew){"
    "if(isDialogOpen()){pendingPop={title:title,focusId:fid,seq:latestSeq};}"
    "else{pendingPop=null;showPopover(unreadCount,title,fid);}"
    "}"
    "}"
    "function scheduleStatus(){"
    "if(statusStopped)return;"
    "if(statusTimer)clearTimeout(statusTimer);"
    "var delay=hasNotifBar?12000:(document.hidden?15000:5000);"
    "statusTimer=setTimeout(function(){"
    "if(statusStopped)return;"
    "if(hasNotifBar&&(Date.now()-lastStateAt)<=11000){scheduleStatus();return;}"
    "checkStatus();"
    "},delay);"
    "}"
    "function checkStatus(){"
    "if(statusStopped||statusInFlight||typeof fetch!=='function')return;"
    "statusInFlight=true;lastStatusAt=Date.now();"
    "fetch(statusUrl,{credentials:'same-origin',cache:'no-store',headers:{'Accept':'application/json','X-Requested-With':'fetch'}})"
    ".then(function(r){"
    "if(r.status===401||r.status===403||r.status===404){statusStopped=true;return null;}"
    "return r.ok?r.json():null;"
    "})"
    ".then(function(data){"
    "if(data&&typeof data==='object')applyState(data,false);"
    "})"
    ".catch(function(){})"
    ".then(function(){statusInFlight=false;scheduleStatus();});"
    "}"
    "function wakeStatus(){"
    "if(document.hidden||statusStopped||hasNotifBar)return;"
    "if(!statusInFlight&&(Date.now()-lastStatusAt)>1000){checkStatus();}"
    "else if(!statusInFlight){scheduleStatus();}"
    "}"
    "window.addEventListener('dashboard:announcement-state',function(ev){"
    "var d=(ev&&ev.detail&&typeof ev.detail==='object')?ev.detail:null;"
    "applyState(d,false);"
    "});"
    "window.addEventListener('dashboard:open-announcements',function(ev){"
    "var fid=ev&&ev.detail&&ev.detail.focusId!==undefined?ev.detail.focusId:'';"
    "openModal(fid?{focusId:fid}:{});"
    "});"
    "window.addEventListener('storage',function(ev){"
    "if(!ev)return;"
    "if(ev.key===READ_SEQ_KEY){"
    "var s=(ev.newValue!==undefined&&ev.newValue!==null)?toNonNeg(ev.newValue,0):readStoredSeq();"
    "var cur=readStoredSeq();"
    "if(cur>s)s=cur;"
    "if(s>ackedReadSeq){"
    "ackedReadSeq=s;"
    "}"
    "clearPendingUpTo(s);"
    "if(s>0&&s>=latestSeq){"
    "pendingPop=null;"
    "if(unreadCount>0)setUnreadUi(0,totalCount,latestSeq);"
    "hidePopover();"
    "}"
    "}else if(ev.key===STATE_KEY&&ev.newValue){"
    "try{var st=JSON.parse(String(ev.newValue));if(st&&typeof st==='object')applyState(st,true);}catch(e){}"
    "}"
    "});"
    "if(document.addEventListener)document.addEventListener('visibilitychange',wakeStatus);"
    "if(window.addEventListener)window.addEventListener('focus',wakeStatus);"
    "scheduleStatus();"
    "var urlWantsOpen=false;"
    "var hashFocusId='';"
    "try{"
    "var locHref=(window.location&&window.location.href)||'';"
    "if(locHref){"
    "var curUrl=new URL(locHref);"
    "urlWantsOpen=curUrl.searchParams.get('announcements')==='open';"
    "var hm=/^#announcement-(\\d+)$/.exec(curUrl.hash||(window.location&&window.location.hash)||'');"
    "if(hm)hashFocusId=hm[1];"
    "}"
    "}catch(e){}"
    "if(!hashFocusId){"
    "var hm2=/^#announcement-(\\d+)$/.exec((window.location&&window.location.hash)||'');"
    "if(hm2)hashFocusId=hm2[1];"
    "}"
    "var today=todayStr();"
    "var dailyDue=(totalCount>0&&readDailyShown()!==today);"
    "if(!unreadCount)savePendingRead('');"
    "if(autoOpen||urlWantsOpen||dailyDue){"
    "btn.setAttribute('data-auto-open','0');"
    "if(window.history&&typeof window.history.replaceState==='function'){"
    "try{"
    "var cleanUrl=new URL(window.location.href);"
    "if(cleanUrl.searchParams.has('announcements')){"
    "cleanUrl.searchParams.delete('announcements');"
    "var qs=cleanUrl.searchParams.toString();"
    "var nextPath=cleanUrl.pathname+(qs?('?'+qs):'')+(cleanUrl.hash||'');"
    "window.history.replaceState(null,'',nextPath);"
    "}"
    "}catch(e){}"
    "}"
    "openModal(hashFocusId?{focusId:hashFocusId}:{});"
    "}else if(unreadCount>0){"
    "var pending='';"
    "try{if(userKey)pending=window.sessionStorage.getItem(PENDING_READ_KEY)||'';}catch(e){}"
    "if(/^[1-9]\\d{0,18}(,[1-9]\\d{0,18}){0,99}$/.test(pending))markRead(pending.split(','),0,true);"
    "else showPopover(unreadCount,'','');"
    "}"
    "})();"
)

ANNOUNCEMENT_MODAL_SCRIPT_SHA256: Final[str] = base64.b64encode(
    hashlib.sha256(ANNOUNCEMENT_MODAL_SCRIPT.encode("utf-8")).digest()
).decode("ascii")


def _render_filter_tabs(*, active_filter: str, total_count: int, pinned_count: int) -> str:
    all_curr = ' aria-current="page"' if active_filter == "all" else ""
    pinned_curr = ' aria-current="page"' if active_filter == "pinned" else ""
    return (
        '<nav class="view-tabs" aria-label="公告筛选">'
        f'<a href="/dashboard/announcements"{all_curr}>全部公告 <span class="view-tab-count">{total_count}</span></a>'
        f'<a href="/dashboard/announcements?filter=pinned"{pinned_curr}>置顶公告 <span class="view-tab-count">{pinned_count}</span></a>'
        "</nav>"
    )


def _render_composer_panel(*, opened: bool = False, notice: str = "", notice_kind: str = "info") -> str:
    body = (
        render_notice_html(notice, notice_kind)
        + '<form class="ann-form" method="post" action="/dashboard/admin/announcements/create">'
        '<label class="ann-field"><span>公告标题</span>'
        f'<input class="form-control" name="title" maxlength="{ANNOUNCEMENT_TITLE_MAX_LEN}" '
        'required autocomplete="off" placeholder="例如：本周五 14:00 借阅系统维护通知">'
        "</label>"
        '<label class="ann-field"><span>公告正文</span>'
        f'<textarea class="form-control ann-textarea" name="content" rows="4" maxlength="{ANNOUNCEMENT_CONTENT_MAX_LEN}" '
        'required placeholder="输入要向全体馆员发布的工作通知或说明…"></textarea>'
        "</label>"
        '<div class="ann-form-footer">'
        '<label class="ann-pin-check"><input type="checkbox" name="is_pinned" value="1"><span>发布并置顶显示</span></label>'
        '<button class="button" type="submit">发布公告</button>'
        "</div>"
        "</form>"
    )
    return action_dialog(
        "announcement-create", "发布新公告", body, opened=opened,
        icon_svg=_icon('<path d="M8 1v14M1 8h14"/>'),
    )


def _render_admin_actions(
    *,
    aid: str,
    title: str,
    content: str,
    is_pinned: bool,
    active_filter: str,
    page: int,
    edit_open: bool = False,
    notice: str = "",
    notice_kind: str = "info",
) -> str:
    pin_value = "0" if is_pinned else "1"
    pin_label = "取消置顶" if is_pinned else "置顶公告"
    checked_attr = " checked" if is_pinned else ""
    context_inputs = (
        f'<input type="hidden" name="filter" value="{escape_html(active_filter)}">'
        f'<input type="hidden" name="page" value="{page}">'
    )

    return (
        '<div class="ann-item-actions">'
        f'<form method="post" action="/dashboard/admin/announcements/{aid}/pin">'
        f'<input type="hidden" name="is_pinned" value="{pin_value}">'
        f'{context_inputs}'
        f'<button class="button button--quiet" type="submit" aria-label="{pin_label}" title="{pin_label}">'
        f'{_UNPIN_ICON if is_pinned else _PIN_ICON_SVG}</button>'
        "</form>"
        + action_dialog(
            f"announcement-edit-{aid}",
            "编辑并重发",
            render_notice_html(notice, notice_kind)
            + f'<form class="ann-edit-form" method="post" action="/dashboard/admin/announcements/{aid}/edit">'
        f'{context_inputs}'
        '<label class="ann-field"><span>公告标题</span>'
        f'<input class="form-control" name="title" value="{escape_html(title)}" '
        f'maxlength="{ANNOUNCEMENT_TITLE_MAX_LEN}" required autocomplete="off">'
        "</label>"
        '<label class="ann-field"><span>公告正文</span>'
        f'<textarea class="form-control ann-textarea" name="content" rows="4" '
        f'maxlength="{ANNOUNCEMENT_CONTENT_MAX_LEN}" required>{escape_html(content)}</textarea>'
        "</label>"
        '<div class="ann-edit-footer">'
        '<label class="ann-pin-check">'
        f'<input type="checkbox" name="is_pinned" value="1"{checked_attr}>'
        "<span>置顶显示</span>"
        "</label>"
        '<div class="ann-edit-buttons">'
        '<button class="button button--xs" type="submit" name="submit_action" value="resend">保存并重新发送</button>'
        '<button class="button button--quiet button--xs" type="submit" name="submit_action" value="save">仅保存修改</button>'
        "</div>"
        "</div>"
        "</form>",
            title=f"编辑公告：{title}",
            icon_svg=_EDIT_ICON,
            opened=edit_open,
        )
        + action_dialog(
            f"announcement-delete-{aid}",
            "删除",
            f'<form method="post" action="/dashboard/admin/announcements/{aid}/delete">'
        '<input type="hidden" name="confirm" value="yes">'
        f'{context_inputs}'
        '<span class="trash-confirm-label">确认删除此公告？</span>'
        '<button class="button button--danger button--xs" type="submit">确认删除</button>'
        "</form>",
            title=f"删除公告：{title}",
            icon_svg=_DELETE_ICON,
            danger=True,
        )
        + "</div>"
    )


def _render_announcement_item(
    item: Mapping[str, Any],
    *,
    is_admin: bool,
    active_filter: str,
    page: int,
    edit_open: bool = False,
    notice: str = "",
    notice_kind: str = "info",
) -> str:
    aid = escape_html(_safe_announcement_id(item.get("announcement_id", "")))
    title = str(item.get("title") or "").strip() or "（无标题）"
    content = str(item.get("content") or "")
    is_pinned = bool(item.get("is_pinned"))
    send_count = _send_count(item)
    edited_after_send = bool(item.get("edited_after_send"))
    sender = _sender_name(item)
    published = _published_at(item)
    updated_at = str(item.get("updated_at_utc8") or "").strip()

    pin_badge = (
        f'<span class="badge ochre ann-pin-badge">{_PIN_ICON_SVG}<span>置顶</span></span>'
        if is_pinned
        else ""
    )
    resent_badge = (
        f'<span class="badge teal">已修订重发 · 第 {send_count} 次发送</span>'
        if send_count > 1
        else ""
    )
    edited_badge = '<span class="badge muted">已编辑</span>' if edited_after_send else ""

    verb = "重发于" if send_count > 1 else "发布于"
    meta_parts = [sender]
    if published:
        meta_parts.append(f"{verb} {published}")
    if edited_after_send and updated_at:
        meta_parts.append(f"编辑于 {updated_at}")

    actions_html = (
        _render_admin_actions(
            aid=aid,
            title=title,
            content=content,
            is_pinned=is_pinned,
            active_filter=active_filter,
            page=page,
            edit_open=edit_open,
            notice=notice,
            notice_kind=notice_kind,
        )
        if is_admin and aid
        else ""
    )
    summary = (
        f'<span class="ann-summary-title">{escape_html(title)}</span>'
        f"{pin_badge}{resent_badge}{edited_badge}"
    )
    body = (
        '<div class="ann-item-head">'
        f'<h3 class="ann-item-title">{escape_html(title)}</h3>'
        f'<div class="ann-item-meta">{escape_html(" · ".join(meta_parts))}</div>'
        "</div>"
        f'<div class="ann-item-body">{escape_html(content)}</div>'
    )
    key = f"announcement-{aid}" if aid else ""
    return f"<li>{compact_item(summary, body, key=key)}{actions_html}</li>"


def render_announcements_page(
    announcements: Sequence[Mapping[str, Any]],
    *,
    counts: Mapping[str, Any] | None = None,
    is_admin: bool = False,
    active_filter: str = "all",
    page: int = 1,
    page_count: int = 1,
    notice: str = "",
    notice_kind: str = "info",
    edit_id: int = 0,
    open_composer: bool = False,
) -> str:
    """Render the server-rendered Bulletin Board (公告板) main content HTML."""
    filt = active_filter if active_filter in VALID_ANNOUNCEMENT_FILTERS else "all"
    items = (
        [item for item in announcements if isinstance(item, Mapping)]
        if isinstance(announcements, Sequence) and not isinstance(announcements, (str, bytes))
        else []
    )
    counts_map = counts if isinstance(counts, Mapping) else {}
    computed_pinned = sum(1 for item in items if bool(item.get("is_pinned")))
    total_count = max(0, _int(counts_map.get("total"), default=len(items)))
    pinned_count = max(0, _int(counts_map.get("pinned"), default=computed_pinned))

    matching_edit = (
        is_admin
        and edit_id > 0
        and any(_safe_announcement_id(item.get("announcement_id", "")) == str(edit_id) for item in items)
    )
    notice_html = (
        ""
        if notice and is_admin and (open_composer or matching_edit)
        else render_notice_html(notice, notice_kind)
    )
    tabs_html = _render_filter_tabs(
        active_filter=filt,
        total_count=total_count,
        pinned_count=pinned_count,
    )
    composer_html = (
        _render_composer_panel(
            opened=open_composer,
            notice=notice if open_composer else "",
            notice_kind=notice_kind,
        )
        if is_admin
        else ""
    )

    board_title = "置顶公告" if filt == "pinned" else "公告列表"
    if not items:
        if filt == "pinned":
            empty_msg = "当前暂无置顶公告。"
        elif is_admin:
            empty_msg = "暂未发布公告，可在上方发布首条通知。"
        else:
            empty_msg = "管理员暂未发布公告。"
        board_body = f'<p class="panel-note ann-empty">{empty_msg}</p>'
    else:
        rendered_items = [
            _render_announcement_item(
                item,
                is_admin=is_admin,
                active_filter=filt,
                page=page,
                edit_open=is_admin and _safe_announcement_id(item.get("announcement_id", "")) == str(edit_id),
                notice=notice if is_admin and _safe_announcement_id(item.get("announcement_id", "")) == str(edit_id) else "",
                notice_kind=notice_kind,
            )
            for item in items
        ]
        board_body = f'<ol class="ann-list">{"".join(rendered_items)}</ol>'

    pager = ""
    if page_count > 1:
        href_prefix = "/dashboard/announcements?"
        if filt == "pinned":
            href_prefix += "filter=pinned&amp;"
        links = []
        if page > 1:
            links.append(f'<a href="{href_prefix}page={page - 1}">上一页</a>')
        if page < page_count:
            links.append(f'<a href="{href_prefix}page={page + 1}">下一页</a>')
        pager = (
            '<nav class="inbox-paging" aria-label="公告分页">'
            f'<span class="paging-meta">第 {page} / {page_count} 页</span>{"".join(links)}</nav>'
        )

    board_html = (
        '<section class="panel panel--span-12 ann-board-panel" aria-labelledby="ann-board-title">'
        '<div class="panel-head">'
        f'<h2 id="ann-board-title">{board_title}</h2>'
        '<div class="panel-head-actions">'
        f'<span class="period-chip">共 {len(items)} 条</span>'
        f"{composer_html}"
        "</div>"
        "</div>"
        f"{pager}{board_body}"
        "</section>"
    )

    return f'{notice_html}{tabs_html}<div class="dashboard-grid">{board_html}</div>'
