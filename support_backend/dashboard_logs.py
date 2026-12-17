"""Admin Runtime System Logs Reading Room SSR renderer, JSON serializer, CSS, and JS.

Pure server-rendered HTML with strict escaping, CSS custom properties only (Light/Dark/System
theme compatible), zero inline event handlers, and a compact SHA-256 CSP-hashable progressive
enhancement script using safe DOM APIs only (never innerHTML).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import csv
from datetime import datetime, timedelta, timezone
import io
import json
import math
import re
from typing import Any
from urllib.parse import urlencode

from .dashboard_controls import action_dialog, compact_item
from .db import (
    DEFAULT_LOG_DEBUG_RETENTION_SECONDS,
    DEFAULT_LOG_MAX_ROWS,
    DEFAULT_LOG_RETENTION_SECONDS,
)
from .runtime_logs import (
    LOG_COMPONENT_LABELS,
    VALID_LOG_LEVELS,
    normalize_log_level,
)
from .shared import escape_html, render_notice_html, wechat_delivery_reason


UTC_PLUS_8 = timezone(timedelta(hours=8))

LOGS_BASE_PATH = "/dashboard/admin/logs"
LOGS_FEED_PATH = "/dashboard/admin/logs/feed"
LOGS_EXPORT_PATH = "/dashboard/admin/logs/export"
LOGS_PURGE_PATH = "/dashboard/admin/logs/purge"

VALID_LOG_PAGE_SIZES: tuple[int, ...] = (50, 100, 200)
VALID_LOG_EXPORT_FORMATS: tuple[str, ...] = ("jsonl", "csv", "txt")
DEFAULT_LOG_EXPORT_LIMIT = 10_000

_LOG_EXPORT_MEDIA_TYPES: dict[str, str] = {
    "jsonl": "application/x-ndjson; charset=utf-8",
    "csv": "text/csv; charset=utf-8",
    "txt": "text/plain; charset=utf-8",
}
_CSV_FORMULA_PREFIXES: tuple[str, ...] = ("=", "+", "-", "@", "\t", "\r", "\n")
_EXPORT_CSV_FIELDNAMES: tuple[str, ...] = (
    "log_id",
    "time_utc8",
    "created_at_utc",
    "level",
    "component",
    "component_label",
    "flow_stage",
    "event",
    "summary",
    "duration_ms",
    "seq",
    "batch_id",
    "case_id",
    "reply_id",
    "trace_id",
    "detail_json",
)
_SAFE_FILENAME_TOKEN_RE = re.compile(r"[^a-zA-Z0-9_-]+")

LOG_WINDOW_OPTIONS: tuple[tuple[str, str, float | None], ...] = (
    ("all", "全部保留", None),
    ("1h", "近 1 小时", 3600.0),
    ("6h", "近 6 小时", 6 * 3600.0),
    ("24h", "近 24 小时", 24 * 3600.0),
    ("7d", "近 7 天", 7 * 24 * 3600.0),
)
LOG_WINDOW_SECONDS: dict[str, float | None] = {
    key: seconds for key, _, seconds in LOG_WINDOW_OPTIONS
}
VALID_LOG_WINDOWS: frozenset[str] = frozenset(LOG_WINDOW_SECONDS.keys())

_LEVEL_BADGE_TEXT: dict[str, str] = {
    "debug": "DEBUG",
    "info": "INFO",
    "warning": "WARN",
    "error": "ERROR",
}

_LEVEL_BADGE_CLASS: dict[str, str] = {
    "debug": "badge muted log-level-badge",
    "info": "badge log-badge-info log-level-badge",
    "warning": "badge ochre log-level-badge",
    "error": "badge urgent log-level-badge",
}

_KPI_SPECS: tuple[tuple[str, str, str], ...] = (
    ("", "all", "全部日志"),
    ("info", "info", "INFO · 重要信息流"),
    ("debug", "debug", "DEBUG · 详细信息"),
    ("warning", "warning", "WARNING · 警告"),
    ("error", "error", "ERROR · 严重错误"),
)

_TAB_SPECS: tuple[tuple[str, str, str], ...] = (
    ("", "all", "全部"),
    ("info", "info", "INFO 信息流"),
    ("debug", "debug", "DEBUG 详情"),
    ("warning", "warning", "WARNING 警告"),
    ("error", "error", "ERROR 严重错误"),
)

_escape = escape_html


LOGS_SCRIPT: str = (
    "(function(){"
    "var liveBtn=null,list=null,emptyBox=null,statusEl=null,expandBtn=null,searchInput=null;"
    "var liveOn=false,timer=null,inFlight=false,latestId=0,orderMode='desc',pollGen=0;"
    "function mk(tag,cls,txt){"
    "var el=document.createElement(tag);"
    "if(cls)el.className=cls;"
    "if(txt!==undefined&&txt!==null)el.textContent=String(txt);"
    "return el;"
    "}"
    "function badgeCls(lv){"
    "if(lv==='error')return 'badge urgent log-level-badge';"
    "if(lv==='warning')return 'badge ochre log-level-badge';"
    "if(lv==='info')return 'badge log-badge-info log-level-badge';"
    "return 'badge muted log-level-badge';"
    "}"
    "function buildCorrLink(param,val,label){"
    "var a=mk('a','log-corr-chip',label);"
    "a.setAttribute('href','/dashboard/admin/logs?'+encodeURIComponent(param)+'='+encodeURIComponent(String(val))+'&order=asc');"
    "a.setAttribute('title','追踪 '+label+' 全链路');"
    "return a;"
    "}"
    "function buildEntry(item){"
    "var lv=String(item.level||'info').toLowerCase();"
    "if(lv!=='debug'&&lv!=='info'&&lv!=='warning'&&lv!=='error')lv='info';"
    "var li=mk('li','log-entry log-entry--'+lv+' log-entry--new');"
    "li.setAttribute('data-log-id',String(item.log_id||''));"
    "li.setAttribute('data-level',lv);"
    "var details=mk('details','compact-item');"
    "details.open=!!expandBtn&&expandBtn.getAttribute('aria-pressed')==='true';"
    "var summary=mk('summary'),line=mk('span');"
    "var body=mk('div','compact-body');"
    "var head=mk('div','log-entry-head');"
    "var tm=mk('time','log-time',item.time_utc8||item.created_at_utc||'—');"
    "if(item.created_at_utc){tm.setAttribute('datetime',String(item.created_at_utc));tm.setAttribute('title',String(item.created_at_utc));}"
    "var badge=mk('span',badgeCls(lv),item.level_badge||lv.toUpperCase());"
    "var comp=mk('span','log-comp-chip',item.component_label||item.component||'system');"
    "if(item.component)comp.setAttribute('title',String(item.component));"
    "var message=item.summary||item.event||'';"
    "line.appendChild(mk('span',badge.className,badge.textContent));"
    "line.appendChild(mk('span','',' '+tm.textContent+' · '+comp.textContent+' · '+message));"
    "summary.appendChild(line);"
    "details.appendChild(summary);"
    "head.appendChild(tm);"
    "head.appendChild(badge);"
    "head.appendChild(comp);"
    "if(item.flow_stage){head.appendChild(mk('span','log-flow-pill',item.flow_stage));}"
    "if(item.duration_ms!==null&&item.duration_ms!==undefined){"
    "head.appendChild(mk('span','log-duration-chip',Number(item.duration_ms).toLocaleString()+' ms'));"
    "}"
    "if(item.event){head.appendChild(mk('code','log-event-code',item.event));}"
    "body.appendChild(head);"
    "body.appendChild(mk('p','log-summary',message));"
    "var meta=mk('div','log-entry-meta');"
    "var autoTraces={};"
    "if(item.seq!==null&&item.seq!==undefined){meta.appendChild(buildCorrLink('seq',item.seq,'seq #'+item.seq));autoTraces['seq:'+item.seq]=1;}"
    "if(item.batch_id!==null&&item.batch_id!==undefined){meta.appendChild(buildCorrLink('batch_id',item.batch_id,'batch #'+item.batch_id));autoTraces['batch:'+item.batch_id]=1;}"
    "if(item.case_id!==null&&item.case_id!==undefined){meta.appendChild(buildCorrLink('case_id',item.case_id,'case #'+item.case_id));autoTraces['case:'+item.case_id]=1;}"
    "if(item.reply_id!==null&&item.reply_id!==undefined){meta.appendChild(buildCorrLink('reply_id',item.reply_id,'reply #'+item.reply_id));autoTraces['reply:'+item.reply_id]=1;}"
    "if(item.trace_id&&!autoTraces[String(item.trace_id)]){"
    "var tr=buildCorrLink('trace_id',item.trace_id,'trace:'+item.trace_id);"
    "tr.className='log-corr-chip log-corr-chip--trace';"
    "meta.appendChild(tr);"
    "}"
    "if(meta.childNodes.length){body.appendChild(meta);}"
    "if(item.detail_json){"
    "var json=mk('div','log-detail-drawer');"
    "json.appendChild(mk('span','log-detail-label','详情 JSON'));"
    "var dc=Number(item.detail_count||0);"
    "if(dc>0){json.appendChild(mk('span','log-detail-count',dc+' 字段'));}"
    "json.appendChild(mk('pre','log-json',item.detail_json));"
    "body.appendChild(json);"
    "}"
    "details.appendChild(body);"
    "li.appendChild(details);"
    "return li;"
    "}"
    "function updateCounts(counts,counts24){"
    "if(counts){"
    "['all','info','debug','warning','error'].forEach(function(k){"
    "if(counts[k]===undefined)return;"
    "var n=Number(counts[k]||0);"
    "var formatted=n.toLocaleString();"
    "document.querySelectorAll('[data-level-count=\"'+k+'\"]').forEach(function(el){el.textContent=formatted;});"
    "document.querySelectorAll('[data-tab-count=\"'+k+'\"]').forEach(function(el){el.textContent=formatted;});"
    "});"
    "}"
    "if(counts24){"
    "['all','info','debug','warning','error'].forEach(function(k){"
    "if(counts24[k]===undefined)return;"
    "var txt='近 24h '+Number(counts24[k]||0).toLocaleString()+' 条';"
    "document.querySelectorAll('[data-level-24h=\"'+k+'\"]').forEach(function(el){el.textContent=txt;});"
    "});"
    "}"
    "}"
    "function fmtNow(){"
    "var d=new Date();"
    "function p(n){return n<10?'0'+n:String(n);}"
    "return p(d.getHours())+':'+p(d.getMinutes())+':'+p(d.getSeconds());"
    "}"
    "function setLiveUi(on){"
    "liveOn=on;"
    "if(!liveBtn)return;"
    "liveBtn.setAttribute('aria-pressed',on?'true':'false');"
    "liveBtn.classList.toggle('logs-live-btn--on',on);"
    "var lbl=liveBtn.querySelector('.logs-live-label');"
    "if(lbl)lbl.textContent=on?'实时刷新：开（5s）':'实时刷新：关';"
    "if(!on&&statusEl)statusEl.textContent='';"
    "}"
    "function clearTimer(){if(timer){clearTimeout(timer);timer=null;}}"
    "function scheduleNext(delay){clearTimer();if(liveOn&&!document.hidden){timer=setTimeout(poll,delay||5000);}}"
    "function poll(){"
    "if(!liveOn||!liveBtn||document.hidden||inFlight||!window.fetch)return;"
    "var myGen=pollGen;"
    "var baseUrl=liveBtn.getAttribute('data-feed-url')||'/dashboard/admin/logs/feed';"
    "var sep=baseUrl.indexOf('?')>=0?'&':'?';"
    "var url=baseUrl+sep+'after_id='+encodeURIComponent(String(latestId));"
    "var nextDelay=5000;"
    "inFlight=true;"
    "fetch(url,{credentials:'same-origin',cache:'no-store'})"
    ".then(function(res){"
    "if(myGen!==pollGen)return null;"
    "if(res.status===401||res.status===403){"
    "setLiveUi(false);clearTimer();"
    "if(statusEl)statusEl.textContent='会话已失效，已暂停实时刷新';"
    "return null;"
    "}"
    "return res.ok?res.json():null;"
    "})"
    ".then(function(data){"
    "if(!data||!liveOn||myGen!==pollGen)return;"
    "var items=Array.isArray(data.items)?data.items:[];"
    "var maxItemId=0;"
    "items.forEach(function(it){var lid=parseInt(String((it&&it.log_id)||0),10)||0;if(lid>maxItemId)maxItemId=lid;});"
    "var hasMore=data.has_more===true;"
    "var serverLatestId=parseInt(String(data.latest_log_id||0),10)||0;"
    "var prevId=latestId;"
    "var nextId=hasMore?maxItemId:(serverLatestId>maxItemId?serverLatestId:maxItemId);"
    "if(nextId>latestId){latestId=nextId;liveBtn.setAttribute('data-latest-id',String(latestId));}"
    "if(hasMore&&latestId>prevId){nextDelay=250;}"
    "updateCounts(data.counts_by_level,data.counts_24h);"
    "var added=0;"
    "if(list&&items.length){"
    "items.forEach(function(it){"
    "if(!it)return;"
    "var lidNum=parseInt(String(it.log_id||'0'),10)||0;"
    "if(lidNum&&list.querySelector('[data-log-id=\"'+lidNum+'\"]'))return;"
    "var node=buildEntry(it);"
    "if(orderMode==='asc'){list.appendChild(node);}else{list.insertBefore(node,list.firstChild);}"
    "added+=1;"
    "});"
    "if(added>0){"
    "while(list.children.length>500){list.removeChild(orderMode==='asc'?list.firstChild:list.lastChild);}"
    "if(emptyBox)emptyBox.hidden=true;"
    "list.hidden=false;"
    "}"
    "}"
    "if(statusEl){"
    "statusEl.textContent=added>0?('刚刚新增 '+added+' 条 · '+fmtNow()):('实时监听中 · '+fmtNow());"
    "}"
    "})"
    ".catch(function(){"
    "if(statusEl&&liveOn&&myGen===pollGen)statusEl.textContent='刷新失败，将在 5 秒后重试';"
    "})"
    ".finally(function(){"
    "if(myGen!==pollGen)return;"
    "inFlight=false;"
    "scheduleNext(nextDelay);"
    "});"
    "}"
    "function bindDom(){"
    "pollGen+=1;clearTimer();inFlight=false;"
    "liveBtn=document.getElementById('logs-live-toggle');"
    "list=document.getElementById('logs-list');"
    "emptyBox=document.getElementById('logs-empty');"
    "statusEl=document.getElementById('logs-live-status');"
    "expandBtn=document.getElementById('logs-expand-all');"
    "searchInput=document.getElementById('logs-search-input');"
    "latestId=liveBtn?(parseInt(liveBtn.getAttribute('data-latest-id')||'0',10)||0):0;"
    "orderMode=liveBtn&&liveBtn.getAttribute('data-order')==='asc'?'asc':'desc';"
    "if(liveBtn){"
    "liveBtn.addEventListener('click',function(){"
    "if(liveOn){"
    "pollGen+=1;inFlight=false;setLiveUi(false);clearTimer();"
    "}else{setLiveUi(true);poll();}"
    "});"
    "if(liveOn){setLiveUi(true);scheduleNext(500);}"
    "}"
    "if(expandBtn){"
    "expandBtn.addEventListener('click',function(){"
    "var next=expandBtn.getAttribute('aria-pressed')!=='true';"
    "expandBtn.setAttribute('aria-pressed',next?'true':'false');"
    "expandBtn.textContent=next?'收起全部详情':'展开全部详情';"
    "document.querySelectorAll('#logs-list details.compact-item').forEach(function(d){d.open=next;});"
    "});"
    "}"
    "}"
    "document.addEventListener('visibilitychange',function(){"
    "if(!liveOn)return;"
    "if(document.hidden){clearTimer();}else{poll();}"
    "});"
    "document.addEventListener('keydown',function(e){"
    "if(!searchInput||e.key!=='/'||e.ctrlKey||e.metaKey||e.altKey)return;"
    "var active=document.activeElement;"
    "var tag=active&&active.tagName?active.tagName.toUpperCase():'';"
    "if(tag==='INPUT'||tag==='TEXTAREA'||tag==='SELECT'||(active&&active.isContentEditable))return;"
    "e.preventDefault();"
    "searchInput.focus();"
    "if(typeof searchInput.select==='function')searchInput.select();"
    "});"
    "if(typeof window!=='undefined'&&window.addEventListener)window.addEventListener('dashboard:content-swapped',bindDom);"
    "bindDom();"
    "})();"
)


LOGS_EXTRA_CSS: str = """
/* ============================================================
   Admin Runtime System Logs (.logs-*, .log-*)
   Reading Room tokens only — zero hardcoded colors
   ============================================================ */
.logs-page {
  display: flex;
  flex-direction: column;
  gap: 14px;
  min-width: 0;
}

/* 5-Card Clickable Level KPI Strip */
.logs-kpi-strip {
  display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  gap: 10px;
  min-width: 0;
}

.logs-kpi {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 12px 14px 11px;
  background: var(--surface);
  border: 1px solid var(--rule);
  border-top: 3px solid var(--rule-strong);
  border-radius: var(--radius-medium);
  text-decoration: none;
  color: inherit;
  min-width: 0;
  transition:
    border-color 150ms var(--ease),
    background-color 150ms var(--ease),
    box-shadow 150ms var(--ease);
}

@media (hover: hover) {
  .logs-kpi:hover {
    background: var(--surface-hover);
    border-color: var(--rule-strong);
  }
}

.logs-kpi--all {
  border-top-color: var(--green);
}

.logs-kpi--info {
  border-top-color: var(--teal);
}

.logs-kpi--debug {
  border-top-color: var(--slate);
}

.logs-kpi--warning {
  border-top-color: var(--ochre);
}

.logs-kpi--error {
  border-top-color: var(--rust);
}

.logs-kpi--warning.logs-kpi--has-items {
  background: var(--ochre-soft);
  border-color: var(--ochre-border);
  border-top-color: var(--ochre);
}

.logs-kpi--error.logs-kpi--has-items {
  background: var(--rust-soft);
  border-color: var(--rust-border);
  border-top-color: var(--rust);
}

.logs-kpi--active {
  box-shadow: var(--shadow-sm);
  border-color: var(--green-border);
}

.logs-kpi--active.logs-kpi--info {
  background: var(--teal-soft);
  border-color: var(--teal-border);
  border-top-color: var(--teal);
}

.logs-kpi--active.logs-kpi--debug {
  background: var(--surface-tint);
  border-color: var(--rule-strong);
  border-top-color: var(--ink);
}

.logs-kpi--active.logs-kpi--warning {
  background: var(--ochre-soft);
  border-color: var(--ochre);
  border-top-color: var(--ochre);
}

.logs-kpi--active.logs-kpi--error {
  background: var(--rust-soft);
  border-color: var(--rust);
  border-top-color: var(--rust);
}

.logs-kpi-label {
  margin: 0;
  color: var(--muted);
  font-size: 12px;
  font-weight: 600;
  line-height: 1.35;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.logs-kpi-value {
  margin: 0;
  color: var(--ink);
  font-family: var(--font-serif);
  font-size: 24px;
  font-weight: 600;
  line-height: 1.2;
  letter-spacing: -0.01em;
  font-variant-numeric: lining-nums tabular-nums;
}

.logs-kpi--info .logs-kpi-value {
  color: var(--teal);
}

.logs-kpi--warning.logs-kpi--has-items .logs-kpi-value,
.logs-kpi--warning.logs-kpi--active .logs-kpi-value {
  color: var(--ochre-ink);
}

.logs-kpi--error.logs-kpi--has-items .logs-kpi-value,
.logs-kpi--error.logs-kpi--active .logs-kpi-value {
  color: var(--rust-ink);
}

.logs-kpi-sub {
  margin: 2px 0 0;
  color: var(--muted);
  font-size: 11.5px;
  line-height: 1.35;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.logs-kpi--warning.logs-kpi--has-items .logs-kpi-label,
.logs-kpi--warning.logs-kpi--has-items .logs-kpi-sub {
  color: var(--ochre-ink);
}

.logs-kpi--error.logs-kpi--has-items .logs-kpi-label,
.logs-kpi--error.logs-kpi--has-items .logs-kpi-sub {
  color: var(--rust-ink);
}

/* Catalog-Style Level Tabs */
.logs-level-tabs {
  margin-bottom: 0;
}

/* Active Trace / Correlation Banner */
.logs-trace-banner {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px 14px;
  padding: 10px 14px;
  border-radius: var(--radius-medium);
  border: 1px solid var(--teal-border);
  background: var(--teal-soft);
  color: var(--ink);
  font-size: 13px;
  min-width: 0;
}

.logs-trace-main {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 8px;
  min-width: 0;
}

.logs-trace-token {
  display: inline-flex;
  align-items: center;
  padding: 1px 7px;
  border-radius: 4px;
  background: var(--surface);
  border: 1px solid var(--teal-border);
  color: var(--teal);
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 12px;
  font-weight: 600;
}

.logs-trace-tip {
  color: var(--muted);
  font-size: 12.5px;
}

.logs-trace-actions {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}

/* Filter Form & Action Controls Panel */
.logs-controls-panel {
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 14px 16px;
}

.logs-filter-form {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin: 0;
  min-width: 0;
}

.logs-filter-select {
  width: auto;
  min-width: 112px;
  min-height: 32px;
  padding: 4px 8px;
  font-size: 12.5px;
  flex: 0 1 auto;
}

.logs-search-input {
  flex: 1 1 220px;
  min-width: 0;
  min-height: 32px;
  padding: 4px 10px;
  font-size: 12.5px;
}

.logs-actions-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 12px;
  padding-top: 10px;
  border-top: 1px solid var(--rule);
  min-width: 0;
}

.logs-summary-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 12px;
  color: var(--muted);
  font-size: 12.5px;
  font-variant-numeric: tabular-nums;
}

.logs-live-status {
  color: var(--teal);
  font-size: 12px;
  font-weight: 500;
}

.logs-actions-group {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}

.logs-live-dot {
  width: 7px;
  height: 7px;
  border-radius: 999px;
  background: var(--rule-strong);
  flex-shrink: 0;
}

.logs-live-btn--on {
  border-color: var(--green-border);
  background: var(--green-soft);
  color: var(--green-ink);
}

.logs-live-btn--on .logs-live-dot {
  background: var(--green);
}

/* Export & Purge Dialogs */
.logs-export-links {
  display: grid;
  gap: 6px;
  margin-top: 10px;
}

.logs-export-links .button {
  justify-content: flex-start;
  white-space: normal;
}

.logs-purge-option {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin: 0;
}

.logs-purge-option + .logs-purge-option {
  padding-top: 10px;
  border-top: 1px solid var(--rule);
}

.logs-purge-desc {
  margin: 0;
  color: var(--muted);
  font-size: 12px;
  line-height: 1.45;
}

/* Scannable Log Stream List */
.logs-stream-panel {
  padding: 14px 16px 16px;
  min-width: 0;
}

.logs-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 8px;
  min-width: 0;
}

.logs-list[hidden],
.logs-empty[hidden] {
  display: none;
}

.log-entry {
  min-width: 0;
}

.log-entry--new > .compact-item {
  box-shadow: var(--shadow-sm);
}

.log-entry .compact-body {
  display: grid;
  gap: 6px;
  min-width: 0;
}

.log-entry-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 8px;
  min-width: 0;
}

.log-time {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11.5px;
  color: var(--muted);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.log-level-badge {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 10.5px;
  letter-spacing: 0.03em;
  padding: 1px 6px;
}

.badge.log-badge-info {
  background: var(--teal-soft);
  color: var(--teal);
  border: 1px solid var(--teal-border);
}

.log-comp-chip {
  padding: 1px 7px;
  border-radius: 4px;
  background: var(--surface);
  border: 1px solid var(--rule);
  color: var(--ink);
  font-size: 11.5px;
  font-weight: 550;
  max-width: 100%;
  overflow-wrap: anywhere;
}

.log-flow-pill {
  display: inline-flex;
  align-items: center;
  padding: 1px 8px;
  border-radius: 999px;
  background: var(--green-soft);
  border: 1px solid var(--green-border);
  color: var(--green-ink);
  font-size: 11.5px;
  font-weight: 600;
  max-width: 100%;
  overflow-wrap: anywhere;
}

.log-entry--warning .log-flow-pill {
  background: var(--surface);
  border-color: var(--ochre-border);
  color: var(--ochre-ink);
}

.log-entry--error .log-flow-pill {
  background: var(--surface);
  border-color: var(--rust-border);
  color: var(--rust-ink);
}

.log-duration-chip {
  display: inline-flex;
  align-items: center;
  padding: 1px 6px;
  border-radius: 3px;
  background: var(--surface);
  border: 1px solid var(--rule);
  color: var(--muted);
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.log-event-code {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11px;
  color: var(--muted);
  background: var(--surface-tint);
  border: 1px solid var(--rule);
  padding: 1px 6px;
  border-radius: 3px;
  max-width: 100%;
  overflow-wrap: anywhere;
}

.log-summary {
  margin: 0;
  color: var(--ink);
  font-size: 13.5px;
  font-weight: 500;
  line-height: 1.5;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.log-entry--debug .log-summary {
  color: var(--body-ink);
  font-weight: 450;
}

.log-entry--warning .log-summary {
  color: var(--ochre-ink);
}

.log-entry--error .log-summary {
  color: var(--rust-ink);
}

.log-entry-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  min-width: 0;
}

.log-corr-chip {
  display: inline-flex;
  align-items: center;
  padding: 1px 7px;
  border-radius: 4px;
  background: var(--surface);
  border: 1px solid var(--teal-border);
  color: var(--teal);
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11.5px;
  font-weight: 550;
  text-decoration: none;
  white-space: nowrap;
  transition: background-color 150ms var(--ease), border-color 150ms var(--ease);
}

@media (hover: hover) {
  .log-corr-chip:hover {
    background: var(--teal-soft);
    border-color: var(--teal);
  }
}

.log-corr-chip--trace {
  display: block;
  max-width: 100%;
  border-color: var(--rule-strong);
  color: var(--body-ink);
  white-space: normal;
  overflow-wrap: anywhere;
}

/* JSON Detail */
.log-detail-drawer {
  min-width: 0;
}

.log-detail-label {
  margin-right: 6px;
  color: var(--green-ink);
  font-size: 12px;
  font-weight: 550;
}

.log-detail-count {
  display: inline-flex;
  align-items: center;
  padding: 0 6px;
  border-radius: 999px;
  background: var(--track);
  color: var(--muted);
  font-size: 11px;
  font-weight: 600;
}

.log-json {
  margin: 6px 0 0;
  padding: 10px 12px;
  border-radius: var(--radius-small);
  background: var(--surface);
  border: 1px solid var(--rule);
  color: var(--body-ink);
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 11.5px;
  line-height: 1.5;
  overflow-x: auto;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  max-width: 100%;
}

/* Empty State & Pagination */
.logs-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 10px;
  padding: 32px 16px;
  text-align: center;
  color: var(--muted);
  font-size: 13.5px;
}

.logs-empty p {
  margin: 0;
}

.logs-paging {
  margin-top: 14px;
  padding-top: 12px;
  border-top: 1px solid var(--rule);
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 12px;
}

.logs-paging-actions {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

/* Responsive Breakpoints (down to 375px mobile zero overflow) */
@media (max-width: 1080px) {
  .logs-kpi-strip {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
}

@media (max-width: 640px) {
  .logs-kpi-strip {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  .logs-kpi--all {
    grid-column: span 2;
  }

  .logs-controls-panel,
  .logs-stream-panel {
    padding: 12px;
  }

  .logs-filter-select,
  .logs-search-input {
    width: 100%;
    flex: 1 1 100%;
  }

  .logs-actions-group {
    width: 100%;
  }
}
"""


def _safe_int(value: object, default: int | None = None) -> int | None:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _safe_float(value: object, default: float | None = None) -> float | None:
    if value is None or isinstance(value, bool):
        return default
    try:
        num = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return default
    return num if math.isfinite(num) else default


def _format_utc8_ms(utc_str: object = None, epoch: object = None, *, full_date: bool = False) -> str:
    """Format timestamp in UTC+8 as `MM-DD HH:MM:SS.mmm` (or `YYYY-MM-DD HH:MM:SS.mmm` when full_date=True)."""
    dt: datetime | None = None
    ep = _safe_float(epoch, None)
    if ep is not None and ep > 0:
        try:
            dt = datetime.fromtimestamp(ep, tz=timezone.utc).astimezone(UTC_PLUS_8)
        except (OverflowError, OSError, ValueError):
            dt = None

    if dt is None and isinstance(utc_str, str) and utc_str.strip():
        text = utc_str.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            parsed = None
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            dt = parsed.astimezone(UTC_PLUS_8)

    if dt is None:
        return "—"
    fmt = "%Y-%m-%d %H:%M:%S" if full_date else "%m-%d %H:%M:%S"
    return f"{dt.strftime(fmt)}.{dt.microsecond // 1000:03d}"


def _extract_item_mapping(item: Any) -> Mapping[str, Any]:
    if isinstance(item, Mapping):
        return item
    to_dict = getattr(item, "to_dict", None)
    if callable(to_dict):
        data = to_dict()
        if isinstance(data, Mapping):
            return data
    return {}


def serialize_log_item(item: Any) -> dict[str, Any]:
    """Convert a SystemLogSnapshot or mapping into a JSON-safe dict for UI and feed API."""
    raw = _extract_item_mapping(item)
    level = normalize_log_level(raw.get("level"))
    component = str(raw.get("component") or "system").strip().lower() or "system"
    component_label = LOG_COMPONENT_LABELS.get(component, component)
    event = str(raw.get("event") or "").strip()
    flow_stage = str(raw.get("flow_stage") or "").strip()
    summary = str(raw.get("summary") or "").strip() or event

    detail_raw = raw.get("detail")
    detail: dict[str, Any] = dict(detail_raw) if isinstance(detail_raw, Mapping) else {}
    # Logs written before WeChat errors stopped carrying provider text.
    if event in {"outbound.rejected", "outbound.failed", "send_test.rejected"}:
        if "errmsg" in detail:
            old_reason = detail.pop("errmsg")
            code = detail.get("errcode")
            detail["reason"] = (
                "stale_reply_context"
                if code is None and old_reason == "stale_reply_context"
                else wechat_delivery_reason(ok=False, errcode=code if type(code) is int else None)
            )
        if event == "outbound.failed":
            detail.pop("error_msg", None)
            detail.pop("error_code", None)
    if event in {"stdlib.app", "stdlib.relay_receiver"} and summary.startswith((
        "WeChat delayed reply failed: mode=",
        "Relay direct echo finished:",
        "Relay send-test finished:",
    )):
        summary = summary.partition(" errmsg=")[0]
    if event in {"monitor.service_down", "monitor.service_degraded"} and detail.get("service_key") == "wechat_api":
        code = str(detail.get("error_code") or "")
        if code.startswith("wechat_errcode_") and not re.fullmatch(r"wechat_errcode_-?[0-9]+", code):
            summary = "微信公众平台 API 返回无效错误码"
            detail.update(error_code="invalid_errcode", summary=summary)
    detail_json = (
        json.dumps(detail, ensure_ascii=False, indent=2) if detail else ""
    )

    log_id = _safe_int(raw.get("log_id"), 0) or 0
    seq = _safe_int(raw.get("seq"), None)
    batch_id = _safe_int(raw.get("batch_id"), None)
    case_id = _safe_int(raw.get("case_id"), None)
    reply_id = _safe_int(raw.get("reply_id"), None)
    duration_ms = _safe_int(raw.get("duration_ms"), None)
    if duration_ms is not None and duration_ms < 0:
        duration_ms = None
    trace_id = str(raw.get("trace_id") or "").strip()
    created_at_epoch = _safe_float(raw.get("created_at_epoch"), 0.0) or 0.0
    created_at_utc = str(raw.get("created_at_utc") or "").strip()
    time_utc8 = _format_utc8_ms(created_at_utc, created_at_epoch)

    return {
        "log_id": log_id,
        "level": level,
        "level_badge": _LEVEL_BADGE_TEXT.get(level, level.upper()),
        "component": component,
        "component_label": component_label,
        "event": event,
        "flow_stage": flow_stage,
        "summary": summary,
        "detail": detail,
        "detail_json": detail_json,
        "detail_count": len(detail),
        "seq": seq,
        "batch_id": batch_id,
        "case_id": case_id,
        "reply_id": reply_id,
        "trace_id": trace_id,
        "duration_ms": duration_ms,
        "created_at_epoch": created_at_epoch,
        "created_at_utc": created_at_utc,
        "time_utc8": time_utc8,
    }


def _sanitize_csv_cell(value: object) -> str:
    """Neutralize spreadsheet formula injection prefixes in exported CSV cells."""
    if value is None:
        return ""
    text = str(value)
    if not text:
        return ""
    if text.startswith(_CSV_FORMULA_PREFIXES) or text.lstrip(" \t\r\n").startswith(_CSV_FORMULA_PREFIXES):
        return "'" + text
    return text


def _safe_filename_token(value: str, *, max_len: int = 24) -> str:
    cleaned = _SAFE_FILENAME_TOKEN_RE.sub("-", str(value or "").strip()).strip("-_").lower()
    return cleaned[:max_len]


def build_log_export_filename(
    *,
    fmt: str = "jsonl",
    now_epoch: float | None = None,
    level: str = "",
    component: str = "",
    seq: int | None = None,
    batch_id: int | None = None,
    case_id: int | None = None,
    reply_id: int | None = None,
    trace_id: str = "",
) -> str:
    """Build a strictly ASCII attachment filename safe for Content-Disposition headers."""
    ext = fmt if fmt in VALID_LOG_EXPORT_FORMATS else "jsonl"
    ep = _safe_float(now_epoch, None)
    try:
        dt = (
            datetime.fromtimestamp(ep, tz=timezone.utc).astimezone(UTC_PLUS_8)
            if ep is not None and ep > 0
            else datetime.now(UTC_PLUS_8)
        )
    except (OverflowError, OSError, ValueError):
        dt = datetime(1970, 1, 1, tzinfo=UTC_PLUS_8)
    ts = dt.strftime("%Y%m%d-%H%M%S")

    tags: list[str] = []
    if seq is not None:
        tags.append(f"seq{int(seq)}")
    elif batch_id is not None:
        tags.append(f"batch{int(batch_id)}")
    elif case_id is not None:
        tags.append(f"case{int(case_id)}")
    elif reply_id is not None:
        tags.append(f"reply{int(reply_id)}")
    elif trace_id:
        tok = _safe_filename_token(trace_id, max_len=24)
        if tok:
            tags.append(f"trace-{tok}")

    clean_level = str(level or "").strip().lower()
    if clean_level in VALID_LOG_LEVELS:
        tags.append(clean_level)
    clean_comp = _safe_filename_token(component, max_len=20)
    if clean_comp:
        tags.append(clean_comp)

    suffix = ("-" + "-".join(tags)) if tags else ""
    return f"system-logs-{ts}{suffix}.{ext}"


def _collapse_txt_field(value: object) -> str:
    return " ".join(str(value or "").splitlines()).strip()


def format_logs_export(
    items: Sequence[Any],
    *,
    fmt: str = "jsonl",
) -> tuple[str, str]:
    """Serialize matching system log items into `jsonl`, `csv`, or `txt` export text and media type."""
    clean_fmt = str(fmt or "jsonl").strip().lower()
    media_type = _LOG_EXPORT_MEDIA_TYPES.get(clean_fmt)
    if media_type is None:
        raise ValueError(f"unsupported log export format: {clean_fmt}")

    serialized: list[dict[str, Any]] = []
    for raw_item in items:
        s = serialize_log_item(raw_item)
        s["time_utc8_full"] = _format_utc8_ms(
            s["created_at_utc"],
            s["created_at_epoch"],
            full_date=True,
        )
        serialized.append(s)

    if clean_fmt == "jsonl":
        lines = [
            json.dumps(
                {
                    "log_id": s["log_id"],
                    "time_utc8": s["time_utc8_full"],
                    "created_at_utc": s["created_at_utc"],
                    "created_at_epoch": s["created_at_epoch"],
                    "level": s["level"],
                    "component": s["component"],
                    "component_label": s["component_label"],
                    "flow_stage": s["flow_stage"],
                    "event": s["event"],
                    "summary": s["summary"],
                    "duration_ms": s["duration_ms"],
                    "seq": s["seq"],
                    "batch_id": s["batch_id"],
                    "case_id": s["case_id"],
                    "reply_id": s["reply_id"],
                    "trace_id": s["trace_id"],
                    "detail": s["detail"],
                },
                ensure_ascii=False,
            )
            + "\n"
            for s in serialized
        ]
        return "".join(lines), media_type

    if clean_fmt == "csv":
        buf = io.StringIO()
        buf.write("\ufeff")
        writer = csv.DictWriter(
            buf,
            fieldnames=list(_EXPORT_CSV_FIELDNAMES),
            lineterminator="\n",
        )
        writer.writeheader()
        for s in serialized:
            compact_detail = (
                json.dumps(s["detail"], ensure_ascii=False, separators=(",", ":"))
                if s["detail"]
                else ""
            )
            writer.writerow(
                {
                    "log_id": s["log_id"],
                    "time_utc8": _sanitize_csv_cell(s["time_utc8_full"]),
                    "created_at_utc": _sanitize_csv_cell(s["created_at_utc"]),
                    "level": _sanitize_csv_cell(s["level"]),
                    "component": _sanitize_csv_cell(s["component"]),
                    "component_label": _sanitize_csv_cell(s["component_label"]),
                    "flow_stage": _sanitize_csv_cell(s["flow_stage"]),
                    "event": _sanitize_csv_cell(s["event"]),
                    "summary": _sanitize_csv_cell(s["summary"]),
                    "duration_ms": "" if s["duration_ms"] is None else s["duration_ms"],
                    "seq": "" if s["seq"] is None else s["seq"],
                    "batch_id": "" if s["batch_id"] is None else s["batch_id"],
                    "case_id": "" if s["case_id"] is None else s["case_id"],
                    "reply_id": "" if s["reply_id"] is None else s["reply_id"],
                    "trace_id": _sanitize_csv_cell(s["trace_id"]),
                    "detail_json": _sanitize_csv_cell(compact_detail),
                }
            )
        return buf.getvalue(), media_type

    # Plain-text single-line log format (`txt`)
    txt_lines: list[str] = []
    for s in serialized:
        parts = [
            f"[{_collapse_txt_field(s['time_utc8_full'])}]",
            f"[{s['level_badge']}]",
            f"[{_collapse_txt_field(s['component'])}]",
        ]
        if s["flow_stage"]:
            parts.append(f"[{_collapse_txt_field(s['flow_stage'])}]")
        if s["event"]:
            parts.append(_collapse_txt_field(s["event"]))
        if s["duration_ms"] is not None:
            parts.append(f"({s['duration_ms']}ms)")
        corr: list[str] = []
        if s["seq"] is not None:
            corr.append(f"seq={s['seq']}")
        if s["batch_id"] is not None:
            corr.append(f"batch={s['batch_id']}")
        if s["case_id"] is not None:
            corr.append(f"case={s['case_id']}")
        if s["reply_id"] is not None:
            corr.append(f"reply={s['reply_id']}")
        if s["trace_id"]:
            corr.append(f"trace={_collapse_txt_field(s['trace_id'])}")
        if corr:
            parts.append("[" + " ".join(corr) + "]")
        summary_txt = _collapse_txt_field(s["summary"])
        if summary_txt:
            parts.append(summary_txt)
        line = " ".join(parts)
        if s["detail"]:
            compact_detail = _collapse_txt_field(
                json.dumps(s["detail"], ensure_ascii=False, separators=(",", ":"))
            )
            line = f"{line} | detail={compact_detail}"
        txt_lines.append(line + "\n")
    return "".join(txt_lines), media_type


def _build_logs_url(
    base_path: str = LOGS_BASE_PATH,
    *,
    level: str = "",
    component: str = "",
    window: str = "all",
    q: str = "",
    seq: int | None = None,
    batch_id: int | None = None,
    case_id: int | None = None,
    reply_id: int | None = None,
    trace_id: str = "",
    order: str = "desc",
    page: int = 1,
    page_size: int = 50,
    include_paging: bool = True,
    extra_params: Sequence[tuple[str, str]] = (),
) -> str:
    params: list[tuple[str, str]] = []
    if level in VALID_LOG_LEVELS:
        params.append(("level", level))
    if component:
        params.append(("component", component))
    if window in VALID_LOG_WINDOWS and window != "all":
        params.append(("window", window))
    if q:
        params.append(("q", q))
    if seq is not None:
        params.append(("seq", str(seq)))
    if batch_id is not None:
        params.append(("batch_id", str(batch_id)))
    if case_id is not None:
        params.append(("case_id", str(case_id)))
    if reply_id is not None:
        params.append(("reply_id", str(reply_id)))
    if trace_id:
        params.append(("trace_id", trace_id))
    if order == "asc":
        params.append(("order", "asc"))
    if include_paging:
        if page_size in VALID_LOG_PAGE_SIZES and page_size != 50:
            params.append(("page_size", str(page_size)))
        if page > 1:
            params.append(("page", str(page)))
    for k, v in extra_params:
        if k and v:
            params.append((k, v))
    if not params:
        return base_path
    return f"{base_path}?{urlencode(params)}"


def _normalize_counts(raw: object) -> dict[str, int]:
    mapping = raw if isinstance(raw, Mapping) else {}
    out: dict[str, int] = {}
    for key in ("debug", "info", "warning", "error"):
        out[key] = max(0, _safe_int(mapping.get(key), 0) or 0)
    out["all"] = max(
        0,
        _safe_int(
            mapping.get("all"),
            out["debug"] + out["info"] + out["warning"] + out["error"],
        )
        or 0,
    )
    return out


def _render_kpi_strip(
    counts_by_level: Mapping[str, int],
    counts_24h: Mapping[str, int],
    *,
    active_level: str,
    filter_kwargs: Mapping[str, Any],
) -> str:
    cards: list[str] = []
    for lv_val, key, title in _KPI_SPECS:
        cnt = counts_by_level.get(key, 0)
        cnt_24h = counts_24h.get(key, 0)
        is_active = active_level == lv_val
        cls_parts = ["logs-kpi", f"logs-kpi--{key}"]
        if is_active:
            cls_parts.append("logs-kpi--active")
        if key in ("warning", "error") and cnt > 0:
            cls_parts.append("logs-kpi--has-items")
        href = _build_logs_url(level=lv_val, page=1, **filter_kwargs)
        current_attr = ' aria-current="page"' if is_active else ""
        cards.append(
            f'<a class="{" ".join(cls_parts)}" href="{_escape(href)}"{current_attr}>'
            f'<span class="logs-kpi-label">{_escape(title)}</span>'
            f'<span class="logs-kpi-value" data-level-count="{_escape(key)}">{cnt:,}</span>'
            f'<span class="logs-kpi-sub" data-level-24h="{_escape(key)}">近 24h {cnt_24h:,} 条</span>'
            "</a>"
        )
    return f'<section class="logs-kpi-strip" aria-label="日志等级概览">{"".join(cards)}</section>'


def _render_level_tabs(
    counts_by_level: Mapping[str, int],
    *,
    active_level: str,
    filter_kwargs: Mapping[str, Any],
) -> str:
    links: list[str] = []
    for lv_val, key, label in _TAB_SPECS:
        cnt = counts_by_level.get(key, 0)
        is_active = active_level == lv_val
        href = _build_logs_url(level=lv_val, page=1, **filter_kwargs)
        current_attr = ' aria-current="page"' if is_active else ""
        links.append(
            f'<a href="{_escape(href)}"{current_attr}>'
            f"<span>{_escape(label)}</span>"
            f'<span class="view-tab-count" data-tab-count="{_escape(key)}">{cnt:,}</span>'
            "</a>"
        )
    return f'<nav class="view-tabs logs-level-tabs" aria-label="日志等级切换">{"".join(links)}</nav>'


def _render_trace_banner(
    *,
    seq: int | None,
    batch_id: int | None,
    case_id: int | None,
    reply_id: int | None,
    trace_id: str,
    order: str,
    level: str,
    component: str,
    window: str,
    q: str,
    page_size: int,
) -> str:
    tokens: list[str] = []
    if seq is not None:
        tokens.append(f"seq #{seq}")
    if batch_id is not None:
        tokens.append(f"batch #{batch_id}")
    if case_id is not None:
        tokens.append(f"case #{case_id}")
    if reply_id is not None:
        tokens.append(f"reply #{reply_id}")
    if trace_id:
        tokens.append(f"trace:{trace_id}")
    if not tokens:
        return ""

    token_chips = "".join(
        f'<code class="logs-trace-token">{_escape(tok)}</code>' for tok in tokens
    )
    if order != "asc":
        tip = "建议按时间正序查看完整流转轨迹"
        toggle_label = "切换时间正序"
        toggle_order = "asc"
    else:
        tip = "已按时间正序展示完整流转轨迹"
        toggle_label = "切换最新优先"
        toggle_order = "desc"

    toggle_href = _build_logs_url(
        level=level,
        component=component,
        window=window,
        q=q,
        seq=seq,
        batch_id=batch_id,
        case_id=case_id,
        reply_id=reply_id,
        trace_id=trace_id,
        order=toggle_order,
        page=1,
        page_size=page_size,
    )
    clear_href = _build_logs_url(
        level=level,
        component=component,
        window=window,
        q=q,
        order="desc",
        page=1,
        page_size=page_size,
    )

    trace_export_href = _build_logs_url(
        LOGS_EXPORT_PATH,
        level=level,
        component=component,
        window=window,
        q=q,
        seq=seq,
        batch_id=batch_id,
        case_id=case_id,
        reply_id=reply_id,
        trace_id=trace_id,
        order="asc",
        include_paging=False,
        extra_params=(("format", "jsonl"),),
    )

    return (
        '<section class="logs-trace-banner" role="region" aria-label="链路追踪状态">'
        '<div class="logs-trace-main">'
        "<span>正在追踪</span>"
        f"{token_chips}"
        "<span>的完整信息流</span>"
        f'<span class="logs-trace-tip">· {_escape(tip)}</span>'
        "</div>"
        '<div class="logs-trace-actions">'
        f'<a class="button button--xs button--quiet" href="{_escape(trace_export_href)}" download>导出链路</a>'
        f'<a class="button button--xs button--quiet" href="{_escape(toggle_href)}">{_escape(toggle_label)}</a>'
        f'<a class="button button--xs button--quiet" href="{_escape(clear_href)}">清除追踪</a>'
        "</div>"
        "</section>"
    )


def _format_retention_duration(seconds: float, *, default: float) -> str:
    parsed = _safe_float(seconds, default)
    secs = max(60.0, default if parsed is None else parsed)
    if secs >= 86400.0:
        days = secs / 86400.0
        if abs(days - round(days)) < 1e-6:
            return f"{int(round(days))} 天"
        return f"{days:.1f} 天"
    if secs >= 3600.0:
        hours = secs / 3600.0
        if abs(hours - round(hours)) < 1e-6:
            return f"{int(round(hours))} 小时"
        return f"{hours:.1f} 小时"
    mins = max(1, int(round(secs / 60.0)))
    return f"{mins} 分钟"


def _render_controls_panel(
    *,
    level: str,
    component: str,
    window: str,
    q: str,
    seq: int | None,
    batch_id: int | None,
    case_id: int | None,
    reply_id: int | None,
    trace_id: str,
    order: str,
    page: int,
    page_size: int,
    total: int,
    total_pages: int,
    latest_log_id: int,
    component_counts: Mapping[str, int],
    retention_seconds: float = DEFAULT_LOG_RETENTION_SECONDS,
    debug_retention_seconds: float = DEFAULT_LOG_DEBUG_RETENTION_SECONDS,
    max_rows: int = DEFAULT_LOG_MAX_ROWS,
) -> str:
    hidden_inputs: list[str] = [
        f'<input type="hidden" name="level" value="{_escape(level)}" />'
    ]
    if seq is not None:
        hidden_inputs.append(f'<input type="hidden" name="seq" value="{seq}" />')
    if batch_id is not None:
        hidden_inputs.append(f'<input type="hidden" name="batch_id" value="{batch_id}" />')
    if case_id is not None:
        hidden_inputs.append(f'<input type="hidden" name="case_id" value="{case_id}" />')
    if reply_id is not None:
        hidden_inputs.append(f'<input type="hidden" name="reply_id" value="{reply_id}" />')
    if trace_id:
        hidden_inputs.append(f'<input type="hidden" name="trace_id" value="{_escape(trace_id)}" />')

    # Build component options: canonical order first, then any extra component in DB/current filter
    ordered_components: list[str] = list(LOG_COMPONENT_LABELS.keys())
    known_set = set(ordered_components)
    extras = sorted(
        k
        for k in set(component_counts.keys()) | ({component} if component else set())
        if k and k not in known_set
    )
    ordered_components.extend(extras)

    comp_options = ['<option value="">全部模块</option>']
    for comp_key in ordered_components:
        label = LOG_COMPONENT_LABELS.get(comp_key, comp_key)
        cnt = max(0, _safe_int(component_counts.get(comp_key), 0) or 0)
        display = f"{label} ({cnt:,})" if cnt > 0 else label
        selected = " selected" if component == comp_key else ""
        comp_options.append(
            f'<option value="{_escape(comp_key)}"{selected}>{_escape(display)}</option>'
        )

    win_options: list[str] = []
    for win_key, win_label, _ in LOG_WINDOW_OPTIONS:
        selected = " selected" if window == win_key else ""
        win_options.append(
            f'<option value="{_escape(win_key)}"{selected}>{_escape(win_label)}</option>'
        )

    order_options = [
        f'<option value="desc"{" selected" if order != "asc" else ""}>最新优先</option>',
        f'<option value="asc"{" selected" if order == "asc" else ""}>时间正序</option>',
    ]

    size_options = [
        f'<option value="{sz}"{" selected" if page_size == sz else ""}>{sz} 条/页</option>'
        for sz in VALID_LOG_PAGE_SIZES
    ]

    has_any_filter = bool(
        level
        or component
        or (window and window != "all")
        or q
        or seq is not None
        or batch_id is not None
        or case_id is not None
        or reply_id is not None
        or trace_id
        or order == "asc"
        or page_size != 50
    )
    reset_link = (
        f'<a class="button button--xs button--quiet" href="{LOGS_BASE_PATH}">重置</a>'
        if has_any_filter
        else ""
    )

    current_url = _build_logs_url(
        level=level,
        component=component,
        window=window,
        q=q,
        seq=seq,
        batch_id=batch_id,
        case_id=case_id,
        reply_id=reply_id,
        trace_id=trace_id,
        order=order,
        page=page,
        page_size=page_size,
    )
    feed_url = _build_logs_url(
        LOGS_FEED_PATH,
        level=level,
        component=component,
        window=window,
        q=q,
        seq=seq,
        batch_id=batch_id,
        case_id=case_id,
        reply_id=reply_id,
        trace_id=trace_id,
        order="asc",
        include_paging=False,
    )

    export_jsonl_url = _build_logs_url(
        LOGS_EXPORT_PATH,
        level=level,
        component=component,
        window=window,
        q=q,
        seq=seq,
        batch_id=batch_id,
        case_id=case_id,
        reply_id=reply_id,
        trace_id=trace_id,
        order=order,
        include_paging=False,
        extra_params=(("format", "jsonl"),),
    )
    export_csv_url = _build_logs_url(
        LOGS_EXPORT_PATH,
        level=level,
        component=component,
        window=window,
        q=q,
        seq=seq,
        batch_id=batch_id,
        case_id=case_id,
        reply_id=reply_id,
        trace_id=trace_id,
        order=order,
        include_paging=False,
        extra_params=(("format", "csv"),),
    )
    export_txt_url = _build_logs_url(
        LOGS_EXPORT_PATH,
        level=level,
        component=component,
        window=window,
        q=q,
        seq=seq,
        batch_id=batch_id,
        case_id=case_id,
        reply_id=reply_id,
        trace_id=trace_id,
        order=order,
        include_paging=False,
        extra_params=(("format", "txt"),),
    )

    export_dialog = action_dialog(
        "logs-export", "导出日志",
        f'<p class="logs-purge-desc">按当前筛选结果导出（最多 {DEFAULT_LOG_EXPORT_LIMIT:,} 条，已默认脱敏）：</p>'
        '<div class="logs-export-links">'
        f'<a class="button button--xs button--quiet" href="{_escape(export_jsonl_url)}" download>导出 JSONL（结构化完整详情）</a>'
        f'<a class="button button--xs button--quiet" href="{_escape(export_csv_url)}" download>导出 CSV（Excel 表格）</a>'
        f'<a class="button button--xs button--quiet" href="{_escape(export_txt_url)}" download>导出 TXT（纯文本易读）</a>'
        "</div>",
    )

    retention_label = _format_retention_duration(
        retention_seconds, default=DEFAULT_LOG_RETENTION_SECONDS
    )
    debug_retention_label = _format_retention_duration(
        debug_retention_seconds, default=DEFAULT_LOG_DEBUG_RETENTION_SECONDS
    )
    parsed_max_rows = _safe_int(max_rows, DEFAULT_LOG_MAX_ROWS)
    clean_max_rows = max(100, DEFAULT_LOG_MAX_ROWS if parsed_max_rows is None else parsed_max_rows)

    purge_dialog = action_dialog(
        "logs-purge", "清理日志",
        f'<form class="logs-purge-option" method="post" action="{LOGS_PURGE_PATH}">'
        '<input type="hidden" name="action" value="expired" />'
        f'<p class="logs-purge-desc">按留存策略清理超期记录（常规 {_escape(retention_label)} / DEBUG {_escape(debug_retention_label)}）及超过 {clean_max_rows:,} 条上限的旧日志。</p>'
        '<button type="submit" class="button button--xs button--quiet">清理过期日志</button>'
        "</form>"
        f'<form class="logs-purge-option" method="post" action="{LOGS_PURGE_PATH}">'
        '<input type="hidden" name="action" value="debug" />'
        '<p class="logs-purge-desc">立即清空全部 DEBUG 详细日志，保留 INFO、WARNING 与 ERROR。</p>'
        '<button type="submit" class="button button--xs button--danger">清空 DEBUG 日志</button>'
        "</form>",
        danger=True,
    )

    return (
        '<section class="panel logs-controls-panel" aria-label="日志筛选与操作">'
        f'<form class="logs-filter-form" method="get" action="{LOGS_BASE_PATH}">'
        f'{"".join(hidden_inputs)}'
        '<select name="component" class="form-control logs-filter-select" aria-label="按模块筛选">'
        f'{"".join(comp_options)}'
        "</select>"
        '<select name="window" class="form-control logs-filter-select" aria-label="按时间范围筛选">'
        f'{"".join(win_options)}'
        "</select>"
        '<select name="order" class="form-control logs-filter-select" aria-label="排序方式">'
        f'{"".join(order_options)}'
        "</select>"
        '<select name="page_size" class="form-control logs-filter-select" aria-label="每页条数">'
        f'{"".join(size_options)}'
        "</select>"
        '<input type="search" id="logs-search-input" name="q" class="form-control logs-search-input" '
        f'value="{_escape(q)}" placeholder="搜索摘要、事件、流向、详情或关联ID（按 / 聚焦）" '
        'aria-label="关键词搜索" />'
        '<button type="submit" class="button button--xs">筛选</button>'
        f"{reset_link}"
        "</form>"
        '<div class="logs-actions-bar">'
        '<div class="logs-summary-meta">'
        f"<span>共 {total:,} 条匹配日志 · 第 {page} / {total_pages} 页</span>"
        '<span id="logs-live-status" class="logs-live-status" aria-live="polite"></span>'
        "</div>"
        '<div class="logs-actions-group">'
        f'<a class="button button--xs button--quiet" href="{_escape(current_url)}">刷新</a>'
        '<button type="button" class="button button--xs button--quiet logs-live-btn" '
        f'id="logs-live-toggle" aria-pressed="false" data-feed-url="{_escape(feed_url)}" '
        f'data-latest-id="{latest_log_id}" data-order="{_escape(order)}">'
        '<span class="logs-live-dot" aria-hidden="true"></span>'
        '<span class="logs-live-label">实时刷新：关</span>'
        "</button>"
        '<button type="button" class="button button--xs button--quiet" '
        'id="logs-expand-all" aria-pressed="false">展开全部详情</button>'
        f"{export_dialog}"
        f"{purge_dialog}"
        "</div>"
        "</div>"
        "</section>"
    )


def _render_log_entry(item: Mapping[str, Any]) -> str:
    log_id = item["log_id"]
    level = item["level"]
    level_badge = item["level_badge"]
    badge_cls = _LEVEL_BADGE_CLASS.get(level, "badge muted log-level-badge")
    component = item["component"]
    component_label = item["component_label"]
    event = item["event"]
    flow_stage = item["flow_stage"]
    summary = item["summary"]
    duration_ms = item["duration_ms"]
    time_utc8 = item["time_utc8"]
    created_at_utc = item["created_at_utc"]

    badge = f'<span class="{badge_cls}">{_escape(level_badge)}</span>'
    summary_text = _escape(summary)
    head_parts = [
        f'<time class="log-time" datetime="{_escape(created_at_utc)}" '
        f'title="{_escape(created_at_utc)}">{_escape(time_utc8)}</time>',
        badge,
        f'<span class="log-comp-chip" title="{_escape(component)}">{_escape(component_label)}</span>',
    ]
    if flow_stage:
        head_parts.append(f'<span class="log-flow-pill">{_escape(flow_stage)}</span>')
    if duration_ms is not None:
        head_parts.append(f'<span class="log-duration-chip">{duration_ms:,} ms</span>')
    if event:
        head_parts.append(f'<code class="log-event-code">{_escape(event)}</code>')

    corr_chips: list[str] = []
    auto_traces: set[str] = set()
    seq = item.get("seq")
    batch_id = item.get("batch_id")
    case_id = item.get("case_id")
    reply_id = item.get("reply_id")
    trace_id = str(item.get("trace_id") or "").strip()

    if seq is not None:
        href = _build_logs_url(seq=seq, order="asc")
        corr_chips.append(
            f'<a class="log-corr-chip" href="{_escape(href)}" title="追踪 seq #{seq} 全链路">seq #{seq}</a>'
        )
        auto_traces.add(f"seq:{seq}")
    if batch_id is not None:
        href = _build_logs_url(batch_id=batch_id, order="asc")
        corr_chips.append(
            f'<a class="log-corr-chip" href="{_escape(href)}" title="追踪 batch #{batch_id} 全链路">batch #{batch_id}</a>'
        )
        auto_traces.add(f"batch:{batch_id}")
    if case_id is not None:
        href = _build_logs_url(case_id=case_id, order="asc")
        corr_chips.append(
            f'<a class="log-corr-chip" href="{_escape(href)}" title="追踪 case #{case_id} 全链路">case #{case_id}</a>'
        )
        auto_traces.add(f"case:{case_id}")
    if reply_id is not None:
        href = _build_logs_url(reply_id=reply_id, order="asc")
        corr_chips.append(
            f'<a class="log-corr-chip" href="{_escape(href)}" title="追踪 reply #{reply_id} 全链路">reply #{reply_id}</a>'
        )
        auto_traces.add(f"reply:{reply_id}")
    if trace_id and trace_id not in auto_traces:
        href = _build_logs_url(trace_id=trace_id, order="asc")
        corr_chips.append(
            f'<a class="log-corr-chip log-corr-chip--trace" href="{_escape(href)}" '
            f'title="追踪 {_escape(trace_id)} 全链路">trace:{_escape(trace_id)}</a>'
        )

    meta_html = f'<div class="log-entry-meta">{"".join(corr_chips)}</div>' if corr_chips else ""

    detail_json = item.get("detail_json") or ""
    detail_count = int(item.get("detail_count") or 0)
    if detail_json:
        detail_html = (
            '<div class="log-detail-drawer">'
            '<span class="log-detail-label">详情 JSON</span>'
            f'<span class="log-detail-count">{detail_count} 字段</span>'
            f'<pre class="log-json">{_escape(detail_json)}</pre>'
            "</div>"
        )
    else:
        detail_html = ""

    line = f'{badge}<span> {_escape(time_utc8)} · {_escape(component_label)} · {summary_text}</span>'
    body = (
        f'<div class="log-entry-head">{"".join(head_parts)}</div>'
        f'<p class="log-summary">{summary_text}</p>{meta_html}{detail_html}'
    )
    return (
        f'<li class="log-entry log-entry--{_escape(level)}" '
        f'data-log-id="{log_id}" data-level="{_escape(level)}">'
        f'{compact_item(line, body)}</li>'
    )


def _render_pagination(
    *,
    page: int,
    page_size: int,
    total: int,
    shown_count: int,
    has_more: bool,
    filter_kwargs: Mapping[str, Any],
    level: str,
) -> str:
    if total <= 0 and shown_count <= 0:
        return ""
    total_pages = max(1, (total + page_size - 1) // page_size) if total > 0 else 1
    start_idx = ((page - 1) * page_size + 1) if shown_count > 0 else 0
    end_idx = ((page - 1) * page_size + shown_count) if shown_count > 0 else 0

    prev_html = ""
    if page > 1:
        prev_href = _build_logs_url(level=level, page=page - 1, **filter_kwargs)
        prev_html = f'<a class="button button--xs button--quiet" href="{_escape(prev_href)}">上一页</a>'
    else:
        prev_html = '<button type="button" class="button button--xs button--quiet" disabled>上一页</button>'

    next_html = ""
    if has_more or page < total_pages:
        next_href = _build_logs_url(level=level, page=page + 1, **filter_kwargs)
        next_html = f'<a class="button button--xs button--quiet" href="{_escape(next_href)}">下一页</a>'
    else:
        next_html = '<button type="button" class="button button--xs button--quiet" disabled>下一页</button>'

    range_text = f"显示第 {start_idx:,}–{end_idx:,} 条 · " if shown_count > 0 else ""
    return (
        '<nav class="inbox-paging logs-paging" aria-label="日志分页">'
        f'<span class="paging-meta">{range_text}共 {total:,} 条 · 第 {page} / {total_pages} 页</span>'
        f'<div class="logs-paging-actions">{prev_html}{next_html}</div>'
        "</nav>"
    )


def render_admin_logs_page(
    query_result: Mapping[str, Any],
    *,
    level: str = "",
    component: str = "",
    window: str = "all",
    q: str = "",
    seq: int | None = None,
    batch_id: int | None = None,
    case_id: int | None = None,
    reply_id: int | None = None,
    trace_id: str = "",
    order: str = "desc",
    page: int = 1,
    page_size: int = 50,
    retention_seconds: float = DEFAULT_LOG_RETENTION_SECONDS,
    debug_retention_seconds: float = DEFAULT_LOG_DEBUG_RETENTION_SECONDS,
    max_rows: int = DEFAULT_LOG_MAX_ROWS,
    notice: str = "",
    notice_kind: str = "info",
) -> str:
    """Render the admin Runtime System Logs page inner main HTML."""
    data = query_result if isinstance(query_result, Mapping) else {}
    clean_level = str(level or "").strip().lower()
    if clean_level not in VALID_LOG_LEVELS:
        clean_level = ""
    clean_component = str(component or "").strip().lower()
    if clean_component == "all":
        clean_component = ""
    clean_window = str(window or "all").strip().lower()
    if clean_window not in VALID_LOG_WINDOWS:
        clean_window = "all"
    clean_q = str(q or "").strip()
    clean_trace = str(trace_id or "").strip()
    clean_order = "asc" if str(order or "").strip().lower() == "asc" else "desc"
    clean_page = max(1, _safe_int(page, 1) or 1)
    clean_page_size = page_size if page_size in VALID_LOG_PAGE_SIZES else 50

    raw_items = data.get("items")
    serialized_items: list[dict[str, Any]] = (
        [serialize_log_item(item) for item in raw_items]
        if isinstance(raw_items, Sequence) and not isinstance(raw_items, (str, bytes))
        else []
    )
    total = max(0, _safe_int(data.get("total"), len(serialized_items)) or 0)
    total_pages = max(1, (total + clean_page_size - 1) // clean_page_size) if total > 0 else 1
    has_more = bool(data.get("has_more", (clean_page * clean_page_size) < total))
    latest_log_id = max(0, _safe_int(data.get("latest_log_id"), 0) or 0)

    counts_by_level = _normalize_counts(data.get("counts_by_level"))
    counts_24h = _normalize_counts(data.get("counts_24h"))
    raw_comp_counts = data.get("component_counts")
    component_counts: dict[str, int] = (
        {
            str(k).strip().lower(): max(0, _safe_int(v, 0) or 0)
            for k, v in raw_comp_counts.items()
            if str(k).strip()
        }
        if isinstance(raw_comp_counts, Mapping)
        else {}
    )

    filter_kwargs: dict[str, Any] = {
        "component": clean_component,
        "window": clean_window,
        "q": clean_q,
        "seq": seq,
        "batch_id": batch_id,
        "case_id": case_id,
        "reply_id": reply_id,
        "trace_id": clean_trace,
        "order": clean_order,
        "page_size": clean_page_size,
    }

    notice_html = render_notice_html(notice, notice_kind)
    kpi_html = _render_kpi_strip(
        counts_by_level,
        counts_24h,
        active_level=clean_level,
        filter_kwargs=filter_kwargs,
    )
    tabs_html = _render_level_tabs(
        counts_by_level,
        active_level=clean_level,
        filter_kwargs=filter_kwargs,
    )
    trace_html = _render_trace_banner(
        seq=seq,
        batch_id=batch_id,
        case_id=case_id,
        reply_id=reply_id,
        trace_id=clean_trace,
        order=clean_order,
        level=clean_level,
        component=clean_component,
        window=clean_window,
        q=clean_q,
        page_size=clean_page_size,
    )
    controls_html = _render_controls_panel(
        level=clean_level,
        component=clean_component,
        window=clean_window,
        q=clean_q,
        seq=seq,
        batch_id=batch_id,
        case_id=case_id,
        reply_id=reply_id,
        trace_id=clean_trace,
        order=clean_order,
        page=clean_page,
        page_size=clean_page_size,
        total=total,
        total_pages=total_pages,
        latest_log_id=latest_log_id,
        component_counts=component_counts,
        retention_seconds=retention_seconds,
        debug_retention_seconds=debug_retention_seconds,
        max_rows=max_rows,
    )

    if serialized_items:
        rows_html = "".join(_render_log_entry(item) for item in serialized_items)
        stream_body = f'<ol class="logs-list" id="logs-list">{rows_html}</ol>'
    else:
        has_filters = bool(
            clean_level
            or clean_component
            or clean_window != "all"
            or clean_q
            or seq is not None
            or batch_id is not None
            or case_id is not None
            or reply_id is not None
            or clean_trace
        )
        empty_msg = (
            "当前筛选条件下暂无匹配的运行日志。"
            if has_filters
            else "暂无系统运行日志记录，服务收到消息或执行后台操作后将在此汇聚展示。"
        )
        empty_btn_label = "重置全部筛选" if has_filters else "刷新查看"
        stream_body = (
            '<ol class="logs-list" id="logs-list" hidden></ol>'
            '<div class="logs-empty" id="logs-empty">'
            f"<p>{_escape(empty_msg)}</p>"
            f'<a class="button button--xs button--quiet" href="{LOGS_BASE_PATH}">{_escape(empty_btn_label)}</a>'
            "</div>"
        )

    paging_html = _render_pagination(
        page=clean_page,
        page_size=clean_page_size,
        total=total,
        shown_count=len(serialized_items),
        has_more=has_more,
        filter_kwargs=filter_kwargs,
        level=clean_level,
    )

    return (
        '<div class="logs-page">'
        f"{notice_html}"
        f"{kpi_html}"
        f"{tabs_html}"
        f"{trace_html}"
        f"{controls_html}"
        '<section class="panel logs-stream-panel" aria-label="结构化运行日志流">'
        f"{stream_body}"
        f"{paging_html}"
        "</section>"
        "</div>"
    )
